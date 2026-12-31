"""Offline HTTP and SDK wiring tests. All state uses temporary fixtures."""

import base64
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

WEB_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB_DIR))

from sdk_runtime import credential_paths, load_sdk
from server import DEFAULTS, MAX_BODY, PCM_BYTES_PER_SECOND, WebApp, WebServer


PRIVATE = "fixture-private-value"
RASTER = "data:image/png;base64,iVBORw0KGgo="
PASSPORT_RESULT = {"need": None, "credentials": SimpleNamespace(service_token=PRIVATE, user_id="fixture-user")}
VOICE_IDS = {"AiNiRobot": "蜜糖", "XiaoMi": "茉莉", "XiaoMi_M88": "青葱", "XiaoMi_xinran": "泡芙"}


class WebTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name) / "data" / "aivs"
        self.manager = Mock(**credential_paths(self.data_dir))
        self.manager.status.side_effect = lambda: self.state.copy()
        self.manager.load.return_value = None
        self.state = {"initialized": False, "state_path": PRIVATE}
        self.passport = Mock()
        self.client = Mock()
        self.client_factory = Mock(return_value=self.client)
        self.sdk = SimpleNamespace(manager=Mock(return_value=self.manager), passport=Mock(return_value=self.passport),
                                   client=self.client_factory, version="1.0.0",
                                   voices=[{"id": k, "name": v} for k, v in VOICE_IDS.items()],
                                   resolve_voice=lambda voice: {v: k for k, v in VOICE_IDS.items()}.get(voice, voice))
        self.app = WebApp(self.sdk, self.data_dir)
        self.server = WebServer("127.0.0.1", 0, self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.app.login.cancel(clear=True)

    def request(self, method, path, body=None, *, headers=None, json_body=True):
        if method == "POST":
            defaults = {"Origin": self.origin, "X-LX04-CSRF": self.server.csrf.decode(),
                        "Content-Type": "application/json"}
            defaults.update(headers or {})
            headers = {key: value for key, value in defaults.items() if value is not None}
            if json_body:
                body = json.dumps({} if body is None else body)
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as connection:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            result = json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else raw
            return response.status, response.headers, result

    def get(self, path, status=200, **kwargs):
        code, headers, body = self.request("GET", path, **kwargs)
        self.assertEqual(code, status)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        return body

    def post(self, path, body=None, status=200, **kwargs):
        code, headers, result = self.request("POST", path, body, **kwargs)
        self.assertEqual(code, status, result)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(result["ok"], status == 200)
        self.assertNotIn(PRIVATE, json.dumps(result))
        return result

    def signed_in(self):
        self.state = {"initialized": True, "token_valid": True, "remaining_seconds": 1200,
                      "expires_at": "2030-01-01T12:00:00Z", "access_token_length": 64,
                      "refresh_token_length": 80, "access_token_sha256_prefix": "1" * 12,
                      "refresh_token_sha256_prefix": "2" * 12, "access_token": PRIVATE,
                      "refresh_token": PRIVATE, "client_secret": PRIVATE, "account_user_id": PRIVATE,
                      "device": {"mac": PRIVATE, "device_id": PRIVATE}, "state_path": PRIVATE}

    def event_result(self):
        return {"reply": "你好", "speak_texts": ["你好"], "display_texts": ["也显示文字"],
                "transcript": "识别结果", "latency_ms": 8.2, "event_count": 2,
                "dialog_id": "fixture-dialog", "binary_frames": 1, "audio": b"sample-mp3",
                "events": [{"namespace": "Dialog", "name": "Finish", "payload": {"service_token": PRIVATE}},
                           {"namespace": "SpeechSynthesizer", "name": "Speak"}], "service_token": PRIVATE}

    def test_loopback_binding_and_static_assets(self):
        for host in ("0.0.0.0", "192.0.2.10"):
            with self.assertRaises(ValueError):
                WebServer(host, 0, self.app)
        code, headers, index = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(self.server.csrf, index)
        self.assertNotIn(b"__LX04_CSRF__", index)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        for path in ("/static/app.js", "/static/style.css", "/static/recorder.js"):
            self.assertTrue(self.get(path))
        for path in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/..\\server.py", "//index.html"):
            self.assertFalse(self.get(path, 404)["ok"])
        with patch("server.require_plain_path", side_effect=OSError):
            self.assertFalse(self.get("/static/app.js", 404)["ok"])

    def test_rejects_invalid_host_origin_csrf_and_content(self):
        path = "/api/settings"
        port = self.server.server_port
        for headers in ({"Host": "example.test"}, {"Origin": None}, {"Origin": "null"},
                        {"Origin": "http://example.test"}, {"Origin": f"http://localhost:{port}"},
                        {"X-LX04-CSRF": "incorrect"}, {"X-LX04-CSRF": None}, {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers):
                self.post(path, status=403, headers=headers)
        self.get(path, 403, headers={"Host": "example.test"})
        self.get(path, 403, headers={"Origin": "http://example.test"})
        self.get(path, 403, headers={"Sec-Fetch-Site": "same-site"})
        self.get(path)
        self.post(path, status=415, headers={"Content-Type": "text/plain"})
        self.post(path, status=413, headers={"Content-Length": str(MAX_BODY + 1)})
        self.post(path, status=400, body="bad JSON", json_body=False)
        self.post(path, status=400, body='{"volume":NaN}', json_body=False)
        self.post(path, status=400, body='{"volume":1,"volume":2}', json_body=False)
        self.post(path, status=400, body=[])
        self.post(path, headers={"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}"})

    def test_status_projects_only_safe_fields_and_checks_seed_metadata(self):
        status = self.get("/api/status")
        self.assertFalse(status["logged_in"])
        self.assertFalse(status["login_seed_exists"])
        self.assertEqual(status["settings"], DEFAULTS)
        self.assertEqual(status["sdk_version"], "1.0.0")
        self.signed_in()
        self.data_dir.mkdir(parents=True)
        self.manager.login_seed_path.write_text("fixture", encoding="utf-8")
        status = self.get("/api/status")
        self.assertTrue(status["logged_in"])
        self.assertTrue(status["login_seed_exists"])
        self.assertEqual(status["remaining_seconds"], 1200)
        for omitted in ("access_token", "refresh_token", "client_secret", "account_user_id", "state_path", "device"):
            self.assertNotIn(omitted, status)
        self.assertNotIn(PRIVATE, json.dumps(status))
        self.manager.has_login_seed.assert_not_called()
        self.manager.load_login_seed.assert_not_called()
        self.assertEqual(self.get("/api/auth/status")["stage"], "idle")

    def test_models_and_voices(self):
        models = self.get("/api/models")
        self.assertTrue(models["allow_custom"])
        self.assertEqual([item["id"] for item in models["device_models"] if item["verified"]], ["LX04"])
        self.assertEqual([voice["name"] for voice in models["voices"]], list(VOICE_IDS.values()))
        self.assertEqual(self.get("/api/voices")["voices"], models["voices"])

    def test_settings_validation_and_isolated_persistence(self):
        settings = {"model_id": "test_12-X", "voice": "泡芙", "volume": 27, "auto_play": False}
        result = self.post("/api/settings", settings)["settings"]
        expected = {**settings, "voice": "XiaoMi_xinran"}
        self.assertEqual(result, expected)
        self.assertEqual(self.get("/api/settings")["settings"], expected)
        self.assertEqual(self.get("/api/status")["settings"], expected)
        path = self.data_dir / "web-settings.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
        self.assertEqual(list(self.data_dir.iterdir()), [path])
        for value in ({"model_id": "../a"}, {"model_id": None}, {"model_id": "a" * 33},
                      {"voice": "unknown"}, {"volume": 0}, {"volume": 101}, {"volume": True},
                      {"volume": "5"}, {"auto_play": 0}, {"extra": "value"}):
            with self.subTest(value=value):
                self.post("/api/settings", value, 400)
        self.assertEqual(self.get("/api/settings")["settings"], expected)

    def test_chat_validates_and_overrides_defaults(self):
        path = "/api/chat"
        self.post(path, {"text": "fixture"}, 409)
        self.signed_in()
        for body in ({"text": " "}, {"text": "文" * 4001}, {"text": "fixture", "voice": "unknown"},
                     {"text": "fixture", "extra": True}):
            self.post(path, body, 400)
        self.client_factory.assert_not_called()
        self.post("/api/settings", {"model_id": "LX05", "voice": "蜜糖", "volume": 88})
        self.client.chat.return_value = self.event_result()
        result = self.post(path, {"text": "你好", "model_id": "L05B", "voice": "茉莉", "volume": None})
        self.client_factory.assert_called_once_with(self.manager, model_id="L05B", tts_vendor="XiaoMi", tts_options=None)
        self.client.chat.assert_called_once_with("你好")
        self.client.close.assert_called_once_with()
        self.assertEqual(base64.b64decode(result["audio"]), b"sample-mp3")
        self.assertEqual(result["dialog_id"], "fixture-dialog")
        self.assertEqual(result["display_texts"], ["也显示文字"])
        self.assertEqual(result["diagnostics"]["events"][0], {"namespace": "Dialog", "name": "Finish"})
        self.assertEqual(self.get("/api/events?limit=1")["events"], [result["diagnostics"]])
        self.get("/api/events?limit=-1", 400)

    def test_call_validation_and_default_settings(self):
        self.signed_in()
        path = "/api/call"
        for raw in (b"\x00" * 320, b"\x00" * (PCM_BYTES_PER_SECOND + 1), b"\x00" * (PCM_BYTES_PER_SECOND * 30 + 2)):
            self.post(path, {"pcm_base64": base64.b64encode(raw).decode()}, 400)
        self.post(path, {"pcm_base64": "非法"}, 400)
        self.post(path, {"pcm_base64": "!!!!"}, 400)
        self.client_factory.assert_not_called()
        self.post("/api/settings", {"model_id": "MY_TEST", "voice": "泡芙", "volume": 10})
        self.client.voice.return_value = self.event_result()
        pcm = b"\x00\x01" * 16_000
        result = self.post(path, {"pcm_base64": base64.b64encode(pcm).decode()})
        self.client_factory.assert_called_once_with(self.manager, model_id="MY_TEST", tts_vendor="XiaoMi_xinran",
                                                     tts_options={"volume": 10})
        self.client.voice.assert_called_once_with(pcm, sample_rate=16000)
        self.assertEqual(result["transcript"], "识别结果")
        self.assertEqual(result["reply"], "你好")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["binary_frames"], 1)

    def test_qr_start_polls_and_completes_with_did(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.passport.begin_qr.return_value = {"qr_data_url": RASTER, "qr_tips": PRIVATE, "expires_in": 30}

        def wait_qr():
            release.wait(2)
            return PASSPORT_RESULT

        self.passport.wait_qr.side_effect = wait_qr
        start = self.post("/api/auth/qr/start", {"miot_did": "9876"})
        self.assertEqual(start["qr_data_url"], RASTER)
        waiting = self.get("/api/auth/qr/status")
        self.assertEqual(waiting["stage"], "qr_waiting")
        self.assertEqual(waiting["attempt_id"], start["attempt_id"])
        release.set()
        result = self.wait_for_stage("done")
        self.assertEqual(result["result"]["need"], "done")
        self.manager.login_with_seed.assert_called_once_with(PRIVATE, "fixture-user", "9876")

    def wait_for_stage(self, stage):
        limit = time.monotonic() + 2
        while time.monotonic() < limit:
            status = self.get("/api/auth/qr/status")
            if status["stage"] == stage:
                return status
            time.sleep(.01)
        self.fail(f"未进入 {stage} 阶段")

    def test_qr_cancel_discards_late_reply(self):
        release = threading.Event()
        waiting = threading.Event()
        self.addCleanup(release.set)
        self.passport.begin_qr.return_value = {"qr_data_url": RASTER, "expires_in": 30}

        def wait_qr():
            waiting.set()
            release.wait(2)
            return PASSPORT_RESULT

        self.passport.wait_qr.side_effect = wait_qr
        self.post("/api/auth/qr/start")
        self.assertTrue(waiting.wait(1))
        self.assertEqual(self.post("/api/auth/cancel")["stage"], "cancelled")
        release.set()
        limit = time.monotonic() + 2
        while self.app.login.in_flight and time.monotonic() < limit:
            time.sleep(.01)
        self.assertEqual(self.app.login.in_flight, 0)
        self.manager.login_with_seed.assert_not_called()

    def test_qr_times_out_before_late_reply(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.passport.begin_qr.return_value = {"qr_data_url": RASTER, "expires_in": 1}

        def wait_qr():
            release.wait(2)
            return PASSPORT_RESULT

        self.passport.wait_qr.side_effect = wait_qr
        self.post("/api/auth/qr/start")
        self.assertIn("超时", self.wait_for_stage("expired")["error"])
        release.set()
        self.assertEqual(self.get("/api/auth/qr/status")["stage"], "expired")
        self.manager.login_with_seed.assert_not_called()

    def test_password_captcha_2fa_send_verify_and_logout(self):
        self.passport.begin_password.return_value = {"need": "captcha", "captcha_data_url": RASTER,
                                                     "description": PRIVATE}
        self.passport.submit_captcha.return_value = {"need": "2fa", "methods": [{"type": "phone", "id": 4}]}
        self.passport.send_code.return_value = {"ok": True, "data": {"secret": PRIVATE}}
        self.passport.verify_code.return_value = PASSPORT_RESULT
        self.manager.load.return_value = {"device": {"miot_did": "123456"}}
        result = self.post("/api/auth/password", {"username": " fixture ", "password": " fixture "})
        self.assertEqual(result["need"], "captcha")
        self.assertEqual(result["captcha_data_url"], RASTER)
        self.passport.begin_password.assert_called_once_with("fixture", " fixture ")
        self.assertEqual(self.post("/api/auth/captcha", {"code": "abc"})["need"], "2fa")
        self.passport.submit_captcha.assert_called_once_with("abc")
        self.post("/api/auth/verify", {"code": "123456"}, 409)
        self.post("/api/auth/send-code", {"method": "email"}, 400)
        self.assertEqual(self.post("/api/auth/send-code", {"method": "phone"})["method"], "phone")
        self.passport.send_code.assert_called_once_with("phone")
        self.assertEqual(self.post("/api/auth/verify", {"code": "123456"})["need"], "done")
        self.passport.verify_code.assert_called_once_with("123456")
        self.manager.login_with_seed.assert_called_once_with(PRIVATE, "fixture-user", "123456")
        self.assertEqual(self.post("/api/auth/logout")["stage"], "idle")
        self.manager.clear_credentials.assert_called_once_with(include_login_seed=True)

    def test_password_direct_2fa_action_done_and_private_failure(self):
        path = "/api/auth/password"
        form = {"username": "fixture", "password": "fixture"}
        self.passport.begin_password.return_value = {"need": "2fa", "methods": [{"type": "email"}]}
        self.assertEqual(self.post(path, form)["methods"][0]["type"], "email")
        self.post("/api/auth/cancel")
        self.passport.begin_password.return_value = {"need": "action", "action_url": PRIVATE}
        self.assertEqual(self.post(path, form)["need"], "action")
        self.passport.begin_password.return_value = PASSPORT_RESULT
        self.assertEqual(self.post(path, form)["need"], "done")
        self.manager.login_with_seed.assert_called_once_with(PRIVATE, "fixture-user", "100000001")
        self.passport.begin_password.side_effect = RuntimeError(PRIVATE)
        self.post(path, form, 502)

    def test_credentials_project_safe_before_and_after_states(self):
        self.signed_in()

        def update(**kwargs):
            self.state["refresh_token_sha256_prefix"] = "3" * 12
            return {"service_token": PRIVATE, "access_token": PRIVATE}

        self.manager.ensure_valid.side_effect = update
        result = self.post("/api/credentials/refresh")
        self.manager.ensure_valid.assert_called_once_with(force_refresh=True, margin_seconds=0)
        self.assertTrue(result["token_changed"])
        self.assertEqual(result["before"]["refresh_token_sha256_prefix"], "2" * 12)
        self.assertEqual(result["after"]["refresh_token_sha256_prefix"], "3" * 12)
        self.assertEqual(result["after"]["remaining_seconds"], 1200)
        self.manager.issue.return_value = {"client_secret": PRIVATE, "service_token": PRIVATE}
        self.post("/api/credentials/issue", {"rotate": False, "miot_did": "457"})
        self.manager.issue.assert_called_with(rotate_virtual_device=False, miot_did="457")
        self.post("/api/credentials/rotate-device")
        self.manager.issue.assert_called_with(rotate_virtual_device=True)
        self.manager.issue.side_effect = RuntimeError(PRIVATE)
        self.post("/api/credentials/issue", status=502)


class SdkWiringTests(unittest.TestCase):
    def test_vendored_qr_and_model_config_with_no_network(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            data = Path(temporary) / "aivs"
            sdk = load_sdk(WEB_DIR / "vendor", data)
            from aivs_sdk import client as sdk_client

            passport = sdk.passport()
            self.assertFalse(passport.session.trust_env)
            start = {"sid": "oauth2.0", "qs": "fixture", "_sign": "fixture"}
            response = SimpleNamespace(text=json.dumps({"code": 0, "loginUrl": "https://example.invalid/fixture",
                                                        "lp": "https://example.invalid/fixture", "timeout": 30}))
            with patch.object(passport, "_begin_service_login", return_value=start), patch.object(
                passport, "_json_request", return_value=response
            ):
                qr = passport.begin_qr()["qr_data_url"]
            self.assertTrue(base64.b64decode(qr.split(",", 1)[1]).startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertFalse(data.exists())

            manager = Mock(profile=SimpleNamespace(aivs_url="wss://example.invalid", model_id="LX04"))
            manager.ensure_valid.return_value = {"device": {"device_id": "fixture", "miot_did": "123"}}
            ws = Mock()
            with patch.object(sdk_client, "connect", return_value=ws), patch.object(sdk_client.time, "sleep"):
                default = sdk.client(manager)
                default._connect()
                info = json.loads(ws.send.call_args.args[0])["payload"]["client_info"]
                self.assertEqual(info["model_id"], "LX04")
                chosen = sdk.client(manager, model_id="LX05")
                chosen._connect()
                info = json.loads(ws.send.call_args.args[0])["payload"]["client_info"]
                self.assertEqual(info["model_id"], "LX05")
                chosen.set_model(None)
                chosen._connect()
                info = json.loads(ws.send.call_args.args[0])["payload"]["client_info"]
                self.assertEqual(info["model_id"], "LX04")
                self.assertTrue(ws.close.called)
                default.close()
                chosen.close()


if __name__ == "__main__":
    unittest.main()
