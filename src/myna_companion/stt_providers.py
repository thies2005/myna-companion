"""Speech-to-text providers: local Myna snap discovery + client, and Google Gemini STT."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import stat
import struct
import wave
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed

from myna_companion.config import (
    STT_BATCH_MODEL,
    STT_LIVE_MODEL,
    STT_MODE_BATCH,
    STT_MODE_LIVE,
    SttConfig,
    stt_models_for_mode,
)
from myna_companion.paths import SNAP_PROVIDER_GLOB_BASE
from myna_companion.protocol import (
    DISPOSITION_COMMITTED,
    DISPOSITION_UNSTABLE,
    PHASE_PREPARING,
    PHASE_READY,
    PHASE_TRANSCRIBING,
    PROTOCOL_VERSION,
    TERMINAL_EVENTS,
    AudioFormat,
    SessionConfig,
    make_done,
    make_error,
    make_final,
    make_progress,
)
from myna_companion.security_utils import sanitize_error

log = logging.getLogger(__name__)

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]

# Ignore near-silence for preview only. Google's vocabulary can produce a partial
# before the first audible PCM samples arrive.
_PREVIEW_PCM_MIN_PEAK = 96


def _make_gemini_client(api_key: str) -> Any:
    from google import genai
    from google.genai import types

    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta"),
    )


async def _close_gemini_client(client: Any) -> None:
    with contextlib.suppress(Exception):
        await client.aio.aclose()
    with contextlib.suppress(Exception):
        client.close()


def pcm_to_wav_bytes(pcm_bytes: bytes, fmt: AudioFormat) -> bytes:
    """Wrap raw PCM S16LE bytes in an in-memory RIFF/WAV header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(fmt.channels)
        wf.setsampwidth(fmt.sample_width_bytes)
        wf.setframerate(fmt.sample_rate_hz)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def discover_local_provider_socket(
    base_dir: Path = SNAP_PROVIDER_GLOB_BASE,
) -> tuple[Path | None, str]:
    """Find an installed local Myna backend socket via provider.env files."""
    if override := os.environ.get("MYNA_UPSTREAM_SOCKET"):
        p = Path(override)
        try:
            if p.is_absolute() and stat.S_ISSOCK(p.stat().st_mode):
                return p, "custom-upstream"
        except OSError:
            pass

    candidates: list[tuple[int, Path, str]] = []
    if not base_dir.exists():
        return None, "none"

    for env_path in sorted(base_dir.glob("myna-*/common/share/provider/provider.env")):
        try:
            vals: dict[str, str] = {}
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
            sock_name = vals.get("UNIX_SOCKET", "myna.sock")
            if not sock_name or "/" in sock_name or "\\" in sock_name or sock_name in (".", ".."):
                log.warning("Ignoring invalid UNIX_SOCKET=%r in %s", sock_name, env_path)
                continue
            parent_resolved = env_path.parent.resolve()
            sock_path = (env_path.parent / sock_name).resolve()
            if sock_path.parent != parent_resolved:
                log.warning("Ignoring out-of-directory UNIX_SOCKET=%r in %s", sock_name, env_path)
                continue
            snap_name = vals.get("SNAP_NAME") or env_path.parts[-5]
            if stat.S_ISSOCK(sock_path.stat().st_mode):
                priority = 0 if snap_name == "myna-parakeet" else 1
                candidates.append((priority, sock_path, snap_name))
        except OSError:
            continue

    if not candidates:
        return None, "none"
    candidates.sort(key=lambda item: item[0])
    _, best_path, best_name = candidates[0]
    return best_path, best_name


