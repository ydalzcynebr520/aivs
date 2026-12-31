"use strict";

const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="lx04-csrf"]').content;
const player = $("player");
let models = [];
let voices = [];
let appReady = false;
let dialogueBusy = false;
let microphonePending = false;
let recording = null;
let authBusy = false;
let codeSent = false;
let loginActive = false;
let qrPoll = null;

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, body === undefined ? {cache: "no-store"} : {
      method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/json", "X-LX04-CSRF": csrf},
      body: JSON.stringify(body),
    });
  } catch {
    throw new Error("无法连接本机 Web 服务，请确认服务已启动。");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok || !result?.ok) throw new Error(result?.error || "本机服务返回了无效响应。");
  return result;
}

function note(id, text = "", isError = false) {
  const element = $(id);
  element.textContent = text;
  element.dataset.error = String(isError);
}

function option(value, label) {
  const entry = document.createElement("option");
  entry.value = value;
  entry.textContent = label;
  return entry;
}

function currentOptions() {
  return {
    model_id: $("model").value === "custom" ? $("custom-model").value.trim() : $("model").value,
    voice: $("voice").value || null,
    volume: $("default-volume").checked ? null : Number($("volume").value),
    auto_play: $("auto-play").checked,
  };
}

function renderOptions() {
  const current = currentOptions();
  const usingCustom = $("model").value === "custom";
  $("custom-field").hidden = !usingCustom;
  $("custom-model").required = usingCustom;
  $("custom-model").disabled = !usingCustom;
  $("volume").disabled = current.volume === null;
  $("volume-label").value = current.volume ?? "默认";
  const voice = voices.find(({id}) => id === current.voice);
  $("current-settings").textContent = `${current.model_id || "自定义模型"} · ${voice?.name || "默认音色"} · ${current.volume ?? "默认"}音量`;
  if (!current.auto_play) stopAudio();
}

function applySettings(settings) {
  const known = models.some(({id}) => id === settings.model_id);
  $("model").value = known ? settings.model_id : "custom";
  $("custom-model").value = known ? "" : settings.model_id;
  $("voice").value = settings.voice || "";
  $("default-volume").checked = settings.volume === null;
  $("volume").value = settings.volume ?? 60;
  $("auto-play").checked = settings.auto_play;
  renderOptions();
}

function renderCredential(status) {
  const indicator = $("connection");
  indicator.dataset.state = status.token_valid ? "ready" : status.initialized || status.login_seed_exists ? "expired" : "idle";
  indicator.textContent = status.token_valid ? "凭证可用" : status.initialized ? "凭证已到期" : status.login_seed_exists ? "待签发凭证" : "尚未登录";
  $("seed").textContent = status.login_seed_exists ? "本地登录种子已就绪" : "无本地登录种子";
  $("expires").textContent = status.expires_at ? new Date(status.expires_at).toLocaleString("zh-CN") : "—";
  const remaining = status.remaining_seconds;
  $("remaining").textContent = remaining == null ? "—" : `${Math.floor(remaining / 86400)} 天 ${Math.floor(remaining % 86400 / 3600)} 小时 ${Math.floor(remaining % 3600 / 60)} 分 ${remaining % 60} 秒`;
  for (const kind of ["access", "refresh"]) {
    const hash = status[`${kind}_token_sha256_prefix`];
    const length = status[`${kind}_token_length`];
    $(`${kind}-fingerprint`).textContent = [hash, length == null ? null : `${length} 字符`].filter(Boolean).join(" · ") || "—";
  }
}

function renderEvents(summary) {
  $("event-meta").textContent = summary
    ? `${summary.kind === "call" ? "语音通话" : "文本对话"} · ${summary.latency_ms} ms · ${summary.event_count} 个事件 · ${summary.binary_frames} 帧音频`
    : "完成一次对话后显示事件统计。";
  $("event-list").replaceChildren();
  for (const event of summary?.events || []) {
    const item = document.createElement("li");
    item.textContent = `${event.namespace}.${event.name}`;
    $("event-list").append(item);
  }
}

function stopAudio() {
  player.pause();
  player.removeAttribute("src");
  player.load();
  $("stop-audio").disabled = true;
}

