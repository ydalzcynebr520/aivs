import http from 'node:http';
import {existsSync, readFileSync} from 'node:fs';
import {createHash, randomBytes} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {spawn} from 'node:child_process';
import {resolve} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {hasUsableCredentials, oauthFieldsFromStatus} from './qr_login.mjs';

const serverPath = fileURLToPath(import.meta.url);
const workerPath = fileURLToPath(new URL('./login_worker.py', import.meta.url));
const pagePath = fileURLToPath(new URL('./login_page.html', import.meta.url));
const bridgePath = fileURLToPath(new URL('./bridge.py', import.meta.url));
const CODE_BUILD = (() => {
  const hash = createHash('sha256');
  for (const file of [serverPath, pagePath, workerPath, bridgePath]) {
    try { hash.update(readFileSync(file)); } catch { hash.update(file); }
  }
  return hash.digest('hex').slice(0, 20);
})();
const SESSION_ID = /^[a-f0-9]{32}$/;
const AIVS_TEXT_LIMIT = 200;
const AIVS_MODEL_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/;
const AIVS_VOICE_PATTERN = /^[\p{L}\p{N}_.-]{1,32}$/u;
const MAX_BODY_BYTES = 16 * 1024;
const MAX_CHAT_RESPONSE_BYTES = 20 * 1024 * 1024;
const MAX_SESSIONS = 32;
const WORKER_TIMEOUT_MS = 45000;
const SESSION_GRACE_MS = 60 * 1000;
const DEFAULT_DEADLINE_MS = 10 * 60 * 1000;
const QR_STAGES = new Set(['idle', 'waiting', 'qr_error', 'qr_expired']);
const PASSWORD_STAGES = new Set(['password', 'captcha', '2fa', '2fa_code_sent', 'action']);
const activeServers = new Map();

const QR_TEXT = '在浏览器中打开的登录页会显示二维码，请使用小米手机或平板的小米账号扫码；完成后会自动保存登录状态。';
const PASSWORD_TEXT = '在浏览器中打开的登录页输入小米账号和密码；如遇图形验证码或短信/邮箱二次验证，请按页面提示完成；完成后会自动保存登录状态。';

function json(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'Content-Length': Buffer.byteLength(body),
  });
  res.end(body);
}

function html(res, body) {
  res.writeHead(200, {
    'Content-Type': 'text/html; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
  });
  res.end(body);
}

function cleanText(value, limit) {
  if (typeof value !== 'string') return '';
  const text = value.trim();
  return text && text.length <= limit ? text : '';
}

function safeImageUrl(value, prefix, limit = 700 * 1024) {
  if (typeof value !== 'string' || value.length > limit || !value.startsWith(prefix)) return '';
  return value;
}

function safeActionUrl(value) {
  if (typeof value !== 'string' || !value || value.length > 4096) return '';
  try {
    const url = new URL(value);
    const host = url.hostname.toLowerCase();
    if (url.protocol !== 'https:' || !(host === 'xiaomi.com' || host.endsWith('.xiaomi.com'))) return '';
    return url.href;
  } catch {
    return '';
  }
}

function sanitizeFlow(flow) {
  if (!flow || typeof flow !== 'object') return {stage: 'password'};
  const stage = typeof flow.stage === 'string' && [...QR_STAGES, ...PASSWORD_STAGES, 'done'].includes(flow.stage)
    ? flow.stage : 'password';
  const out = {stage};
  const error = cleanText(flow.error, 300);
  if (error) out.error = error;
  const message = cleanText(flow.message, 300);
  if (message) out.message = message;
  if (stage === 'waiting' || stage === 'qr_error' || stage === 'qr_expired') {
    const qr = safeImageUrl(flow.qr_data_url, 'data:image/png;base64,');
    if (qr) out.qr_data_url = qr;
    const tips = cleanText(flow.qr_tips, 200);
    if (tips) out.qr_tips = tips;
    if (Number.isSafeInteger(flow.expires_in) && flow.expires_in >= 0 && flow.expires_in <= 600) {
      out.expires_in = flow.expires_in;
    }
  }
  if (stage === 'captcha') {
    const captcha = safeImageUrl(flow.captcha_data_url, 'data:image/');
    if (captcha) out.captcha_data_url = captcha;
  }
  if (stage === '2fa') {
    const methods = [];
    for (const item of Array.isArray(flow.methods) ? flow.methods.slice(0, 4) : []) {
      if (!item || (item.type !== 'phone' && item.type !== 'email')) continue;
      methods.push({type: item.type, label: item.type === 'phone' ? '手机短信' : '邮箱验证码'});
    }
    if (methods.length) out.methods = methods;
  }
  if (stage === '2fa_code_sent' && (flow.method === 'phone' || flow.method === 'email')) {
    out.method = flow.method;
  }
  if (stage === 'action') {
    const actionUrl = safeActionUrl(flow.action_url);
    if (actionUrl) out.action_url = actionUrl;
  }
  return out;
}

