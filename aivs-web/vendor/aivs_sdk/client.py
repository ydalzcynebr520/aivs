"""AIVS long-connection client with automatic credential refresh."""

from __future__ import annotations

import base64
import json
import sys
import time
import uuid
from pathlib import Path

# Reuse the vendored websockets runtime shipped with this SDK.
_VENDOR = Path(__file__).resolve().parent / "vendor"
if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

from .auth import CredentialManager
from .voices import resolve_voice


class AivsClientError(RuntimeError):
    def __init__(self, message: str, *, kind: str = "cloud_error", events: list[dict] | None = None):
        super().__init__(message)
        self.kind = kind
        self.events = events or []


def _append_unique(items: list[str], value: object) -> None:
    if not isinstance(value, str):
        return
    text = value.strip()
    if text and text not in items:
        items.append(text)


def extract_texts(events: list[dict]) -> tuple[str, list[str], list[str]]:
    speaks: list[str] = []
    toasts: list[str] = []
    generals: list[str] = []
    rich: list[str] = []
    for event in events:
        ns, name, payload = event.get("namespace"), event.get("name"), event.get("payload")
        if not isinstance(payload, dict):
            continue
        if ns == "SpeechSynthesizer" and name == "Speak":
            _append_unique(speaks, payload.get("text"))
        elif ns == "Template" and name == "Toast":
            _append_unique(toasts, payload.get("text"))
        elif ns == "Template" and name == "General":
            _append_unique(generals, payload.get("text"))
        elif ns == "Template" and name == "PlayInfo":
            items = payload.get("items")
            if isinstance(items, list):
                for item in items[:8]:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        _append_unique(rich, item["text"].strip()[:1000])
    primary = speaks or toasts or generals
    reply = "\n".join(primary)
    display: list[str] = []
    for text in toasts + generals + rich:
        if text not in primary and text not in display:
            display.append(text)
    return reply, speaks, display


def extract_transcript(events: list[dict]) -> str:
    partial = ""
    final = ""
    for event in events:
        if event.get("namespace") != "SpeechRecognizer" or event.get("name") != "RecognizeResult":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            continue
        text = "".join(
            str(item.get("text") or "") for item in payload["results"] if isinstance(item, dict)
        ).strip()
        if not text:
            continue
        if payload.get("is_final"):
            final = text
        else:
            partial = text
    return final or partial


