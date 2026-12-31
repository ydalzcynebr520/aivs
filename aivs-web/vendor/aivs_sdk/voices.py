"""Voice (tone_id / tts_vendor) values verified against the live AIVS account."""

from __future__ import annotations

# tone_id is sent as General.RequestState.tts_vendor in each request context.
VOICES: dict[str, dict] = {
    "AiNiRobot": {"name": "蜜糖", "gender": "female", "description": "甜美可爱女声", "aliases": ["mitang", "蜜糖", "default", "默认"]},
    "XiaoMi": {"name": "茉莉", "gender": "female", "description": "温柔知性女声", "aliases": ["moli", "茉莉"]},
    "XiaoMi_M88": {"name": "青葱", "gender": "male", "description": "阳光活力男声", "aliases": ["qingcong", "青葱", "男声"]},
    "XiaoMi_xinran": {"name": "泡芙", "gender": "child", "description": "奶萌乖巧童声", "aliases": ["paofu", "泡芙", "童声"]},
}

_ALIASES: dict[str, str] = {}
for _tone_id, _info in VOICES.items():
    _ALIASES[_tone_id.lower()] = _tone_id
    for _alias in _info["aliases"]:
        _ALIASES[_alias.lower()] = _tone_id


def resolve_voice(value: str | None) -> str | None:
    """Resolve tone_id, Chinese name, pinyin alias, or default to a canonical tone_id."""
    if value is None or not str(value).strip():
        return None
    key = str(value).strip()
    return _ALIASES.get(key.lower(), key)


def list_voices() -> list[dict]:
    return [{"id": tone_id, "name": info["name"], "gender": info["gender"], "description": info["description"]} for tone_id, info in VOICES.items()]
