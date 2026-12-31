"""Offline fixtures for the Magpie bridge. No fixture uses the real data directory."""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from bridge import Bridge, BridgeError, MAX_PCM, diagnostics, safe_status, seed_values, voice_pcm
from qr_session import SCHEMA


SECRET = "test-only-sensitive-fixture"
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
QR = {"qr_data_url": "data:image/png;base64," + PNG, "expires_in": 90, "qr_tips": SECRET,
      "login_url": "https://account.xiaomi.com/longPolling/login?fixture=1"}


def encoded(data):
    return base64.b64encode(data).decode()


def wav_bytes(samples=b"\0\x01", rate=16000, channels=1, width=2):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((channels, width, rate, 0, "NONE", ""))
        wav.writeframes(samples)
    return stream.getvalue()


class InputTests(unittest.TestCase):
    def test_pcm_boundaries(self):
        self.assertEqual(voice_pcm({"pcm_base64": "AAE="}), b"\0\x01")
        self.assertEqual(len(voice_pcm({"pcm_base64": encoded(b"\0" * MAX_PCM)})), MAX_PCM)
        for value in ("", "非法", "AA==", "AAAA", encoded(b"\0" * (MAX_PCM + 2))):
            with self.subTest(value=value[:8]), self.assertRaises(BridgeError):
                voice_pcm({"pcm_base64": value})

    def test_wav_required_format_and_truncation(self):
        self.assertEqual(voice_pcm({"wav_base64": encoded(wav_bytes())}), b"\0\x01")
        for wav in (wav_bytes(rate=8000), wav_bytes(b"\0" * 4, channels=2), wav_bytes(width=1),
                    wav_bytes(b""), wav_bytes(b"\0" * (MAX_PCM + 2)), wav_bytes()[:-1], b"not audio"):
            with self.subTest(length=len(wav)), self.assertRaises(BridgeError):
                voice_pcm({"wav_base64": encoded(wav)})
        with self.assertRaises(BridgeError):
            voice_pcm({"wav_base64": encoded(wav_bytes()), "pcm_base64": "AAE="})

    def test_local_wave_and_seed_limits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / "fake audio.wav"
            audio.write_bytes(wav_bytes())
            self.assertEqual(voice_pcm({"wav_path": str(audio)}), b"\0\x01")
            with audio.open("ab") as handle:
                handle.truncate(2 * 1024 * 1024 + 1)
            with self.assertRaises(BridgeError):
                voice_pcm({"wav_path": str(audio)})
            seed = root / "seed.json"
            seed.write_text(json.dumps({"service_token": SECRET, "user_id": 12345678901234567890,
                                        "miot_did": 42}), encoding="utf-8")
            self.assertEqual(seed_values({"seed_path": str(seed)}), (SECRET, "12345678901234567890", "42"))
            self.assertEqual(seed_values({"seed_path": str(seed), "miot_did": "55"})[2], "55")
            with seed.open("ab") as handle:
                handle.truncate(64 * 1024 + 1)
            with self.assertRaises(BridgeError):
                seed_values({"seed_path": str(seed)})

    def test_projection_drops_private_fields_and_deduplicates(self):
        status = safe_status({"initialized": True, "expires_at": SECRET, "state_path": SECRET,
                              "token_valid": True, "access_token": SECRET, "refresh_token": SECRET,
                              "refresh_token_sha256_prefix": "2" * 12, "access_token_sha256_prefix": SECRET},
                             True, "1.0.0", seed_bundle_exists=False)
        self.assertTrue(status["logged_in"])
        self.assertTrue(status["login_seed_exists"])
        self.assertFalse(status["seed_bundle_exists"])
        self.assertEqual(status["refresh_token_sha256_prefix"], "2" * 12)
        self.assertIsNone(status["access_token_sha256_prefix"])
        self.assertNotIn(SECRET, json.dumps(status))
        events = [{"namespace": "Speech", "name": "Result", "payload": {"token": SECRET}}] * 2
        events += [{"namespace": "Speech", "name": f"Event{i}"} for i in range(60)]
        result = diagnostics({"events": events, "latency_ms": 3, "event_count": 62, "binary_frames": 4})
        self.assertEqual(result["events"][0], "Speech.Result")
        self.assertEqual(len(result["events"]), 50)
        self.assertEqual(result["binary_frames"], 4)
        self.assertNotIn(SECRET, json.dumps(result))


class MockBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / "aivs"
        self.state = {"initialized": False}
        self.manager = Mock(login_seed_path=self.data / "fixture-seed.json", seed_bundle_path=self.data / "fixture-bundle.json")
        self.manager.status.side_effect = lambda: self.state.copy()
        self.manager.load.return_value = None
        self.client = Mock()
        self.factory = Mock(return_value=self.client)
        self.passport = Mock()
        self.passport.begin_qr.return_value = QR
        self.passport.wait_qr.return_value = {"credentials": SimpleNamespace(service_token=SECRET, user_id="fixture-user")}
        self.sdk = SimpleNamespace(manager=lambda: self.manager, client=self.factory, passport=lambda: self.passport,
                                   data_dir=self.data, version="1.0.0", voices=[{"id": "XiaoMi", "name": "茉莉"}],
                                   resolve_voice=lambda value: "XiaoMi" if value == "茉莉" else value)
        self.bridge = Bridge(self.sdk, Path("fixture_sdk"), {"model_id": "LX05", "voice": "茉莉"})
        self.dispatch = self.bridge.dispatch
        self.fixture_audio = {"reply": "你好", "speak_texts": ["你好"], "display_texts": [],
                              "transcript": "你好", "audio": b"fixture-mp3", "latency_ms": 42,
                              "dialog_id": "fixture-dialog", "events": []}

    def test_status_models_and_voices(self):
        status = self.dispatch("status", {})
        self.assertFalse(status["logged_in"])
        self.assertFalse(status["login_seed_exists"])
        self.assertFalse(status["seed_bundle_exists"])
        self.assertEqual(status["default_voice"], "XiaoMi")
        self.assertEqual(status["default_model_id"], "LX05")
        self.assertEqual(status["default_asr_lang"], "zh-CN")
        self.assertEqual(status["default_asr_vad"], False)
        self.assertEqual(status["default_tts_lang"], "zh-CN")
        self.assertEqual(status["default_tts_codec"], "MP3")
        self.assertFalse(self.data.exists())
        models = self.dispatch("models", {})
        self.assertEqual([item["id"] for item in models["device_models"] if item["verified"]], ["LX04"])
        self.assertEqual(len(models["device_models"]), 9)
        self.assertEqual(models["speech_options"]["asr_lang"], "zh-CN")
        self.assertIn("OPUS", models["speech_options"]["suggested_tts_codecs"])
        self.assertEqual(self.dispatch("voices", {})["voices"], models["voices"])

    def test_legacy_bundle_allows_refresh_without_initialized_credentials(self):
        self.data.mkdir()
        self.manager.seed_bundle_path.write_text(SECRET, encoding="utf-8")
        status = self.dispatch("status", {})
        self.assertFalse(status["logged_in"])
        self.assertFalse(status["login_seed_exists"])
        self.assertTrue(status["seed_bundle_exists"])
        self.assertNotIn(SECRET, json.dumps(status))

        def refresh(**kwargs):
            self.state = {"initialized": True, "token_valid": True}

        self.manager.ensure_valid.side_effect = refresh
        result = self.dispatch("credentials-refresh", {})
        self.manager.ensure_valid.assert_called_once_with(force_refresh=True, margin_seconds=0)
        self.assertFalse(result["before"]["logged_in"])
        self.assertTrue(result["after"]["token_valid"])
        self.assertTrue(result["after"]["seed_bundle_exists"])

    def test_dialogue_audio_opt_in_and_models(self):
        with self.assertRaises(BridgeError) as failure:
            self.dispatch("chat", {"text": "你好"})
        self.assertEqual(failure.exception.kind, "not_logged_in")
        self.state = {"initialized": True}
        self.client.chat.return_value = self.fixture_audio
        self.client.voice.return_value = self.fixture_audio
        result = self.dispatch("chat", {"text": "你好"})
        self.assertNotIn("audio_base64", result)
        self.assertEqual(result["audio_bytes"], len(b"fixture-mp3"))
        default_tts = {"lang": "zh-CN", "codec": "MP3", "audio_type": "STREAM"}
        default_asr = {"lang": "zh-CN", "vad": False, "partial_result": False}
        default_locale = {"lang": "zh-CN", "location": "CN", "region": "MAINLAND"}
        self.factory.assert_called_with(self.manager, model_id="LX05", tts_vendor="XiaoMi",
                                        tts_options=default_tts, asr_options=default_asr,
                                        locale_options=default_locale, timeout=30)
        result = self.dispatch("voice", {"pcm_base64": "AAE=", "model_id": "DEV_7", "volume": 71, "include_audio": True,
                                         "asr_lang": "en-US", "asr_vad": True, "asr_partial_result": True,
                                         "tts_lang": "zh-TW", "tts_codec": "OPUS", "tts_audio_type": "STREAM",
                                         "locale_lang": "zh-CN", "locale_location": "CN", "locale_region": "MAINLAND"})
        self.factory.assert_called_with(self.manager, model_id="DEV_7", tts_vendor="XiaoMi",
                                        tts_options={"lang": "zh-TW", "codec": "OPUS", "audio_type": "STREAM", "volume": 71},
                                        asr_options={"lang": "en-US", "vad": True, "partial_result": True},
                                        locale_options=default_locale, timeout=30)
        self.client.voice.assert_called_once_with(b"\0\x01", sample_rate=16000)
        self.assertEqual(result["audio_mime"], "audio/mpeg")
        self.assertEqual(base64.b64decode(result["audio_base64"]), b"fixture-mp3")
        self.client.chat.return_value = {**self.fixture_audio, "audio_overflow": True}
        self.assertNotIn("audio_base64", self.dispatch("chat", {"text": "fixture", "include_audio": True}))
        self.assertEqual(self.client.close.call_count, 3)

    def test_dialogue_and_logout_reject_invalid_arguments(self):
        for args in ({"text": " "}, {"text": "文" * 4001}, {"text": "hi", "volume": True},
                     {"text": "hi", "model_id": "../x"}, {"text": "hi", "voice": "missing"},
                     {"text": "hi", "include_audio": 0}, {"text": "hi", "url": "unused"},
                     {"text": "hi", "asr_lang": "bad lang"}, {"text": "hi", "asr_vad": "true"},
                     {"text": "hi", "tts_codec": "MP3/OGG"}, {"text": "hi", "locale_region": "x" * 33}):
            with self.subTest(args=list(args)), self.assertRaises(BridgeError) as failure:
                self.dispatch("chat", args)
            self.assertEqual(failure.exception.kind, "invalid_args")
        for args in ({}, {"confirm": False}, {"confirm": 1}):
            with self.assertRaises(BridgeError):
                self.dispatch("logout", args)
        self.manager.clear_credentials.assert_not_called()
        self.factory.assert_not_called()

    def test_credentials_and_seed_only_return_safe_status(self):
        self.state = {"initialized": True, "access_token": SECRET, "access_token_sha256_prefix": "1" * 12}

        def refresh(**kwargs):
            self.state["access_token_sha256_prefix"] = "2" * 12

        self.manager.ensure_valid.side_effect = refresh
        result = self.dispatch("credentials-refresh", {})
        self.manager.ensure_valid.assert_called_once_with(force_refresh=True, margin_seconds=0)
        self.assertTrue(result["token_changed"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.dispatch("credentials-issue", {"rotate": True, "miot_did": "111"})
        self.manager.issue.assert_called_once_with(rotate_virtual_device=True, miot_did="111")
        self.manager.load.return_value = {"device": {"miot_did": "222"}}
        result = self.dispatch("login-with-seed", {"service_token": SECRET, "user_id": "fixture-user", "rotate": True})
        self.manager.login_with_seed.assert_called_once_with(SECRET, "fixture-user", "222", rotate_virtual_device=True)
        self.assertNotIn(SECRET, json.dumps(result))

    def reserve(self):
        launch = Mock()
        state, started = self.bridge.store.reserve(None, False, launch)
        self.assertTrue(started)
        launch.assert_called_once_with(state["session_id"], None)
        self.assertEqual(state["schema"], SCHEMA)
        return state["session_id"]

    def start_thread(self, target):
        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        return worker

    def test_qr_wait_reuse_and_cancel_drops_late_credentials(self):
        release = threading.Event()
        waiting = threading.Event()
        session_id = self.reserve()

        def wait_qr():
            waiting.set()
            release.wait(2)
            return {"credentials": SimpleNamespace(service_token=SECRET, user_id="fixture-user")}

        self.passport.wait_qr.side_effect = wait_qr
        worker = self.start_thread(lambda: self.bridge.qr_worker(session_id, None, False))
        self.addCleanup(release.set)
        self.assertTrue(waiting.wait(1))
        status = self.dispatch("login-qr-start", {})
        self.assertEqual(status["stage"], "waiting")
        self.assertEqual(status["session_id"], session_id)
        self.assertEqual(status["qr_png_base64"], PNG)
        self.assertEqual(status["login_url"], QR["login_url"])
        self.assertNotIn(SECRET, json.dumps(status))
        self.assertEqual(self.dispatch("login-qr-poll", {"session_id": "0" * 32})["stage"], "idle")
        self.assertEqual(self.dispatch("login-qr-cancel", {})["stage"], "cancelled")
        release.set()
        worker.join(2)
        self.manager.login_with_seed.assert_not_called()
        self.assertIsNone(self.bridge.store.read()["qr_png_base64"])

    def test_qr_scoped_cancel_only_cancels_matching_session(self):
        session_id = self.reserve()
        self.assertEqual(self.dispatch("login-qr-cancel", {"session_id": "0" * 32}),
                         {"stage": "idle", "active": False})
        self.assertEqual(self.bridge.store.read()["session_id"], session_id)
        self.assertEqual(self.bridge.store.read()["stage"], "starting")
        self.assertEqual(self.dispatch("login-qr-cancel", {"session_id": session_id}),
                         {"stage": "cancelled", "active": False})
        self.assertEqual(self.bridge.store.read()["stage"], "cancelled")

    def test_qr_replacement_is_conditional_on_the_previous_expired_session(self):
        previous = self.reserve()
        replacement = "1" * 32
        args = {"restart": True, "previous_session_id": previous, "session_id": replacement}
        with patch.object(self.bridge, "launch_worker") as launch:
            current = self.dispatch("login-qr-start", args)
            self.assertEqual((current["session_id"], current["stage"]), (previous, "starting"))
            launch.assert_not_called()

            self.bridge.store.change(self.bridge.store.current(previous), "waiting",
                                     expires_at=int(time.time()) - 31)
            # Simulate a worker publishing a QR immediately after the reservation.
            def start_worker(session_id, did):
                self.bridge.store.change(self.bridge.store.current(session_id), "waiting", qr_png_base64=PNG)

            launch.side_effect = start_worker
            started = self.dispatch("login-qr-start", args)
            self.assertEqual((started["session_id"], started["stage"]), (replacement, "waiting"))
            launch.assert_called_once_with(replacement, None)
            self.assertEqual(self.dispatch("login-qr-start", args), {"stage": "idle", "active": False})
            self.assertEqual(self.dispatch("login-qr-cancel", {"session_id": previous})["stage"], "idle")
            self.assertEqual(self.bridge.store.read()["session_id"], replacement)

    def test_qr_wait_failure_at_expiry_can_be_replaced(self):
        session_id = self.reserve()

        def wait_until_expiry():
            self.bridge.store.change(self.bridge.store.current(session_id), "waiting", expires_at=int(time.time()))
            raise RuntimeError(SECRET)

        self.passport.wait_qr.side_effect = wait_until_expiry
        self.bridge.qr_worker(session_id, None, False)
        status = self.dispatch("login-qr-poll", {"session_id": session_id})
        self.assertEqual(status["stage"], "expired")
        self.assertNotIn("qr_png_base64", status)
        self.assertNotIn(SECRET, json.dumps(status))
        self.manager.login_with_seed.assert_not_called()
        launch = Mock()
        state, started = self.bridge.store.reserve(None, True, launch, previous_session_id=session_id)
        self.assertTrue(started)
        self.assertNotEqual(state["session_id"], session_id)
        launch.assert_called_once_with(state["session_id"], None)

    def test_login_password_validation_and_success(self):
        for args in ({}, {"username": " ", "password": "x"}, {"username": "u", "password": " "},
                     {"username": "u", "password": "x" * 257}, {"username": "u" * 129, "password": "x"},
                     {"username": "u", "password": "x", "miot_did": "bad"}):
            with self.subTest(args=list(args)), self.assertRaises(BridgeError) as failure:
                self.dispatch("login-password", args)
            self.assertEqual(failure.exception.kind, "invalid_args")
        self.passport.begin_password.assert_not_called()

        seed_writer, state_writer = self.configure_issuance()
        self.passport.begin_password.return_value = {
            "need": None, "credentials": SimpleNamespace(service_token=SECRET, user_id="fixture-user")}
        result = self.dispatch("login-password", {"username": " 123 ", "password": " fixture-password ",
                                                  "miot_did": "111"})
        self.passport.begin_password.assert_called_once_with("123", " fixture-password ")
        seed_writer.assert_called_once_with({"service_token": SECRET, "user_id": "fixture-user", "miot_did": "111"})
        state_writer.assert_called_once_with({"fixture": True})
        self.assertTrue(result["logged_in"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn("fixture-password", json.dumps(result))

    def test_login_password_maps_challenges_to_safe_errors(self):
        for reply, pattern in (({"need": "captcha"}, "图形验证码"),
                               ({"need": "2fa"}, "二次验证"), ({"need": "action"}, "安全中心"),
                               ({"need": None}, "登录未完成")):
            self.passport.begin_password.return_value = reply
            with self.subTest(need=reply["need"]), self.assertRaises(BridgeError) as failure:
                self.dispatch("login-password", {"username": "u", "password": " fixture-password "})
            self.assertEqual(failure.exception.kind, "login_failed")
            self.assertIn(pattern, str(failure.exception))
            self.assertNotIn("fixture-password", str(failure.exception))
        for error, pattern in ((RuntimeError("账号或密码不正确"), "账号或密码不正确"),
                               (RuntimeError("账号要求二次验证，但通知 URL 缺少 context"), "二次验证"),
                               (RuntimeError(SECRET), "登录失败")):
            self.passport.begin_password.side_effect = error
            with self.subTest(error=str(error)[:10]), self.assertRaises(BridgeError) as failure:
                self.dispatch("login-password", {"username": "u", "password": " fixture-password "})
            self.assertEqual(failure.exception.kind, "login_failed")
            self.assertIn(pattern, str(failure.exception))
            self.assertNotIn(SECRET, str(failure.exception))
            self.assertNotIn("fixture-password", str(failure.exception))

    def test_qr_rejects_malformed_session_ids(self):
        for action, key in (("login-qr-start", "session_id"), ("login-qr-start", "previous_session_id"),
                            ("login-qr-poll", "session_id"), ("login-qr-cancel", "session_id")):
            with self.subTest(action=action, key=key), self.assertRaises(BridgeError) as failure:
                self.dispatch(action, {key: "bad"})
            self.assertEqual(failure.exception.kind, "invalid_args")
        self.assertFalse(self.data.exists())

    def configure_issuance(self, event=None, release=None):
        seed_writer, state_writer = self.manager.install_login_seed, self.manager.save

        def issue(token, user, did, **kwargs):
            self.manager.install_login_seed({"service_token": token, "user_id": user, "miot_did": did})
            if event is not None:
                event.set()
                release.wait(2)
            self.manager.save({"fixture": True})

        def store_issued(value):
            self.state = {"initialized": True, "access_token": SECRET}

        state_writer.side_effect = store_issued
        self.manager.login_with_seed.side_effect = issue
        return seed_writer, state_writer

    def test_qr_restart_during_issue_does_not_commit_superseded_credentials(self):
        issuing, release = threading.Event(), threading.Event()
        seed_writer, state_writer = self.configure_issuance(issuing, release)
        session_id = self.reserve()
        worker = self.start_thread(lambda: self.bridge.qr_worker(session_id, None, False))
        self.addCleanup(release.set)
        self.assertTrue(issuing.wait(1))
        self.assertEqual(self.dispatch("login-qr-poll", {})["stage"], "issuing")
        state, _ = self.bridge.store.reserve("123", True, Mock())
        release.set()
        worker.join(2)
        seed_writer.assert_not_called()
        state_writer.assert_not_called()
        self.assertEqual(self.bridge.store.read()["session_id"], state["session_id"])

    def test_qr_success_expiry_logout_and_safe_failed_issue(self):
        seed_writer, state_writer = self.configure_issuance()
        self.data.mkdir()
        self.manager.seed_bundle_path.write_text(SECRET, encoding="utf-8")
        self.bridge.qr_worker(self.reserve(), None, False)
        seed_writer.assert_called_once_with({"service_token": SECRET, "user_id": "fixture-user", "miot_did": "100000001"})
        state_writer.assert_called_once_with({"fixture": True})
        done = self.dispatch("login-qr-poll", {})
        self.assertTrue(done["result"]["logged_in"])
        self.assertTrue(done["result"]["seed_bundle_exists"])
        self.assertFalse(done["result"]["login_seed_exists"])
        self.assertNotIn(SECRET, self.bridge.store.path.read_text(encoding="ascii"))
        session_id = self.reserve()
        with self.bridge.store.lock():
            self.bridge.store.change(self.bridge.store.current(session_id), "waiting", qr_png_base64=PNG,
                                     expires_at=int(time.time()) - 31)
        self.assertEqual(self.dispatch("login-qr-poll", {})["stage"], "expired")
        self.assertIsNone(self.bridge.store.read()["qr_png_base64"])
        self.dispatch("logout", {"confirm": True})
        self.manager.clear_credentials.assert_called_once_with(include_login_seed=True)
        self.assertEqual(self.dispatch("login-qr-poll", {})["stage"], "cancelled")
        self.manager.login_with_seed.side_effect = RuntimeError(SECRET)
        self.bridge.qr_worker(self.reserve(), None, False)
        error = self.dispatch("login-qr-poll", {})
        self.assertEqual(error["stage"], "error")
        self.assertNotIn(SECRET, json.dumps(error))

    def test_worker_launch_detaches_and_keeps_secrets_out_of_command(self):
        with patch("bridge.subprocess.Popen") as launch:
            self.bridge.launch_worker("0" * 32, "444")
        command = launch.call_args.args[0]
        options = launch.call_args.kwargs
        self.assertEqual(command[-1], "login-qr-worker")
        self.assertEqual(options["env"]["LX04_MAGPIE_QR_MIOT_DID"], "444")
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(options["creationflags"], subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            self.assertTrue(options["start_new_session"])


class ProcessTests(unittest.TestCase):
    def test_real_sdk_status_and_error_envelopes_with_temp_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            env = {**os.environ, "LX04_AIVS_CLIENT_CONFIG": str(data / "absent.json"),
                   "LX04_AIVS_CLIENT_SECRET": "", "LX04_MAGPIE_DEFAULTS": "{}"}
            for action, args, kind in (("status", {}, None), ("chat", {"text": "fixture"}, "not_logged_in"),
                                       ("voice", {"pcm_base64": "A"}, "invalid_args")):
                result = subprocess.run([sys.executable, "-B", str(PLUGIN / "bridge.py"), "--sdk",
                                         str(PLUGIN / "vendor"), "--data-dir", str(data), action],
                                        input=json.dumps({"action": action, "args": args}), env=env,
                                        encoding="utf-8", capture_output=True, check=True, timeout=10)
                self.assertEqual(result.stderr, "")
                self.assertEqual(len(result.stdout.splitlines()), 1)
                payload = json.loads(result.stdout)
                if kind:
                    self.assertIs(payload["ok"], False)
                    self.assertEqual(payload["error"]["kind"], kind)
                else:
                    self.assertFalse(payload["result"]["logged_in"])
                    self.assertFalse(payload["result"]["seed_bundle_exists"])
                    self.assertNotIn("state_path", payload["result"])

    def test_sdk_transport_and_png_adapter_are_offline(self):
        script = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sdk_runtime import load_sdk
runtime = load_sdk(Path(sys.argv[2]), Path(sys.argv[3]))
from aivs_sdk import auth, client, passport
from types import SimpleNamespace
from base64 import b64decode
flow = runtime.passport()
assert not flow.session.trust_env and not auth.requests.Session().trust_env
assert client.connect.keywords['proxy'] is None
assert all(key not in os.environ for key in ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'SSLKEYLOGFILE'))
assert os.environ['LX04_AIVS_CLIENT_CONFIG'].endswith('absent.json')
flow._begin_service_login = lambda: {'sid': 'fixture', 'qs': 'fixture', '_sign': 'fixture'}
flow._json_request = lambda *args, **kwargs: SimpleNamespace(text=json.dumps({'code': 0,
    'loginUrl': 'https://example.invalid/fixture', 'lp': 'https://example.invalid/fixture', 'timeout': 30}))
assert b64decode(flow.begin_qr()['qr_data_url'].split(',')[1]).startswith(b'\\x89PNG\\r\\n\\x1a\\n')
"""
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            env = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890",
                   "SSL_CERT_FILE": str(data / "absent.pem"), "SSL_CERT_DIR": str(data / "absent-ca"),
                   "SSLKEYLOGFILE": str(data / "absent-log"), "LX04_AIVS_CLIENT_CONFIG": str(data / "absent.json"),
                   "LX04_AIVS_CLIENT_SECRET": ""}
            result = subprocess.run([sys.executable, "-B", "-c", script, str(PLUGIN),
                                     str(PLUGIN / "vendor"), str(data)], env=env,
                                    capture_output=True, check=True, timeout=10)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertFalse((data / "absent-log").exists())


if __name__ == "__main__":
    unittest.main()