class LocalMynaClient:
    """Async client speaking Myna Wire Protocol v1 to an upstream backend Unix socket."""

    def __init__(self, socket_path: Path | str) -> None:
        self._socket_path = str(socket_path)

    @property
    def socket_path(self) -> str:
        return self._socket_path

    async def query_capabilities(self, timeout_s: float = 4.0) -> dict[str, Any]:
        async with asyncio.timeout(timeout_s):
            ws = await unix_connect(self._socket_path, ping_interval=None)
            try:
                await ws.send(json.dumps({"type": "capabilities.query"}))
                while True:
                    raw = await ws.recv()
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("type") == "session.created":
                        continue
                    if msg.get("type") == "capabilities":
                        return dict(msg.get("data") or {})
            finally:
                await ws.close()

    async def run_session(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        pre_buffered: bytes = b"",
    ) -> None:
        """Stream audio to upstream Myna server and forward transcript events via emit()."""
        ws = await unix_connect(self._socket_path, ping_interval=None)
        sender_task: asyncio.Task[None] | None = None
        try:
            start_frame = {
                "type": "session.start",
                "protocol_version": PROTOCOL_VERSION,
                "config": {
                    "audio_format": {
                        "sample_rate_hz": config.audio_format.sample_rate_hz,
                        "channels": config.audio_format.channels,
                        "sample_width_bytes": config.audio_format.sample_width_bytes,
                    },
                    "language": config.language,
                    "output_language": config.output_language,
                    "prompt": config.prompt,
                    "timestamp_granularity": config.timestamp_granularity,
                    "keywords": list(config.keywords),
                },
            }
            await ws.send(json.dumps(start_frame))

            async def feed_audio() -> None:
                try:
                    if pre_buffered:
                        step = 16_384
                        for offset in range(0, len(pre_buffered), step):
                            await ws.send(pre_buffered[offset : offset + step])
                    async for chunk in audio_iter:
                        if chunk:
                            await ws.send(chunk)
                    with contextlib.suppress(ConnectionClosed):
                        await ws.send(json.dumps({"type": "session.finish"}))
                except ConnectionClosed:
                    pass

            sender_task = asyncio.create_task(feed_audio())

            terminal_seen = False
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                if not isinstance(msg, dict) or "event" not in msg:
                    continue
                await emit(msg)
                if msg.get("event") in TERMINAL_EVENTS:
                    terminal_seen = True
                    break

            if not terminal_seen:
                await emit(make_error("adapter_crash", "local backend closed before completion"))
        finally:
            if sender_task is not None and not sender_task.done():
                sender_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sender_task
            with contextlib.suppress(Exception):
                await ws.close()


