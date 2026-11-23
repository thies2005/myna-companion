"""Read-only reader for Canonical Myna's user settings and custom vocabulary."""

from __future__ import annotations

import configparser
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from myna_companion.paths import MYNA_KEYFILE_PATH

MYNA_GROUP = "com/canonical/myna/dictation"


@dataclass(frozen=True)
class MynaUserSettings:
    vocabulary: tuple[str, ...] = ()
    language: str = ""
    streaming_mode: str = "streaming"
    hud_style: str = "bar"
    silence_timeout: int = 30


def _parse_gvariant_str(raw: str) -> str:
    try:
        v = GLib.Variant.parse(None, raw, None, None)
        if v is not None:
            return str(v.unpack())
    except Exception:
        pass
    return raw.strip().strip("'\"")


def _parse_gvariant_strv(raw: str) -> tuple[str, ...]:
    raw = raw.strip()
    if not raw or raw in ("[]", "@as []"):
        return ()
    try:
        v = GLib.Variant.parse(None, raw, None, None)
        if v is not None:
            unpacked = v.unpack()
            if isinstance(unpacked, (list, tuple)):
                return tuple(str(x).strip() for x in unpacked if str(x).strip())
    except Exception:
        pass
    return ()


def read_myna_settings(path: Path = MYNA_KEYFILE_PATH) -> MynaUserSettings:
    if not path.exists():
        return MynaUserSettings()
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except Exception:
        return MynaUserSettings()
    if not parser.has_section(MYNA_GROUP):
        return MynaUserSettings()
    sec = parser[MYNA_GROUP]
    vocab = _parse_gvariant_strv(sec.get("vocabulary", ""))
    language = _parse_gvariant_str(sec.get("language", ""))
    streaming_mode = _parse_gvariant_str(sec.get("streaming-mode", "'streaming'"))
    hud_style = _parse_gvariant_str(sec.get("hud-style", "'bar'"))
    try:
        silence_timeout = int(sec.get("silence-timeout", "30"))
    except ValueError:
        silence_timeout = 30
    return MynaUserSettings(
        vocabulary=vocab,
        language=language,
        streaming_mode=streaming_mode,
        hud_style=hud_style,
        silence_timeout=silence_timeout,
    )