function snapshot(session) {
  const out = {
    state: session.state,
    mode: session.mode,
    stage: session.stage,
    ...session.flow,
  };
  if (session.error) out.error = session.error;
  return out;
}

function sessionNotFound() {
  return {ok: false, error: '登录会话不存在或已过期，请回到 Magpie 后台重新发起登录。'};
}

function isLoopback(req) {
  const address = req.socket?.remoteAddress || '';
  return address === '127.0.0.1' || address === '::1' || address === '::ffff:127.0.0.1';
}

// Nginx 反代到本机端口时，容器里的 TCP 对端可能是网桥网关而非回环；
// 内部接口同时要求 Host 必须是本机回环地址，避免被反向代理意外公开。
function localRequestHost(req, port, bindHost) {
  const hostHeader = String(req.headers.host || '').trim().toLowerCase();
  if (!hostHeader) return false;
  const names = ['127.0.0.1', 'localhost', '[::1]'];
  if (bindHost === '127.0.0.1' || bindHost === 'localhost') return names.some((n) => hostHeader === `${n}:${port}` || (port === 80 && hostHeader === n));
  return names.some((n) => hostHeader === n || hostHeader === `${n}:${port}` || (port === 80 && hostHeader === n));
}

async function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        reject(Object.assign(new Error('请求体过大。'), {statusCode: 413}));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (!chunks.length) { resolve({}); return; }
      try {
        const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          reject(Object.assign(new Error('请求格式无效。'), {statusCode: 400}));
          return;
        }
        resolve(parsed);
      } catch {
        reject(Object.assign(new Error('请求格式无效。'), {statusCode: 400}));
      }
    });
    req.on('error', () => reject(Object.assign(new Error('读取请求失败。'), {statusCode: 400})));
  });
}

class PythonWorker {
  constructor(createRuntime) {
    this.createRuntime = createRuntime;
    this.child = null;
    this.starting = null;
    this.pending = new Map();
    this.seq = 0;
  }

  async ensure() {
    if (this.child) return;
    if (this.starting) { await this.starting; return; }
    this.starting = (async () => {
      const runtime = await this.createRuntime();
      const argv = ['-B', workerPath, '--sdk', runtime.sdk,
        ...(runtime.dataDir ? ['--data-dir', runtime.dataDir] : [])];
      const child = spawn(runtime.python, argv, {
        cwd: runtime.cwd,
        env: {...process.env, PYTHONIOENCODING: 'utf-8', ...(runtime.env || {})},
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'ignore'],
      });
      this.child = child;
      let buffer = '';
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', (chunk) => {
        buffer += chunk;
        while (buffer.includes('\n')) {
          const index = buffer.indexOf('\n');
          const line = buffer.slice(0, index).trim();
          buffer = buffer.slice(index + 1);
          if (!line) continue;
          let message;
          try { message = JSON.parse(line); } catch { continue; }
          const item = this.pending.get(message.id);
          if (!item) continue;
          this.pending.delete(message.id);
          clearTimeout(item.timer);
          item.resolve(message);
        }
      });
      const fail = () => {
        if (this.child === child) this.child = null;
        for (const [id, item] of this.pending) {
          clearTimeout(item.timer);
          item.reject(new Error('登录服务进程已退出。'));
          this.pending.delete(id);
        }
      };
      child.on('error', fail);
      child.on('exit', fail);
      child.stdin.on('error', fail);
    })();
    try { await this.starting; } finally { this.starting = null; }
  }

  async request(action, args = {}, timeoutMs = WORKER_TIMEOUT_MS) {
    await this.ensure();
    const child = this.child;
    if (!child || !child.stdin || !child.stdin.writable) throw new Error('登录服务未启动。');
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error('登录服务响应超时。'));
        try { child.kill('SIGKILL'); } catch {}
        if (this.child === child) this.child = null;
      }, timeoutMs);
      this.pending.set(id, {resolve, reject, timer});
      try {
        child.stdin.write(JSON.stringify({id, action, args}) + '\n');
      } catch {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(new Error('无法写入登录服务。'));
      }
    });
  }

  close() {
    for (const [id, item] of this.pending) {
      clearTimeout(item.timer);
      item.reject(new Error('登录会话已结束。'));
      this.pending.delete(id);
    }
    const child = this.child;
    this.child = null;
    if (child) {
      try { child.stdin?.end(); } catch {}
      try { child.kill('SIGKILL'); } catch {}
    }
  }
}

function validatePasswordInput(parsed) {
  const username = typeof parsed.username === 'string' ? parsed.username.trim() : '';
  const password = typeof parsed.password === 'string' ? parsed.password : '';
  if (!username || !password.trim()) return {error: '请输入小米账号和密码。'};
  if (username.length > 128 || password.length > 256) return {error: '小米账号或密码长度超出限制。'};
  return {username, password};
}

