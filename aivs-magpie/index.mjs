import {spawn} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {readdir, stat} from 'node:fs/promises';
import {delimiter, isAbsolute, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {hasUsableCredentials, oauthFieldsFromStatus, PROVIDER_ID, PROVIDER_NAME, startQrLogin} from './qr_login.mjs';
import {ensureLoginServer, startHostedLogin} from './login_server.mjs';

const pluginDir = fileURLToPath(new URL('.', import.meta.url));
const bridgePath = join(pluginDir, 'bridge.py');
const modelPattern = '^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$';
const languagePattern = '^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$';
const tokenPattern = '^[A-Za-z0-9_.-]{1,32}$';
const DEFAULT_MODEL_IDS = ['LX04', 'LX05', 'LX06', 'L05B', 'L06A', 'L07A', 'X08A', 'S12', 'X10A'];
const VERIFIED_MODEL_IDS = new Set(['LX04']);
const PROTOCOL_ALSO = ['@ai-sdk/openai', '@ai-sdk/anthropic', '@ai-sdk/google'];
const didPattern = '^[0-9]{1,24}$';
const sessionPattern = '^[a-f0-9]{32}$';
const windows = process.platform === 'win32';
const base64Limit = 4 * Math.ceil((2 * 1024 * 1024) / 3);
const bridgeErrors = {
  invalid_args: '参数无效。',
  login_failed: '小米账号登录失败，请检查账号密码或改用扫码登录。',
  not_logged_in: '请先登录小米账号。可使用「小米账号扫码登录（浏览器）」「小米账号密码登录」，或导入登录种子。',
  upstream: '小爱 AIVS 操作失败，请检查 SDK 配置、账号状态或网络。',
  timeout: '小爱 AIVS 操作超时，请稍后重试。',
};
const PROVIDER_NPM = '@ai-sdk/openai-compatible';
const PROVIDER_API = 'https://aivs.local/v1';
const LOCAL_AUTH_KEY = 'aivs-local';
const IMPORT_SEED_LABEL = '导入小爱登录种子';
const QR_LOGIN_LABEL = '小米账号扫码登录（浏览器）';
const PASSWORD_LOGIN_LABEL = '小米账号密码登录（浏览器）';
const LOCAL_AUTH_LABEL = '使用服务器已有小爱 AIVS 授权';
const REFRESH_RETRY = '暂时无法续期小爱 AIVS 凭证，请稍后重试。';
const PROMPT_LIMIT = 200;
const SPEECH_PREFIX = '跟我说：';
const SPEECH_CHUNK_LIMIT = PROMPT_LIMIT - Array.from(SPEECH_PREFIX).length;
const SPEECH_INPUT_LIMIT = 4096;
const UPSTREAM_GENERIC_ERROR = '小爱出了点问题，请再试下吧';
const SPEECH_VOICE_ALIASES = new Map(Object.entries({
  ainirobot: 'AiNiRobot', mitang: 'AiNiRobot', 蜜糖: 'AiNiRobot', default: 'AiNiRobot', 默认: 'AiNiRobot',
  xiaomi: 'XiaoMi', moli: 'XiaoMi', 茉莉: 'XiaoMi', alloy: 'XiaoMi', nova: 'XiaoMi', coral: 'XiaoMi',
  sage: 'XiaoMi', marin: 'XiaoMi',
  xiaomi_m88: 'XiaoMi_M88', qingcong: 'XiaoMi_M88', 青葱: 'XiaoMi_M88', 男声: 'XiaoMi_M88', echo: 'XiaoMi_M88',
  onyx: 'XiaoMi_M88', ash: 'XiaoMi_M88', verse: 'XiaoMi_M88', cedar: 'XiaoMi_M88',
  xiaomi_xinran: 'XiaoMi_xinran', paofu: 'XiaoMi_xinran', 泡芙: 'XiaoMi_xinran', 童声: 'XiaoMi_xinran',
  fable: 'XiaoMi_xinran', shimmer: 'AiNiRobot', ballad: 'AiNiRobot',
}));

function runProcess(command, argv, {timeout, env, input, signal, maxOutput = 16 * 1024 * 1024, spawnChild = spawn}) {
  return new Promise((resolveResult, reject) => {
    const abortMessage = '小爱 AIVS 桥接调用已取消。';
    if (signal?.aborted) {
      reject(new Error(abortMessage));
      return;
    }
    const output = [];
    let stdoutBytes = 0;
    let stderrBytes = 0;
    let child;
    try {
      child = spawnChild(command, argv, {env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe']});
    } catch {
      reject(new Error('无法启动 Python 桥接。'));
      return;
    }
    let settled = false;
    const finish = (error, {terminate = false} = {}) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      if (terminate) {
        try { if (child.pid) child.kill('SIGKILL'); } catch {}
        child.stdin?.destroy();
        child.stdout?.destroy();
        child.stderr?.destroy();
      }
      if (error) reject(error);
      else resolveResult(Buffer.concat(output).toString('utf8'));
    };
    const stop = (message) => finish(new Error(message), {terminate: true});
    const timer = setTimeout(() => stop('小爱 AIVS 桥接调用超时。'), timeout);
    const onAbort = () => stop(abortMessage);
    child.on('error', () => stop('无法启动 Python 桥接。'));
    child.stdout?.on('data', (chunk) => {
      stdoutBytes += chunk.length;
      if (stdoutBytes > maxOutput) stop('Python 桥接响应超过大小限制。');
      if (!settled) output.push(chunk);
    });
    child.stderr?.on('data', (chunk) => {
      stderrBytes += chunk.length;
      if (stderrBytes > 64 * 1024) stop('Python 桥接错误输出超过大小限制。');
    });
    child.stdin?.on('error', () => {});
    child.on('close', (code) => {
      finish(code === 0 ? null : new Error('Python 桥接未正常退出。'));
    });
    signal?.addEventListener('abort', onAbort, {once: true});
    if (signal?.aborted) {
      onAbort();
      return;
    }
    try { child.stdin?.end(input); }
    catch { stop('无法向 Python 桥接发送请求。'); }
  });
}

function bridgeResult(output) {
  let response;
  try { response = JSON.parse(output); }
  catch { throw new Error('Python 桥接返回了无效 JSON。'); }
  if (response?.ok === true && response.result && typeof response.result === 'object' && !Array.isArray(response.result)) {
    return response.result;
  }
  if (response?.ok === false) {
    const {kind, message} = response.error ?? {};
    // The local bridge creates fixed safe messages for invalid_args and login_failed
    // without including input values.
    if ((kind === 'invalid_args' || kind === 'login_failed') && typeof message === 'string' && message.trim()) {
      throw new Error(message);
    }
    throw new Error(typeof kind === 'string' && Object.hasOwn(bridgeErrors, kind) ? bridgeErrors[kind] : bridgeErrors.upstream);
  }
  throw new Error('Python 桥接返回了无效结果。');
}

async function regularFile(path) {
  try { return (await stat(path)).isFile(); }
  catch { return false; }
}

async function directories(root, prefix = '') {
  try {
    return (await readdir(root, {withFileTypes: true}))
      .filter((entry) => (entry.isDirectory() || entry.isSymbolicLink()) && entry.name.toLowerCase().startsWith(prefix))
      .map((entry) => join(root, entry.name)).sort((a, b) => b.localeCompare(a, 'en', {numeric: true}));
  } catch {
    return [];
  }
}

async function* pythonCandidates(options, env) {
  for (const path of [options.pythonPath, env.LX04_MAGPIE_PYTHON, env.LX04_WEB_PYTHON]) {
    if (path) yield [resolve(path), []];
  }
  const paths = (env.PATH ?? env.Path ?? '').split(delimiter).filter(Boolean);
  for (const name of ['python', 'python3', 'py']) {
    for (const directory of paths) {
      const path = join(directory.replace(/^"|"$/g, ''), windows ? `${name}.exe` : name);
      yield [resolve(path), name === 'py' ? ['-3'] : []];
    }
  }
  if (!windows) return;
  const local = env.LOCALAPPDATA;
  const roots = [local && join(local, 'Programs', 'Python'), `${env.SystemDrive || 'C:'}\\`,
    env.ProgramFiles, env.ProgramW6432, env['ProgramFiles(x86)']];
  for (const root of new Set(roots.filter(Boolean))) {
    for (const directory of await directories(root, 'python3')) yield [join(directory, 'python.exe'), []];
  }
  if (local) {
    const bases = join(local, 'Doubao', 'User Data', 'sandbox_runtime', 'bases');
    for (const base of await directories(bases)) yield [join(base, 'python', 'python.exe'), []];
  }
}

async function findPython(options = {}, env = process.env) {
  const seen = new Set();
  const probe = "import sys; sys.version_info >= (3, 11) or sys.exit(1); import requests, json; print(json.dumps(['lx04-python', sys.executable]))";
  for await (const [path, args] of pythonCandidates(options, env)) {
    const key = JSON.stringify([path, args]);
    if (seen.has(key) || !(await regularFile(path))) continue;
    seen.add(key);
    try {
      const output = await runProcess(path, [...args, '-B', '-c', probe], {timeout: 4000, env, maxOutput: 4096});
      const [marker, executable] = JSON.parse(output);
      if (marker === 'lx04-python' && typeof executable === 'string' && isAbsolute(executable)
          && await regularFile(executable)) return executable;
    } catch {
      // Continue past stubs, older versions, and interpreters without requests.
    }
  }
  throw new Error('未找到可导入 requests 的 Python 3.11+。请设置 LX04_MAGPIE_PYTHON，或运行 magpie plugin options aivs-magpie \'{"pythonPath":"..."}\'。');
}

async function findSdk(options, env) {
  for (const path of [options.sdkPath, env.LX04_MAGPIE_SDK, env.LX04_AIVS_SDK,
    join(pluginDir, 'vendor')]) {
    if (path && await regularFile(join(resolve(path), 'aivs_sdk', '__init__.py'))) return resolve(path);
  }
  throw new Error('找不到内置 AIVS SDK，请确认插件 vendor/aivs_sdk 完整，或通过 sdkPath / LX04_MAGPIE_SDK 指定 SDK 目录。');
}

function cacheDiscovery(discover) {
  let pending;
  return () => {
    pending ??= Promise.resolve().then(discover).catch((error) => {
      pending = undefined;
      throw error;
    });
    return pending;
  };
}

const string = (description, maxLength, pattern) => ({type: 'string', description, minLength: 1, maxLength, ...(pattern && {pattern})});
const boolean = (description, value = false) => ({type: 'boolean', description, default: value});
const volume = {type: 'integer', minimum: 1, maximum: 100, description: '语音回复音量（1–100）。'};
const did = string('小米设备标识，1–24 位数字。', 24, didPattern);
const dialogue = {
  model_id: string('本次设备型号，默认 LX04。', 32, modelPattern),
  voice: string('音色 ID 或别名，使用 voices 查看。', 32),
  volume,
  asr_lang: string('语音识别语言代码，默认 zh-CN。', 16, languagePattern),
  asr_vad: boolean('是否启用语音端点检测（VAD）。'),
  asr_partial_result: boolean('是否返回语音识别中间结果。'),
  tts_lang: string('语音合成语言代码，默认 zh-CN。', 16, languagePattern),
  tts_codec: string('语音编码，默认 MP3（如 MP3、OPUS）。', 32, tokenPattern),
  tts_audio_type: string('语音音频类型，默认 STREAM。', 32, tokenPattern),
  locale_lang: string('区域语言代码，默认 zh-CN。', 16, languagePattern),
  locale_location: string('区域位置，默认 CN。', 32, tokenPattern),
  locale_region: string('区域代码，默认 MAINLAND。', 32, tokenPattern),
  include_audio: boolean('是否附带 MP3 音频内容。'),
};
const definitions = {
  status: ['读取脱敏凭证、独立登录种子是否存在、SDK 版本和默认模型、音色、语音与区域设置。', {}],
  models: ['列出设备预设、是否已验证、自定义型号支持、音色和语音配置。', {}],
  voices: ['列出 SDK 支持的四种音色和音色 ID。', {}],
  chat: ['向小爱发送 1–200 字的文本，可选择模型、音色、音量、语音识别/合成语言与 MP3 回复。',
    {text: string('发给小爱的文字，最多 200 个 Unicode 字符。', 200), ...dialogue}, ['text']],
  voice: ['提交恰好一种本地 WAV 或 Base64 语音，格式为 16 kHz 单声道 PCM16LE，最长 30 秒。',
    {wav_path: string('本地 WAV 路径，文件最大 2 MiB。', 32767), wav_base64: string('WAV 的 Base64。', base64Limit),
      pcm_base64: string('原始 PCM16LE 的 Base64。', 1280000), ...dialogue}],
  credentials_refresh: ['强制刷新凭证，返回操作前后的脱敏状态。', {}],
  credentials_issue: ['用现有授权重新签发，可选择轮换虚拟设备或指定 miot_did。',
    {rotate: boolean('是否轮换虚拟设备。'), miot_did: did}],
  logout: ['清除 SDK 凭证、独立登录种子及当前二维码，必须明确传 confirm=true。',
    {confirm: {type: 'boolean', const: true, description: '同意退出共享的小米账号。'}}, ['confirm']],
  login_with_seed: ['导入授权种子。提供小于等于 64 KiB 的本地种子 JSON，或提供 service_token 和 user_id。',
    {seed_path: string('本地种子 JSON 路径。', 32767), service_token: string('小米授权种子，仅供签发。', 16384),
      user_id: string('小米账号用户 ID。', 128), miot_did: did, rotate: boolean('是否轮换虚拟设备。')}],
  login_qr_start: ['获取小米账号二维码并开始后台等待。可复用未过期会话，或指定 restart=true。',
    {miot_did: did, restart: boolean('是否生成新二维码。')}],
  login_qr_poll: ['查询扫码进度、重新获取二维码，或读取登录后的安全状态。',
    {session_id: string('发起时返回的扫码会话 ID。', 32, sessionPattern)}],
  login_qr_cancel: ['取消指定的扫码会话并清除二维码。省略会话 ID 时取消当前会话。',
    {session_id: string('发起时返回的扫码会话 ID。', 32, sessionPattern)}],
};

const wavInputs = ['wav_path', 'wav_base64', 'pcm_base64'];
const seeds = ['seed_path', 'service_token', 'user_id'];
const seedChoices = [
  {required: ['seed_path'], not: {anyOf: [{required: ['service_token']}, {required: ['user_id']}]}},
  {required: ['service_token', 'user_id'], not: {required: ['seed_path']}},
];

function schema(name, properties, required = []) {
  return {type: 'object', properties, required, additionalProperties: false,
    ...(name === 'voice' && {oneOf: wavInputs.map((name) => ({required: [name]}))}),
    ...(name === 'login_with_seed' && {oneOf: seedChoices})};
}

function validate(args, properties, required) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('工具参数必须是 JSON 对象。');
  if (Object.keys(args).some((key) => !Object.hasOwn(properties, key))) throw new Error('工具请求含未知参数。');
  for (const key of required) if (!Object.hasOwn(args, key)) throw new Error(`缺少参数 ${key}。`);
  for (const [key, value] of Object.entries(args)) {
    const rule = properties[key];
    if (rule.type === 'string' && (typeof value !== 'string' || !value.trim()
      || value.length > 2 * rule.maxLength || (value.length > rule.maxLength && [...value].length > rule.maxLength)
      || (rule.pattern && value.match(new RegExp(rule.pattern))?.[0] !== value) || /[\uD800-\uDFFF]/u.test(value))) {
      throw new Error(`参数 ${key} 的内容或长度无效。`);
    }
    if (rule.type === 'boolean' && (typeof value !== 'boolean' || (Object.hasOwn(rule, 'const') && value !== rule.const))) {
      throw new Error(key === 'confirm' ? '退出登录必须明确传入 confirm=true。' : `参数 ${key} 必须为布尔值。`);
    }
    if (rule.type === 'integer' && (!Number.isInteger(value) || value < rule.minimum || value > rule.maximum)) {
      throw new Error(`参数 ${key} 必须为 ${rule.minimum}–${rule.maximum} 的整数。`);
    }
  }
}

function localPath(path, directory) {
  if (path.includes('\0') || /^[\\/]{2}/.test(path)
    || (!/^[A-Za-z]:[\\/](?![\\/])/.test(path) && /^[A-Za-z][\w+.-]*:/.test(path))) {
    throw new Error('请提供本地文件路径。');
  }
  if (isAbsolute(path)) return resolve(path);
  if (typeof directory !== 'string' || !isAbsolute(directory)) throw new Error('缺少会话目录，请提供绝对文件路径。');
  return resolve(directory, path);
}

function contentResult(action, result, includeAudio) {
  const {audio_base64: audio, audio_mime: mime, qr_png_base64: qr, login_url: _loginUrl, ...summary} = result;
  let part;
  if ((action === 'chat' || action === 'voice') && includeAudio && audio && mime === 'audio/mpeg') {
    part = {type: 'audio', data: audio, mimeType: 'audio/mpeg'};
  } else if ((action === 'login_qr_start' || action === 'login_qr_poll') && summary.stage === 'waiting' && qr) {
    part = {type: 'image', data: qr, mimeType: 'image/png'};
  }
  return part ? {content: [{type: 'text', text: JSON.stringify(summary)}, part]} : summary;
}

async function syncProviderAuth(client, invoke, action, result) {
  try {
    const path = {id: PROVIDER_ID};
    if (action === 'logout') {
      await client?.auth?.remove?.({path});
      return;
    }
    if (typeof client?.auth?.set !== 'function') return;
    let status = action === 'login-with-seed' || action === 'login-password' ? result
      : action === 'login-qr-poll' && result?.stage === 'done' ? result.result : null;
    if (!hasUsableCredentials(status)) return;
    if (!status.access_token_sha256_prefix || !status.refresh_token_sha256_prefix || !Number.isFinite(Date.parse(status.expires_at))) {
      const latest = await invoke('status', {});
      if (!hasUsableCredentials(latest)) return;
      status = {...status, ...latest};
    }
    await client.auth.set({path, body: {type: 'oauth', ...oauthFieldsFromStatus(status)}});
  } catch {
    // The local SDK action has already completed. Host auth storage is optional.
  }
}

function createTools(invoke, client) {
  let queue = Promise.resolve();
  return Object.fromEntries(Object.entries(definitions).map(([name, [description, properties, required = []]]) => [name, {
    description,
    args: schema(name, properties, required),
    async execute(args = {}, ctx = {}) {
      validate(args, properties, required);
      if (name === 'voice' && wavInputs.filter((key) => Object.hasOwn(args, key)).length !== 1) {
        throw new Error('wav_path、wav_base64、pcm_base64 必须且只能提供一个。');
      }
      if (name === 'login_with_seed' && (args.seed_path ? seeds.slice(1).some((key) => Object.hasOwn(args, key))
        : !args.service_token || !args.user_id)) throw new Error('请提供种子文件，或提供 service_token 和 user_id。');
      const payload = {...args};
      for (const key of ['seed_path', 'wav_path']) if (payload[key]) payload[key] = localPath(payload[key], ctx?.directory);
      const action = name.replaceAll('_', '-');
      const pending = queue.then(async () => {
        const result = await invoke(action, payload);
        await syncProviderAuth(client, invoke, action, result);
        return contentResult(name, result, payload.include_audio === true);
      });
      queue = pending.then(() => {}, () => {});
      return pending;
    },
  }]));
}

function jsonResponse(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: {'content-type': 'application/json; charset=utf-8'},
  });
}

