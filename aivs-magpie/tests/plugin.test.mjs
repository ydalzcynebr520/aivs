import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {mkdtemp, rm, stat} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {basename, dirname, join, resolve} from 'node:path';
import {PassThrough} from 'node:stream';
import {test} from 'node:test';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import plugin, {__test} from '../index.mjs';
const {
  createTools, findPython, promptFromMessages, promptFromResponses, promptFromAnthropic, promptFromGemini,
  createProviderFetch, createProviderAuth, normalizeLoginConfig, bridgeResult, cacheDiscovery, runProcess,
  PROVIDER_ID, PROVIDER_API, PROVIDER_NPM,
} = __test;

const directory = fileURLToPath(new URL('.', import.meta.url));
const pluginName = basename(resolve(directory, '..'));
const loginUrl = 'https://account.xiaomi.com/longPolling/login?ticket=fixture';
const validStatus = {
  logged_in: true,
  token_valid: true,
  access_token_sha256_prefix: 'a'.repeat(12),
  refresh_token_sha256_prefix: 'b'.repeat(12),
  expires_at: '2027-01-31T12:00:00Z',
};
const oauthFields = {
  access: 'a'.repeat(12), refresh: 'b'.repeat(12), expires: Date.parse('2027-01-31T12:00:00Z'),
  accountId: '小爱同学 AIVS', uid: PROVIDER_ID,
};
const signedIn = {type: 'success', ...oauthFields};
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=', 'base64');

function waiting(sessionId, url = loginUrl, image = png) {
  return {stage: 'waiting', session_id: sessionId, qr_png_base64: image.toString('base64'),
    login_url: url, expires_in: 90};
}

function qrMethod(invoke, options = {}) {
  return createProviderAuth(invoke, 'LX04', directory, {intervalMs: 10, deadlineMs: 3000,
    startupMs: 200, legacyQr: true, ...options}).methods[0];
}

function splitSse(text) {
  return text.trim().split('\n\n').map((block) => {
    const lines = block.split('\n');
    const event = lines.find((line) => line.startsWith('event: '))?.slice(7);
    const data = lines.filter((line) => line.startsWith('data: ')).map((line) => line.slice(6)).join('\n');
    return {event, data: data === '[DONE]' ? data : JSON.parse(data)};
  });
}

function probeEnvironment() {
  const env = {...process.env};
  delete env.LX04_MAGPIE_PYTHON;
  delete env.LX04_WEB_PYTHON;
  if (process.platform === 'win32' && env.LOCALAPPDATA && env.SystemRoot) {
    delete env.Path;
    env.PATH = [join(env.SystemRoot, 'System32'), env.SystemRoot,
      join(env.LOCALAPPDATA, 'Microsoft', 'WindowsApps')].join(';');
  }
  return env;
}

test('loads 12 strict tool schemas and leaves space for the host prefix', async () => {
  const {tool} = await plugin({}, null);
  assert.deepEqual(Object.keys(tool), ['status', 'models', 'voices', 'chat', 'voice', 'credentials_refresh',
    'credentials_issue', 'logout', 'login_with_seed', 'login_qr_start', 'login_qr_poll', 'login_qr_cancel']);
  for (const [name, entry] of Object.entries(tool)) {
    assert.match(`${pluginName}_${name}`, /^[A-Za-z0-9_-]+$/);
    assert.ok(`${pluginName}_${name}`.length <= 48);
    assert.match(entry.description, /[\p{Script=Han}]/u);
    assert.equal(entry.args.type, 'object');
    assert.equal(entry.args.additionalProperties, false);
    assert.equal(typeof entry.execute, 'function');
  }
  assert.deepEqual(tool.chat.args.required, ['text']);
  assert.equal(tool.voice.args.oneOf.length, 3);
  assert.equal(tool.logout.args.properties.confirm.const, true);
  await assert.rejects(plugin({}, {timeoutMs: -1}), /timeoutMs/);
});

test('registers the AIVS provider, renewal hook and four ordered sign-in methods', async () => {
  const hooks = await plugin({}, null);
  const config = {provider: {}};
  await hooks.config(config);
  const provider = config.provider[PROVIDER_ID];
  assert.equal(provider.name, '小爱同学 AIVS');
  assert.equal(provider.npm, PROVIDER_NPM);
  assert.equal(provider.api, PROVIDER_API);
  assert.deepEqual(Object.keys(provider.models), ['LX04', 'LX05', 'LX06', 'L05B', 'L06A', 'L07A', 'X08A', 'S12', 'X10A']);
  assert.equal(provider.models.LX04.name, '小爱 LX04');
  assert.equal(provider.models.LX04.limit.context, 200);
  assert.equal(provider.models.LX04.limit.output, 200);
  assert.equal(provider.models.LX04.tool_call, false);
  assert.equal(provider.models.LX04.attachment, false);
  assert.equal(provider.models.LX04.temperature, false);
  assert.equal(provider.models.LX04.tag, '已验证');
  assert.equal(provider.models.LX05.tag, '未验证');
  assert.deepEqual(provider.models.LX04.modalities, {input: ['text'], output: ['text']});
  assert.deepEqual(provider.models.LX04.also, ['@ai-sdk/openai', '@ai-sdk/anthropic', '@ai-sdk/google']);
  assert.equal(hooks.auth.provider, PROVIDER_ID);
  assert.equal(hooks.auth.single, true);
  assert.equal(hooks.auth.rotating, true);
  assert.equal(hooks.auth.refreshLead, 24 * 60 * 60 * 1000);
  assert.equal(typeof hooks.auth.refresh, 'function');
  assert.deepEqual(hooks.auth.methods.map(({type, label}) => [type, label]), [
    ['oauth', '小米账号扫码登录（浏览器）'],
    ['oauth', '小米账号密码登录（浏览器）'],
    ['api', '使用服务器已有小爱 AIVS 授权'],
    ['api', '导入小爱登录种子'],
  ]);
  assert.equal(hooks.auth.methods[1].keyless, undefined);
  assert.equal(hooks.auth.methods[1].prompts, undefined);
  assert.equal(hooks.auth.methods[2].keyless, true);
  for (const method of hooks.auth.methods) {
    assert.ok(method.labels.en);
    assert.ok(method.labels.zh);
  }
  assert.equal(hooks.auth.methods[3].prompts.length, 1);
  const [prompt] = hooks.auth.methods[3].prompts;
  assert.equal(prompt.type, 'password');
  assert.equal(prompt.key, 'seed');
});