function validateCode(value, label) {
  if (typeof value !== 'string') return {error: `请输入${label}。`};
  const code = value.trim();
  if (!code || code.length > 32 || !/^[0-9A-Za-z]+$/.test(code)) return {error: `请输入有效的${label}。`};
  return {code};
}

function pickChatReply(result) {
  for (const key of ['reply', 'display_text', 'speak_text']) {
    if (typeof result?.[key] === 'string' && result[key].trim()) return result[key].trim();
  }
  for (const key of ['display_texts', 'speak_texts']) {
    if (Array.isArray(result?.[key])) {
      const text = result[key].filter((value) => typeof value === 'string' && value.trim()).join('\n').trim();
      if (text) return text;
    }
  }
  return '';
}

function runBridgeChat(runtime, args, timeoutMs = 55000) {
  return new Promise((resolveResult, reject) => {
    if (!runtime?.python || !runtime?.sdk) {
      reject(new Error('小爱 AIVS 运行时不可用，请重启插件。'));
      return;
    }
    const argv = ['-B', bridgePath, '--sdk', runtime.sdk,
      ...(runtime.dataDir ? ['--data-dir', runtime.dataDir] : []), 'chat'];
    let child;
    try {
      child = spawn(runtime.python, argv, {
        cwd: runtime.cwd,
        env: {...process.env, PYTHONIOENCODING: 'utf-8', ...(runtime.env || {})},
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
      });
    } catch {
      reject(new Error('无法启动小爱 AIVS 服务。'));
      return;
    }
    const output = [];
    let outBytes = 0;
    let errBytes = 0;
    let settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error) {
        try { child.kill('SIGKILL'); } catch {}
        reject(error);
      } else {
        resolveResult(value);
      }
    };
    const timer = setTimeout(() => finish(new Error('小爱 AIVS 响应超时，请稍后重试。')), timeoutMs);
    child.on('error', () => finish(new Error('无法启动小爱 AIVS 服务。')));
    child.stdout.on('data', (chunk) => {
      outBytes += chunk.length;
      if (outBytes > MAX_CHAT_RESPONSE_BYTES) {
        finish(new Error('小爱语音响应过大，已取消。'));
        return;
      }
      output.push(chunk);
    });
    child.stderr.on('data', (chunk) => {
      errBytes += chunk.length;
      if (errBytes > 64 * 1024) finish(new Error('小爱 AIVS 服务异常。'));
    });
    child.stdin.on('error', () => {});
    child.on('close', (code) => {
      if (settled) return;
      if (code !== 0) {
        finish(new Error('小爱 AIVS 服务未正常退出。'));
        return;
      }
      let response;
      try { response = JSON.parse(Buffer.concat(output).toString('utf8')); }
      catch {
        finish(new Error('小爱 AIVS 服务返回无效结果。'));
        return;
      }
      if (response?.ok === true && response.result && typeof response.result === 'object' && !Array.isArray(response.result)) {
        finish(null, response.result);
        return;
      }
      const kind = response?.error?.kind;
      const message = typeof response?.error?.message === 'string' ? response.error.message.trim() : '';
      if ((kind === 'invalid_args' || kind === 'login_failed') && message) {
        finish(new Error(message.slice(0, 200)));
      } else if (kind === 'not_logged_in') {
        finish(new Error('小米账号尚未登录，请先在供应商登录页完成登录。'));
      } else if (kind === 'timeout') {
        finish(new Error('小爱 AIVS 响应超时，请稍后重试。'));
      } else {
        finish(new Error('小爱 AIVS 操作失败，请检查账号状态或网络后重试。'));
      }
    });
    try { child.stdin.end(JSON.stringify({action: 'chat', args})); }
    catch { finish(new Error('无法向小爱 AIVS 服务发送请求。')); }
  });
}

