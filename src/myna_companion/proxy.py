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

from myna_companion.config import (
    STT_LIVE_MODEL,
    STT_MODE_BATCH,
    STT_MODE_BOTH,
    STT_MODE_LIVE,
    CompanionConfig,
    RewriteProfile,
    stt_engine_label,
)
from myna_companion.history import HistoryEntry, HistoryStore
from myna_companion.llm_rewrite import RewriteEngine
from myna_companion.paths import PROXY_SOCKET_PATH
from myna_companion.protocol import (
    DISPOSITION_COMMITTED,
    DISPOSITION_UNSTABLE,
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
from myna_companion.security_utils import ensure_private_dir, sanitize_error, verify_peer_uid
from myna_companion.stt_providers import (
    GoogleGeminiStt,
    LocalMynaClient,
    discover_local_provider_socket,
)
from myna_companion.vocabulary import read_myna_settings

log = logging.getLogger(__name__)

_SD_LISTEN_FDS_START = 3
_MAX_FAILOVER_BUFFER_BYTES = 20 * 1024 * 1024  # ~10 min @ 16 kHz mono 16-bit
_MAX_CONCURRENT_CONNECTIONS = 16
_MAX_QUEUED_UTTERANCES = 8

UtteranceCallback = Callable[[HistoryEntry, str], None]
NoticeCallback = Callable[[str, str], None]


def systemd_listen_socket() -> socket.socket | None:
    """Return validated AF_UNIX/SOCK_STREAM fd 3 when launched under systemd socket activation."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    try:
        count = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    if count < 1:
        return None
    try:
        st = os.fstat(_SD_LISTEN_FDS_START)
        if not stat.S_ISSOCK(st.st_mode):
            log.warning("fd %d is not a socket; ignoring LISTEN_FDS", _SD_LISTEN_FDS_START)
            return None
        sock = socket.socket(
            fileno=_SD_LISTEN_FDS_START, family=socket.AF_UNIX, type=socket.SOCK_STREAM
        )
        if sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
            sock.detach()
            return None
        os.environ.pop("LISTEN_PID", None)
        os.environ.pop("LISTEN_FDS", None)
        return sock
    except OSError as exc:
        log.warning("Invalid systemd listen fd: %s", sanitize_error(exc))
        return None


class ReplayableAudioStream:
    """Bounded multi-consumer PCM chunk stream enabling seamless online->local failover."""

    def __init__(
        self,
        max_bytes: int = _MAX_FAILOVER_BUFFER_BYTES,
        *,
        retain_history: bool = True,
        enforce_total_cap: bool = False,
    ) -> None:
        self._max_bytes = max_bytes
        self._retain_history = retain_history
        self._enforce_total_cap = enforce_total_cap
        self._chunks: list[bytes] = []
        self._base_index = 0
        self._total_bytes = 0
        self._buffered_bytes = 0
        self._finished = False
        self._overflowed = False
        self._cond = asyncio.Condition()

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def overflowed(self) -> bool:
        return self._overflowed

    async def push(self, chunk: bytes) -> bool:
        if not chunk:
            return True
        async with self._cond:
            if self._finished:
                return False
            if self._buffered_bytes + len(chunk) > self._max_bytes or (
                self._enforce_total_cap and self._total_bytes + len(chunk) > self._max_bytes
            ):
                self._overflowed = True
                self._finished = True
                self._cond.notify_all()
                return False
            self._chunks.append(chunk)
            self._total_bytes += len(chunk)
            self._buffered_bytes += len(chunk)
            self._cond.notify_all()
            return True

    async def finish(self) -> None:
        async with self._cond:
            self._finished = True
            self._cond.notify_all()

    async def chunks(self) -> AsyncIterator[bytes]:
        idx = self._base_index
        while True:
            async with self._cond:
                while idx - self._base_index >= len(self._chunks) and not self._finished:
                    await self._cond.wait()
                rel = idx - self._base_index
                if rel < len(self._chunks):
                    chunk = self._chunks[rel]
                    idx += 1
                    if not self._retain_history and rel == 0:
                        self._chunks.pop(0)
                        self._base_index += 1
                        self._buffered_bytes = max(0, self._buffered_bytes - len(chunk))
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
        max_connections: int = _MAX_CONCURRENT_CONNECTIONS,
    ) -> None:
        self._get_config = get_config
        self._history = history
        self._rewrite_engine = rewrite_engine or RewriteEngine()
        self._local_socket_override = local_socket_override
        self._on_utterance = on_utterance
        self._on_notice = on_notice
        self._secret_lookup = secret_lookup
        self._conn_sem = asyncio.Semaphore(max(1, max_connections))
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
            with contextlib.suppress(Exception):
                self._on_notice(title, body)

    def _should_use_online_stt(self, cfg: CompanionConfig) -> tuple[bool, str]:
        if not cfg.stt.online_enabled:
            return False, ""
        key = self._secret_lookup(SERVICE_GOOGLE)
        if not key:
            return False, ""
        return True, key

    async def _resolve_online_stt(self, cfg: CompanionConfig) -> tuple[bool, str]:
        if not cfg.stt.online_enabled:
            return False, ""
        key = await asyncio.to_thread(self._secret_lookup, SERVICE_GOOGLE)
        if not key:
            return False, ""
        return True, key

    @staticmethod
    def _needs_total_audio_cap(cfg: CompanionConfig, use_online: bool) -> bool:
        return use_online and cfg.stt.mode in (STT_MODE_BATCH, STT_MODE_BOTH)

    @staticmethod
    async def _run_abortable(coro: Awaitable[None], aborted: asyncio.Event) -> bool:
        if aborted.is_set():
            if asyncio.iscoroutine(coro):
                coro.close()
            return False
        work_task: asyncio.Task[None] = asyncio.create_task(coro)  # type: ignore[arg-type]
        abort_task: asyncio.Task[bool] = asyncio.create_task(aborted.wait())
        try:
            done, _ = await asyncio.wait(
                {work_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if abort_task in done and not work_task.done():
                work_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work_task
                return False
            await work_task
            return not aborted.is_set()
        finally:
            if not abort_task.done():
                abort_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await abort_task

    @staticmethod
    def _stt_label(cfg: CompanionConfig, use_online: bool) -> str:
        return stt_engine_label(cfg.stt.mode) if use_online else "myna-parakeet"

    @staticmethod
    def _streams_partials(cfg: CompanionConfig, use_online: bool) -> bool:
        """Whether an utterance carries live partial text, for Myna's ``streaming`` flag.

        Myna turns on its in-field live preview only when the backend reports streaming, so
        this is true exactly when partials are emitted: Google Live and Both modes, or local
        Parakeet outside auto-rewrite (auto mode holds Parakeet's progressive commits back).
        """
        if use_online:
            return cfg.stt.mode in (STT_MODE_LIVE, STT_MODE_BOTH)
        return cfg.rewrite.mode != "auto"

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
            async with cm as server:
                yield server
            return

        ensure_private_dir(socket_path.parent)
        try:
            st = socket_path.lstat()
            if stat.S_ISSOCK(st.st_mode):
                socket_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

        old_umask = os.umask(0o177)
        try:
            cm = unix_serve(
                self._handle_connection,
                path=str(socket_path),
                ping_interval=None,
                max_queue=2,
            )
            server = await cm.__aenter__()
        finally:
            os.umask(old_umask)

        try:
            with contextlib.suppress(OSError):
                if stat.S_ISSOCK(socket_path.lstat().st_mode):
                    os.chmod(socket_path, 0o600)
            yield server
        finally:
            await cm.__aexit__(None, None, None)

    async def _handle_connection(self, ws: ServerConnection) -> None:
        raw_sock = ws.transport.get_extra_info("socket") if ws.transport else None
        if raw_sock is not None and not verify_peer_uid(raw_sock):
            log.warning("Rejected proxy connection from unauthorized UID")
            with contextlib.suppress(ConnectionClosed):
                await ws.close(1008, "unauthorized peer")
            return

        if self._conn_sem.locked():
            with contextlib.suppress(ConnectionClosed):
                await ws.close(1013, "too many concurrent connections")
            return

        async with self._conn_sem:
            await self._handle_connection_inner(ws)

    async def _handle_connection_inner(self, ws: ServerConnection) -> None:
        cfg = self._get_config()
        auto_mode = cfg.rewrite.mode == "auto"
        use_online, _ = await self._resolve_online_stt(cfg)

        streaming_adv = self._streams_partials(cfg, use_online)
        model_label = self._stt_label(cfg, use_online)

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
            try:
                session_cfg, req_model = session_config_from_ie115(msg)
            except ValueError as exc:
                with contextlib.suppress(ConnectionClosed):
                    await ws.send(json.dumps(make_error("invalid_parameter", sanitize_error(exc))))
                    await ws.close(1002, "invalid session.update")
                return
            await self._handle_ie115(ws, session_cfg, req_model, cfg)
            return

        if kind == "session.start" and msg is not None:
            try:
                session_cfg, client_ver = session_config_from_start(msg)
            except ValueError as exc:
                with contextlib.suppress(ConnectionClosed):
                    await ws.send(json.dumps(make_error("invalid_parameter", sanitize_error(exc))))
                    await ws.close(1002, "invalid session.start")
                return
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
        use_online, _ = await self._resolve_online_stt(cfg)
        streaming = self._streams_partials(cfg, use_online)

        caps: dict[str, Any] | None = None
        if local_path is not None:
            try:
                caps = await LocalMynaClient(local_path).query_capabilities(timeout_s=2.5)
            except Exception as exc:
                log.debug("local capabilities query failed: %s", sanitize_error(exc))

        if caps is None:
            frame = make_capabilities_frame(
                models=(stt_engine_label(cfg.stt.mode) if use_online else "myna-companion",),
                streaming=streaming,
                runtime={"engine": "myna-companion", "local": local_name},
                keywords=True,
            )
        else:
            merged = dict(caps)
            # The local backend's own answer only stands when it is the one transcribing
            # in full; the proxy decides otherwise.
            if auto_mode or use_online:
                merged["streaming"] = streaming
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
        use_online, google_key = await self._resolve_online_stt(cfg)
        audio_stream = ReplayableAudioStream(
            retain_history=use_online and cfg.stt.fallback_to_local,
            enforce_total_cap=self._needs_total_audio_cap(cfg, use_online),
        )
        aborted = asyncio.Event()

        async def ws_reader() -> None:
            finished_cleanly = False
            try:
                async for frame in ws:
                    if isinstance(frame, bytes):
                        ok = await audio_stream.push(frame)
                        if not ok:
                            aborted.set()
                            with contextlib.suppress(ConnectionClosed):
                                await ws.send(
                                    json.dumps(
                                        make_error("invalid_parameter", "Audio buffer limit exceeded")
                                    )
                                )
                            return
                    else:
                        try:
                            ctrl = json.loads(frame)
                        except ValueError:
                            continue
                        if not isinstance(ctrl, dict):
                            continue
                        if ctrl.get("type") == "session.finish":
                            finished_cleanly = True
                            await audio_stream.finish()
                            return
            except ConnectionClosed:
                pass
            except Exception as exc:
                log.warning("Internal ws_reader error: %s", sanitize_error(exc))
            finally:
                if not finished_cleanly:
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
                use_online=use_online,
                google_key=google_key,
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
        session_cfg: SessionConfig,
        req_model: str | None,
        cfg: CompanionConfig,
    ) -> None:
        use_online, google_key = await self._resolve_online_stt(cfg)
        model_label = req_model or self._stt_label(cfg, use_online)
        active_session_cfg = session_cfg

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
                    active_session_cfg,
                    model=model_label,
                    streaming=self._streams_partials(cfg, use_online),
                    keywords_supported=True,
                )
            ]
        )

        # Utterance 0 starts eagerly so status(ready) reaches myna-desktop before audio.
        # Subsequent utterances on a persistent multi-commit connection are queued lazily.
        # Each queued utterance captures its own config + online-STT routing snapshot so a
        # config reload cannot change a recording's privacy/failover policy after capture.
        utterance_queue: asyncio.Queue[
            tuple[
                ReplayableAudioStream,
                asyncio.Event,
                list[SessionConfig],
                CompanionConfig,
                bool,
                str,
            ]
            | None
        ] = asyncio.Queue(maxsize=_MAX_QUEUED_UTTERANCES)
        cur_stream: ReplayableAudioStream | None = ReplayableAudioStream(
            retain_history=use_online and cfg.stt.fallback_to_local,
            enforce_total_cap=self._needs_total_audio_cap(cfg, use_online),
        )
        cur_aborted: asyncio.Event | None = asyncio.Event()
        cur_session_box: list[SessionConfig] | None = [active_session_cfg]
        await utterance_queue.put(
            (cur_stream, cur_aborted, cur_session_box, cfg, use_online, google_key)
        )

        async def ensure_stream() -> ReplayableAudioStream:
            nonlocal cur_stream, cur_aborted, cur_session_box
            if cur_stream is None:
                utt_cfg = self._get_config()
                utt_online, utt_key = await self._resolve_online_stt(utt_cfg)
                cur_stream = ReplayableAudioStream(
                    retain_history=utt_online and utt_cfg.stt.fallback_to_local,
                    enforce_total_cap=self._needs_total_audio_cap(utt_cfg, utt_online),
                )
                cur_aborted = asyncio.Event()
                cur_session_box = [active_session_cfg]
                await utterance_queue.put(
                    (cur_stream, cur_aborted, cur_session_box, utt_cfg, utt_online, utt_key)
                )
            return cur_stream

        async def ws_reader() -> None:
            nonlocal cur_stream, cur_aborted, cur_session_box, active_session_cfg, model_label
            try:
                async for frame in ws:
                    if isinstance(frame, bytes):
                        s = await ensure_stream()
                        if not await s.push(frame):
                            if cur_aborted is not None:
                                cur_aborted.set()
                            await send_locked(
                                lambda: encoder.encode_event(
                                    make_error("invalid_parameter", "Audio buffer limit exceeded")
                                )
                            )
                            return
                        continue
                    try:
                        msg = json.loads(frame)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    mtype = msg.get("type")
                    if mtype == INPUT_AUDIO_APPEND:
                        try:
                            pcm = decode_ie115_audio_append(msg)
                        except ValueError as exc:
                            err_msg = sanitize_error(exc)
                            await send_locked(
                                lambda: encoder.encode_event(
                                    make_error("invalid_parameter", err_msg)
                                )
                            )
                            continue
                        s = await ensure_stream()
                        if not await s.push(pcm):
                            if cur_aborted is not None:
                                cur_aborted.set()
                            await send_locked(
                                lambda: encoder.encode_event(
                                    make_error("invalid_parameter", "Audio buffer limit exceeded")
                                )
                            )
                            return
                    elif mtype == INPUT_AUDIO_COMMIT:
                        s = await ensure_stream()
                        await send_locked(encoder.commit_frames)
                        await s.finish()
                        cur_stream = None
                        cur_aborted = None
                        cur_session_box = None
                    elif mtype == SESSION_UPDATE:
                        try:
                            updated_cfg, updated_model = session_config_from_ie115(
                                msg, base=active_session_cfg
                            )
                        except ValueError as exc:
                            err_msg = sanitize_error(exc)
                            await send_locked(
                                lambda: encoder.encode_event(
                                    make_error("invalid_parameter", err_msg)
                                )
                            )
                            continue
                        active_session_cfg = updated_cfg
                        if (
                            cur_stream is not None
                            and cur_stream.total_bytes == 0
                            and cur_session_box is not None
                        ):
                            cur_session_box[0] = updated_cfg
                        if updated_model:
                            model_label = updated_model
                        cur_cfg = self._get_config()
                        cur_online, _ = await self._resolve_online_stt(cur_cfg)
                        await send_locked(
                            lambda: [
                                make_session_updated(
                                    active_session_cfg,
                                    model=model_label,
                                    streaming=self._streams_partials(cur_cfg, cur_online),
                                    keywords_supported=True,
                                )
                            ]
                        )
            except ConnectionClosed:
                pass
            except Exception as exc:
                log.warning("IE115 ws_reader error: %s", sanitize_error(exc))
            finally:
                if cur_stream is not None and cur_aborted is not None:
                    cur_aborted.set()
                    await cur_stream.finish()
                await utterance_queue.put(None)

        reader_task = asyncio.create_task(ws_reader())
        try:
            while True:
                item = await utterance_queue.get()
                if item is None:
                    break
                stream, aborted, session_box, utt_cfg, utt_online, utt_key = item
                async with ws_send_lock:
                    encoder.begin_utterance()

                async def emit_ie115(
                    event_frame: dict[str, Any],
                    *,
                    _stream: ReplayableAudioStream = stream,
                    _box: list[SessionConfig] = session_box,
                ) -> None:
                    bps = max(1, _box[0].audio_format.bytes_per_second)
                    secs = round(_stream.total_bytes / bps, 3)
                    await send_locked(
                        lambda: encoder.encode_event(event_frame, audio_seconds=secs)
                    )

                try:
                    await self._run_utterance(
                        dialect="ie115",
                        session_cfg=session_box[0],
                        cfg=utt_cfg,
                        audio_stream=stream,
                        emit_event=emit_ie115,
                        aborted=aborted,
                        use_online=utt_online,
                        google_key=utt_key,
                    )
                finally:
                    async with ws_send_lock:
                        encoder.end_utterance()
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
        use_online: bool | None = None,
        google_key: str | None = None,
    ) -> None:
        if aborted.is_set():
            return
        auto_mode = cfg.rewrite.mode == "auto"
        if use_online is None or google_key is None:
            use_online, google_key = await self._resolve_online_stt(cfg)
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
        online_attempt_active = use_online
        active_engine = stt_engine_label(cfg.stt.mode) if use_online else local_name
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
                # Auto mode holds back everything Myna could insert until the rewrite is
                # ready. Unstable partials are display-only on the client, so they pass.
                if not auto_mode or disp == DISPOSITION_UNSTABLE:
                    await emit_event(event_frame)
            elif ev == "transcription.done":
                done_text_box.append(str(data.get("text") or ""))
                if not auto_mode:
                    await emit_event(event_frame)
            elif ev == "transcription.error":
                error_box.append(event_frame)
                can_fallback = (
                    online_attempt_active
                    and cfg.stt.fallback_to_local
                    and local_path is not None
                    and not any_committed
                )
                if not auto_mode and not can_fallback:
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
                    completed_ok = await self._run_abortable(
                        stt.run_session(
                            session_cfg,
                            audio_stream.chunks(),
                            collect_or_forward,
                            vocabulary=extra_vocab,
                        ),
                        aborted,
                    )
                    if not completed_ok:
                        log.info("Session aborted during online STT (%s)", dialect)
                        return
                    if (
                        cfg.stt.mode == STT_MODE_BOTH
                        and getattr(stt, "final_model", None) == STT_LIVE_MODEL
                    ):
                        # Both mode commits the batch transcript unless batch failed.
                        active_engine = f"{active_engine} (batch failed)"
                    if error_box and not any_committed and cfg.stt.fallback_to_local and local_path:
                        raise RuntimeError(
                            str(error_box[-1].get("data", {}).get("message", "STT error"))
                        )
                    if not error_box:
                        self.last_fallback_reason = ""
                except Exception as exc:
                    if aborted.is_set():
                        log.info("Session aborted during online STT (%s)", dialect)
                        return
                    online_attempt_active = False
                    safe_err = sanitize_error(exc)
                    if any_committed or not cfg.stt.fallback_to_local or local_path is None:
                        log.warning("Google STT failed (%s) and cannot fall back", safe_err)
                        if error_box:
                            if auto_mode:
                                await emit_event(error_box[-1])
                        elif not done_text_box:
                            await emit_event(
                                make_error("inference_failed", f"Google STT failed: {safe_err}")
                            )
                        return
                    log.warning("Google STT failed (%s); falling back to %s", safe_err, local_name)
                    self.last_fallback_reason = safe_err
                    active_engine = f"{local_name} (fallback)"
                    error_box.clear()
                    done_text_box.clear()
                    if cfg.stt.notify_on_fallback:
                        self._notify(
                            "Switched to Local Parakeet",
                            "Google STT unavailable — transcribing offline locally.",
                        )
                    await emit_event(make_progress(PHASE_PREPARING, snippet="Offline fallback…"))
                    try:
                        completed_ok = await self._run_abortable(
                            LocalMynaClient(local_path).run_session(
                                session_cfg,
                                audio_stream.chunks(),
                                collect_or_forward,
                            ),
                            aborted,
                        )
                        if not completed_ok:
                            log.info("Session aborted during local fallback STT (%s)", dialect)
                            return
                    except Exception as local_exc:
                        if aborted.is_set():
                            return
                        safe_local = sanitize_error(local_exc)
                        log.warning("Local fallback STT failed: %s", safe_local)
                        await emit_event(
                            make_error("adapter_crash", f"Local fallback failed: {safe_local}")
                        )
                        return
            else:
                online_attempt_active = False
                assert local_path is not None
                try:
                    completed_ok = await self._run_abortable(
                        LocalMynaClient(local_path).run_session(
                            session_cfg,
                            audio_stream.chunks(),
                            collect_or_forward,
                        ),
                        aborted,
                    )
                    if not completed_ok:
                        log.info("Session aborted during local STT (%s)", dialect)
                        return
                except Exception as local_exc:
                    if aborted.is_set():
                        return
                    safe_local = sanitize_error(local_exc)
                    log.warning("Local STT failed: %s", safe_local)
                    await emit_event(make_error("adapter_crash", f"Local STT failed: {safe_local}"))
                    return

            if aborted.is_set():
                log.info("Session aborted before completion (%s)", dialect)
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
                api_key = await asyncio.to_thread(
                    self._secret_lookup,
                    SERVICE_GOOGLE if cfg.llm.provider == "google" else SERVICE_OPENAI,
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
                    safe_err = sanitize_error(exc)
                    log.warning("Auto-rewrite failed (%s); injecting raw transcript", safe_err)
                    self._notify("Auto-rewrite failed — injected raw text", safe_err)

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
                    try:
                        entry = await asyncio.to_thread(
                            self._history.add_entry,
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
                    except Exception as hist_exc:
                        log.warning("Failed to record history entry: %s", sanitize_error(hist_exc))
            else:
                if raw_text and cfg.history.enabled:
                    try:
                        entry = await asyncio.to_thread(
                            self._history.add_entry,
                            stt_engine=active_engine,
                            raw_text=raw_text,
                            mode=cfg.rewrite.mode,
                        )
                        if self._on_utterance is not None:
                            self._on_utterance(entry, raw_text)
                    except Exception as hist_exc:
                        log.warning("Failed to record history entry: %s", sanitize_error(hist_exc))
        finally:
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