test('plugin options publish configured models and speech defaults', async () => {
  const hooks = await plugin({}, {
    modelId: 'LX05', modelIds: ['LX05', 'LX06'], extraModels: ['MY_TEST'],
    voice: '茉莉', volume: 70, asrLang: 'en-US', asrVad: true, asrPartialResult: true,
    ttsLang: 'en-US', ttsCodec: 'MP3', ttsAudioType: 'STREAM',
    localeLang: 'zh-CN', localeLocation: 'CN', localeRegion: 'MAINLAND',
  });
  const config = {provider: {}};
  await hooks.config(config);
  assert.deepEqual(Object.keys(config.provider[PROVIDER_ID].models), ['LX05', 'LX06', 'MY_TEST']);
  assert.equal(config.provider[PROVIDER_ID].models.MY_TEST.tag, '自定义');
  await assert.rejects(plugin({}, {modelIds: []}), /modelIds/u);
  await assert.rejects(plugin({}, {modelIds: ['bad id']}), /型号/u);
  await assert.rejects(plugin({}, {extraModels: 'LX07'}), /extraModels/u);
  await assert.rejects(plugin({}, {asrLang: 'invalid language'}), /参数 asr_lang/u);
  await assert.rejects(plugin({}, {volume: 101}), /参数 volume/u);
  assert.equal(normalizeLoginConfig({loginPagePort: 3488, loginPageUrl: 'https://magpie.example.com/aivs-login/'}).publicUrl,
    'https://magpie.example.com/aivs-login');
  await assert.rejects(plugin({}, {loginPagePort: 3488}), /同时配置/u);
  await assert.rejects(plugin({}, {loginPageUrl: 'https://magpie.example.com/aivs-login'}), /同时配置/u);
  await assert.rejects(plugin({}, {loginPagePort: 3488, loginPageUrl: 'http://magpie.example.com/aivs-login'}), /HTTPS/u);
});

test('keyless provider auth accepts valid local credentials and loader returns protocol fetch', async () => {
  const calls = [];
  const auth = createProviderAuth(async (action, args) => {
    calls.push([action, args]);
    return validStatus;
  }, 'LX04');
  assert.deepEqual(await auth.methods[2].authorize(), signedIn);
  assert.deepEqual(calls, [['status', {}]]);
  const options = await auth.loader(async () => ({type: 'api', key: 'stored-key'}));
  assert.equal(options.baseURL, PROVIDER_API);
  assert.equal(options.apiKey, 'stored-key');
  assert.equal(typeof options.fetch, 'function');
  assert.equal((await auth.loader(async () => ({type: 'oauth', ...oauthFields}))).apiKey, oauthFields.access);
  assert.deepEqual(await auth.loader(async () => null), {});
});

test('keyless provider auth refreshes seed-only, expired, and legacy bundle states', async () => {
  for (const initial of [{logged_in: false, login_seed_exists: true}, {logged_in: true, token_valid: false},
    {seed_bundle_exists: true}]) {
    let status = initial;
    const calls = [];
    const auth = createProviderAuth(async (action) => {
      calls.push(action);
      if (action === 'status') return status;
      if (action === 'credentials-refresh') status = validStatus;
      return {};
    }, 'LX04');
    assert.deepEqual(await auth.methods[2].authorize(), signedIn);
    assert.deepEqual(calls, ['status', 'credentials-refresh', 'status']);
  }
});

test('keyless provider auth reissues after a failed refresh when a seed exists', async () => {
  let status = {logged_in: true, token_valid: false, login_seed_exists: true};
  const calls = [];
  const auth = createProviderAuth(async (action) => {
    calls.push(action);
    if (action === 'status') return status;
    if (action === 'credentials-refresh') throw new Error('fixture refresh failure');
    if (action === 'credentials-issue') status = validStatus;
    return {};
  }, 'LX04');
  assert.deepEqual(await auth.methods[2].authorize(), signedIn);
  assert.deepEqual(calls, ['status', 'credentials-refresh', 'status', 'credentials-issue', 'status']);
});

test('keyless provider auth distinguishes absent and unusable authorization', async () => {
  const none = [];
  const missing = createProviderAuth(async (action) => {
    none.push(action);
    return {logged_in: false};
  }, 'LX04');
  const denied = await missing.methods[2].authorize();
  assert.equal(denied.type, 'failed');
  assert.match(denied.error, /请先登录小米账号.*小米账号密码登录/u);
  assert.deepEqual(none, ['status']);

  const calls = [];
  const cached = createProviderAuth(async (action) => {
    calls.push(action);
    if (action !== 'status') throw new Error('fixture-sensitive-detail');
    return {logged_in: true};
  }, 'LX04');
  const unusable = await cached.methods[2].authorize();
  assert.equal(unusable.type, 'failed');
  assert.match(unusable.error, /服务器已有授权.*自动刷新/u);
  assert.doesNotMatch(unusable.error, /fixture-sensitive-detail/u);
  assert.deepEqual(calls, ['status', 'credentials-refresh', 'status']);
});

test('provider seed prompt accepts JSON and relative paths without returning the seed', async () => {
  const calls = [];
  const token = 'fixture-private-token';
  const auth = createProviderAuth(async (action, args) => {
    calls.push([action, args]);
    return action === 'status' ? validStatus : {};
  }, 'LX04', directory);
  const [json, path] = [
    await auth.methods[3].authorize({seed: `  ${JSON.stringify({service_token: token, user_id: ' 123 ', miot_did: '456'})} `}),
    await auth.methods[3].authorize({seed: ' fixtures/seed.json '}),
  ];
  assert.deepEqual(json, signedIn);
  assert.deepEqual(path, json);
  assert.doesNotMatch(JSON.stringify(json), /fixture-private-token/u);
  assert.deepEqual(calls, [['login-with-seed', {service_token: token, user_id: '123', miot_did: '456'}],
    ['status', {}], ['login-with-seed', {seed_path: join(directory, 'fixtures', 'seed.json')}], ['status', {}]]);
});

test('provider seed prompt rejects empty, malformed, and invalid seeds without disclosure', async () => {
  const token = 'fixture-private-token';
  let calls = 0;
  const auth = createProviderAuth(async () => { calls++; throw new Error(token); }, 'LX04', directory);
  for (const seed of [' ', `{${token}`, JSON.stringify({service_token: token}),
    JSON.stringify({service_token: 1, user_id: '123'}), JSON.stringify({service_token: token, user_id: 123}),
    JSON.stringify({service_token: 'x'.repeat(16385), user_id: '123'}),
    JSON.stringify({service_token: token, user_id: 'x'.repeat(129)}),
    JSON.stringify({service_token: token, user_id: '123', miot_did: 'xxx'}), 'https://example.invalid/seed']) {
    const result = await auth.methods[3].authorize({seed});
    assert.equal(result.type, 'failed');
    assert.match(result.error, /[\p{Script=Han}]/u);
    assert.doesNotMatch(result.error, /fixture-private-token/u);
  }
  assert.equal(calls, 0);
  const failing = await auth.methods[3].authorize({seed: JSON.stringify({service_token: token, user_id: '123'})});
  assert.equal(failing.type, 'failed');
  assert.doesNotMatch(failing.error, /fixture-private-token/u);
  assert.equal(calls, 1);
});

test('OAuth renewal stores the refreshed fingerprints and ignores legacy API records', async () => {
  const calls = [];
  const auth = createProviderAuth(async (action, args) => {
    calls.push([action, args]);
    return {after: {...validStatus, access_token: 'fixture-private-token'}};
  }, 'LX04');
  assert.equal(await auth.refresh({type: 'api', key: 'aivs-local'}), undefined);
  assert.deepEqual(calls, []);
  assert.deepEqual(await auth.refresh({type: 'oauth', access: 'old-access', refresh: 'old-refresh', expires: 1}), oauthFields);
  assert.deepEqual(calls, [['credentials-refresh', {}]]);
});