class GoogleGeminiStt:
    """Google Gemini 3.5 Transcribe STT client (live WebSocket and batch modes on v1beta).

    The configured STT mode decides what an utterance produces:

    * ``live``: ``gemini-3.5-transcribe-live`` streams unstable partials for display and
      committed segments; those segments are the final text.
    * ``batch``: ``gemini-3.5-transcribe`` transcribes the whole recording after the last
      audio chunk. Nothing is emitted while you speak.
    * ``both``: the live model only supplies unstable partials, and the batch model supplies
      the single committed transcript. If batch fails the live text is committed instead, so
      neither a live dropout nor a batch error on its own loses the utterance.

    Myna inserts committed text and only displays unstable text, so exactly one path ever
    emits a committed ``transcription.final`` and the terminal ``transcription.done``.
    """

    def __init__(self, api_key: str, stt_cfg: SttConfig) -> None:
        self._api_key = api_key
        self._cfg = stt_cfg
        self.final_model: str | None = None
        """The model that produced the last committed transcript, once there is one."""

    @staticmethod
    def _build_vocabulary(config: SessionConfig, extra_vocab: tuple[str, ...]) -> list[str]:
        seen: set[str] = set()
        merged: list[str] = []
        for word in (*config.keywords, *extra_vocab):
            w = word.strip()
            if w and w not in seen:
                seen.add(w)
                merged.append(w)
                if len(merged) >= 200:
                    break
        return merged

    def _build_atc(self, config: SessionConfig, extra_vocab: tuple[str, ...]) -> Any:
        from google.genai import types

        vocab = self._build_vocabulary(config, extra_vocab)
        mode = (
            types.AudioTranscriptionConfigMode.SMART
            if self._cfg.smart_cleanup
            else types.AudioTranscriptionConfigMode.VERBATIM
        )
        atc_kwargs: dict[str, Any] = {"mode": mode}
        if vocab:
            atc_kwargs["custom_vocabulary"] = vocab
        if config.language:
            atc_kwargs["language_hints"] = types.LanguageHints(language_codes=[config.language])
        else:
            atc_kwargs["language_auto"] = types.LanguageAuto()
        return types.AudioTranscriptionConfig(**atc_kwargs)

    @staticmethod
    def _extract_batch_text(response: Any) -> str:
        candidates = getattr(response, "candidates", None) or []
        parts_text: list[str] = []
        for cand in candidates:
            content = getattr(cand, "content", None)
            for part in getattr(content, "parts", None) or []:
                at = getattr(part, "audio_transcription", None)
                if at and getattr(at, "text", None):
                    parts_text.append(str(at.text))
                elif getattr(part, "text", None):
                    parts_text.append(str(part.text))
        if parts_text:
            return " ".join(p.strip() for p in parts_text if p.strip()).strip()
        return str(getattr(response, "text", None) or "").strip()

    async def run_session(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        vocabulary: tuple[str, ...] = (),
        pcm_sink: bytearray | None = None,
    ) -> None:
        if self._cfg.mode == STT_MODE_BATCH:
            await self._run_batch(
                config, audio_iter, emit, vocabulary=vocabulary, pcm_sink=pcm_sink
            )
        elif self._cfg.mode == STT_MODE_LIVE:
            await self._run_live(
                config, audio_iter, emit, vocabulary=vocabulary, pcm_sink=pcm_sink
            )
        else:
            await self._run_both(
                config, audio_iter, emit, vocabulary=vocabulary, pcm_sink=pcm_sink
            )

    async def _transcribe_batch(
        self,
        pcm_bytes: bytes,
        config: SessionConfig,
        vocabulary: tuple[str, ...],
    ) -> str:
        """Send one finished recording to gemini-3.5-transcribe and return its transcript."""
        from google.genai import types

        client = _make_gemini_client(self._api_key)
        gen_cfg = types.GenerateContentConfig(
            temperature=0.0,
            audio_transcription_config=self._build_atc(config, vocabulary),
        )
        # The configured timeout covers a short utterance. A long recording takes
        # proportionally longer to upload and transcribe, and timing out would discard
        # good audio, so allow one extra second per second of speech.
        audio_seconds = len(pcm_bytes) / max(1, config.audio_format.bytes_per_second)
        try:
            async with asyncio.timeout(self._cfg.timeout_s + audio_seconds):
                response = await client.aio.models.generate_content(
                    model=STT_BATCH_MODEL,
                    contents=[
                        types.Part.from_bytes(
                            data=pcm_to_wav_bytes(pcm_bytes, config.audio_format),
                            mime_type="audio/wav",
                        )
                    ],
                    config=gen_cfg,
                )
        finally:
            await _close_gemini_client(client)
        return self._extract_batch_text(response)

    async def _run_batch(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        vocabulary: tuple[str, ...],
        pcm_sink: bytearray | None,
    ) -> None:
        await emit(make_progress(PHASE_READY))

        pcm_buf = bytearray()
        async for chunk in audio_iter:
            if chunk:
                pcm_buf.extend(chunk)
                if pcm_sink is not None:
                    pcm_sink.extend(chunk)

        if not pcm_buf:
            await emit(make_done(""))
            return

        await emit(make_progress(PHASE_TRANSCRIBING, snippet="Transcribing…"))
        text = await self._transcribe_batch(bytes(pcm_buf), config, vocabulary)
        self.final_model = STT_BATCH_MODEL
        if not text:
            await emit(make_done(""))
            return
        await emit(make_final(text, disposition=DISPOSITION_COMMITTED, segment_index=0))
        await emit(make_done(text))

    async def _run_both(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        vocabulary: tuple[str, ...],
        pcm_sink: bytearray | None,
    ) -> None:
        """Both mode: live model for the preview, batch model for the committed transcript."""
        pcm_buf = bytearray()
        live_text = ""
        try:
            live_text = await self._run_live(
                config,
                audio_iter,
                emit,
                vocabulary=vocabulary,
                pcm_sink=pcm_buf,
                commit=False,
            )
        except Exception as exc:
            # The preview is optional; the batch pass below still gets every sample. Myna
            # shows "loading" until a ready event and speaking may continue for a while yet,
            # so announce readiness now; a repeat is a no-op if live already got that far.
            log.warning(
                "%s preview failed (%s); continuing with %s",
                STT_LIVE_MODEL,
                sanitize_error(exc),
                STT_BATCH_MODEL,
            )
            await emit(make_progress(PHASE_READY))

        # Live may have stopped reading early, so buffer whatever is still coming in.
        async for chunk in audio_iter:
            if chunk:
                pcm_buf.extend(chunk)
        if pcm_sink is not None:
            pcm_sink.extend(pcm_buf)

        if not pcm_buf:
            await emit(make_done(""))
            return

        await emit(make_progress(PHASE_TRANSCRIBING, snippet="Transcribing…"))
        try:
            text = await self._transcribe_batch(bytes(pcm_buf), config, vocabulary)
            self.final_model = STT_BATCH_MODEL
        except Exception as exc:
            if not live_text:
                raise
            log.warning(
                "%s failed (%s); committing the %s text instead",
                STT_BATCH_MODEL,
                sanitize_error(exc),
                STT_LIVE_MODEL,
            )
            text = live_text
            self.final_model = STT_LIVE_MODEL

        if not text:
            await emit(make_done(""))
            return
        await emit(make_final(text, disposition=DISPOSITION_COMMITTED, segment_index=0))
        await emit(make_done(text))

    async def _run_live(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        vocabulary: tuple[str, ...],
        pcm_sink: bytearray | None,
        commit: bool = True,
    ) -> str:
        """Stream audio to gemini-3.5-transcribe-live and return everything it recognised.

        With ``commit`` (Live mode) the committed segments and the terminal ``done`` are
        emitted. Without it (the preview half of Both mode) every update goes out as
        unstable, display-only text carrying all the words heard so far, because Myna
        inserts committed text and the batch transcript is the utterance's single commit.
        """
        from google.genai import types

        await emit(make_progress(PHASE_PREPARING))

        transcription_cfg = self._build_atc(config, vocabulary)
        live_cfg = types.LiveConnectConfig(
            response_modalities=["TEXT"],
            input_audio_transcription=transcription_cfg,
        )
        vocabulary_terms = {
            term.casefold().strip(" .,!?:;") for term in transcription_cfg.custom_vocabulary or ()
        }

        client = _make_gemini_client(self._api_key)
        committed_segments: list[str] = []
        last_interim = ""
        seg_idx = 0
        last_preview = ""
        audible_input = False
        audio_ended = asyncio.Event()
        done_event = asyncio.Event()
        recv_error: list[BaseException] = []

        def heard_so_far() -> str:
            return " ".join([*committed_segments, last_interim]).strip()

        async def emit_preview() -> None:
            nonlocal last_preview
            text = last_interim if commit else heard_so_far()
            if not audible_input or text == last_preview:
                return
            # A delayed interim can still echo a vocabulary entry after speech starts.
            # Wait for more context or a confirmed segment before showing that first update.
            if not last_preview and not committed_segments:
                fragment = text.casefold().strip(" .,!?:;")
                if any(
                    term == fragment or term.startswith(fragment + " ")
                    for term in vocabulary_terms
                ):
                    return
            last_preview = text
            await emit(make_final(text, disposition=DISPOSITION_UNSTABLE))
            await emit(make_progress(PHASE_TRANSCRIBING, snippet=text))

        try:
            connect_cm = client.aio.live.connect(
                model=STT_LIVE_MODEL,
                config=live_cfg,
            )
            async with asyncio.timeout(self._cfg.timeout_s):
                session = await connect_cm.__aenter__()
        except BaseException:
            await _close_gemini_client(client)
            raise

        try:
            await emit(make_progress(PHASE_READY))

            async def receive_loop() -> None:
                nonlocal seg_idx, last_interim, last_preview
                try:
                    # The SDK ends each iterator at a turn boundary. A single
                    # recording can span multiple turns separated by pauses.
                    while True:
                        received = False
                        async for message in session.receive():
                            received = True
                            sc = getattr(message, "server_content", None)
                            if not sc:
                                continue
                            interim = getattr(sc, "interim_input_transcription", None)
                            if interim and getattr(interim, "text", None):
                                itxt = str(interim.text).strip()
                                if itxt:
                                    last_interim = itxt
                                    await emit_preview()
                            final = getattr(sc, "input_transcription", None)
                            if final and getattr(final, "text", None):
                                txt = str(final.text).strip()
                                if txt:
                                    committed_segments.append(txt)
                                    last_interim = ""
                                    if commit:
                                        await emit(
                                            make_final(
                                                txt,
                                                disposition=DISPOSITION_COMMITTED,
                                                segment_index=seg_idx,
                                            )
                                        )
                                        seg_idx += 1
                                        last_preview = ""
                                    else:
                                        # A preedit keeps only its latest update, so restate the
                                        # whole text once the closing words left the interim.
                                        await emit_preview()
                            if audio_ended.is_set() and (
                                getattr(sc, "generation_complete", False)
                                or getattr(sc, "turn_complete", False)
                            ):
                                done_event.set()
                                return
                        if audio_ended.is_set():
                            return
                        if not received:
                            raise ConnectionError("Google STT stopped receiving during recording")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    recv_error.append(exc)
                finally:
                    done_event.set()

            recv_task = asyncio.create_task(receive_loop())
            try:
                rate = config.audio_format.sample_rate_hz
                async for chunk in audio_iter:
                    if recv_error:
                        raise recv_error[0]
                    if not chunk:
                        continue
                    if pcm_sink is not None:
                        pcm_sink.extend(chunk)
                    if not audible_input:
                        samples = memoryview(chunk)[: len(chunk) - len(chunk) % 2]
                        audible_input = any(
                            abs(sample) >= _PREVIEW_PCM_MIN_PEAK
                            for (sample,) in struct.iter_unpack("<h", samples)
                        )
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={rate}")
                    )

                audio_ended.set()
                if recv_error:
                    raise recv_error[0]
                await session.send_realtime_input(audio_stream_end=True)
                if commit:
                    # Live mode takes its final text from this session, so give Google a
                    # moment to finish the tail. Both mode commits the batch transcript
                    # and only needs this text as a fallback, so it does not wait.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(done_event.wait(), timeout=2.5)
            finally:
                if not recv_task.done():
                    recv_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await recv_task
        finally:
            with contextlib.suppress(Exception):
                await connect_cm.__aexit__(None, None, None)
            await _close_gemini_client(client)

        if recv_error and not committed_segments and not last_interim:
            raise recv_error[0]

        live_text = heard_so_far()
        if not committed_segments and last_interim:
            committed_segments.append(last_interim)
            if commit:
                await emit(
                    make_final(
                        last_interim,
                        disposition=DISPOSITION_COMMITTED,
                        segment_index=seg_idx,
                    )
                )

        if commit:
            await emit(make_done(" ".join(committed_segments).strip()))
            self.final_model = STT_LIVE_MODEL
        return live_text


