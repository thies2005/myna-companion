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

        # 1. Myna integration (update-safe)
        integ_group = Adw.PreferencesGroup(
            title="Myna integration (update-safe)",
            description="No Myna snap or PPA files are modified — system updates continue automatically.",
        )
        self.add(integ_group)

        pkgs = sysint.get_system_packages_summary()
        self._pkg_row = make_action_row(
            "Upstream Myna packages",
            f"myna-config {pkgs['myna_config_deb']} · myna & myna-parakeet snaps untouched",
        )
        open_myna_btn = Gtk.Button(label="Myna Settings", valign=Gtk.Align.CENTER)
        open_myna_btn.connect("clicked", lambda _b: win.launch_myna_config())
        self._pkg_row.add_suffix(open_myna_btn)
        integ_group.add(self._pkg_row)

        self._proxy_btn = Gtk.Button(label="Bypass", valign=Gtk.Align.CENTER)
        self._proxy_btn.connect("clicked", self._on_toggle_proxy)
        self._proxy_row = make_action_row(
            "Backend socket proxy",
            "Routes Myna via MYNA_BACKEND_SOCKET user systemd drop-in",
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
        refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy diagnostics")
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
        scrolled = Gtk.ScrolledWindow(min_content_height=220)
        scrolled.set_child(self._diag_view)
        frame.set_child(scrolled)
        diag_group.add(frame)

        self._syncing = False
        self.refresh_all()

    def refresh_all(self) -> None:
        proxy_on = sysint.is_proxy_dropin_enabled()
        self._proxy_row.set_subtitle(
            "Active via MYNA_BACKEND_SOCKET user systemd drop-in"
            if proxy_on
            else "Bypassed — Myna connects directly to local provider"
        )
        self._proxy_btn.set_label("Bypass" if proxy_on else "Enable proxy")

        kb = sysint.get_shortcut_status()
        if kb is None:
            self._shortcut_row.set_subtitle("No Myna GNOME custom keybinding found")
            self._shortcut_btn.set_sensitive(False)
        else:
            self._shortcut_btn.set_sensitive(True)
            state_lbl = "Hooked (double-tap ready)" if kb.hooked else "Stock Myna"
            self._shortcut_row.set_subtitle(f"{kb.binding} · {state_lbl}")
            self._shortcut_btn.set_label("Restore stock" if kb.hooked else "Hook shortcut")

        def worker() -> None:
            report = sysint.collect_diagnostics(self._win._last_status or None)
            GLib.idle_add(self._set_diag_text, report)

        threading.Thread(target=worker, daemon=True).start()

    def _set_diag_text(self, text: str) -> bool:
        self._diag_view.get_buffer().set_text(text)
        return False

    def _on_toggle_proxy(self, _btn: Gtk.Button) -> None:
        enable = not sysint.is_proxy_dropin_enabled()

        def worker() -> None:
            if enable:
                sysint.enable_proxy_dropin()
                msg = "Companion proxy enabled"
            else:
                sysint.bypass_proxy_dropin()
                msg = "Companion proxy bypassed"
            GLib.idle_add(self._win.show_toast, msg)
            GLib.idle_add(self.refresh_all)
            GLib.idle_add(self._win.refresh_status)

        threading.Thread(target=worker, daemon=True).start()

    def _on_toggle_shortcut(self, _btn: Gtk.Button) -> None:
        kb = sysint.get_shortcut_status()
        if kb is None:
            return
        if kb.hooked:
            sysint.restore_gnome_shortcut()
            self._win.show_toast("Restored stock Myna shortcut")
        else:
            sysint.hook_gnome_shortcut()
            self._win.show_toast("Hooked GNOME shortcut to Myna Companion")
        self.refresh_all()

    def _on_inject_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.rewrite.inject_method = INJECT_METHODS[self._inject_row.get_selected()]
        self._win.cfg.rewrite.backspace_delay_ms = int(self._delay_row.get_value())
        self._win.save_and_reload()

    def _on_copy_diag(self, _btn: Gtk.Button) -> None:
        buf = self._diag_view.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        if display := Gdk.Display.get_default():
            display.get_clipboard().set(txt)
            self._win.show_toast("Diagnostics copied to clipboard")
