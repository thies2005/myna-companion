"""Myna Wire Protocol v1 & IE115 (OpenAI-Realtime) codec matching canonical/myna."""

from __future__ import annotations

import base64
import json
import uuid
from collections import deque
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

# IE115 (OpenAI-Realtime) dialect frame constants
IE115_PCM_RATE = 24_000
STATUS_EVENT = "status"
SESSION_UPDATE = "session.update"
SESSION_CREATED = "session.created"
SESSION_UPDATED = "session.updated"
INPUT_AUDIO_APPEND = "input_audio_buffer.append"
INPUT_AUDIO_COMMIT = "input_audio_buffer.commit"
INPUT_AUDIO_COMMITTED = "input_audio_buffer.committed"
CONVERSATION_ITEM_CREATED = "conversation.item.created"
TRANSCRIPTION_DELTA = "conversation.item.input_audio_transcription.delta"
TRANSCRIPTION_COMPLETED = "conversation.item.input_audio_transcription.completed"
ERROR_EVENT = "error"

_PHASE_TO_STATE = {
    PHASE_PREPARING: "loading",
    PHASE_READY: "ready",
    PHASE_TRANSCRIBING: "transcribing",
}

_ERROR_TO_IE115 = {
    "unsupported_audio_format": ("invalid_request_error", "invalid_parameter"),
    "unsupported_protocol_version": ("invalid_request_error", "invalid_parameter"),
    "language_not_supported": ("invalid_request_error", "invalid_parameter"),
    "model_not_available": ("invalid_request_error", "invalid_parameter"),
    "invalid_parameter": ("invalid_request_error", "invalid_parameter"),
    "unknown_parameter": ("invalid_request_error", "unknown_parameter"),
    "inference_failed": ("server_error", "server_error"),
    "adapter_crash": ("server_error", "server_error"),
    "internal": ("server_error", "server_error"),
}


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


def session_config_to_ie115(
    config: SessionConfig,
    *,
    model: str | None = None,
    streaming: bool | None = None,
    keywords_supported: bool = True,
) -> dict[str, Any]:
    transcription: dict[str, Any] = {}
    if model is not None:
        transcription["model"] = model
    if config.language is not None:
        transcription["language"] = config.language
    if config.prompt is not None:
        transcription["prompt"] = config.prompt
    if config.timestamp_granularity is not None:
        transcription["timestamp_granularity"] = config.timestamp_granularity
    if config.keywords or keywords_supported:
        transcription["keywords"] = list(config.keywords)

    session: dict[str, Any] = {
        "type": "transcription",
        "audio": {
            "input": {
                "format": {
                    "type": "audio/pcm",
                    "rate": config.audio_format.sample_rate_hz,
                },
                "transcription": transcription,
            }
        },
    }
    if streaming is not None:
        session["streaming"] = streaming
    return session


def make_session_created(
    *,
    model: str = "myna-companion",
    streaming: bool | None = True,
    keywords_supported: bool = True,
    sample_rate_hz: int = IE115_PCM_RATE,
) -> dict[str, Any]:
    defaults = SessionConfig(audio_format=AudioFormat(sample_rate_hz=sample_rate_hz))
    return {
        "type": SESSION_CREATED,
        "event_id": new_event_id(),
        "protocol_version": PROTOCOL_VERSION,
        "session": session_config_to_ie115(
            defaults,
            model=model,
            streaming=streaming,
            keywords_supported=keywords_supported,
        ),
    }