test('OAuth renewal keeps usable credentials or reissues from either local seed format', async () => {
  for (const seed of ['login_seed_exists', 'seed_bundle_exists', null]) {
    const calls = [];
    let status = seed ? {logged_in: false, [seed]: true} : validStatus;
    const auth = createProviderAuth(async (action) => {
      calls.push(action);
      if (action === 'status') return status;
      if (action === 'credentials-refresh') throw new Error('fixture-private-detail');
      if (action === 'credentials-issue') status = validStatus;
      return {};
    }, 'LX04');
    assert.deepEqual(await auth.refresh({type: 'oauth', expires: 1}), seed ? oauthFields : undefined);
    assert.deepEqual(calls, seed ? ['credentials-refresh', 'status', 'credentials-issue', 'status'] : ['credentials-refresh', 'status']);
  }
});

test('OAuth renewal distinguishes removed authorization from retryable failures', async () => {
  const stored = {type: 'oauth', ...oauthFields};
  for (const status of [{logged_in: true, token_valid: false}, {logged_in: false, login_seed_exists: true}, null,
    {logged_in: false}]) {
    const auth = createProviderAuth(async (action) => {
      if (action === 'status' && status) return status;
      throw new Error('fixture-private-detail');
    }, 'LX04');
    await assert.rejects(auth.refresh(stored), (error) => {
      assert.doesNotMatch(error.message, /fixture-private-detail/u);
      assert.equal(error.signIn, status?.logged_in === false && !status.login_seed_exists ? 'expired' : undefined);
      assert.match(error.message, error.signIn ? /重新扫码/u : /稍后重试/u);
      return true;
    });
  }
});

test('browser QR sign-in returns Xiaomi hosted URL, waits on server and returns OAuth fields', async () => {
  const actions = [];
  const aborter = new AbortController();
  let pollCount = 0;
  const method = qrMethod(async (action, args) => {
    actions.push([action, args]);
    if (action === 'login-qr-start') return waiting(args.session_id);
    if (action === 'login-qr-poll') {
      pollCount += 1;
      return pollCount >= 2 ? {stage: 'done', result: validStatus} : waiting(args.session_id);
    }
    return {};
  });
  const started = await method.authorize({}, {signal: aborter.signal});
  assert.equal(started.url, loginUrl);
  assert.equal(started.method, 'auto');
  assert.ok(started.instructions.includes('小米登录页'));
  assert.ok(!started.url.includes('127.0.0.1'));
  assert.equal(actions[0][0], 'login-qr-start');
  assert.match(actions[0][1].session_id, /^[a-f0-9]{32}$/);
  assert.deepEqual(await started.callback(), signedIn);
  assert.ok(pollCount >= 2);
  assert.ok(actions.slice(1).every(([action, args]) => action === 'login-qr-poll' && args.session_id === actions[0][1].session_id));
});

test('browser QR sign-in supports immediate completion, cancel and callback abort', async () => {
  const doneAuth = qrMethod(async (action) => action === 'login-qr-start' ? {stage: 'done', result: validStatus} : {});
  const immediate = await doneAuth.authorize({});
  assert.deepEqual(await immediate.callback(), signedIn);

  const cancelled = [];
  const method = qrMethod(async (action, args) => {
    cancelled.push(action);
    if (action === 'login-qr-start') return waiting(args.session_id);
    if (action === 'login-qr-poll') return waiting(args.session_id);
    return {};
  });
  const auth = await method.authorize({});
  const callbackAborter = new AbortController();
  const pending = auth.callback(undefined, {signal: callbackAborter.signal});
  callbackAborter.abort();
  assert.deepEqual(await pending, {type: 'failed', error: '登录已取消。'});
  await delay(5);
  assert.equal(cancelled.includes('login-qr-cancel'), true);
});

test('browser QR sign-in rejects missing or unsafe login URL and terminal worker errors', async () => {
  for (const payload of [
    waiting('0'.repeat(32), 'http://127.0.0.1:3488/'),
    waiting('0'.repeat(32), 'https://evil.example/login'),
    {...waiting('0'.repeat(32)), login_url: ''},
  ]) {
    const method = qrMethod(async (action, args) => action === 'login-qr-start' ? payload : waiting(args.session_id));
    const result = await method.authorize({});
    assert.match(result.error, /无法获取小米账号登录页地址/u);
  }
  for (const [stage, pattern] of [['expired', /已过期/u], ['error', /小米账号登录失败/u], ['idle', /已结束或被替换/u]]) {
    const actions = [];
    const method = qrMethod(async (action, args, {signal} = {}) => {
      actions.push(action);
      if (action === 'login-qr-start') return waiting(args.session_id);
      if (signal?.aborted) throw new Error('aborted');
      return {stage};
    });
    const started = await method.authorize({});
    const result = await started.callback();
    assert.equal(result.type, 'failed');
    assert.match(result.error, pattern);
    await delay(5);
    assert.equal(actions.includes('login-qr-cancel'), true);
  }
});

test('browser QR sign-in retries transient polls, honors deadline and handles start failure', async () => {
  let polls = 0;
  const method = qrMethod(async (action, args) => {
    if (action === 'login-qr-start') return waiting(args.session_id);
    if (action === 'login-qr-poll') {
      if (++polls === 1) throw new Error('temporary');
      return {stage: 'done', result: validStatus};
    }
    return {};
  });
  const started = await method.authorize({});
  assert.deepEqual(await started.callback(), signedIn);

  const failing = qrMethod(async () => { throw new Error('start failed'); });
  const failed = await failing.authorize({});
  assert.equal(failed.type, 'failed');
  assert.match(failed.error, /无法生成小米账号登录页/u);

  const actions = [];
  const slow = qrMethod(async (action, args) => {
    actions.push(action);
    if (action === 'login-qr-start') return waiting(args.session_id);
    if (action === 'login-qr-poll') return waiting(args.session_id);
    return {};
  }, {deadlineMs: 40});
  const timed = await slow.authorize({});
  const outcome = await timed.callback();
  assert.equal(outcome.type, 'failed');
  assert.match(outcome.error, /登录超时/u);
  await delay(5);
  assert.equal(actions.includes('login-qr-cancel'), true);
});

test('browser QR sign-in abort before session ID cancels a late start', async () => {
  const actions = [];
  const aborter = new AbortController();
  const method = qrMethod(async (action, args, {signal} = {}) => {
    actions.push(action);
    if (action === 'login-qr-start') {
      const sessionId = args.session_id;
      setTimeout(() => aborter.abort(), 5);
      await new Promise((resolve, reject) => {
        if (signal?.aborted) reject(new Error('aborted'));
        signal?.addEventListener('abort', () => reject(new Error('aborted')), {once: true});
      });
      return waiting(sessionId);
    }
    return {};
  });
  const result = await method.authorize({}, {signal: aborter.signal});
  assert.equal(result.type, 'failed');
  await delay(10);
  assert.equal(actions[0], 'login-qr-start');
  assert.equal(actions.includes('login-qr-cancel'), true);
});