function errorResponse(message, status = 400, type = 'invalid_request_error', code = '') {
  return jsonResponse({error: {message, type, param: null, code}}, status);
}

function jsonText(value) {
  if (typeof value === 'string') return value.trim();
  if (value === undefined || value === null) return '';
  try {
    const serialized = JSON.stringify(value);
    return typeof serialized === 'string' ? serialized : '';
  } catch {
    return '';
  }
}

function messageText(content) {
  if (typeof content === 'string') return content.trim();
  if (Array.isArray(content)) {
    return content.map((part) => messageText(part)).filter(Boolean).join('\n').trim();
  }
  if (!content || typeof content !== 'object') return '';
  for (const key of ['text', 'value']) {
    if (typeof content[key] === 'string' && content[key].trim()) return content[key].trim();
  }
  if (content.type === 'input_text' || content.type === 'output_text' || content.type === 'text') {
    return jsonText(content.text);
  }
  if (content.type === 'tool_result' || content.type === 'function_call_output' || content.type === 'computer_call_output') {
    const nested = messageText(content.content ?? content.output ?? content.result);
    return nested || jsonText(content.output ?? content.result ?? content);
  }
  if (content.type === 'tool_use' || content.type === 'function_call' || content.type === 'function') {
    const source = content.function && typeof content.function === 'object' ? content.function : content;
    const name = typeof source.name === 'string' ? source.name : '';
    const args = jsonText(source.arguments ?? source.input);
    return [name && `调用工具 ${name}`, args && `参数 ${args}`].filter(Boolean).join(' ');
  }
  if (content.functionCall && typeof content.functionCall === 'object') {
    const call = content.functionCall;
    return [typeof call.name === 'string' && `调用工具 ${call.name}`,
      call.args !== undefined && `参数 ${jsonText(call.args)}`].filter(Boolean).join(' ');
  }
  if (content.functionResponse && typeof content.functionResponse === 'object') {
    const response = content.functionResponse;
    return [typeof response.name === 'string' && `工具结果 ${response.name}`,
      response.response !== undefined && jsonText(response.response)].filter(Boolean).join(' ');
  }
  if (content.type === 'image_url' || content.type === 'input_image' || content.type === 'image'
      || content.inlineData || content.inline_data || content.fileData || content.file_data) return '[图片或文件]';
  if (content.type === 'input_audio' || content.type === 'audio') return '[音频]';
  if (content.type === 'file' || content.type === 'input_file') return '[文件]';
  if (content.parts !== undefined) return messageText(content.parts);
  if (content.content !== undefined) return messageText(content.content);
  if (content.output !== undefined) return messageText(content.output);
  return '';
}

