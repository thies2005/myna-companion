"""System & Diagnostics tab: update-safe proxy toggle, Wayland injection, and diagnostics."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from myna_companion import system_integration as sysint
from myna_companion.config import INJECT_METHODS
from myna_companion.ui import make_action_row, make_combo_row

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow


class SystemPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="System",
            icon_name="dialog-information-symbolic",
        )
        self._win = win
        self._syncing = True
        self._proxy_busy = False
        self._shortcut_busy = False

        # 1. Myna integration (update-safe)
        integ_group = Adw.PreferencesGroup(
            title="Myna integration (update-safe)",
            description="No Myna snap or PPA files are modified — system updates continue automatically.",
        )
        self.add(integ_group)

        self._pkg_row = make_action_row(
            "Upstream Myna packages",
            "Checking installed packages…",
        )
        open_myna_btn = Gtk.Button(label="Myna Settings", valign=Gtk.Align.CENTER)
        open_myna_btn.connect("clicked", lambda _b: win.launch_myna_config())
        self._pkg_row.add_suffix(open_myna_btn)
        integ_group.add(self._pkg_row)

        self._proxy_btn = Gtk.Button(label="Bypass", valign=Gtk.Align.CENTER)
        self._proxy_btn.connect("clicked", self._on_toggle_proxy)
        self._proxy_row = make_action_row(
            "Backend socket proxy",
            "Inspecting systemd drop-in…",
        )
        self._proxy_row.add_suffix(self._proxy_btn)
        integ_group.add(self._proxy_row)

        self._shortcut_btn = Gtk.Button(label="Restore stock", valign=Gtk.Align.CENTER)
        self._shortcut_btn.connect("clicked", self._on_toggle_shortcut)
        self._shortcut_row = make_action_row(
            "GNOME shortcut hook",
            "Inspecting shortcut…",
        )
        self._shortcut_row.add_suffix(self._shortcut_btn)
        integ_group.add(self._shortcut_row)

        # 2. Wayland text replacement settings
        inj_group = Adw.PreferencesGroup(title="Wayland text replacement")
        self.add(inj_group)

        method_store = Gtk.StringList.new(["IBus CommitText (recommended)", "Clipboard Paste (Ctrl+V)"])
        self._inject_row = make_combo_row(
            "Text injection method",
            "IBus preserves clipboard history & works in terminals; clipboard paste is fallback",
            model=method_store,
        )
        self._inject_row.set_selected(
            INJECT_METHODS.index(win.cfg.rewrite.inject_method)
            if win.cfg.rewrite.inject_method in INJECT_METHODS
            else 0
        )
        self._inject_row.connect("notify::selected", self._on_inject_changed)
        inj_group.add(self._inject_row)

        self._delay_row = Adw.SpinRow.new_with_range(1, 20, 1)
        self._delay_row.set_title("Backspace delay (ms)")
        self._delay_row.set_subtitle("Increase slightly if fast apps drop characters during erasure")
        self._delay_row.set_value(win.cfg.rewrite.backspace_delay_ms)
        self._delay_row.connect("notify::value", self._on_inject_changed)
        inj_group.add(self._delay_row)

        # 3. Diagnostics viewer (mirrors myna-config DiagnosticsPage)
        diag_hdr = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        refresh_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Refresh diagnostics"])
        refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy diagnostics")
        copy_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Copy diagnostics"])
        copy_btn.connect("clicked", self._on_copy_diag)
        diag_hdr.append(refresh_btn)
        diag_hdr.append(copy_btn)

        diag_group = Adw.PreferencesGroup(
            title="Diagnostics",
            description="No audio, transcript, or API key is ever included.",
            header_suffix=diag_hdr,
        )
        self.add(diag_group)

        frame = Gtk.Frame()
        self._diag_view = Gtk.TextView(
            editable=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=10,
            bottom_margin=10,
            left_margin=10,
            right_margin=10,
        )
        self._diag_view.update_property(
            [Gtk.AccessibleProperty.LABEL], ["System diagnostics output"]
        )
        scrolled = Gtk.ScrolledWindow(min_content_height=220)
        scrolled.set_child(self._diag_view)
        frame.set_child(scrolled)
        diag_group.add(frame)

        self._syncing = False
        self.refresh_all()

    def sync_from_config(self) -> None:
        cfg = self._win.cfg
        self._syncing = True
        try:
            self._inject_row.set_selected(
                INJECT_METHODS.index(cfg.rewrite.inject_method)
                if cfg.rewrite.inject_method in INJECT_METHODS
                else 0
            )
            self._delay_row.set_value(cfg.rewrite.backspace_delay_ms)
        finally:
            self._syncing = False
        self.refresh_all()

    def refresh_all(self) -> None:
        # Snapshot daemon status on the GTK main thread before passing to worker thread.
        status_snapshot = dict(self._win._last_status) if self._win._last_status else None

        def worker() -> None:
            try:
                pkgs = sysint.get_system_packages_summary()
            except Exception:
                pkgs = {"myna_config_deb": "unknown"}
            try:
                proxy_on = sysint.is_proxy_dropin_enabled()
            except Exception:
                proxy_on = False
            try:
                kb = sysint.get_shortcut_status()
            except Exception:
                kb = None
            try:
                report = sysint.collect_diagnostics(status_snapshot)
            except Exception as exc:
                report = f"Diagnostics error: {exc}"
            GLib.idle_add(self._apply_refresh, pkgs, proxy_on, kb, report)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_refresh(
        self,
        pkgs: dict[str, Any],
        proxy_on: bool,
        kb: Any,
        report: str,
    ) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        self._pkg_row.set_subtitle(
            f"myna-config {pkgs.get('myna_config_deb', 'unknown')} · myna & myna-parakeet snaps untouched"
        )
        self._proxy_row.set_subtitle(
            "Active via MYNA_BACKEND_SOCKET user systemd drop-in"
            if proxy_on
            else "Bypassed — Myna connects directly to local provider"
        )
        self._proxy_btn.set_label("Bypass" if proxy_on else "Enable proxy")
        self._proxy_btn.set_sensitive(not self._proxy_busy)

        if kb is None:
            self._shortcut_row.set_subtitle("No Myna GNOME custom keybinding found")
            self._shortcut_btn.set_sensitive(False)
        else:
            self._shortcut_btn.set_sensitive(not self._shortcut_busy)
            state_lbl = "Hooked (double-tap ready)" if kb.hooked else "Stock Myna"
            self._shortcut_row.set_subtitle(f"{kb.binding} · {state_lbl}")
            self._shortcut_btn.set_label("Restore stock" if kb.hooked else "Hook shortcut")

        self._diag_view.get_buffer().set_text(report)
        return False

    def _on_toggle_proxy(self, _btn: Gtk.Button) -> None:
        if self._proxy_busy:
            return
        self._proxy_busy = True
        self._proxy_btn.set_sensitive(False)

        def worker() -> None:
            try:
                enable = not sysint.is_proxy_dropin_enabled()
                if enable:
                    sysint.enable_proxy_dropin()
                    msg = "Companion proxy enabled"
                else:
                    sysint.bypass_proxy_dropin()
                    msg = "Companion proxy bypassed"
            except Exception as exc:
                msg = f"Proxy toggle failed: {exc}"

            def done() -> bool:
                self._proxy_busy = False
                if getattr(self._win, "_closed", False):
                    return False
                self._win.show_toast(msg)
                self.refresh_all()
                self._win.refresh_status()
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_toggle_shortcut(self, _btn: Gtk.Button) -> None:
        if self._shortcut_busy:
            return
        self._shortcut_busy = True
        self._shortcut_btn.set_sensitive(False)

        def worker() -> None:
            try:
                kb = sysint.get_shortcut_status()
                if kb is None:
                    msg = "No Myna GNOME custom keybinding found"
                elif kb.hooked:
                    sysint.restore_gnome_shortcut()
                    msg = "Restored stock Myna shortcut"
                else:
                    sysint.hook_gnome_shortcut()
                    msg = "Hooked GNOME shortcut to Myna Companion"
            except Exception as exc:
                msg = f"Shortcut toggle failed: {exc}"

            def done() -> bool:
                self._shortcut_busy = False
                if getattr(self._win, "_closed", False):
                    return False
                self._win.show_toast(msg)
                self.refresh_all()
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_inject_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        sel = self._inject_row.get_selected()
        if 0 <= sel < len(INJECT_METHODS):
            self._win.cfg.rewrite.inject_method = INJECT_METHODS[sel]
        self._win.cfg.rewrite.backspace_delay_ms = int(self._delay_row.get_value())
        self._win.save_and_reload()

    def _on_copy_diag(self, _btn: Gtk.Button) -> None:
        buf = self._diag_view.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        if display := Gdk.Display.get_default():
            display.get_clipboard().set(txt)
            self._win.show_toast("Diagnostics copied to clipboard")