export async function startLoginServer({
  port, host = '0.0.0.0', publicUrl = '', createRuntime, workerFactory, pageHtml, chatRunner,
} = {}) {
  if (!Number.isSafeInteger(port) || port < 0 || port > 65535) {
    throw new Error('loginPagePort 必须为 1–65535 的端口。');
  }
  const existing = activeServers.get(port);
  if (existing && port !== 0) {
    if (createRuntime) existing.createRuntime = createRuntime;
    if (workerFactory) existing.workerFactory = workerFactory;
    if (chatRunner) existing.chatRunner = chatRunner;
    return existing;
  }
  if (typeof createRuntime !== 'function' && typeof workerFactory !== 'function') {
    throw new Error('登录页面服务缺少 Python 运行时配置。');
  }
  let page = typeof pageHtml === 'string' ? pageHtml : '';
  if (!page) page = await readFile(pagePath, 'utf8');
  const sessions = new Map();

  function reconcileFlow(session, flow) {
    const cleaned = sanitizeFlow(flow);
    if (cleaned.stage === 'done') {
      const rawStatus = flow && typeof flow === 'object' ? flow.status : null;
      if (hasUsableCredentials(rawStatus)) {
        session.flow = {stage: 'done'};
        session.stage = 'done';
        session.status = rawStatus;
        finishSession(session, 'done');
        return true;
      }
      session.flow = {stage: 'password', error: '登录完成但凭证未生效，请重试。'};
      session.stage = 'password';
      return false;
    }
    session.flow = cleaned;
    session.stage = cleaned.stage;
    return true;
  }

  function finishSession(session, state, error = '') {
    if (session.state !== 'pending') return;
    session.state = state;
    session.error = error || '';
    clearTimeout(session.timer);
    session.worker?.close();
    session.worker = null;
    session.resolveFinished();
    session.cleanupTimer = setTimeout(() => sessions.delete(session.id), SESSION_GRACE_MS);
    session.cleanupTimer.unref?.();
  }

  function getWorker(session) {
    if (session.worker) return session.worker;
    if (typeof service.workerFactory === 'function') {
      session.worker = service.workerFactory(session);
    } else {
      session.worker = new PythonWorker(service.createRuntime);
    }
    return session.worker;
  }

  function snapshotPayload(session) {
    return {ok: session.state === 'pending' || session.state === 'done', session: snapshot(session)};
  }

  const service = {
    port,
    host,
    publicUrl: '',
    createRuntime,
    workerFactory,
    chatRunner,
    chatQueue: Promise.resolve(),
    sessions,
    sessionUrl(id, mode) {
      const base = service.publicUrl.replace(/\/+$/, '');
      return `${base}/?sid=${id}&mode=${mode}`;
    },
    runChat(args) {
      const pending = service.chatQueue.then(async () => {
        if (typeof service.chatRunner === 'function') return service.chatRunner(args);
        const runtime = await service.createRuntime();
        return runBridgeChat(runtime, args);
      });
      service.chatQueue = pending.then(() => {}, () => {});
      return pending;
    },
    createSession(mode = 'qr', {deadlineMs = DEFAULT_DEADLINE_MS} = {}) {
      if (sessions.size >= MAX_SESSIONS) {
        for (const item of sessions.values()) {
          if (item.state !== 'pending' && item.cleanupTimer) {
            clearTimeout(item.cleanupTimer);
            sessions.delete(item.id);
          }
        }
      }
      if (sessions.size >= MAX_SESSIONS) throw new Error('登录会话数量过多，请稍后重试。');
      const id = randomBytes(16).toString('hex');
      const normalizedMode = mode === 'password' ? 'password' : 'qr';
      const ms = Number.isFinite(deadlineMs) && deadlineMs > 0 ? Math.min(deadlineMs, 30 * 60 * 1000) : DEFAULT_DEADLINE_MS;
      let resolveFinished;
      const session = {
        id,
        mode: normalizedMode,
        state: 'pending',
        stage: normalizedMode === 'qr' ? 'idle' : 'password',
        flow: {stage: normalizedMode === 'qr' ? 'idle' : 'password'},
        error: '',
        status: null,
        createdAt: Date.now(),
        deadlineAt: Date.now() + ms,
        worker: null,
        timer: null,
        cleanupTimer: null,
        finished: null,
        resolveFinished: null,
      };
      session.finished = new Promise((resolve) => { resolveFinished = resolve; session.resolveFinished = resolve; });
      session.timer = setTimeout(() => {
        finishSession(session, 'expired', '登录会话已超时，请重新发起登录。');
      }, ms);
      session.timer.unref?.();
      session.cancel = () => finishSession(session, 'cancelled', '登录已取消。');
      sessions.set(id, session);
      session.url = service.sessionUrl(id, normalizedMode);
      return session;
    },
    async openSession(mode = 'qr', {deadlineMs = DEFAULT_DEADLINE_MS} = {}) {
      return service.createSession(mode, {deadlineMs});
    },
    async close() {
      for (const session of sessions.values()) {
        clearTimeout(session.timer);
        clearTimeout(session.cleanupTimer);
        session.worker?.close();
      }
      sessions.clear();
      if (service.server) await new Promise((resolve) => service.server.close(resolve));
      activeServers.delete(service.port);
    },
  };

  const server = http.createServer(async (req, res) => {
    try {
      const url = new URL(req.url || '/', 'http://127.0.0.1');
      if (req.method === 'GET' && (url.pathname === '/' || url.pathname === '/index.html')) {
        html(res, page);
        return;
      }
      const address = server.address();
      const listeningPort = address && typeof address === 'object' ? address.port : port;
      const remoteLoopback = isLoopback(req);
      const localHost = localRequestHost(req, listeningPort, host);
      const internal = remoteLoopback && localHost;
      if (req.method === 'GET' && url.pathname === '/api/health') {
        if (internal) json(res, 200, {ok: true, service: 'aivs-login', build: CODE_BUILD, pid: process.pid});
        else json(res, 200, {ok: true, service: 'aivs-login'});
        return;
      }
      if (url.pathname === '/api/chat') {
        if (req.method !== 'POST' || !internal) {
          json(res, 404, {ok: false, error: '未找到接口。'});
          return;
        }
        let body;
        try { body = await readJsonBody(req); }
        catch (error) { json(res, error.statusCode || 400, {ok: false, error: error.message || '请求格式无效。'}); return; }
        const text = typeof body.text === 'string' ? body.text : '';
        if (!text.trim()) {
          json(res, 400, {ok: false, error: '请输入要发送给小爱的文字。'});
          return;
        }
        if (Array.from(text).length > AIVS_TEXT_LIMIT) {
          json(res, 400, {ok: false, error: `小爱单次最多支持 ${AIVS_TEXT_LIMIT} 个字符，请缩短消息后重试。`});
          return;
        }
        const args = {text, include_audio: true};
        if (body.model !== undefined) {
          if (typeof body.model !== 'string' || !AIVS_MODEL_PATTERN.test(body.model)) {
            json(res, 400, {ok: false, error: '设备型号格式无效。'});
            return;
          }
          args.model_id = body.model;
        }
        if (body.voice !== undefined) {
          if (typeof body.voice !== 'string' || !AIVS_VOICE_PATTERN.test(body.voice)) {
            json(res, 400, {ok: false, error: '音色参数格式无效。'});
            return;
          }
          args.voice = body.voice;
        }
        try {
          const result = await service.runChat(args);
          const reply = pickChatReply(result);
          if (!reply) {
            json(res, 502, {ok: false, error: '小爱没有返回文本回复，请换一种说法重试。'});
            return;
          }
          if (reply === '小爱出了点问题，请再试下吧') {
            json(res, 502, {ok: false, error: '小爱 AIVS 上游返回错误，请缩短消息后重试。'});
            return;
          }
          let audio = '';
          if (result.audio_mime === 'audio/mpeg' && typeof result.audio_base64 === 'string' && result.audio_base64) {
            try {
              const bytes = Buffer.from(result.audio_base64, 'base64');
              if (bytes.length > 0 && bytes.length <= 8 * 1024 * 1024) audio = result.audio_base64;
            } catch {}
          }
          json(res, 200, {ok: true, reply, audio_base64: audio, audio_mime: audio ? 'audio/mpeg' : ''});
        } catch (error) {
          json(res, 502, {ok: false, error: error?.message || '小爱 AIVS 请求失败，请稍后重试。'});
        }
        return;
      }
      if (req.method === 'POST' && url.pathname === '/api/sessions') {
        if (!internal) {
          json(res, 404, {ok: false, error: '未找到登录接口。'});
          return;
        }
        let body = {};
        try { body = await readJsonBody(req); }
        catch (error) { json(res, error.statusCode || 400, {ok: false, error: error.message || '请求格式无效。'}); return; }
        const mode = body.mode === 'password' ? 'password' : 'qr';
        const deadlineMs = Number.isSafeInteger(body.deadlineMs) && body.deadlineMs > 0 ? body.deadlineMs : DEFAULT_DEADLINE_MS;
        try {
          const session = service.createSession(mode, {deadlineMs});
          json(res, 200, {ok: true, sid: session.id, mode: session.mode, url: session.url});
        } catch (error) {
          json(res, 200, {ok: false, error: error?.message || '无法创建登录会话，请稍后重试。'});
        }
        return;
      }
      const match = url.pathname.match(/^\/api\/session\/([a-f0-9]{32})(?:\/(.*))?$/);
      if (!match) {
        json(res, 404, {ok: false, error: '未找到登录接口。'});
        return;
      }
      const session = sessions.get(match[1]);
      if (!session) {
        json(res, 404, sessionNotFound());
        return;
      }
      const action = match[2] || '';
      if (req.method === 'GET' && action === '') {
        json(res, 200, snapshotPayload(session));
        return;
      }
      if (req.method === 'GET' && action === 'result') {
        if (!internal) {
          json(res, 404, {ok: false, error: '未找到登录接口。'});
          return;
        }
        json(res, 200, {ok: true, state: session.state, status: session.state === 'done' ? session.status : null});
        return;
      }
      const isQrStatus = req.method === 'GET' && action === 'qr/status';
      if (req.method !== 'POST' && !isQrStatus) {
        json(res, 405, {ok: false, error: '不支持的请求方法。'});
        return;
      }
      if (session.state !== 'pending') {
        json(res, 409, {ok: false, error: '登录会话已结束。', session: snapshot(session)});
        return;
      }
      let body = {};
      if (!isQrStatus && action !== 'qr/start' && action !== 'reset' && action !== 'cancel') {
        try { body = await readJsonBody(req); }
        catch (error) { json(res, error.statusCode || 400, {ok: false, error: error.message || '请求格式无效。'}); return; }
      }
      if (action === 'cancel') {
        finishSession(session, 'cancelled', '登录已取消。');
        json(res, 200, snapshotPayload(session));
        return;
      }
      const worker = getWorker(session);
      let envelope;
      try {
        if (action === 'qr/start') {
          envelope = await worker.request('qr_start', {});
        } else if (action === 'qr/status') {
          envelope = await worker.request('qr_status', {});
        } else if (action === 'password') {
          const input = validatePasswordInput(body);
          if (input.error) { json(res, 200, {ok: false, error: input.error, session: snapshot(session)}); return; }
          envelope = await worker.request('password_start', {username: input.username, password: input.password});
        } else if (action === 'captcha') {
          const input = validateCode(body.code, '图形验证码');
          if (input.error) { json(res, 200, {ok: false, error: input.error, session: snapshot(session)}); return; }
          envelope = await worker.request('captcha_submit', {code: input.code});
        } else if (action === '2fa/send') {
          if (body.method !== 'phone' && body.method !== 'email') {
            json(res, 200, {ok: false, error: '请选择手机短信或邮箱验证方式。', session: snapshot(session)});
            return;
          }
          envelope = await worker.request('2fa_send', {method: body.method});
        } else if (action === '2fa/verify') {
          const input = validateCode(body.code, '验证码');
          if (input.error) { json(res, 200, {ok: false, error: input.error, session: snapshot(session)}); return; }
          envelope = await worker.request('2fa_verify', {code: input.code});
        } else if (action === 'reset') {
          envelope = await worker.request('reset', {});
        } else {
          json(res, 404, {ok: false, error: '未找到登录接口。'});
          return;
        }
      } catch {
        session.worker?.close();
        session.worker = null;
        json(res, 200, {ok: false, error: '登录服务暂时不可用，请重试。', session: snapshot(session)});
        return;
      }
      const flow = envelope && typeof envelope === 'object' ? envelope.flow : null;
      let ok = Boolean(envelope && envelope.ok === true);
      if (flow) {
        const validFlow = reconcileFlow(session, flow);
        ok = session.state === 'done' ? validFlow : Boolean(ok && validFlow && session.state === 'pending');
      }
      let error = '';
      if (!ok && envelope && typeof envelope.error === 'string' && envelope.error) error = envelope.error;
      else if (!ok && session.error) error = session.error;
      else if (!ok && flow && typeof flow.error === 'string') error = flow.error;
      json(res, 200, {ok, error: error || undefined, session: snapshot(session)});
    } catch {
      if (!res.headersSent) json(res, 500, {ok: false, error: '登录服务内部错误，请稍后重试。'});
      else try { res.end(); } catch {}
    }
  });
  service.server = server;

  await new Promise((resolve, reject) => {
    const onError = (error) => {
      server.off('listening', onListening);
      reject(error);
    };
    const onListening = () => {
      server.off('error', onError);
      resolve();
    };
    server.once('error', onError);
    server.once('listening', onListening);
    server.listen(port, host);
  });
  service.port = server.address().port;
  service.publicUrl = publicUrl ? String(publicUrl).replace(/\/+$/, '') : `http://127.0.0.1:${service.port}`;
  for (const session of sessions.values()) session.url = service.sessionUrl(session.id, session.mode);
  if (port !== 0) activeServers.set(port, service);
  return service;
}