test('hosted browser sign-in requires loginPagePort and loginPageUrl in plugin options', async () => {
  let calls = 0;
  const auth = createProviderAuth(async () => { calls += 1; return validStatus; }, 'LX04', directory);
  for (const index of [0, 1]) {
    const result = await auth.methods[index].authorize({});
    assert.equal(result.type, 'failed');
    assert.match(result.error, /loginPagePort 和 loginPageUrl/u);
  }
  assert.equal(calls, 0);
});

test('hosted browser sign-in passes its login page URL and deadline to the login service', async () => {
  const seen = [];
  const service = {
    createSession(mode, {deadlineMs}) {
      const id = 'c'.repeat(32);
      let resolveFinished;
      const session = {
        id, mode, state: 'pending', stage: mode === 'password' ? 'password' : 'idle',
        flow: {stage: mode === 'password' ? 'password' : 'idle'}, status: null, error: '',
        url: `https://magpie.example.com/aivs-login/?sid=${id}&mode=${mode}`,
        finished: new Promise((resolve) => { resolveFinished = resolve; }),
        resolveFinished,
      };
      seen.push({mode, deadlineMs, session});
      return session;
    },
    sessions: new Map(),
  };
  const auth = createProviderAuth(async () => { throw new Error('bridge should not be used for hosted sign-in'); },
    'LX04', directory, {loginService: service, loginDeadlineMs: 123456});
  for (const [index, mode] of [[0, 'qr'], [1, 'password']]) {
    const started = await auth.methods[index].authorize({});
    assert.equal(started.method, 'auto');
    assert.match(started.url, new RegExp(`https://magpie\\.example\\.com/aivs-login/\\?sid=${'c'.repeat(32)}&mode=${mode}`));
    assert.equal(typeof started.callback, 'function');
    assert.equal(typeof started.cancel, 'function');
    const record = seen.at(-1);
    assert.equal(record.mode, mode);
    assert.equal(record.deadlineMs, 123456);
    record.session.state = 'done';
    record.session.status = validStatus;
    record.session.resolveFinished();
    assert.deepEqual(await started.callback(), signedIn);
  }
});

test('provider fetch supports OpenAI chat, Responses, Anthropic Messages and Gemini protocols', async () => {
  const calls = [];
  const fetchAivs = createProviderFetch(async (action, args) => {
    calls.push([action, args]);
    return {reply: '在的，小爱在线'};
  }, {defaultModel: 'LX04', modelIds: ['LX04', 'LX05', 'LX06', 'L05B', 'L06A', 'L07A', 'X08A', 'S12', 'X10A']});
  const post = (path, body) => fetchAivs(`https://aivs.local${path}`, {
    method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body),
  });

  const models = await fetchAivs('https://aivs.local/v1/models');
  assert.equal(models.status, 200);
  assert.deepEqual((await models.json()).data.map(({id}) => id),
    ['LX04', 'LX05', 'LX06', 'L05B', 'L06A', 'L07A', 'X08A', 'S12', 'X10A']);
  const geminiModels = await fetchAivs('https://aivs.local/v1beta/models');
  assert.equal((await geminiModels.json()).models[0].name, 'models/LX04');

  const response = await post('/v1/chat/completions', {model: 'LX04', messages: [{role: 'user', content: '你好'}]});
  assert.equal(response.status, 200);
  const json = await response.json();
  assert.equal(json.object, 'chat.completion');
  assert.equal(json.choices[0].message.content, '在的，小爱在线');
  assert.equal(json.model, 'LX04');
  assert.ok(json.usage.total_tokens > 0);
  assert.deepEqual(calls[0], ['chat', {text: '你好', model_id: 'LX04'}]);

  await post('/v1/chat/completions', {model: 'aivs-xiaoai/LX06', messages: [{role: 'user', content: '换个型号'}]});
  assert.deepEqual(calls[1], ['chat', {text: '换个型号', model_id: 'LX06'}]);

  const stream = await post('/v1/chat/completions', {
    model: 'aivs-xiaoai/LX04', stream: true, stream_options: {include_usage: true},
    messages: [{role: 'system', content: '简短回答'}, {role: 'user', content: '你好'}],
  });
  assert.equal(stream.status, 200);
  assert.equal(stream.headers.get('content-type'), 'text/event-stream; charset=utf-8');
  const chatEvents = splitSse(await stream.text());
  assert.equal(chatEvents.at(-1).data, '[DONE]');
  assert.equal(chatEvents[1].data.choices[0].delta.content, '在的，小爱在线');
  assert.equal(chatEvents[2].data.choices[0].finish_reason, 'stop');
  assert.deepEqual(chatEvents[3].data.choices, []);
  assert.ok(chatEvents[3].data.usage.total_tokens > 0);
  assert.match(calls[2][1].text, /系统: 简短回答/);
  assert.match(calls[2][1].text, /用户: 你好/);

  const responses = await post('/v1/responses', {
    model: 'LX05', instructions: '保持简短', input: [{role: 'user', content: [{type: 'input_text', text: '你好'}]}],
  });
  assert.equal(responses.status, 200);
  const responseJson = await responses.json();
  assert.equal(responseJson.object, 'response');
  assert.equal(responseJson.output_text, '在的，小爱在线');
  assert.equal(responseJson.output[0].content[0].type, 'output_text');
  assert.equal(responseJson.output[0].content[0].text, '在的，小爱在线');
  assert.match(calls[3][1].text, /保持简短/);
  assert.equal(calls[3][1].model_id, 'LX05');
  const responsesStream = await post('/v1/responses', {model: 'LX05', input: '你好', stream: true});
  const responseEvents = splitSse(await responsesStream.text());
  assert.deepEqual(responseEvents.map(({event}) => event), [
    'response.created', 'response.in_progress', 'response.output_item.added', 'response.content_part.added',
    'response.output_text.delta', 'response.output_text.done', 'response.content_part.done',
    'response.output_item.done', 'response.completed',
  ]);
  assert.deepEqual(responseEvents.map(({data}) => data.sequence_number), [0, 1, 2, 3, 4, 5, 6, 7, 8]);
  assert.equal(responseEvents[4].data.delta, '在的，小爱在线');
  assert.equal(responseEvents[8].data.response.output_text, '在的，小爱在线');

  const anthropic = await post('/v1/messages', {
    model: 'LX04', max_tokens: 128, system: [{type: 'text', text: '系统提示'}],
    messages: [{role: 'user', content: [{type: 'text', text: '你好'}]}],
  });
  assert.equal(anthropic.status, 200);
  const anthropicJson = await anthropic.json();
  assert.equal(anthropicJson.type, 'message');
  assert.equal(anthropicJson.content[0].text, '在的，小爱在线');
  assert.equal(anthropicJson.stop_reason, 'end_turn');
  assert.match(calls[5][1].text, /系统提示/);
  const anthropicStream = await post('/v1/messages', {
    model: 'LX04', max_tokens: 128, messages: [{role: 'user', content: '你好'}], stream: true,
  });
  const anthropicEvents = splitSse(await anthropicStream.text());
  assert.deepEqual(anthropicEvents.map(({event}) => event), [
    'message_start', 'content_block_start', 'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop',
  ]);
  assert.equal(anthropicEvents[2].data.delta.text, '在的，小爱在线');
  const count = await post('/v1/messages/count_tokens', {model: 'LX04', messages: [{role: 'user', content: '你好'}]});
  assert.deepEqual(await count.json(), {input_tokens: 2});

  const gemini = await post('/v1beta/models/LX04:generateContent', {
    systemInstruction: {parts: [{text: '简短'}]}, contents: [{role: 'user', parts: [{text: '你好'}]}],
  });
  assert.equal(gemini.status, 200);
  const geminiJson = await gemini.json();
  assert.equal(geminiJson.candidates[0].content.parts[0].text, '在的，小爱在线');
  assert.match(calls[7][1].text, /简短/);
  const geminiStream = await post('/v1beta/models/LX04:streamGenerateContent?alt=sse', {
    contents: [{role: 'user', parts: [{text: '你好'}]}],
  });
  const geminiEvents = splitSse(await geminiStream.text());
  assert.equal(geminiEvents[0].data.candidates[0].content.parts[0].text, '在的，小爱在线');

  const bad = await post('/v1/chat/completions', {model: 'unknown', messages: [{role: 'user', content: 'hi'}]});
  assert.equal(bad.status, 404);
  assert.equal((await bad.json()).error.code, 'model_not_found');
  const anthropicBad = await post('/v1/messages', {model: 'unknown', messages: [{role: 'user', content: 'hi'}]});
  assert.equal(anthropicBad.status, 404);
  assert.equal((await anthropicBad.json()).type, 'error');
  assert.equal((await post('/v1/chat/completions', {model: 'LX04', messages: [{role: 'user', content: ' '}]})).status, 400);

  assert.equal(promptFromResponses({instructions: 'sys', input: 'hello'}), '系统: sys\n用户: hello');
  assert.equal(promptFromAnthropic({system: 'sys', messages: [{role: 'user', content: [{type: 'text', text: 'hi'}]}]}), '系统: sys\n用户: hi');
  assert.equal(promptFromGemini({systemInstruction: {parts: [{text: 'sys'}]}, contents: [{role: 'user', parts: [{text: 'hi'}]}]}), '系统: sys\n用户: hi');

  const longPrompt = promptFromMessages([
    {role: 'system', content: '系统提示'.repeat(200)},
    {role: 'user', content: '旧'.repeat(300)},
    {role: 'assistant', content: '答'.repeat(50)},
    {role: 'user', content: '新'.repeat(120)},
  ]);
  const promptChars = Array.from(longPrompt).length;
  assert.ok(promptChars <= 200, `prompt length ${promptChars} exceeds 200`);
  assert.ok(promptChars > 120);
  assert.match(longPrompt, /新{10}/);
  assert.ok(!longPrompt.includes('系统提示'));
  assert.equal(promptFromMessages([{role: 'user', content: '你好'}, {role: 'assistant', content: '在的'}, {role: 'user', content: '今天呢'}]), '用户: 你好\n助手: 在的\n用户: 今天呢');
});

