"""Myna Wire Protocol v1 & IE115 (OpenAI-Realtime) codec matching canonical/myna."""

from __future__ import annotations

import base64
import binascii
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

_MIN_SAMPLE_RATE_HZ = 8_000
_MAX_SAMPLE_RATE_HZ = 192_000
_VALID_CHANNELS = frozenset({1, 2})
_VALID_SAMPLE_WIDTHS = frozenset({1, 2, 4})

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


def _require_dict(val: Any, name: str) -> dict[str, Any]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"{name} must be a JSON object")
    return val


def _parse_int_field(val: Any, name: str, *, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(val)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _parse_keywords(val: Any) -> tuple[str, ...]:
    if val is None:
        return ()
    if not isinstance(val, (list, tuple)):
        raise ValueError("keywords must be a list of strings")
    return tuple(str(k).strip() for k in val if str(k).strip())


def _validate_audio_format(sample_rate_hz: int, channels: int, sample_width_bytes: int) -> AudioFormat:
    if not (_MIN_SAMPLE_RATE_HZ <= sample_rate_hz <= _MAX_SAMPLE_RATE_HZ):
        raise ValueError(
            f"sample_rate_hz must be between {_MIN_SAMPLE_RATE_HZ} and {_MAX_SAMPLE_RATE_HZ}"
        )
    if channels not in _VALID_CHANNELS:
        raise ValueError(f"channels must be one of {sorted(_VALID_CHANNELS)}")
    if sample_width_bytes not in _VALID_SAMPLE_WIDTHS:
        raise ValueError(f"sample_width_bytes must be one of {sorted(_VALID_SAMPLE_WIDTHS)}")
    return AudioFormat(
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        sample_width_bytes=sample_width_bytes,
    )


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
    if config.output_language is not None:
        transcription["output_language"] = config.output_language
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
    raw_cfg = _require_dict(msg.get("config"), "config")
    fmt_raw = _require_dict(raw_cfg.get("audio_format"), "audio_format")
    fmt = _validate_audio_format(
        sample_rate_hz=_parse_int_field(fmt_raw.get("sample_rate_hz"), "sample_rate_hz", default=16_000),
        channels=_parse_int_field(fmt_raw.get("channels"), "channels", default=1),
        sample_width_bytes=_parse_int_field(
            fmt_raw.get("sample_width_bytes"), "sample_width_bytes", default=2
        ),
    )
    kws = _parse_keywords(raw_cfg.get("keywords"))
    cfg = SessionConfig(
        audio_format=fmt,
        language=raw_cfg.get("language") if isinstance(raw_cfg.get("language"), str) else None,
        output_language=(
            raw_cfg.get("output_language")
            if isinstance(raw_cfg.get("output_language"), str)
            else None
        ),
        prompt=raw_cfg.get("prompt") if isinstance(raw_cfg.get("prompt"), str) else None,
        timestamp_granularity=(
            raw_cfg.get("timestamp_granularity")
            if isinstance(raw_cfg.get("timestamp_granularity"), str)
            else None
        ),
        keywords=kws,
    )
    ver = msg.get("protocol_version")
    return cfg, (str(ver) if ver is not None else None)


def session_config_from_ie115(
    msg: dict[str, Any], *, base: SessionConfig | None = None
) -> tuple[SessionConfig, str | None]:
    session = _require_dict(msg.get("session"), "session")
    audio = _require_dict(session.get("audio"), "session.audio")
    audio_input = _require_dict(audio.get("input"), "session.audio.input")
    fmt_raw = _require_dict(audio_input.get("format"), "session.audio.input.format")
    transcription = _require_dict(
        audio_input.get("transcription"), "session.audio.input.transcription"
    )
    default_rate = base.audio_format.sample_rate_hz if base is not None else IE115_PCM_RATE
    rate = _parse_int_field(fmt_raw.get("rate"), "rate", default=default_rate)
    fmt = _validate_audio_format(sample_rate_hz=rate, channels=1, sample_width_bytes=2)

    if "keywords" in transcription:
        kws = _parse_keywords(transcription.get("keywords"))
    else:
        kws = base.keywords if base is not None else ()

    if "language" in transcription:
        language = (
            transcription.get("language")
            if isinstance(transcription.get("language"), str)
            else None
        )
    else:
        language = base.language if base is not None else None

    if "output_language" in transcription:
        output_language = (
            transcription.get("output_language")
            if isinstance(transcription.get("output_language"), str)
            else None
        )
    else:
        output_language = base.output_language if base is not None else None

    if "prompt" in transcription or "prompt" in session:
        prompt_val = transcription.get("prompt") if "prompt" in transcription else session.get("prompt")
        prompt = prompt_val if isinstance(prompt_val, str) else None
    else:
        prompt = base.prompt if base is not None else None

    if "timestamp_granularity" in transcription:
        ts_gran = (
            transcription.get("timestamp_granularity")
            if isinstance(transcription.get("timestamp_granularity"), str)
            else None
        )
    else:
        ts_gran = base.timestamp_granularity if base is not None else None

    cfg = SessionConfig(
        audio_format=fmt,
        language=language,
        output_language=output_language,
        prompt=prompt,
        timestamp_granularity=ts_gran,
        keywords=kws,
    )
    req_model = transcription.get("model")
    return cfg, (str(req_model) if req_model is not None else None)


def decode_ie115_audio_append(msg: dict[str, Any]) -> bytes:
    raw_audio = msg.get("audio")
    if raw_audio is None or raw_audio == "":
        return b""
    if not isinstance(raw_audio, str):
        raise ValueError("audio field must be a base64-encoded string")
    try:
        return base64.b64decode(raw_audio, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 audio payload") from exc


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
        """Prepare encoder for a new utterance without discarding already-committed queued items."""
        self._current = None

    def end_utterance(self) -> None:
        """Finalize the current utterance, discarding an unused queued item if no event bound it."""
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
