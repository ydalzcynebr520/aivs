"""Unit tests for the hosted login worker state machine (no network calls)."""

import base64
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from login_worker import Worker, safe_action_url, safe_error

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
CAPTCHA = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8fixture").decode()
CREDENTIALS = SimpleNamespace(service_token="secret-service-token", user_id="123456")


class FakeManager:
    def __init__(self, root):
        self.login_seed_path = root / "seed.json"
        self.seed_bundle_path = root / "seed.bundle"
        self.calls = []

    def load(self):
        return None

    def login_with_seed(self, token, user, did, rotate_virtual_device=False):
        self.calls.append((token, user, did, rotate_virtual_device))
        self.login_seed_path.write_text("{}", encoding="utf-8")
        self.install_login_seed({"service_token": token, "user_id": user})
        self.save({"user_id": user, "initialized": True})

    def install_login_seed(self, seed):
        self.installed = seed

    def save(self, fresh):
        self.saved = fresh

    def status(self):
        return {
            "initialized": True,
            "token_valid": True,
            "expires_at": "2027-01-31T12:00:00Z",
            "access_token_sha256_prefix": "a" * 12,
            "refresh_token_sha256_prefix": "b" * 12,
            "access_token": "must-not-leak",
        }


class FakePassport:
    def __init__(self, replies=None, qr_reply=None, wait_error=None):
        self.replies = list(replies or [])
        self.qr_reply = qr_reply
        self.wait_error = wait_error
        self.sent = []
        self.qr_poll_url = "https://account.xiaomi.com/poll"
        self.qr_timeout = 0

    def begin_password(self, username, password):
        self.password_attempt = (username, password)
        return self.replies.pop(0)

    def submit_captcha(self, code):
        self.captcha = code
        return self.replies.pop(0)

    def send_code(self, method):
        self.sent.append(method)
        return {"ok": True}

    def verify_code(self, code):
        self.code = code
        return self.replies.pop(0)

    def begin_qr(self):
        return self.qr_reply

    def wait_qr(self):
        if self.wait_error:
            raise self.wait_error
        return {"credentials": CREDENTIALS}


def make_worker(root, passport):
    manager = FakeManager(root)
    sdk = SimpleNamespace(
        data_dir=root,
        version="test",
        manager=lambda: manager,
        passport=lambda: passport,
    )
    return Worker(sdk), manager


