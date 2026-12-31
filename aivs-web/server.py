"""Loopback-only Web demo for the portable XiaoAi AIVS SDK."""

import argparse
import base64
import binascii
import hmac
import json
import math
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
from login import LoginError, LoginFlow
from sdk_runtime import load_sdk, require_plain_path


ROOT = Path(__file__).absolute().parent
DATA_DIR = ROOT / "data"
HOSTS = ("127.0.0.1", "localhost", "::1")
MAX_BODY = 4 * 1024 * 1024
PCM_BYTES_PER_SECOND = 16_000 * 2
DEFAULTS = {"model_id": "LX04", "voice": None, "volume": None, "auto_play": True}
DIALOG_OPTIONS = ("model_id", "voice", "volume")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/recorder.js": ("recorder.js", "text/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; media-src 'self' data:; base-uri 'none'; "
       "frame-ancestors 'none'; form-action 'none'")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def fields(data, allowed=()):
    if not data.keys() <= set(allowed):
        raise ApiError(400, "请求包含未知字段")


def json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def reject_json_constant(value):
    raise ValueError


def text_value(data, key, limit, message, *, strip=True):
    value = data.get(key)
    if not isinstance(value, str) or len(value) > limit or re.search(r"[\ud800-\udfff]", value):
        raise ApiError(400, message)
    value = value.strip() if strip else value
    if not value:
        raise ApiError(400, message)
    return value


def optional_did(data):
    value = data.get("miot_did")
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,24}", value):
        raise ApiError(400, "miot_did 必须是 1–24 位数字字符串")
    return value