export async function startHostedLogin(service, {
  mode = 'qr', deadlineMs = DEFAULT_DEADLINE_MS, signal, errorMessage = '',
} = {}) {
  if (!service || typeof service.openSession !== 'function' && typeof service.createSession !== 'function') {
    return {type: 'failed', error: errorMessage || '服务器尚未配置浏览器登录页，请在插件选项中设置 loginPagePort 和 loginPageUrl 并重启插件。'};
  }
  let session;
  try {
    session = typeof service.openSession === 'function'
      ? await service.openSession(mode, {deadlineMs})
      : service.createSession(mode, {deadlineMs});
  } catch (error) {
    return {type: 'failed', error: error && typeof error.message === 'string' ? error.message : '无法创建登录会话，请稍后重试。'};
  }
  let ended = false;
  const cancel = () => {
    if (ended) return;
    ended = true;
    if (typeof session.cancel === 'function') {
      try { Promise.resolve(session.cancel()).catch(() => {}); } catch {}
      return;
    }
    if (session.state === 'pending') {
      clearTimeout(session.timer);
      session.state = 'cancelled';
      session.error = '登录已取消。';
      session.worker?.close();
      session.worker = null;
      session.resolveFinished?.();
      session.cleanupTimer = setTimeout(() => service.sessions?.delete?.(session.id), SESSION_GRACE_MS);
      session.cleanupTimer.unref?.();
    }
  };
  if (signal?.aborted) cancel();
  else if (signal) signal.addEventListener('abort', cancel, {once: true});
  const normalizedMode = session.mode || (mode === 'password' ? 'password' : 'qr');
  return {
    url: session.url,
    instructions: normalizedMode === 'password' ? PASSWORD_TEXT : QR_TEXT,
    method: 'auto',
    async callback(_code, {signal: callbackSignal} = {}) {
      if (callbackSignal) {
        if (callbackSignal.aborted) cancel();
        else callbackSignal.addEventListener('abort', cancel, {once: true});
      }
      await session.finished;
      if (signal) signal.removeEventListener('abort', cancel);
      if (callbackSignal) callbackSignal.removeEventListener('abort', cancel);
      if (session.state === 'done' && hasUsableCredentials(session.status)) {
        return {type: 'success', ...oauthFieldsFromStatus(session.status)};
      }
      return {type: 'failed', error: session.error || '小米账号登录未完成，请重新发起。'};
    },
    cancel,
  };
}

