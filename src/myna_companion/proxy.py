"""WebSocket-over-Unix-domain-socket proxy for Canonical Myna (`myna-desktop`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, unix_serve
from websockets.exceptions import ConnectionClosed

from myna_companion.config import CompanionConfig, RewriteProfile
from myna_companion.history import HistoryEntry, HistoryStore
from myna_companion.llm_rewrite import RewriteEngine
from myna_companion.paths import PROXY_SOCKET_PATH
from myna_companion.protocol import (
    DISPOSITION_COMMITTED,
    INPUT_AUDIO_APPEND,
    INPUT_AUDIO_COMMIT,
    PHASE_PREPARING,
    PHASE_TRANSCRIBING,
    SESSION_UPDATE,
    SUPPORTED_PROTOCOL_VERSIONS,
    Ie115Encoder,
    SessionConfig,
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
from myna_companion.secrets import SERVICE_GOOGLE, SERVICE_OPENAI, get_secret
from myna_companion.stt_providers import (
    GoogleGeminiStt,
    LocalMynaClient,
    discover_local_provider_socket,
)
from myna_companion.vocabulary import read_myna_settings

log = logging.getLogger(__name__)

_SD_LISTEN_FDS_START = 3
_MAX_FAILOVER_BUFFER_BYTES = 20 * 1024 * 1024  # ~10 min @ 16 kHz mono 16-bit

UtteranceCallback = Callable[[HistoryEntry, str], None]
NoticeCallback = Callable[[str, str], None]


def systemd_listen_socket() -> socket.socket | None:
    """Return fd 3 when launched under systemd socket activation."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    try:
        count = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    if count < 1:
        return None
    return socket.socket(
        fileno=_SD_LISTEN_FDS_START, family=socket.AF_UNIX, type=socket.SOCK_STREAM
    )


class ReplayableAudioStream:
    """Lossless multi-consumer PCM chunk stream enabling seamless online->local failover."""

    def __init__(self, max_bytes: int = _MAX_FAILOVER_BUFFER_BYTES) -> None:
        self._max_bytes = max_bytes
        self._chunks: list[bytes] = []
        self._total_bytes = 0
        self._finished = False
        self._cond = asyncio.Condition()

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    async def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        async with self._cond:
            self._chunks.append(chunk)
            self._total_bytes += len(chunk)
            self._cond.notify_all()

    async def finish(self) -> None:
        async with self._cond:
            self._finished = True
            self._cond.notify_all()

    async def chunks(self) -> AsyncIterator[bytes]:
        idx = 0
        while True:
            async with self._cond:
                while idx >= len(self._chunks) and not self._finished:
                    await self._cond.wait()
                if idx < len(self._chunks):
                    chunk = self._chunks[idx]
                    idx += 1
                else:
                    return
            yield chunk


