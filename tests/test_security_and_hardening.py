"""Security, hardening, and regression tests for audit fixes."""

from __future__ import annotations

import json
import socket
import stat
import threading
from pathlib import Path
from typing import Any

import pytest

from myna_companion.config import CompanionConfig, RewriteProfile, load_config, save_config
from myna_companion.history import HistoryStore
from myna_companion.injector import grapheme_count
from myna_companion.protocol import (
    Ie115Encoder,
    decode_ie115_audio_append,
    session_config_from_ie115,
    session_config_from_start,
)
from myna_companion.proxy import ReplayableAudioStream
from myna_companion.security_utils import (
    ensure_private_dir,
    sanitize_error,
    validate_openai_base_url,
)
from myna_companion.system_integration import _quote_desktop_exec, _quote_systemd_exec
from myna_companion.trigger import call_daemon


def test_sanitize_error_redacts_secrets_and_newlines() -> None:
    raw = (
        "HTTP 401 failed with key=AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456\n"
        "Authorization: Bearer sk-proj-1234567890abcdefghijklmnop\r\n"
        "next line"
    )
    cleaned = sanitize_error(raw)
    assert "AIzaSy" not in cleaned
    assert "sk-proj-" not in cleaned
    assert "\n" not in cleaned
    assert "\r" not in cleaned
    assert "[REDACTED]" in cleaned


def test_validate_openai_base_url_policy() -> None:
    assert validate_openai_base_url("https://api.openai.com/v1") == (True, "https://api.openai.com/v1")
    assert validate_openai_base_url("http://127.0.0.1:11434/v1") == (True, "http://127.0.0.1:11434/v1")
    assert validate_openai_base_url("http://localhost:8000/v1") == (True, "http://localhost:8000/v1")
    assert validate_openai_base_url("http://[::1]:11434/v1") == (True, "http://[::1]:11434/v1")

    for bad in (
        "",
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "http://example.com/v1",
        "http://169.254.169.254/latest/meta-data",
        "https://user:pass@api.openai.com/v1",
        "https://api.openai.com/v1\nX-Injected: 1",
        "https://[::1/v1",
        "https://api.openai.com:99999/v1",
        "https://api.openai.com/v1?key=secret",
        "https://api.openai.com/v1#frag",
    ):
        ok, _err = validate_openai_base_url(bad)
        assert ok is False, f"Expected rejection for {bad!r}"


def test_ensure_private_dir_permissions(tmp_path: Path) -> None:
    target = tmp_path / "private_dir"
    ensure_private_dir(target)
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o700