function toolCallText(message) {
  const calls = [];
  if (Array.isArray(message?.tool_calls)) calls.push(...message.tool_calls);
  if (message?.function_call && typeof message.function_call === 'object') calls.push(message.function_call);
  return calls.map((call) => messageText(call)).filter(Boolean).join('\n').trim();
}

function contentHasType(content, types) {
  if (Array.isArray(content)) return content.some((part) => contentHasType(part, types));
  if (!content || typeof content !== 'object') return false;
  if (typeof content.type === 'string' && types.has(content.type)) return true;
  if (types.has('functionCall') && content.functionCall !== undefined) return true;
  if (types.has('functionResponse') && content.functionResponse !== undefined) return true;
  if (content.parts !== undefined && contentHasType(content.parts, types)) return true;
  if (content.content !== undefined && contentHasType(content.content, types)) return true;
  return false;
}

function messageEntryText(message) {
  return [messageText(message?.content), toolCallText(message),
    typeof message?.output === 'string' ? message.output.trim() : '']
    .filter(Boolean).join('\n').trim();
}

function messageEntries(messages) {
  const entries = [];
  if (!Array.isArray(messages)) return entries;
  for (const message of messages) {
    if (!message || typeof message !== 'object') continue;
    let text = messageEntryText(message);
    if (!text && typeof message.text === 'string') text = message.text.trim();
    if (!text) continue;
    const role = contentHasType(message.content, new Set(['tool_result', 'function_call_output', 'computer_call_output']))
      ? 'tool' : (typeof message.role === 'string' ? message.role.toLowerCase() : 'user');
    entries.push({role, text});
  }
  return entries;
}

function buildPrompt(entries) {
  const normalized = [];
  for (const entry of Array.isArray(entries) ? entries : []) {
    if (!entry || typeof entry !== 'object') continue;
    const text = typeof entry.text === 'string' ? entry.text.trim() : '';
    if (!text) continue;
    normalized.push({role: typeof entry.role === 'string' ? entry.role : 'user', text});
  }
  if (!normalized.length) return '';
  if (normalized.length === 1 && !['system', 'developer'].includes(normalized[0].role)) {
    const chars = Array.from(normalized[0].text);
    return (chars.length > PROMPT_LIMIT ? chars.slice(-PROMPT_LIMIT) : chars).join('').trim();
  }
  const labels = {system: '系统', developer: '系统', user: '用户', assistant: '助手', model: '助手', tool: '工具结果', function: '工具结果'};
  const pieceFor = (entry) => `${labels[entry.role] ?? '用户'}: ${entry.text}`;
  const latestUserIndex = normalized.findLastIndex((entry) => entry.role === 'user');
  const selected = new Set();
  const rendered = new Map();
  let used = 0;
  const add = (index, force = false) => {
    if (index < 0 || selected.has(index)) return;
    const available = PROMPT_LIMIT - used - (selected.size ? 1 : 0);
    if (available <= 0) return;
    const entry = normalized[index];
    let piece = pieceFor(entry);
    let chars = Array.from(piece);
    if (force && entry.role === 'user' && Array.from(entry.text).length > PROMPT_LIMIT) {
      piece = Array.from(entry.text).slice(-Math.min(PROMPT_LIMIT, available)).join('');
      chars = Array.from(piece);
    }
    if (chars.length <= available) {
      selected.add(index);
      rendered.set(index, piece);
      used += chars.length + (selected.size > 1 ? 1 : 0);
      return;
    }
    if (force || selected.size === 0 || chars.length > available) {
      const clipped = chars.slice(-available).join('');
      selected.add(index);
      rendered.set(index, clipped);
      used += Array.from(clipped).length + (selected.size > 1 ? 1 : 0);
    }
  };
  if (latestUserIndex >= 0) add(latestUserIndex, true);
  for (let i = normalized.length - 1; i >= 0; i -= 1) add(i);
  return normalized.map((entry, index) => selected.has(index) ? (rendered.get(index) ?? pieceFor(entry)) : '')
    .filter(Boolean).join('\n').trim();
}

