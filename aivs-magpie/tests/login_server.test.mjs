import assert from 'node:assert/strict';
import net from 'node:net';
import {spawn} from 'node:child_process';
import {test} from 'node:test';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import {createRemoteLoginService, ensureLoginServer, startHostedLogin, startLoginServer} from '../login_server.mjs';

const serverPath = fileURLToPath(new URL('../login_server.mjs', import.meta.url));

const pngDataUrl = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=';
const captchaDataUrl = 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIQAxAAAAF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABBQJ//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAwEBPwF//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPwF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQAGPwJ//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPyF//9oADAMBAAIAAwAAABD/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/EH//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/EH//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAE/EH//2Q==';
const validStatus = {
  logged_in: true,
  token_valid: true,
  access_token_sha256_prefix: 'a'.repeat(12),
  refresh_token_sha256_prefix: 'b'.repeat(12),
  expires_at: '2027-01-31T12:00:00Z',
};
const oauthFields = {
  access: 'a'.repeat(12), refresh: 'b'.repeat(12), expires: Date.parse('2027-01-31T12:00:00Z'),
  accountId: '小爱同学 AIVS', uid: 'aivs-xiaoai',
};

class FakeWorker {
  constructor(handler) {
    this.handler = handler;
    this.calls = [];
    this.closed = false;
  }
  async request(action, args) {
    this.calls.push([action, args]);
    const result = await this.handler(action, args);
    if (result instanceof Error) throw result;
    return result;
  }
  close() {
    this.closed = true;
  }
}

async function withServer(handler, run, options = {}) {
  const workers = [];
  const service = await startLoginServer({
    port: 0,
    host: '127.0.0.1',
    pageHtml: '<!doctype html><title>登录</title><p>扫码登录 / 密码登录</p>',
    workerFactory: () => {
      const worker = new FakeWorker(handler || (async () => ({ok: true, flow: {stage: 'password'}})));
      workers.push(worker);
      return worker;
    },
    ...options,
  });
  try {
    await run(service, workers);
  } finally {
    await service.close();
  }
}

function sidOf(url) {
  return new URL(url).searchParams.get('sid');
}

async function post(base, sid, action, body) {
  const response = await fetch(`${base}/api/session/${sid}/${action}`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body ?? {}),
  });
  return {status: response.status, json: await response.json()};
}

test('login page serves HTML and completes password captcha plus 2FA flow', async () => {
  const secret = 'fixture-password-secret';
  let worker;
  await withServer(async (action, args) => {
    if (action === 'password_start') {
      assert.deepEqual(args, {username: '123456', password: secret});
      return {ok: true, flow: {stage: 'captcha', captcha_data_url: captchaDataUrl, message: '请输入图形验证码'}};
    }
    if (action === 'captcha_submit') {
      assert.equal(args.code, 'AB12');
      return {ok: true, flow: {stage: '2fa', methods: [
        {type: 'phone', label: '手机短信'}, {type: 'email', label: '邮箱验证码'},
      ], message: '小米账号要求二次验证'}};
    }
    if (action === '2fa_send') {
      assert.equal(args.method, 'phone');
      return {ok: true, flow: {stage: '2fa_code_sent', method: 'phone', message: '验证码已发送'}};
    }
    if (action === '2fa_verify') {
      assert.equal(args.code, '778899');
      return {ok: true, flow: {stage: 'done', status: validStatus}};
    }
    throw new Error(`unexpected action ${action}`);
  }, async (service, workers) => {
    const started = await startHostedLogin(service, {mode: 'password', deadlineMs: 5000});
    assert.equal(started.method, 'auto');
    assert.ok(started.url.startsWith(`${service.publicUrl}/?sid=`));
    assert.ok(started.url.endsWith('&mode=password'));
    assert.match(started.instructions, /图形验证码/u);
    const sid = sidOf(started.url);
    assert.match(sid, /^[a-f0-9]{32}$/);
    let settled = false;
    const pending = started.callback().then((result) => { settled = true; return result; });
    await delay(10);
    assert.equal(settled, false);

    const page = await fetch(started.url);
    assert.equal(page.status, 200);
    assert.match(page.headers.get('content-security-policy'), /script-src 'unsafe-inline'/u);
    assert.equal(page.headers.get('cache-control'), 'no-store');
    assert.match(await page.text(), /密码登录/u);

    const health = await (await fetch(`${service.publicUrl}/api/health`)).json();
    assert.equal(health.ok, true);
    assert.equal(health.service, 'aivs-login');
    assert.match(health.build, /^[a-f0-9]{20}$/u);
    assert.equal(typeof health.pid, 'number');

    const snapshot = await (await fetch(`${service.publicUrl}/api/session/${sid}`)).json();
    assert.equal(snapshot.session.state, 'pending');
    assert.equal(snapshot.session.mode, 'password');

    const empty = await post(service.publicUrl, sid, 'password', {username: ' ', password: 'x'});
    assert.equal(empty.json.ok, false);
    assert.match(empty.json.error, /请输入小米账号和密码/u);

    const submitted = await post(service.publicUrl, sid, 'password', {username: ' 123456 ', password: secret});
    assert.equal(submitted.json.ok, true);
    assert.equal(submitted.json.session.stage, 'captcha');
    assert.equal(submitted.json.session.captcha_data_url, captchaDataUrl);
    assert.doesNotMatch(JSON.stringify(submitted.json), new RegExp(secret, 'u'));

    const captcha = await post(service.publicUrl, sid, 'captcha', {code: ' AB12 '});
    assert.equal(captcha.json.session.stage, '2fa');
    assert.deepEqual(captcha.json.session.methods.map((item) => item.type), ['phone', 'email']);

    const sent = await post(service.publicUrl, sid, '2fa/send', {method: 'phone'});
    assert.equal(sent.json.session.stage, '2fa_code_sent');
    assert.equal(sent.json.session.method, 'phone');

    const verified = await post(service.publicUrl, sid, '2fa/verify', {code: '778899'});
    assert.equal(verified.json.ok, true);
    assert.equal(verified.json.session.state, 'done');
    assert.equal(verified.json.session.stage, 'done');
    assert.equal('status' in verified.json.session, false);

    const result = await pending;
    assert.deepEqual(result, {type: 'success', ...oauthFields});
    worker = workers[0];
    assert.equal(worker.closed, true);
    assert.deepEqual(worker.calls.map(([action]) => action),
      ['password_start', 'captcha_submit', '2fa_send', '2fa_verify']);
    const ended = await post(service.publicUrl, sid, 'password', {username: 'u', password: 'p'});
    assert.equal(ended.status, 409);
    assert.equal(ended.json.error, '登录会话已结束。');
  });
});