def make_session_updated(
    config: SessionConfig,
    *,
    model: str | None = None,
    streaming: bool | None = None,
    keywords_supported: bool = True,
) -> dict[str, Any]:
    return {
        "type": SESSION_UPDATED,
        "event_id": new_event_id(),
        "session": session_config_to_ie115(
            config,
            model=model,
            streaming=streaming,
            keywords_supported=keywords_supported,
        ),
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
    if mtype in ("capabilities.query", "session.start", SESSION_UPDATE):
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


def session_config_from_ie115(msg: dict[str, Any]) -> tuple[SessionConfig, str | None]:
    session = msg.get("session") or {}
    audio_input = ((session.get("audio") or {}).get("input")) or {}
    fmt = audio_input.get("format") or {}
    transcription = audio_input.get("transcription") or {}
    rate = int(fmt.get("rate", IE115_PCM_RATE))
    kws = tuple(str(k).strip() for k in (transcription.get("keywords") or ()) if str(k).strip())
    cfg = SessionConfig(
        audio_format=AudioFormat(sample_rate_hz=rate),
        language=transcription.get("language"),
        prompt=transcription.get("prompt") or session.get("prompt"),
        timestamp_granularity=transcription.get("timestamp_granularity"),
        keywords=kws,
    )
    req_model = transcription.get("model")
    return cfg, (str(req_model) if req_model is not None else None)


def decode_ie115_audio_append(msg: dict[str, Any]) -> bytes:
    return base64.b64decode(msg.get("audio") or "")


@dataclass(frozen=True)
class _Ie115Item:
    id: str
    previous: str | None


def _item_created_frame(item: _Ie115Item) -> dict[str, Any]:
    return {
        "type": CONVERSATION_ITEM_CREATED,
        "event_id": new_event_id(),
        "previous_item_id": item.previous,
        "item": {
            "id": item.id,
            "object": "realtime.item",
            "type": "message",
            "status": "in_progress",
            "role": "user",
            "content": [{"type": "input_audio"}],
        },
    }


class Ie115Encoder:
    """Translates internal ``transcription.*`` wire dicts into IE115 server frames."""

    def __init__(self) -> None:
        self._queued: deque[_Ie115Item] = deque()
        self._current: _Ie115Item | None = None
        self._uncommitted: _Ie115Item | None = None
        self._last_id: str | None = None
        self._announcements: list[dict[str, Any]] = []

    def _mint(self) -> _Ie115Item:
        item = _Ie115Item(f"item_{uuid.uuid4().hex[:12]}", self._last_id)
        self._last_id = item.id
        self._announcements.append(_item_created_frame(item))
        return item

    def _announced(self) -> list[dict[str, Any]]:
        pending, self._announcements = self._announcements, []
        return pending

    def _item_id(self) -> str:
        if self._current is None:
            if self._queued:
                self._current = self._queued.popleft()
            else:
                self._current = self._uncommitted = self._mint()
        return self._current.id

    def begin_utterance(self) -> None:
        if self._current is None and self._queued:
            self._queued.popleft()
        self._current = None

    def commit_frames(self) -> list[dict[str, Any]]:
        item = self._uncommitted
        if item is None:
            item = self._mint()
            self._queued.append(item)
        self._uncommitted = None
        ack = {
            "type": INPUT_AUDIO_COMMITTED,
            "event_id": new_event_id(),
            "item_id": item.id,
            "previous_item_id": item.previous,
        }
        return [ack, *self._announced()]

    def encode_event(
        self,
        event_frame: dict[str, Any],
        *,
        audio_seconds: float = 0.0,
    ) -> list[dict[str, Any]]:
        ev = event_frame.get("event")
        data = event_frame.get("data") or {}

        if ev == "transcription.progress":
            frame: dict[str, Any] = {
                "type": STATUS_EVENT,
                "state": _PHASE_TO_STATE.get(str(data.get("phase") or ""), "transcribing"),
            }
            if data.get("snippet"):
                frame["snippet"] = data["snippet"]
            if data.get("warning"):
                frame["warning"] = data["warning"]
            if data.get("warning_code"):
                frame["warning_code"] = data["warning_code"]
        elif ev == "transcription.final":
            disp = str(data.get("disposition") or DISPOSITION_COMMITTED)
            frame = {
                "type": TRANSCRIPTION_DELTA,
                "item_id": self._item_id(),
                "content_index": 0,
                "delta": str(data.get("text") or ""),
                "disposition": disp,
            }
            if disp == DISPOSITION_COMMITTED and data.get("segment_index") is not None:
                frame["segment_index"] = int(data["segment_index"])
            if data.get("segments"):
                frame["segments"] = data["segments"]
        elif ev == "transcription.done":
            frame = {
                "type": TRANSCRIPTION_COMPLETED,
                "item_id": self._item_id(),
                "content_index": 0,
                "transcript": str(data.get("text") or ""),
                "usage": {"type": "duration", "seconds": audio_seconds},
            }
            if data.get("segments"):
                frame["segments"] = data["segments"]
        elif ev == "transcription.error":
            code = str(data.get("code") or "internal")
            etype, ecode = _ERROR_TO_IE115.get(code, ("server_error", "server_error"))
            frame = {
                "type": ERROR_EVENT,
                "error": {
                    "type": etype,
                    "code": ecode,
                    "message": str(data.get("message") or ""),
                },
            }
        else:
            return []

        frame["event_id"] = new_event_id()
        return [*self._announced(), frame]