test('provider fetch extracts structured tool items, enforces model selection, and exposes model details', async () => {
  const calls = [];
  const fetchAivs = createProviderFetch(async (action, args) => {
    calls.push([action, args]);
    return {reply: '已收到工具结果'};
  }, {defaultModel: 'LX04', modelIds: ['LX04']});
  const post = (path, body) => fetchAivs(`https://aivs.local${path}`, {
    method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body),
  });

  const detail = await fetchAivs('https://aivs.local/v1/models/LX04');
  assert.deepEqual(await detail.json(), {id: 'LX04', object: 'model', created: 0, owned_by: PROVIDER_ID});
  const missing = await post('/v1/chat/completions', {messages: [{role: 'user', content: 'hi'}]});
  assert.equal(missing.status, 400);
  assert.equal((await missing.json()).error.code, 'missing_model');
  const invalid = await post('/v1/responses', {model: 123, input: 'hi'});
  assert.equal(invalid.status, 400);
  assert.equal((await invalid.json()).error.code, 'missing_model');

  const chat = await post('/v1/chat/completions', {
    model: 'aivs-xiaoai/LX04',
    tools: [{type: 'function', function: {name: 'lookup', parameters: {type: 'object'}}}],
    tool_choice: 'auto', unknown_field: {ignored: true},
    messages: [
      {role: 'assistant', content: null, tool_calls: [{type: 'function', function: {name: 'lookup', arguments: '{"q":"天气"}'}}]},
      {role: 'tool', tool_call_id: 'call_1', content: [{type: 'text', text: '晴天'}]},
    ],
  });
  assert.equal(chat.status, 200);
  assert.match(calls[0][1].text, /调用工具 lookup/);
  assert.match(calls[0][1].text, /晴天/);

  const responses = await post('/v1/responses', {
    model: 'LX04',
    input: [
      {type: 'function_call', name: 'lookup', arguments: '{"q":"天气"}'},
      {type: 'function_call_output', call_id: 'call_1', output: {value: '晴天'}},
    ],
  });
  assert.equal(responses.status, 200);
  assert.match(calls[1][1].text, /lookup/);
  assert.match(calls[1][1].text, /晴天/);

  const anthropic = await post('/v1/messages', {
    model: 'LX04',
    messages: [{role: 'assistant', content: [{type: 'tool_use', name: 'lookup', input: {q: '天气'}}]},
      {role: 'user', content: [{type: 'tool_result', tool_use_id: 'x', content: [{type: 'text', text: '晴天'}]}]}],
  });
  assert.equal(anthropic.status, 200);
  assert.match(calls[2][1].text, /调用工具 lookup/);
  assert.match(calls[2][1].text, /晴天/);

  const gemini = await post('/v1beta/models/LX04:generateContent', {
    contents: [{role: 'user', parts: [{functionCall: {name: 'lookup', args: {q: '天气'}}},
      {functionResponse: {name: 'lookup', response: {value: '晴天'}}}]}],
  });
  assert.equal(gemini.status, 200);
  assert.match(calls[3][1].text, /lookup/);
  assert.match(calls[3][1].text, /晴天/);
});

test('provider fetch returns protocol-shaped errors for malformed JSON, empty prompts, and upstream failures', async () => {
  const fetchAivs = createProviderFetch(async () => { throw new Error('上游不可用'); }, {defaultModel: 'LX04', modelIds: ['LX04']});
  const badJson = await fetchAivs('https://aivs.local/v1/chat/completions', {
    method: 'POST', headers: {'content-type': 'application/json'}, body: '{bad',
  });
  assert.equal(badJson.status, 400);
  assert.equal((await badJson.json()).error.code, 'invalid_json');
  const emptyAnthropic = await fetchAivs('https://aivs.local/v1/messages', {
    method: 'POST', body: JSON.stringify({model: 'LX04', messages: []}),
  });
  assert.equal(emptyAnthropic.status, 400);
  assert.equal((await emptyAnthropic.json()).error.type, 'invalid_request_error');
  const upstream = await fetchAivs('https://aivs.local/v1/messages', {
    method: 'POST', body: JSON.stringify({model: 'LX04', messages: [{role: 'user', content: 'hi'}]}),
  });
  assert.equal(upstream.status, 502);
  assert.equal((await upstream.json()).error.type, 'api_error');
});

