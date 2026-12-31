"""Command-line interface for the local AIVS SDK."""

from __future__ import annotations

import argparse
import json
import sys
import time
import wave
from pathlib import Path

from .auth import CredentialManager, DEFAULT_CREDENTIAL_BUNDLE, DEFAULT_STATE_PATH
from .client import AivsClient
from .virtual_device import generate_virtual_device


def _manager(args) -> CredentialManager:
    return CredentialManager(args.state, seed_bundle_path=args.seed)


def cmd_status(args) -> int:
    status = _manager(args).status()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def cmd_issue(args) -> int:
    manager = _manager(args)
    device = None
    if args.device_id or args.mac:
        device = generate_virtual_device(mac=args.mac, device_id=args.device_id)
    elif not args.rotate and manager.load():
        device = None  # reuse stored virtual identity
    started = time.time()
    state = manager.issue(device=device, rotate_virtual_device=args.rotate)
    status = manager.status()
    print(f"issued new AIVS token set in {time.time() - started:.2f}s")
    print("device_id  :", status["device"]["device_id"], "(virtual)" if status["device"]["virtual"] else "")
    print("virtual_mac:", status["device"]["mac"])
    print("miot_did   :", status["device"]["miot_did"])
    print("expires_at :", status["expires_at"])
    print("access_sha :", status["access_token_sha256_prefix"], "len", status["access_token_length"])
    print("refresh_sha:", status["refresh_token_sha256_prefix"], "len", status["refresh_token_length"])
    print("state      :", status["state_path"])
    return 0


def cmd_refresh(args) -> int:
    manager = _manager(args)
    before = manager.status()
    started = time.time()
    state = manager.ensure_valid(force_refresh=True, margin_seconds=0)
    after = manager.status()
    print(f"auto-refresh completed in {time.time() - started:.2f}s")
    print("access_token sha:", before.get("access_token_sha256_prefix"), "->", after["access_token_sha256_prefix"])
    print("refresh_token sha:", before.get("refresh_token_sha256_prefix"), "->", after["refresh_token_sha256_prefix"])
    print("token changed:", before.get("refresh_token_sha256_prefix") != after["refresh_token_sha256_prefix"])
    print("expires_at:", after["expires_at"], "remaining_seconds:", after["remaining_seconds"])
    return 0


def cmd_chat(args) -> int:
    client = AivsClient(_manager(args), tts_vendor=args.voice, tts_options=({"volume": args.volume} if args.volume is not None else None))
    try:
        result = client.chat(args.text)
        print("device_id:", result.get("device_id"))
        print("reply:", result["reply"])
        print("latency_ms:", result["latency_ms"], "audio_bytes:", len(result["audio"]), "events:", result["event_count"])
        if args.audio:
            Path(args.audio).write_bytes(result["audio"])
            print("audio saved:", args.audio)
        return 0
    finally:
        client.close()


def cmd_voice(args) -> int:
    with wave.open(args.wav, "rb") as handle:
        if handle.getnchannels() != 1 or handle.getsampwidth() != 2 or handle.getframerate() != 16000:
            raise SystemExit("input WAV must be 16 kHz mono 16-bit PCM")
        pcm = handle.readframes(handle.getnframes())
    client = AivsClient(_manager(args), tts_vendor=args.voice, tts_options=({"volume": args.volume} if args.volume is not None else None))
    try:
        result = client.voice(pcm)
        print("device_id:", result.get("device_id"))
        print("transcript:", result["transcript"])
        print("reply:", result["reply"])
        print("latency_ms:", result["latency_ms"], "audio_bytes:", len(result["audio"]))
        if args.audio:
            Path(args.audio).write_bytes(result["audio"])
            print("audio saved:", args.audio)
        return 0
    finally:
        client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aivs_sdk", description="Local XiaoAi AIVS LX04 SDK")
    parser.add_argument("--state", default=str(DEFAULT_STATE_PATH), help="token state JSON path")
    parser.add_argument("--seed", default=str(DEFAULT_CREDENTIAL_BUNDLE), help="LX04 credential bundle with oauth2.0 seed token")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("status", help="show virtual device and token validity (no secrets)")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("issue", help="silently obtain new tokens via ROPCGS (no MicoLauncher login)")
    p.add_argument("--rotate", action="store_true", help="generate a new virtual MAC and device ID")
    p.add_argument("--mac", help="explicit virtual MAC aa:bb:cc:dd:ee:ff (device_id = md5(mac))")
    p.add_argument("--device-id", help="explicit 32-hex virtual device ID (overrides MAC-derived ID)")
    p.set_defaults(func=cmd_issue)
    p = sub.add_parser("refresh", help="force automatic refresh-token rotation and save new state")
    p.set_defaults(func=cmd_refresh)
    p = sub.add_parser("chat", help="send text through AIVS and get text + MP3")
    p.add_argument("text")
    p.add_argument("--audio", help="write returned MP3 to this path")
    p.add_argument("--voice", help="tone_id: AiNiRobot (default/蜜糖), XiaoMi (茉莉), XiaoMi_M88 (青葱), XiaoMi_xinran (泡芙)")
    p.add_argument("--volume", type=int, help="TTS volume 1-100 (provider default when omitted)")
    p.set_defaults(func=cmd_chat)
    p = sub.add_parser("voice", help="send 16 kHz mono PCM16 WAV for cloud ASR + chat + TTS")
    p.add_argument("wav")
    p.add_argument("--audio", help="write returned MP3 to this path")
    p.add_argument("--voice", help="tone_id: AiNiRobot (default/蜜糖), XiaoMi (茉莉), XiaoMi_M88 (青葱), XiaoMi_xinran (泡芙)")
    p.add_argument("--volume", type=int, help="TTS volume 1-100 (provider default when omitted)")
    p.set_defaults(func=cmd_voice)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
