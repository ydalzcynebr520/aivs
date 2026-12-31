"""One-request JSON bridge between Magpie's Bun host and the bundled SDK."""

import argparse
import base64
import binascii
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import wave
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import urlparse

from qr_session import (ACTIVE, EXPIRY_GRACE, ISSUE_ERROR, QR_ERROR, QR_TIPS, START_ERROR,
                        QrSessionStore, file_lock)
from sdk_runtime import load_sdk

MAX_WAV = 2 * 1024 * 1024
MAX_SEED = 64 * 1024
MAX_PCM = 30 * 16000 * 2
MAX_INPUT = 4 * 1024 * 1024
MAX_QR_PNG = 512 * 1024
MAX_LOGIN_URL = 4096
OPTIONS = ("model_id", "voice", "volume", "asr_lang", "asr_vad", "asr_partial_result",
           "tts_lang", "tts_codec", "tts_audio_type",
           "locale_lang", "locale_location", "locale_region")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,32}")
SESSION_ID = re.compile(r"[a-f0-9]{32}")
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
DEFAULT_DID = "100000001"
DEVICE_MODELS = (
    ("LX04", "小爱触屏音箱", True),
    ("LX05", "小爱音箱 LX05", False),
    ("LX06", "小爱音箱 LX06", False),
    ("L05B", "小爱音箱 L05B", False),
    ("L06A", "小爱音箱 L06A", False),
    ("L07A", "小爱音箱 L07A", False),
    ("X08A", "小爱音箱 X08A", False),
    ("S12", "小爱音箱 S12", False),
    ("X10A", "小爱音箱 X10A", False),
)
LOGIN_MESSAGE = "请先登录小米账号，可使用扫码登录、账号密码登录或导入登录种子。"
UPSTREAM_MESSAGE = "小爱 AIVS 操作失败，请检查 SDK 配置、账号状态或网络。"
TIMEOUT_MESSAGE = "小爱 AIVS 操作超时，请稍后重试。"


class BridgeError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def invalid(message):
    raise BridgeError("invalid_args", message)


def checked_fields(args, allowed):
    if not isinstance(args, dict) or not args.keys() <= set(allowed):
        invalid("请求参数必须是 JSON 对象，且不能包含未知字段。")


def text_arg(args, key, limit, label, *, strip=True):
    value = args.get(key)
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or not value.strip()
            or re.search(r"[\ud800-\udfff]", value)):
        invalid(f"{label}必须为 1–{limit} 个字符。")
    return value.strip() if strip else value


def flag(args, key):
    value = args.get(key, False)
    if type(value) is not bool:
        invalid("布尔参数必须使用 true 或 false。")
    return value


def did_value(value, allow_number=False):
    if allow_number and type(value) is int and 0 <= value < 10**24:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,24}", value):
        invalid("miot_did 必须是 1–24 位数字。")
    return value


def optional_did(args):
    return did_value(args["miot_did"]) if "miot_did" in args else None


def qr_session_id(args, key="session_id"):
    value = args.get(key)
    if key in args and (not isinstance(value, str) or not SESSION_ID.fullmatch(value)):
        invalid("扫码会话 ID 格式无效。")
    return value


def safe_login_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_LOGIN_URL or not value.strip():
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or not (host == "account.xiaomi.com" or host.endswith(".account.xiaomi.com")):
        return None
    return value


def read_local(value, limit, label):
    path = Path(value)
    if not path.is_absolute() or "\0" in value or re.match(r"[\\/]{2}", value):
        invalid(f"请提供有效的{label}本地绝对路径。")
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            invalid(f"{label}超出大小限制或不是普通文件。")
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        invalid(f"无法读取{label}。")
    if not data or len(data) > limit:
        invalid(f"{label}为空或超出大小限制。")
    return data