class MynaBackendProxy:
    """Sits cleanly between `myna-desktop` and `myna-parakeet` / Google Gemini STT."""

    def __init__(
        self,
        *,
        get_config: Callable[[], CompanionConfig],
        history: HistoryStore,
        rewrite_engine: RewriteEngine | None = None,
        local_socket_override: Path | None = None,
        on_utterance: UtteranceCallback | None = None,
        on_notice: NoticeCallback | None = None,
        secret_lookup: Callable[[str], str] = get_secret,
    ) -> None:
        self._get_config = get_config
        self._history = history
        self._rewrite_engine = rewrite_engine or RewriteEngine()
        self._local_socket_override = local_socket_override
        self._on_utterance = on_utterance
        self._on_notice = on_notice
        self._secret_lookup = secret_lookup
        self.last_stt_engine: str = "local"
        self.last_fallback_reason: str = ""

    def resolve_local_provider(self) -> tuple[Path | None, str]:
        if self._local_socket_override is not None:
            return (
                (self._local_socket_override, "local-override")
                if self._local_socket_override.exists()
                else (None, "none")
            )
        return discover_local_provider_socket()

    def _notify(self, title: str, body: str) -> None:
        if self._on_notice is not None:
            self._on_notice(title, body)

    def _should_use_online_stt(self, cfg: CompanionConfig) -> tuple[bool, str]:
        if not cfg.stt.online_enabled:
            return False, ""
        key = self._secret_lookup(SERVICE_GOOGLE)
        if not key:
            return False, ""
        return True, key

    @contextlib.asynccontextmanager
    async def serve(
        self,
        socket_path: Path = PROXY_SOCKET_PATH,
        *,
        use_systemd_fd: bool = True,
    ) -> AsyncIterator[Server]:
        sock = systemd_listen_socket() if use_systemd_fd else None
        if sock is not None:
            cm = unix_serve(
                self._handle_connection,
                sock=sock,
                ping_interval=None,
                max_queue=2,
                cleanup_socket=False,
            )
        else:
            socket_path.parent.mkdir(parents=True, exist_ok=True)
            if socket_path.exists():
                with contextlib.suppress(OSError):
                    if stat.S_ISSOCK(socket_path.stat().st_mode):
                        socket_path.unlink()
            cm = unix_serve(
                self._handle_connection,
                path=str(socket_path),
                ping_interval=None,
                max_queue=2,
            )

        async with cm as server:
            if sock is None:
                with contextlib.suppress(OSError):
                    os.chmod(socket_path, 0o600)
            yield server

    async def _handle_connection(self, ws: ServerConnection) -> None:
        cfg = self._get_config()
        auto_mode = cfg.rewrite.mode == "auto"
        use_online, _ = self._should_use_online_stt(cfg)

        streaming_adv: bool = False if auto_mode else (
            cfg.stt.google_model == "gemini-3.5-transcribe-live" if use_online else True
        )
        model_label = cfg.stt.google_model if use_online else "myna-parakeet"

        with contextlib.suppress(ConnectionClosed):
            await ws.send(
                json.dumps(
                    make_session_created(
                        model=model_label,
                        streaming=streaming_adv,
                        keywords_supported=True,
                    )
                )
            )

        try:
            opening = await ws.recv()
        except ConnectionClosed:
            return

        kind, msg = parse_client_opening(opening)
        if kind == "capabilities.query":
            await self._handle_capabilities(ws, cfg, auto_mode=auto_mode)
            return

        if kind == SESSION_UPDATE and msg is not None:
            await self._handle_ie115(ws, msg, cfg)
            return

        if kind == "session.start" and msg is not None:
            session_cfg, client_ver = session_config_from_start(msg)
            if client_ver is not None and client_ver not in SUPPORTED_PROTOCOL_VERSIONS:
                with contextlib.suppress(ConnectionClosed):
                    await ws.send(
                        json.dumps(
                            make_error(
                                "unsupported_protocol_version",
                                f"server speaks {sorted(SUPPORTED_PROTOCOL_VERSIONS)}, got {client_ver!r}",
                            )
                        )
                    )
                    await ws.close()
                return
            await self._handle_internal(ws, session_cfg, cfg)
            return

        log.warning("Closing connection: unexpected opening frame kind=%s", kind)
        with contextlib.suppress(ConnectionClosed):
            await ws.close(1002, "expected capabilities.query, session.start, or session.update")

    async def _handle_capabilities(
        self,
        ws: ServerConnection,
        cfg: CompanionConfig,
        *,
        auto_mode: bool,
    ) -> None:
        local_path, local_name = self.resolve_local_provider()
        use_online, _ = self._should_use_online_stt(cfg)

        caps: dict[str, Any] | None = None
        if local_path is not None:
            try:
                caps = await LocalMynaClient(local_path).query_capabilities(timeout_s=2.5)
            except Exception as exc:
                log.debug("local capabilities query failed: %s", exc)

        if caps is None:
            frame = make_capabilities_frame(
                models=(cfg.stt.google_model if use_online else "myna-companion",),
                streaming=False
                if auto_mode
                else (cfg.stt.google_model == "gemini-3.5-transcribe-live"),
                runtime={"engine": "myna-companion", "local": local_name},
                keywords=True,
            )
        else:
            merged = dict(caps)
            if auto_mode:
                merged["streaming"] = False
            elif use_online:
                merged["streaming"] = cfg.stt.google_model == "gemini-3.5-transcribe-live"
            runtime = dict(merged.get("runtime") or {})
            runtime["companion"] = "myna-companion"
            merged["runtime"] = runtime
            frame = {"type": "capabilities", "data": merged}

        with contextlib.suppress(ConnectionClosed):
            await ws.send(json.dumps(frame))
            await ws.close()

    async def _handle_internal(
        self,
        ws: ServerConnection,
        session_cfg: SessionConfig,
        cfg: CompanionConfig,
    ) -> None:
        audio_stream = ReplayableAudioStream()
        aborted = asyncio.Event()

        async def ws_reader() -> None:
            try:
                async for frame in ws:
                    if isinstance(frame, bytes):
                        await audio_stream.push(frame)
                    else:
                        try:
                            ctrl = json.loads(frame)
                        except ValueError:
                            continue
                        if ctrl.get("type") == "session.finish":
                            await audio_stream.finish()
                            return
                aborted.set()
                await audio_stream.finish()
            except ConnectionClosed:
                aborted.set()
                await audio_stream.finish()

        async def emit_internal(event_frame: dict[str, Any]) -> None:
            with contextlib.suppress(ConnectionClosed):
                await ws.send(json.dumps(event_frame))

        reader_task = asyncio.create_task(ws_reader())
        try:
            await self._run_utterance(
                dialect="internal",
                session_cfg=session_cfg,
                cfg=cfg,
                audio_stream=audio_stream,
                emit_event=emit_internal,
                aborted=aborted,
            )
        finally:
            if not reader_task.done():
                reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader_task
            with contextlib.suppress(Exception):
                await ws.close()

    async def _handle_ie115(
        self,
        ws: ServerConnection,
        opening_msg: dict[str, Any],
        cfg: CompanionConfig,
    ) -> None:
        session_cfg, req_model = session_config_from_ie115(opening_msg)
        auto_mode = cfg.rewrite.mode == "auto"
        use_online, _ = self._should_use_online_stt(cfg)
        model_label = req_model or (cfg.stt.google_model if use_online else "myna-parakeet")

        encoder = Ie115Encoder()
        ws_send_lock = asyncio.Lock()

        async def send_locked(build_frames: Callable[[], list[dict[str, Any]]]) -> None:
            async with ws_send_lock:
                frames = build_frames()
                if not frames:
                    return
                with contextlib.suppress(ConnectionClosed):
                    for frame in frames:
                        await ws.send(json.dumps(frame))

        await send_locked(
            lambda: [
                make_session_updated(
                    session_cfg,
                    model=model_label,
                    streaming=False if auto_mode else None,
                    keywords_supported=True,
                )
            ]
        )

        # Utterance 0 starts eagerly so status(ready) reaches myna-desktop before audio.
        # Subsequent utterances on a persistent multi-commit connection are queued lazily.
        utterance_queue: asyncio.Queue[tuple[ReplayableAudioStream, asyncio.Event] | None] = (
            asyncio.Queue()
        )
        cur_stream: ReplayableAudioStream | None = ReplayableAudioStream()
        cur_aborted: asyncio.Event | None = asyncio.Event()
        await utterance_queue.put((cur_stream, cur_aborted))

        async def ensure_stream() -> ReplayableAudioStream:
            nonlocal cur_stream, cur_aborted
            if cur_stream is None:
                cur_stream = ReplayableAudioStream()
                cur_aborted = asyncio.Event()
                await utterance_queue.put((cur_stream, cur_aborted))
            return cur_stream

        async def ws_reader() -> None:
            nonlocal cur_stream, cur_aborted
            try:
                async for frame in ws:
                    if isinstance(frame, bytes):
                        s = await ensure_stream()
                        await s.push(frame)
                        continue
                    try:
                        msg = json.loads(frame)
                    except ValueError:
                        continue
                    mtype = msg.get("type")
                    if mtype == INPUT_AUDIO_APPEND:
                        s = await ensure_stream()
                        await s.push(decode_ie115_audio_append(msg))
                    elif mtype == INPUT_AUDIO_COMMIT:
                        s = await ensure_stream()
                        await send_locked(encoder.commit_frames)
                        await s.finish()
                        cur_stream = None
                        cur_aborted = None
                if cur_stream is not None and cur_aborted is not None:
                    cur_aborted.set()
                    await cur_stream.finish()
            except ConnectionClosed:
                if cur_stream is not None and cur_aborted is not None:
                    cur_aborted.set()
                    await cur_stream.finish()
            finally:
                await utterance_queue.put(None)

        reader_task = asyncio.create_task(ws_reader())
        try:
            while True:
                item = await utterance_queue.get()
                if item is None:
                    break
                stream, aborted = item
                encoder.begin_utterance()

                async def emit_ie115(
                    event_frame: dict[str, Any],
                    *,
                    _stream: ReplayableAudioStream = stream,
                ) -> None:
                    bps = max(1, session_cfg.audio_format.bytes_per_second)
                    secs = round(_stream.total_bytes / bps, 3)
                    await send_locked(
                        lambda: encoder.encode_event(event_frame, audio_seconds=secs)
                    )

                await self._run_utterance(
                    dialect="ie115",
                    session_cfg=session_cfg,
                    cfg=self._get_config(),
                    audio_stream=stream,
                    emit_event=emit_ie115,
                    aborted=aborted,
                )
                if aborted.is_set():
                    break
        finally:
            if not reader_task.done():
                reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader_task
            with contextlib.suppress(Exception):
                await ws.close()

    async def _run_utterance(
        self,
        *,
        dialect: str,
        session_cfg: SessionConfig,
        cfg: CompanionConfig,
        audio_stream: ReplayableAudioStream,
        emit_event: Callable[[dict[str, Any]], Awaitable[None]],
        aborted: asyncio.Event,
    ) -> None:
        auto_mode = cfg.rewrite.mode == "auto"
        use_online, google_key = self._should_use_online_stt(cfg)
        local_path, local_name = self.resolve_local_provider()

        if not use_online and local_path is None:
            await emit_event(
                make_error(
                    "model_not_available",
                    "Neither local Myna backend nor Google STT API key is available.",
                )
            )
            return

        committed_segments: list[str] = []
        done_text_box: list[str] = []
        error_box: list[dict[str, Any]] = []
        any_committed = False
        active_engine = cfg.stt.google_model if use_online else local_name
        log.info(
            "Starting %s session (engine=%s, rewrite_mode=%s, rate=%dHz)",
            dialect,
            active_engine,
            cfg.rewrite.mode,
            session_cfg.audio_format.sample_rate_hz,
        )

        async def collect_or_forward(event_frame: dict[str, Any]) -> None:
            nonlocal any_committed
            ev = event_frame.get("event")
            data = event_frame.get("data") or {}
            if ev == "transcription.final":
                disp = data.get("disposition", DISPOSITION_COMMITTED)
                txt = str(data.get("text") or "")
                if disp == DISPOSITION_COMMITTED and txt:
                    any_committed = True
                    committed_segments.append(txt)
                if not auto_mode:
                    await emit_event(event_frame)
            elif ev == "transcription.done":
                done_text_box.append(str(data.get("text") or ""))
                if not auto_mode:
                    await emit_event(event_frame)
            elif ev == "transcription.error":
                error_box.append(event_frame)
                if not auto_mode:
                    await emit_event(event_frame)
            else:
                await emit_event(event_frame)

        myna_settings = read_myna_settings() if cfg.rewrite.include_myna_vocabulary else None
        extra_vocab = myna_settings.vocabulary if myna_settings else ()

        heartbeat_task: asyncio.Task[None] | None = None
        if auto_mode:
            async def auto_heartbeat() -> None:
                try:
                    while True:
                        await asyncio.sleep(1.5)
                        await emit_event(make_progress(PHASE_TRANSCRIBING))
                except asyncio.CancelledError:
                    pass

            heartbeat_task = asyncio.create_task(auto_heartbeat())

        try:
            if use_online:
                try:
                    stt = GoogleGeminiStt(google_key, cfg.stt)
                    await stt.run_session(
                        session_cfg,
                        audio_stream.chunks(),
                        collect_or_forward,
                        vocabulary=extra_vocab,
                    )
                    if error_box and not any_committed and cfg.stt.fallback_to_local and local_path:
                        raise RuntimeError(
                            str(error_box[-1].get("data", {}).get("message", "STT error"))
                        )
                except Exception as exc:
                    if any_committed or not cfg.stt.fallback_to_local or local_path is None:
                        log.warning("Google STT failed (%s) and cannot fall back", exc)
                        if not error_box and not done_text_box:
                            await emit_event(
                                make_error("inference_failed", f"Google STT failed: {exc}")
                            )
                        return
                    log.warning("Google STT failed (%s); falling back to %s", exc, local_name)
                    self.last_fallback_reason = str(exc)
                    active_engine = f"{local_name} (fallback)"
                    error_box.clear()
                    done_text_box.clear()
                    if cfg.stt.notify_on_fallback:
                        self._notify(
                            "Switched to Local Parakeet",
                            "Google STT unavailable — transcribing offline locally.",
                        )
                    await emit_event(make_progress(PHASE_PREPARING, snippet="Offline fallback…"))
                    await LocalMynaClient(local_path).run_session(
                        session_cfg,
                        audio_stream.chunks(),
                        collect_or_forward,
                    )
            else:
                assert local_path is not None
                await LocalMynaClient(local_path).run_session(
                    session_cfg,
                    audio_stream.chunks(),
                    collect_or_forward,
                )

            if aborted.is_set() and not committed_segments and not done_text_box:
                log.info("Session aborted before transcript (%s)", dialect)
                return

            raw_text = (
                done_text_box[-1]
                if done_text_box and done_text_box[-1].strip()
                else " ".join(committed_segments)
            ).strip()

            self.last_stt_engine = active_engine
            log.info(
                "Completed %s session (engine=%s, chars=%d)",
                dialect,
                active_engine,
                len(raw_text),
            )

            if auto_mode:
                if error_box and not raw_text:
                    await emit_event(error_box[-1])
                    return
                if not raw_text:
                    await emit_event(make_done(""))
                    return

                profile: RewriteProfile = cfg.active_profile()
                final_text = raw_text
                rewritten_text: str | None = None
                latency_ms: int | None = None
                llm_provider: str | None = None
                llm_model: str | None = None

                await emit_event(make_progress(PHASE_TRANSCRIBING, snippet="Rewriting…"))
                api_key = self._secret_lookup(
                    SERVICE_GOOGLE if cfg.llm.provider == "google" else SERVICE_OPENAI
                )
                try:
                    res = await self._rewrite_engine.rewrite(
                        raw_text,
                        profile=profile,
                        llm_cfg=cfg.llm,
                        api_key=api_key,
                        vocabulary=extra_vocab,
                    )
                    final_text = res.text
                    rewritten_text = res.text
                    latency_ms = res.latency_ms
                    llm_provider = res.provider
                    llm_model = res.model
                except Exception as exc:
                    log.warning("Auto-rewrite failed (%s); injecting raw transcript", exc)
                    self._notify("Auto-rewrite failed — injected raw text", str(exc))

                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
                    heartbeat_task = None

                await emit_event(
                    make_final(final_text, disposition=DISPOSITION_COMMITTED, segment_index=0)
                )
                await emit_event(make_done(final_text))

                if cfg.history.enabled:
                    entry = self._history.add_entry(
                        stt_engine=active_engine,
                        raw_text=raw_text,
                        rewritten_text=rewritten_text,
                        profile_id=profile.id if rewritten_text else None,
                        profile_name=profile.name if rewritten_text else None,
                        llm_provider=llm_provider,
                        llm_model=llm_model,
                        rewrite_latency_ms=latency_ms,
                        mode="auto",
                    )
                    if self._on_utterance is not None:
                        self._on_utterance(entry, final_text)
            else:
                if raw_text and cfg.history.enabled:
                    entry = self._history.add_entry(
                        stt_engine=active_engine,
                        raw_text=raw_text,
                        mode=cfg.rewrite.mode,
                    )
                    if self._on_utterance is not None:
                        self._on_utterance(entry, raw_text)
        finally:
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