function promptFromMessages(messages) {
  return buildPrompt(messageEntries(messages));
}

function promptFromResponses(body) {
  const entries = [];
  if (typeof body.instructions === 'string' && body.instructions.trim()) {
    entries.push({role: 'system', text: body.instructions.trim()});
  }
  const input = body.input;
  if (typeof input === 'string') {
    if (input.trim()) entries.push({role: 'user', text: input.trim()});
  } else if (Array.isArray(input)) {
    for (const item of input) {
      if (typeof item === 'string') {
        if (item.trim()) entries.push({role: 'user', text: item.trim()});
        continue;
      }
      if (!item || typeof item !== 'object') continue;
      let text = messageEntryText(item);
      if (!text && item.type === 'function_call_output') text = messageText(item.output);
      if (!text && item.type === 'function_call') text = messageText(item);
      if (!text && item.type === 'reasoning') text = messageText(item.summary ?? item.content);
      if (!text) continue;
      const role = typeof item.role === 'string' ? item.role.toLowerCase()
        : ['function_call_output', 'tool_result', 'computer_call_output'].includes(item.type) ? 'tool'
          : ['function_call', 'tool_use'].includes(item.type) ? 'assistant' : 'user';
      entries.push({role, text});
    }
  }
  return buildPrompt(entries);
}

function promptFromAnthropic(body) {
  const entries = [];
  if (body.system !== undefined) {
    const system = messageText(body.system);
    if (system) entries.push({role: 'system', text: system});
  }
  entries.push(...messageEntries(body.messages));
  return buildPrompt(entries);
}

function promptFromGemini(body) {
  const entries = [];
  const system = body.systemInstruction ?? body.system_instruction;
  if (system !== undefined) {
    const text = messageText(system?.parts ?? system);
    if (text) entries.push({role: 'system', text});
  }
  if (Array.isArray(body.contents)) {
    for (const item of body.contents) {
      if (!item || typeof item !== 'object') continue;
      const parts = item.parts ?? item;
      const text = messageText(parts);
      if (!text) continue;
      const role = contentHasType(parts, new Set(['functionResponse'])) ? 'tool'
        : contentHasType(parts, new Set(['functionCall'])) ? 'assistant'
          : item.role === 'model' ? 'assistant' : (typeof item.role === 'string' ? item.role.toLowerCase() : 'user');
      entries.push({role, text});
    }
  }
  return buildPrompt(entries);
}

function pickReply(result) {
  for (const key of ['reply', 'text', 'display_text', 'speak_text']) {
    if (typeof result?.[key] === 'string' && result[key].trim()) return result[key].trim();
  }
  for (const key of ['display_texts', 'speak_texts', 'speak_text']) {
    if (Array.isArray(result?.[key])) {
      const text = result[key].filter((value) => typeof value === 'string' && value.trim()).join('\n').trim();
      if (text) return text;
    }
  }
  if (Array.isArray(result?.speak_texts)) {
    const text = result.speak_texts.filter((value) => typeof value === 'string' && value.trim()).join('\n').trim();
    if (text) return text;
  }
  return '';
}

function sseResponse(chunks, contentType = 'text/event-stream; charset=utf-8') {
  const encoder = new TextEncoder();
  let index = 0;
  const body = new ReadableStream({
    pull(controller) {
      if (index >= chunks.length) {
        controller.close();
        return;
      }
      controller.enqueue(encoder.encode(chunks[index++]));
    },
  });
  return new Response(body, {
    status: 200,
    headers: {
      'content-type': contentType,
      'cache-control': 'no-cache',
      connection: 'keep-alive',
      'x-accel-buffering': 'no',
    },
  });
}

function audioResponse(bytes, contentType = 'audio/mpeg') {
  return new Response(bytes, {
    status: 200,
    headers: {
      'content-type': contentType,
      'content-length': String(bytes.length),
      'cache-control': 'no-store',
    },
  });
}

function speechVoice(value) {
  if (typeof value !== 'string') return null;
  const key = value.trim().toLowerCase();
  return key ? (SPEECH_VOICE_ALIASES.get(key) || null) : null;
}

function chunkSpeechInput(text, limit = SPEECH_CHUNK_LIMIT) {
  const chars = Array.from(text);
  const chunks = [];
  let start = 0;
  while (start < chars.length) {
    while (start < chars.length && /\s/.test(chars[start])) start += 1;
    if (start >= chars.length) break;
    let end = Math.min(start + limit, chars.length);
    if (end < chars.length) {
      const floor = start + Math.max(1, Math.floor(limit / 2));
      for (let i = end - 1; i >= floor; i -= 1) {
        if (/[。！？!?；;，,、.\n ]/.test(chars[i])) {
          end = i + 1;
          break;
        }
      }
    }
    const piece = chars.slice(start, end).join('').trim();
    if (piece) chunks.push(piece);
    start = end;
  }
  return chunks;
}

function stripId3v2(bytes) {
  if (bytes.length < 10 || bytes[0] !== 0x49 || bytes[1] !== 0x44 || bytes[2] !== 0x33) return bytes;
  const size = ((bytes[6] & 0x7f) << 21) | ((bytes[7] & 0x7f) << 14) | ((bytes[8] & 0x7f) << 7) | (bytes[9] & 0x7f);
  const end = 10 + size + (bytes[5] & 0x10 ? 10 : 0);
  return end < bytes.length ? bytes.subarray(end) : bytes;
}

function usageFromText(prompt, content) {
  const promptTokens = Array.from(prompt).length;
  const completionTokens = Array.from(content).length;
  return {prompt_tokens: promptTokens, completion_tokens: completionTokens, total_tokens: promptTokens + completionTokens};
}

function anthropicErrorType(status, fallback) {
  if (status === 401) return 'authentication_error';
  if (status === 403) return 'permission_error';
  if (status === 404) return 'not_found_error';
  if (status === 413) return 'request_too_large';
  if (status === 429) return 'rate_limit_error';
  if (status === 529) return 'overloaded_error';
  if (status >= 500) return 'api_error';
  return fallback === 'upstream_error' ? 'api_error' : (fallback || 'invalid_request_error');
}

function geminiStatusName(status) {
  if (status === 401) return 'UNAUTHENTICATED';
  if (status === 403) return 'PERMISSION_DENIED';
  if (status === 404) return 'NOT_FOUND';
  if (status === 429) return 'RESOURCE_EXHAUSTED';
  if (status >= 500) return 'INTERNAL';
  return 'INVALID_ARGUMENT';
}

function protocolError(message, status = 400, type = 'invalid_request_error', code = '', protocol = 'openai') {
  if (protocol === 'anthropic') {
    return jsonResponse({type: 'error', error: {type: anthropicErrorType(status, type), message}}, status);
  }
  if (protocol === 'gemini') {
    return jsonResponse({error: {code: status, message, status: geminiStatusName(status)}}, status);
  }
  return jsonResponse({error: {message, type, param: null, code}}, status);
}