test('provider fetch implements OpenAI speech endpoint with voice aliases and chunked MP3 output', async () => {
  const calls = [];
  let counter = 0;
  const mp3 = (n) => Buffer.from([0xFF, 0xF3, 0x40, 0x00, n]);
  const fetchAivs = createProviderFetch(async (action, args) => {
    calls.push([action, args]);
    return {reply: 'ok', audio_base64: mp3(++counter).toString('base64'), audio_mime: 'audio/mpeg'};
  }, {defaultModel: 'LX04', modelIds: ['LX04']}, {voice: '泡芙'});
  const post = (body) => fetchAivs('https://aivs.local/v1/audio/speech', {
    method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body),
  });

  const res = await post({model: 'LX04', input: '你好世界', voice: 'alloy'});
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('content-type'), 'audio/mpeg');
  assert.deepEqual(Buffer.from(await res.arrayBuffer()), mp3(1));
  assert.deepEqual(calls[0], ['chat', {text: '跟我说：你好世界', model_id: 'LX04', include_audio: true, voice: 'XiaoMi'}]);

  const defaultVoice = await post({model: 'aivs-xiaoai/LX04', input: '静夜思'});
  assert.equal(defaultVoice.status, 200);
  assert.equal(calls[1][1].voice, 'XiaoMi_xinran');
  assert.equal(calls[1][1].model_id, 'LX04');

  calls.length = 0;
  counter = 0;
  const longText = '春夏秋冬。'.repeat(112) + '尾';
  const chunked = await post({model: 'LX04', input: longText, voice: '茉莉', response_format: 'mp3', speed: 1.1});
  assert.equal(chunked.status, 200);
  assert.ok(calls.length >= 3);
  for (const [, args] of calls) {
    assert.ok(Array.from(args.text).length <= 200);
    assert.match(args.text, /^跟我说：/);
    assert.equal(args.voice, 'XiaoMi');
    assert.equal(args.include_audio, true);
  }
  assert.equal(Buffer.from(await chunked.arrayBuffer()).length, calls.length * 5);

  const empty = await post({model: 'LX04', input: '   '});
  assert.equal(empty.status, 400);
  assert.equal((await empty.json()).error.code, 'empty_input');
  const wav = await post({model: 'LX04', input: '你好', voice: 'XiaoMi', response_format: 'wav'});
  assert.equal(wav.status, 200);
  assert.equal(wav.headers.get('content-type'), 'audio/mpeg');
  assert.ok((await wav.arrayBuffer()).byteLength > 0);
  const format = await post({model: 'LX04', input: '你好', response_format: 'opus'});
  assert.equal(format.status, 400);
  assert.equal((await format.json()).error.code, 'unsupported_response_format');
  const badVoice = await post({model: 'LX04', input: '你好', voice: 'not-a-voice'});
  assert.equal(badVoice.status, 400);
  assert.equal((await badVoice.json()).error.code, 'invalid_voice');
  const missing = await post({input: '你好'});
  assert.equal(missing.status, 400);
  assert.equal((await missing.json()).error.code, 'missing_model');

  const failing = createProviderFetch(async () => { throw new Error('上游不可用'); }, {defaultModel: 'LX04', modelIds: ['LX04']});
  const failed = await failing('https://aivs.local/v1/audio/speech', {
    method: 'POST', body: JSON.stringify({model: 'LX04', input: '你好'}),
  });
  assert.equal(failed.status, 502);
  assert.equal((await failed.json()).error.code, 'aivs_error');

  const silent = createProviderFetch(async () => ({reply: 'ok'}), {defaultModel: 'LX04', modelIds: ['LX04']});
  const noAudio = await silent('https://aivs.local/v1/audio/speech', {
    method: 'POST', body: JSON.stringify({model: 'LX04', input: '你好'}),
  });
  assert.equal(noAudio.status, 502);
  assert.equal((await noAudio.json()).error.code, 'empty_audio');
});

test('prompt budgeting preserves the latest user intent ahead of long tool round trips', () => {
  const prompt = promptFromMessages([
    {role: 'user', content: '请帮我查询明天北京的天气，并说明是否需要带伞。'},
    {role: 'assistant', content: [{type: 'tool_use', name: 'weather', input: {city: '北京', date: '明天'}}]},
    {role: 'tool', content: '工具返回：' + '降雨概率和风力详情 '.repeat(80)},
  ]);
  assert.match(prompt, /请帮我查询明天北京的天气/);
  assert.match(prompt, /降雨概率/);
  assert.ok(Array.from(prompt).length <= 200);

  const anthropicPrompt = promptFromAnthropic({
    messages: [
      {role: 'user', content: [{type: 'text', text: '请总结这份报告的结论'}]},
      {role: 'assistant', content: [{type: 'tool_use', name: 'read_report', input: {id: 'r1'}}]},
      {role: 'user', content: [{type: 'tool_result', tool_use_id: 'u1', content: [{type: 'text', text: '报告全文 '.repeat(100)}]}]},
    ],
  });
  assert.match(anthropicPrompt, /请总结这份报告的结论/);
  assert.ok(Array.from(anthropicPrompt).length <= 200);

  const responsesPrompt = promptFromResponses({input: [
    {type: 'message', role: 'user', content: [{type: 'input_text', text: '请比较这两个方案的成本'}]},
    {type: 'function_call', name: 'get_costs', arguments: '{"ids":[1,2]}'},
    {type: 'function_call_output', call_id: 'c1', output: '成本明细 '.repeat(100)},
  ]});
  assert.match(responsesPrompt, /请比较这两个方案的成本/);
  assert.ok(Array.from(responsesPrompt).length <= 200);

  const geminiPrompt = promptFromGemini({contents: [
    {role: 'user', parts: [{text: '请告诉我这个文件的标题'}]},
    {role: 'model', parts: [{functionCall: {name: 'read_file', args: {id: 'f1'}}}]},
    {role: 'user', parts: [{functionResponse: {name: 'read_file', response: {text: '文件内容 '.repeat(100)}}}]},
  ]});
  assert.match(geminiPrompt, /请告诉我这个文件的标题/);
  assert.ok(Array.from(geminiPrompt).length <= 200);

  assert.equal(promptFromMessages([
    {role: 'user', content: '你好'},
    {role: 'assistant', content: '在的'},
    {role: 'user', content: '今天呢'},
  ]), '用户: 你好\n助手: 在的\n用户: 今天呢');
});