async def _test_stt_model(api_key: str, model: str) -> str:
    """Raise if ``model`` is not reachable with ``api_key``; else return a success line."""
    from google.genai import types

    client = _make_gemini_client(api_key)
    try:
        if model == STT_LIVE_MODEL:
            async with asyncio.timeout(8.0):
                async with client.aio.live.connect(
                    model=STT_LIVE_MODEL,
                    config=types.LiveConnectConfig(
                        response_modalities=["TEXT"],
                        input_audio_transcription=types.AudioTranscriptionConfig(),
                    ),
                ):
                    pass
            return f"Connected to {STT_LIVE_MODEL} (v1beta)"
        async with asyncio.timeout(8.0):
            info = await client.aio.models.get(model=model)
        return f"{model} available ({getattr(info, 'name', model)})"
    finally:
        await _close_gemini_client(client)


async def test_google_stt_connection(api_key: str, mode: str) -> tuple[bool, str]:
    """Check that every Gemini v1beta STT model an STT mode uses is reachable with ``api_key``."""
    if not api_key.strip():
        return False, "Missing Google Gemini API key"
    try:
        async with asyncio.timeout(10.0):
            details = await asyncio.gather(
                *(_test_stt_model(api_key.strip(), model) for model in stt_models_for_mode(mode))
            )
    except Exception as exc:
        return False, f"{type(exc).__name__}: {sanitize_error(exc)}"
    return True, " · ".join(details)
