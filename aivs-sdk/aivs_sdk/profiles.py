"""Product profiles and portable data-directory resolution for the AIVS SDK.

The product OAuth ``client_secret`` is intentionally not stored in the
repository. Provide it through ``LX04_AIVS_CLIENT_SECRET`` or a local
``client.json`` inside the project data directory (``data`` by default).
``LX04_AIVS_DATA`` overrides that directory.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


def default_data_dir() -> Path:
    """Return the only directory this SDK may use for local credentials/state."""
    override = os.environ.get("LX04_AIVS_DATA", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    here = Path(__file__).resolve()
    # Repository layout: <project>/aivs_sdk/profiles.py
    return here.parents[1] / "data"


def _load_client_config() -> dict:
    candidates: list[Path] = []
    explicit = os.environ.get("LX04_AIVS_CLIENT_CONFIG", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.append(default_data_dir() / "client.json")
    for path in candidates:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and raw.get("client_id") and raw.get("client_secret"):
            return raw
    return {}


_CONFIG = _load_client_config()
_CLIENT_ID = (
    os.environ.get("LX04_AIVS_CLIENT_ID", "").strip()
    or str(_CONFIG.get("client_id") or "").strip()
    or "310807211611790336"
)
_CLIENT_SECRET = (
    os.environ.get("LX04_AIVS_CLIENT_SECRET", "").strip()
    or str(_CONFIG.get("client_secret") or "").strip()
)


@dataclass(frozen=True)
class AivsProfile:
    name: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scope_ids: tuple[int, ...]
    account_base: str = "https://account.xiaomi.com"
    aivs_url: str = "wss://speech.ai.xiaomi.com/speech/v1.0/longaccess"
    model_id: str = "LX04"

    @property
    def scope(self) -> str:
        return " ".join(str(item) for item in self.scope_ids)

    @property
    def ropcgs_scopes_url(self) -> str:
        return self.account_base + "/oauth2/user-credentials/scopes"

    @property
    def ropcgs_issued_token_url(self) -> str:
        return self.account_base + "/oauth2/user-credentials/issued-token"

    @property
    def oauth_token_url(self) -> str:
        return self.account_base + "/oauth2/auth/token"


LX04_PROFILE = AivsProfile(
    name="lx04",
    client_id=_CLIENT_ID,
    # Loaded from the local portable data directory or environment; never committed.
    client_secret=_CLIENT_SECRET,
    redirect_uri="https://www.mico.miwifi.com",
    scope_ids=(20000, 6000),
)
