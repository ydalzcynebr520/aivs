"""Detached LX04 AIVS authorization, virtual device identity and token refresh.

Two Xiaomi endpoints are used:

1. ROPCGS (Resource Owner Password Credentials Grant Service) on
   account.xiaomi.com, authorized by the account's stored ``oauth2.0`` service
   token. This silently issues a new access_token / refresh_token for a chosen
   device_id without a MicoLauncher login screen.
2. The AIVS SDK's ``/oauth2/auth/token`` endpoint with ``grant_type=refresh_token``
   to rotate the refresh token and renew the access token automatically.

Only standard ``requests`` is required by this module.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from .profiles import AivsProfile, LX04_PROFILE, default_data_dir
from .virtual_device import generate_virtual_device

DEFAULT_DATA_DIR = default_data_dir()
DEFAULT_CREDENTIAL_BUNDLE = DEFAULT_DATA_DIR / "lx04-cloud-credentials.json"
DEFAULT_STATE_PATH = DEFAULT_DATA_DIR / "aivs-sdk-state.json"
USER_AGENT = "MicoLauncher/5.0.0 (Linux; Android 8.1.0; LX04)"


class AivsAuthError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, code: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code


def iso_from_epoch(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def scope_data_for(device_id: str, miot_did: str) -> str:
    raw = json.dumps({"d": device_id, "md": miot_did}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def state_for(device_id: str, miot_did: str) -> str:
    return hashlib.sha256(f"d={device_id}&md={miot_did}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "mac"
    scope: str = ""
    device_id: str = ""
    mac_algorithm: str | None = None
    mac_key: str | None = None
    open_id: str | None = None
    union_id: str | None = None

    @classmethod
    def from_response(cls, payload: dict) -> "TokenSet":
        access = payload.get("access_token")
        refresh = payload.get("refresh_token")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise AivsAuthError("token response did not contain access_token and refresh_token")
        return cls(
            access_token=access,
            refresh_token=refresh,
            expires_in=int(payload.get("expires_in") or 0),
            token_type=str(payload.get("token_type") or "mac"),
            scope=str(payload.get("scope") or ""),
            device_id=str(payload.get("device_id") or ""),
            mac_algorithm=payload.get("mac_algorithm"),
            mac_key=payload.get("mac_key"),
            open_id=payload.get("open_id"),
            union_id=payload.get("union_id"),
        )


def _response_json(response: requests.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        raise AivsAuthError(
            f"Xiaomi account endpoint returned non-JSON HTTP {response.status_code}",
            status=response.status_code,
        ) from None
    if not isinstance(data, dict):
        raise AivsAuthError("Xiaomi account endpoint returned unexpected JSON")
    return data


class XiaomiAccountAuth:
    """Low-level Xiaomi account / AIVS OAuth calls."""

    def __init__(self, profile: AivsProfile = LX04_PROFILE, *, timeout: float = 20.0):
        self.profile = profile
        self.timeout = timeout

    def _require_secret(self) -> None:
        if not self.profile.client_secret:
            raise AivsAuthError(
                "缺少 AIVS 客户端凭据：请在数据目录（默认 data/client.json，可用 LX04_AIVS_DATA 指定）"
                "中配置 client_id/client_secret，或设置 LX04_AIVS_CLIENT_SECRET。"
            )

    def _ropcgs_session(self, seed_service_token: str) -> requests.Session:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": USER_AGENT,
                # CookieForROPCGS.loadForRequest: "<sid>_serviceToken=<oauth2.0 Authtoken>"
                "Cookie": "oauth2.0_serviceToken=" + seed_service_token,
            }
        )
        return session

    def request_scope_code(
        self,
        device_id: str,
        miot_did: str,
        seed_service_token: str,
        *,
        session: requests.Session | None = None,
    ) -> dict:
        """GET /oauth2/user-credentials/scopes -> {status, code, scope, state}."""
        own_session = session is None
        client = session or self._ropcgs_session(seed_service_token)
        params = {
            "client_id": self.profile.client_id,
            "sid": "oauth2.0",
            "scope": self.profile.scope,
            "pt": "1",
            "state": state_for(device_id, miot_did),
        }
        try:
            response = client.get(self.profile.ropcgs_scopes_url, params=params, timeout=self.timeout)
        finally:
            if own_session:
                client.close()
        data = _response_json(response)
        if response.status_code != 200 or data.get("status") != "ok" or not data.get("code"):
            raise AivsAuthError(
                f"ROPCGS scopes failed: HTTP {response.status_code} status={data.get('status')!r}",
                status=response.status_code,
                code=data.get("status"),
            )
        return data

    def exchange_code(
        self,
        code: str,
        user_id: str,
        device_id: str,
        miot_did: str,
        seed_service_token: str,
        *,
        session: requests.Session | None = None,
    ) -> TokenSet:
        """POST /oauth2/user-credentials/issued-token (form fields from Retrofit annotations)."""
        self._require_secret()
        own_session = session is None
        client = session or self._ropcgs_session(seed_service_token)
        form = {
            "grant_type": "password",
            "client_id": self.profile.client_id,
            "client_secret": self.profile.client_secret,
            "sid": "oauth2.0",
            "code": code,
            "user_id": str(user_id),
            "pt": "1",
            "scope_data": scope_data_for(device_id, miot_did),
        }
        try:
            response = client.post(self.profile.ropcgs_issued_token_url, data=form, timeout=self.timeout)
        finally:
            if own_session:
                client.close()
        data = _response_json(response)
        if response.status_code != 200:
            raise AivsAuthError(
                f"ROPCGS issued-token failed: HTTP {response.status_code}",
                status=response.status_code,
                code=data.get("error") or data.get("code"),
            )
        tokens = TokenSet.from_response(data)
        if tokens.device_id and tokens.device_id != device_id:
            raise AivsAuthError("issued token is bound to an unexpected device_id")
        return tokens

    def issue_for_device(
        self,
        device_id: str,
        miot_did: str,
        seed_service_token: str,
        user_id: str,
    ) -> TokenSet:
        """Silent new authorization for device_id using an existing oauth2.0 service token."""
        session = self._ropcgs_session(seed_service_token)
        try:
            scope = self.request_scope_code(device_id, miot_did, seed_service_token, session=session)
            return self.exchange_code(
                scope["code"], user_id, device_id, miot_did, seed_service_token, session=session
            )
        finally:
            session.close()

    def refresh(self, device_id: str, miot_did: str, refresh_token: str) -> TokenSet:
        """AIVS SDK OAuthProvider refresh: GET /oauth2/auth/token?pt=1&..."""
        self._require_secret()
        params = {
            "pt": "1",
            "scope_data": scope_data_for(device_id, miot_did),
            "client_id": self.profile.client_id,
            "client_secret": self.profile.client_secret,
            "redirect_uri": self.profile.redirect_uri,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        response = requests.get(
            self.profile.oauth_token_url,
            params=params,
            headers={"User-Agent": "okhttp/3.12.3"},
            timeout=self.timeout,
        )
        data = _response_json(response)
        if response.status_code != 200 or "access_token" not in data:
            description = data.get("error_description") or data.get("message") or ""
            raise AivsAuthError(
                f"AIVS token refresh failed: HTTP {response.status_code} error={data.get('error')!r} {description}".strip(),
                status=response.status_code,
                code=data.get("error"),
            )
        return TokenSet.from_response(data)


class CredentialManager:
    """Persistent token store with automatic refresh and re-authorization."""

    def __init__(
        self,
        state_path: str | os.PathLike = DEFAULT_STATE_PATH,
        *,
        seed_bundle_path: str | os.PathLike = DEFAULT_CREDENTIAL_BUNDLE,
        profile: AivsProfile = LX04_PROFILE,
        auth: XiaomiAccountAuth | None = None,
        refresh_margin_seconds: int = 86400,
        login_seed_path: str | os.PathLike | None = None,
    ):
        self.state_path = Path(state_path)
        self.seed_bundle_path = Path(seed_bundle_path)
        self.login_seed_path = Path(login_seed_path) if login_seed_path is not None else self.state_path.parent / "aivs-login-seed.json"
        self.profile = profile
        self.auth = auth or XiaomiAccountAuth(profile)
        self.refresh_margin_seconds = refresh_margin_seconds
        self._lock = threading.RLock()

    def load(self) -> dict | None:
        if not self.state_path.is_file():
            return None
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self, state: dict) -> None:
        self._atomic_write(self.state_path, state)

    @staticmethod
    def _atomic_write(path: Path, state: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".aivs-state-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def load_login_seed(self) -> dict | None:
        """Load persistent independent-login seed; migrate legacy seed embedded in token state."""
        if self.login_seed_path.is_file():
            try:
                seed = json.loads(self.login_seed_path.read_text(encoding="utf-8"))
                if isinstance(seed, dict) and seed.get("service_token") and seed.get("user_id"):
                    return seed
            except (OSError, ValueError):
                pass
        state = self.load()
        if state:
            account = state.get("account") or {}
            if account.get("seed_service_token") and account.get("seed_user_id"):
                seed = {
                    "schema": "aivs-login-seed/v1",
                    "service_token": account["seed_service_token"],
                    "user_id": str(account["seed_user_id"]),
                    "miot_did": str(state.get("device", {}).get("miot_did") or ""),
                    "source": "standalone_login",
                    "obtained_at": int(time.time()),
                }
                self._atomic_write(self.login_seed_path, seed)
                return seed
        return None

    def install_login_seed(self, seed: dict) -> None:
        payload = {
            "schema": "aivs-login-seed/v1",
            "service_token": seed["service_token"],
            "user_id": str(seed["user_id"]),
            "miot_did": str(seed.get("miot_did") or ""),
            "source": seed.get("source") or "standalone_login",
            "obtained_at": int(time.time()),
        }
        self._atomic_write(self.login_seed_path, payload)

    def has_login_seed(self) -> bool:
        return self.load_login_seed() is not None

    def clear_credentials(self, *, include_login_seed: bool = True) -> None:
        """Remove token state, and by default also remove the independent-login seed."""
        self.state_path.unlink(missing_ok=True)
        if include_login_seed:
            self.login_seed_path.unlink(missing_ok=True)

    def _seed(self) -> dict:
        login_seed = self.load_login_seed()
        if login_seed:
            return {
                "service_token": login_seed["service_token"],
                "user_id": str(login_seed["user_id"]),
                "miot_did": str(login_seed.get("miot_did") or ""),
                "source": login_seed.get("source") or "standalone_login",
            }
        if not self.seed_bundle_path.is_file():
            raise AivsAuthError("尚未登录：缺少账号授权种子，请先通过小米账号 Passport 登录。")
        bundle = json.loads(self.seed_bundle_path.read_text(encoding="utf-8"))
        tokens = bundle["credentials"]["mi_account_service_tokens"]["tokens"]
        return {
            "service_token": tokens["oauth2.0"]["service_token"],
            "user_id": str(bundle["account"]["user_id"]),
            "miot_did": str(bundle["device"]["miot_did"]),
            "source": "device_bundle",
        }

    def _state_from_tokens(
        self,
        tokens: TokenSet,
        device: dict,
        miot_did: str,
        seed: dict,
        *,
        previous: dict | None = None,
    ) -> dict:
        now = time.time()
        expires_at = now + (tokens.expires_in or 2592000)
        device_state = {
            "virtual": bool(device.get("virtual", True)),
            "mac": device.get("mac"),
            "device_id": device["device_id"],
            "miot_did": miot_did,
            "model_id": self.profile.model_id,
            "sn": (previous or {}).get("device", {}).get("sn") or "VIRTUAL-" + device["device_id"][:12].upper(),
        }
        return {
            "schema": "aivs-sdk-state/v1",
            "profile": self.profile.name,
            "account": {
                "user_id": str(seed["user_id"]),
                "open_id": tokens.open_id or (previous or {}).get("account", {}).get("open_id"),
                "union_id": tokens.union_id or (previous or {}).get("account", {}).get("union_id"),
                "seed_bundle": str(self.seed_bundle_path),
                "seed_source": seed.get("source") or "device_bundle",
                "seed_service_token": seed.get("service_token"),
                "seed_user_id": str(seed["user_id"]),
            },
            "device": device_state,
            "tokens": {
                "access_token": tokens.access_token,
                "refresh_token": tokens.refresh_token,
                "token_type": tokens.token_type,
                "scope": tokens.scope or self.profile.scope,
                "device_id": tokens.device_id or device["device_id"],
                "mac_algorithm": tokens.mac_algorithm,
                "mac_key": tokens.mac_key,
                "expires_in": tokens.expires_in or 2592000,
                "obtained_at": int(now),
                "obtained_at_iso": iso_from_epoch(now),
                "expires_at": int(expires_at),
                "expires_at_iso": iso_from_epoch(expires_at),
                "refresh_token_sha256_prefix": hashlib.sha256(tokens.refresh_token.encode()).hexdigest()[:12],
                "access_token_sha256_prefix": hashlib.sha256(tokens.access_token.encode()).hexdigest()[:12],
            },
        }

    def issue(
        self,
        *,
        device: dict | None = None,
        miot_did: str | None = None,
        rotate_virtual_device: bool = False,
        seed_override: dict | None = None,
    ) -> dict:
        """Silently obtain a fresh token set through ROPCGS using the account seed."""
        with self._lock:
            previous = self.load()
            seed = seed_override or self._seed()
            if device is None:
                if previous and not rotate_virtual_device:
                    device = {
                        "virtual": True,
                        "mac": previous["device"].get("mac"),
                        "device_id": previous["device"]["device_id"],
                    }
                else:
                    device = generate_virtual_device()
            chosen_md = str(miot_did or (previous or {}).get("device", {}).get("miot_did") or seed["miot_did"])
            tokens = self.auth.issue_for_device(device["device_id"], chosen_md, seed["service_token"], seed["user_id"])
            state = self._state_from_tokens(tokens, device, chosen_md, seed, previous=previous)
            self.save(state)
            return state

    def login_with_seed(
        self,
        service_token: str,
        user_id: str,
        miot_did: str,
        *,
        device: dict | None = None,
        rotate_virtual_device: bool = False,
    ) -> dict:
        """Install an oauth2.0 seed obtained from standalone Xiaomi Passport login and issue AIVS tokens."""
        seed = {
            "service_token": service_token,
            "user_id": str(user_id),
            "miot_did": str(miot_did or ""),
            "source": "standalone_login",
        }
        self.install_login_seed(seed)
        return self.issue(
            device=device,
            miot_did=miot_did,
            rotate_virtual_device=rotate_virtual_device,
            seed_override=seed,
        )

    def ensure_valid(self, *, force_refresh: bool = False, margin_seconds: int | None = None) -> dict:
        """Return valid credentials, refreshing automatically before expiry (or on force)."""
        with self._lock:
            state = self.load()
            if state is None:
                return self.issue()
            margin = self.refresh_margin_seconds if margin_seconds is None else margin_seconds
            now = time.time()
            expires_at = float(state.get("tokens", {}).get("expires_at", 0))
            if not force_refresh and now < expires_at - margin:
                return state
            refresh_token = state.get("tokens", {}).get("refresh_token")
            device = state.get("device", {})
            if refresh_token and device.get("device_id") and device.get("miot_did"):
                try:
                    tokens = self.auth.refresh(device["device_id"], device["miot_did"], refresh_token)
                    seed = self._seed()
                    new_state = self._state_from_tokens(tokens, device, device["miot_did"], seed, previous=state)
                    if tokens.device_id and tokens.device_id != device["device_id"]:
                        raise AivsAuthError("refreshed token is bound to an unexpected device_id")
                    self.save(new_state)
                    return new_state
                except (requests.RequestException, AivsAuthError) as error:
                    # If the token is still valid, a transient network failure should not break callers.
                    if not force_refresh and now < expires_at:
                        return state
                    # Refresh token expired/revoked: silently re-authorize the same virtual device.
                    try:
                        return self.issue(
                            device={"virtual": True, "mac": device.get("mac"), "device_id": device["device_id"]},
                            miot_did=device["miot_did"],
                        )
                    except Exception:
                        raise error
            return self.issue(device=device or None, miot_did=device.get("miot_did"))

    def status(self) -> dict:
        state = self.load()
        if not state:
            return {"initialized": False, "state_path": str(self.state_path)}
        tokens = state["tokens"]
        now = time.time()
        remaining = max(0, int(float(tokens["expires_at"]) - now))
        return {
            "initialized": True,
            "state_path": str(self.state_path),
            "profile": state.get("profile"),
            "account_user_id": state["account"]["user_id"],
            "device": state["device"],
            "token_valid": now < float(tokens["expires_at"]),
            "expires_at": tokens["expires_at_iso"],
            "remaining_seconds": remaining,
            "access_token_length": len(tokens["access_token"]),
            "refresh_token_length": len(tokens["refresh_token"]),
            "access_token_sha256_prefix": tokens.get("access_token_sha256_prefix"),
            "refresh_token_sha256_prefix": tokens.get("refresh_token_sha256_prefix"),
        }

    def authorization_header(self, state: dict | None = None) -> str:
        state = state or self.ensure_valid()
        device = state["device"]
        tokens = state["tokens"]
        scope = scope_data_for(device["device_id"], device["miot_did"])
        return (
            f"DO-TOKEN-V1 app_id:{self.profile.client_id},scope_data:{scope},"
            f"access_token:{tokens['access_token']}"
        )
