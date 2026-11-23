"""Myna Wire Protocol v1 codec & helpers (matches canonical/myna server contract)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "1"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({PROTOCOL_VERSION})

PHASE_PREPARING = "preparing"
PHASE_READY = "ready"
PHASE_TRANSCRIBING = "transcribing"

DISPOSITION_COMMITTED = "committed"
DISPOSITION_UNSTABLE = "unstable"

TERMINAL_EVENTS = ("transcription.done", "transcription.error")


@dataclass(frozen=True)
class AudioFormat:
    sample_rate_hz: int = 16_000
    channels: int = 1
    sample_width_bytes: int = 2

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.sample_width_bytes

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate_hz * self.frame_bytes


@dataclass(frozen=True)
class SessionConfig:
    audio_format: AudioFormat = field(default_factory=AudioFormat)
    language: str | None = None
    output_language: str | None = None
    prompt: str | None = None
    timestamp_granularity: str | None = None
    keywords: tuple[str, ...] = ()


def new_event_id() -> str:
    return f"event_{uuid.uuid4().hex[:12]}"


def make_session_created(
    *,
    model: str = "myna-companion",
    streaming: bool | None = True,
    keywords_supported: bool = True,
    sample_rate_hz: int = 24_000,
) -> dict[str, Any]:
    transcription: dict[str, Any] = {"model": model}
    if keywords_supported:
        transcription["keywords"] = []
    session: dict[str, Any] = {
        "type": "transcription",
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": sample_rate_hz},
                "transcription": transcription,
            }
        },
    }
    if streaming is not None:
        session["streaming"] = streaming
    return {
        "type": "session.created",
        "event_id": new_event_id(),
        "protocol_version": PROTOCOL_VERSION,
        "session": session,
    }


def make_capabilities_frame(
    *,
    models: tuple[str, ...] = ("myna-companion",),
    languages: tuple[str, ...] = ("*",),
    punctuation: bool = True,
    translation: bool = False,
    streaming: bool | None = True,
    runtime: dict[str, str] | None = None,
    keywords: bool = True,
) -> dict[str, Any]:
    return {
        "type": "capabilities",
        "data": {
            "models": list(models),
            "languages": list(languages),
            "input_formats": [
                {"sample_rate_hz": 16_000, "channels": 1, "sample_width_bytes": 2}
            ],
            "punctuation": punctuation,
            "translation": translation,
            "streaming": streaming,
            "runtime": runtime or {"engine": "myna-companion"},
            "keywords": keywords,
        },
    }


def make_progress(
    phase: str = PHASE_TRANSCRIBING,
    *,
    snippet: str | None = None,
    warning: str | None = None,
    warning_code: str | None = None,
) -> dict[str, Any]:
    return {
        "event": "transcription.progress",
        "data": {
            "snippet": snippet,
            "phase": phase,
            "warning": warning,
            "warning_code": warning_code,
        },
    }


def make_final(
    text: str,
    *,
    disposition: str = DISPOSITION_COMMITTED,
    segment_index: int | None = None,
    segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "event": "transcription.final",
        "data": {
            "text": text,
            "segments": segments or [],
            "disposition": disposition,
            "segment_index": segment_index,
        },
    }


def make_done(text: str, *, segments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "event": "transcription.done",
        "data": {
            "text": text,
            "segments": segments or [],
        },
    }


def make_error(code: str, message: str) -> dict[str, Any]:
    return {
        "event": "transcription.error",
        "data": {
            "code": code,
            "message": message,
        },
    }


def parse_client_opening(raw: str | bytes) -> tuple[str, dict[str, Any] | None]:
    """Classify client opening frame as capabilities.query, session.start, session.update, or unknown."""
    if isinstance(raw, bytes):
        return ("unknown", None)
    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        return ("unknown", None)
    if not isinstance(msg, dict):
        return ("unknown", None)
    mtype = msg.get("type")
    if mtype in ("capabilities.query", "session.start", "session.update"):
        return (str(mtype), msg)
    return ("unknown", msg)


def session_config_from_start(msg: dict[str, Any]) -> tuple[SessionConfig, str | None]:
    raw_cfg = msg.get("config") or {}
    fmt_raw = raw_cfg.get("audio_format") or {}
    fmt = AudioFormat(
        sample_rate_hz=int(fmt_raw.get("sample_rate_hz", 16_000)),
        channels=int(fmt_raw.get("channels", 1)),
        sample_width_bytes=int(fmt_raw.get("sample_width_bytes", 2)),
    )
    kws = tuple(str(k).strip() for k in (raw_cfg.get("keywords") or ()) if str(k).strip())
    cfg = SessionConfig(
        audio_format=fmt,
        language=raw_cfg.get("language"),
        output_language=raw_cfg.get("output_language"),
        prompt=raw_cfg.get("prompt"),
        timestamp_granularity=raw_cfg.get("timestamp_granularity"),
        keywords=kws,
    )
    ver = msg.get("protocol_version")
    return cfg, (str(ver) if ver is not None else None)