function streamChatResponse({id, created, model, content, usage, includeUsage}) {
  const chunk = (delta, finishReason, extra = {}) => ({
    id, object: 'chat.completion.chunk', created, model,
    choices: [{index: 0, delta, finish_reason: finishReason}],
    ...extra,
  });
  return sseResponse([
    `data: ${JSON.stringify(chunk({role: 'assistant'}, null))}\n\n`,
    `data: ${JSON.stringify(chunk({content}, null))}\n\n`,
    `data: ${JSON.stringify(chunk({}, 'stop'))}\n\n`,
    ...(includeUsage ? [`data: ${JSON.stringify({id, object: 'chat.completion.chunk', created, model, choices: [], usage})}\n\n`] : []),
    'data: [DONE]\n\n',
  ]);
}

function responsesObject({id, created, model, content, usage, status = 'completed'}) {
  const itemId = `msg_${randomUUID()}`;
  const message = {
    id: itemId, type: 'message', status: 'completed', role: 'assistant',
    content: [{type: 'output_text', text: content, annotations: [], logprobs: []}],
  };
  return {
    id, object: 'response', created_at: created, status, error: null, incomplete_details: null,
    instructions: null, max_output_tokens: null, model, output: [message], output_text: content,
    parallel_tool_calls: false, previous_response_id: null, reasoning: {effort: null, summary: null},
    store: false, temperature: 1, text: {format: {type: 'text'}}, tool_choice: 'auto', tools: [],
    top_p: 1, truncation: 'disabled',
    usage: {
      input_tokens: usage.prompt_tokens,
      input_tokens_details: {cached_tokens: 0},
      output_tokens: usage.completion_tokens,
      output_tokens_details: {reasoning_tokens: 0},
      total_tokens: usage.total_tokens,
    },
  };
}

function streamResponsesResponse({id, created, model, content, usage}) {
  const itemId = `msg_${randomUUID()}`;
  const baseResponse = responsesObject({id, created, model, content, usage});
  const inProgress = {...baseResponse, status: 'in_progress', output: [], output_text: '', usage: null};
  const itemPartial = {id: itemId, type: 'message', status: 'in_progress', role: 'assistant', content: []};
  const partEmpty = {type: 'output_text', text: '', annotations: [], logprobs: []};
  const itemDone = {id: itemId, type: 'message', status: 'completed', role: 'assistant',
    content: [{type: 'output_text', text: content, annotations: [], logprobs: []}]};
  const events = [
    ['response.created', {response: inProgress}],
    ['response.in_progress', {response: inProgress}],
    ['response.output_item.added', {output_index: 0, item: itemPartial}],
    ['response.content_part.added', {item_id: itemId, output_index: 0, content_index: 0, part: partEmpty}],
    ['response.output_text.delta', {item_id: itemId, output_index: 0, content_index: 0, delta: content, logprobs: []}],
    ['response.output_text.done', {item_id: itemId, output_index: 0, content_index: 0, text: content, logprobs: []}],
    ['response.content_part.done', {item_id: itemId, output_index: 0, content_index: 0,
      part: {type: 'output_text', text: content, annotations: [], logprobs: []}}],
    ['response.output_item.done', {output_index: 0, item: itemDone}],
    ['response.completed', {response: baseResponse}],
  ];
  return sseResponse(events.map(([name, payload], sequence_number) =>
    `event: ${name}\ndata: ${JSON.stringify({type: name, sequence_number, ...payload})}\n\n`));
}

function anthropicMessage({id, model, content, usage}) {
  return {
    id, type: 'message', role: 'assistant', model,
    content: [{type: 'text', text: content}],
    stop_reason: 'end_turn', stop_sequence: null,
    usage: {input_tokens: usage.prompt_tokens, output_tokens: usage.completion_tokens},
  };
}

function streamAnthropicResponse({id, model, content, usage}) {
  const startMessage = {...anthropicMessage({id, model, content, usage}), content: [], stop_reason: null, usage: {input_tokens: usage.prompt_tokens, output_tokens: 0}};
  const events = [
    ['message_start', {message: startMessage}],
    ['content_block_start', {index: 0, content_block: {type: 'text', text: ''}}],
    ['content_block_delta', {index: 0, delta: {type: 'text_delta', text: content}}],
    ['content_block_stop', {index: 0}],
    ['message_delta', {delta: {stop_reason: 'end_turn', stop_sequence: null}, usage: {output_tokens: usage.completion_tokens}}],
    ['message_stop', {}],
  ];
  return sseResponse(events.map(([name, payload]) => `event: ${name}\ndata: ${JSON.stringify({type: name, ...payload})}\n\n`));
}

function geminiResponse({model, content, usage}) {
  return {
    candidates: [{content: {role: 'model', parts: [{text: content}]}, finishReason: 'STOP', index: 0}],
    usageMetadata: {
      promptTokenCount: usage.prompt_tokens,
      candidatesTokenCount: usage.completion_tokens,
      totalTokenCount: usage.total_tokens,
    },
    modelVersion: model,
  };
}

function normalizeModelConfig(value) {
  if (typeof value === 'string') return {defaultModel: value, modelIds: [value]};
  const defaultModel = typeof value?.defaultModel === 'string' && value.defaultModel
    ? value.defaultModel : (Array.isArray(value?.modelIds) && value.modelIds[0] ? value.modelIds[0] : 'LX04');
  const source = Array.isArray(value?.modelIds) && value.modelIds.length ? value.modelIds : [defaultModel];
  const modelIds = [...new Set(source.filter((id) => typeof id === 'string' && id))];
  if (!modelIds.includes(defaultModel)) modelIds.unshift(defaultModel);
  return {defaultModel, modelIds};
}

function resolveRequestedModel(requested, config, {requireModel = false} = {}) {
  const raw = typeof requested === 'string' && requested.trim() ? requested.trim() : '';
  if (!raw && requireModel) return {raw, bare: null, missing: true};
  const selected = raw || config.defaultModel;
  const bare = selected.includes('/') ? selected.slice(selected.lastIndexOf('/') + 1) : selected;
  if (selected.includes('/') && !selected.startsWith(`${PROVIDER_ID}/`)) {
    return {raw: selected, bare: null};
  }
  return config.modelIds.includes(bare) ? {raw: selected, bare} : {raw: selected, bare: null};
}