async function playAudio(encoded) {
  player.src = `data:audio/mpeg;base64,${encoded}`;
  $("stop-audio").disabled = false;
  try {
    await player.play();
  } catch (error) {
    if (error.name !== "AbortError") note("dialogue-note", "浏览器未能播放语音，请点击消息下方的「播放语音」。", true);
  }
}

function addMessage(label, text, mine = false, audio = null) {
  $("empty-chat").hidden = true;
  const article = document.createElement("article");
  article.className = mine ? "message mine" : "message";
  const heading = document.createElement("small");
  heading.textContent = label;
  const bubble = document.createElement("p");
  bubble.className = "bubble";
  bubble.textContent = text;
  article.append(heading, bubble);
  if (audio) {
    const play = document.createElement("button");
    play.type = "button";
    play.className = "quiet";
    play.textContent = "播放语音";
    play.addEventListener("click", () => playAudio(audio));
    article.append(play);
  }
  const messages = $("messages");
  messages.append(article);
  messages.scrollTop = messages.scrollHeight;
}

function dialogueControls() {
  $("send-chat").disabled = !appReady || dialogueBusy || Boolean(recording) || microphonePending;
  $("record").disabled = !appReady || dialogueBusy || microphonePending || Boolean(recording?.stopping);
  $("clear-chat").disabled = dialogueBusy;
}

async function submitDialogue(kind, content) {
  if (dialogueBusy || !$("settings-form").reportValidity()) return;
  const {model_id, voice, volume} = currentOptions();
  const isCall = kind === "call";
  dialogueBusy = true;
  dialogueControls();
  if (!isCall) addMessage("你", content, true);
  note("dialogue-note", isCall ? "正在识别语音并等待小爱回复…" : "正在等待小爱回复…");
  try {
    const input = isCall ? {pcm_base64: content} : {text: content};
    const result = await api(`/api/${kind}`, {model_id, voice, volume, ...input});
    if (isCall) addMessage("语音识别", result.transcript || "未识别到文字", true);
    const reply = [result.reply, ...(result.display_texts || [])].filter(Boolean).join("\n");
    const label = `小爱 · ${result.latency_ms} ms · ${result.event_count} 个事件`;
    addMessage(label, reply || (result.audio ? "语音回复" : "本次没有返回回复内容"), false, result.audio);
    renderEvents(result.diagnostics);
    note("dialogue-note", result.audio_overflow ? "语音回复超过 SDK 的音频大小限制。" : "");
    if (result.audio && $("auto-play").checked) void playAudio(result.audio);
    void api("/api/status").then(renderCredential).catch(() => {});
  } catch (error) {
    note("dialogue-note", error.message, true);
  } finally {
    dialogueBusy = false;
    dialogueControls();
  }
}