export function createRemoteLoginService(baseUrl, publicUrl = '') {
  const base = String(baseUrl || '').replace(/\/+$/, '');
  const service = {
    remote: true,
    publicUrl: String(publicUrl || '').replace(/\/+$/, ''),
    async openSession(mode = 'qr', {deadlineMs = DEFAULT_DEADLINE_MS} = {}) {
      const normalizedMode = mode === 'password' ? 'password' : 'qr';
      const ms = Number.isFinite(deadlineMs) && deadlineMs > 0 ? Math.min(deadlineMs, 30 * 60 * 1000) : DEFAULT_DEADLINE_MS;
      let response;
      try {
        response = await fetch(`${base}/api/sessions`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({mode: normalizedMode, deadlineMs: ms}),
        });
      } catch {
        throw new Error('无法连接服务器登录页服务，请重启 Magpie 插件后重试。');
      }
      let data;
      try { data = await response.json(); } catch { throw new Error('登录页服务响应异常，请重启 Magpie 插件后重试。'); }
      if (!response.ok || !data?.ok || typeof data.sid !== 'string' || typeof data.url !== 'string') {
        throw new Error(typeof data?.error === 'string' && data.error ? data.error : '无法创建登录会话，请稍后重试。');
      }
      const session = {
        id: data.sid,
        mode: data.mode || normalizedMode,
        url: data.url,
        state: 'pending',
        error: '',
        status: null,
      };
      let ended = false;
      let pollTimer = null;
      let deadlineTimer = null;
      let resolveFinished;
      session.finished = new Promise((resolve) => { resolveFinished = resolve; });
      const settle = (state, status = null, error = '') => {
        if (ended) return;
        ended = true;
        clearTimeout(pollTimer);
        clearTimeout(deadlineTimer);
        session.state = state;
        session.status = status;
        session.error = error;
        resolveFinished();
      };
      const cancelRemote = async () => {
        try {
          await fetch(`${base}/api/session/${data.sid}/cancel`, {method: 'POST'});
        } catch {}
      };
      session.cancel = () => {
        if (ended) return;
        settle('cancelled', null, '登录已取消。');
        void cancelRemote();
      };
      deadlineTimer = setTimeout(() => {
        if (ended) return;
        settle('expired', null, '登录已超时，请重新发起登录。');
        void cancelRemote();
      }, ms);
      deadlineTimer.unref?.();
      const poll = async () => {
        if (ended) return;
        try {
          const result = await fetch(`${base}/api/session/${data.sid}`, {cache: 'no-store'});
          if (result.status === 404) {
            settle('expired', null, '登录会话已过期，请重新发起登录。');
            return;
          }
          const payload = await result.json();
          const snap = payload?.session;
          if (snap) {
            session.error = snap.error || '';
            if (snap.state === 'done') {
              try {
                const out = await fetch(`${base}/api/session/${data.sid}/result`, {cache: 'no-store'});
                const final = await out.json();
                if (out.ok && final?.ok && final.status) settle('done', final.status, '');
                else settle('failed', null, '登录完成但凭证读取失败，请重试。');
              } catch {
                settle('failed', null, '登录完成但凭证读取失败，请重试。');
              }
              return;
            }
            if (snap.state === 'expired' || snap.state === 'cancelled') {
              settle(snap.state, null, snap.error || (snap.state === 'cancelled' ? '登录已取消。' : '登录会话已超时，请重新发起登录。'));
              return;
            }
          }
        } catch {}
        pollTimer = setTimeout(poll, 600);
      };
      pollTimer = setTimeout(poll, 400);
      return session;
    },
  };
  return service;
}