test('gateway publishes configured models and returns structured protocol errors', async () => {
  const hooks = await plugin({}, {modelId: 'LX06', modelIds: ['LX06'], extraModels: ['LX07'],
    voice: '茉莉', volume: 70, asrLang: 'en-US', asrVad: true, asrPartialResult: true,
    ttsLang: 'zh-TW', ttsCodec: 'MP3', ttsAudioType: 'STREAM',
    localeLang: 'zh-CN', localeLocation: 'CN', localeRegion: 'MAINLAND'});
  const cfg = {provider: {[PROVIDER_ID]: {models: {LX06: {name: '自定义名称', tool_call: true}}}}};
  await hooks.config(cfg);
  assert.deepEqual(Object.keys(cfg.provider[PROVIDER_ID].models), ['LX06', 'LX07']);
  assert.equal(cfg.provider[PROVIDER_ID].models.LX06.name, '自定义名称');
  assert.equal(cfg.provider[PROVIDER_ID].models.LX06.tool_call, false);
  let calls = 0;
  let lastArgs;
  const fetchAivs = createProviderFetch(async (action, args) => {
    calls += 1;
    lastArgs = args;
    return {reply: ' ', speak_texts: []};
  }, {defaultModel: 'LX06', modelIds: ['LX06', 'LX07']});
  const models = await fetchAivs('https://aivs.local/v1/models');
  assert.deepEqual((await models.json()).data.map(({id}) => id), ['LX06', 'LX07']);
  const chat = (model, stream) => fetchAivs('https://aivs.local/v1/chat/completions', {
    method: 'POST', body: JSON.stringify({model, stream, messages: [{role: 'user', content: 'hi'}]}),
  });
  assert.equal((await chat('LX04')).status, 404);
  assert.equal(calls, 0);
  for (const stream of [false, true]) {
    const empty = await chat('aivs-xiaoai/LX06', stream);
    assert.equal(empty.status, 502);
    assert.deepEqual((await empty.json()).error, {type: 'upstream_error', code: 'empty_reply', param: null,
      message: '小爱没有返回文本回复，请换一种说法重试。'});
  }
});

test('rejects invalid parameters and URL input before starting the bridge', async () => {
  let calls = 0;
  const tools = createTools(async () => { calls++; return {}; });
  await assert.rejects(tools.chat.execute({text: ''}), /text/u);
  await assert.rejects(tools.chat.execute({text: '文'.repeat(201)}), /text/u);
  await assert.rejects(tools.chat.execute({text: 'hi', model_id: 'LX04\n'}), /model_id/u);
  await assert.rejects(tools.chat.execute({text: 'hi', volume: 1.5}), /1–100/u);
  await assert.rejects(tools.chat.execute({text: 'hi', asr_lang: 'bad lang'}), /参数 asr_lang/u);
  await assert.rejects(tools.chat.execute({text: 'hi', asr_vad: 'yes'}), /布尔/u);
  await assert.rejects(tools.chat.execute({text: 'hi', tts_codec: 'MP3/OGG'}), /参数 tts_codec/u);
  await assert.rejects(tools.chat.execute({text: 'hi', url: 'https://example.invalid/'}), /未知/u);
  await assert.rejects(tools.voice.execute({}), /只能/u);
  await assert.rejects(tools.voice.execute({wav_base64: 'AA==', pcm_base64: 'AAE='}), /只能/u);
  await assert.rejects(tools.voice.execute({wav_path: 'https://example.invalid/test.wav'}, {directory}), /本地/u);
  await assert.rejects(tools.voice.execute({wav_path: 'recording.wav'}), /会话目录/u);
  await assert.rejects(tools.login_with_seed.execute({seed_path: 'file:///some/path'}, {directory}), /本地/u);
  await assert.rejects(tools.login_with_seed.execute({service_token: 'fixture'}), /user_id/u);
  await assert.rejects(tools.logout.execute({confirm: false}), /confirm=true/u);
  await assert.rejects(tools.logout.execute({}), /confirm/u);
  assert.equal(calls, 0);
});

test('resolves the WAV and seed paths relative to ctx.directory', async () => {
  const tools = createTools(async (action, args) => ({action, ...args}));
  const wav = await tools.voice.execute({wav_path: 'fixture audio.wav'}, {directory});
  assert.equal(wav.wav_path, join(directory, 'fixture audio.wav'));
  const seed = await tools.login_with_seed.execute({seed_path: 'fixture.json'}, {directory});
  assert.equal(seed.seed_path, join(directory, 'fixture.json'));
  assert.equal(seed.action, 'login-with-seed');
});

test('queue serializes all calls and continues after an error', async () => {
  let active = 0;
  let release;
  const first = new Promise((resolve) => { release = resolve; });
  const order = [];
  const tools = createTools(async (action) => {
    assert.equal(++active, 1);
    order.push(action);
    try {
      if (action === 'status') {
        await first;
        throw new Error('fixture error');
      }
      return {action};
    } finally {
      active--;
    }
  });
  const results = Promise.allSettled([tools.status.execute(), tools.models.execute(), tools.voices.execute()]);
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.deepEqual(order, ['status']);
  release();
  assert.deepEqual((await results).map((item) => item.status), ['rejected', 'fulfilled', 'fulfilled']);
  assert.deepEqual(order, ['status', 'models', 'voices']);
});

test('returns binary audio and QR as content parts, away from summary JSON', async () => {
  const audio = 'YXVk';
  const qr = 'aVZCRw==';
  const tools = createTools(async (action) => action.startsWith('login-qr')
    ? {stage: 'waiting', session_id: '0'.repeat(32), qr_png_base64: qr, login_url: loginUrl, qr_tips: '扫码', expires_in: 42}
    : {reply: '你好', audio_base64: audio, audio_mime: 'audio/mpeg', audio_bytes: 3});
  assert.deepEqual(await tools.chat.execute({text: 'hi'}), {reply: '你好', audio_bytes: 3});
  const response = await tools.chat.execute({text: 'hi', include_audio: true});
  assert.deepEqual(response.content[1], {type: 'audio', data: audio, mimeType: 'audio/mpeg'});
  assert.deepEqual(JSON.parse(response.content[0].text), {reply: '你好', audio_bytes: 3});
  const image = await tools.login_qr_start.execute();
  assert.deepEqual(image.content[1], {type: 'image', data: qr, mimeType: 'image/png'});
  assert.equal(JSON.parse(image.content[0].text).expires_in, 42);
  assert.ok(!image.content[0].text.includes(qr));
  const remote = await tools.login_qr_start.execute();
  assert.ok(!Object.hasOwn(JSON.parse(remote.content[0].text), 'login_url'));
  assert.ok(!remote.content[0].text.includes('account.xiaomi.com'));
});