function createProviderFetch(invoke, modelValue, speechDefaults = {}) {
  const config = normalizeModelConfig(modelValue);
  let queue = Promise.resolve();
  const chat = (text, modelId, signal, extra = {}) => {
    const pending = queue.then(() => invoke('chat', {text, model_id: modelId, ...extra}, {signal}));
    queue = pending.then(() => {}, () => {});
    return pending;
  };
  const runChat = async (prompt, modelId, protocol, signal) => {
    if (!prompt) {
      return {error: protocolError(
        protocol === 'anthropic' ? 'messages 中没有可发送给小爱的文本内容。'
          : protocol === 'gemini' ? 'contents 中没有可发送给小爱的文本内容。'
            : protocol === 'responses' ? 'input 中没有可发送给小爱的文本内容。'
              : 'messages 中没有可发送给小爱的文本内容。',
        400, 'invalid_request_error', 'empty_prompt', protocol)};
    }
    let result;
    try {
      result = await chat(prompt, modelId, signal);
    } catch (error) {
      return {error: protocolError(error?.message || '小爱 AIVS 请求失败。', 502, 'upstream_error', 'aivs_error', protocol)};
    }
    const content = pickReply(result);
    if (!content) {
      return {error: protocolError('小爱没有返回文本回复，请换一种说法重试。', 502, 'upstream_error', 'empty_reply', protocol)};
    }
    if (content === UPSTREAM_GENERIC_ERROR) {
      return {error: protocolError('小爱 AIVS 上游返回错误，请缩短消息后重试。', 502, 'upstream_error', 'aivs_upstream_error', protocol)};
    }
    return {content, prompt, usage: usageFromText(prompt, content)};
  };
  const models = () => config.modelIds.map((id) => ({id, object: 'model', created: 0, owned_by: PROVIDER_ID}));
  const anthropicModel = (id) => ({
    type: 'model', id, display_name: `小爱 ${id}`, created_at: '1970-01-01T00:00:00Z',
  });
  const geminiModel = (id) => ({
    name: `models/${id}`,
    baseModelId: id,
    version: 'v1beta',
    displayName: `小爱 ${id}`,
    description: '小爱 AIVS 文本模型',
    inputTokenLimit: PROMPT_LIMIT,
    outputTokenLimit: PROMPT_LIMIT,
    supportedGenerationMethods: ['generateContent', 'streamGenerateContent'],
  });
  return async function fetch(input, init) {
    let request;
    let url;
    try {
      request = input instanceof Request && init === undefined ? input : new Request(input, init);
      url = new URL(request.url);
    } catch {
      return protocolError('无效的 AIVS 协议请求。');
    }
    const method = request.method.toUpperCase();
    const path = url.pathname.replace(/\/+$/, '') || '/';
    const anthropicHeaders = request.headers.has('anthropic-version') || request.headers.has('x-api-key');
    const protocol = /\/messages(?:\/count_tokens)?$/.test(path) ? 'anthropic'
      : /:generateContent$|:streamGenerateContent$|\/v1beta\/models/.test(path) ? 'gemini'
        : /\/responses$/.test(path) ? 'responses'
          : anthropicHeaders && /\/v1\/models(?:\/|$)/.test(path) ? 'anthropic' : 'openai';
    const available = config.modelIds.join('、');
    const modelError = (raw) => protocolError(`模型 ${raw} 不受支持；可用模型：${available}`, 404,
      'invalid_request_error', 'model_not_found', protocol);
    const requiredModel = (requested) => {
      if (typeof requested === 'string' && requested.trim()) return null;
      return protocolError('请求必须提供 model。', 400, 'invalid_request_error', 'missing_model', protocol);
    };

    if (method === 'GET' && /\/models$/.test(path)) {
      if (/\/v1beta\/models$/.test(path)) {
        return jsonResponse({models: config.modelIds.map(geminiModel)});
      }
      if (anthropicHeaders) {
        const data = config.modelIds.map(anthropicModel);
        return jsonResponse({data, has_more: false, first_id: data[0]?.id ?? null, last_id: data.at(-1)?.id ?? null});
      }
      return jsonResponse({object: 'list', data: models()});
    }
    if (method === 'GET' && /\/models\/[^/]+$/.test(path) && !/\/v1beta\/models\//.test(path)) {
      const requested = decodeURIComponent(path.slice(path.lastIndexOf('/') + 1));
      const {bare} = resolveRequestedModel(requested, config);
      if (!bare) return modelError(requested);
      if (anthropicHeaders) return jsonResponse(anthropicModel(bare));
      return jsonResponse({id: bare, object: 'model', created: 0, owned_by: PROVIDER_ID});
    }
    if (method === 'GET' && path.includes('/v1beta/models/')) {
      const requested = decodeURIComponent(path.slice(path.lastIndexOf('/') + 1));
      const {bare} = resolveRequestedModel(requested, config);
      if (!bare) return modelError(requested);
      return jsonResponse(geminiModel(bare));
    }
    if (method !== 'POST') {
      return protocolError(`不支持的 AIVS 协议端点：${method} ${path}`, 404,
        'invalid_request_error', 'endpoint_not_supported', protocol);
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return protocolError('请求体必须是合法 JSON。', 400, 'invalid_request_error', 'invalid_json', protocol);
    }
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return protocolError('请求体必须是 JSON 对象。', 400, 'invalid_request_error', 'invalid_body', protocol);
    }
    const created = Math.floor(Date.now() / 1000);

    if (/\/audio\/speech$/.test(path)) {
      const missing = requiredModel(body.model);
      if (missing) return missing;
      const {raw, bare} = resolveRequestedModel(body.model, config, {requireModel: true});
      if (!bare) return modelError(raw);
      const input = typeof body.input === 'string' ? body.input.trim() : '';
      if (!input) {
        return protocolError('input 必须是非空字符串。', 400, 'invalid_request_error', 'empty_input', 'openai');
      }
      if (Array.from(input).length > SPEECH_INPUT_LIMIT) {
        return protocolError(`input 最多支持 ${SPEECH_INPUT_LIMIT} 个字符。`, 400, 'invalid_request_error', 'input_too_long', 'openai');
      }
      const format = typeof body.response_format === 'string' && body.response_format.trim()
        ? body.response_format.trim().toLowerCase() : 'mp3';
      if (format !== 'mp3' && format !== 'wav') {
        return protocolError('仅支持 response_format=mp3 或 wav（AIVS 实际输出 MP3 音频，客户端请按音频文件头识别）。',
          400, 'invalid_request_error', 'unsupported_response_format', 'openai');
      }
      if (body.speed !== undefined && (typeof body.speed !== 'number' || !Number.isFinite(body.speed) || body.speed < 0.25 || body.speed > 4)) {
        return protocolError('speed 必须在 0.25 到 4 之间。', 400, 'invalid_request_error', 'invalid_speed', 'openai');
      }
      const requestedVoice = typeof body.voice === 'string' ? body.voice.trim() : '';
      const configuredVoice = speechDefaults && typeof speechDefaults === 'object' && typeof speechDefaults.voice === 'string'
        ? speechDefaults.voice.trim() : '';
      let voice = null;
      if (requestedVoice) {
        voice = speechVoice(requestedVoice);
        if (!voice) {
          return protocolError('不支持该音色；可用音色：蜜糖(AiNiRobot)、茉莉(XiaoMi)、青葱(XiaoMi_M88)、泡芙(XiaoMi_xinran)。',
            400, 'invalid_request_error', 'invalid_voice', 'openai');
        }
      } else if (configuredVoice) {
        voice = speechVoice(configuredVoice);
      }
      const chunks = chunkSpeechInput(input);
      if (!chunks.length) {
        return protocolError('input 必须是非空字符串。', 400, 'invalid_request_error', 'empty_input', 'openai');
      }
      const parts = [];
      for (let index = 0; index < chunks.length; index += 1) {
        const args = {include_audio: true, ...(voice ? {voice} : {})};
        let result;
        try {
          result = await chat(`${SPEECH_PREFIX}${chunks[index]}`, bare, request.signal, args);
        } catch (error) {
          return protocolError(error?.message || '小爱 AIVS 语音合成失败。', 502, 'upstream_error', 'aivs_error', 'openai');
        }
        const encoded = typeof result?.audio_base64 === 'string' ? result.audio_base64 : '';
        let bytes = null;
        try { bytes = encoded ? Buffer.from(encoded, 'base64') : null; } catch { bytes = null; }
        if (!bytes?.length) {
          return protocolError('小爱没有返回语音音频，请换一种说法重试。', 502, 'upstream_error', 'empty_audio', 'openai');
        }
        parts.push(index === 0 ? bytes : stripId3v2(bytes));
      }
      return audioResponse(Buffer.concat(parts));
    }

    if (/\/chat\/completions$/.test(path)) {
      const missing = requiredModel(body.model);
      if (missing) return missing;
      const {raw, bare} = resolveRequestedModel(body.model, config, {requireModel: true});
      if (!bare) return modelError(raw);
      const outcome = await runChat(promptFromMessages(body.messages), bare, 'openai', request.signal);
      if (outcome.error) return outcome.error;
      const {content, prompt, usage} = outcome;
      const id = `chatcmpl-${randomUUID()}`;
      if (body.stream === true) {
        return streamChatResponse({id, created, model: raw, content, usage,
          includeUsage: body?.stream_options?.include_usage === true});
      }
      return jsonResponse({
        id, object: 'chat.completion', created, model: raw,
        choices: [{index: 0, message: {role: 'assistant', content}, finish_reason: 'stop'}],
        usage,
      });
    }

    if (/\/responses$/.test(path)) {
      const missing = requiredModel(body.model);
      if (missing) return missing;
      const {raw, bare} = resolveRequestedModel(body.model, config, {requireModel: true});
      if (!bare) return modelError(raw);
      const outcome = await runChat(promptFromResponses(body), bare, 'responses', request.signal);
      if (outcome.error) return outcome.error;
      const {content, usage} = outcome;
      const id = `resp_${randomUUID()}`;
      if (body.stream === true) {
        return streamResponsesResponse({id, created, model: raw, content, usage});
      }
      return jsonResponse(responsesObject({id, created, model: raw, content, usage}));
    }

    if (/\/messages\/count_tokens$/.test(path)) {
      const missing = requiredModel(body.model);
      if (missing) return missing;
      const {raw, bare} = resolveRequestedModel(body.model, config, {requireModel: true});
      if (!bare) return modelError(raw);
      const prompt = promptFromAnthropic(body);
      if (!prompt) return protocolError('messages 中没有可发送给小爱的文本内容。', 400, 'invalid_request_error', 'empty_prompt', 'anthropic');
      return jsonResponse({input_tokens: Array.from(prompt).length});
    }

    if (/\/messages$/.test(path)) {
      const missing = requiredModel(body.model);
      if (missing) return missing;
      const {raw, bare} = resolveRequestedModel(body.model, config, {requireModel: true});
      if (!bare) return modelError(raw);
      const outcome = await runChat(promptFromAnthropic(body), bare, 'anthropic', request.signal);
      if (outcome.error) return outcome.error;
      const {content, usage} = outcome;
      const id = `msg_${randomUUID()}`;
      if (body.stream === true) {
        return streamAnthropicResponse({id, model: raw, content, usage});
      }
      return jsonResponse(anthropicMessage({id, model: raw, content, usage}));
    }

    const geminiMatch = path.match(/\/models\/([^/:]+):(generateContent|streamGenerateContent)$/);
    if (geminiMatch) {
      const requested = decodeURIComponent(geminiMatch[1]);
      const {bare} = resolveRequestedModel(requested, config);
      if (!bare) return modelError(requested);
      const stream = geminiMatch[2] === 'streamGenerateContent' || url.searchParams.get('alt') === 'sse' || body.stream === true;
      const outcome = await runChat(promptFromGemini(body), bare, 'gemini', request.signal);
      if (outcome.error) return outcome.error;
      const payload = geminiResponse({model: bare, content: outcome.content, usage: outcome.usage});
      if (stream) return sseResponse([`data: ${JSON.stringify(payload)}\n\n`]);
      return jsonResponse(payload);
    }

    return protocolError(`不支持的 AIVS 协议端点：${method} ${path}`, 404,
      'invalid_request_error', 'endpoint_not_supported', protocol);
  };
}

