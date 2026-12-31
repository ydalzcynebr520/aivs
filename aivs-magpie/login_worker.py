"""Long-lived login worker for the hosted AIVS browser login page.

The Magpie bridge is intentionally one-request-per-process. Xiaomi's password
login can require a graphical captcha and then an SMS/e-mail second factor, so
those steps need one PassportLoginSession to stay alive across HTTP requests.
This worker keeps that session in memory and speaks newline-delimited JSON on
stdin/stdout to the login page server.
"""

import argparse
import base64
import binascii
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from bridge import existing_did, safe_status, stage_login
from qr_session import file_lock
from sdk_runtime import load_sdk

MAX_QR_PNG = 512 * 1024
MAX_CAPTCHA = 512 * 1024
MAX_QR_TIPS = 200
QR_DATA_PREFIX = "data:image/png;base64,"
CAPTCHA_PREFIXES = ("data:image/jpeg;base64,", "data:image/jpg;base64,",
                    "data:image/png;base64,", "data:image/gif;base64,")
QR_TIPS = "请使用小米手机或平板的小米账号扫码登录"
QR_EXPIRED = "二维码已过期，请刷新后重试。"
QR_FAILED = "二维码登录未完成，请刷新二维码后重试。"


def safe_action_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or not value.strip():
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or not (host == "xiaomi.com" or host.endswith(".xiaomi.com")):
        return None
    return value


def image_data_url(value, prefixes, limit):
    if not isinstance(value, str) or len(value) > limit:
        return None
    if not any(value.startswith(prefix) for prefix in prefixes):
        return None
    try:
        raw = base64.b64decode(value.split(",", 1)[1], validate=True)
    except (binascii.Error, ValueError, IndexError):
        return None
    if not 1 <= len(raw) <= limit:
        return None
    return value


def safe_error(error):
    code = getattr(error, "code", None)
    message = str(error or "").strip()
    if code == 70016 or "账号或密码不正确" in message or "密码不正确" in message:
        return "小米账号或密码不正确。"
    if code == 70014 or message.startswith("小米返回验证码"):
        return message[:200] if len(message) <= 200 else "验证码不正确，请重新输入或重新发送。"
    if message.startswith("请输入"):
        return message[:200] if len(message) <= 200 else "请检查输入后重试。"
    if message.startswith("今日验证码") or message.startswith("发送验证码失败"):
        return message[:200] if len(message) <= 200 else "发送验证码失败，请稍后重试。"
    if message.startswith("验证码"):
        return message[:200] if len(message) <= 200 else "验证码校验失败，请重试。"
    if "图形验证码" in message or "captcha" in message.lower():
        return "小米账号要求图形验证码，请重新输入账号密码并完成图形验证码。"
    if "二次验证" in message or "2fa" in message.lower():
        return "小米账号要求二次验证，请按页面提示完成短信或邮箱验证。"
    if "安全中心" in message or "额外操作" in message:
        return "小米账号要求先在小米安全中心完成额外操作，请打开安全中心处理后再试。"
    if "超时" in message or isinstance(error, TimeoutError):
        return "连接小米账号服务超时，请重试。"
    return "小米账号登录失败，请稍后重试。"