def pcm_value(data):
    value = data.get("pcm_base64")
    maximum = PCM_BYTES_PER_SECOND * 30
    if not isinstance(value, str) or len(value) > 4 * ((maximum + 2) // 3):
        raise ApiError(400, "请提交 1–30 秒的 16 kHz 单声道 PCM16LE 音频")
    try:
        pcm = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ApiError(400, "录音的 Base64 编码无效") from None
    if not PCM_BYTES_PER_SECOND <= len(pcm) <= maximum or len(pcm) % 2:
        raise ApiError(400, "请提交 1–30 秒的 16 kHz 单声道 PCM16LE 音频")
    return pcm


def safe_status(status):
    def fingerprint(key):
        value = status.get(key)
        return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{12}", value) else None

    def integer(key):
        value = status.get(key)
        return value if type(value) is int and value >= 0 else None

    expires = status.get("expires_at")
    if not isinstance(expires, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", expires):
        expires = None
    return {
        "initialized": status.get("initialized") is True,
        "token_valid": status.get("token_valid") is True,
        "expires_at": expires,
        "remaining_seconds": integer("remaining_seconds"),
        "access_token_sha256_prefix": fingerprint("access_token_sha256_prefix"),
        "refresh_token_sha256_prefix": fingerprint("refresh_token_sha256_prefix"),
        "access_token_length": integer("access_token_length"),
        "refresh_token_length": integer("refresh_token_length"),
    }


def diagnostics(kind, result):
    names = []
    for event in result.get("events", []):
        pair = {key: event.get(key) for key in ("namespace", "name")}
        if all(isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name)
               for name in pair.values()) and pair not in names:
            names.append(pair)
            if len(names) == 50:
                break
    latency = result.get("latency_ms", 0)
    return {"kind": kind, "latency_ms": latency if math.isfinite(latency) else 0,
            "event_count": result.get("event_count", 0), "binary_frames": result.get("binary_frames", 0),
            "events": names}


class WebApp:
    def __init__(self, sdk, data_dir):
        self.sdk = sdk
        self.settings_path = data_dir / "web-settings.json"
        self.voice_ids = {voice["id"] for voice in sdk.voices}
        self.credential_lock = threading.Lock()
        self.settings_lock = threading.Lock()
        self.events_lock = threading.Lock()
        self.events = deque(maxlen=12)
        self.login = LoginFlow(sdk.passport, self.credential_lock, self.save_login)

    def validate_settings(self, data):
        checked = {}
        for key, value in data.items():
            if key == "model_id" and (not isinstance(value, str)
                                      or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", value)):
                raise ApiError(400, "设备模型须为 1–32 位字母、数字、下划线或连字符，并以字母或数字开头")
            if key == "voice" and value is not None:
                if not isinstance(value, str) or not value.strip() or len(value) > 32:
                    raise ApiError(400, "请选择音色列表中的音色，或使用默认音色")
                value = self.sdk.resolve_voice(value)
                if value not in self.voice_ids:
                    raise ApiError(400, "请选择音色列表中的音色，或使用默认音色")
            if key == "volume" and value is not None and (type(value) is not int or not 1 <= value <= 100):
                raise ApiError(400, "音量须为 1–100 的整数，或使用默认音量")
            if key == "auto_play" and type(value) is not bool:
                raise ApiError(400, "自动播放必须为布尔值")
            checked[key] = value
        return checked

    def _read_settings(self):
        path = self.settings_path
        require_plain_path(path)
        try:
            with path.open(encoding="utf-8") as stream:
                saved = json.loads(stream.read(4096))
            if not isinstance(saved, dict):
                raise ValueError
            fields(saved, DEFAULTS)
            return {**DEFAULTS, **self.validate_settings(saved)}
        except FileNotFoundError:
            return dict(DEFAULTS)
        except (ValueError, ApiError):
            raise ApiError(500, "本地 Web 设置无效，请检查 web-settings.json") from None

    def settings(self):
        with self.settings_lock:
            return self._read_settings()

    def update_settings(self, data):
        fields(data, DEFAULTS)
        patch = self.validate_settings(data)
        with self.settings_lock:
            try:
                settings = {**self._read_settings(), **patch}
            except ApiError as error:
                if patch.keys() != DEFAULTS.keys():
                    raise error
                settings = patch
            path = self.settings_path
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".web-settings-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(settings, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return {"settings": settings}

    def credential_status(self):
        with self.credential_lock:
            manager = self.sdk.manager()
            status = safe_status(manager.status())
            # SDK.has_login_seed() can migrate/write a seed, so use metadata only here.
            return {**status, "logged_in": status["initialized"],
                    "login_seed_exists": manager.login_seed_path.is_file()}

    def save_login(self, credentials, miot_did):
        manager = self.sdk.manager()
        if miot_did is None:
            device = (manager.load() or {}).get("device", {})
            miot_did = str(device.get("miot_did") or "100000001")
        manager.login_with_seed(credentials.service_token, credentials.user_id, miot_did)

    def logout(self):
        with self.credential_lock:
            self.login.cancel(clear=True)
            self.sdk.manager().clear_credentials(include_login_seed=True)
            with self.events_lock:
                self.events.clear()
        return {"logged_in": False, "login_seed_exists": False, "stage": "idle"}

    def credential_action(self, action, data):
        fields(data, ("rotate", "miot_did") if action == "issue" else ())
        rotate = data.get("rotate", action == "rotate-device")
        if type(rotate) is not bool:
            raise ApiError(400, "rotate 必须为布尔值")
        did = optional_did(data)
        with self.credential_lock:
            manager = self.sdk.manager()
            before = safe_status(manager.status())
            try:
                if action == "refresh":
                    manager.ensure_valid(force_refresh=True, margin_seconds=0)
                else:
                    manager.issue(rotate_virtual_device=rotate, **({"miot_did": did} if did else {}))
            except Exception:
                raise ApiError(502, "凭证操作失败，请检查登录状态、本地 SDK 配置和网络后重试") from None
            after = safe_status(manager.status())
        changed = any(before[f"{kind}_token_sha256_prefix"] != after[f"{kind}_token_sha256_prefix"]
                      for kind in ("access", "refresh"))
        return {"before": before, "after": after, "token_changed": changed}

    def dialogue(self, kind, data):
        input_key = "text" if kind == "chat" else "pcm_base64"
        fields(data, (*DIALOG_OPTIONS, input_key))
        override = self.validate_settings({key: data[key] for key in DIALOG_OPTIONS if key in data})
        options = {**self.settings(), **override}
        content = (text_value(data, "text", 4000, "请输入 1–4000 个字符的文本")
                   if kind == "chat" else pcm_value(data))
        with self.credential_lock:
            manager = self.sdk.manager()
            if not (manager.status().get("initialized") or manager.login_seed_path.is_file()
                    or manager.seed_bundle_path.is_file()):
                raise ApiError(409, "请先登录小米账号，再发送对话")
            try:
                client = self.sdk.client(manager, model_id=options["model_id"], tts_vendor=options["voice"],
                                         tts_options={"volume": options["volume"]} if options["volume"] is not None else None)
                try:
                    result = client.chat(content) if kind == "chat" else client.voice(content, sample_rate=16000)
                finally:
                    client.close()
            except Exception as error:
                if getattr(error, "kind", None) == "timeout":
                    raise ApiError(504, "AIVS 响应超时，请重试") from None
                raise ApiError(502, "AIVS 对话失败，请检查账号、设备模型和网络后重试") from None
            summary = diagnostics(kind, result)
            with self.events_lock:
                self.events.appendleft(summary)
        audio = result.get("audio")
        return {**{key: result.get(key) for key in ("reply", "speak_texts", "display_texts", "transcript", "dialog_id")},
                "latency_ms": summary["latency_ms"], "event_count": summary["event_count"],
                "binary_frames": summary["binary_frames"], "diagnostics": summary,
                "audio": base64.b64encode(audio).decode("ascii") if audio else None,
                "audio_overflow": result.get("audio_overflow") is True}

    def get(self, path, query):
        if path == "/api/status":
            return {**self.credential_status(), "settings": self.settings(), "sdk_version": self.sdk.version}
        if path == "/api/settings":
            return {"settings": self.settings()}
        if path == "/api/models":
            presets = [{"id": "LX04", "name": "小爱触屏音箱", "verified": True}]
            presets.extend({"id": model, "name": model, "verified": False}
                           for model in ("LX05", "LX06", "L05B", "L06A", "L07A", "X08A", "S12", "X10A"))
            return {"device_models": presets, "allow_custom": True, "voices": self.sdk.voices}
        if path == "/api/voices":
            return {"voices": self.sdk.voices}
        if path == "/api/auth/status":
            return {**self.credential_status(), **self.login.status()}
        if path == "/api/auth/qr/status":
            flow = self.login.status()
            return flow if flow.get("method") == "qr" else {"stage": "idle", "error": None, "result": None}
        if path == "/api/events":
            params = parse_qs(query, keep_blank_values=True)
            limits = params.get("limit", ["1"])
            if len(limits) != 1 or not re.fullmatch(r"(?:[1-9]|1[0-2])", limits[0]):
                raise ApiError(400, "事件条数须为 1–12")
            with self.events_lock:
                return {"events": list(self.events)[:int(limits[0])]}
        raise ApiError(404, "接口不存在")

    def post(self, path, data):
        if path == "/api/settings":
            return self.update_settings(data)
        if path in ("/api/chat", "/api/call"):
            return self.dialogue(path.rsplit("/", 1)[1], data)
        if path == "/api/auth/qr/start":
            fields(data, ("miot_did",))
            return self.login.start_qr(optional_did(data))
        if path == "/api/auth/password":
            fields(data, ("username", "password", "miot_did"))
            username = text_value(data, "username", 256, "请输入有效的小米账号")
            password = text_value(data, "password", 1024, "请输入有效的密码", strip=False)
            return self.login.password(username, password, optional_did(data))
        if path in ("/api/auth/captcha", "/api/auth/verify"):
            fields(data, ("code",))
            code = text_value(data, "code", 64, "请输入有效的验证码")
            return self.login.step("submit_captcha" if path.endswith("captcha") else "verify_code", code)
        if path == "/api/auth/send-code":
            fields(data, ("method",))
            if data.get("method") not in ("phone", "email"):
                raise ApiError(400, "请选择手机短信或邮箱验证码")
            return self.login.step("send_code", data["method"])
        if path == "/api/auth/cancel":
            fields(data)
            return self.login.cancel()
        if path == "/api/auth/logout":
            fields(data)
            return self.logout()
        if path in ("/api/credentials/refresh", "/api/credentials/issue", "/api/credentials/rotate-device"):
            return self.credential_action(path.rsplit("/", 1)[1], data)
        raise ApiError(404, "接口不存在")


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        errors = {400: "HTTP 请求无效", 414: "请求路径过长", 431: "请求头过大"}
        status = 405 if code == 501 else code
        self.send_json(status, {"ok": False, "error": errors.get(code, "不支持此请求")})

    def send_body(self, status, body, content_type):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, data):
        self.send_body(status, json.dumps(data).encode("ascii"), "application/json; charset=utf-8")

    def check_headers(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update(("127.0.0.1", "localhost"))
        host = self.headers.get_all("Host", [])
        if len(host) != 1 or host[0] not in hosts:
            raise ApiError(403, "仅允许通过已绑定的本机地址访问")
        origins = self.headers.get_all("Origin", [])
        if origins or self.command == "POST":
            if origins != [f"http://{host[0]}"]:
                raise ApiError(403, "请求来源与页面地址不一致")
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            raise ApiError(403, "请求来源与页面地址不一致")
        if self.command == "POST":
            tokens = self.headers.get_all("X-LX04-CSRF", [])
            if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode("latin-1"), self.server.csrf):
                raise ApiError(403, "页面校验已失效，请重新加载")

    def read_json(self):
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or self.headers.get_content_type() != "application/json":
            raise ApiError(415, "请求必须使用 application/json")
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding", []) or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise ApiError(400, "请求必须包含单一的有效 Content-Length")
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY)) or int(digits) > MAX_BODY:
            raise ApiError(413, "JSON 请求体不得超过 4 MB")
        size = int(digits)
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=json_object, parse_constant=reject_json_constant)
        except TimeoutError:
            raise ApiError(408, "读取请求超时") from None
        except (ValueError, RecursionError):
            raise ApiError(400, "请求体必须是有效的 UTF-8 JSON 对象") from None
        if not isinstance(body, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return body

    def serve_static(self, path):
        name, mime = STATIC[path]
        asset = self.server.static_dir / name
        try:
            require_plain_path(asset)
            if not asset.is_file():
                raise OSError
            data = asset.read_bytes()
        except OSError:
            raise ApiError(404, "静态文件不可用") from None
        if name == "index.html":
            data = data.replace(b"__LX04_CSRF__", self.server.csrf)
        self.send_body(200, data, mime)

    def dispatch(self):
        try:
            self.check_headers()
            target = self.requestline.split()[1]
            if not target.startswith("/") or target.startswith("//"):
                raise ApiError(404, "请求路径无效")
            parts = urlsplit(target)
            path = parts.path
            if any(char in path for char in ("%", "\\")) or ".." in path.split("/") or parts.fragment:
                raise ApiError(404, "请求路径无效")
            if self.command == "GET" and path in STATIC:
                self.serve_static(path)
                return
            data = (self.server.app.get(path, parts.query) if self.command == "GET"
                    else self.server.app.post(path, self.read_json()))
            self.send_json(200, {"ok": True, **data})
        except (ApiError, LoginError) as error:
            self.send_json(error.status, {"ok": False, "error": str(error)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:
            self.send_json(500, {"ok": False, "error": "本地操作失败，请检查 SDK 配置后重试"})

    do_GET = dispatch
    do_POST = dispatch


class WebServer(ThreadingHTTPServer):
    def __init__(self, host, port, app, *, static_dir=ROOT / "static"):
        if host not in HOSTS:
            raise ValueError("监听地址必须为 127.0.0.1、localhost 或 ::1")
        self.address_family = socket.AF_INET6 if host == "::1" else socket.AF_INET
        self.app = app
        self.static_dir = static_dir
        self.csrf = secrets.token_urlsafe(32).encode("ascii")
        super().__init__(("127.0.0.1" if host == "localhost" else host, port), Handler)

    def handle_error(self, request, client_address):
        # ThreadingHTTPServer's default prints tracebacks with exception arguments.
        pass


def main():
    parser = argparse.ArgumentParser(description="启动小爱 AIVS SDK 本机 Web 演示")
    parser.add_argument("--host", choices=HOSTS, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口须为 0–65535")
    try:
        with WebServer(args.host, args.port, None) as server:
            sdk = load_sdk(ROOT / "vendor", DATA_DIR)
            server.app = WebApp(sdk, DATA_DIR)
            address, port = server.server_address[:2]
            bound = f"[{address}]" if ":" in address else address
            browser_host = "localhost" if address == "::1" else address
            print(f"实际监听 {bound}:{port}，请访问 http://{browser_host}:{port}/", flush=True)
            print("仅限本机访问。登录、凭证和对话操作会连接小米服务。按 Ctrl+C 停止。", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except ImportError:
        print("无法加载 AIVS SDK，请确认 Python 3.11+ 与 SDK 的 requests 依赖已就绪。", file=sys.stderr)
    except Exception:
        print("Web 演示启动失败，请检查监听端口与本地 SDK 目录。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
