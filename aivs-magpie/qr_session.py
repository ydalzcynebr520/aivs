"""Atomic QR state shared by short-lived bridges and a detached worker."""

import errno
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = "lx04-magpie-qr/v1"
ACTIVE = ("starting", "waiting", "issuing")
FINAL = ("done", "error", "cancelled", "expired")
START_SECONDS = 45
EXPIRY_GRACE = 30
MAX_QR_STATE = 2 * 1024 * 1024
QR_TIPS = "请使用小米设备的小米账号扫码，并在设备上确认登录。"
START_ERROR = "无法启动扫码登录，请重试。"
QR_ERROR = "小米扫码登录未完成，请重新发起。"
ISSUE_ERROR = "小米扫码已确认，AIVS 凭证签发失败，请检查 SDK 配置后重试。"


@contextmanager
def file_lock(path, timeout=20):
    """An OS-owned lock. An exited process cannot leave the lock held."""
    if os.name == "nt":
        import msvcrt

        def acquire(fd):
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

        def release(fd):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        def acquire(fd):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def release(fd):
            fcntl.flock(fd, fcntl.LOCK_UN)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                acquire(handle.fileno())
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError from None
                time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            release(handle.fileno())


class QrSessionStore:
    def __init__(self, data_dir):
        self.path = data_dir / "magpie-qr-session.json"
        self.lock_path = data_dir / "magpie-qr-session.lock"

    def lock(self):
        return file_lock(self.lock_path)

    def read(self):
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(MAX_QR_STATE + 1)
            if len(raw) > MAX_QR_STATE:
                return None
            state = json.loads(raw)
            if (isinstance(state, dict) and state.get("schema") == SCHEMA
                    and state.get("stage") in (*ACTIVE, *FINAL)
                    and type(state.get("expires_at")) is int):
                return state
        except (FileNotFoundError, ValueError):
            pass
        return None

    def write(self, state):
        payload = json.dumps(state, ensure_ascii=True, allow_nan=False)
        fd, temporary = tempfile.mkstemp(prefix=".magpie-qr-session-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(payload + "\n")
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def reserve(self, miot_did, restart, launch, *, session_id=None, previous_session_id=None):
        with self.lock():
            state = self.read()
            now = int(time.time())
            if previous_session_id is not None:
                if not state or state.get("session_id") != previous_session_id:
                    return None, False
                if state["stage"] != "expired" and (
                        state["stage"] in FINAL or time.time() <= state["expires_at"] + EXPIRY_GRACE):
                    return state, False
            elif (not restart and state and state["stage"] in ACTIVE and not state.get("cancel")
                    and state["expires_at"] > now):
                return state, False
            state = {"schema": SCHEMA, "session_id": session_id or uuid.uuid4().hex, "stage": "starting",
                     "qr_png_base64": None, "login_url": None, "qr_tips": None, "expires_in": START_SECONDS,
                     "expires_at": now + START_SECONDS, "error": None, "result": None,
                     "miot_did": miot_did, "created_at": now, "updated_at": now, "cancel": False}
            self.write(state)
            try:
                launch(state["session_id"], miot_did)
            except OSError:
                state = self.change(state, "error", error=START_ERROR)
            return state, True

    def current(self, session_id):
        state = self.read()
        return state if state and state.get("session_id") == session_id else None

    def active(self, session_id, stage):
        state = self.current(session_id)
        if (state and state["stage"] == stage and not state.get("cancel")
                and time.time() <= state["expires_at"] + EXPIRY_GRACE):
            return state
        return None

    def change(self, state, stage, **values):
        updated = {**state, "stage": stage, "qr_png_base64": None, "login_url": None,
                   "updated_at": int(time.time()), **values}
        self.write(updated)
        return updated

    def cancel(self, session_id=None):
        with self.lock():
            state = self.current(session_id) if session_id else self.read()
            if state and state["stage"] in ACTIVE:
                self.change(state, "cancelled", cancel=True)
                return {"stage": "cancelled", "active": False}
            return {"stage": "idle", "active": False}