test('password errors stay pending and reset can restart the password form', async () => {
  let attempt = 0;
  await withServer(async (action) => {
    if (action === 'password_start') {
      attempt += 1;
      if (attempt === 1) {
        return {ok: false, flow: {stage: 'password', error: '小米账号或密码不正确。'}, error: '小米账号或密码不正确。'};
      }
      return {ok: true, flow: {stage: 'captcha', captcha_data_url: captchaDataUrl}};
    }
    if (action === 'captcha_submit') {
      return {ok: true, flow: {stage: '2fa', methods: [{type: 'email', label: '邮箱验证码'}]}};
    }
    if (action === 'reset') return {ok: true, flow: {stage: 'password'}};
    throw new Error(`unexpected ${action}`);
  }, async (service) => {
    const started = await startHostedLogin(service, {mode: 'password', deadlineMs: 5000});
    const sid = sidOf(started.url);
    const bad = await post(service.publicUrl, sid, 'password', {username: 'u', password: 'wrong'});
    assert.equal(bad.json.ok, false);
    assert.equal(bad.json.session.state, 'pending');
    assert.equal(bad.json.session.stage, 'password');
    assert.match(bad.json.error, /账号或密码不正确/u);
    const ok = await post(service.publicUrl, sid, 'password', {username: 'u', password: 'right'});
    assert.equal(ok.json.ok, true);
    assert.equal(ok.json.session.stage, 'captcha');
    const reset = await post(service.publicUrl, sid, 'reset', {});
    assert.equal(reset.json.session.stage, 'password');
    started.cancel();
    assert.equal((await started.callback()).type, 'failed');
  });
});

test('hosted QR flow renders the server QR image, reports status, and refreshes after errors', async () => {
  let phase = 'error';
  await withServer(async (action) => {
    if (action === 'qr_start') {
      if (phase === 'error') {
        phase = 'waiting';
        return {ok: false, flow: {stage: 'qr_error', error: '二维码登录未完成，请刷新二维码后重试。'}};
      }
      return {ok: true, flow: {stage: 'waiting', qr_data_url: pngDataUrl, qr_tips: '扫码提示', expires_in: 120}};
    }
    if (action === 'qr_status') {
      if (phase === 'waiting') return {ok: true, flow: {stage: 'waiting', qr_data_url: pngDataUrl, expires_in: 99}};
      return {ok: true, flow: {stage: 'done', status: validStatus}};
    }
    throw new Error(`unexpected ${action}`);
  }, async (service, workers) => {
    const started = await startHostedLogin(service, {mode: 'qr', deadlineMs: 5000});
    assert.ok(started.url.includes('mode=qr'));
    assert.match(started.instructions, /二维码/u);
    const sid = sidOf(started.url);
    const pending = started.callback();

    const first = await post(service.publicUrl, sid, 'qr/start', {});
    assert.equal(first.json.ok, false);
    assert.equal(first.json.session.state, 'pending');
    assert.equal(first.json.session.stage, 'qr_error');
    assert.match(first.json.error, /刷新二维码/u);

    const refreshed = await post(service.publicUrl, sid, 'qr/start', {});
    assert.equal(refreshed.json.ok, true);
    assert.equal(refreshed.json.session.stage, 'waiting');
    assert.equal(refreshed.json.session.qr_data_url, pngDataUrl);

    const waiting = await (await fetch(`${service.publicUrl}/api/session/${sid}/qr/status`)).json();
    assert.equal(waiting.ok, true);
    assert.equal(waiting.session.stage, 'waiting');
    assert.equal(waiting.session.expires_in, 99);

    phase = 'done';
    const done = await (await fetch(`${service.publicUrl}/api/session/${sid}/qr/status`)).json();
    assert.equal(done.ok, true);
    assert.equal(done.session.state, 'done');
    assert.deepEqual(await pending, {type: 'success', ...oauthFields});
    assert.equal(workers[0].closed, true);
  });
});

