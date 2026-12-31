"""Local PyPI-free SDK for Xiaomi XiaoAi AIVS (LX04 profile).

Features:
- silent device-token issuance through Xiaomi account ROPCGS using the stored
  oauth2.0 service token (no MicoLauncher UI login);
- persistent token state with automatic refresh-token rotation;
- virtual AIVS device IDs derived exactly like DeviceUtils.getDeviceId;
- AIVS text chat, speech recognition (PCM16k upload) and MP3 TTS output.
"""

from .auth import (
    DEFAULT_CREDENTIAL_BUNDLE,
    DEFAULT_STATE_PATH,
    AivsAuthError,
    CredentialManager,
    TokenSet,
    XiaomiAccountAuth,
    scope_data_for,
)
from .profiles import LX04_PROFILE, AivsProfile
from .virtual_device import device_id_from_mac, generate_virtual_device, generate_virtual_mac
from .passport import PassportCredentials, PassportError, PassportLoginSession
from .voices import VOICES, list_voices, resolve_voice

__all__ = [
    "AivsAuthError",
    "AivsProfile",
    "CredentialManager",
    "DEFAULT_CREDENTIAL_BUNDLE",
    "DEFAULT_STATE_PATH",
    "LX04_PROFILE",
    "PassportCredentials",
    "PassportError",
    "PassportLoginSession",
    "TokenSet",
    "VOICES",
    "XiaomiAccountAuth",
    "device_id_from_mac",
    "generate_virtual_device",
    "generate_virtual_mac",
    "list_voices",
    "resolve_voice",
    "scope_data_for",
]

__version__ = "1.0.0"