test('tool login, QR completion, and logout update Magpie provider auth', async () => {
  const calls = [];
  const actions = [];
  let qr = {stage: 'waiting'};
  let imported = false;
  const tools = createTools(async (action) => {
    actions.push(action);
    if (action === 'login-with-seed') return imported ? validStatus : {logged_in: false};
    if (action === 'login-qr-poll') return qr;
    if (action === 'status') return validStatus;
    return {logged_in: false};
  }, {auth: {
    set: async (...args) => calls.push(['set', ...args]),
    remove: async (...args) => calls.push(['remove', ...args]),
  }});
  const seed = {service_token: 'fixture-secret', user_id: 'fixture-user'};
  await tools.login_with_seed.execute(seed);
  await tools.login_qr_poll.execute();
  qr = {stage: 'done', result: {logged_in: false}};
  await tools.login_qr_poll.execute();
  assert.deepEqual(calls, []);
  imported = true;
  assert.deepEqual(await tools.login_with_seed.execute(seed), validStatus);
  qr = {stage: 'done', result: {logged_in: true, token_valid: true}};
  assert.deepEqual(await tools.login_qr_poll.execute(), qr);
  await tools.logout.execute({confirm: true});
  const path = {path: {id: 'aivs-xiaoai'}};
  const credential = {...path, body: {type: 'oauth', ...oauthFields}};
  assert.deepEqual(calls, [['set', credential], ['set', credential], ['remove', path]]);
  assert.deepEqual(actions, ['login-with-seed', 'login-qr-poll', 'login-qr-poll', 'login-with-seed',
    'login-qr-poll', 'status', 'logout']);
});

test('tool results survive rejected and thrown host auth updates', async () => {
  const tools = createTools(async (action) => action === 'logout' ? {logged_in: false} : validStatus, {auth: {
    async set() { throw new Error('fixture rejection'); },
    remove() { throw new Error('fixture exception'); },
  }});
  assert.deepEqual(await tools.login_with_seed.execute({service_token: 'fixture-secret', user_id: '123'}), validStatus);
  assert.deepEqual(await tools.logout.execute({confirm: true}), {logged_in: false});
});

test('bridge errors preserve local validation and hide unknown or upstream messages', () => {
  const reply = (kind, message) => JSON.stringify({ok: false, error: {kind, message}});
  assert.throws(() => bridgeResult(reply('invalid_args', '图形参数不合法。')), /图形参数不合法/u);
  assert.throws(() => bridgeResult(reply('login_failed', '小米账号或密码不正确。')), /小米账号或密码不正确/u);
  assert.throws(() => bridgeResult(reply('not_logged_in', 'fixture-private')), /请先登录小米账号.*小米账号密码登录/u);
  for (const kind of ['upstream', 'custom_error', undefined]) {
    assert.throws(() => bridgeResult(reply(kind, 'fixture-private')), {message: '小爱 AIVS 操作失败，请检查 SDK 配置、账号状态或网络。'});
  }
  assert.throws(() => bridgeResult(reply('timeout', 'fixture-private')), /超时/u);
});

test('discovery shares an in-progress promise and retries after rejection', async () => {
  let attempts = 0;
  const get = cacheDiscovery(async () => {
    if (++attempts === 1) throw new Error('fixture failure');
    return 'fixture-runtime';
  });
  const first = get();
  assert.strictEqual(get(), first);
  await assert.rejects(first, /fixture failure/);
  const retry = get();
  assert.notStrictEqual(retry, first);
  assert.strictEqual(get(), retry);
  assert.equal(await retry, 'fixture-runtime');
  assert.equal(attempts, 2);
});

test('subprocess errors settle without close and timeouts kill a running child', async () => {
  const child = new EventEmitter();
  child.stdin = new PassThrough();
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  const pending = runProcess('fixture', [], {timeout: 30000, spawnChild: () => child});
  child.emit('error', new Error('fixture-sensitive-detail'));
  await assert.rejects(pending, {message: '无法启动 Python 桥接。'});
  child.emit('close', 0);
  assert.equal(child.stdin.destroyed, true);

  const running = new EventEmitter();
  running.pid = 123;
  running.stdout = new PassThrough();
  running.stderr = new PassThrough();
  const signals = [];
  running.kill = (signal) => signals.push(signal);
  await assert.rejects(runProcess('fixture', [], {timeout: 20, spawnChild: () => running}), /调用超时/u);
  running.emit('close', null);
  assert.deepEqual(signals, ['SIGKILL']);
  assert.equal(running.stdout.destroyed, true);

  const aborter = new AbortController();
  const spawnChild = () => running;
  const aborted = runProcess('fixture', [], {timeout: 30000, signal: aborter.signal, spawnChild});
  aborter.abort();
  await assert.rejects(aborted, /调用已取消/u);
  assert.deepEqual(signals, ['SIGKILL', 'SIGKILL']);
  await assert.rejects(runProcess('fixture', [], {timeout: 30000, signal: aborter.signal,
    spawnChild: () => assert.fail('An aborted invocation must not spawn a child')}), /调用已取消/u);
});

test('finds a usable local Python, including the Windows fallback without host Python on PATH', async () => {
  const python = await findPython({pythonPath: join(directory, 'missing python.exe')}, probeEnvironment());
  assert.equal((await stat(python)).isFile(), true);
  if (process.platform === 'win32' && dirname(python).toLowerCase().includes('sandbox_runtime')) {
    assert.match(python, /Doubao[\\/]User Data[\\/]sandbox_runtime[\\/]bases[\\/]/i);
  }
});

test('host runtime can spawn the actual bridge and get status using an isolated directory', {timeout: 30000}, async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aivs magpie tests '));
  const names = ['LX04_AIVS_CLIENT_CONFIG', 'LX04_AIVS_CLIENT_SECRET', 'LX04_MAGPIE_DEFAULTS'];
  const former = Object.fromEntries(names.map((key) => [key, process.env[key]]));
  try {
    process.env.LX04_AIVS_CLIENT_CONFIG = join(dataDir, 'absent.json');
    process.env.LX04_AIVS_CLIENT_SECRET = '';
    const pythonPath = await findPython({}, probeEnvironment());
    const sdkPath = resolve(directory, '..', 'vendor');
    const {tool, auth} = await plugin({directory: dataDir}, {
      dataDir, pythonPath, sdkPath, modelId: 'LX05', volume: 60,
      asrLang: 'en-US', asrVad: true, ttsLang: 'zh-TW', ttsCodec: 'MP3', voice: '茉莉',
    });
    const status = await tool.status.execute();
    assert.equal(status.logged_in, false);
    assert.equal(status.seed_bundle_exists, false);
    assert.equal(status.default_model_id, 'LX05');
    assert.equal(status.default_volume, 60);
    assert.equal(status.default_asr_lang, 'en-US');
    assert.equal(status.default_asr_vad, true);
    assert.equal(status.default_tts_lang, 'zh-TW');
    assert.equal(status.default_voice, 'XiaoMi');
    assert.ok(!Object.hasOwn(status, 'state_path'));
    const modelInfo = await tool.models.execute();
    assert.equal(modelInfo.allow_custom, true);
    assert.equal(modelInfo.device_models.length, 9);
    assert.equal(modelInfo.speech_options.asr_lang, 'en-US');
    await assert.rejects(tool.chat.execute({text: 'fixture'}), /请先登录/u);
    const missingSeed = await auth.methods[3].authorize({seed: 'absent.json'});
    assert.match(missingSeed.error, /导入登录种子后未确认登录/u);
  } finally {
    for (const key of names) {
      if (former[key] === undefined) delete process.env[key];
      else process.env[key] = former[key];
    }
    await rm(dataDir, {recursive: true, force: true});
  }
});