class PasswordFlowTests(unittest.TestCase):
    def test_password_captcha_2fa_saves_credentials_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            passport = FakePassport(replies=[
                {"need": "captcha", "captcha_data_url": CAPTCHA},
                {"need": "2fa", "methods": [{"id": 4, "type": "phone"}, {"id": 8, "type": "email"}]},
                {"credentials": CREDENTIALS},
            ])
            worker, manager = make_worker(Path(temp), passport)

            ok, flow = worker.handle("password_start", {"username": " 123456 ", "password": "pw"})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "captcha")
            self.assertEqual(flow["captcha_data_url"], CAPTCHA)
            self.assertEqual(passport.password_attempt, ("123456", "pw"))

            ok, flow = worker.handle("captcha_submit", {"code": "AB12"})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "2fa")
            self.assertEqual([item["type"] for item in flow["methods"]], ["phone", "email"])
            self.assertEqual(passport.captcha, "AB12")

            ok, flow = worker.handle("2fa_send", {"method": "email"})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "2fa_code_sent")
            self.assertEqual(passport.sent, ["email"])

            ok, flow = worker.handle("2fa_verify", {"code": "778899"})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "done")
            self.assertTrue(flow["status"]["logged_in"])
            self.assertTrue(flow["status"]["token_valid"])
            self.assertEqual(manager.calls[0][0], "secret-service-token")
            self.assertEqual(manager.calls[0][1], "123456")
            self.assertNotIn("secret-service-token", json.dumps(flow))
            self.assertNotIn("must-not-leak", json.dumps(flow))
            self.assertNotIn("pw", json.dumps(flow))

    def test_password_wrong_credentials_reset_the_passport_session(self):
        with tempfile.TemporaryDirectory() as temp:
            error = Exception("账号或密码不正确")
            error.code = 70016
            passport = FakePassport()
            passport.begin_password = lambda u, p: (_ for _ in ()).throw(error)
            worker, manager = make_worker(Path(temp), passport)
            ok, flow = worker.handle("password_start", {"username": "u", "password": "wrong"})
            self.assertFalse(ok)
            self.assertEqual(flow, {"stage": "password", "error": "小米账号或密码不正确。"})
            self.assertIsNone(worker.passport)
            self.assertEqual(manager.calls, [])

    def test_two_factor_errors_keep_flow_retryable_and_action_url_is_whitelisted(self):
        with tempfile.TemporaryDirectory() as temp:
            passport = FakePassport(replies=[
                {"need": "2fa", "methods": [{"type": "phone"}]},
                {"need": "action", "action_url": "https://security.xiaomi.com/verify", "message": "x"},
            ])
            worker, manager = make_worker(Path(temp), passport)
            self.assertTrue(worker.handle("password_start", {"username": "u", "password": "p"})[0])
            self.assertTrue(worker.handle("2fa_send", {"method": "phone"})[0])
            error = Exception("小米返回验证码不正确")
            error.code = 70014
            passport.verify_code = lambda code: (_ for _ in ()).throw(error)
            ok, flow = worker.handle("2fa_verify", {"code": "000000"})
            self.assertFalse(ok)
            self.assertEqual(flow["stage"], "2fa_code_sent")
            self.assertEqual(flow["method"], "phone")
            self.assertIn("验证码", flow["error"])
            self.assertIsNotNone(worker.passport)

            def verify_ok(code):
                return {"need": "action", "action_url": "https://security.xiaomi.com/verify"}
            passport.verify_code = verify_ok
            ok, flow = worker.handle("2fa_verify", {"code": "123456"})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "action")
            self.assertEqual(flow["action_url"], "https://security.xiaomi.com/verify")
            self.assertIsNone(safe_action_url("http://security.xiaomi.com/verify"))
            self.assertIsNone(safe_action_url("https://evil.example/verify"))

    def test_empty_input_and_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            worker, manager = make_worker(Path(temp), FakePassport())
            with self.assertRaises(ValueError):
                worker.handle("password_start", {"username": " ", "password": "x"})
            with self.assertRaises(ValueError):
                worker.handle("password_start", {"username": "u", "password": "   "})
            ok, flow = worker.handle("reset", {})
            self.assertTrue(ok)
            self.assertEqual(flow, {"stage": "password"})
            self.assertEqual(manager.calls, [])

    def test_safe_error_projection(self):
        error = Exception("小米账号要求在先安全中心完成额外操作")
        error.code = None
        self.assertIn("安全中心", safe_error(error))
        self.assertEqual(safe_error(Exception("internal secret token")), "小米账号登录失败，请稍后重试。")


class QrFlowTests(unittest.TestCase):
    def test_qr_start_and_done_in_background_thread(self):
        with tempfile.TemporaryDirectory() as temp:
            passport = FakePassport(qr_reply={
                "qr_data_url": "data:image/png;base64," + PNG,
                "expires_in": 90,
                "qr_tips": "使用小米账号扫码",
            })
            worker, manager = make_worker(Path(temp), passport)
            ok, flow = worker.handle("qr_start", {})
            self.assertTrue(ok)
            self.assertEqual(flow["stage"], "waiting")
            self.assertEqual(flow["qr_data_url"], "data:image/png;base64," + PNG)
            self.assertIn("expires_in", flow)
            deadline = time.time() + 3
            while time.time() < deadline:
                ok, state = worker.handle("qr_status", {})
                if state.get("stage") == "done":
                    break
                time.sleep(0.02)
            self.assertEqual(state["stage"], "done")
            self.assertTrue(state["status"]["logged_in"])
            self.assertEqual(manager.calls[0][0], "secret-service-token")
            self.assertNotIn("secret-service-token", json.dumps(state))

    def test_qr_wait_failure_is_reported_as_qr_error(self):
        with tempfile.TemporaryDirectory() as temp:
            passport = FakePassport(
                qr_reply={"qr_data_url": "data:image/png;base64," + PNG, "expires_in": 30},
                wait_error=TimeoutError("timeout"),
            )
            worker, manager = make_worker(Path(temp), passport)
            ok, flow = worker.handle("qr_start", {})
            self.assertTrue(ok)
            deadline = time.time() + 3
            state = flow
            while time.time() < deadline:
                ok, state = worker.handle("qr_status", {})
                if state.get("stage") != "waiting":
                    break
                time.sleep(0.02)
            self.assertEqual(state["stage"], "qr_expired")
            self.assertEqual(manager.calls, [])

    def test_invalid_qr_image_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            worker, manager = make_worker(Path(temp), FakePassport(qr_reply={
                "qr_data_url": "javascript:alert(1)", "expires_in": 30,
            }))
            ok, flow = worker.handle("qr_start", {})
            self.assertFalse(ok)
            self.assertEqual(flow["stage"], "qr_error")


if __name__ == "__main__":
    unittest.main()