async function encodePcm(capture) {
  const size = Math.min(480000, Math.floor(capture.frames * 16000 / capture.sampleRate));
  const offline = new OfflineAudioContext(1, size, 16000);
  const source = offline.createBufferSource();
  source.buffer = offline.createBuffer(1, capture.frames, capture.sampleRate);
  const input = source.buffer.getChannelData(0);
  let offset = 0;
  for (const chunk of capture.chunks) {
    input.set(chunk, offset);
    offset += chunk.length;
  }
  source.connect(offline.destination);
  source.start();
  const rendered = await offline.startRendering();
  const samples = rendered.getChannelData(0);
  const pcm = new DataView(new ArrayBuffer(samples.length * 2));
  for (let i = 0; i < samples.length; i++) {
    const sample = Math.max(-1, Math.min(1, samples[i]));
    pcm.setInt16(i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
  }
  const bytes = new Uint8Array(pcm.buffer);
  const parts = [];
  for (let i = 0; i < bytes.length; i += 8192) {
    parts.push(String.fromCharCode(...bytes.subarray(i, i + 8192)));
  }
  return btoa(parts.join(""));
}

function releaseRecording(capture) {
  capture.stream?.getTracks().forEach((track) => track.stop());
  if (capture.context && capture.context.state !== "closed") void capture.context.close().catch(() => {});
  recording = null;
  $("record").textContent = "开始录音";
  $("record-meter").hidden = true;
  $("discard").hidden = true;
  dialogueControls();
}

async function finishRecording(capture) {
  if (recording !== capture) return;
  microphonePending = true;
  releaseRecording(capture);
  if (capture.frames < capture.sampleRate) {
    note("dialogue-note", "录音不足 1 秒，请重新录制。", true);
  } else {
    note("dialogue-note", "正在转换录音…");
    try {
      await submitDialogue("call", await encodePcm(capture));
    } catch {
      note("dialogue-note", "无法转换录音，请重新录制。", true);
    }
  }
  microphonePending = false;
  dialogueControls();
}

async function startRecording() {
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    note("dialogue-note", "麦克风需要安全上下文。请从本机回环地址（localhost 或 127.0.0.1）打开页面。", true);
    return;
  }
  if (!window.AudioContext || !window.AudioWorkletNode || !window.OfflineAudioContext) {
    note("dialogue-note", "当前浏览器不支持所需的 Web Audio 录音功能。", true);
    return;
  }
  if (!$("settings-form").reportValidity()) return;
  stopAudio();
  microphonePending = true;
  dialogueControls();
  note("dialogue-note", "正在请求麦克风权限…");
  const capture = {chunks: [], frames: 0, stopping: false};
  try {
    capture.context = new AudioContext();
    capture.sampleRate = capture.context.sampleRate;
    await capture.context.resume();
    capture.stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1}});
    await capture.context.audioWorklet.addModule("/static/recorder.js");
    const input = capture.context.createMediaStreamSource(capture.stream);
    capture.node = new AudioWorkletNode(capture.context, "aivs-pcm-recorder");
    capture.node.port.onmessage = ({data}) => {
      if (recording !== capture) return;
      if (data.done) {
        void finishRecording(capture);
        return;
      }
      capture.chunks.push(data.samples);
      capture.frames = data.total;
      const seconds = Math.floor(capture.frames / capture.sampleRate);
      $("record-time").textContent = `0:${String(seconds).padStart(2, "0")}`;
      $("level").value = data.peak;
    };
    const failed = () => {
      if (recording !== capture) return;
      releaseRecording(capture);
      note("dialogue-note", "麦克风录音已中断，请重新录制。", true);
    };
    capture.node.onprocessorerror = failed;
    capture.stream.getAudioTracks()[0].addEventListener("ended", failed);
    recording = capture;
    input.connect(capture.node).connect(capture.context.destination);
    $("record").textContent = "结束并发送";
    $("record-time").textContent = "0:00";
    $("level").value = 0;
    $("record-meter").hidden = false;
    $("discard").hidden = false;
    note("dialogue-note", "录音中，满 30 秒自动发送。");
  } catch (error) {
    releaseRecording(capture);
    const message = ["NotAllowedError", "SecurityError"].includes(error.name)
      ? "麦克风权限不足，请在浏览器中允许本站使用麦克风。"
      : "无法启动录音，请检查麦克风是否可用。";
    note("dialogue-note", message, true);
  } finally {
    microphonePending = false;
    dialogueControls();
  }
}

function optionalDid() {
  const field = $("miot-did");
  if (!field.checkValidity()) throw new Error("设备标识须为 1–24 位数字。");
  return field.value ? {miot_did: field.value} : {};
}

function stopQr() {
  if (qrPoll) clearTimeout(qrPoll.timer);
  qrPoll = null;
  $("qr-panel").hidden = true;
  $("qr-image").removeAttribute("src");
}

function showChallenges(stage, result = {}) {
  loginActive = ["qr_waiting", "starting", "issuing", "captcha", "2fa"].includes(stage);
  $("password-form").hidden = true;
  $("show-password").setAttribute("aria-expanded", "false");
  $("password").value = "";
  $("captcha-form").hidden = stage !== "captcha";
  $("verify-form").hidden = stage !== "2fa";
  $("cancel-login").hidden = !loginActive;
  $("cancel-login").disabled = stage === "issuing";
  if (stage === "captcha") {
    $("captcha-code").value = "";
    $("captcha-image").hidden = !result.captcha_data_url;
    if (result.captcha_data_url) $("captcha-image").src = result.captcha_data_url;
    else $("captcha-image").removeAttribute("src");
  } else {
    $("captcha-image").removeAttribute("src");
  }
  if (stage === "2fa" && result.methods) {
    $("verify-method").replaceChildren(...result.methods.map(({type, label}) => option(type, label)));
    codeSent = false;
    $("verify-code").value = "";
  }
  if (stage !== "qr_waiting" && stage !== "issuing") stopQr();
}

