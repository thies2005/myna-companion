"""Rewrite tab: trigger mode, shortcut info, rewrite profiles, and live sandbox."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from myna_companion.config import RewriteProfile, default_profiles
from myna_companion.system_integration import get_shortcut_status
from myna_companion.ui import make_action_row
from myna_companion.vocabulary import read_myna_settings

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "custom-profile"


class RewritePage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="Rewrite",
            icon_name="document-edit-symbolic",
        )
        self._win = win
        self._syncing = False

        # Banner card
        banner_group = Adw.PreferencesGroup()
        self.add(banner_group)

        banner_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
        )
        banner_box.add_css_class("myna-banner")
        banner_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self._banner_title = Gtk.Label(
            label="Myna Companion",
            xalign=0,
        )
        self._banner_title.add_css_class("heading")
        self._banner_sub = Gtk.Label(
            label="Dictate normally, then double-tap Copilot to rewrite in place.",
            xalign=0,
            wrap=True,
        )
        self._banner_sub.add_css_class("caption")
        self._banner_sub.add_css_class("dim-label")
        banner_text.append(self._banner_title)
        banner_text.append(self._banner_sub)

        self._banner_badge = Gtk.Label(label="Double-tap · Clean & Punctuate")
        self._banner_badge.add_css_class("myna-tag-accent")
        self._banner_badge.set_valign(Gtk.Align.CENTER)

        banner_box.append(banner_text)
        banner_box.append(self._banner_badge)
        banner_group.add(banner_box)

        # Trigger group
        trig_group = Adw.PreferencesGroup(title="Rewrite trigger")
        self.add(trig_group)

        mode_row = Adw.ActionRow(
            title="When to rewrite",
            subtitle="Double-tap replaces in place · Auto-rewrite polishes before Myna injects",
        )
        seg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        seg_box.add_css_class("linked")
        seg_box.set_valign(Gtk.Align.CENTER)

        self._btn_double = Gtk.ToggleButton(label="Double-tap")
        self._btn_auto = Gtk.ToggleButton(label="Auto", group=self._btn_double)
        self._btn_off = Gtk.ToggleButton(label="Off", group=self._btn_double)
        for btn, mode_val in (
            (self._btn_double, "double_tap"),
            (self._btn_auto, "auto"),
            (self._btn_off, "off"),
        ):
            btn.set_active(win.cfg.rewrite.mode == mode_val)
            btn.connect("toggled", self._on_mode_toggled, mode_val)
            seg_box.append(btn)

        mode_row.add_suffix(seg_box)
        trig_group.add(mode_row)

        # Shortcut row (populated asynchronously)
        self._shortcut_row = make_action_row(
            "Dictation shortcut",
            "Checking GNOME shortcut binding…",
        )
        keycaps = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self._keycap_main = Gtk.Label(label="Copilot")
        self._keycap_main.add_css_class("myna-keycap")
        k2 = Gtk.Label(label="×2 Rewrite")
        k2.add_css_class("myna-keycap-accent")
        keycaps.append(self._keycap_main)
        keycaps.append(k2)
        self._shortcut_row.add_suffix(keycaps)
        trig_group.add(self._shortcut_row)

        # Timing spins
        self._double_tap_row = Adw.SpinRow.new_with_range(150, 700, 10)
        self._double_tap_row.set_title("Double-tap window (ms)")
        self._double_tap_row.set_subtitle(
            "Only waits this long when idle immediately after a dictation"
        )
        self._double_tap_row.set_value(win.cfg.rewrite.double_tap_ms)
        self._double_tap_row.connect("notify::value", self._on_spin_changed)
        trig_group.add(self._double_tap_row)

        self._window_row = Adw.SpinRow.new_with_range(10, 300, 5)
        self._window_row.set_title("Post-dictation rewrite window (seconds)")
        self._window_row.set_subtitle(
            "How long double-tapping rewrites your last utterance instead of starting new dictation"
        )
        self._window_row.set_value(win.cfg.rewrite.rewrite_window_s)
        self._window_row.connect("notify::value", self._on_spin_changed)
        trig_group.add(self._window_row)

        # Vocabulary & fallback switches
        self._vocab_switch = Adw.SwitchRow(
            title="Use Myna vocabulary",
            subtitle="Injects your custom terms from Myna settings into the rewrite prompt",
            active=win.cfg.rewrite.include_myna_vocabulary,
        )
        self._vocab_switch.connect("notify::active", self._on_switch_changed)
        trig_group.add(self._vocab_switch)

        self._selection_switch = Adw.SwitchRow(
            title="Fallback to highlighted selection",
            subtitle="If no recent dictation is active, double-tapping rewrites selected text instead",
            active=win.cfg.rewrite.rewrite_selection_fallback,
        )
        self._selection_switch.connect("notify::active", self._on_switch_changed)
        trig_group.add(self._selection_switch)

        self._notify_switch = Adw.SwitchRow(
            title="Desktop notifications",
            subtitle="Show subtle notifications when a rewrite completes or STT falls back offline",
            active=win.cfg.rewrite.notify_on_rewrite or win.cfg.stt.notify_on_fallback,
        )
        self._notify_switch.connect("notify::active", self._on_switch_changed)
        trig_group.add(self._notify_switch)

        # Profiles group
        add_btn = Gtk.Button(label="New profile")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.connect("clicked", lambda _b: self._open_profile_dialog(None))

        self._profiles_group = Adw.PreferencesGroup(
            title="Rewrite profiles",
            description="Choose which style applies on double-tap or auto-rewrite",
            header_suffix=add_btn,
        )
        self.add(self._profiles_group)
        self._profile_rows: list[Gtk.Widget] = []
        self._profile_radios: dict[str, Gtk.CheckButton] = {}
        self._rebuild_profiles()

        # Live Sandbox
        sandbox_group = Adw.PreferencesGroup(title="Try it live")
        self.add(sandbox_group)
        expander = Adw.ExpanderRow(
            title="Test rewrite sandbox",
            subtitle="Preview the active profile and LLM provider without injecting into another window",
        )
        sandbox_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=8,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        self._sandbox_in = Gtk.Entry(
            text="uh yeah please check the aortic valve gradient and let me know by friday actually thursday"
        )
        self._sandbox_in.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Sample transcript to rewrite"]
        )
        self._sandbox_in.connect("activate", self._on_sandbox_run)

        self._sandbox_run = Gtk.Button(label="Run rewrite preview")
        self._sandbox_run.add_css_class("suggested-action")
        self._sandbox_run.set_halign(Gtk.Align.START)
        self._sandbox_run.connect("clicked", self._on_sandbox_run)

        self._sandbox_out = Gtk.Label(
            label="Output preview appears here…",
            xalign=0,
            wrap=True,
            selectable=True,
        )
        self._sandbox_out.add_css_class("dim-label")

        sandbox_box.append(self._sandbox_in)
        sandbox_box.append(self._sandbox_run)
        sandbox_box.append(self._sandbox_out)
        expander.add_row(sandbox_box)
        sandbox_group.add(expander)

        self._refresh_banner()
        self._update_mode_sensitivity()
        self.refresh_dynamic_info()

    def refresh_dynamic_info(self) -> None:
        def worker() -> None:
            kb = get_shortcut_status()
            vocab_count = len(read_myna_settings().vocabulary)
            GLib.idle_add(self._apply_dynamic_info, kb, vocab_count)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_dynamic_info(self, kb: Any, vocab_count: int) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        binding_text = kb.binding if kb else "<Super><Shift>XF86TouchpadOff"
        friendly_key = "Copilot" if "XF86TouchpadOff" in binding_text else binding_text
        self._keycap_main.set_label(friendly_key)
        self._shortcut_row.set_subtitle(
            f"Bound via GNOME ({binding_text}) — 1 tap dictates, 2 quick taps rewrite"
        )
        self._vocab_switch.set_subtitle(
            f"Injects your {vocab_count} custom terms from Myna settings into the rewrite prompt"
        )
        return False

    def sync_from_config(self) -> None:
        cfg = self._win.cfg
        self._syncing = True
        try:
            self._btn_double.set_active(cfg.rewrite.mode == "double_tap")
            self._btn_auto.set_active(cfg.rewrite.mode == "auto")
            self._btn_off.set_active(cfg.rewrite.mode == "off")
            self._double_tap_row.set_value(cfg.rewrite.double_tap_ms)
            self._window_row.set_value(cfg.rewrite.rewrite_window_s)
            self._vocab_switch.set_active(cfg.rewrite.include_myna_vocabulary)
            self._selection_switch.set_active(cfg.rewrite.rewrite_selection_fallback)
            self._notify_switch.set_active(
                cfg.rewrite.notify_on_rewrite or cfg.stt.notify_on_fallback
            )
        finally:
            self._syncing = False
        self._rebuild_profiles()
        self._refresh_banner()
        self._update_mode_sensitivity()
        self.refresh_dynamic_info()

    def _update_mode_sensitivity(self) -> None:
        mode = self._win.cfg.rewrite.mode
        is_double = mode == "double_tap"
        is_active = mode != "off"
        self._double_tap_row.set_sensitive(is_double)
        self._window_row.set_sensitive(is_double)
        self._selection_switch.set_sensitive(is_double)
        self._vocab_switch.set_sensitive(is_active)

    def _refresh_banner(self) -> None:
        mode = self._win.cfg.rewrite.mode
        prof = self._win.cfg.active_profile()
        if mode == "double_tap":
            self._banner_sub.set_label(
                f"Dictate normally, then double-tap within {self._win.cfg.rewrite.rewrite_window_s} s to rewrite in place."
            )
            self._banner_badge.set_label(f"Double-tap · {prof.name}")
        elif mode == "auto":
            self._banner_sub.set_label(
                "Auto-rewrite active: transcripts are polished before Myna injects them (zero flicker)."
            )
            self._banner_badge.set_label(f"Auto · {prof.name}")
        else:
            self._banner_sub.set_label(
                "Rewrite paused — Myna behaves like stock dictation while STT proxy remains active."
            )
            self._banner_badge.set_label("Pass-through")

    def apply_status(self, st: dict[str, Any]) -> None:
        if not st.get("ok"):
            self._banner_title.set_label("Daemon Not Running — using saved config")
            return
        myna_state = st.get("myna_state", "unknown")
        engine = st.get("last_stt_engine", "local")
        self._banner_title.set_label(
            f"Connected · Myna {myna_state} · Last STT: {engine}"
        )

    def sync_trigger_mode(self) -> None:
        buttons = {"double_tap": self._btn_double, "auto": self._btn_auto, "off": self._btn_off}
        self._syncing = True
        try:
            buttons[self._win.cfg.rewrite.mode].set_active(True)
        finally:
            self._syncing = False
        self._refresh_banner()
        self._update_mode_sensitivity()

    def _on_mode_toggled(self, btn: Gtk.ToggleButton, mode_val: str) -> None:
        if self._syncing or not btn.get_active():
            return
        self._win.cfg.rewrite.mode = mode_val
        self._refresh_banner()
        self._update_mode_sensitivity()
        self._win.save_and_reload()

    def _on_spin_changed(self, _spin: Any, _pspec: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.rewrite.double_tap_ms = int(self._double_tap_row.get_value())
        self._win.cfg.rewrite.rewrite_window_s = int(self._window_row.get_value())
        self._refresh_banner()
        self._win.save_and_reload()

    def _on_switch_changed(self, _sw: Any, _pspec: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.rewrite.include_myna_vocabulary = self._vocab_switch.get_active()
        self._win.cfg.rewrite.rewrite_selection_fallback = self._selection_switch.get_active()
        notify_on = self._notify_switch.get_active()
        self._win.cfg.rewrite.notify_on_rewrite = notify_on
        self._win.cfg.stt.notify_on_fallback = notify_on
        self._win.save_and_reload()

    def _rebuild_profiles(self) -> None:
        for row in self._profile_rows:
            self._profiles_group.remove(row)
        self._profile_rows.clear()
        self._profile_radios.clear()

        active_id = self._win.cfg.rewrite.active_profile_id
        first_radio: Gtk.CheckButton | None = None

        self._syncing = True
        try:
            for prof in self._win.cfg.profiles:
                row = make_action_row(
                    prof.name,
                    prof.description or prof.system_prompt[:90],
                    activatable=True,
                )

                radio = Gtk.CheckButton()
                if first_radio is None:
                    first_radio = radio
                else:
                    radio.set_group(first_radio)
                radio.set_active(prof.id == active_id)
                radio.update_property(
                    [Gtk.AccessibleProperty.LABEL], [f"Select {prof.name} profile"]
                )
                radio.connect("toggled", self._on_profile_radio_toggled, prof.id)
                row.add_prefix(radio)
                row.set_activatable_widget(radio)
                self._profile_radios[prof.id] = radio

                edit_btn = Gtk.Button(
                    icon_name="document-edit-symbolic",
                    tooltip_text=f"Edit {prof.name}",
                    valign=Gtk.Align.CENTER,
                )
                edit_btn.add_css_class("flat")
                edit_btn.update_property(
                    [Gtk.AccessibleProperty.LABEL], [f"Edit {prof.name} profile"]
                )
                edit_btn.connect("clicked", lambda _b, p=prof: self._open_profile_dialog(p))
                row.add_suffix(edit_btn)

                if not prof.builtin and len(self._win.cfg.profiles) > 1:
                    del_btn = Gtk.Button(
                        icon_name="user-trash-symbolic",
                        tooltip_text=f"Delete {prof.name}",
                        valign=Gtk.Align.CENTER,
                    )
                    del_btn.add_css_class("flat")
                    del_btn.update_property(
                        [Gtk.AccessibleProperty.LABEL], [f"Delete {prof.name} profile"]
                    )
                    del_btn.connect(
                        "clicked",
                        lambda _b, pid=prof.id, pname=prof.name: self._confirm_delete_profile(
                            pid, pname
                        ),
                    )
                    row.add_suffix(del_btn)

                self._profiles_group.add(row)
                self._profile_rows.append(row)
        finally:
            self._syncing = False

    def _on_profile_radio_toggled(self, radio: Gtk.CheckButton, profile_id: str) -> None:
        if self._syncing or not radio.get_active():
            return
        self._win.cfg.rewrite.active_profile_id = profile_id
        self._refresh_banner()
        self._win.save_and_reload()

    def _confirm_delete_profile(self, profile_id: str, profile_name: str) -> None:
        dlg = Adw.AlertDialog(
            heading=f"Delete “{profile_name}”?",
            body="This rewrite profile and its custom prompt will be permanently removed.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp == "delete":
                self._delete_profile(profile_id)

        dlg.connect("response", on_resp)
        dlg.present(self._win)

    def _delete_profile(self, profile_id: str) -> None:
        self._win.cfg.profiles = [p for p in self._win.cfg.profiles if p.id != profile_id]
        if self._win.cfg.rewrite.active_profile_id == profile_id and self._win.cfg.profiles:
            self._win.cfg.rewrite.active_profile_id = self._win.cfg.profiles[0].id
        self._rebuild_profiles()
        self._refresh_banner()
        self._win.save_and_reload()

    def _open_profile_dialog(self, existing: RewriteProfile | None) -> None:
        dlg = Adw.Dialog(
            title="Edit Rewrite Profile" if existing else "New Rewrite Profile",
            content_width=460,
            content_height=430,
        )
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        hb.set_show_start_title_buttons(False)
        hb.set_show_end_title_buttons(False)
        tv.add_top_bar(hb)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _b: dlg.close())
        hb.pack_start(cancel_btn)

        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        hb.pack_end(save_btn)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=16,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        list_group = Adw.PreferencesGroup()
        name_row = Adw.EntryRow(title="Profile name", text=existing.name if existing else "")
        desc_row = Adw.EntryRow(
            title="Short description", text=existing.description if existing else ""
        )
        list_group.add(name_row)
        list_group.add(desc_row)
        box.append(list_group)

        prompt_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        prompt_lbl = Gtk.Label(label="System prompt", xalign=0, hexpand=True)
        prompt_lbl.add_css_class("heading")
        prompt_hdr.append(prompt_lbl)

        builtin_defaults = {p.id: p for p in default_profiles()}
        if existing is not None and existing.builtin and existing.id in builtin_defaults:
            reset_btn = Gtk.Button(label="Reset to default")
            reset_btn.add_css_class("flat")

            def on_reset(_b: Gtk.Button) -> None:
                d = builtin_defaults[existing.id]
                name_row.set_text(d.name)
                desc_row.set_text(d.description)
                tv_prompt.get_buffer().set_text(d.system_prompt)
                err_lbl.set_visible(False)

            reset_btn.connect("clicked", on_reset)
            prompt_hdr.append(reset_btn)

        box.append(prompt_hdr)

        frame = Gtk.Frame()
        tv_prompt = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, vexpand=True)
        tv_prompt.set_top_margin(8)
        tv_prompt.set_bottom_margin(8)
        tv_prompt.set_left_margin(10)
        tv_prompt.set_right_margin(10)
        tv_prompt.update_property([Gtk.AccessibleProperty.LABEL], ["System prompt"])
        if existing:
            tv_prompt.get_buffer().set_text(existing.system_prompt)
        else:
            tv_prompt.get_buffer().set_text(
                "Rewrite the dictated speech cleanly while keeping the original meaning."
            )
        scrolled = Gtk.ScrolledWindow(min_content_height=130, vexpand=True)
        scrolled.set_child(tv_prompt)
        frame.set_child(scrolled)
        box.append(frame)

        err_lbl = Gtk.Label(label="", xalign=0, wrap=True, visible=False)
        err_lbl.add_css_class("error")
        err_lbl.add_css_class("caption")
        box.append(err_lbl)

        tv.set_content(box)
        dlg.set_child(tv)

        def on_save(_btn: Gtk.Button) -> None:
            name = name_row.get_text().strip()
            desc = desc_row.get_text().strip()
            buf = tv_prompt.get_buffer()
            prompt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
            if not name or not prompt:
                err_lbl.set_label("Profile name and system prompt are required.")
                err_lbl.set_visible(True)
                return

            if existing is not None:
                existing.name = name
                existing.description = desc
                existing.system_prompt = prompt
            else:
                base_id = _slugify(name)
                used = {p.id for p in self._win.cfg.profiles}
                pid = base_id
                i = 2
                while pid in used:
                    pid = f"{base_id}-{i}"
                    i += 1
                self._win.cfg.profiles.append(
                    RewriteProfile(
                        id=pid,
                        name=name,
                        description=desc,
                        system_prompt=prompt,
                        builtin=False,
                    )
                )
                self._win.cfg.rewrite.active_profile_id = pid

            self._rebuild_profiles()
            self._refresh_banner()
            self._win.save_and_reload(notify_toast=True)
            dlg.close()

        save_btn.connect("clicked", on_save)
        dlg.present(self._win)

    def _on_sandbox_run(self, _widget: Any) -> None:
        text = self._sandbox_in.get_text().strip()
        if not text or not self._sandbox_run.get_sensitive():
            return
        self._sandbox_run.set_sensitive(False)
        self._sandbox_out.set_label("Rewriting…")

        def done(resp: dict[str, Any]) -> None:
            self._sandbox_run.set_sensitive(True)
            if resp.get("ok"):
                self._sandbox_out.remove_css_class("dim-label")
                self._sandbox_out.set_label(
                    f"{resp.get('text')}\n\n({resp.get('latency_ms')} ms · {resp.get('model')})"
                )
            else:
                self._sandbox_out.set_label(f"Error: {resp.get('error')}")

        self._win.run_daemon_call(
            "rewrite_text",
            {"text": text, "profile_id": self._win.cfg.rewrite.active_profile_id},
            timeout_s=25.0,
            on_result=done,
        )
