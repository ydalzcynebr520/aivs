import {randomUUID} from 'node:crypto';

export const PROVIDER_ID = 'aivs-xiaoai';
export const PROVIDER_NAME = '小爱同学 AIVS';

const DAY_MS = 24 * 60 * 60 * 1000;
const INSTRUCTIONS = '在浏览器中打开小米登录页，使用小米账号扫码或按页面提示登录；完成后会自动保存登录状态。';
const START_FAILED = '无法生成小米账号登录页，请重新发起。';
const URL_MISSING = '无法获取小米账号登录页地址，请重新发起。';
const INVALID_CREDENTIALS = '登录完成但凭证未生效，请重试。';
const expired = () => ({type: 'failed', error: '登录页已过期，请重新发起登录。'});
const failed = (error) => ({type: 'failed', error});

export function hasUsableCredentials(status) {
  return status?.logged_in === true && status.token_valid === true;
}

export function oauthFieldsFromStatus(status, previous) {
  const expires = Date.parse(status?.expires_at);
  return {
    refresh: status?.refresh_token_sha256_prefix || previous?.refresh || 'aivs-sdk',
    access: status?.access_token_sha256_prefix || previous?.access || 'aivs-sdk',
    expires: Number.isFinite(expires) ? expires : Number(previous?.expires) || Date.now() + 30 * DAY_MS,
    accountId: PROVIDER_NAME,
    uid: PROVIDER_ID,
  };
}

function validLoginUrl(value) {
  if (typeof value !== 'string' || !value || value.length > 4096) return '';
  try {
    const url = new URL(value);
    const host = url.hostname.toLowerCase();
    if (url.protocol !== 'https:' || !(host === 'account.xiaomi.com' || host.endsWith('.account.xiaomi.com'))) return '';
    return url.href;
  } catch {
    return '';
  }
}

function bridgeMessage(result, fallback) {
  // login-qr-start/poll expose only the bridge's fixed public error strings.
  const message = result?.error;
  return typeof message === 'string' && message.trim() && message.length <= 200 ? message : fallback;
}

