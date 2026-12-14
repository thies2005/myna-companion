"""History tab: searchable local log of dictations & rewrites with Copy / Re-rewrite / Speak."""

from __future__ import annotations

import threading
from datetime import datetime
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from myna_companion.history import HistoryEntry
from myna_companion.paths import HISTORY_DB_PATH
from myna_companion.system_integration import get_shortcut_status

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow

_PAGE_SIZE = 50


class HistoryPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="History",
            icon_name="document-open-recent-symbolic",
        )
        self._win = win
        self._rows: list[Gtk.Widget] = []
        self._syncing = False
        self._limit = _PAGE_SIZE
        self._search_timer_id = 0
        self._refresh_gen = 0
        self._shortcut_label = "your dictation shortcut"

        opts_group = Adw.PreferencesGroup(title="History settings")
        self.add(opts_group)

        self._enabled_switch = Adw.SwitchRow(
            title="Keep local dictation history",
            subtitle=f"Stored locally in {HISTORY_DB_PATH}",
            active=win.cfg.history.enabled,
        )
        self._enabled_switch.connect("notify::active", self._on_enabled_toggled)
        opts_group.add(self._enabled_switch)

        self._clear_btn = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER, sensitive=False)
        self._clear_btn.add_css_class("destructive-action")
        self._clear_btn.connect("clicked", self._on_clear_clicked)

        self._list_group = Adw.PreferencesGroup(
            title="Recent dictations",
            header_suffix=self._clear_btn,
        )
        self.add(self._list_group)

        self._search = Gtk.SearchEntry(
            placeholder_text="Filter dictations…",
            margin_bottom=8,
        )
        self._search.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Filter dictation history"]
        )
        self._search.connect("search-changed", self._on_search_changed)
        self._list_group.add(self._search)

        self._empty_status = Adw.StatusPage(
            icon_name="audio-input-microphone-symbolic",
            title="No dictations yet",
            description="Press your dictation shortcut to dictate — transcripts and rewrites appear here.",
        )
        self._list_group.add(self._empty_status)

        self._load_more_btn = Gtk.Button(
            label="Load more",
            halign=Gtk.Align.CENTER,
            margin_top=8,
            visible=False,
        )
        self._load_more_btn.connect("clicked", self._on_load_more)
        self._list_group.add(self._load_more_btn)

        self._probe_shortcut()
        self.refresh()

    def _probe_shortcut(self) -> None:
        def worker() -> None:
            kb = get_shortcut_status()
            if kb and kb.binding:
                label = "Copilot" if "XF86TouchpadOff" in kb.binding else kb.binding
            else:
                label = "your dictation shortcut"
            GLib.idle_add(self._apply_shortcut_label, label)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_shortcut_label(self, label: str) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        self._shortcut_label = label
        if not self._search.get_text().strip():
            self._empty_status.set_description(
                f"Press {label} to dictate — transcripts and rewrites appear here."
            )
        return False

    def focus_search(self) -> None:
        self._search.grab_focus()

    def sync_from_config(self) -> None:
        self._syncing = True
        try:
            self._enabled_switch.set_active(self._win.cfg.history.enabled)
        finally:
            self._syncing = False
        self.refresh()

    def _on_enabled_toggled(self, sw: Adw.SwitchRow, _pspec: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.history.enabled = sw.get_active()
        self._win.save_and_reload()

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = 0
        self._limit = _PAGE_SIZE
        self._search_timer_id = GLib.timeout_add(200, self._debounced_refresh)

    def cleanup(self) -> None:
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = 0

    def _debounced_refresh(self) -> bool:
        self._search_timer_id = 0
        if getattr(self._win, "_closed", False):
            return False
        self.refresh()
        return False

    def _on_load_more(self, _btn: Gtk.Button) -> None:
        self._limit += _PAGE_SIZE
        self.refresh()

    def refresh(self) -> None:
        if getattr(self._win, "_closed", False):
            return
        self._refresh_gen += 1
        gen = self._refresh_gen
        query = self._search.get_text().strip()
        limit = self._limit

        def worker() -> None:
            try:
                entries = self._win.history_store.list_entries(limit=limit, query=query)
                total = self._win.history_store.count_entries(query=query)
                overall_total = (
                    total if not query else self._win.history_store.count_entries(query="")
                )
            except Exception as exc:
                GLib.idle_add(self._win.show_toast, f"History error: {exc}", 4)
                return
            GLib.idle_add(self._apply_entries, gen, query, entries, total, overall_total)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_entries(
        self,
        gen: int,
        query: str,
        entries: list[HistoryEntry],
        total: int,
        overall_total: int,
    ) -> bool:
        if getattr(self._win, "_closed", False) or gen != self._refresh_gen:
            return False

        for w in self._rows:
            self._list_group.remove(w)
        self._rows.clear()

        self._clear_btn.set_sensitive(overall_total > 0)

        if overall_total == 0:
            self._list_group.set_description("")
        elif query:
            self._list_group.set_description(
                f"Showing {len(entries)} of {total} matching ({overall_total} total)"
            )
        else:
            self._list_group.set_description(f"Showing {len(entries)} of {total} saved dictations")

        if len(entries) == 0:
            if query:
                self._empty_status.set_title("No matching dictations")
                self._empty_status.set_description(
                    f"No transcripts match “{query}”. Try a different search term."
                )
            else:
                self._empty_status.set_title("No dictations yet")
                self._empty_status.set_description(
                    f"Press {self._shortcut_label} to dictate — transcripts and rewrites appear here."
                )
            self._empty_status.set_visible(True)
        else:
            self._empty_status.set_visible(False)

        for entry in entries:
            card = self._build_entry_widget(entry)
            self._list_group.add(card)
            self._rows.append(card)

        self._load_more_btn.set_visible(len(entries) < total)
        # Keep Load More at the bottom of the group
        if self._load_more_btn.get_visible():
            self._list_group.remove(self._load_more_btn)
            self._list_group.add(self._load_more_btn)

        return False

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
        snippet = entry.effective_text[:40].strip()

        copy_btn = Gtk.Button(label="Copy")
        copy_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"Copy dictation from {ts}: {snippet}"]
        )
        copy_btn.connect("clicked", lambda _b, t=entry.effective_text: self._copy_text(t))
        actions.append(copy_btn)

        active_prof = self._win.cfg.active_profile()
        rewrite_btn = Gtk.Button(
            label="Re-rewrite",
            tooltip_text=f"Re-rewrite using active profile “{active_prof.name}”",
        )
        rewrite_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [f"Re-rewrite dictation from {ts} using {active_prof.name}"],
        )
        rewrite_btn.connect("clicked", lambda _b, eid=entry.id: self._rewrite_entry(eid))
        actions.append(rewrite_btn)

        if self._win.cfg.tts.enabled:
            speak_btn = Gtk.Button(label="Speak (TTS)")
            speak_btn.update_property(
                [Gtk.AccessibleProperty.LABEL], [f"Speak dictation from {ts}"]
            )
            speak_btn.connect("clicked", lambda _b, t=entry.effective_text: self._speak_text(t))
            actions.append(speak_btn)

        spacer = Gtk.Box(hexpand=True)
        actions.append(spacer)

        del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Delete entry")
        del_btn.add_css_class("flat")
        del_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"Delete dictation from {ts}"]
        )
        del_btn.connect("clicked", lambda _b, ent=entry: self._delete_entry(ent))
        actions.append(del_btn)

        box.append(actions)
        return box

    def _copy_text(self, text: str) -> None:
        if display := Gdk.Display.get_default():
            display.get_clipboard().set(text)
            self._win.show_toast("Copied to clipboard")

    def _rewrite_entry(self, entry_id: int) -> None:
        self._win.show_toast("Rewriting entry…")

        def done(resp: dict[str, Any]) -> None:
            if resp.get("ok"):
                self._win.show_toast("Entry rewritten")
                self.refresh()
            else:
                self._win.show_toast(f"Rewrite failed: {resp.get('error')}", timeout=5)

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

        def done(resp: dict[str, Any]) -> None:
            if not resp.get("ok"):
                self._win.show_toast(f"TTS error: {resp.get('error')}", timeout=5)

        self._win.run_daemon_call("speak_text", {"text": text}, timeout_s=25.0, on_result=done)

    def _delete_entry(self, entry: HistoryEntry) -> None:
        def worker() -> None:
            try:
                self._win.history_store.delete_entry(entry.id)
            except Exception as exc:
                GLib.idle_add(self._win.show_toast, f"Delete failed: {exc}", 4)
                return
            GLib.idle_add(self._after_delete_entry, entry)

        threading.Thread(target=worker, daemon=True).start()

    def _after_delete_entry(self, deleted: HistoryEntry) -> bool:
        if getattr(self._win, "_closed", False):
            return False
        self.refresh()
        toast = Adw.Toast.new("Dictation deleted")
        toast.set_timeout(5)
        toast.set_button_label("Undo")

        def on_undo(_t: Adw.Toast) -> None:
            def restore_worker() -> None:
                try:
                    self._win.history_store.add_entry(
                        stt_engine=deleted.stt_engine,
                        raw_text=deleted.raw_text,
                        mode=deleted.mode,
                        rewritten_text=deleted.rewritten_text,
                        profile_id=deleted.profile_id,
                        profile_name=deleted.profile_name,
                        llm_provider=deleted.llm_provider,
                        llm_model=deleted.llm_model,
                        rewrite_latency_ms=deleted.rewrite_latency_ms,
                        created_at=deleted.created_at,
                    )
                except Exception as exc:
                    GLib.idle_add(self._win.show_toast, f"Undo failed: {exc}", 4)
                    return
                GLib.idle_add(self._trigger_refresh)

            threading.Thread(target=restore_worker, daemon=True).start()

        toast.connect("button-clicked", on_undo)
        self._win.add_toast(toast)
        return False

    def _trigger_refresh(self) -> bool:
        if not getattr(self._win, "_closed", False):
            self.refresh()
        return False

    def _on_clear_clicked(self, _btn: Gtk.Button) -> None:
        dlg = Adw.AlertDialog(
            heading="Clear dictation history?",
            body="This permanently removes all saved raw and rewritten transcripts.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("clear", "Clear History")
        dlg.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp == "clear":
                def worker() -> None:
                    try:
                        self._win.history_store.clear_all()
                    except Exception as exc:
                        GLib.idle_add(self._win.show_toast, f"Clear failed: {exc}", 4)
                        return
                    GLib.idle_add(self._win.show_toast, "History cleared")
                    GLib.idle_add(self._trigger_refresh)

                threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self._win)
