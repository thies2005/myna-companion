"""MainWindow mirroring Canonical myna-config's AdwApplicationWindow layout."""

from __future__ import annotations

import shutil
import subprocess
import threading
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from myna_companion import APP_ID, APP_NAME, __version__
from myna_companion.config import CompanionConfig, load_config, save_config
from myna_companion.history import HistoryStore
from myna_companion.paths import CONFIG_DIR
from myna_companion.trigger import call_daemon
from myna_companion.ui.history_page import HistoryPage
from myna_companion.ui.models_page import ModelsPage
from myna_companion.ui.rewrite_page import RewritePage
from myna_companion.ui.system_page import SystemPage


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(
            application=app,
            title=APP_NAME,
            default_width=900,
            default_height=640,
            width_request=360,
            height_request=300,
        )
        self.cfg: CompanionConfig = load_config()
        self.history_store = HistoryStore(max_entries=self.cfg.history.max_entries)
        self._last_status: dict[str, Any] = {}

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        # Header bar matching myna-config (view switcher centered + status pill left + actions right)
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        self._status_pill = Gtk.Label(label="Checking…")
        self._status_pill.add_css_class("myna-pill-local")
        self._status_pill.set_valign(Gtk.Align.CENTER)
        header.pack_start(self._status_pill)

        self._view_stack = Adw.ViewStack()
        toolbar_view.set_content(self._view_stack)

        self._view_switcher = Adw.ViewSwitcher(
            stack=self._view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(self._view_switcher)

        self._switcher_bar = Adw.ViewSwitcherBar(stack=self._view_stack)
        toolbar_view.add_bottom_bar(self._switcher_bar)

        # Responsive narrow-width breakpoint matching myna-config
        bp = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 560sp")
        )
        bp.add_setter(self._switcher_bar, "reveal", True)
        bp.add_setter(header, "title-widget", Adw.WindowTitle.new(APP_NAME, ""))
        self.add_breakpoint(bp)

        # Header right actions: Launch myna-config + Main menu
        if shutil.which("myna-config"):
            myna_btn = Gtk.Button(
                icon_name="audio-input-microphone-symbolic",
                tooltip_text="Open Myna Settings (myna-config)",
            )
            myna_btn.connect("clicked", lambda _b: self.launch_myna_config())
            header.pack_end(myna_btn)

        menu_model = Gio.Menu()
        menu_model.append("Reload Daemon Config", "win.reload-daemon")
        menu_model.append("Restart Services", "win.restart-services")
        menu_model.append("Open Config Folder", "win.open-config-dir")
        menu_model.append("About Myna Companion", "win.about")

        menu_btn = Gtk.MenuButton(
            primary=True,
            icon_name="open-menu-symbolic",
            tooltip_text="Main Menu",
            menu_model=menu_model,
        )
        header.pack_end(menu_btn)

        self._register_actions()

        # Pages
        self.rewrite_page = RewritePage(self)
        self.models_page = ModelsPage(self)
        self.history_page = HistoryPage(self)
        self.system_page = SystemPage(self)

        p1 = self._view_stack.add_titled_with_icon(
            self.rewrite_page, "rewrite", "Rewrite", "document-edit-symbolic"
        )
        p2 = self._view_stack.add_titled_with_icon(
            self.models_page, "models", "Models", "emblem-system-symbolic"
        )
        p3 = self._view_stack.add_titled_with_icon(
            self.history_page, "history", "History", "document-open-recent-symbolic"
        )
        p4 = self._view_stack.add_titled_with_icon(
            self.system_page, "system", "System", "dialog-information-symbolic"
        )
        _ = (p1, p2, p3, p4)

        self._view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        self.refresh_status()
        GLib.timeout_add_seconds(3, self._periodic_status_tick)

    def _register_actions(self) -> None:
        actions = {
            "reload-daemon": self._action_reload_daemon,
            "restart-services": self._action_restart_services,
            "open-config-dir": self._action_open_config_dir,
            "about": self._action_about,
        }
        for name, cb in actions.items():
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec: Any) -> None:
        name = stack.get_visible_child_name()
        if name == "history":
            self.history_page.refresh()
        elif name == "system":
            self.system_page.refresh_all()

    def show_toast(self, message: str, timeout: int = 3) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(timeout)
        self._toast_overlay.add_toast(toast)

    def save_and_reload(self, *, notify_toast: bool = False) -> None:
        save_config(self.cfg)
        self.history_store.set_max_entries(self.cfg.history.max_entries)

        def worker() -> None:
            try:
                call_daemon("reload_config", timeout_s=2.0)
                if notify_toast:
                    GLib.idle_add(self.show_toast, "Saved & synced with daemon")
            except Exception:
                pass
            GLib.idle_add(self.refresh_status)

        threading.Thread(target=worker, daemon=True).start()

    def run_daemon_call(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
        on_result: Any = None,
    ) -> None:
        def worker() -> None:
            try:
                resp = call_daemon(action, payload=payload, timeout_s=timeout_s)
            except Exception as exc:
                resp = {"ok": False, "error": f"Daemon unreachable: {exc}"}
            if on_result is not None:
                GLib.idle_add(on_result, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _periodic_status_tick(self) -> bool:
        if not self.is_visible():
            return True
        self.refresh_status()
        return True

    def refresh_status(self) -> None:
        def worker() -> None:
            try:
                resp = call_daemon("status", timeout_s=1.5)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            GLib.idle_add(self._apply_status, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_status(self, st: dict[str, Any]) -> bool:
        self._last_status = st
        for cls in ("myna-pill-online", "myna-pill-local", "myna-pill-warn"):
            self._status_pill.remove_css_class(cls)

        if not st.get("ok"):
            self._status_pill.set_label("Daemon Offline")
            self._status_pill.add_css_class("myna-pill-warn")
        elif st.get("online_stt_active"):
            self._status_pill.set_label("Gemini Online")
            self._status_pill.add_css_class("myna-pill-online")
        else:
            self._status_pill.set_label("Local Parakeet")
            self._status_pill.add_css_class("myna-pill-local")

        self.rewrite_page.apply_status(st)
        self.models_page.apply_status(st)
        return False

    def launch_myna_config(self) -> None:
        if path := shutil.which("myna-config"):
            subprocess.Popen([path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            self.show_toast("myna-config is not installed")

    def _action_reload_daemon(self, _act: Any, _param: Any) -> None:
        self.save_and_reload(notify_toast=True)

    def _action_restart_services(self, _act: Any, _param: Any) -> None:
        def worker() -> None:
            res = subprocess.run(
                ["systemctl", "--user", "restart", "myna-companion.service", "snap.myna.myna.service"],
                capture_output=True,
                text=True,
            )
            msg = (
                "Services restarted"
                if res.returncode == 0
                else f"Restart failed: {res.stderr.strip()}"
            )
            GLib.idle_add(self.show_toast, msg)
            GLib.idle_add(self.refresh_status)

        threading.Thread(target=worker, daemon=True).start()

    def _action_open_config_dir(self, _act: Any, _param: Any) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            ["xdg-open", str(CONFIG_DIR)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _action_about(self, _act: Any, _param: Any) -> None:
        about = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=__version__,
            developer_name="Thies Schülken",
            license_type=Gtk.License.MIT_X11,
            website="https://github.com/thies2005/myna-companion",
            comments=(
                "Update-safe companion for Canonical Myna providing double-tap & auto AI "
                "rewriting (Google Gemini & OpenAI-compatible), online Google Gemini STT with "
                "automatic local Parakeet fallback, and Gemini TTS."
            ),
        )
        about.present(self)