test('remote login service shares the loopback login server across plugin hosts', async () => {
  await withServer(async (action) => {
    if (action === 'password_start') return {ok: true, flow: {stage: 'done', status: validStatus}};
    if (action === 'qr_start') return {ok: true, flow: {stage: 'waiting', qr_data_url: pngDataUrl, expires_in: 60}};
    throw new Error(`unexpected ${action}`);
  }, async (service) => {
    const remote = createRemoteLoginService(service.publicUrl);
    const started = await startHostedLogin(remote, {mode: 'password', deadlineMs: 3000});
    assert.ok(started.url.startsWith(`${service.publicUrl}/?sid=`));
    assert.ok(started.url.endsWith('&mode=password'));
    const sid = sidOf(started.url);
    const pending = started.callback();
    const submitted = await post(service.publicUrl, sid, 'password', {username: 'u', password: 'p'});
    assert.equal(submitted.json.ok, true);
    assert.equal(submitted.json.session.state, 'done');
    assert.deepEqual(await pending, {type: 'success', ...oauthFields});
    const result = await (await fetch(`${service.publicUrl}/api/session/${sid}/result`)).json();
    assert.equal(result.ok, true);
    assert.equal(result.state, 'done');
    assert.equal(result.status.logged_in, true);
    const direct = await (await fetch(`${service.publicUrl}/api/sessions`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({mode: 'qr', deadlineMs: 5000}),
    })).json();
    assert.equal(direct.ok, true);
    assert.match(direct.url, /mode=qr/u);

    const remote2 = createRemoteLoginService(service.publicUrl);
    const started2 = await startHostedLogin(remote2, {mode: 'qr', deadlineMs: 3000});
    const sid2 = sidOf(started2.url);
    started2.cancel();
    assert.equal((await started2.callback()).type, 'failed');
    await delay(80);
    const after = await (await fetch(`${service.publicUrl}/api/session/${sid2}`)).json();
    assert.equal(after.session.state, 'cancelled');
  });
});

test('hosted login cancellation, timeout, unknown sessions and unsupported requests are safe', async () => {
  await withServer(async (action) => {
    if (action === 'qr_start') return {ok: true, flow: {stage: 'waiting', qr_data_url: pngDataUrl, expires_in: 30}};
    return {ok: true, flow: {stage: 'idle'}};
  }, async (service) => {
    const cancelled = await startHostedLogin(service, {mode: 'qr', deadlineMs: 5000});
    const sid = sidOf(cancelled.url);
    cancelled.cancel();
    assert.deepEqual(await cancelled.callback(), {type: 'failed', error: '登录已取消。'});
    const after = await (await fetch(`${service.publicUrl}/api/session/${sid}`)).json();
    assert.equal(after.session.state, 'cancelled');

    const timed = await startHostedLogin(service, {mode: 'password', deadlineMs: 25});
    const timeoutResult = await timed.callback();
    assert.equal(timeoutResult.type, 'failed');
    assert.match(timeoutResult.error, /超时/u);

    const missing = await fetch(`${service.publicUrl}/api/session/${'f'.repeat(32)}`);
    assert.equal(missing.status, 404);
    const unknown = await post(service.publicUrl, sid, 'nope', {});
    assert.equal(unknown.status, 409);

    const malformed = await startHostedLogin(service, {mode: 'qr', deadlineMs: 5000});
    const malformedSid = sidOf(malformed.url);
    const badBody = await fetch(`${service.publicUrl}/api/session/${malformedSid}/password`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{bad',
    });
    assert.equal(badBody.status, 400);
    const getPost = await fetch(`${service.publicUrl}/api/session/${malformedSid}/qr/start`);
    assert.equal(getPost.status, 405);
    malformed.cancel();
    await malformed.callback();

    const unconfigured = await startHostedLogin(null, {mode: 'qr'});
    assert.equal(unconfigured.type, 'failed');
    assert.match(unconfigured.error, /loginPagePort 和 loginPageUrl/u);
  });
});

