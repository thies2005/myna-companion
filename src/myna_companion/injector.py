"""Wayland-safe text erasure (/dev/uinput BackSpace) and injection (IBus + clipboard fallback)."""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import struct
import subprocess
import threading
import time
import unicodedata

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

try:
    gi.require_version("IBus", "1.0")
    from gi.repository import IBus  # noqa: E402
except (ImportError, ValueError):
    IBus = None  # type: ignore[assignment]

from myna_companion.config import RewriteConfig

log = logging.getLogger(__name__)

# Linux input-event-codes.h & uinput.h constants
_EV_SYN = 0x00
_EV_KEY = 0x01
_SYN_REPORT = 0x00

KEY_BACKSPACE = 14
KEY_LEFTCTRL = 29
KEY_LEFTSHIFT = 42
KEY_C = 46
KEY_V = 47

_UI_DEV_CREATE = 0x5501
_UI_DEV_DESTROY = 0x5502
_UI_DEV_SETUP = 0x405C5503
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565
_BUS_VIRTUAL = 0x06

_SUPPORTED_KEYS = (KEY_BACKSPACE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_C, KEY_V)


def _is_regional_indicator(cp: int) -> bool:
    return 0x1F1E6 <= cp <= 0x1F1FF


def _is_skin_tone_modifier(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF


def grapheme_count(text: str) -> int:
    """Count user-perceived grapheme clusters (accurate BackSpace count for editors/terminals).

    Handles NFC normalization, combining marks (Mn/Me), variation selectors (FE00-FE0F),
    Fitzpatrick skin-tone modifiers (1F3FB-1F3FF), Zero-Width Joiner (ZWJ) emoji sequences,
    and regional indicator flag pairs (1F1E6-1F1FF).
    """
    if not text:
        return 0
    s = unicodedata.normalize("NFC", text)
    count = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        # CRLF is a single Enter keystroke
        if ch == "\r" and i + 1 < n and s[i + 1] == "\n":
            count += 1
            i += 2
            continue
        cp0 = ord(ch)
        count += 1
        i += 1
        # Regional indicator pair (e.g., flag emoji) forms a single grapheme cluster
        if _is_regional_indicator(cp0) and i < n and _is_regional_indicator(ord(s[i])):
            i += 1
            continue
        # Consume trailing combining marks, variation selectors, skin-tone modifiers, and ZWJ chains
        while i < n:
            nxt = s[i]
            cat = unicodedata.category(nxt)
            cp = ord(nxt)
            if (
                cat in ("Mn", "Me")
                or 0xFE00 <= cp <= 0xFE0F
                or 0xE0100 <= cp <= 0xE01EF
                or _is_skin_tone_modifier(cp)
            ):
                i += 1
                continue
            if cp == 0x200D and i + 1 < n:  # ZWJ joins next codepoint into same cluster
                i += 2
                continue
            break
    return count


class UinputKeyboard:
    """Persistent /dev/uinput virtual keyboard to avoid device attach latency on rewrite."""

    def __init__(self, device_name: bytes = b"Myna Companion Virtual Keyboard") -> None:
        self._device_name = device_name[:79]
        self._fd: int | None = None
        self._lock = threading.Lock()
        self._ready = False

    @property
    def is_ready(self) -> bool:
        return self._ready

    def start(self) -> bool:
        with self._lock:
            if self._fd is not None:
                return True
            try:
                fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
                fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
                for key in _SUPPORTED_KEYS:
                    fcntl.ioctl(fd, _UI_SET_KEYBIT, key)
                setup = struct.pack(
                    "@HHHH80sI",
                    _BUS_VIRTUAL,
                    0x1209,
                    0x4D59,
                    1,
                    self._device_name.ljust(80, b"\x00"),
                    0,
                )
                fcntl.ioctl(fd, _UI_DEV_SETUP, setup)
                fcntl.ioctl(fd, _UI_DEV_CREATE)
                self._fd = fd
                self._ready = True
                log.info("Persistent /dev/uinput virtual keyboard created")
                return True
            except Exception as exc:
                log.warning("Could not open /dev/uinput (%s); will use ydotool fallback", exc)
                self._ready = False
                return False

    def stop(self) -> None:
        with self._lock:
            if self._fd is not None:
                try:
                    fcntl.ioctl(self._fd, _UI_DEV_DESTROY)
                except OSError:
                    pass
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
                self._ready = False

    def _emit(self, fd: int, ev_type: int, code: int, value: int) -> None:
        os.write(fd, struct.pack("@llHHi", 0, 0, ev_type, code, value))

    def _tap_key(self, fd: int, keycode: int) -> None:
        self._emit(fd, _EV_KEY, keycode, 1)
        self._emit(fd, _EV_SYN, _SYN_REPORT, 0)
        self._emit(fd, _EV_KEY, keycode, 0)
        self._emit(fd, _EV_SYN, _SYN_REPORT, 0)

    def send_backspaces(self, count: int, delay_ms: int = 3) -> bool:
        if count <= 0:
            return True
        with self._lock:
            if self._fd is None:
                return self._ydotool_backspaces(count, delay_ms)
            try:
                delay_s = max(0.001, delay_ms / 1000.0)
                for idx in range(count):
                    self._tap_key(self._fd, KEY_BACKSPACE)
                    if idx + 1 < count:
                        time.sleep(delay_s)
                return True
            except OSError as exc:
                log.warning("uinput backspace write failed: %s", exc)
                return self._ydotool_backspaces(count, delay_ms)

    def send_chord(self, keys: tuple[int, ...], hold_s: float = 0.03) -> bool:
        with self._lock:
            if self._fd is None:
                return self._ydotool_chord(keys)
            try:
                for k in keys:
                    self._emit(self._fd, _EV_KEY, k, 1)
                self._emit(self._fd, _EV_SYN, _SYN_REPORT, 0)
                time.sleep(hold_s)
                for k in reversed(keys):
                    self._emit(self._fd, _EV_KEY, k, 0)
                self._emit(self._fd, _EV_SYN, _SYN_REPORT, 0)
                return True
            except OSError as exc:
                log.warning("uinput chord write failed: %s", exc)
                return self._ydotool_chord(keys)

    @staticmethod
    def _ydotool_backspaces(count: int, delay_ms: int) -> bool:
        ydotool = shutil.which("ydotool")
        if not ydotool:
            return False
        args = [ydotool, "key", "-d", str(max(1, delay_ms))]
        # Batch to stay well under argv limits
        batch = 100
        for start in range(0, count, batch):
            chunk = min(batch, count - start)
            tokens = [f"{KEY_BACKSPACE}:1", f"{KEY_BACKSPACE}:0"] * chunk
            res = subprocess.run([*args, *tokens], capture_output=True, timeout=10)
            if res.returncode != 0:
                log.warning("ydotool backspace failed: %s", res.stderr.decode("utf-8", "replace"))
                return False
        return True

    @staticmethod
    def _ydotool_chord(keys: tuple[int, ...]) -> bool:
        ydotool = shutil.which("ydotool")
        if not ydotool:
            return False
        tokens = [f"{k}:1" for k in keys] + [f"{k}:0" for k in reversed(keys)]
        res = subprocess.run([ydotool, "key", *tokens], capture_output=True, timeout=5)
        return res.returncode == 0


if IBus is not None:

    class _CompanionIbusEngine(IBus.Engine):
        __gtype_name__ = "MynaCompanionIbusEngine"

        def __init__(self, focus_event: threading.Event, state_box: dict[str, object]) -> None:
            super().__init__(has_focus_id=True)
            self._focus_event = focus_event
            self._state_box = state_box

        def do_focus_in(self) -> None:
            self._state_box["engine"] = self
            self._focus_event.set()

        def do_focus_in_id(self, object_path: str, client: str) -> None:
            self._state_box["engine"] = self
            self._focus_event.set()

        def do_focus_out(self) -> None:
            self._focus_event.clear()

        def do_focus_out_id(self, object_path: str) -> None:
            self._focus_event.clear()

else:
    _CompanionIbusEngine = None  # type: ignore[assignment,misc]


class IbusCommitter:
    """Commits arbitrary Unicode text into the focused Wayland/X11 field via IBus."""

    ENGINE_NAME = "myna-companion"
    COMPONENT_NAME = "com.myna.Companion"

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._ctx: GLib.MainContext | None = None
        self._loop: GLib.MainLoop | None = None
        self._bus: IBus.Bus | None = None
        self._factory: IBus.Factory | None = None
        self._ready = threading.Event()
        self._focus_event = threading.Event()
        self._state_box: dict[str, object] = {"engine": None}
        self._op_lock = threading.Lock()
        self._init_ok = False

    def _invoke(self, fn: object) -> None:
        ctx = self._ctx
        if ctx is not None:
            ctx.invoke_full(GLib.PRIORITY_DEFAULT, fn)  # type: ignore[arg-type]
        else:
            GLib.idle_add(fn)  # type: ignore[arg-type]

    def start(self) -> bool:
        if IBus is None:
            log.warning("IBus GI typelib not available; falling back to clipboard injection")
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._init_ok
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ibus-committer", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._init_ok

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            def _quit() -> bool:
                loop.quit()
                return False

            self._invoke(_quit)

    def _run_loop(self) -> None:
        ctx = GLib.MainContext.new()
        self._ctx = ctx
        ctx.push_thread_default()
        try:
            IBus.init()
            bus = IBus.Bus()
            if not bus.is_connected():
                log.warning("IBus daemon is not connected")
                self._ready.set()
                return

            factory = IBus.Factory.new(bus.get_connection())

            def on_create_engine(_factory: IBus.Factory, engine_name: str) -> IBus.Engine | None:
                if engine_name != self.ENGINE_NAME:
                    return None
                eng = _CompanionIbusEngine(self._focus_event, self._state_box)
                self._state_box["engine"] = eng
                return eng

            factory.connect("create-engine", on_create_engine)

            comp = IBus.Component.new(
                self.COMPONENT_NAME,
                "Myna Companion",
                "0.1.0",
                "MIT",
                "Thies Schülken",
                "",
                "",
                self.ENGINE_NAME,
            )
            desc = IBus.EngineDesc.new(
                self.ENGINE_NAME,
                "Myna Companion",
                "In-place rewrite injector for Myna Companion",
                "en",
                "MIT",
                "Thies Schülken",
                "",
                "us",
            )
            comp.add_engine(desc)
            bus.register_component(comp)
            bus.request_name(self.COMPONENT_NAME, 0)

            self._bus = bus
            self._factory = factory
            self._loop = GLib.MainLoop.new(ctx, False)
            self._init_ok = True
            self._ready.set()
            log.info("IBus companion committer registered")
            self._loop.run()
        except Exception as exc:
            log.warning("IBus committer init failed: %s", exc)
            self._init_ok = False
            self._ready.set()
        finally:
            ctx.pop_thread_default()

    def commit_text(self, text: str, timeout_s: float = 0.5) -> bool:
        if not text:
            return True
        if not self._init_ok and not self.start():
            return False
        bus = self._bus
        if bus is None or not bus.is_connected():
            return False

        with self._op_lock:
            prev_name: str | None = None
            try:
                ge = bus.get_global_engine()
                if ge is not None:
                    prev_name = ge.get_name()
            except Exception:
                prev_name = None

            self._focus_event.clear()
            done_evt = threading.Event()
            ok_box = [False]

            def switch_on_loop() -> bool:
                try:
                    ok_box[0] = bool(bus.set_global_engine(self.ENGINE_NAME))
                except Exception as exc:
                    log.debug("set_global_engine failed: %s", exc)
                    ok_box[0] = False
                done_evt.set()
                return False

            self._invoke(switch_on_loop)
            done_evt.wait(timeout=0.5)
            if not ok_box[0]:
                return False

            try:
                # Wait briefly for GNOME/Wayland to hand focus to our transient engine
                self._focus_event.wait(timeout=timeout_s)
                eng = self._state_box.get("engine")
                if eng is None:
                    return False

                commit_done = threading.Event()
                commit_ok = [False]

                def do_commit() -> bool:
                    try:
                        ibus_txt = IBus.Text.new_from_string(text)
                        eng.commit_text(ibus_txt)  # type: ignore[attr-defined]
                        commit_ok[0] = True
                    except Exception as exc:
                        log.warning("IBus commit_text failed: %s", exc)
                        commit_ok[0] = False
                    commit_done.set()
                    return False

                self._invoke(do_commit)
                commit_done.wait(timeout=0.5)
                if commit_ok[0]:
                    time.sleep(0.04)
                return commit_ok[0]
            finally:
                if prev_name and prev_name != self.ENGINE_NAME:
                    restore_done = threading.Event()

                    def restore_engine() -> bool:
                        try:
                            bus.set_global_engine(prev_name)
                        except Exception as exc:
                            log.warning("Failed to restore IBus engine %s: %s", prev_name, exc)
                        restore_done.set()
                        return False

                    self._invoke(restore_engine)
                    restore_done.wait(timeout=0.5)


def read_primary_selection(timeout_s: float = 0.5) -> str:
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return ""
    try:
        res = subprocess.run(
            [wl_paste, "--primary", "--no-newline"],
            capture_output=True,
            timeout=timeout_s,
        )
        if res.returncode == 0:
            return res.stdout.decode("utf-8", "replace").strip()
    except Exception:
        pass
    return ""


def read_clipboard_bytes(timeout_s: float = 0.5) -> bytes | None:
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return None
    try:
        res = subprocess.run([wl_paste, "--no-newline"], capture_output=True, timeout=timeout_s)
        if res.returncode == 0:
            return res.stdout
    except Exception:
        pass
    return None


def write_clipboard_bytes(data: bytes, timeout_s: float = 0.8) -> bool:
    wl_copy = shutil.which("wl-copy")
    if not wl_copy:
        return False
    try:
        proc = subprocess.Popen(
            [wl_copy],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.close()
        # wl-copy forks into background to serve Wayland selection; reap parent to avoid zombies.
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            threading.Thread(
                target=lambda p=proc: p.wait(), name="reap-wl-copy", daemon=True
            ).start()
        time.sleep(0.06)
        return True
    except Exception:
        return False


class TextReplacer:
    """Combines persistent /dev/uinput erasure, IBus commit, and clipboard paste fallback."""

    def __init__(self) -> None:
        self.keyboard = UinputKeyboard()
        self.ibus = IbusCommitter()

    def start(self) -> None:
        self.keyboard.start()
        self.ibus.start()

    def stop(self) -> None:
        self.ibus.stop()
        self.keyboard.stop()

    def inject_text(self, text: str, cfg: RewriteConfig) -> tuple[bool, str]:
        """Inject text into the focused field via configured method (with fallback).

        Returns (ok, method_used).
        """
        if cfg.inject_method == "ibus":
            if self.ibus.commit_text(text):
                return True, "ibus"
            log.info("IBus commit unavailable for focused field; falling back to clipboard paste")

        if self._paste_via_clipboard(text):
            return True, "clipboard"
        return False, "none"

    def _paste_via_clipboard(self, text: str) -> bool:
        prev = read_clipboard_bytes()
        if not write_clipboard_bytes(text.encode("utf-8")):
            return False
        time.sleep(0.04)
        pasted = self.keyboard.send_chord((KEY_LEFTCTRL, KEY_V))
        if not pasted:
            if prev is not None:
                write_clipboard_bytes(prev)
            return False
        if prev is not None:
            def restore() -> None:
                time.sleep(0.32)
                write_clipboard_bytes(prev)

            threading.Thread(target=restore, daemon=True).start()
        return True

    def replace_in_place(
        self,
        old_text: str,
        new_text: str,
        cfg: RewriteConfig,
    ) -> tuple[bool, str]:
        """Erase `old_text` with BackSpaces and inject `new_text` cleanly."""
        n_chars = grapheme_count(old_text)
        if n_chars > cfg.max_backspace_chars:
            write_clipboard_bytes(new_text.encode("utf-8"))
            return False, (
                f"Text too long for safe in-place backspace ({n_chars} > {cfg.max_backspace_chars}); "
                "rewritten text copied to clipboard instead."
            )

        if n_chars > 0:
            if not self.keyboard.send_backspaces(n_chars, delay_ms=cfg.backspace_delay_ms):
                write_clipboard_bytes(new_text.encode("utf-8"))
                return False, "Virtual keyboard unavailable; rewritten text copied to clipboard."
            time.sleep(0.045)

        ok, method = self.inject_text(new_text, cfg)
        if not ok:
            write_clipboard_bytes(new_text.encode("utf-8"))
            return False, "Text injection failed; rewritten text copied to clipboard."
        return True, method
