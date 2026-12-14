"""Speech-to-text providers: local Myna snap discovery + client, and Google Gemini STT."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import stat
import wave
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed

from myna_companion.config import SttConfig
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
    """Google Gemini 3.5 Transcribe STT client (live WebSocket and batch modes on v1beta)."""

    def __init__(self, api_key: str, stt_cfg: SttConfig) -> None:
        self._api_key = api_key
        self._cfg = stt_cfg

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
        if self._cfg.google_model == "gemini-3.5-transcribe-live":
            await self._run_live(config, audio_iter, emit, vocabulary=vocabulary, pcm_sink=pcm_sink)
        else:
            await self._run_batch(config, audio_iter, emit, vocabulary=vocabulary, pcm_sink=pcm_sink)

    async def _run_batch(
        self,
        config: SessionConfig,
        audio_iter: AsyncIterator[bytes],
        emit: EmitFn,
        *,
        vocabulary: tuple[str, ...],
        pcm_sink: bytearray | None,
    ) -> None:
        from google.genai import types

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

        wav_bytes = pcm_to_wav_bytes(bytes(pcm_buf), config.audio_format)
        client = _make_gemini_client(self._api_key)
        gen_cfg = types.GenerateContentConfig(
            temperature=0.0,
            audio_transcription_config=self._build_atc(config, vocabulary),
        )
        model_name = self._cfg.google_model or "gemini-3.5-transcribe"
        try:
            async with asyncio.timeout(self._cfg.timeout_s):
                response = await client.aio.models.generate_content(
                    model=model_name,
                    contents=[types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")],
                    config=gen_cfg,
                )
        finally:
            await _close_gemini_client(client)

        text = self._extract_batch_text(response)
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
    ) -> None:
        from google.genai import types

        await emit(make_progress(PHASE_PREPARING))

        live_cfg = types.LiveConnectConfig(
            response_modalities=["TEXT"],
            input_audio_transcription=self._build_atc(config, vocabulary),
        )

        client = _make_gemini_client(self._api_key)
        committed_segments: list[str] = []
        last_interim = ""
        seg_idx = 0
        audio_ended = asyncio.Event()
        done_event = asyncio.Event()
        recv_error: list[BaseException] = []

        connect_cm = client.aio.live.connect(
            model=self._cfg.google_model,
            config=live_cfg,
        )
        try:
            async with asyncio.timeout(self._cfg.timeout_s):
                session = await connect_cm.__aenter__()
        except BaseException:
            await _close_gemini_client(client)
            raise

        try:
            await emit(make_progress(PHASE_READY))

            async def receive_loop() -> None:
                nonlocal seg_idx, last_interim
                try:
                    async for message in session.receive():
                        sc = getattr(message, "server_content", None)
                        if not sc:
                            continue
                        interim = getattr(sc, "interim_input_transcription", None)
                        if interim and getattr(interim, "text", None):
                            itxt = str(interim.text).strip()
                            if itxt:
                                last_interim = itxt
                                await emit(
                                    make_final(
                                        itxt,
                                        disposition=DISPOSITION_UNSTABLE,
                                    )
                                )
                                await emit(
                                    make_progress(
                                        PHASE_TRANSCRIBING,
                                        snippet=itxt,
                                    )
                                )
                        final = getattr(sc, "input_transcription", None)
                        if final and getattr(final, "text", None):
                            txt = str(final.text).strip()
                            if txt:
                                committed_segments.append(txt)
                                last_interim = ""
                                await emit(
                                    make_final(
                                        txt,
                                        disposition=DISPOSITION_COMMITTED,
                                        segment_index=seg_idx,
                                    )
                                )
                                seg_idx += 1
                        if audio_ended.is_set() and (
                            getattr(sc, "generation_complete", False)
                            or getattr(sc, "turn_complete", False)
                        ):
                            done_event.set()
                            return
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
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={rate}")
                    )

                audio_ended.set()
                if recv_error:
                    raise recv_error[0]
                await session.send_realtime_input(audio_stream_end=True)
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

        if not committed_segments and last_interim:
            committed_segments.append(last_interim)
            await emit(
                make_final(
                    last_interim,
                    disposition=DISPOSITION_COMMITTED,
                    segment_index=seg_idx,
                )
            )

        full_text = " ".join(committed_segments).strip()
        await emit(make_done(full_text))


async def test_google_stt_connection(api_key: str, model: str) -> tuple[bool, str]:
    """Quick connectivity & credential check against Gemini v1beta STT API."""
    if not api_key.strip():
        return False, "Missing Google Gemini API key"
    client = _make_gemini_client(api_key.strip())
    try:
        from google.genai import types

        if model == "gemini-3.5-transcribe-live":
            async with asyncio.timeout(8.0):
                async with client.aio.live.connect(
                    model="gemini-3.5-transcribe-live",
                    config=types.LiveConnectConfig(
                        response_modalities=["TEXT"],
                        input_audio_transcription=types.AudioTranscriptionConfig(),
                    ),
                ):
                    pass
            return True, "Connected to gemini-3.5-transcribe-live (v1beta)"
        async with asyncio.timeout(8.0):
            info = await client.aio.models.get(model=model)
            return True, f"Model available: {getattr(info, 'name', model)}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {sanitize_error(exc)}"
    finally:
        await _close_gemini_client(client)
