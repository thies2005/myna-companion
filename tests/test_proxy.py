"""End-to-end async Unix-socket tests for MynaBackendProxy."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import tempfile
from pathlib import Path

import pytest
from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve

from myna_companion.config import STT_BATCH_MODEL, STT_LIVE_MODEL, CompanionConfig, stt_engine_label
from myna_companion.history import HistoryStore
from myna_companion.llm_rewrite import RewriteResult
from myna_companion.protocol import (
    DISPOSITION_COMMITTED,
    DISPOSITION_UNSTABLE,
    make_capabilities_frame,
    make_done,
    make_final,
    make_progress,
    make_session_created,
)
from myna_companion.proxy import MynaBackendProxy


class _FakeRewriteEngine:
    def __init__(self, output: str = "Polished output.") -> None:
        self.output = output
        self.calls: list[str] = []

    async def rewrite(self, text: str, **kwargs) -> RewriteResult:
        self.calls.append(text)
        return RewriteResult(
            text=self.output,
            latency_ms=42,
            provider="google",
            model="gemini-2.5-flash",
        )


@contextlib.asynccontextmanager
async def _mock_local_parakeet(sock_path: Path, seen_pcm: bytearray):
    async def handler(ws):
        await ws.send(json.dumps(make_session_created(model="parakeet-mock", streaming=True)))
        raw = await ws.recv()
        msg = json.loads(raw)
        if msg.get("type") == "capabilities.query":
            await ws.send(
                json.dumps(
                    make_capabilities_frame(models=("parakeet-mock",), streaming=True)
                )
            )
            await ws.close()
            return

        assert msg.get("type") == "session.start"
        await ws.send(json.dumps(make_progress("ready")))
        async for frame in ws:
            if isinstance(frame, bytes):
                seen_pcm.extend(frame)
            elif json.loads(frame).get("type") == "session.finish":
                break
        await ws.send(json.dumps(make_final("uh hello parakeet", segment_index=0)))
        await ws.send(json.dumps(make_done("uh hello parakeet")))
        await ws.close()

    async with unix_serve(handler, path=str(sock_path), ping_interval=None):
        yield


async def _drive_client(proxy_sock: Path, pcm_chunks: list[bytes]) -> list[dict]:
    ws = await unix_connect(str(proxy_sock), ping_interval=None)
    events = []
    try:
        greeting = json.loads(await ws.recv())
        assert greeting["type"] == "session.created"
        await ws.send(
            json.dumps(
                {
                    "type": "session.start",
                    "protocol_version": "1",
                    "config": {
                        "audio_format": {
                            "sample_rate_hz": 16000,
                            "channels": 1,
                            "sample_width_bytes": 2,
                        },
                    },
                }
            )
        )
        for chunk in pcm_chunks:
            await ws.send(chunk)
        await ws.send(json.dumps({"type": "session.finish"}))

        async for frame in ws:
            if isinstance(frame, bytes):
                continue
            msg = json.loads(frame)
            if "event" in msg:
                events.append(msg)
                if msg["event"] in ("transcription.done", "transcription.error"):
                    break
    finally:
        await ws.close()
    return events


async def test_proxy_passthrough_double_tap_mode(tmp_path: Path):
    seen_pcm = bytearray()

    cfg = CompanionConfig()
    cfg.stt.online_enabled = False
    cfg.rewrite.mode = "double_tap"

    history = HistoryStore(tmp_path / "history.db")
    captured = []
    proxy = None
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            local_socket_override=upstream_sock,
            on_utterance=lambda e, txt: captured.append((e.id, txt)),
            secret_lookup=lambda _s: "",
        )

        async with _mock_local_parakeet(upstream_sock, seen_pcm):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                events = await _drive_client(proxy_sock, [b"\x01\x02" * 100, b"\x03\x04" * 100])

    assert bytes(seen_pcm) == b"\x01\x02" * 100 + b"\x03\x04" * 100
    finals = [e["data"]["text"] for e in events if e["event"] == "transcription.final"]
    dones = [e["data"]["text"] for e in events if e["event"] == "transcription.done"]
    assert finals == ["uh hello parakeet"]
    assert dones == ["uh hello parakeet"]
    assert len(captured) == 1
    assert captured[0][1] == "uh hello parakeet"
    assert history.get_latest().raw_text == "uh hello parakeet"


async def test_proxy_auto_rewrite_mode(tmp_path: Path):
    seen_pcm = bytearray()

    cfg = CompanionConfig()
    cfg.stt.online_enabled = False
    cfg.rewrite.mode = "auto"

    history = HistoryStore(tmp_path / "history.db")
    fake_llm = _FakeRewriteEngine("Hello Parakeet.")
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            rewrite_engine=fake_llm,  # type: ignore[arg-type]
            local_socket_override=upstream_sock,
            secret_lookup=lambda _s: "fake-key",
        )

        async with _mock_local_parakeet(upstream_sock, seen_pcm):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                # Also verify capabilities reports streaming=False in auto mode
                cws = await unix_connect(str(proxy_sock), ping_interval=None)
                _greet = await cws.recv()
                await cws.send(json.dumps({"type": "capabilities.query"}))
                caps = json.loads(await cws.recv())
                await cws.close()
                assert caps["data"]["streaming"] is False

                events = await _drive_client(proxy_sock, [b"\x10\x20" * 50])

    assert fake_llm.calls == ["uh hello parakeet"]
    finals = [e["data"]["text"] for e in events if e["event"] == "transcription.final"]
    dones = [e["data"]["text"] for e in events if e["event"] == "transcription.done"]
    assert finals == ["Hello Parakeet."]
    assert dones == ["Hello Parakeet."]
    latest = history.get_latest()
    assert latest is not None
    assert latest.raw_text == "uh hello parakeet"
    assert latest.rewritten_text == "Hello Parakeet."
    assert latest.mode == "auto"


async def test_proxy_online_stt_failover_replays_all_pcm(tmp_path: Path, monkeypatch):
    seen_pcm = bytearray()

    cfg = CompanionConfig()
    cfg.stt.online_enabled = True
    cfg.stt.fallback_to_local = True
    cfg.stt.notify_on_fallback = True
    cfg.rewrite.mode = "double_tap"

    class _FailingGoogleStt:
        def __init__(self, *_a, **_kw):
            pass

        async def run_session(self, _cfg, audio_iter, _emit, **_kw):
            # Consume first chunk, then crash mid-stream before committing anything
            async for _chunk in audio_iter:
                raise ConnectionError("network unreachable")

    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _FailingGoogleStt)

    notices = []
    history = HistoryStore(tmp_path / "history.db")
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            local_socket_override=upstream_sock,
            on_notice=lambda t, b: notices.append((t, b)),
            secret_lookup=lambda _s: "fake-google-key",
        )

        c1 = b"\xAA\xBB" * 60
        c2 = b"\xCC\xDD" * 60
        async with _mock_local_parakeet(upstream_sock, seen_pcm):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                events = await _drive_client(proxy_sock, [c1, c2])

    # Every single PCM byte must be replayed losslessly to local Parakeet!
    assert bytes(seen_pcm) == c1 + c2
    dones = [e["data"]["text"] for e in events if e["event"] == "transcription.done"]
    assert dones == ["uh hello parakeet"]
    assert len(notices) == 1
    assert "fallback" in proxy.last_stt_engine


async def _drive_ie115_client(
    proxy_sock: Path,
    pcm_chunks: list[bytes],
    *,
    use_base64: bool = False,
) -> list[dict]:
    async with asyncio.timeout(10.0):
        ws = await unix_connect(str(proxy_sock), ping_interval=None)
        frames: list[dict] = []
        try:
            greeting = json.loads(await ws.recv())
            assert greeting["type"] == "session.created"

            await ws.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "transcription",
                            "audio": {
                                "input": {
                                    "format": {"type": "audio/pcm", "rate": 16000},
                                    "transcription": {"keywords": ["Parakeet"]},
                                }
                            },
                        },
                    }
                )
            )
            updated = json.loads(await ws.recv())
            assert updated["type"] == "session.updated"

            # Wait for status=ready just like myna-desktop does
            while True:
                msg = json.loads(await ws.recv())
                frames.append(msg)
                if msg.get("type") == "status" and msg.get("state") == "ready":
                    break

            for chunk in pcm_chunks:
                if use_base64:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(chunk).decode("ascii"),
                            }
                        )
                    )
                else:
                    await ws.send(chunk)

            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))

            async for raw in ws:
                msg = json.loads(raw)
                frames.append(msg)
                if msg.get("type") in (
                    "conversation.item.input_audio_transcription.completed",
                    "error",
                ):
                    break
        finally:
            await ws.close()
        return frames


async def test_proxy_ie115_passthrough_and_failover(tmp_path: Path, monkeypatch):
    seen_pcm = bytearray()
    cfg = CompanionConfig()
    cfg.stt.online_enabled = True
    cfg.stt.fallback_to_local = True
    cfg.rewrite.mode = "double_tap"

    class _FailingGoogleStt:
        def __init__(self, *_a, **_kw):
            pass

        async def run_session(self, _cfg, audio_iter, emit, **_kw):
            await emit(make_progress("ready"))
            async for _chunk in audio_iter:
                raise ConnectionError("offline")

    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _FailingGoogleStt)

    history = HistoryStore(tmp_path / "history.db")
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            local_socket_override=upstream_sock,
            secret_lookup=lambda _s: "fake-key",
        )

        c1 = b"\x11\x22" * 80
        c2 = b"\x33\x44" * 80
        async with _mock_local_parakeet(upstream_sock, seen_pcm):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                frames = await _drive_ie115_client(proxy_sock, [c1, c2])

    assert bytes(seen_pcm) == c1 + c2
    completed = [
        f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.completed"
    ]
    deltas = [
        f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.delta"
    ]
    assert len(completed) == 1
    assert completed[0]["transcript"] == "uh hello parakeet"
    assert deltas[-1]["delta"] == "uh hello parakeet"
    assert history.get_latest().raw_text == "uh hello parakeet"


async def test_proxy_ie115_auto_rewrite_base64(tmp_path: Path):
    seen_pcm = bytearray()
    cfg = CompanionConfig()
    cfg.stt.online_enabled = False
    cfg.rewrite.mode = "auto"

    history = HistoryStore(tmp_path / "history.db")
    fake_llm = _FakeRewriteEngine("Hello Parakeet cleanly.")
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            rewrite_engine=fake_llm,  # type: ignore[arg-type]
            local_socket_override=upstream_sock,
            secret_lookup=lambda _s: "fake-key",
        )

        c1 = b"\x55\x66" * 64
        async with _mock_local_parakeet(upstream_sock, seen_pcm):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                frames = await _drive_ie115_client(proxy_sock, [c1], use_base64=True)

    assert bytes(seen_pcm) == c1
    deltas = [
        f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.delta"
    ]
    completed = [
        f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.completed"
    ]
    assert [d["delta"] for d in deltas] == ["Hello Parakeet cleanly."]
    assert completed[0]["transcript"] == "Hello Parakeet cleanly."
    latest = history.get_latest()
    assert latest is not None
    assert latest.raw_text == "uh hello parakeet"
    assert latest.rewritten_text == "Hello Parakeet cleanly."


class _FakeGoogleStt:
    """Stands in for GoogleGeminiStt and replays what each STT mode would emit."""

    def __init__(self, _api_key: str, stt_cfg) -> None:
        self.mode = stt_cfg.mode
        self.final_model: str | None = None
        self.received_pcm = b""

    async def run_session(self, _config, audio_iter, emit, **_kwargs) -> None:
        await emit(make_progress("ready"))
        audio = bytearray()
        async for chunk in audio_iter:
            audio.extend(chunk)
        self.received_pcm = bytes(audio)

        if self.mode == "batch":
            text = "Hello world."
        else:
            for partial in ("hel", "hello wor"):
                await emit(make_final(partial, disposition=DISPOSITION_UNSTABLE))
            text = "hello world" if self.mode == "live" else "Hello world."
        self.final_model = STT_LIVE_MODEL if self.mode == "live" else STT_BATCH_MODEL
        await emit(make_final(text, disposition=DISPOSITION_COMMITTED, segment_index=0))
        await emit(make_done(text))


async def _greeting_and_caps(proxy_sock: Path) -> tuple[dict, dict]:
    ws = await unix_connect(str(proxy_sock), ping_interval=None)
    try:
        greeting = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "capabilities.query"}))
        caps = json.loads(await ws.recv())
    finally:
        await ws.close()
    return greeting, caps


@pytest.mark.parametrize(
    "stt_mode, rewrite_mode, online, expected_label, expect_streaming",
    [
        ("live", "double_tap", True, STT_LIVE_MODEL, True),
        ("batch", "double_tap", True, STT_BATCH_MODEL, False),
        ("both", "double_tap", True, f"{STT_LIVE_MODEL}+batch", True),
        ("live", "auto", True, STT_LIVE_MODEL, True),
        ("batch", "auto", True, STT_BATCH_MODEL, False),
        ("both", "auto", True, f"{STT_LIVE_MODEL}+batch", True),
        # Local Parakeet streams its progressive commits, except when auto mode holds them back.
        ("batch", "off", False, "myna-parakeet", True),
        ("batch", "auto", False, "myna-parakeet", False),
    ],
)
async def test_proxy_advertises_streaming_only_when_it_emits_partials(
    tmp_path: Path, monkeypatch, stt_mode, rewrite_mode, online, expected_label, expect_streaming
):
    cfg = CompanionConfig()
    cfg.stt.mode = stt_mode
    cfg.stt.online_enabled = online
    cfg.rewrite.mode = rewrite_mode
    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _FakeGoogleStt)

    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        upstream_sock = Path(sdir) / "up.sock"
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=HistoryStore(tmp_path / "history.db"),
            local_socket_override=upstream_sock,
            secret_lookup=lambda _s: "fake-key",
        )
        async with _mock_local_parakeet(upstream_sock, bytearray()):
            async with proxy.serve(proxy_sock, use_systemd_fd=False):
                greeting, caps = await _greeting_and_caps(proxy_sock)

    transcription = greeting["session"]["audio"]["input"]["transcription"]
    assert transcription["model"] == expected_label
    assert greeting["session"]["streaming"] is expect_streaming
    # The mock backend reports streaming=True, so this proves the proxy's answer wins.
    assert caps["data"]["streaming"] is expect_streaming


@pytest.mark.parametrize(
    "stt_mode, expected_unstable, expected_committed, expected_engine",
    [
        ("live", ["hel", "hello wor"], ["hello world"], STT_LIVE_MODEL),
        ("batch", [], ["Hello world."], STT_BATCH_MODEL),
        ("both", ["hel", "hello wor"], ["Hello world."], f"{STT_LIVE_MODEL}+batch"),
    ],
)
async def test_proxy_passes_partials_through_and_commits_once(
    tmp_path: Path, monkeypatch, stt_mode, expected_unstable, expected_committed, expected_engine
):
    cfg = CompanionConfig()
    cfg.stt.mode = stt_mode
    cfg.rewrite.mode = "double_tap"
    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _FakeGoogleStt)
    history = HistoryStore(tmp_path / "history.db")

    pcm = b"\x77\x88" * 64
    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            local_socket_override=Path(sdir) / "unused.sock",
            secret_lookup=lambda _s: "fake-key",
        )
        async with proxy.serve(proxy_sock, use_systemd_fd=False):
            frames = await _drive_ie115_client(proxy_sock, [pcm])

    deltas = [f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.delta"]
    assert [d["delta"] for d in deltas if d["disposition"] == DISPOSITION_UNSTABLE] == expected_unstable
    assert [d["delta"] for d in deltas if d["disposition"] == DISPOSITION_COMMITTED] == expected_committed
    completed = [f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.completed"]
    assert [c["transcript"] for c in completed] == expected_committed
    assert history.get_latest().stt_engine == expected_engine


@pytest.mark.parametrize("stt_mode, expected_unstable", [("batch", []), ("both", ["hel", "hello wor"])])
async def test_proxy_auto_rewrite_shows_partials_but_commits_only_the_rewrite(
    tmp_path: Path, monkeypatch, stt_mode, expected_unstable
):
    cfg = CompanionConfig()
    cfg.stt.mode = stt_mode
    cfg.rewrite.mode = "auto"
    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _FakeGoogleStt)
    history = HistoryStore(tmp_path / "history.db")
    fake_llm = _FakeRewriteEngine("Hello, world.")

    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            rewrite_engine=fake_llm,  # type: ignore[arg-type]
            local_socket_override=Path(sdir) / "unused.sock",
            secret_lookup=lambda _s: "fake-key",
        )
        async with proxy.serve(proxy_sock, use_systemd_fd=False):
            frames = await _drive_ie115_client(proxy_sock, [b"\x99\xAA" * 64])

    deltas = [f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.delta"]
    # Partials are display-only on the client, so they may pass; the raw transcript may not.
    assert [d["delta"] for d in deltas if d["disposition"] == DISPOSITION_UNSTABLE] == expected_unstable
    assert [d["delta"] for d in deltas if d["disposition"] == DISPOSITION_COMMITTED] == ["Hello, world."]
    completed = [f for f in frames if f.get("type") == "conversation.item.input_audio_transcription.completed"]
    assert [c["transcript"] for c in completed] == ["Hello, world."]
    assert fake_llm.calls == ["Hello world."]
    latest = history.get_latest()
    assert latest is not None
    assert latest.raw_text == "Hello world."
    assert latest.rewritten_text == "Hello, world."


async def test_proxy_labels_a_both_mode_utterance_whose_batch_pass_failed(tmp_path: Path, monkeypatch):
    class _BatchFailedStt(_FakeGoogleStt):
        async def run_session(self, config, audio_iter, emit, **kwargs) -> None:
            await super().run_session(config, audio_iter, emit, **kwargs)
            # Both mode commits the live text instead; the label records what happened.
            self.final_model = STT_LIVE_MODEL

    cfg = CompanionConfig()
    cfg.stt.mode = "both"
    cfg.rewrite.mode = "double_tap"
    monkeypatch.setattr("myna_companion.proxy.GoogleGeminiStt", _BatchFailedStt)
    history = HistoryStore(tmp_path / "history.db")

    with tempfile.TemporaryDirectory(prefix="mc-", dir="/tmp") as sdir:
        proxy_sock = Path(sdir) / "prx.sock"
        proxy = MynaBackendProxy(
            get_config=lambda: cfg,
            history=history,
            local_socket_override=Path(sdir) / "unused.sock",
            secret_lookup=lambda _s: "fake-key",
        )
        async with proxy.serve(proxy_sock, use_systemd_fd=False):
            await _drive_ie115_client(proxy_sock, [b"\xBB\xCC" * 64])

    assert history.get_latest().stt_engine == f"{stt_engine_label('both')} (batch failed)"
