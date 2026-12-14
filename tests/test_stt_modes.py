"""Offline tests for the Google STT modes: what each emits, and which models it calls."""

from __future__ import annotations

import asyncio
import contextlib
import io
import wave
from types import SimpleNamespace
from typing import Any

import pytest

from myna_companion import stt_providers
from myna_companion.config import STT_BATCH_MODEL, STT_LIVE_MODEL, SttConfig
from myna_companion.pricing import format_usd_per_minute, stt_usd_per_minute
from myna_companion.protocol import (
    DISPOSITION_COMMITTED,
    DISPOSITION_UNSTABLE,
    PHASE_READY,
    SessionConfig,
)
from myna_companion.stt_providers import GoogleGeminiStt

C1, C2, C3 = b"\x01\x02" * 50, b"\x03\x04" * 50, b"\x05\x06" * 50
ALL_PCM = C1 + C2 + C3


def _server(
    *, interim: str | None = None, final: str | None = None, turn_complete: bool = False
) -> SimpleNamespace:
    """One live-API message, shaped like the google-genai LiveServerMessage the code reads."""
    return SimpleNamespace(
        server_content=SimpleNamespace(
            interim_input_transcription=(
                SimpleNamespace(text=interim) if interim is not None else None
            ),
            input_transcription=SimpleNamespace(text=final) if final is not None else None,
            generation_complete=final is not None,
            turn_complete=turn_complete,
        )
    )


class _FakeLiveSession:
    """Replies to audio chunks from a script, and can drop the connection mid-utterance."""

    def __init__(
        self,
        replies: list[SimpleNamespace],
        *,
        fail_after_bytes: int | None = None,
    ) -> None:
        self._replies = list(replies)
        self._fail_after_bytes = fail_after_bytes
        self._queue: asyncio.Queue[SimpleNamespace] = asyncio.Queue()
        self.sent_pcm = bytearray()

    async def send_realtime_input(self, *, audio: Any = None, audio_stream_end: bool = False):
        if audio_stream_end:
            return
        if (
            self._fail_after_bytes is not None
            and len(self.sent_pcm) >= self._fail_after_bytes
        ):
            raise ConnectionError("live connection dropped")
        self.sent_pcm.extend(audio.data)
        if self._replies:
            await self._queue.put(self._replies.pop(0))
            # Real audio arrives in real time, so the receiver runs between chunks. Let it
            # process this reply before the next one is sent.
            await asyncio.sleep(0)

    async def receive(self):
        while True:
            reply = await self._queue.get()
            yield reply
            if reply.server_content.turn_complete:
                return


class _FakeGemini:
    def __init__(
        self,
        live_session: _FakeLiveSession | None,
        *,
        batch_text: str = "",
        batch_error: Exception | None = None,
        batch_delay_s: float = 0.0,
        connect_error: Exception | None = None,
    ) -> None:
        self.live_session = live_session
        self.batch_text = batch_text
        self.batch_error = batch_error
        self.batch_delay_s = batch_delay_s
        self.connect_error = connect_error
        self.live_models: list[str] = []
        self.batch_requests: list[tuple[str, bytes]] = []

    def _connect(self, *, model: str, config: Any):
        if self.connect_error is not None:
            raise self.connect_error
        self.live_models.append(model)

        @contextlib.asynccontextmanager
        async def _session():
            yield self.live_session

        return _session()

    async def _generate_content(self, *, model: str, contents: list[Any], config: Any):
        await asyncio.sleep(self.batch_delay_s)
        self.batch_requests.append((model, bytes(contents[0].inline_data.data)))
        if self.batch_error is not None:
            raise self.batch_error
        part = SimpleNamespace(
            audio_transcription=SimpleNamespace(text=self.batch_text), text=None
        )
        return SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))], text=None
        )

    @property
    def aio(self) -> SimpleNamespace:
        return SimpleNamespace(
            live=SimpleNamespace(connect=self._connect),
            models=SimpleNamespace(generate_content=self._generate_content),
        )


@pytest.fixture
def install_fake(monkeypatch):
    def _install(fake: _FakeGemini) -> _FakeGemini:
        monkeypatch.setattr(stt_providers, "_make_gemini_client", lambda _key: fake)
        return fake

    return _install