def test_config_corrupt_toml_and_multiline_escaping(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.toml"
    corrupt.write_text("not = [valid toml", encoding="utf-8")
    cfg = load_config(corrupt)
    assert isinstance(cfg, CompanionConfig)
    assert cfg.rewrite.mode == "double_tap"

    # Multiline prompt containing triple quotes, trailing quote, and CRLF
    tricky = 'Line 1\r\nUse """carefully""" and end with "'
    cfg.profiles.append(
        RewriteProfile(
            id="tricky",
            name='Quote "Name"',
            description="desc",
            system_prompt=tricky,
            builtin=False,
        )
    )
    out = tmp_path / "config.toml"
    save_config(cfg, out)
    reloaded = load_config(out)
    match = [p for p in reloaded.profiles if p.id == "tricky"]
    assert len(match) == 1
    assert '"""' in match[0].system_prompt
    assert match[0].system_prompt.endswith('"')

    # Unsafe URL in TOML is preserved (fail-closed) rather than silently redirected to OpenAI
    bad_toml = tmp_path / "bad_url.toml"
    bad_toml.write_text(
        '[llm]\nprovider = "openai_compat"\nopenai_base_url = "http://169.254.169.254/v1"\n',
        encoding="utf-8",
    )
    loaded_bad = load_config(bad_toml)
    assert loaded_bad.llm.openai_base_url == "http://169.254.169.254/v1"
    ok_url, _ = validate_openai_base_url(loaded_bad.llm.openai_base_url)
    assert ok_url is False


def test_history_permissions_like_escaping_and_count(tmp_path: Path) -> None:
    db_path = tmp_path / "sub" / "history.db"
    store = HistoryStore(db_path=db_path, max_entries=50)
    assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    store.add_entry(stt_engine="local", raw_text="100% accuracy achieved", mode="double_tap")
    store.add_entry(stt_engine="local", raw_text="foo_bar identifier", mode="double_tap")
    store.add_entry(stt_engine="local", raw_text="1000 apples", mode="double_tap")
    store.add_entry(stt_engine="local", raw_text="fooxbar identifier", mode="double_tap")

    assert store.count_entries() == 4
    pct_matches = store.list_entries(query="100%")
    assert len(pct_matches) == 1
    assert pct_matches[0].raw_text == "100% accuracy achieved"
    assert store.count_entries(query="100%") == 1

    under_matches = store.list_entries(query="foo_bar")
    assert len(under_matches) == 1
    assert under_matches[0].raw_text == "foo_bar identifier"


def test_protocol_validation_and_ie115_pipelining() -> None:
    with pytest.raises(ValueError):
        session_config_from_start(
            {"config": {"audio_format": {"sample_rate_hz": 9999999, "channels": 99}}}
        )
    cfg, _sid = session_config_from_start(
        {
            "config": {
                "audio_format": {"sample_rate_hz": 16000, "channels": 1},
                "language": "en",
                "output_language": "de",
            }
        }
    )
    assert cfg.audio_format.sample_rate_hz == 16000
    assert cfg.audio_format.channels == 1
    assert cfg.output_language == "de"

    ie_cfg, _ie_sid = session_config_from_ie115(
        {
            "session": {
                "audio": {
                    "input": {
                        "format": {"rate": 16000},
                        "transcription": {"language": "de", "output_language": "en"},
                    }
                }
            }
        }
    )
    assert ie_cfg.audio_format.sample_rate_hz == 16000
    assert ie_cfg.language == "de"
    assert ie_cfg.output_language == "en"

    # Partial update preserves base fields
    ie_updated, _ = session_config_from_ie115(
        {"session": {"audio": {"input": {"transcription": {"keywords": ["Myna"]}}}}},
        base=ie_cfg,
    )
    assert ie_updated.language == "de"
    assert ie_updated.output_language == "en"
    assert ie_updated.keywords == ("Myna",)

    with pytest.raises(ValueError):
        decode_ie115_audio_append({"audio": 12345})
    with pytest.raises(ValueError):
        decode_ie115_audio_append({"audio": "!!!not-base64!!!"})

    enc = Ie115Encoder()
    enc.commit_frames()
    frames1 = enc.encode_event({"event": "transcription.done", "data": {"text": "first"}})
    enc.end_utterance()
    enc.commit_frames()
    frames2 = enc.encode_event({"event": "transcription.done", "data": {"text": "second"}})
    comp1 = [f for f in frames1 if f.get("type") == "conversation.item.input_audio_transcription.completed"]
    comp2 = [f for f in frames2 if f.get("type") == "conversation.item.input_audio_transcription.completed"]
    assert len(comp1) == 1 and len(comp2) == 1
    assert comp1[0]["item_id"] != comp2[0]["item_id"]


def test_grapheme_count_flags_and_skin_tones() -> None:
    assert grapheme_count("🇩🇪") == 1
    assert grapheme_count("🇺🇸🇩🇪") == 2
    assert grapheme_count("👍🏽") == 1
    assert grapheme_count("Hi 👋🏿!") == 5
    assert grapheme_count("a\r\nb") == 3


@pytest.mark.asyncio
async def test_replayable_audio_stream_caps_bytes() -> None:
    stream = ReplayableAudioStream(max_bytes=10, retain_history=True)
    await stream.push(b"12345")
    await stream.push(b"67890")
    await stream.push(b"abc")  # exceeds 10-byte cap
    await stream.finish()

    live = [c async for c in stream.chunks()]
    assert b"".join(live) == b"1234567890"
    assert stream.overflowed is True
    assert stream.total_bytes == 10
    replayed = [c async for c in stream.chunks()]
    assert b"".join(replayed) == b"1234567890"

    # Non-retaining mode does not retain history for replay
    stream2 = ReplayableAudioStream(max_bytes=100, retain_history=False)
    await stream2.push(b"hello")
    await stream2.finish()
    live2 = [c async for c in stream2.chunks()]
    assert b"".join(live2) == b"hello"
    replayed2 = [c async for c in stream2.chunks()]
    assert b"".join(replayed2) == b""

    # Non-retaining mode with enforce_total_cap still bounds cumulative audio (M2)
    stream3 = ReplayableAudioStream(max_bytes=10, retain_history=False, enforce_total_cap=True)
    assert await stream3.push(b"12345") is True
    # Drain first chunk so _buffered_bytes drops to 0
    it3 = stream3.chunks()
    assert await anext(it3) == b"12345"
    assert await stream3.push(b"67890") is True
    assert await stream3.push(b"X") is False
    assert stream3.overflowed is True


def test_call_daemon_size_cap_and_action_precedence(tmp_path: Path) -> None:
    sock_path = tmp_path / "ctl.sock"
    received: list[dict[str, Any]] = []

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(2)

    def serve() -> None:
        # 1. Normal call verifying action cannot be overwritten by payload
        conn, _ = srv.accept()
        with conn:
            data = conn.recv(4096)
            received.append(json.loads(data.decode("utf-8").strip()))
            conn.sendall(b'{"ok": true}\n')
        # 2. Oversized response exceeding 256 KiB cap
        conn2, _ = srv.accept()
        with conn2:
            conn2.recv(4096)
            conn2.sendall(b"x" * (300 * 1024))
        srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()

    resp = call_daemon(
        "status",
        payload={"action": "evil_override", "extra": 1},
        socket_path=sock_path,
        timeout_s=2.0,
    )
    assert resp == {"ok": True}
    assert received[0]["action"] == "status"
    assert received[0]["extra"] == 1

    oversized = call_daemon("status", socket_path=sock_path, timeout_s=2.0)
    assert oversized.get("ok") is False
    t.join(timeout=2.0)


def test_system_integration_quoting_helpers() -> None:
    assert _quote_systemd_exec(Path('/path/with "quotes" and space')) == '"/path/with \\"quotes\\" and space"'
    assert _quote_desktop_exec(Path("/path/with space/bin")) == '"/path/with space/bin"'
    assert _quote_desktop_exec(Path("/path/100%/bin")) == "/path/100%%/bin"
    assert _quote_desktop_exec(Path("/simple/bin")) == "/simple/bin"
    with pytest.raises(ValueError):
        _quote_desktop_exec(Path("/bad\npath/bin"))
    with pytest.raises(ValueError):
        _quote_systemd_exec(Path("/bad\npath/bin"))


@pytest.mark.asyncio
async def test_daemon_test_llm_uses_consistent_config_snapshot(monkeypatch) -> None:
    from myna_companion.daemon import CompanionDaemon
    from myna_companion.secrets import SERVICE_GOOGLE

    daemon = CompanionDaemon()
    daemon.cfg.llm.provider = "google"
    captured: list[tuple[str, str]] = []

    def slow_secret(svc: str) -> str:
        # Simulate reload_config() replacing self.cfg while keyring lookup is in flight
        new_cfg = CompanionConfig()
        new_cfg.llm.provider = "openai_compat"
        daemon.cfg = new_cfg
        return f"secret-for-{svc}"

    async def fake_test_conn(llm_cfg, api_key: str):
        captured.append((llm_cfg.provider, api_key))
        return True, "ok", 1

    monkeypatch.setattr("myna_companion.daemon.get_secret", slow_secret)
    monkeypatch.setattr(daemon.rewrite_engine, "test_connection", fake_test_conn)

    resp = await daemon.handle_rpc({"action": "test_llm"})
    assert resp["ok"] is True
    assert captured == [("google", f"secret-for-{SERVICE_GOOGLE}")]