class AivsClient:
    """Stateful XiaoAi AIVS client using a CredentialManager for tokens + virtual device ID."""

    def __init__(
        self,
        manager: CredentialManager | None = None,
        *,
        timeout: float = 30.0,
        tts_options: dict | None = None,
        tts_vendor: str | None = None,
        asr_options: dict | None = None,
        locale_options: dict | None = None,
        request_state: dict | None = None,
        model_id: str | None = None,
    ):
        self.manager = manager or CredentialManager()
        self.timeout = timeout
        self.profile = self.manager.profile
        self.model_id = model_id
        self.tts_options = dict(tts_options or {})
        self.asr_options = dict(asr_options or {})
        self.locale_options = dict(locale_options or {})
        self.request_state = dict(request_state or {})
        if tts_vendor:
            self.request_state["tts_vendor"] = resolve_voice(tts_vendor)
        self._ws = None
        self._state: dict | None = None

    @property
    def tts_vendor(self) -> str | None:
        return self.request_state.get("tts_vendor")

    def set_voice(self, voice: str | None) -> None:
        """Switch tone_id for subsequent text/voice requests (next-request effect)."""
        resolved = resolve_voice(voice)
        if resolved:
            self.request_state["tts_vendor"] = resolved
        else:
            self.request_state.pop("tts_vendor", None)

    def set_model(self, model_id: str | None) -> None:
        """Use a different device model on the next connection; None restores the profile."""
        if model_id != self.model_id:
            self.model_id = model_id
            self.close()

    def _event(self, namespace: str, name: str, payload: dict) -> dict:
        return {
            "header": {"namespace": namespace, "name": name, "id": uuid.uuid4().hex},
            "payload": payload,
        }

    def _attach_request_state(self, event: dict) -> dict:
        """Attach General.RequestState (including tts_vendor) to a request event."""
        if self.request_state:
            event["context"] = [
                {
                    "header": {"namespace": "General", "name": "RequestState"},
                    "payload": dict(self.request_state),
                }
            ]
        return event

    def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _connect(self) -> None:
        self.close()
        last_error: Exception | None = None
        for attempt in range(2):
            state = self.manager.ensure_valid(force_refresh=False)
            header = self.manager.authorization_header(state)
            try:
                ws = connect(
                    self.profile.aivs_url,
                    additional_headers={"Authorization": header},
                    open_timeout=12,
                    close_timeout=2,
                    compression=None,
                    max_size=16 * 1024 * 1024,
                    ping_interval=20,
                    ping_timeout=20,
                )
            except InvalidStatus as error:
                last_error = error
                if attempt == 0:
                    self.manager.ensure_valid(force_refresh=True)
                    continue
                raise
            device = state["device"]
            config = self._event(
                "Settings",
                "GlobalConfig",
                {
                    "client_info": {
                        "device_id": device["device_id"],
                        "miot_did": device["miot_did"],
                        "sn": device.get("sn") or "VIRTUAL-LX04",
                        "model_id": self.model_id if self.model_id is not None else self.profile.model_id,
                    },
                    "locale": {"langs": [self.locale_options.get("lang", "zh-CN")],
                               "location": self.locale_options.get("location", "CN"),
                               "region": self.locale_options.get("region", "MAINLAND")},
                    "asr": {"lang": "zh-CN", "vad": False, "partial_result": False, **self.asr_options},
                    "tts": {"lang": "zh-CN", "codec": "MP3", "audio_type": "STREAM", **self.tts_options},
                },
            )
            try:
                ws.send(json.dumps(config, ensure_ascii=False))
            except Exception:
                try:
                    ws.close()
                except Exception:
                    pass
                raise
            time.sleep(0.15)
            self._ws = ws
            self._state = state
            return
        if last_error:
            raise last_error

    def _collect(self, events: list[dict], audio: bytearray, started: float) -> dict:
        deadline = time.monotonic() + self.timeout
        audio_frames = 0
        overflow = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("AIVS response timed out waiting for Dialog.Finish")
            message = self._ws.recv(timeout=remaining)
            if isinstance(message, bytes):
                audio_frames += 1
                if not overflow:
                    if len(audio) + len(message) <= 8 * 1024 * 1024:
                        audio.extend(message)
                    else:
                        audio.clear()
                        overflow = True
                continue
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            header = data.get("header") if isinstance(data.get("header"), dict) else {}
            namespace, name = str(header.get("namespace") or ""), str(header.get("name") or "")
            events.append(
                {
                    "namespace": namespace,
                    "name": name,
                    "id": header.get("id"),
                    "dialog_id": header.get("dialog_id"),
                    "payload": data.get("payload"),
                }
            )
            if namespace == "Dialog" and name == "Finish":
                break
        latency = round((time.perf_counter() - started) * 1000, 1)
        reply, speak_texts, display = extract_texts(events)
        transcript = extract_transcript(events)
        dialog_id = next((e["dialog_id"] for e in reversed(events) if e.get("dialog_id")), None)
        return {
            "ok": True,
            "reply": reply,
            "speak_texts": speak_texts,
            "display_texts": display,
            "dialog_id": dialog_id,
            "latency_ms": latency,
            "event_count": len(events),
            "binary_frames": audio_frames,
            "audio": bytes(audio) if audio and not overflow else b"",
            "audio_overflow": overflow,
            "events": events,
            "transcript": transcript,
            "device_id": self._state["device"]["device_id"] if self._state else None,
        }

    def chat(self, text: str) -> dict:
        """Text Nlp.Request -> text + MP3 TTS, with automatic token refresh."""
        events: list[dict] = []
        for attempt in range(2):
            try:
                if self._ws is None:
                    self._connect()
                started = time.perf_counter()
                request = self._event("Nlp", "Request", {"query": str(text)})
                self._attach_request_state(request)
                audio = bytearray()
                self._ws.send(json.dumps(request, ensure_ascii=False))
                result = self._collect(events, audio, started)
                result["input_mode"] = "text"
                return result
            except InvalidStatus as error:
                self.close()
                self.manager.ensure_valid(force_refresh=True)
                if attempt == 0:
                    continue
                status = getattr(getattr(error, "response", None), "status_code", "?")
                raise AivsClientError(f"AIVS handshake failed after token refresh: HTTP {status}", kind="unauthorized") from None
            except TimeoutError:
                self.close()
                if attempt == 0:
                    continue
                raise AivsClientError("AIVS response timed out", kind="timeout", events=events) from None
            except (ConnectionClosed, InvalidHandshake, OSError) as error:
                self.close()
                if attempt == 0:
                    continue
                raise AivsClientError(f"AIVS connection failed: {type(error).__name__}", kind="connection", events=events) from None
        raise AivsClientError("AIVS request failed")

    def voice(self, pcm: bytes, sample_rate: int = 16000) -> dict:
        """Raw mono signed 16-bit little-endian PCM (16 kHz) -> cloud ASR + NLP + TTS."""
        if sample_rate != 16000 or not pcm or len(pcm) % 2 or len(pcm) > 30 * 16000 * 2:
            raise ValueError("voice() expects 16 kHz mono PCM16LE, 1..30 seconds")
        events: list[dict] = []
        for attempt in range(2):
            try:
                if self._ws is None:
                    self._connect()
                started = time.perf_counter()
                eid = uuid.uuid4().hex
                recognize = self._event(
                    "SpeechRecognizer",
                    "Recognize",
                    {
                        "asr": {
                            "format": {"codec": "PCM", "bits": 16, "rate": 16000, "channel": 1},
                            "lang": self.asr_options.get("lang", "zh-CN"),
                            "enable_timeout": False,
                            "partial_result": bool(self.asr_options.get("partial_result", True)),
                        },
                        "remove_end_punctuation": True,
                        "is_using_local_vad": True,
                    },
                )
                recognize["header"]["id"] = eid
                self._attach_request_state(recognize)
                finished = self._event("SpeechRecognizer", "RecognizeStreamFinished", {})
                finished["header"]["id"] = eid
                self._ws.send(json.dumps(recognize, ensure_ascii=False))
                for offset in range(0, len(pcm), 3200):
                    self._ws.send(pcm[offset : offset + 3200])
                self._ws.send(json.dumps(finished, ensure_ascii=False))
                audio = bytearray()
                result = self._collect(events, audio, started)
                result["input_mode"] = "voice"
                return result
            except InvalidStatus:
                self.close()
                self.manager.ensure_valid(force_refresh=True)
                if attempt == 0:
                    continue
                raise AivsClientError("AIVS voice handshake failed after token refresh", kind="unauthorized") from None
            except TimeoutError:
                self.close()
                if attempt == 0:
                    continue
                raise AivsClientError("AIVS voice response timed out", kind="timeout", events=events) from None
            except (ConnectionClosed, InvalidHandshake, OSError) as error:
                self.close()
                if attempt == 0:
                    continue
                raise AivsClientError(f"AIVS voice connection failed: {type(error).__name__}", kind="connection", events=events) from None
        raise AivsClientError("AIVS voice request failed")