class Worker:
    def __init__(self, sdk):
        self.sdk = sdk
        self.passport = None
        self.flow = {"stage": "password"}
        self.credentials_lock = sdk.data_dir / "magpie-credentials.lock"
        self.qr_lock = threading.Lock()
        self.qr_generation = 0
        self.qr_state = {"stage": "idle"}
        self.qr_thread = None
        self.qr_passport = None

    def _status(self, manager):
        return safe_status(manager.status(), manager.login_seed_path.is_file(), self.sdk.version,
                           seed_bundle_exists=manager.seed_bundle_path.is_file())

    def _save_credentials(self, credentials):
        token = getattr(credentials, "service_token", None)
        user = getattr(credentials, "user_id", None)
        if not token or not user:
            raise ValueError("credentials missing")
        with file_lock(self.credentials_lock, timeout=60):
            manager = self.sdk.manager()
            seed, fresh = stage_login(manager, token, user, existing_did(manager, None), False)
            manager.install_login_seed(seed)
            manager.save(fresh)
            return self._status(manager)

    def _advance(self, reply):
        if not isinstance(reply, dict):
            raise ValueError("invalid reply")
        need = reply.get("need")
        if need == "captcha":
            image = image_data_url(reply.get("captcha_data_url"), CAPTCHA_PREFIXES, MAX_CAPTCHA)
            self.flow = {"stage": "captcha", "captcha_data_url": image or None,
                         "message": "请输入图形验证码"}
            return True
        if need == "2fa":
            methods = []
            for item in reply.get("methods") or []:
                if not isinstance(item, dict):
                    continue
                kind = item.get("type")
                if kind in ("phone", "email") and not any(m["type"] == kind for m in methods):
                    methods.append({"type": kind, "label": "手机短信" if kind == "phone" else "邮箱验证码"})
            if not methods:
                raise ValueError("no supported 2fa method")
            self.flow = {"stage": "2fa", "methods": methods,
                         "message": "小米账号要求二次验证，请选择验证方式"}
            return True
        if need == "action":
            action_url = safe_action_url(reply.get("action_url"))
            self.flow = {"stage": "action", "action_url": action_url,
                         "message": "小米账号要求先在小米安全中心完成额外操作，请打开安全中心处理后再试。"}
            return True
        credentials = reply.get("credentials")
        if credentials is None:
            raise ValueError("credentials missing")
        status = self._save_credentials(credentials)
        self.flow = {"stage": "done", "status": status}
        self.passport = None
        return True

    def _password_flow(self, action, args):
        if action == "password_start":
            username = args.get("username")
            password = args.get("password")
            if (not isinstance(username, str) or not username.strip() or len(username) > 128
                    or not isinstance(password, str) or not password.strip() or len(password) > 256):
                raise ValueError("invalid credentials input")
            passport = self.sdk.passport()
            self.passport = passport
            try:
                reply = passport.begin_password(username.strip(), password)
            except Exception as error:
                self.passport = None
                self.flow = {"stage": "password", "error": safe_error(error)}
                return False
            return self._advance(reply)
        if action == "captcha_submit":
            code = args.get("code")
            if not isinstance(code, str) or not code.strip() or len(code.strip()) > 16:
                self.flow = {**self.flow, "error": "请输入图形验证码"}
                return False
            if self.passport is None:
                self.flow = {"stage": "password", "error": "登录会话已失效，请重新输入账号密码。"}
                return False
            try:
                reply = self.passport.submit_captcha(code.strip())
            except Exception as error:
                self.passport = None
                self.flow = {"stage": "password", "error": safe_error(error)}
                return False
            return self._advance(reply)
        if action == "2fa_send":
            method = args.get("method")
            if method not in ("phone", "email"):
                self.flow = {**self.flow, "error": "请选择手机短信或邮箱验证方式。"}
                return False
            if self.passport is None:
                self.flow = {"stage": "password", "error": "登录会话已失效，请重新输入账号密码。"}
                return False
            try:
                self.passport.send_code(method)
            except Exception as error:
                self.flow = {**self.flow, "stage": "2fa", "error": safe_error(error)}
                return False
            self.flow = {"stage": "2fa_code_sent", "method": method,
                         "message": "验证码已发送，请查收短信或邮箱"}
            return True
        if action == "2fa_verify":
            code = args.get("code")
            if not isinstance(code, str) or not code.strip() or len(code.strip()) > 32:
                self.flow = {**self.flow, "error": "请输入短信或邮箱验证码"}
                return False
            if self.passport is None:
                self.flow = {"stage": "password", "error": "登录会话已失效，请重新输入账号密码。"}
                return False
            current_method = self.flow.get("method") if isinstance(self.flow, dict) else None
            try:
                reply = self.passport.verify_code(code.strip())
            except Exception as error:
                self.flow = {"stage": "2fa_code_sent", "method": current_method,
                             "error": safe_error(error)}
                return False
            return self._advance(reply)
        if action == "reset":
            self.passport = None
            self.flow = {"stage": "password"}
            return True
        raise KeyError(action)

    def _qr_wait(self, generation, passport):
        try:
            reply = passport.wait_qr()
            with self.qr_lock:
                if generation != self.qr_generation:
                    return
            status = self._save_credentials(reply["credentials"])
            with self.qr_lock:
                if generation == self.qr_generation:
                    self.qr_state = {"stage": "done", "status": status}
        except Exception as error:
            with self.qr_lock:
                if generation == self.qr_generation:
                    expired = isinstance(error, TimeoutError) or "超时" in str(error)
                    self.qr_state = {"stage": "qr_expired" if expired else "qr_error",
                                     "error": QR_EXPIRED if expired else QR_FAILED}

    def _qr_flow(self, action, args):
        if action == "qr_start":
            with self.qr_lock:
                self.qr_generation += 1
                generation = self.qr_generation
                self.qr_state = {"stage": "idle"}
                old_passport = self.qr_passport
            if old_passport is not None:
                try:
                    old_passport.session.close()
                except Exception:
                    pass
            passport = self.sdk.passport()
            with self.qr_lock:
                self.qr_passport = passport
            try:
                first = passport.begin_qr()
                image = image_data_url(first.get("qr_data_url"), (QR_DATA_PREFIX,), MAX_QR_PNG)
                if image is None:
                    raise ValueError("invalid qr image")
                try:
                    expires = int(first.get("expires_in") or 300)
                except (TypeError, ValueError):
                    expires = 300
                expires = max(1, min(600, expires))
                passport.qr_timeout = expires
                tips = first.get("qr_tips")
                if not isinstance(tips, str) or not tips.strip() or len(tips) > MAX_QR_TIPS:
                    tips = QR_TIPS
                with self.qr_lock:
                    if generation != self.qr_generation:
                        return False, self.qr_state
                    self.qr_state = {"stage": "waiting", "qr_data_url": image, "qr_tips": tips.strip(),
                                     "expires_in": expires, "started_at": time.time()}
                thread = threading.Thread(target=self._qr_wait, args=(generation, passport), daemon=True)
                self.qr_thread = thread
                thread.start()
                return True, self.qr_snapshot()
            except Exception as error:
                with self.qr_lock:
                    if generation == self.qr_generation:
                        self.qr_state = {"stage": "qr_error", "error": safe_error(error)}
                return False, self.qr_snapshot()
        if action == "qr_status":
            with self.qr_lock:
                state = dict(self.qr_state)
                if state.get("stage") == "waiting":
                    expires = state.get("expires_in", 1)
                    started = state.get("started_at", time.time())
                    remaining = max(0, int(expires - (time.time() - started)))
                    state["expires_in"] = remaining
                    if remaining <= 0 and time.time() - started > expires + 3:
                        self.qr_generation += 1
                        self.qr_state = {"stage": "qr_expired", "error": QR_EXPIRED}
                        state = dict(self.qr_state)
                return True, state
        raise KeyError(action)

    def qr_snapshot(self):
        with self.qr_lock:
            state = dict(self.qr_state)
            if state.get("stage") == "waiting":
                expires = state.get("expires_in", 1)
                started = state.get("started_at", time.time())
                state["expires_in"] = max(0, int(expires - (time.time() - started)))
            state.pop("started_at", None)
            return state

    def handle(self, action, args):
        if not isinstance(args, dict):
            args = {}
        if action in ("qr_start", "qr_status"):
            return self._qr_flow(action, args)
        if action in ("password_start", "captcha_submit", "2fa_send", "2fa_verify", "reset"):
            return self._password_flow(action, args), self.flow
        return False, {"stage": self.flow.get("stage", "password"), "error": "未知登录操作。"}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", required=True)
    parser.add_argument("--data-dir")
    args = parser.parse_args(argv)
    sdk = load_sdk(Path(args.sdk), Path(args.data_dir) if args.data_dir else None)
    worker = Worker(sdk)
    for line in sys.stdin:
        if not line.strip():
            continue
        request = None
        try:
            request = json.loads(line)
            request_id = request.get("id")
            action = request.get("action")
            payload = request.get("args") if isinstance(request.get("args"), dict) else {}
            if action in ("qr_start", "qr_status"):
                try:
                    ok, flow = worker.handle(action, payload)
                except Exception as error:
                    ok, flow = False, {"stage": "qr_error", "error": safe_error(error)}
                response = {"id": request_id, "ok": ok, "flow": flow}
            else:
                try:
                    ok, flow = worker.handle(action, payload)
                except Exception as error:
                    ok, flow = False, {**worker.flow, "error": safe_error(error)}
                response = {"id": request_id, "ok": ok, "flow": flow}
                if not ok and isinstance(flow, dict) and flow.get("error"):
                    response["error"] = flow["error"]
        except Exception:
            response = {"id": request.get("id") if isinstance(request, dict) else None,
                        "ok": False, "error": "登录服务请求格式无效。"}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