async function freePort() {
  const server = net.createServer();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const {port} = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

test('standalone login page process serves health, page and sessions without the plugin host', async () => {
  const port = await freePort();
  const base = `http://127.0.0.1:${port}`;
  const child = spawn(process.execPath, [
    serverPath, '--serve', '--port', String(port), '--host', '127.0.0.1',
    '--public-url', 'https://magpie.example/aivs-login',
    '--python', process.execPath, '--sdk', '/tmp/unused-sdk',
  ], {stdio: 'ignore'});
  try {
    let health = null;
    for (let attempt = 0; attempt < 50; attempt += 1) {
      try {
        const response = await fetch(`${base}/api/health`);
        health = await response.json();
        if (health?.ok) break;
      } catch {}
      await delay(100);
    }
    assert.equal(health.ok, true);
    assert.equal(health.service, 'aivs-login');
    assert.match(health.build, /^[a-f0-9]{20}$/u);
    assert.equal(typeof health.pid, 'number');
    const page = await fetch(`${base}/`);
    assert.equal(page.status, 200);
    assert.match(await page.text(), /aivs-login|小米账号|扫码|登录/u);

    const created = await (await fetch(`${base}/api/sessions`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({mode: 'password', deadlineMs: 5000}),
    })).json();
    assert.equal(created.ok, true);
    assert.equal(created.mode, 'password');
    assert.ok(created.url.startsWith('https://magpie.example/aivs-login/?sid='));
    assert.ok(created.url.endsWith('&mode=password'));
    const cancelled = await post(base, created.sid, 'cancel', {});
    assert.equal(cancelled.json.session.state, 'cancelled');
  } finally {
    child.kill('SIGTERM');
    await new Promise((resolve) => {
      if (child.exitCode !== null) resolve();
      else {
        child.once('exit', resolve);
        setTimeout(() => { try { child.kill('SIGKILL'); } catch {} resolve(); }, 3000).unref();
      }
    });
  }
});

test('ensureLoginServer reuses an existing healthy login page server', async () => {
  let runtimeCalls = 0;
  await withServer(async (action) => {
    if (action === 'qr_start') return {ok: true, flow: {stage: 'waiting', qr_data_url: pngDataUrl, expires_in: 60}};
    throw new Error(`unexpected ${action}`);
  }, async (service) => {
    const remote = await ensureLoginServer({
      port: service.port,
      publicUrl: 'https://magpie.example/aivs-login',
      createRuntime: async () => { runtimeCalls += 1; return {python: 'unused', sdk: '/unused'}; },
    });
    assert.equal(runtimeCalls, 0);
    assert.equal(remote.remote, true);
    const started = await startHostedLogin(remote, {mode: 'qr', deadlineMs: 3000});
    assert.ok(started.url.startsWith(`${service.publicUrl}/?sid=`));
    const started2 = await startHostedLogin(remote, {mode: 'password', deadlineMs: 3000});
    assert.ok(started2.url.endsWith('&mode=password'));
    started.cancel();
    started2.cancel();
    assert.equal((await started.callback()).type, 'failed');
    assert.equal((await started2.callback()).type, 'failed');
  });
});


test('local chat API validates input and returns reply with mp3 audio', async () => {
  const audio = Buffer.from('ID3fixture-mp3').toString('base64');
  const calls = [];
  await withServer(null, async (service) => {
    const base = service.publicUrl;
    const ok = await fetch(`${base}/api/chat`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: '你好', model: 'LX04', voice: '茉莉'}),
    });
    assert.equal(ok.status, 200);
    assert.deepEqual(await ok.json(), {ok: true, reply: '你好呀', audio_base64: audio, audio_mime: 'audio/mpeg'});
    assert.deepEqual(calls, [{text: '你好', include_audio: true, model_id: 'LX04', voice: '茉莉'}]);

    const tooLong = await fetch(`${base}/api/chat`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: '字'.repeat(201)}),
    });
    assert.equal(tooLong.status, 400);
    assert.match((await tooLong.json()).error, /200/u);
    const badModel = await fetch(`${base}/api/chat`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: '你好', model: '../bad'}),
    });
    assert.equal(badModel.status, 400);
    const upstreamError = await fetch(`${base}/api/chat`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: '触发错误'}),
    });
    assert.equal(upstreamError.status, 502);
    assert.equal(calls.length, 2);
  }, {
    chatRunner: async (args) => {
      calls.push(args);
      if (args.text === '触发错误') return {reply: '小爱出了点问题，请再试下吧'};
      return {reply: '你好呀', audio_base64: audio, audio_mime: 'audio/mpeg'};
    },
  });
});
