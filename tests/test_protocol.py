"""Tests for Myna Wire Protocol v1 codec & parser."""

import json

from myna_companion.protocol import (
    CONVERSATION_ITEM_CREATED,
    INPUT_AUDIO_COMMITTED,
    PROTOCOL_VERSION,
    SESSION_UPDATE,
    STATUS_EVENT,
    TRANSCRIPTION_COMPLETED,
    TRANSCRIPTION_DELTA,
    Ie115Encoder,
    decode_ie115_audio_append,
    make_capabilities_frame,
    make_done,
    make_error,
    make_final,
    make_progress,
    make_session_created,
    make_session_updated,
    parse_client_opening,
    session_config_from_ie115,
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


def test_ie115_codec_and_encoder():
    import base64

    update_msg = {
        "type": SESSION_UPDATE,
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 16000},
                    "transcription": {
                        "language": "de",
                        "keywords": ["Myna", "Parakeet"],
                    },
                }
            },
        },
    }
    kind, parsed = parse_client_opening(json.dumps(update_msg))
    assert kind == SESSION_UPDATE
    assert parsed is not None
    cfg, req_model = session_config_from_ie115(parsed)
    assert req_model is None
    assert cfg.audio_format.sample_rate_hz == 16000
    assert cfg.language == "de"
    assert cfg.keywords == ("Myna", "Parakeet")

    updated = make_session_updated(cfg, model="gemini-3.5-transcribe-live", streaming=True)
    assert updated["type"] == "session.updated"
    assert updated["session"]["streaming"] is True

    raw_pcm = b"\x01\x02\x03\x04"
    assert decode_ie115_audio_append({"audio": base64.b64encode(raw_pcm).decode()}) == raw_pcm

    enc = Ie115Encoder()
    enc.begin_utterance()
    st_frames = enc.encode_event(make_progress("ready"))
    assert st_frames == [{"type": STATUS_EVENT, "state": "ready", "event_id": st_frames[0]["event_id"]}]

    # Pre-commit delta mints item and emits conversation.item.created before delta
    delta_frames = enc.encode_event(make_final("Hallo", disposition="committed", segment_index=0))
    assert len(delta_frames) == 2
    assert delta_frames[0]["type"] == CONVERSATION_ITEM_CREATED
    assert delta_frames[1]["type"] == TRANSCRIPTION_DELTA
    assert delta_frames[1]["delta"] == "Hallo"
    assert delta_frames[1]["disposition"] == "committed"
    assert delta_frames[1]["segment_index"] == 0
    item_id = delta_frames[1]["item_id"]

    # Commit after pre-commit delta only emits input_audio_buffer.committed (no duplicate item.created)
    c_frames = enc.commit_frames()
    assert len(c_frames) == 1
    assert c_frames[0]["type"] == INPUT_AUDIO_COMMITTED
    assert c_frames[0]["item_id"] == item_id

    done_frames = enc.encode_event(make_done("Hallo"), audio_seconds=1.25)
    assert len(done_frames) == 1
    assert done_frames[0]["type"] == TRANSCRIPTION_COMPLETED
    assert done_frames[0]["transcript"] == "Hallo"
    assert done_frames[0]["item_id"] == item_id
    assert done_frames[0]["usage"] == {"type": "duration", "seconds": 1.25}