function authControls() {
  $("start-qr").disabled = authBusy || loginActive;
  $("show-password").disabled = authBusy || loginActive;
  for (const id of ["password-form", "captcha-form", "verify-form"]) {
    for (const button of $(id).querySelectorAll("button")) button.disabled = authBusy;
  }
  $("verify-submit").disabled = authBusy || !codeSent;
}

async function authResult(result) {
  const stage = result.need || result.stage;
  showChallenges(stage, result);
  const messages = {captcha: "请输入图形验证码。", "2fa": "请选择二次验证方式并发送验证码。",
    cancelled: "已取消登录。", done: "登录成功，AIVS 凭证已签发。"};
  note("auth-note", result.error || result.message || messages[stage] || "", Boolean(result.error));
  if (stage === "done") renderCredential(await api("/api/status"));
  authControls();
}

async function pollQr(poll) {
  if (qrPoll !== poll) return;
  try {
    const status = await api("/api/auth/qr/status");
    if (qrPoll !== poll) return;
    if (status.attempt_id !== poll.id) {
      await authResult({stage: "cancelled"});
      return;
    }
    if (!["qr_waiting", "issuing", "starting"].includes(status.stage)) {
      await authResult({...status, ...status.result});
      return;
    }
    $("cancel-login").disabled = status.stage === "issuing";
    if (status.stage === "issuing") $("qr-panel").hidden = true;
    $("qr-countdown").textContent = status.stage === "qr_waiting" && poll.deadline
      ? `约 ${Math.max(0, Math.ceil((poll.deadline - Date.now()) / 1000))} 秒后过期` : "";
    note("auth-note", status.stage === "issuing" ? "正在签发 AIVS 凭证…" : "等待在小米设备上确认登录…");
  } catch (error) {
    if (qrPoll === poll) note("auth-note", error.message, true);
  }
  if (qrPoll === poll) poll.timer = setTimeout(() => pollQr(poll), 1000);
}

function watchQr(result) {
  stopQr();
  showChallenges("qr_waiting");
  if (result.qr_data_url) {
    $("qr-image").src = result.qr_data_url;
    $("qr-hint").textContent = result.qr_tips;
    $("qr-panel").hidden = false;
  }
  qrPoll = {id: result.attempt_id, deadline: result.expires_in ? Date.now() + result.expires_in * 1000 : null};
  void pollQr(qrPoll);
}

async function authWork(operation) {
  if (authBusy) return;
  authBusy = true;
  authControls();
  note("auth-note", "正在处理登录请求…");
  try {
    await operation();
  } catch (error) {
    note("auth-note", error.message, true);
    // Reconcile a stale challenge after it expires or another tab changes it.
    const status = await api("/api/auth/status").catch(() => null);
    if (status && !["captcha", "2fa", "qr_waiting", "issuing", "starting"].includes(status.stage)) {
      showChallenges(status.stage);
    }
  } finally {
    authBusy = false;
    authControls();
  }
}

async function credentialWork(action) {
  if (action === "logout" && !window.confirm("确认退出小米账号？本地 AIVS 凭证和登录种子将被清除。")) return;
  const controls = document.querySelectorAll(".credential-actions button");
  for (const button of controls) button.disabled = true;
  note("credential-note", "正在处理凭证…");
  try {
    const result = await api(action === "logout" ? "/api/auth/logout" : `/api/credentials/${action}`,
      action === "issue" ? optionalDid() : {});
    if (action === "logout") {
      showChallenges("idle");
      authControls();
      $("username").value = "";
      note("auth-note");
      renderEvents(null);
    }
    renderCredential(await api("/api/status"));
    const text = action === "logout" ? "已退出登录。" : result.token_changed ? "操作完成，凭证指纹已更新。" : "操作完成，凭证指纹无变化。";
    note("credential-note", text);
  } catch (error) {
    note("credential-note", error.message, true);
  } finally {
    for (const button of controls) button.disabled = false;
  }
}