def _pcm_of(wav_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (16_000, 1, 2)
        return wf.readframes(wf.getnframes())


def _texts(events: list[dict], disposition: str) -> list[str]:
    return [
        e["data"]["text"]
        for e in events
        if e["event"] == "transcription.final" and e["data"]["disposition"] == disposition
    ]


def _done_texts(events: list[dict]) -> list[str]:
    return [e["data"]["text"] for e in events if e["event"] == "transcription.done"]


def _phases(events: list[dict]) -> list[str]:
    return [e["data"]["phase"] for e in events if e["event"] == "transcription.progress"]


async def _run(
    mode: str,
    events: list[dict],
    audio: tuple[bytes, ...] = (C1, C2, C3),
    *,
    vocabulary: tuple[str, ...] = (),
) -> GoogleGeminiStt:
    stt = GoogleGeminiStt("fake-key", SttConfig(mode=mode))

    async def chunks():
        for chunk in audio:
            yield chunk

    async def emit(frame: dict) -> None:
        events.append(frame)

    await stt.run_session(SessionConfig(), chunks(), emit, vocabulary=vocabulary)
    return stt


async def test_live_mode_previews_and_commits_the_live_segments(install_fake):
    live = _FakeLiveSession(
        [_server(interim="hel"), _server(final="hello "), _server(interim="wor")]
    )
    fake = install_fake(_FakeGemini(live))
    events: list[dict] = []

    stt = await _run("live", events)

    assert _phases(events)[:2] == ["preparing", "ready"]
    assert _texts(events, DISPOSITION_UNSTABLE) == ["hel", "wor"]
    assert _texts(events, DISPOSITION_COMMITTED) == ["hello"]
    assert _done_texts(events) == ["hello"]
    assert bytes(live.sent_pcm) == ALL_PCM
    assert fake.live_models == [STT_LIVE_MODEL]
    assert fake.batch_requests == []
    assert stt.final_model == STT_LIVE_MODEL


async def test_live_mode_keeps_listening_after_a_turn_ends(install_fake):
    live = _FakeLiveSession(
        [_server(final="First.", turn_complete=True), _server(final="Second.")]
    )
    install_fake(_FakeGemini(live))
    events: list[dict] = []

    await _run("live", events)

    assert _texts(events, DISPOSITION_COMMITTED) == ["First.", "Second."]
    assert _done_texts(events) == ["First. Second."]


async def test_silent_lead_in_does_not_display_spurious_partials(install_fake):
    live = _FakeLiveSession(
        [
            _server(interim="Unexpected audio"),
            _server(interim="Myna."),
            _server(interim="Hello"),
            _server(final="Hello."),
        ]
    )
    install_fake(_FakeGemini(live, batch_text="Hello."))
    events: list[dict] = []
    silence = bytes(len(C1))

    await _run("both", events, (silence, C1, C2, C3), vocabulary=("Myna Companion",))

    assert _texts(events, DISPOSITION_UNSTABLE) == ["Hello", "Hello."]
    assert _texts(events, DISPOSITION_COMMITTED) == ["Hello."]
    assert bytes(live.sent_pcm) == silence + ALL_PCM


async def test_batch_mode_sends_the_whole_recording_once(install_fake):
    fake = install_fake(_FakeGemini(None, batch_text="Hello world."))
    events: list[dict] = []

    stt = await _run("batch", events)

    assert _phases(events) == ["ready", "transcribing"]
    assert _texts(events, DISPOSITION_UNSTABLE) == []
    assert _texts(events, DISPOSITION_COMMITTED) == ["Hello world."]
    assert _done_texts(events) == ["Hello world."]
    assert fake.live_models == []
    assert [model for model, _ in fake.batch_requests] == [STT_BATCH_MODEL]
    assert _pcm_of(fake.batch_requests[0][1]) == ALL_PCM
    assert stt.final_model == STT_BATCH_MODEL


async def test_both_mode_previews_live_text_but_commits_only_the_batch_transcript(install_fake):
    live = _FakeLiveSession(
        [_server(interim="hel"), _server(final="hello "), _server(interim="world")]
    )
    fake = install_fake(_FakeGemini(live, batch_text="Hello world."))
    events: list[dict] = []

    stt = await _run("both", events)

    # Live words go out as display-only text carrying everything heard so far, so a
    # correction ("hel" -> "hello") restates the whole preview.
    assert _texts(events, DISPOSITION_UNSTABLE) == ["hel", "hello", "hello world"]
    # Myna inserts committed text: the batch transcript must be the only commit.
    assert _texts(events, DISPOSITION_COMMITTED) == ["Hello world."]
    assert _done_texts(events) == ["Hello world."]
    assert fake.live_models == [STT_LIVE_MODEL]
    assert [model for model, _ in fake.batch_requests] == [STT_BATCH_MODEL]
    assert _pcm_of(fake.batch_requests[0][1]) == ALL_PCM
    assert stt.final_model == STT_BATCH_MODEL


async def test_both_mode_commits_the_live_text_when_batch_fails(install_fake):
    live = _FakeLiveSession([_server(interim="hello world")])
    fake = install_fake(_FakeGemini(live, batch_error=RuntimeError("quota exceeded")))
    events: list[dict] = []

    stt = await _run("both", events)

    assert _texts(events, DISPOSITION_COMMITTED) == ["hello world"]
    assert _done_texts(events) == ["hello world"]
    assert len(fake.batch_requests) == 1
    assert stt.final_model == STT_LIVE_MODEL


async def test_both_mode_still_batches_every_sample_when_live_drops_out(install_fake):
    live = _FakeLiveSession([], fail_after_bytes=len(C1))
    fake = install_fake(_FakeGemini(live, batch_text="Hello world."))
    events: list[dict] = []

    stt = await _run("both", events)

    # Live buffered the first two chunks and died sending the second; that chunk and the
    # one after it still reach the batch model, so no sample is lost.
    assert bytes(live.sent_pcm) == C1
    assert _pcm_of(fake.batch_requests[0][1]) == ALL_PCM
    assert _texts(events, DISPOSITION_COMMITTED) == ["Hello world."]
    assert _done_texts(events) == ["Hello world."]


async def test_both_mode_preserves_chunk_when_live_receiver_fails_between_sends(install_fake):
    class _FailingRecvSession(_FakeLiveSession):
        async def receive(self):
            await self._queue.get()
            raise ConnectionError("receiver crashed")
            yield  # pragma: no cover

    live = _FailingRecvSession([_server(interim="hi")])
    fake = install_fake(_FakeGemini(live, batch_text="All three chunks."))
    events: list[dict] = []

    await _run("both", events)

    assert _pcm_of(fake.batch_requests[0][1]) == ALL_PCM
    assert _done_texts(events) == ["All three chunks."]


async def test_both_mode_announces_ready_when_live_never_connects(install_fake):
    fake = install_fake(
        _FakeGemini(None, batch_text="Hello world.", connect_error=ConnectionError("offline"))
    )
    events: list[dict] = []

    await _run("both", events)

    # Myna shows "loading" until a ready event, however long the speaker keeps going.
    assert _phases(events) == ["preparing", "ready", "transcribing"]
    assert _done_texts(events) == ["Hello world."]
    assert _pcm_of(fake.batch_requests[0][1]) == ALL_PCM


async def test_both_mode_fails_when_neither_model_delivers(install_fake):
    fake = install_fake(
        _FakeGemini(
            None, batch_text="", batch_error=RuntimeError("offline"), connect_error=ConnectionError("offline")
        )
    )
    events: list[dict] = []

    with pytest.raises(RuntimeError, match="offline"):
        await _run("both", events)

    assert _done_texts(events) == []
    assert _texts(events, DISPOSITION_COMMITTED) == []


async def test_batch_timeout_grows_with_the_recording(monkeypatch):
    quarter_second = [bytes([i]) * 1000 for i in range(8)]  # 8,000 bytes at 16 kHz S16

    async def run(audio: list[bytes]) -> list[str]:
        stt = GoogleGeminiStt("fake-key", SttConfig(mode="batch", timeout_s=0.05))
        events: list[dict] = []

        async def chunks():
            for chunk in audio:
                yield chunk

        async def emit(frame: dict) -> None:
            events.append(frame)

        await stt.run_session(SessionConfig(), chunks(), emit)
        return _done_texts(events)

    def reply_after(delay_s: float) -> None:
        monkeypatch.setattr(
            stt_providers,
            "_make_gemini_client",
            lambda _key: _FakeGemini(None, batch_text="ok", batch_delay_s=delay_s),
        )

    # The same 150 ms reply outlasts the bare 50 ms budget for a 9 ms clip, but fits once
    # a quarter second of speech has stretched the budget to 300 ms.
    reply_after(0.15)
    with pytest.raises(TimeoutError):
        await run([ALL_PCM])
    assert await run(quarter_second) == ["ok"]

    reply_after(0.6)
    with pytest.raises(TimeoutError):
        await run(quarter_second)


async def test_connection_test_covers_every_model_of_the_mode(monkeypatch):
    checked: list[str] = []

    async def fake_test(_api_key: str, model: str) -> str:
        checked.append(model)
        if model == STT_BATCH_MODEL:
            raise RuntimeError("batch unreachable")
        return f"connected to {model}"

    monkeypatch.setattr(stt_providers, "_test_stt_model", fake_test)

    ok, detail = await stt_providers.test_google_stt_connection("key", "live")
    assert ok is True
    assert detail == f"connected to {STT_LIVE_MODEL}"

    ok, detail = await stt_providers.test_google_stt_connection("key", "both")
    assert ok is False
    assert "batch unreachable" in detail
    assert checked == [STT_LIVE_MODEL, STT_LIVE_MODEL, STT_BATCH_MODEL]

    assert await stt_providers.test_google_stt_connection("  ", "both") == (
        False,
        "Missing Google Gemini API key",
    )


def test_mode_costs_match_google_blended_rates():
    assert stt_usd_per_minute("live") == pytest.approx(0.0089, abs=1e-4)
    assert stt_usd_per_minute("batch") == pytest.approx(0.0051, abs=1e-4)
    assert stt_usd_per_minute("both") == pytest.approx(
        stt_usd_per_minute("live") + stt_usd_per_minute("batch")
    )
    assert format_usd_per_minute("live") == "≈ $0.009/min"
    assert format_usd_per_minute("batch") == "≈ $0.005/min"
    assert format_usd_per_minute("both") == "≈ $0.014/min"
