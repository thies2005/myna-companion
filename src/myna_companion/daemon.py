"""Always-on background daemon: Myna proxy, double-tap trigger FSM, LLM rewrite, and TTS."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Notify", "0.7")
from gi.repository import Gio, GLib, Notify  # noqa: E402

from myna_companion import APP_ID, APP_NAME
from myna_companion.config import CompanionConfig, load_config
from myna_companion.history import HistoryEntry, HistoryStore
from myna_companion.injector import TextReplacer, read_primary_selection
from myna_companion.llm_rewrite import RewriteEngine
from myna_companion.paths import (
    CONTROL_SOCKET_PATH,
    MYNA_DBUS_IFACE,
    MYNA_DBUS_NAME,
    MYNA_DBUS_PATH,
    PROXY_SOCKET_PATH,
)
from myna_companion.proxy import MynaBackendProxy
from myna_companion.secrets import SERVICE_GOOGLE, SERVICE_OPENAI, get_secret
from myna_companion.stt_providers import test_google_stt_connection
from myna_companion.tts_google import GoogleTtsEngine
from myna_companion.vocabulary import read_myna_settings

log = logging.getLogger(__name__)


@dataclass
class UtteranceSnapshot:
    history_id: int
    raw_text: str
    current_text: str
    completed_at: float
    rewritten: bool = False


class MynaDbusBridge:
    """Watches com.canonical.Myna.Dictation.State and invokes Toggle() over session D-Bus."""

    def __init__(self) -> None:
        self._state: str = "unknown"
        self._proxy: Gio.DBusProxy | None = None
        self._loop: GLib.MainLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    @property
    def state(self) -> str:
        if self._proxy is not None and self._proxy.get_name_owner() is None:
            return "offline"
        return self._state

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="myna-dbus", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            GLib.idle_add(self._loop.quit)

    def _run(self) -> None:
        try:
            self._loop = GLib.MainLoop()
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.DO_NOT_AUTO_START,
                None,
                MYNA_DBUS_NAME,
                MYNA_DBUS_PATH,
                MYNA_DBUS_IFACE,
                None,
            )
            self._proxy.connect("g-properties-changed", self._on_props_changed)
            self._proxy.connect("notify::g-name-owner", self._on_owner_changed)
            self._refresh_state()
            self._ready.set()
            self._loop.run()
        except Exception as exc:
            log.warning("D-Bus bridge failed: %s", exc)
            self._ready.set()

    def _refresh_state(self) -> None:
        if self._proxy is None:
            return
        if self._proxy.get_name_owner() is None:
            self._state = "offline"
            return
        val = self._proxy.get_cached_property("State")
        if val is not None:
            self._state = str(val.unpack())

    def _on_owner_changed(self, _proxy: Any, _pspec: Any) -> None:
        self._refresh_state()

    def _on_props_changed(self, _proxy: Any, changed: GLib.Variant, _invalidated: Any) -> None:
        try:
            props = changed.unpack()
            if "State" in props:
                self._state = str(props["State"])
        except Exception:
            pass

    def toggle(self) -> bool:
        """Ask Myna to start or stop dictation immediately."""
        if self._proxy is not None and self._proxy.get_name_owner() is not None:
            try:
                self._proxy.call_sync("Toggle", None, Gio.DBusCallFlags.NONE, 1000, None)
                return True
            except Exception as exc:
                log.debug("D-Bus Toggle() failed: %s", exc)

        # Fallback if D-Bus proxy isn't active
        for cmd in (["/snap/bin/myna.toggle"], ["snap", "run", "myna.toggle"]):
            if os.path.exists(cmd[0]) or cmd[0] == "snap":
                try:
                    subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True
                except Exception:
                    continue
        return False


class Notifier:
    """Safe desktop notification wrapper using libnotify."""

    def __init__(self) -> None:
        self._ok = False
        with contextlib.suppress(Exception):
            self._ok = bool(Notify.init(APP_NAME))

    def send(self, title: str, body: str = "") -> None:
        if not self._ok:
            return
        try:
            n = Notify.Notification.new(title, body, APP_ID)
            n.set_timeout(2500)
            n.show()
        except Exception:
            pass


class TriggerController:
    """Implements double-tap detection vs instant pass-through to Myna Toggle()."""

    def __init__(
        self,
        *,
        get_config: Callable[[], CompanionConfig],
        get_myna_state: Callable[[], str],
        toggle_myna: Callable[[], bool],
        on_double_tap: Callable[[], asyncio.Future[Any] | Any],
        has_selection: Callable[[], bool] = lambda: bool(read_primary_selection()),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_config = get_config
        self._get_myna_state = get_myna_state
        self._toggle_myna = toggle_myna
        self._on_double_tap = on_double_tap
        self._has_selection = has_selection
        self._clock = clock
        self._last_utterance: UtteranceSnapshot | None = None
        self._pending_timer: asyncio.TimerHandle | None = None

    @property
    def last_utterance(self) -> UtteranceSnapshot | None:
        return self._last_utterance

    def record_utterance(self, entry: HistoryEntry, text: str) -> None:
        self._last_utterance = UtteranceSnapshot(
            history_id=entry.id,
            raw_text=entry.raw_text,
            current_text=text,
            completed_at=self._clock(),
            rewritten=entry.rewritten_text is not None,
        )

    def update_current_text(self, text: str, *, rewritten: bool) -> None:
        if self._last_utterance is not None:
            self._last_utterance.current_text = text
            self._last_utterance.rewritten = rewritten
            self._last_utterance.completed_at = self._clock()

    def _can_rewrite_now(self, cfg: CompanionConfig) -> bool:
        if cfg.rewrite.mode != "double_tap":
            return False
        if self._last_utterance is not None:
            age = self._clock() - self._last_utterance.completed_at
            if age <= cfg.rewrite.rewrite_window_s and self._last_utterance.current_text.strip():
                return True
        if cfg.rewrite.rewrite_selection_fallback and self._has_selection():
            return True
        return False

    async def handle_trigger(self) -> str:
        cfg = self._get_config()
        state = self._get_myna_state()

        # Always stop active recording/loading immediately with zero added latency.
        if state not in ("idle", "offline", "unknown"):
            if self._pending_timer is not None:
                self._pending_timer.cancel()
                self._pending_timer = None
            self._toggle_myna()
            return "toggled_stop"

        # Second tap inside the double-tap window -> rewrite instead of starting dictation!
        if self._pending_timer is not None:
            self._pending_timer.cancel()
            self._pending_timer = None
            asyncio.create_task(self._invoke_double_tap())
            return "double_tap_rewrite"

        if not self._can_rewrite_now(cfg):
            self._toggle_myna()
            return "toggled_start"

        loop = asyncio.get_running_loop()
        delay_s = cfg.rewrite.double_tap_ms / 1000.0

        def on_timeout() -> None:
            self._pending_timer = None
            self._toggle_myna()

        self._pending_timer = loop.call_later(delay_s, on_timeout)
        return "armed_double_tap"

    async def _invoke_double_tap(self) -> None:
        res = self._on_double_tap()
        if asyncio.iscoroutine(res):
            await res


class CompanionDaemon:
    """Coordinates backend proxy, D-Bus bridge, text replacer, LLM rewriter, TTS, and RPC."""

    def __init__(self) -> None:
        self.cfg = load_config()
        self.history = HistoryStore(max_entries=self.cfg.history.max_entries)
        self.rewrite_engine = RewriteEngine()
        self.tts_engine = GoogleTtsEngine()
        self.replacer = TextReplacer()
        self.dbus = MynaDbusBridge()
        self.notifier = Notifier()
        self.rewrite_in_progress = False
        self._rewrite_lock = asyncio.Lock()

        self.trigger = TriggerController(
            get_config=lambda: self.cfg,
            get_myna_state=lambda: self.dbus.state,
            toggle_myna=self.dbus.toggle,
            on_double_tap=self.rewrite_latest_or_selection,
        )
        self.proxy = MynaBackendProxy(
            get_config=lambda: self.cfg,
            history=self.history,
            rewrite_engine=self.rewrite_engine,
            on_utterance=self._on_proxy_utterance,
            on_notice=lambda title, body: self.notifier.send(title, body),
        )
        self._stop_event = asyncio.Event()

    def reload_config(self) -> None:
        self.cfg = load_config()
        self.history.set_max_entries(self.cfg.history.max_entries)

    def _on_proxy_utterance(self, entry: HistoryEntry, final_text: str) -> None:
        self.trigger.record_utterance(entry, final_text)
        if entry.rewritten_text and self.cfg.tts.enabled and self.cfg.tts.auto_speak_rewritten:
            asyncio.create_task(self.speak_text(final_text))

    async def rewrite_latest_or_selection(
        self,
        profile_id: str | None = None,
        *,
        force_selection: bool = False,
    ) -> dict[str, Any]:
        async with self._rewrite_lock:
            self.rewrite_in_progress = True
            try:
                cfg = self.cfg
                snap = self.trigger.last_utterance
                age = (
                    (time.monotonic() - snap.completed_at)
                    if snap is not None
                    else float("inf")
                )

                use_last = (
                    not force_selection
                    and snap is not None
                    and age <= cfg.rewrite.rewrite_window_s
                    and bool(snap.current_text.strip())
                )

                selection_text = ""
                if force_selection or (not use_last and cfg.rewrite.rewrite_selection_fallback):
                    selection_text = read_primary_selection()

                if not use_last and not selection_text:
                    return {"ok": False, "error": "No recent dictation or selection to rewrite"}

                source_text = snap.current_text if use_last else selection_text  # type: ignore[union-attr]
                profile = cfg.profile_by_id(profile_id)
                vocab = (
                    read_myna_settings().vocabulary
                    if cfg.rewrite.include_myna_vocabulary
                    else ()
                )
                api_key = get_secret(
                    SERVICE_GOOGLE if cfg.llm.provider == "google" else SERVICE_OPENAI
                )

                res = await self.rewrite_engine.rewrite(
                    source_text,
                    profile=profile,
                    llm_cfg=cfg.llm,
                    api_key=api_key,
                    vocabulary=vocab,
                )

                loop = asyncio.get_running_loop()
                if use_last and snap is not None:
                    ok, detail = await loop.run_in_executor(
                        None,
                        self.replacer.replace_in_place,
                        source_text,
                        res.text,
                        cfg.rewrite,
                    )
                    if not ok:
                        self.notifier.send("Rewrite ready on clipboard", detail)
                        return {"ok": False, "error": detail, "text": res.text}

                    self.trigger.update_current_text(res.text, rewritten=True)
                    if cfg.history.enabled:
                        self.history.update_rewrite(
                            snap.history_id,
                            rewritten_text=res.text,
                            profile_id=profile.id,
                            profile_name=profile.name,
                            llm_provider=res.provider,
                            llm_model=res.model,
                            rewrite_latency_ms=res.latency_ms,
                        )
                else:
                    ok, detail = await loop.run_in_executor(
                        None,
                        self.replacer.inject_text,
                        res.text,
                        cfg.rewrite,
                    )
                    if not ok:
                        return {"ok": False, "error": "Injection failed"}
                    if cfg.history.enabled:
                        self.history.add_entry(
                            stt_engine="selection",
                            raw_text=source_text,
                            rewritten_text=res.text,
                            profile_id=profile.id,
                            profile_name=profile.name,
                            llm_provider=res.provider,
                            llm_model=res.model,
                            rewrite_latency_ms=res.latency_ms,
                            mode="selection",
                        )

                if cfg.rewrite.notify_on_rewrite:
                    self.notifier.send(
                        f"Rewritten ({profile.name})",
                        f"{res.latency_ms} ms · {res.model}",
                    )
                if cfg.tts.enabled and cfg.tts.auto_speak_rewritten:
                    asyncio.create_task(self.speak_text(res.text))
                return {
                    "ok": True,
                    "text": res.text,
                    "latency_ms": res.latency_ms,
                    "profile": profile.name,
                }
            except Exception as exc:
                log.warning("Rewrite failed: %s", exc)
                self.notifier.send("Rewrite failed", str(exc))
                return {"ok": False, "error": str(exc)}
            finally:
                self.rewrite_in_progress = False

    async def speak_text(self, text: str) -> dict[str, Any]:
        if not self.cfg.tts.enabled:
            return {"ok": False, "error": "TTS is disabled"}
        api_key = get_secret(SERVICE_GOOGLE)
        try:
            await self.tts_engine.speak(text, api_key=api_key, tts_cfg=self.cfg.tts)
            return {"ok": True}
        except Exception as exc:
            log.warning("TTS playback failed: %s", exc)
            self.notifier.send("Google TTS failed", str(exc))
            return {"ok": False, "error": str(exc)}

    async def handle_rpc(self, req: dict[str, Any]) -> dict[str, Any]:
        action = str(req.get("action") or "")

        if action == "trigger":
            outcome = await self.trigger.handle_trigger()
            return {"ok": True, "outcome": outcome}

        if action == "rewrite_selection":
            profile_id = req.get("profile_id")
            return await self.rewrite_latest_or_selection(
                profile_id=profile_id, force_selection=True
            )

        if action == "speak_selection":
            text = read_primary_selection()
            if not text:
                return {"ok": False, "error": "No highlighted selection"}
            asyncio.create_task(self.speak_text(text))
            return {"ok": True}

        if action == "speak_text":
            text = str(req.get("text") or "").strip()
            if not text:
                return {"ok": False, "error": "Empty text"}
            asyncio.create_task(self.speak_text(text))
            return {"ok": True}

        if action == "stop_tts":
            await self.tts_engine.stop()
            return {"ok": True}

        if action == "reload_config":
            self.reload_config()
            return {"ok": True}

        if action == "rewrite_text":
            text = str(req.get("text") or "").strip()
            profile = self.cfg.profile_by_id(req.get("profile_id"))
            vocab = (
                read_myna_settings().vocabulary if self.cfg.rewrite.include_myna_vocabulary else ()
            )
            api_key = get_secret(
                SERVICE_GOOGLE if self.cfg.llm.provider == "google" else SERVICE_OPENAI
            )
            try:
                res = await self.rewrite_engine.rewrite(
                    text,
                    profile=profile,
                    llm_cfg=self.cfg.llm,
                    api_key=api_key,
                    vocabulary=vocab,
                )
                return {
                    "ok": True,
                    "text": res.text,
                    "latency_ms": res.latency_ms,
                    "provider": res.provider,
                    "model": res.model,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if action == "rewrite_history_entry":
            entry_id = int(req.get("entry_id") or 0)
            entry = self.history.get_entry(entry_id)
            if entry is None:
                return {"ok": False, "error": "History entry not found"}
            profile = self.cfg.profile_by_id(req.get("profile_id"))
            vocab = (
                read_myna_settings().vocabulary if self.cfg.rewrite.include_myna_vocabulary else ()
            )
            api_key = get_secret(
                SERVICE_GOOGLE if self.cfg.llm.provider == "google" else SERVICE_OPENAI
            )
            try:
                res = await self.rewrite_engine.rewrite(
                    entry.raw_text,
                    profile=profile,
                    llm_cfg=self.cfg.llm,
                    api_key=api_key,
                    vocabulary=vocab,
                )
                updated = self.history.update_rewrite(
                    entry.id,
                    rewritten_text=res.text,
                    profile_id=profile.id,
                    profile_name=profile.name,
                    llm_provider=res.provider,
                    llm_model=res.model,
                    rewrite_latency_ms=res.latency_ms,
                )
                return {"ok": True, "entry": asdict(updated) if updated else None}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if action == "test_llm":
            api_key = get_secret(
                SERVICE_GOOGLE if self.cfg.llm.provider == "google" else SERVICE_OPENAI
            )
            ok, detail, latency_ms = await self.rewrite_engine.test_connection(
                self.cfg.llm, api_key
            )
            return {"ok": ok, "detail": detail, "latency_ms": latency_ms}

        if action == "test_stt":
            api_key = get_secret(SERVICE_GOOGLE)
            ok, detail = await test_google_stt_connection(api_key, self.cfg.stt.google_model)
            return {"ok": ok, "detail": detail}

        if action == "status":
            local_path, local_name = self.proxy.resolve_local_provider()
            myna_settings = read_myna_settings()
            google_key = bool(get_secret(SERVICE_GOOGLE))
            openai_key = bool(get_secret(SERVICE_OPENAI))
            return {
                "ok": True,
                "daemon_pid": os.getpid(),
                "myna_state": self.dbus.state,
                "rewrite_mode": self.cfg.rewrite.mode,
                "active_profile": self.cfg.active_profile().id,
                "active_profile_name": self.cfg.active_profile().name,
                "online_stt_enabled": self.cfg.stt.online_enabled,
                "online_stt_active": self.cfg.stt.online_enabled and google_key,
                "google_stt_model": self.cfg.stt.google_model,
                "llm_provider": self.cfg.llm.provider,
                "llm_model": (
                    self.cfg.llm.google_model
                    if self.cfg.llm.provider == "google"
                    else self.cfg.llm.openai_model
                ),
                "tts_enabled": self.cfg.tts.enabled,
                "tts_model": self.cfg.tts.model,
                "tts_voice": self.cfg.tts.voice,
                "local_backend": local_name,
                "local_socket": str(local_path) if local_path else None,
                "last_stt_engine": self.proxy.last_stt_engine,
                "vocabulary_count": len(myna_settings.vocabulary),
                "uinput_ready": self.replacer.keyboard.is_ready,
                "google_key_configured": google_key,
                "openai_key_configured": openai_key,
                "rewrite_in_progress": self.rewrite_in_progress,
            }

        return {"ok": False, "error": f"Unknown action: {action!r}"}

    async def _serve_control_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8"))
            resp = await self.handle_rpc(req)
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        try:
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def run(self) -> None:
        self.dbus.start()
        self.replacer.start()

        CONTROL_SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
        if CONTROL_SOCKET_PATH.exists():
            with contextlib.suppress(OSError):
                CONTROL_SOCKET_PATH.unlink()

        control_server = await asyncio.start_unix_server(
            self._serve_control_client, path=str(CONTROL_SOCKET_PATH)
        )
        os.chmod(CONTROL_SOCKET_PATH, 0o600)

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop_event.set)

        try:
            async with self.proxy.serve(PROXY_SOCKET_PATH, use_systemd_fd=True):
                log.info(
                    "myna-companiond ready (proxy=%s, control=%s)",
                    PROXY_SOCKET_PATH,
                    CONTROL_SOCKET_PATH,
                )
                await self._stop_event.wait()
        finally:
            control_server.close()
            await control_server.wait_closed()
            with contextlib.suppress(OSError):
                CONTROL_SOCKET_PATH.unlink()
            await self.tts_engine.stop()
            self.replacer.stop()
            self.dbus.stop()


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("MYNA_COMPANION_LOG", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    daemon = CompanionDaemon()
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