def decode_base64(value, limit, label):
    if not isinstance(value, str) or not 1 <= len(value) <= 4 * ((limit + 2) // 3):
        invalid(f"{label}为空、格式无效或超出大小限制。")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        invalid(f"{label}的 Base64 编码无效。")
    if not data or len(data) > limit:
        invalid(f"{label}为空或超出大小限制。")
    return data


def wav_pcm(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (16000, 1, 2, "NONE"):
                invalid("WAV 必须是 16 kHz 单声道 16-bit PCM。")
            frames = wav.getnframes()
            if not 0 < frames <= MAX_PCM // 2:
                invalid("WAV 必须包含音频，且时长不得超过 30 秒。")
            pcm = wav.readframes(frames + 1)
            if len(pcm) != frames * 2:
                invalid("WAV 音频数据不完整或长度无效。")
            return pcm
    except (OSError, ValueError, EOFError, wave.Error):
        invalid("无法解析 WAV，请检查 16 kHz 单声道 PCM16LE 格式。")


def voice_pcm(args):
    sources = [key for key in ("wav_path", "wav_base64", "pcm_base64") if key in args]
    if len(sources) != 1:
        invalid("wav_path、wav_base64、pcm_base64 必须且只能提供一个。")
    source = sources[0]
    if source == "pcm_base64":
        pcm = decode_base64(args[source], MAX_PCM, "PCM")
        if len(pcm) % 2:
            invalid("PCM16LE 的字节长度必须为偶数。")
        return pcm
    data = (read_local(text_arg(args, source, 32767, "WAV 路径", strip=False), MAX_WAV, "WAV 文件")
            if source == "wav_path" else decode_base64(args[source], MAX_WAV, "WAV"))
    return wav_pcm(data)


def safe_status(status, seed_exists, version, *, seed_bundle_exists=False):
    initialized = status.get("initialized") is True
    expires = status.get("expires_at")
    if not isinstance(expires, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", expires):
        expires = None
    result = {"initialized": initialized, "logged_in": initialized, "token_valid": status.get("token_valid") is True,
              "expires_at": expires, "login_seed_exists": bool(seed_exists),
              "seed_bundle_exists": bool(seed_bundle_exists), "sdk_version": version}
    for key in ("remaining_seconds", "access_token_length", "refresh_token_length"):
        value = status.get(key)
        result[key] = value if type(value) is int and value >= 0 else None
    for key in ("access_token_sha256_prefix", "refresh_token_sha256_prefix"):
        value = status.get(key)
        result[key] = value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{12}", value) else None
    return result


def diagnostics(result):
    names = []
    seen = set()
    for event in result.get("events", []):
        if not isinstance(event, dict):
            continue
        pair = (event.get("namespace"), event.get("name"))
        if all(isinstance(name, str) and EVENT_NAME.fullmatch(name) for name in pair) and pair not in seen:
            seen.add(pair)
            names.append(".".join(pair))
            if len(names) == 50:
                break
    latency = result.get("latency_ms")
    summary = {"events": names, "latency_ms": latency if type(latency) in (int, float) and math.isfinite(latency) else 0}
    for key in ("event_count", "binary_frames"):
        value = result.get(key)
        summary[key] = value if type(value) is int and value >= 0 else 0
    return summary


def token_changed(before, after):
    return any(before[key] != after[key] for key in ("access_token_sha256_prefix", "refresh_token_sha256_prefix"))


def seed_values(args):
    if "seed_path" in args:
        if "service_token" in args or "user_id" in args:
            invalid("种子文件和 service_token、user_id 不能同时提供。")
        data = read_local(text_arg(args, "seed_path", 32767, "种子路径", strip=False), MAX_SEED, "种子文件")
        try:
            seed = json.loads(data.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            invalid("种子文件必须是有效的 UTF-8 JSON。")
        if not isinstance(seed, dict):
            invalid("种子文件必须包含 JSON 对象。")
    else:
        seed = args
    token = text_arg(seed, "service_token", 16384, "service_token", strip=False)
    user = seed.get("user_id")
    if seed is not args and type(user) is int and 0 <= user < 10**128:
        user = str(user)
    user = text_arg({"user_id": user}, "user_id", 128, "user_id")
    did = optional_did(args)
    if did is None and seed.get("miot_did") not in (None, ""):
        did = did_value(seed["miot_did"], allow_number=True)
    return token, user, did


def existing_did(manager, suggested):
    if suggested is not None:
        return suggested
    current = (manager.load() or {}).get("device", {}).get("miot_did")
    return str(current or DEFAULT_DID)


def stage_login(manager, token, user, did, rotate):
    # The SDK saves the seed before making the network request. Stage both SDK
    # writes in memory so a cancelled QR or failed issuance cannot change them.
    seeds, states = [], []
    save_seed, save_state = manager.install_login_seed, manager.save
    manager.install_login_seed, manager.save = seeds.append, states.append
    try:
        manager.login_with_seed(token, user, did, rotate_virtual_device=rotate)
    finally:
        manager.install_login_seed, manager.save = save_seed, save_state
    return seeds[0], states[0]


class Bridge:
    def __init__(self, sdk, source_dir, defaults):
        self.sdk = sdk
        self.source_dir = source_dir
        self.store = QrSessionStore(sdk.data_dir)
        self.credentials_lock = sdk.data_dir / "magpie-credentials.lock"
        self.voice_ids = {voice["id"] for voice in sdk.voices}
        self.defaults = {
            "model_id": "LX04", "voice": None, "volume": None,
            "asr_lang": "zh-CN", "asr_vad": False, "asr_partial_result": False,
            "tts_lang": "zh-CN", "tts_codec": "MP3", "tts_audio_type": "STREAM",
            "locale_lang": "zh-CN", "locale_location": "CN", "locale_region": "MAINLAND",
        }
        checked_fields(defaults, OPTIONS)
        self.defaults.update(self.dialogue_options(defaults))

    def dialogue_options(self, args):
        options = {}
        if "model_id" in args:
            value = args["model_id"]
            if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
                invalid("model_id 须为 1–32 位字母、数字、下划线或连字符，以字母或数字开头。")
            options["model_id"] = value
        if "voice" in args and args["voice"] is not None:
            value = self.sdk.resolve_voice(text_arg(args, "voice", 32, "音色"))
            if value not in self.voice_ids:
                invalid("音色不在 SDK 支持列表中，请使用 voices 查询。")
            options["voice"] = value
        elif "voice" in args:
            options["voice"] = None
        if "volume" in args and args["volume"] is not None:
            value = args["volume"]
            if type(value) is not int or not 1 <= value <= 100:
                invalid("音量必须为 1–100 的整数。")
            options["volume"] = value
        elif "volume" in args:
            options["volume"] = None
        for key in ("asr_lang", "tts_lang", "locale_lang"):
            if key in args:
                value = args[key]
                if not isinstance(value, str) or len(value) > 16 or not LANGUAGE.fullmatch(value):
                    invalid("语言代码须为 zh-CN、en-US 等 BCP 47 格式。")
                options[key] = value
        for key in ("tts_codec", "tts_audio_type", "locale_location", "locale_region"):
            if key in args:
                value = args[key]
                if not isinstance(value, str) or not TOKEN.fullmatch(value):
                    invalid("语音或区域配置须为 1–32 位字母、数字、下划线、点或连字符。")
                options[key] = value
        for key in ("asr_vad", "asr_partial_result"):
            if key in args:
                value = args[key]
                if type(value) is not bool:
                    invalid("布尔参数必须使用 true 或 false。")
                options[key] = value
        return options

    def credentials(self, manager, status=None):
        status = manager.status() if status is None else status
        return safe_status(status, manager.login_seed_path.is_file(), self.sdk.version,
                           seed_bundle_exists=manager.seed_bundle_path.is_file())

    def defaults_result(self):
        return {f"default_{key}": value for key, value in self.defaults.items()}

    def require_login(self, manager, status):
        if not (status.get("initialized") or manager.login_seed_path.is_file() or manager.seed_bundle_path.is_file()):
            raise BridgeError("not_logged_in", LOGIN_MESSAGE)

    def dialogue(self, action, args):
        source = ("text",) if action == "chat" else ("wav_path", "wav_base64", "pcm_base64")
        checked_fields(args, (*OPTIONS, *source, "include_audio"))
        options = {**self.defaults, **self.dialogue_options(args)}
        include_audio = flag(args, "include_audio")
        content = text_arg(args, "text", 200, "对话文本") if action == "chat" else voice_pcm(args)
        with file_lock(self.credentials_lock):
            manager = self.sdk.manager()
            self.require_login(manager, manager.status())
            tts_options = {"lang": options["tts_lang"], "codec": options["tts_codec"],
                           "audio_type": options["tts_audio_type"]}
            if options["volume"] is not None:
                tts_options["volume"] = options["volume"]
            asr_options = {"lang": options["asr_lang"], "vad": options["asr_vad"],
                           "partial_result": options["asr_partial_result"]}
            locale_options = {"lang": options["locale_lang"], "location": options["locale_location"],
                              "region": options["locale_region"]}
            client = self.sdk.client(manager, model_id=options["model_id"], tts_vendor=options["voice"],
                                     tts_options=tts_options, asr_options=asr_options,
                                     locale_options=locale_options, timeout=30)
            try:
                result = client.chat(content) if action == "chat" else client.voice(content, sample_rate=16000)
            finally:
                client.close()
        summary = {key: result.get(key) for key in ("reply", "speak_texts", "display_texts", "transcript", "dialog_id")}
        debug = diagnostics(result)
        audio = result.get("audio") or b""
        overflow = result.get("audio_overflow") is True
        summary.update({key: debug[key] for key in ("latency_ms", "event_count", "binary_frames")})
        summary.update(audio_bytes=len(audio), audio_overflow=overflow, diagnostics=debug)
        if include_audio and audio and not overflow:
            summary.update(audio_base64=base64.b64encode(audio).decode("ascii"), audio_mime="audio/mpeg")
        return summary

    def credential_action(self, action, args):
        checked_fields(args, ("rotate", "miot_did") if action == "credentials-issue" else ())
        rotate, did = flag(args, "rotate"), optional_did(args)
        with file_lock(self.credentials_lock):
            manager = self.sdk.manager()
            status = manager.status()
            self.require_login(manager, status)
            before = self.credentials(manager, status)
            if action == "credentials-refresh":
                manager.ensure_valid(force_refresh=True, margin_seconds=0)
            else:
                manager.issue(rotate_virtual_device=rotate, miot_did=did)
            after = self.credentials(manager)
        return {"before": before, "after": after, "token_changed": token_changed(before, after)}

    def login_with_seed(self, args):
        checked_fields(args, ("seed_path", "service_token", "user_id", "miot_did", "rotate"))
        token, user, did = seed_values(args)
        rotate = flag(args, "rotate")
        with file_lock(self.credentials_lock):
            manager = self.sdk.manager()
            manager.login_with_seed(token, user, existing_did(manager, did), rotate_virtual_device=rotate)
            return self.credentials(manager)

    def login_password(self, args):
        checked_fields(args, ("username", "password", "miot_did"))
        username = text_arg(args, "username", 128, "小米账号")
        password = args.get("password")
        if (not isinstance(password, str) or not 1 <= len(password) <= 256
                or not password.strip() or re.search(r"[\ud800-\udfff]", password)):
            invalid("请输入小米账号和密码。")
        did = optional_did(args)
        passport = self.sdk.passport()
        try:
            reply = passport.begin_password(username, password)
        except Exception as error:
            code = getattr(error, "code", None)
            message = str(error)
            if code == 70016 or "账号或密码不正确" in message:
                raise BridgeError("login_failed", "小米账号或密码不正确。") from None
            if "验证码" in message or "captcha" in message.lower():
                raise BridgeError("login_failed", "小米账号要求图形验证码，请改用扫码登录。") from None
            if "二次验证" in message or "2FA" in message or "验证" in message:
                raise BridgeError("login_failed", "小米账号要求二次验证，请改用扫码登录。") from None
            raise BridgeError("login_failed", "小米账号密码登录失败，请检查账号密码或改用扫码登录。") from None
        need = reply.get("need")
        if need == "captcha":
            raise BridgeError("login_failed", "小米账号要求图形验证码，请改用扫码登录。")
        if need == "2fa":
            raise BridgeError("login_failed", "小米账号要求二次验证，请改用扫码登录。")
        if need == "action":
            raise BridgeError("login_failed", "小米账号要求在安全中心完成额外操作，请改用扫码登录。")
        credentials = reply.get("credentials")
        if credentials is None or not getattr(credentials, "service_token", None) or not getattr(credentials, "user_id", None):
            raise BridgeError("login_failed", "小米账号密码登录未完成，请改用扫码登录。")
        with file_lock(self.credentials_lock):
            manager = self.sdk.manager()
            seed, fresh = stage_login(manager, credentials.service_token, credentials.user_id,
                                      existing_did(manager, did), False)
            manager.install_login_seed(seed)
            manager.save(fresh)
            return self.credentials(manager)

    def logout(self, args):
        checked_fields(args, ("confirm",))
        if args.get("confirm") is not True:
            invalid("退出登录必须明确传入 confirm=true。")
        self.store.cancel()
        with file_lock(self.credentials_lock):
            self.store.cancel()
            manager = self.sdk.manager()
            manager.clear_credentials(include_login_seed=True)
            return self.credentials(manager)

    def launch_worker(self, session_id, did):
        env = {**os.environ, "LX04_MAGPIE_QR_SESSION_ID": session_id, "LX04_MAGPIE_QR_MIOT_DID": did or "",
               "LX04_MAGPIE_QR_ROTATE": "0"}
        detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                  if os.name == "nt" else {"start_new_session": True})
        subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--sdk", str(self.source_dir),
                          "--data-dir", str(self.sdk.data_dir), "login-qr-worker"], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach)

    def qr_summary(self, state):
        if state is None or not isinstance(state.get("session_id"), str) or not SESSION_ID.fullmatch(state["session_id"]):
            return {"stage": "idle", "active": False}
        stage = state["stage"]
        remaining = max(0, state["expires_at"] - int(time.time()))
        if stage in ACTIVE and time.time() > state["expires_at"] + EXPIRY_GRACE:
            stage = "expired"
        result = {"stage": stage, "active": stage in ACTIVE, "session_id": state["session_id"],
                  "expires_in": remaining, "expires_at": state["expires_at"]}
        if stage == "waiting":
            result["qr_tips"] = QR_TIPS
            if remaining > 0 and isinstance(state.get("qr_png_base64"), str):
                result["qr_png_base64"] = state["qr_png_base64"]
            login_url = safe_login_url(state.get("login_url"))
            if remaining > 0 and login_url:
                result["login_url"] = login_url
        if stage == "done" and isinstance(state.get("result"), dict):
            saved = state["result"]
            result["result"] = safe_status(saved, saved.get("login_seed_exists") is True, self.sdk.version,
                                           seed_bundle_exists=saved.get("seed_bundle_exists") is True)
        if stage == "error":
            message = state.get("error")
            result["error"] = message if message in (START_ERROR, QR_ERROR, ISSUE_ERROR) else QR_ERROR
        if stage == "expired":
            result["error"] = "扫码会话已过期，请重新发起。"
        return result

    def qr_start(self, args):
        checked_fields(args, ("miot_did", "restart", "session_id", "previous_session_id"))
        state, started = self.store.reserve(optional_did(args), flag(args, "restart"), self.launch_worker,
                                            session_id=qr_session_id(args),
                                            previous_session_id=qr_session_id(args, "previous_session_id"))
        if started and state["stage"] == "starting":
            session_id = state["session_id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and state["stage"] == "starting":
                time.sleep(0.15)
                with self.store.lock():
                    state = self.store.current(session_id)
                if state is None:
                    break
        return self.qr_summary(state)

    def qr_poll(self, args):
        checked_fields(args, ("session_id",))
        session_id = qr_session_id(args)
        if not self.store.path.is_file():
            return self.qr_summary(None)
        with self.store.lock():
            state = self.store.current(session_id) if session_id else self.store.read()
            result = self.qr_summary(state)
            if result["stage"] == "expired" and state.get("qr_png_base64"):
                self.store.change(state, state["stage"])
        return result

    def qr_cancel(self, args):
        checked_fields(args, ("session_id",))
        return self.store.cancel(qr_session_id(args))

    def qr_worker(self, session_id, did, rotate):
        phase = "starting"
        try:
            with self.store.lock():
                if not self.store.active(session_id, phase):
                    return
            passport = self.sdk.passport()
            first = passport.begin_qr()
            prefix = "data:image/png;base64,"
            image = first.get("qr_data_url")
            if not isinstance(image, str) or not image.startswith(prefix):
                raise ValueError
            encoded = image[len(prefix):]
            if not decode_base64(encoded, MAX_QR_PNG, "二维码").startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError
            expires = max(1, min(600, int(first["expires_in"])))
            passport.qr_timeout = expires
            login_url = safe_login_url(first.get("login_url"))
            with self.store.lock():
                state = self.store.active(session_id, phase)
                if not state:
                    return
                self.store.change(state, "waiting", qr_png_base64=encoded, login_url=login_url,
                                  qr_tips=QR_TIPS, expires_in=expires,
                                  expires_at=int(time.time()) + expires)
                phase = "waiting"
            credentials = passport.wait_qr()["credentials"]
            with self.store.lock():
                state = self.store.active(session_id, phase)
                if not state:
                    return
                self.store.change(state, "issuing", expires_at=int(time.time()) + 75)
                phase = "issuing"
            with file_lock(self.credentials_lock, timeout=60):
                with self.store.lock():
                    if not self.store.active(session_id, phase):
                        return
                manager = self.sdk.manager()
                seed, fresh = stage_login(manager, credentials.service_token, credentials.user_id,
                                          existing_did(manager, did), rotate)
                with self.store.lock():
                    state = self.store.active(session_id, phase)
                    if not state:
                        return
                    manager.install_login_seed(seed)
                    manager.save(fresh)
                    self.store.change(state, "done", result=self.credentials(manager))
        except Exception:
            with self.store.lock():
                state = self.store.active(session_id, phase)
                if state:
                    if phase == "waiting" and time.time() >= state["expires_at"]:
                        self.store.change(state, "expired")
                    else:
                        self.store.change(state, "error", error=ISSUE_ERROR if phase == "issuing" else QR_ERROR)

    def dispatch(self, action, args):
        if action in ("chat", "voice"):
            return self.dialogue(action, args)
        if action in ("credentials-refresh", "credentials-issue"):
            return self.credential_action(action, args)
        handlers = {"login-with-seed": self.login_with_seed, "login-password": self.login_password,
                    "logout": self.logout, "login-qr-start": self.qr_start,
                    "login-qr-poll": self.qr_poll, "login-qr-cancel": self.qr_cancel}
        if action in handlers:
            return handlers[action](args)
        checked_fields(args, ())
        if action == "status":
            return {**self.credentials(self.sdk.manager()), **self.defaults_result()}
        if action == "models":
            devices = [{"id": model_id, "name": name, "verified": verified}
                       for model_id, name, verified in DEVICE_MODELS]
            return {"device_models": devices, "allow_custom": True, "voices": self.sdk.voices,
                    "speech_options": {
                        "asr_lang": self.defaults["asr_lang"], "asr_vad": self.defaults["asr_vad"],
                        "asr_partial_result": self.defaults["asr_partial_result"],
                        "tts_lang": self.defaults["tts_lang"], "tts_codec": self.defaults["tts_codec"],
                        "tts_audio_type": self.defaults["tts_audio_type"],
                        "locale_lang": self.defaults["locale_lang"],
                        "locale_location": self.defaults["locale_location"],
                        "locale_region": self.defaults["locale_region"],
                        "suggested_languages": ["zh-CN", "zh-TW", "en-US", "ja-JP", "ko-KR"],
                        "suggested_tts_codecs": ["MP3", "OPUS", "PCM"],
                        "suggested_tts_audio_types": ["STREAM", "URL"],
                    },
                    **self.defaults_result()}
        if action == "voices":
            return {"voices": self.sdk.voices}
        invalid("无法识别桥接操作。")


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        invalid("桥接启动参数无效。")


def unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def read_request(action):
    try:
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            invalid("桥接请求超过 4 MiB。")
        request = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        invalid("桥接请求必须是有效的 UTF-8 JSON 对象。")
    checked_fields(request, ("action", "args"))
    if request.get("action") != action or not isinstance(request.get("args"), dict):
        invalid("桥接操作或参数不匹配。")
    return request["args"]


def main(argv=None):
    parser = JsonParser(add_help=False)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("action")
    worker = False
    sdk = None
    try:
        cli = parser.parse_args(argv)
        worker = cli.action == "login-qr-worker"
        args = {} if worker else read_request(cli.action)
        with open(os.devnull, "w", encoding="utf-8") as discard, redirect_stderr(discard), redirect_stdout(discard):
            sdk = load_sdk(cli.sdk.resolve(), cli.data_dir.resolve() if cli.data_dir is not None else None)
            defaults = json.loads(os.environ.get("LX04_MAGPIE_DEFAULTS", "{}"))
            bridge = Bridge(sdk, cli.sdk.resolve(), {} if worker else defaults)
            if worker:
                session_id = os.environ.get("LX04_MAGPIE_QR_SESSION_ID", "")
                if SESSION_ID.fullmatch(session_id):
                    did = os.environ.get("LX04_MAGPIE_QR_MIOT_DID") or None
                    bridge.qr_worker(session_id, did, os.environ.get("LX04_MAGPIE_QR_ROTATE") == "1")
                return
            result = bridge.dispatch(cli.action, args)
        output = json.dumps({"ok": True, "result": result}, ensure_ascii=True, allow_nan=False)
    except Exception as error:
        if worker:
            return
        if isinstance(error, BridgeError):
            kind, message = error.kind, str(error)
        elif isinstance(error, sdk.timeout_errors if sdk is not None else TimeoutError) or getattr(error, "kind", None) == "timeout":
            kind, message = "timeout", TIMEOUT_MESSAGE
        else:
            kind, message = "upstream", UPSTREAM_MESSAGE
        output = json.dumps({"ok": False, "error": {"kind": kind, "message": message}}, ensure_ascii=True)
    try:
        print(output, flush=True)
    except (OSError, ValueError):
        pass


if __name__ == "__main__":
    main()