$("settings-form").addEventListener("input", renderOptions);
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  note("settings-note", "正在保存…");
  try {
    const {settings} = await api("/api/settings", currentOptions());
    applySettings(settings);
    note("settings-note", "已保存默认设置。");
  } catch (error) {
    note("settings-note", error.message, true);
  } finally {
    button.disabled = false;
  }
});
$("chat-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("chat-text");
  const text = input.value.trim();
  if (!text || dialogueBusy || recording || microphonePending || !$("settings-form").reportValidity()) return;
  input.value = "";
  void submitDialogue("chat", text);
});
$("record").addEventListener("click", () => {
  if (!recording) {
    void startRecording();
  } else {
    recording.stopping = true;
    recording.node.port.postMessage("stop");
    dialogueControls();
  }
});
$("discard").addEventListener("click", () => {
  if (recording) releaseRecording(recording);
  note("dialogue-note", "已丢弃录音，可以重新录制。");
});
$("clear-chat").addEventListener("click", () => {
  stopAudio();
  $("messages").querySelectorAll(".message").forEach((message) => message.remove());
  $("empty-chat").hidden = false;
  note("dialogue-note");
});
$("stop-audio").addEventListener("click", stopAudio);
$("mute-audio").addEventListener("change", (event) => { player.muted = event.target.checked; });
player.addEventListener("ended", stopAudio);
$("show-password").addEventListener("click", () => {
  const form = $("password-form");
  form.hidden = !form.hidden;
  $("password").value = "";
  $("show-password").setAttribute("aria-expanded", String(!form.hidden));
  if (!form.hidden) $("username").focus();
});
$("start-qr").addEventListener("click", () => authWork(async () => watchQr(await api("/api/auth/qr/start", optionalDid()))));
$("cancel-login").addEventListener("click", () => authWork(async () => authResult(await api("/api/auth/cancel", {}))));
$("password-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("password");
  const password = input.value;
  input.value = "";
  void authWork(async () => authResult(await api("/api/auth/password", {username: $("username").value, password, ...optionalDid()})));
});
for (const [form, code, endpoint] of [["captcha-form", "captcha-code", "captcha"], ["verify-form", "verify-code", "verify"]]) {
  $(form).addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $(code);
    const value = input.value;
    input.value = "";
    void authWork(async () => authResult(await api(`/api/auth/${endpoint}`, {code: value})));
  });
}
$("verify-method").addEventListener("change", () => { codeSent = false; authControls(); });
$("send-code").addEventListener("click", () => authWork(async () => {
  codeSent = false;
  $("verify-code").value = "";
  const result = await api("/api/auth/send-code", {method: $("verify-method").value});
  codeSent = true;
  note("auth-note", result.message);
  $("verify-code").focus();
}));
for (const [button, action] of [["refresh-token", "refresh"], ["issue-token", "issue"], ["rotate-device", "rotate-device"], ["logout", "logout"]]) {
  $(button).addEventListener("click", () => credentialWork(action));
}

async function initialize() {
  dialogueControls();
  try {
    const [catalogue, status, auth, history] = await Promise.all([
      api("/api/models"), api("/api/status"), api("/api/auth/status"), api("/api/events"),
    ]);
    models = catalogue.device_models;
    voices = catalogue.voices;
    $("model").replaceChildren(...models.map(({id, name, verified}) => option(id,
      verified ? `${id} · ${name}（已验证）` : `${id}（未验证）`)), option("custom", "自定义模型…"));
    $("voice").replaceChildren(option("", "使用默认音色"), ...voices.map(({id, name, description}) => option(id, `${name} · ${description}`)));
    applySettings(status.settings);
    renderCredential(status);
    renderEvents(history.events[0]);
    $("version").textContent = `SDK ${status.sdk_version}`;
    if (auth.method === "qr" && ["qr_waiting", "issuing", "starting"].includes(auth.stage)) watchQr(auth);
    else if (["captcha", "2fa", "action"].includes(auth.stage)) await authResult({...auth, ...auth.result});
    appReady = true;
  } catch (error) {
    $("connection").textContent = "状态不可用";
    note("dialogue-note", error.message, true);
  } finally {
    dialogueControls();
  }
}

void initialize();
