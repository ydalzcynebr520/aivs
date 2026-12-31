"""Standalone Xiaomi Passport login (no MicoLauncher / LX04 dependency).

Implements the password + captcha + 2FA flow used by account.xiaomi.com:

  GET  /pass/serviceLogin?sid=oauth2.0&_json=true
  POST /pass/serviceLoginAuth2   (MD5 password hash, optional captcha)
  optional /identity/list + sendPhoneTicket|sendEmailTicket + verifyPhone|verifyEmail
  GET  location + clientSign -> serviceToken cookie for sid=oauth2.0

The resulting oauth2.0 serviceToken is the same kind of account seed that the
previous version extracted from AccountManager, so ROPCGS can then issue AIVS
tokens for a virtual device ID without any device login.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import random
import re
import string
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests

_VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
if str(_VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(_VENDOR_DIR))
import qrcode  # noqa: E402

ACCOUNT_BASE = "https://account.xiaomi.com"
SERVICE_LOGIN_URL = ACCOUNT_BASE + "/pass/serviceLogin"
SERVICE_LOGIN_AUTH2_URL = ACCOUNT_BASE + "/pass/serviceLoginAuth2"
IDENTITY_LIST_URL = ACCOUNT_BASE + "/identity/list"
USER_QUOTA_URL = ACCOUNT_BASE + "/identity/pass/sms/userQuota"
SEND_PHONE_TICKET_URL = ACCOUNT_BASE + "/identity/auth/sendPhoneTicket"
SEND_EMAIL_TICKET_URL = ACCOUNT_BASE + "/identity/auth/sendEmailTicket"
VERIFY_PHONE_URL = ACCOUNT_BASE + "/identity/auth/verifyPhone"
VERIFY_EMAIL_URL = ACCOUNT_BASE + "/identity/auth/verifyEmail"
LONGPOLLING_LOGIN_URL = ACCOUNT_BASE + "/longPolling/loginUrl"


class PassportError(RuntimeError):
    def __init__(self, message: str, *, code: Any = None, response: dict | None = None):
        super().__init__(message)
        self.code = code
        self.response = response or {}

    def public(self) -> dict:
        return {"message": str(self), "code": self.code}


@dataclass
class PassportCredentials:
    user_id: str
    service_token: str
    pass_token: str | None = None
    nonce: str | None = None
    ssecurity: str | None = None


def _parse_json(response: requests.Response) -> dict:
    text = response.text or ""
    if text.startswith("&&&START&&&"):
        text = text[11:]
    try:
        data = json.loads(text)
    except ValueError:
        raise PassportError(f"小米账号返回了非 JSON 响应（HTTP {response.status_code}）", response={"http_status": response.status_code}) from None
    if not isinstance(data, dict):
        raise PassportError("小米账号返回了意外的 JSON 结构")
    return data


class PassportLoginSession:
    """One in-memory login attempt. Never stores plaintext password."""

    def __init__(self, sid: str = "oauth2.0", *, timeout: float = 20.0):
        self.sid = sid
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Linux; Android 8.1.0; LX04) AppleWebKit/537.36 Chrome/90.0 Mobile Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        self.device_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=16))
        self.session.cookies.update({"sdkVersion": "3.9", "deviceId": self.device_id, "passToken": ""})
        self.auth_data: dict[str, str] = {}
        self.stage = "new"
        self.last_response: dict = {}
        self.notification_context: str | None = None
        self.verification_options: list[int] = []
        self.address_type: str | None = None
        self.qr_poll_url: str | None = None
        self.qr_timeout: float = 300.0
        self.qr_tips: str = ""

    def _json_request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        try:
            return self.session.request(method, url, **kwargs)
        except requests.RequestException as error:
            raise PassportError(f"连接小米账号服务失败（{type(error).__name__}）") from None

    def _begin_service_login(self) -> dict:
        response = self._json_request("GET", SERVICE_LOGIN_URL, params={"sid": self.sid, "_json": "true"})
        data = _parse_json(response)
        if data.get("code") == 0 and data.get("location"):
            return data
        required = ("qs", "sid", "_sign")
        if not all(isinstance(data.get(key), str) and data.get(key) for key in required):
            raise PassportError("小米登录初始化失败，响应缺少 qs/sid/_sign", code=data.get("code"), response=data)
        return data

    def begin_password(self, username: str, password: str) -> dict:
        """Step 1: send account + MD5(password uppercase) to serviceLoginAuth2."""
        if not username.strip() or not password:
            raise PassportError("请输入小米账号和密码")
        start = self._begin_service_login()
        self.auth_data = {
            "_json": "true",
            "qs": start["qs"],
            "sid": start["sid"],
            "_sign": start["_sign"],
            "callback": start.get("callback") or "",
            "serviceParam": start.get("serviceParam") or "",
            "user": username.strip(),
            "hash": hashlib.md5(password.encode("utf-8")).hexdigest().upper(),
        }
        if start.get("serviceParam"):
            self.auth_data["serviceParam"] = start["serviceParam"]
        self.stage = "password_submitted"
        response = self._json_request("POST", SERVICE_LOGIN_AUTH2_URL, data=self.auth_data)
        return self._handle_auth_response(_parse_json(response))

    def submit_captcha(self, code: str) -> dict:
        """Resubmit serviceLoginAuth2 with captCode from the image challenge."""
        if not self.auth_data or self.stage not in ("captcha", "password_submitted", "captcha_retry"):
            raise PassportError("当前登录会话没有待完成的验证码步骤")
        code = str(code or "").strip()
        if not code:
            raise PassportError("请输入图形验证码")
        self.auth_data["captCode"] = code
        response = self._json_request("POST", SERVICE_LOGIN_AUTH2_URL, data=self.auth_data)
        return self._handle_auth_response(_parse_json(response))

    def begin_qr(self) -> dict:
        """Start Xiaomi long-polling QR login and return a PNG data URL."""
        start = self._begin_service_login()
        params = {
            "sid": self.sid,
            "serviceParam": start.get("serviceParam") or "",
            "qs": start["qs"],
            "callback": start.get("callback") or "",
            "_sign": start["_sign"],
            "_json": False,
        }
        response = self._json_request("GET", LONGPOLLING_LOGIN_URL, params=params)
        data = _parse_json(response)
        if data.get("code") not in (0, None) or not data.get("loginUrl") or not data.get("lp"):
            raise PassportError("二维码登录初始化失败：" + str(data.get("description") or data.get("desc") or data.get("code")), code=data.get("code"), response={"keys": sorted(str(k) for k in data.keys())})
        login_url = str(data["loginUrl"])
        self.qr_poll_url = str(data["lp"])
        try:
            self.qr_timeout = max(30.0, float(data.get("timeout") or 300))
        except (TypeError, ValueError):
            self.qr_timeout = 300.0
        self.qr_tips = str(data.get("qrTips") or "请使用小米手机或平板的小米账号扫码登录")
        self.stage = "qr_waiting"
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
        qr.add_data(login_url)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        sys.stderr.write(
            "[passport] qr started timeout=%s loginUrl_len=%d png_bytes=%d\n"
            % (int(self.qr_timeout), len(str(data["loginUrl"])), len(buffer.getvalue()))
        )
        sys.stderr.flush()
        return {
            "qr_data_url": "data:image/png;base64," + encoded,
            "qr_tips": self.qr_tips,
            "expires_in": int(self.qr_timeout),
            "login_url": login_url,
        }

    def wait_qr(self) -> dict:
        """Block on Xiaomi's long-poll URL until the QR is confirmed or expires."""
        if not self.qr_poll_url:
            raise PassportError("当前没有待扫描的二维码登录会话")
        response = self._json_request("GET", self.qr_poll_url, timeout=self.qr_timeout + 15.0)
        data = _parse_json(response)
        sys.stderr.write(
            "[passport] qr poll returned code=%r keys=%s cookie_names=%s\n"
            % (data.get("code"), sorted(str(k) for k in data.keys()), sorted(self.session.cookies.keys()))
        )
        sys.stderr.flush()
        if data.get("code") not in (0, None):
            description = data.get("description") or data.get("desc") or data.get("tips") or ""
            raise PassportError("二维码登录未完成：" + str(description or data.get("code")), code=data.get("code"), response={"keys": sorted(str(k) for k in data.keys())})
        self.stage = "qr_authorized"
        return self._finish_login(data)

    def _captcha_data_url(self, captcha_url: str) -> str | None:
        if not captcha_url:
            return None
        url = captcha_url if captcha_url.startswith("http") else ACCOUNT_BASE + captcha_url
        response = self._json_request("GET", url)
        if response.status_code != 200 or not response.content:
            return None
        ctype = response.headers.get("Content-Type") or "image/jpeg"
        if not ctype.lower().startswith("image/"):
            if response.content.startswith(b"\xff\xd8"):
                ctype = "image/jpeg"
            elif response.content.startswith(b"\x89PNG"):
                ctype = "image/png"
            elif response.content.startswith(b"GIF8"):
                ctype = "image/gif"
            else:
                ctype = "image/jpeg"
        return "data:" + ctype + ";base64," + base64.b64encode(response.content).decode("ascii")

    def _handle_auth_response(self, data: dict, *, allow_2fa: bool = True) -> dict:
        self.last_response = data
        code = data.get("code")
        if code == 87001:
            self.stage = "captcha_retry" if "captCode" in self.auth_data else "captcha"
            self.auth_data.pop("captCode", None)
            return {
                "need": "captcha",
                "captcha_data_url": self._captcha_data_url(data.get("captchaUrl") or ""),
                "message": "小米账号要求图形验证码",
                "description": data.get("description") or data.get("desc") or "",
            }
        if code != 0:
            self.stage = "error"
            description = data.get("description") or data.get("desc") or data.get("tips") or ""
            if code == 70016:
                raise PassportError("账号或密码不正确", code=code, response=data)
            raise PassportError(f"小米登录未完成：{description or '错误码 ' + str(code)}", code=code, response=data)
        notification = data.get("notificationUrl")
        if notification and allow_2fa:
            return self._begin_2fa(notification)
        return self._finish_login(data)

    def _begin_2fa(self, notification_url: str) -> dict:
        if any(token in notification_url for token in ("callback", "SetEmail", "BindAppealOrSafePhone")):
            self.stage = "action_required"
            return {
                "need": "action",
                "message": "小米账号要求先在安全中心完成额外操作",
                "action_url": notification_url,
            }
        try:
            context = parse_qs(urlparse(notification_url).query)["context"][0]
        except (KeyError, IndexError):
            raise PassportError("小米账号要求二次验证，但通知 URL 缺少 context") from None
        self.notification_context = context
        response = self._json_request(
            "GET", IDENTITY_LIST_URL, params={"sid": self.sid, "supportedMask": "0", "context": context}
        )
        data = _parse_json(response)
        options = data.get("options")
        self.verification_options = [int(x) for x in options] if isinstance(options, list) else []
        methods = []
        if 4 in self.verification_options:
            methods.append({"id": 4, "type": "phone", "label": "手机短信"})
        if 8 in self.verification_options:
            methods.append({"id": 8, "type": "email", "label": "邮箱验证码"})
        if not methods:
            raise PassportError("账号要求二次验证，但当前返回方式不在短信/邮箱范围内", response=data)
        self.stage = "2fa"
        return {"need": "2fa", "methods": methods, "message": "小米账号要求二次验证"}

    def send_code(self, method: str) -> dict:
        if self.stage != "2fa":
            raise PassportError("当前登录会话不在二次验证步骤")
        method = (method or "").lower()
        if method == "phone":
            if 4 not in self.verification_options:
                raise PassportError("当前账号未提供手机短信验证方式")
            self.address_type = "PH"
            send_url = SEND_PHONE_TICKET_URL
        elif method == "email":
            if 8 not in self.verification_options:
                raise PassportError("当前账号未提供邮箱验证方式")
            self.address_type = "EM"
            send_url = SEND_EMAIL_TICKET_URL
        else:
            raise PassportError("method 需要是 phone 或 email")
        quota = self._json_request(
            "POST", USER_QUOTA_URL, data={"addressType": self.address_type, "contentType": "160040", "_json": "true"}
        )
        quota_data = _parse_json(quota)
        info = quota_data.get("info")
        if info is not None:
            try:
                if int(info) <= 0:
                    raise PassportError("今日验证码发送次数已达上限", code=quota_data.get("code"), response=quota_data)
            except (TypeError, ValueError):
                pass
        response = self._json_request("POST", send_url)
        data = _parse_json(response)
        sys.stderr.write(
            "[passport] send-code response addressType=%s http=%s keys=%s code=%r description=%r tips=%r\n"
            % (self.address_type, response.status_code, sorted(str(k) for k in data.keys()), data.get("code"), data.get("description"), data.get("tips"))
        )
        sys.stderr.flush()
        if data.get("code") != 0:
            raise PassportError("发送验证码失败：" + str(data.get("description") or data.get("tips") or data.get("code")), code=data.get("code"), response=data)
        return {"ok": True, "method": method, "message": "验证码已发送", "data": data}

    def verify_code(self, code: str) -> dict:
        if self.stage != "2fa" or self.address_type not in ("PH", "EM"):
            raise PassportError("请先选择验证方式并发送验证码")
        raw_ticket = str(code or "").strip()
        ticket = re.sub(r"[^0-9A-Za-z]", "", raw_ticket)
        sys.stderr.write(
            "[passport] verify submit addressType=%s raw_len=%d normalized_len=%d digits=%s alnum=%s\n"
            % (self.address_type, len(raw_ticket), len(ticket), ticket.isdigit(), ticket.isalnum())
        )
        sys.stderr.flush()
        if not ticket:
            raise PassportError("请输入短信/邮箱验证码")
        verify_url = VERIFY_PHONE_URL if self.address_type == "PH" else VERIFY_EMAIL_URL
        response = self._json_request("POST", verify_url, data={"ticket": ticket, "trust": "true", "_json": "true"})
        data = _parse_json(response)
        sys.stderr.write(
            "[passport] verify response http=%s keys=%s code=%r description=%r tips=%r desc=%r\n"
            % (response.status_code, sorted(str(k) for k in data.keys()), data.get("code"), data.get("description"), data.get("tips"), data.get("desc"))
        )
        sys.stderr.flush()
        if data.get("code") != 0:
            if data.get("code") == 70014:
                detail = data.get("description") or data.get("tips") or data.get("desc") or ""
                raise PassportError("小米返回验证码不正确" + (f"：{detail}" if detail else "（请确认输入的是最新一条短信/邮箱验证码；若已多次尝试请等待一段时间后重新发送）"), code=data.get("code"), response=data)
            raise PassportError("验证码校验失败：" + str(data.get("description") or data.get("code")), code=data.get("code"), response=data)
        location = data.get("location")
        if not location:
            raise PassportError("验证码校验成功，但响应缺少跳转地址")
        first = self._json_request("GET", location, allow_redirects=False)
        next_location = first.headers.get("Location") or first.headers.get("location")
        if next_location:
            self._json_request("GET", next_location, allow_redirects=False)
        response = self._json_request("POST", SERVICE_LOGIN_AUTH2_URL, data=self.auth_data)
        final_data = _parse_json(response)
        # The post-2FA serviceLoginAuth2 response can still echo the original
        # notificationUrl. Treating it as a fresh challenge would loop back to
        # the verification-code form forever; finish directly when code == 0.
        return self._handle_auth_response(final_data, allow_2fa=False)

    def _finish_login(self, data: dict) -> dict:
        original_keys = sorted(str(k) for k in data.keys())
        def _cookie_value(name: str) -> str | None:
            values = [str(c.value) for c in self.session.cookies if c.name == name and c.value]
            return max(values, key=len) if values else None

        def _response_cookie(response: requests.Response, name: str) -> str | None:
            values = [str(c.value) for c in response.cookies if c.name == name and c.value]
            return max(values, key=len) if values else None

        cookie_names = sorted({c.name for c in self.session.cookies})
        cookie_shapes = {name: len(_cookie_value(name) or "") for name in cookie_names}
        original_data = dict(data)

        if not all(data.get(key) for key in ("userId", "nonce", "ssecurity", "location")):
            # After 2FA the passToken/userId cookies are authorized; a fresh
            # serviceLogin returns nonce/ssecurity/location for STS.  Do not
            # rely on the short helper that may early-return an incomplete
            # "code=0 + location" response.
            for sid in (self.sid, "passport"):
                try:
                    probe = self._json_request(
                        "GET", SERVICE_LOGIN_URL, params={"sid": sid, "_json": "true"}
                    )
                    refreshed = _parse_json(probe)
                    sys.stderr.write(
                        "[passport] finish probe sid=%s keys=%s code=%r cookie_names=%s cookie_lengths=%s\n"
                        % (sid, sorted(str(k) for k in refreshed.keys()), refreshed.get("code"), sorted({c.name for c in self.session.cookies}), {k: len(_cookie_value(k) or "") for k in {c.name for c in self.session.cookies}})
                    )
                    sys.stderr.flush()
                    candidate = {**original_data, **refreshed}
                    if all(candidate.get(key) for key in ("nonce", "ssecurity", "location")):
                        data = candidate
                        break
                    # The original Session had a host-only empty passToken
                    # from login initialization. After 2FA the authorized
                    # cookies may live on a different domain/path and be
                    # shadowed by that empty value. Retry in a clean Session
                    # containing only the non-empty authorized cookies.
                    pass_token = _cookie_value("passToken")
                    user_cookie = _cookie_value("userId")
                    if pass_token and user_cookie:
                        fresh = requests.Session()
                        fresh.headers.update(self.session.headers)
                        fresh.cookies.update({"sdkVersion": "3.9", "deviceId": self.device_id, "userId": user_cookie, "passToken": pass_token})
                        probe2 = fresh.get(SERVICE_LOGIN_URL, params={"sid": sid, "_json": "true"}, timeout=self.timeout)
                        refreshed2 = _parse_json(probe2)
                        candidate2 = {**original_data, **refreshed2}
                        sys.stderr.write(
                            "[passport] fresh-cookie probe sid=%s keys=%s code=%r has_pass=%s\n"
                            % (sid, sorted(str(k) for k in refreshed2.keys()), refreshed2.get("code"), True)
                        )
                        sys.stderr.flush()
                        if all(candidate2.get(key) for key in ("nonce", "ssecurity", "location")):
                            self.session = fresh
                            self.device_id = refreshed2.get("deviceId") or self.device_id
                            data = candidate2
                            break
                except PassportError as error:
                    sys.stderr.write(f"[passport] finish probe sid={sid} failed={error}\n")
                    sys.stderr.flush()
        user_id = str(data.get("userId") or _cookie_value("userId") or "")
        nonce = data.get("nonce")
        ssecurity = data.get("ssecurity")
        location = data.get("location")
        if not user_id or not nonce or not ssecurity or not location:
            sys.stderr.write(
                "[passport] finish missing fields original_keys=%s merged_keys=%s userId=%s nonce=%s ssecurity=%s location=%s cookie_names=%s cookie_lengths=%s\n"
                % (original_keys, sorted(str(k) for k in data.keys()), bool(user_id), bool(nonce), bool(ssecurity), bool(location), cookie_names, cookie_shapes)
            )
            sys.stderr.flush()
            raise PassportError("登录响应缺少 userId/nonce/ssecurity/location", response={"keys": sorted(str(k) for k in data.keys())})
        nsec = "nonce=" + str(nonce) + "&" + str(ssecurity)
        client_sign = base64.b64encode(hashlib.sha1(nsec.encode("utf-8")).digest()).decode("ascii")
        url = str(location) + ("&" if "?" in str(location) else "?") + "clientSign=" + quote(client_sign)
        response = self._json_request("GET", url)
        service_token = _response_cookie(response, "serviceToken") or _cookie_value("serviceToken")
        if not service_token:
            # Some Passport revisions return the token in a JSON/redirect body.
            try:
                body = _parse_json(response)
                service_token = body.get("serviceToken")
            except PassportError:
                service_token = None
        if not service_token:
            raise PassportError("小米登录成功，但 STS 未返回 oauth2.0 serviceToken", response={"http_status": response.status_code})
        pass_token = _response_cookie(response, "passToken") or _cookie_value("passToken") or data.get("passToken")
        credentials = PassportCredentials(
            user_id=user_id,
            service_token=service_token,
            pass_token=pass_token,
            nonce=str(nonce),
            ssecurity=str(ssecurity),
        )
        self.stage = "done"
        return {
            "need": None,
            "credentials": credentials,
            "message": "小米账号登录成功",
        }