function configureProvider(cfg, modelValue) {
  if (!cfg || typeof cfg !== 'object') return;
  const config = normalizeModelConfig(modelValue);
  cfg.provider ??= {};
  const existing = cfg.provider[PROVIDER_ID] && typeof cfg.provider[PROVIDER_ID] === 'object'
    ? cfg.provider[PROVIDER_ID] : {};
  const existingModels = existing.models && typeof existing.models === 'object' ? existing.models : {};
  const models = {};
  for (const id of config.modelIds) {
    models[id] = {
      name: `小爱 ${id}`,
      limit: {context: PROMPT_LIMIT, output: PROMPT_LIMIT},
      ...(existingModels[id] ?? {}),
      attachment: false,
      tool_call: false,
      reasoning: false,
      temperature: false,
      modalities: {input: ['text'], output: ['text']},
      also: [...PROTOCOL_ALSO],
      tag: VERIFIED_MODEL_IDS.has(id) ? '已验证' : (DEFAULT_MODEL_IDS.includes(id) ? '未验证' : '自定义'),
    };
  }
  cfg.provider[PROVIDER_ID] = {
    ...existing,
    name: existing.name ?? PROVIDER_NAME,
    npm: existing.npm ?? PROVIDER_NPM,
    api: existing.api ?? PROVIDER_API,
    models,
  };
}

function hasLoginSeed(status) {
  return status?.login_seed_exists === true || status?.seed_bundle_exists === true;
}

async function ensureLocalLogin(invoke) {
  let status;
  try { status = await invoke('status', {}); }
  catch { throw new Error('无法读取小爱 AIVS 状态，请检查本机 Python 和 SDK 配置后重试。'); }
  if (hasUsableCredentials(status)) return status;
  if (status?.logged_in !== true && !hasLoginSeed(status)) throw new Error(bridgeErrors.not_logged_in);

  const recover = async (action) => {
    try { await invoke(action, {}); } catch {}
    // The SDK may have changed local state before failing or timing out.
    try { status = await invoke('status', {}); } catch {}
    return hasUsableCredentials(status);
  };
  if (await recover('credentials-refresh')) return status;
  if (hasLoginSeed(status) && await recover('credentials-issue')) return status;
  throw new Error(`服务器已有授权但自动刷新或重新签发失败。请重试，或使用「${QR_LOGIN_LABEL}」「${PASSWORD_LOGIN_LABEL}」，也可在供应商登录页选择「${IMPORT_SEED_LABEL}」。`);
}

async function refreshProviderAuth(invoke, auth) {
  if (auth?.type !== 'oauth') return undefined;
  try {
    const result = await invoke('credentials-refresh', {});
    if (hasUsableCredentials(result?.after)) return oauthFieldsFromStatus(result.after, auth);
  } catch {}

  let status;
  try { status = await invoke('status', {}); }
  catch { throw new Error(REFRESH_RETRY); }
  // A failed refresh with usable SDK credentials leaves the host record as-is.
  if (hasUsableCredentials(status)) return undefined;
  if (hasLoginSeed(status)) {
    try {
      await invoke('credentials-issue', {});
      status = await invoke('status', {});
      if (hasUsableCredentials(status)) return oauthFieldsFromStatus(status, auth);
    } catch {}
    throw new Error(REFRESH_RETRY);
  }
  if (status?.logged_in !== true) {
    throw Object.assign(new Error('小爱账号登录已失效，请重新扫码或导入登录种子。'), {signIn: 'expired'});
  }
  throw new Error(REFRESH_RETRY);
}

function seedPromptArgs(input, directory) {
  const seed = typeof input === 'string' ? input.trim() : '';
  if (!seed) throw new Error('请粘贴登录种子 JSON 或填写种子文件路径。');
  const [, properties] = definitions.login_with_seed;
  if (!seed.startsWith('{')) {
    validate({seed_path: seed}, properties, ['seed_path']);
    return {seed_path: localPath(seed, directory)};
  }
  let parsed;
  try { parsed = JSON.parse(seed); }
  catch { throw new Error('登录种子 JSON 格式无效，请检查后重试。'); }
  const args = {};
  for (const key of ['service_token', 'user_id', 'miot_did']) {
    if (Object.hasOwn(parsed, key)) args[key] = key === 'user_id' && typeof parsed[key] === 'string' ? parsed[key].trim() : parsed[key];
  }
  validate(args, properties, ['service_token', 'user_id']);
  return args;
}

function createProviderAuth(invoke, modelValue, directory, qrOptions = {}) {
  const loginService = qrOptions.loginService;
  const loginError = qrOptions.loginServiceError
    || '服务器尚未配置浏览器登录页，请在插件选项中设置 loginPagePort 和 loginPageUrl 并重启插件。';
  const loginDeadlineMs = qrOptions.loginDeadlineMs ?? qrOptions.deadlineMs ?? 10 * 60 * 1000;
  const legacyQr = qrOptions.legacyQr === true;
  const speechDefaults = qrOptions.speechDefaults && typeof qrOptions.speechDefaults === 'object' ? qrOptions.speechDefaults : {};
  return {
    provider: PROVIDER_ID,
    single: true,
    refreshLead: 24 * 60 * 60 * 1000,
    rotating: true,
    async refresh(auth) {
      return refreshProviderAuth(invoke, auth);
    },
    methods: [{
      type: 'oauth',
      label: QR_LOGIN_LABEL,
      labels: {zh: QR_LOGIN_LABEL, 'zh-CN': QR_LOGIN_LABEL, en: 'Xiaomi account QR sign-in (browser)'},
      authorize(_inputs, ctx) {
        const signal = ctx?.signal ?? qrOptions.signal;
        if (loginService) {
          return startHostedLogin(loginService, {mode: 'qr', deadlineMs: loginDeadlineMs, signal, errorMessage: loginError});
        }
        if (legacyQr) return startQrLogin(invoke, {...qrOptions, signal});
        return {type: 'failed', error: loginError};
      },
    }, {
      type: 'oauth',
      label: PASSWORD_LOGIN_LABEL,
      labels: {zh: PASSWORD_LOGIN_LABEL, 'zh-CN': PASSWORD_LOGIN_LABEL, en: 'Xiaomi account password sign-in (browser)'},
      authorize(_inputs, ctx) {
        const signal = ctx?.signal ?? qrOptions.signal;
        if (!loginService) return {type: 'failed', error: loginError};
        return startHostedLogin(loginService, {mode: 'password', deadlineMs: loginDeadlineMs, signal, errorMessage: loginError});
      },
    }, {
      type: 'api',
      keyless: true,
      label: LOCAL_AUTH_LABEL,
      labels: {zh: LOCAL_AUTH_LABEL, 'zh-CN': LOCAL_AUTH_LABEL, en: 'Use existing server AIVS authorization'},
      async authorize() {
        try {
          const status = await ensureLocalLogin(invoke);
          return {type: 'success', ...oauthFieldsFromStatus(status)};
        } catch (error) {
          return {type: 'failed', error: error.message};
        }
      },
    }, {
      type: 'api',
      label: IMPORT_SEED_LABEL,
      labels: {zh: IMPORT_SEED_LABEL, 'zh-CN': IMPORT_SEED_LABEL, en: 'Import XiaoAi login seed'},
      prompts: [{type: 'password', key: 'seed',
        message: '粘贴登录种子 JSON（含 service_token、user_id，可选 miot_did）或填写种子文件路径'}],
      async authorize(inputs) {
        let args;
        try { args = seedPromptArgs(inputs?.seed, directory); }
        catch (error) { return {type: 'failed', error: error.message}; }
        try {
          await invoke('login-with-seed', args);
          const status = await invoke('status', {});
          if (hasUsableCredentials(status)) return {type: 'success', ...oauthFieldsFromStatus(status)};
        } catch {
          // Even a bridge failure must not expose any part of the seed input.
        }
        return {type: 'failed', error: '导入登录种子后未确认登录。请检查种子、SDK 配置和网络后重试。'};
      },
    }],
    async loader(getAuth) {
      const auth = await getAuth();
      if (!auth) return {};
      return {
        baseURL: PROVIDER_API,
        apiKey: typeof auth.key === 'string' && auth.key ? auth.key
          : typeof auth.access === 'string' && auth.access ? auth.access : LOCAL_AUTH_KEY,
        fetch: createProviderFetch(invoke, modelValue, speechDefaults),
      };
    },
  };
}