// startQrLogin mirrors WorkBuddy's browser sign-in: the browser opens Xiaomi's
// own hosted login page (reachable from a server deployment), while the plugin
// keeps polling the bridge session on the server. No loopback HTTP server is
// started and no 127.0.0.1 URL is ever handed to the browser.
export async function startQrLogin(invoke, {
  intervalMs = 1200, deadlineMs = 5 * 60 * 1000, maxPollFailures = 3, signal, startupMs = 15000,
} = {}) {
  const aborter = new AbortController();
  const bridgeOptions = {signal: aborter.signal};
  const watched = new Set();
  let sessionId;
  let finished = false;
  let ending = false;
  let failures = 0;
  let pollTimer;
  let deadlineTimer;
  let resolveCompletion;
  const completion = new Promise((resolve) => { resolveCompletion = resolve; });

  function cancelSession(id) {
    if (!id) return;
    void Promise.resolve().then(() => invoke('login-qr-cancel', {session_id: id}, {timeoutMs: 3000})).catch(() => {});
  }

  function cleanup() {
    clearTimeout(deadlineTimer);
    clearTimeout(pollTimer);
    for (const watchedSignal of watched) watchedSignal.removeEventListener('abort', cancel);
    watched.clear();
  }

  function finish(result, cancelBridge = false) {
    if (finished) return completion;
    finished = true;
    ending = true;
    cleanup();
    aborter.abort();
    if (cancelBridge) cancelSession(sessionId);
    resolveCompletion(result);
    return completion;
  }

  function cancel() {
    return finish(failed('登录已取消。'), true);
  }

  function watch(abortSignal) {
    if (!abortSignal || finished || watched.has(abortSignal)) return;
    if (abortSignal.aborted) {
      cancel();
      return;
    }
    watched.add(abortSignal);
    abortSignal.addEventListener('abort', cancel, {once: true});
  }

  function terminal(stage, result, cancelBridge = false) {
    if (finished || ending) return;
    finish(result, cancelBridge);
  }

  function displayStatus(result) {
    switch (result?.stage) {
      case 'starting':
      case 'waiting':
      case 'issuing':
        return false;
      case 'expired':
        terminal('expired', expired(), true);
        return true;
      case 'done':
        if (!hasUsableCredentials(result.result)) {
          terminal('error', failed(INVALID_CREDENTIALS), true);
          return true;
        }
        terminal('done', {type: 'success', ...oauthFieldsFromStatus(result.result)});
        return true;
      case 'error': {
        const message = bridgeMessage(result, '小米账号登录失败，请重新发起。');
        terminal('error', failed(message), true);
        return true;
      }
      case 'cancelled':
        terminal('cancelled', failed('登录已取消。'));
        return true;
      case 'idle': {
        const message = '登录会话已结束或被替换，请重新发起。';
        terminal('error', failed(message), true);
        return true;
      }
      default:
        throw new Error('Unexpected QR status');
    }
  }

  async function poll() {
    if (finished || ending) return;
    try {
      const result = await invoke('login-qr-poll', {session_id: sessionId}, bridgeOptions);
      if (finished || ending) return;
      if (!displayStatus(result)) {
        failures = 0;
        if (!finished && !ending) pollTimer = setTimeout(poll, intervalMs);
      }
    } catch {
      if (finished || ending) return;
      failures += 1;
      if (failures >= maxPollFailures) {
        const message = '连续读取登录状态失败，请重新发起。';
        return terminal('error', failed(message), true);
      }
      pollTimer = setTimeout(poll, intervalMs);
    }
  }

  deadlineTimer = setTimeout(() => {
    terminal('deadline', failed('登录超时，请重新发起。'), true);
  }, deadlineMs);

  watch(signal);
  if (finished) return completion;

  sessionId = randomUUID().replaceAll('-', '');
  let first;
  try {
    first = await invoke('login-qr-start', {restart: true, session_id: sessionId}, bridgeOptions);
  } catch {
    if (finished) return completion;
    return finish(failed(signal?.aborted ? '登录已取消。' : START_FAILED), !signal?.aborted);
  }
  if (finished) return completion;
  if (!first || typeof first !== 'object') return finish(failed(START_FAILED), true);
  if (first.stage === 'done') {
    if (hasUsableCredentials(first.result)) {
      const result = {type: 'success', ...oauthFieldsFromStatus(first.result)};
      return {url: '', instructions: '', method: 'auto', callback: async () => result, cancel() {}};
    }
    return finish(failed(INVALID_CREDENTIALS), true);
  }
  if (first.stage !== 'waiting' && first.stage !== 'starting') {
    if (displayStatus(first)) return completion;
  }

  // Wait briefly for the detached worker to publish the hosted login URL.
  const startupDeadline = Date.now() + Math.min(startupMs, deadlineMs);
  let state = first;
  while (!finished && state?.stage !== 'waiting' && Date.now() < startupDeadline) {
    if (!state || !['starting', 'waiting'].includes(state.stage)) {
      if (displayStatus(state)) return completion;
      return finish(failed(START_FAILED), true);
    }
    await new Promise((resolve) => setTimeout(resolve, Math.min(intervalMs, 250)));
    if (finished) return completion;
    try {
      state = await invoke('login-qr-poll', {session_id: sessionId}, bridgeOptions);
    } catch {
      if (finished) return completion;
      return finish(failed(START_FAILED), true);
    }
    if (finished) return completion;
  }
  if (finished) return completion;
  if (state?.stage === 'waiting' || state?.stage === 'done' || state?.stage === 'error'
      || state?.stage === 'expired' || state?.stage === 'idle') {
    if (state.stage !== 'waiting' && displayStatus(state)) return completion;
  }
  if (state?.stage !== 'waiting') {
    return finish(failed(URL_MISSING), true);
  }
  const url = validLoginUrl(state.login_url ?? first.login_url);
  if (!url) return finish(failed(URL_MISSING), true);

  pollTimer = setTimeout(poll, intervalMs);
  return {
    url, instructions: INSTRUCTIONS, method: 'auto',
    async callback(_code, {signal: callbackSignal} = {}) {
      watch(callbackSignal);
      return completion;
    },
    cancel,
  };
}