function argValue(argv, name) {
  const index = argv.indexOf(name);
  return index >= 0 && index + 1 < argv.length ? argv[index + 1] : '';
}

async function remoteHealth(baseUrl, timeoutMs = 1500) {
  try {
    const response = await fetch(`${baseUrl}/api/health`, {signal: AbortSignal.timeout(timeoutMs)});
    const health = await response.json();
    if (!(response.ok && health?.ok === true && health?.service === 'aivs-login')) return null;
    return health;
  } catch {
    return null;
  }
}

async function remoteHealthReady(baseUrl, timeoutMs = 1500) {
  return Boolean(await remoteHealth(baseUrl, timeoutMs));
}

async function stopStaleLoginServer(base, health) {
  const pid = Number(health?.pid);
  if (!Number.isSafeInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 'SIGTERM'); } catch { return false; }
  const deadline = Date.now() + 3500;
  while (Date.now() < deadline) {
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 150));
    if (!(await remoteHealth(base, 500))) return true;
  }
  return false;
}

// The login page lives in its own detached process instead of the Magpie
// plugin host: the plugin host is restarted on every plugin reload and CLI
// invocation, and a short-lived CLI host must never take the port over from
// the long-lived Web host.
export async function ensureLoginServer({
  port, host = '0.0.0.0', publicUrl = '', createRuntime, nodePath = '', healthTimeoutMs = 8000,
} = {}) {
  if (!Number.isSafeInteger(port) || port < 1 || port > 65535) {
    throw new Error('loginPagePort 必须为 1–65535 的端口。');
  }
  const base = `http://127.0.0.1:${port}`;
  const existing = await remoteHealth(base);
  if (existing) {
    if (!existing.build) {
      throw new Error('端口上已有旧版登录页服务且无法确认版本，请重启容器或结束占用该端口的旧进程。');
    }
    if (existing.build === CODE_BUILD) return createRemoteLoginService(base, publicUrl);
    if (!(await stopStaleLoginServer(base, existing))) {
      throw new Error('旧版登录页服务未能停止，请重启容器后重试。');
    }
  }
  if (typeof createRuntime !== 'function') {
    throw new Error('登录页面服务缺少 Python 运行时配置。');
  }
  const runtime = await createRuntime();
  if (!runtime?.python || !runtime?.sdk) throw new Error('登录页面服务缺少 Python 运行时配置。');
  const node = nodePath || process.env.LX04_MAGPIE_NODE || (existsSync('/usr/local/bin/node') ? '/usr/local/bin/node' : 'node');
  const argv = [serverPath, '--serve', '--port', String(port), '--host', host,
    '--python', runtime.python, '--sdk', runtime.sdk,
    ...(runtime.dataDir ? ['--data-dir', runtime.dataDir] : []),
    ...(publicUrl ? ['--public-url', publicUrl] : []),
    ...(runtime.cwd ? ['--cwd', runtime.cwd] : [])];
  let spawnError = null;
  const child = spawn(node, argv, {
    cwd: runtime.cwd || undefined,
    env: {...process.env, ...(runtime.env || {}), PYTHONIOENCODING: 'utf-8'},
    detached: true,
    stdio: 'ignore',
    windowsHide: true,
  });
  child.on('error', (error) => { spawnError = error; });
  child.unref();
  const deadline = Date.now() + healthTimeoutMs;
  while (Date.now() < deadline) {
    if (await remoteHealthReady(base)) return createRemoteLoginService(base, publicUrl);
    if (spawnError) throw new Error(`无法启动登录页服务：${spawnError.message}`);
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 150));
  }
  try { child.kill(); } catch {}
  throw new Error('登录页服务启动超时，请检查服务器日志和端口配置。');
}

async function runStandalone(argv) {
  const port = Number(argValue(argv, '--port'));
  const host = argValue(argv, '--host') || '0.0.0.0';
  const publicUrl = argValue(argv, '--public-url');
  const python = argValue(argv, '--python');
  const sdk = argValue(argv, '--sdk');
  const dataDir = argValue(argv, '--data-dir');
  const cwd = argValue(argv, '--cwd') || process.cwd();
  if (!python || !sdk) throw new Error('登录页服务缺少运行时参数。');
  const service = await startLoginServer({
    port, host, publicUrl,
    createRuntime: async () => ({python, sdk, dataDir, cwd, env: process.env}),
  });
  const stop = () => {
    service.close().finally(() => process.exit(0));
    setTimeout(() => process.exit(0), 1500).unref();
  };
  process.on('SIGTERM', stop);
  process.on('SIGINT', stop);
}

const isMainModule = (() => {
  try {
    return Boolean(process.argv[1]) && pathToFileURL(resolve(process.argv[1])).href === import.meta.url;
  } catch {
    return false;
  }
})();
if (isMainModule) {
  runStandalone(process.argv.slice(2)).catch((error) => {
    console.error(error?.message || String(error));
    process.exit(1);
  });
}