const PLUGIN_OPTION_KEYS = [
  ['voice', 'voice'],
  ['volume', 'volume'],
  ['asrLang', 'asr_lang'],
  ['asrVad', 'asr_vad'],
  ['asrPartialResult', 'asr_partial_result'],
  ['ttsLang', 'tts_lang'],
  ['ttsCodec', 'tts_codec'],
  ['ttsAudioType', 'tts_audio_type'],
  ['localeLang', 'locale_lang'],
  ['localeLocation', 'locale_location'],
  ['localeRegion', 'locale_region'],
];

function normalizePluginModels(config) {  const normalize = (value, label) => {
    if (typeof value !== 'string' || !new RegExp(modelPattern).test(value.trim())) {
      throw new Error(`插件选项 ${label} 中的型号须为 1–32 位字母、数字、下划线或连字符，以字母或数字开头。`);
    }
    return value.trim();
  };
  let modelIds = [...DEFAULT_MODEL_IDS];
  if (config.modelIds !== undefined) {
    if (!Array.isArray(config.modelIds) || !config.modelIds.length) {
      throw new Error('插件选项 modelIds 必须为非空型号数组。');
    }
    modelIds = config.modelIds.map((id) => normalize(id, 'modelIds'));
  }
  if (config.extraModels !== undefined) {
    if (!Array.isArray(config.extraModels)) throw new Error('插件选项 extraModels 必须为型号数组。');
    modelIds.push(...config.extraModels.map((id) => normalize(id, 'extraModels')));
  }
  const defaultModel = config.modelId !== undefined ? normalize(config.modelId, 'modelId') : 'LX04';
  modelIds = [...new Set(modelIds)];
  if (!modelIds.includes(defaultModel)) modelIds.unshift(defaultModel);
  return {defaultModel, modelIds};
}

function normalizeLoginConfig(config) {
  const hasPort = config.loginPagePort !== undefined && config.loginPagePort !== null;
  const hasUrl = config.loginPageUrl !== undefined && config.loginPageUrl !== null;
  if (!hasPort && !hasUrl) return null;
  if (hasPort !== hasUrl) throw new Error('插件选项 loginPagePort 与 loginPageUrl 需要同时配置。');
  if (!Number.isSafeInteger(config.loginPagePort) || config.loginPagePort < 1 || config.loginPagePort > 65535) {
    throw new Error('插件选项 loginPagePort 必须为 1–65535 的整数。');
  }
  if (typeof config.loginPageUrl !== 'string' || !config.loginPageUrl.trim()
      || config.loginPageUrl.length > 500 || /[\u0000-\u001f\u007f]/.test(config.loginPageUrl)) {
    throw new Error('插件选项 loginPageUrl 必须为有效的登录页地址。');
  }
  let url;
  try { url = new URL(config.loginPageUrl.trim()); }
  catch { throw new Error('插件选项 loginPageUrl 必须为有效的登录页地址。'); }
  if (url.username || url.password || url.search || url.hash) {
    throw new Error('插件选项 loginPageUrl 不能包含账号、查询参数或锚点。');
  }
  const localHttp = url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if (url.protocol !== 'https:' && !localHttp) {
    throw new Error('插件选项 loginPageUrl 必须使用 HTTPS（本地测试可使用 localhost HTTP）。');
  }
  return {port: config.loginPagePort, publicUrl: url.href.replace(/\/+$/, '')};
}

// Magpie's plugin host calls every function exported by the entry module, so
// keep helpers off the module's export list and expose them to tests via an object.
const testHelpers = {
  createTools, findPython, promptFromMessages, promptFromResponses, promptFromAnthropic, promptFromGemini,
  createProviderFetch, configureProvider, createProviderAuth, normalizeModelConfig, normalizePluginModels,
  normalizeLoginConfig, bridgeResult, cacheDiscovery, runProcess, PROVIDER_ID, PROVIDER_API, PROVIDER_NPM,
};
export {testHelpers as __test};

export default async function plugin(input, options = {}) {
  const config = options && typeof options === 'object' ? options : {};
  for (const key of ['pythonPath', 'sdkPath', 'dataDir']) {
    if (config[key] !== undefined && (typeof config[key] !== 'string' || !config[key].trim() || config[key].includes('\0'))) {
      throw new Error(`插件选项 ${key} 必须为本地路径。`);
    }
  }
  const modelSelection = normalizePluginModels(config);
  const loginConfig = normalizeLoginConfig(config);
  const defaults = {model_id: modelSelection.defaultModel};
  for (const [optionKey, bridgeKey] of PLUGIN_OPTION_KEYS) {
    if (config[optionKey] !== undefined && config[optionKey] !== null) defaults[bridgeKey] = config[optionKey];
  }
  validate(defaults, dialogue, []);
  if (config.timeoutMs !== undefined && (!Number.isSafeInteger(config.timeoutMs) || config.timeoutMs <= 0)) {
    throw new Error('插件选项 timeoutMs 必须为正整数。');
  }
  const env = {...process.env, PYTHONIOENCODING: 'utf-8', LX04_MAGPIE_DEFAULTS: JSON.stringify(defaults)};
  const dataDir = config.dataDir && resolve(config.dataDir);
  if (dataDir) env.LX04_AIVS_DATA = dataDir;
  const getSdk = cacheDiscovery(() => findSdk(config, env));
  const getPython = cacheDiscovery(() => findPython(config, env));
  const invoke = async (action, args, {signal, timeoutMs} = {}) => {
    const [sdk, python] = await Promise.all([getSdk(), getPython()]);
    const normalTimeout = {'chat': 55000, 'voice': 55000, 'login-with-seed': 45000, 'login-password': 45000}[action] ?? 25000;
    const argv = ['-B', bridgePath, '--sdk', sdk, ...(dataDir ? ['--data-dir', dataDir] : []), action];
    const output = await runProcess(python, argv, {env, signal,
      timeout: Math.min(config.timeoutMs ?? normalTimeout, timeoutMs ?? normalTimeout, normalTimeout),
      input: JSON.stringify({action, args})});
    return bridgeResult(output);
  };
  let loginService;
  let loginServiceError = '';
  if (loginConfig) {
    try {
      loginService = await ensureLoginServer({
        port: loginConfig.port,
        host: '0.0.0.0',
        publicUrl: loginConfig.publicUrl,
        createRuntime: async () => {
          const [sdk, python] = await Promise.all([getSdk(), getPython()]);
          return {python, sdk, dataDir: dataDir || '', env, cwd: pluginDir};
        },
      });
    } catch (error) {
      loginServiceError = '登录页面服务启动失败，请检查端口占用和服务器配置后重启插件。';
      console.error('[aivs-xiaoai] login page service failed:', error?.message || String(error));
    }
  }
  const tool = createTools(invoke, input?.client);
  return {
    tool,
    async config(cfg) {
      configureProvider(cfg, modelSelection);
    },
    auth: createProviderAuth(invoke, modelSelection, input?.directory, {loginService, loginServiceError, speechDefaults: defaults}),
  };
}
