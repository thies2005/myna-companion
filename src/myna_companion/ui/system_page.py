"""System & Diagnostics tab: update-safe proxy toggle, Wayland injection, and diagnostics."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from myna_companion import microphone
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
        self._refresh_gen = 0

        # 0. Microphone selection & input level test
        mic_group = Adw.PreferencesGroup(
            title="Microphone",
            description="Apply restarts Myna with the selected input.",
        )
        mic_actions = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self._mic_refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic", tooltip_text="Refresh microphones"
        )
        self._mic_refresh_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Refresh microphones"])
        self._mic_refresh_btn.connect("clicked", lambda _b: self._refresh_microphones())
        mic_actions.append(self._mic_refresh_btn)
        self._mic_apply = Gtk.Button(label="Apply")
        self._mic_apply.connect("clicked", self._on_apply_mic)
        mic_actions.append(self._mic_apply)
        mic_group.set_header_suffix(mic_actions)
        self.add(mic_group)

        self._applied_mic = microphone.preferred_microphone()
        self._mic_names = [""]
        self._mic_labels = {"": "System default"}
        self._default_mic = ""
        self._mic_busy = False
        self._mic_refreshing = False
        self._mic_row = make_combo_row(
            "Preferred microphone", model=Gtk.StringList.new(["System default"])
        )
        # Give long hardware names room to wrap in the selected value and menu.
        mic_factory = Gtk.SignalListItemFactory()

        def setup_mic_label(_factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
            item.set_child(
                Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=32)
            )

        def bind_mic_label(_factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
            item.get_child().set_text(item.get_item().get_string())

        mic_factory.connect("setup", setup_mic_label)
        mic_factory.connect("bind", bind_mic_label)
        self._mic_row.set_factory(mic_factory)
        self._mic_row.connect("notify::selected", self._on_mic_selected)
        mic_group.add(self._mic_row)

        self._mic_test = Gtk.Button(label="Test", valign=Gtk.Align.CENTER)
        self._mic_test.connect("clicked", self._on_test_mic)
        self._mic_test_row = make_action_row(
            "Input test", "Speak during the three-second input level test."
        )
        self._mic_test_row.add_suffix(self._mic_test)
        mic_group.add(self._mic_test_row)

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
        self._refresh_microphones()
        self._refresh_gen += 1
        gen = self._refresh_gen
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
            GLib.idle_add(self._apply_refresh, gen, pkgs, proxy_on, kb, report)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_refresh(
        self,
        gen: int,
        pkgs: dict[str, Any],
        proxy_on: bool,
        kb: Any,
        report: str,
    ) -> bool:
        if getattr(self._win, "_closed", False) or gen != self._refresh_gen:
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

    def _refresh_microphones(self) -> None:
        if self._mic_refreshing:
            return
        self._mic_refreshing = True
        self._update_mic_controls()

        def worker() -> None:
            try:
                mics = microphone.list_microphones()
                default = microphone.default_microphone_name() if mics else ""
            except Exception as exc:
                GLib.idle_add(self._finish_mic_refresh_error, str(exc))
            else:
                GLib.idle_add(self._set_microphones, mics, default)

        threading.Thread(target=worker, daemon=True).start()

    def _set_microphones(self, mics: list[microphone.Microphone], default: str) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        selected = self._selected_mic() if len(self._mic_names) > 1 else self._applied_mic
        labels = {"": "System default"}
        for mic in mics:
            labels[mic.name] = f"{mic.description} (muted)" if mic.muted else mic.description
        if self._applied_mic not in labels:
            labels[self._applied_mic] = f"{self._applied_mic} (disconnected)"
        self._mic_labels = labels
        self._default_mic = default
        self._mic_names = names = list(labels)
        self._mic_row.set_model(Gtk.StringList.new(list(labels.values())))
        self._mic_row.set_selected(
            names.index(selected) if selected in names else names.index(self._applied_mic)
        )
        self._mic_refreshing = False
        self._update_mic_status()
        self._update_mic_controls()
        return False

    def _finish_mic_refresh_error(self, error: str) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        self._mic_refreshing = False
        self._mic_row.set_subtitle(f"Could not refresh microphones: {error}")
        self._update_mic_controls()
        return False

    def _update_mic_status(self) -> None:
        label = self._mic_labels.get(self._applied_mic, self._applied_mic)
        if not self._applied_mic:
            if self._default_mic in self._mic_labels and self._default_mic:
                label = f"{label} · {self._mic_labels[self._default_mic]}"
            else:
                label = f"{label} · No microphone available"
        self._mic_row.set_subtitle(f"Applied: {label}")

    def _selected_mic(self) -> str:
        index = self._mic_row.get_selected()
        return self._mic_names[index] if index < len(self._mic_names) else ""

    def _update_mic_controls(self) -> None:
        ready = not (self._mic_busy or self._mic_refreshing)
        self._mic_row.set_sensitive(ready)
        self._mic_refresh_btn.set_sensitive(ready)
        self._mic_apply.set_sensitive(ready and self._selected_mic() != self._applied_mic)
        self._mic_test.set_sensitive(ready)

    def _on_mic_selected(self, *_args: Any) -> None:
        self._update_mic_controls()
        if not (self._mic_busy or self._mic_refreshing):
            self._mic_test_row.set_subtitle("Speak during the three-second input level test.")

    def _on_apply_mic(self, _btn: Gtk.Button) -> None:
        if self._mic_busy:
            return
        selected = self._selected_mic()
        self._mic_busy = True
        self._update_mic_controls()

        def worker() -> None:
            try:
                microphone.apply_microphone(selected)
            except Exception as exc:
                GLib.idle_add(self._finish_apply_mic, selected, str(exc))
            else:
                GLib.idle_add(self._finish_apply_mic, selected)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_apply_mic(self, selected: str, error: str = "") -> bool:
        self._mic_busy = False
        if getattr(self._win, "_closed", False):
            return False
        if error:
            self._win.show_toast(f"Could not apply microphone: {error}", timeout=6)
        else:
            self._applied_mic = selected
            self._update_mic_status()
            self._win.show_toast("Myna microphone updated")
        self._update_mic_controls()
        return False

    def _on_test_mic(self, _btn: Gtk.Button) -> None:
        if self._mic_busy:
            return
        selected = self._selected_mic()
        self._mic_busy = True
        self._update_mic_controls()
        self._mic_test_row.set_subtitle("Speak now…")

        def worker() -> None:
            try:
                result = microphone.test_microphone(selected)
            except Exception as exc:
                result = f"Input test failed: {exc}"
            GLib.idle_add(self._finish_mic_test, result)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_mic_test(self, result: str) -> bool:
        self._mic_busy = False
        if getattr(self._win, "_closed", False):
            return False
        self._mic_test_row.set_subtitle(result)
        self._update_mic_controls()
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
