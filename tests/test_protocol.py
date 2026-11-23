"""Tests for Myna Wire Protocol v1 codec & parser."""

import json

from myna_companion.protocol import (
    PROTOCOL_VERSION,
    make_capabilities_frame,
    make_done,
    make_error,
    make_final,
    make_progress,
    make_session_created,
    parse_client_opening,
    session_config_from_start,
)


def test_session_created_and_capabilities_shape():
    greet = make_session_created(model="gemini-3.5-transcribe-live", streaming=True)
    assert greet["type"] == "session.created"
    assert greet["protocol_version"] == PROTOCOL_VERSION
    assert greet["session"]["streaming"] is True
    assert greet["session"]["audio"]["input"]["transcription"]["keywords"] == []

    caps = make_capabilities_frame(models=("parakeet",), streaming=False)
    assert caps["type"] == "capabilities"
    assert caps["data"]["models"] == ["parakeet"]
    assert caps["data"]["streaming"] is False
    assert caps["data"]["input_formats"][0]["sample_rate_hz"] == 16_000


def test_events_shape():
    prog = make_progress("preparing", snippet="loading")
    assert prog == {
        "event": "transcription.progress",
        "data": {
            "snippet": "loading",
            "phase": "preparing",
            "warning": None,
            "warning_code": None,
        },
    }
    fin = make_final("Hello world", segment_index=2)
    assert fin["event"] == "transcription.final"
    assert fin["data"]["disposition"] == "committed"
    assert fin["data"]["segment_index"] == 2

    done = make_done("Hello world")
    assert done == {"event": "transcription.done", "data": {"text": "Hello world", "segments": []}}

    err = make_error("internal", "boom")
    assert err == {"event": "transcription.error", "data": {"code": "internal", "message": "boom"}}


def test_parse_client_opening_and_session_start():
    kind, _ = parse_client_opening(json.dumps({"type": "capabilities.query"}))
    assert kind == "capabilities.query"

    kind2, msg = parse_client_opening(
        json.dumps(
            {
                "type": "session.start",
                "protocol_version": "1",
                "config": {
                    "audio_format": {"sample_rate_hz": 16000, "channels": 1, "sample_width_bytes": 2},
                    "language": "de",
                    "keywords": ["  Myna ", "", "Parakeet"],
                },
            }
        )
    )
    assert kind2 == "session.start"
    assert msg is not None
    cfg, ver = session_config_from_start(msg)
    assert ver == "1"
    assert cfg.language == "de"
    assert cfg.keywords == ("Myna", "Parakeet")
    assert cfg.audio_format.frame_bytes == 2

    assert parse_client_opening(b"\x00\x01")[0] == "unknown"
    assert parse_client_opening("not-json")[0] == "unknown"
