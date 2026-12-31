"""Virtual AIVS device identity generation.

The AIVS Android SDK derives its device ID from the lowercase wlan0 MAC with
MD5 (DeviceUtils.getDeviceId on Android 8.1 / LX04 without telephony IDs).
For a virtual device we generate a locally administered unicast MAC and apply
the same derivation, or accept an explicit MAC / 32-hex device ID.
"""

from __future__ import annotations

import hashlib
import re
import secrets

MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$")
DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def device_id_from_mac(mac: str) -> str:
    normalized = mac.strip().lower()
    if not MAC_RE.fullmatch(normalized):
        raise ValueError("MAC must look like aa:bb:cc:dd:ee:ff")
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def generate_virtual_mac() -> str:
    # Locally administered (bit 1 set), unicast (bit 0 clear).
    first = (secrets.randbits(8) & 0xFC) | 0x02
    rest = [secrets.randbits(8) for _ in range(5)]
    return ":".join(f"{b:02x}" for b in [first, *rest])


def generate_virtual_device(*, mac: str | None = None, device_id: str | None = None) -> dict:
    if device_id:
        normalized = device_id.strip().lower()
        if not DEVICE_ID_RE.fullmatch(normalized):
            raise ValueError("device_id must be exactly 32 lowercase hex characters")
        return {"virtual": True, "mac": mac.strip().lower() if mac else None, "device_id": normalized}
    chosen_mac = (mac or generate_virtual_mac()).strip().lower()
    return {"virtual": True, "mac": chosen_mac, "device_id": device_id_from_mac(chosen_mac)}

