"""Thread-safe in-memory Passport login, shared by the local browser tabs."""

import re
import secrets
import threading
import time
from dataclasses import dataclass


class LoginError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass
class Attempt:
    id: str
    method: str
    miot_did: str | None
    deadline: float
    session: object | None = None
    timer: threading.Timer | None = None
    busy: bool = True
    allowed_methods: tuple = ()
    code_sent: bool = False


def raster_data_url(value):
    if isinstance(value, str) and len(value) <= 2_000_000:
        match = re.fullmatch(r"data:(image/(?:png|jpe?g|gif|webp))(?:;[\w-]+=[\w.-]+)*;base64,"
                             r"([A-Za-z0-9+/]+={0,2})", value, re.ASCII | re.IGNORECASE)
        if match:
            mime, payload = match.groups()
            return f"data:{mime.lower()};base64,{payload}"
    return None


class LoginFlow:
    def __init__(self, passport, credential_lock, save_login):
        self.passport = passport
        self.credential_lock = credential_lock
        self.save_login = save_login
        self.lock = threading.Lock()
        self.attempt = None
        self.in_flight = 0
        self.public = {"stage": "idle", "error": None, "result": None}

    def status(self):
        with self.lock:
            return dict(self.public)

    def _publish(self, attempt, stage, *, error=None, result=None):
        self.public = {"stage": stage, "error": error, "result": result}
        if attempt is not None:
            self.public.update(attempt_id=attempt.id, method=attempt.method)

    def _drop(self):
        if self.attempt is not None:
            if self.attempt.timer is not None:
                self.attempt.timer.cancel()
            self.attempt.session = None
            self.attempt = None

    def cancel(self, *, clear=False):
        with self.lock:
            attempt = self.attempt
            if self.public["stage"] == "issuing":
                raise LoginError(409, "正在签发凭证，请稍后再试")
            if clear:
                self._drop()
                self._publish(None, "idle")
            elif attempt is not None:
                self._drop()
                self._publish(attempt, "cancelled")
            return dict(self.public)

    def _expire(self, attempt):
        with self.lock:
            self._expire_if_due(attempt)

    def _expire_if_due(self, attempt):
        if (self.attempt is attempt and self.public["stage"] != "issuing"
                and time.monotonic() >= attempt.deadline):
            self._drop()
            self._publish(attempt, "expired", error="登录已超时，请重新发起")

    def _arm_timer(self, attempt, seconds):
        if attempt.timer is not None:
            attempt.timer.cancel()
        attempt.deadline = time.monotonic() + seconds
        attempt.timer = threading.Timer(seconds, self._expire, args=(attempt,))
        attempt.timer.daemon = True
        attempt.timer.start()

    def _reserve(self, method, miot_did):
        with self.lock:
            if self.attempt is not None:
                self._expire_if_due(self.attempt)
            if self.attempt is not None:
                raise LoginError(409, "已有登录流程，请先完成或取消")
            if self.in_flight >= 2:
                raise LoginError(409, "先前的登录请求仍在结束，请稍后再试")
            attempt = Attempt(secrets.token_hex(12), method, miot_did, 0)
            self.attempt = attempt
            self._publish(attempt, "starting")
            self._arm_timer(attempt, 300)
            self.in_flight += 1
            return attempt

    def _session(self, attempt):
        session = self.passport()
        with self.lock:
            self._require_active(attempt)
            attempt.session = session
        return session

    def _require_active(self, attempt):
        self._expire_if_due(attempt)
        if self.attempt is not attempt:
            raise LoginError(409, "登录已取消或超时，请重新发起")

    def _release(self, attempt):
        with self.lock:
            attempt.busy = False
            self.in_flight -= 1

    def _fail(self, attempt, message, *, retry=False):
        with self.lock:
            self._expire_if_due(attempt)
            if self.attempt is not attempt:
                return
            if retry and self.public["stage"] in ("captcha", "2fa"):
                self.public["error"] = message
            else:
                self._drop()
                self._publish(attempt, "error", error=message)

    def _complete(self, attempt, credentials):
        # Use the same order as logout so a late reply cannot sign in again.
        with self.credential_lock:
            with self.lock:
                self._require_active(attempt)
                attempt.timer.cancel()
                self._publish(attempt, "issuing")
            try:
                self.save_login(credentials, attempt.miot_did)
            except Exception:
                message = "小米账号验证已完成，AIVS 凭证签发失败，请检查配置或尝试重新签发"
                self._fail(attempt, message)
                raise LoginError(502, message) from None
            with self.lock:
                self._drop()
                result = {"need": "done", "message": "已登录并签发 AIVS 凭证"}
                self._publish(attempt, "done", result=result)
                return result

    def _accept(self, attempt, reply):
        credentials = reply.get("credentials")
        if credentials is not None:
            return self._complete(attempt, credentials)
        stage = reply.get("need")
        with self.lock:
            self._require_active(attempt)
            if stage == "captcha":
                result = {"need": stage, "captcha_data_url": raster_data_url(reply.get("captcha_data_url"))}
            elif stage == "2fa":
                labels = {"phone": "手机短信", "email": "邮箱验证码"}
                methods = {item.get("type") for item in reply.get("methods", []) if isinstance(item, dict)}
                attempt.allowed_methods = tuple(method for method in labels if method in methods)
                attempt.code_sent = False
                result = {"need": stage, "methods": [{"type": method, "label": labels[method]}
                                                    for method in attempt.allowed_methods]}
            elif stage == "action":
                result = {"need": stage, "message": "请在小米账号安全中心完成要求的操作，再重新登录"}
                self._drop()
            else:
                raise LoginError(502, "小米账号未返回可用的登录结果")
            self._publish(attempt, stage, result=result)
            return result

    def start_qr(self, miot_did):
        attempt = self._reserve("qr", miot_did)
        started = False
        try:
            session = self._session(attempt)
            reply = session.begin_qr()
            image = raster_data_url(reply.get("qr_data_url"))
            if image is None:
                raise LoginError(502, "小米账号未返回可用的二维码")
            expires = max(1, min(600, int(reply["expires_in"])))
            session.qr_timeout = expires
            with self.lock:
                self._require_active(attempt)
                self._arm_timer(attempt, expires)
                self._publish(attempt, "qr_waiting")
                worker = threading.Thread(target=self._wait_qr, args=(attempt, session), daemon=True)
                worker.start()
                started = True
            return {"stage": "qr_waiting", "attempt_id": attempt.id, "qr_data_url": image,
                    "qr_tips": "请使用小米手机或平板的小米账号扫描二维码，并在设备上确认登录",
                    "expires_in": expires}
        except Exception as error:
            message = str(error) if isinstance(error, LoginError) else "获取小米登录二维码失败，请重试"
            self._fail(attempt, message)
            raise LoginError(error.status if isinstance(error, LoginError) else 502, message) from None
        finally:
            if not started:
                self._release(attempt)

    def _wait_qr(self, attempt, session):
        try:
            self._complete(attempt, session.wait_qr()["credentials"])
        except Exception:
            self._fail(attempt, "扫码登录或 AIVS 凭证签发失败，请重新发起")
        finally:
            self._release(attempt)

    def password(self, username, password, miot_did):
        attempt = self._reserve("password", miot_did)
        try:
            return self._accept(attempt, self._session(attempt).begin_password(username, password))
        except Exception as error:
            if isinstance(error, LoginError):
                message = str(error)
            elif getattr(error, "code", None) == 70016:
                message = "账号或密码不正确"
            else:
                message = "密码登录或 AIVS 凭证签发失败，请重试"
            self._fail(attempt, message)
            raise LoginError(error.status if isinstance(error, LoginError) else 502, message) from None
        finally:
            self._release(attempt)

    def step(self, operation, value):
        expected = "captcha" if operation == "submit_captcha" else "2fa"
        with self.lock:
            attempt = self.attempt
            if attempt is None:
                raise LoginError(409, "没有待完成的登录步骤")
            self._require_active(attempt)
            if self.public["stage"] != expected or attempt.busy:
                raise LoginError(409, "登录步骤不匹配或正在处理")
            if operation == "send_code" and value not in attempt.allowed_methods:
                raise LoginError(400, "请选择当前账号提供的验证方式")
            if operation == "verify_code" and not attempt.code_sent:
                raise LoginError(409, "请先发送验证码")
            attempt.busy = True
            session = attempt.session
            if operation == "send_code":
                attempt.code_sent = False
            self.in_flight += 1
        try:
            reply = getattr(session, operation)(value)
            if operation == "send_code" and reply.get("ok") is True and not reply.get("credentials"):
                with self.lock:
                    self._require_active(attempt)
                    attempt.code_sent = True
                    self.public["error"] = None
                return {"need": "2fa", "method": value, "message": "验证码已发送"}
            return self._accept(attempt, reply)
        except Exception as error:
            messages = {"submit_captcha": "图形验证码提交失败，请重试",
                        "send_code": "发送验证码失败，请重试",
                        "verify_code": "二次验证失败，请确认输入最新的验证码后重试"}
            message = str(error) if isinstance(error, LoginError) else messages[operation]
            self._fail(attempt, message, retry=True)
            raise LoginError(error.status if isinstance(error, LoginError) else 502, message) from None
        finally:
            self._release(attempt)
