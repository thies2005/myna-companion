"""History tab: searchable local log of dictations & rewrites with Copy / Re-rewrite / Speak."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from myna_companion.history import HistoryEntry

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow


class HistoryPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="History",
            icon_name="document-open-recent-symbolic",
        )
        self._win = win
        self._rows: list[Gtk.Widget] = []

        opts_group = Adw.PreferencesGroup(title="History settings")
        self.add(opts_group)

        self._enabled_switch = Adw.SwitchRow(
            title="Keep local dictation history",
            subtitle="Stored locally in ~/.local/share/myna-companion/history.db",
            active=win.cfg.history.enabled,
        )
        self._enabled_switch.connect("notify::active", self._on_enabled_toggled)
        opts_group.add(self._enabled_switch)

        clear_btn = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)
        clear_btn.add_css_class("destructive-action")
        clear_btn.connect("clicked", self._on_clear_clicked)

        self._list_group = Adw.PreferencesGroup(
            title="Recent dictations",
            header_suffix=clear_btn,
        )
        self.add(self._list_group)

        self._search = Gtk.SearchEntry(
            placeholder_text="Filter dictations…",
            margin_bottom=8,
        )
        self._search.connect("search-changed", lambda _e: self.refresh())
        self._list_group.add(self._search)

        self._empty_status = Adw.StatusPage(
            icon_name="audio-input-microphone-symbolic",
            title="No dictations yet",
            description="Press your Copilot key to dictate — transcripts and rewrites appear here.",
        )
        self._list_group.add(self._empty_status)

        self.refresh()

    def _on_enabled_toggled(self, sw: Adw.SwitchRow, _pspec: Any) -> None:
        self._win.cfg.history.enabled = sw.get_active()
        self._win.save_and_reload()

    def refresh(self) -> None:
        for w in self._rows:
            self._list_group.remove(w)
        self._rows.clear()

        query = self._search.get_text()
        entries = self._win.history_store.list_entries(limit=80, query=query)
        self._empty_status.set_visible(len(entries) == 0)

        for entry in entries:
            card = self._build_entry_widget(entry)
            self._list_group.add(card)
            self._rows.append(card)

    def _build_entry_widget(self, entry: HistoryEntry) -> Gtk.Widget:
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        box.add_css_class("card")

        # Meta header
        meta = Gtk.Box(spacing=6)
        ts = datetime.fromtimestamp(entry.created_at).strftime("%H:%M · %b %d")
        time_lbl = Gtk.Label(label=ts, xalign=0, hexpand=True)
        time_lbl.add_css_class("caption")
        time_lbl.add_css_class("dim-label")
        meta.append(time_lbl)

        stt_tag = Gtk.Label(label=entry.stt_engine)
        stt_tag.add_css_class("myna-tag")
        meta.append(stt_tag)

        if entry.rewritten_text:
            prof_tag = Gtk.Label(label=f"Rewritten · {entry.profile_name or entry.profile_id}")
            prof_tag.add_css_class("myna-tag-accent")
            meta.append(prof_tag)

        box.append(meta)

        main_lbl = Gtk.Label(
            label=entry.effective_text,
            xalign=0,
            wrap=True,
            selectable=True,
        )
        box.append(main_lbl)

        if entry.rewritten_text and entry.rewritten_text != entry.raw_text:
            raw_lbl = Gtk.Label(
                label=f"Raw: {entry.raw_text}",
                xalign=0,
                wrap=True,
                selectable=True,
            )
            raw_lbl.add_css_class("caption")
            raw_lbl.add_css_class("dim-label")
            box.append(raw_lbl)

        # Action row
        actions = Gtk.Box(spacing=6, margin_top=2)

        copy_btn = Gtk.Button(label="Copy")
        copy_btn.connect("clicked", lambda _b, t=entry.effective_text: self._copy_text(t))
        actions.append(copy_btn)

        rewrite_btn = Gtk.Button(label="Re-rewrite")
        rewrite_btn.connect("clicked", lambda _b, eid=entry.id: self._rewrite_entry(eid))
        actions.append(rewrite_btn)

        if self._win.cfg.tts.enabled:
            speak_btn = Gtk.Button(label="Speak (TTS)")
            speak_btn.connect("clicked", lambda _b, t=entry.effective_text: self._speak_text(t))
            actions.append(speak_btn)

        spacer = Gtk.Box(hexpand=True)
        actions.append(spacer)

        del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Delete entry")
        del_btn.add_css_class("flat")
        del_btn.connect("clicked", lambda _b, eid=entry.id: self._delete_entry(eid))
        actions.append(del_btn)

        box.append(actions)
        return box

    def _copy_text(self, text: str) -> None:
        if display := Gdk.Display.get_default():
            display.get_clipboard().set(text)
            self._win.show_toast("Copied to clipboard")

    def _rewrite_entry(self, entry_id: int) -> None:
        self._win.show_toast("Rewriting entry…")

        def done(resp: dict[str, Any]) -> bool:
            if resp.get("ok"):
                self._win.show_toast("Entry rewritten")
                self.refresh()
            else:
                self._win.show_toast(f"Rewrite failed: {resp.get('error')}")
            return False

        self._win.run_daemon_call(
            "rewrite_history_entry",
            {
                "entry_id": entry_id,
                "profile_id": self._win.cfg.rewrite.active_profile_id,
            },
            timeout_s=25.0,
            on_result=done,
        )

    def _speak_text(self, text: str) -> None:
        self._win.show_toast("Speaking with Gemini TTS…")
        self._win.run_daemon_call("speak_text", {"text": text}, timeout_s=25.0)

    def _delete_entry(self, entry_id: int) -> None:
        self._win.history_store.delete_entry(entry_id)
        self.refresh()

    def _on_clear_clicked(self, _btn: Gtk.Button) -> None:
        dlg = Adw.AlertDialog(
            heading="Clear dictation history?",
            body="This permanently removes all saved raw and rewritten transcripts.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("clear", "Clear History")
        dlg.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp == "clear":
                self._win.history_store.clear_all()
                self.refresh()
                self._win.show_toast("History cleared")

        dlg.connect("response", on_resp)
        dlg.present(self._win)
