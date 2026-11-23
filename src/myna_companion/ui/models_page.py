"""Models tab: Google Gemini STT, Rewrite LLM (Google + OpenAI-compat), Keyring, and TTS."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from myna_companion.config import (
    LLM_PROVIDERS,
    OPENAI_COMPAT_PRESETS,
    STT_GOOGLE_MODELS,
    TTS_GOOGLE_MODELS,
    TTS_VOICES,
)
from myna_companion.secrets import (
    SERVICE_GOOGLE,
    SERVICE_OPENAI,
    get_secret,
    has_keyring_secret,
    set_secret,
)
from myna_companion.stt_providers import discover_local_provider_socket
from myna_companion.ui import make_action_row

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow


class ModelsPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="Models",
            icon_name="emblem-system-symbolic",
        )
        self._win = win
        self._syncing = True

        # 1. Online Google STT + offline Parakeet fallback
        stt_group = Adw.PreferencesGroup(
            title="Speech-to-Text (STT)",
            description="Proxied into Myna transparently. Automatically falls back to local Parakeet offline.",
        )
        self.add(stt_group)

        self._online_stt_switch = Adw.SwitchRow(
            title="Use Google Gemini STT when online",
            subtitle="Streams audio to Google Gemini STT with your Myna vocabulary; local fallback if unreachable",
            active=win.cfg.stt.online_enabled,
        )
        self._online_stt_switch.connect("notify::active", self._on_stt_changed)
        stt_group.add(self._online_stt_switch)

        stt_model_store = Gtk.StringList.new(list(STT_GOOGLE_MODELS))
        self._stt_model_row = Adw.ComboRow(
            title="Google STT model",
            subtitle="Live streams partial words · Batch transcribes once you stop speaking",
            model=stt_model_store,
        )
        self._stt_model_row.set_selected(
            STT_GOOGLE_MODELS.index(win.cfg.stt.google_model)
            if win.cfg.stt.google_model in STT_GOOGLE_MODELS
            else 0
        )
        self._stt_model_row.connect("notify::selected", self._on_stt_changed)
        stt_group.add(self._stt_model_row)

        self._smart_cleanup_switch = Adw.SwitchRow(
            title="Smart disfluency cleanup in STT",
            subtitle="Strips 'um/uh' fillers and repairs self-corrections during Google STT",
            active=win.cfg.stt.smart_cleanup,
        )
        self._smart_cleanup_switch.connect("notify::active", self._on_stt_changed)
        stt_group.add(self._smart_cleanup_switch)

        self._fallback_switch = Adw.SwitchRow(
            title="Automatic local offline fallback",
            subtitle="Replay buffered audio to local Myna Parakeet if offline or Google times out",
            active=win.cfg.stt.fallback_to_local,
        )
        self._fallback_switch.connect("notify::active", self._on_stt_changed)
        stt_group.add(self._fallback_switch)

        local_path, local_name = discover_local_provider_socket()
        test_stt_btn = Gtk.Button(label="Test STT", valign=Gtk.Align.CENTER)
        test_stt_btn.connect("clicked", self._on_test_stt)
        self._local_stt_row = make_action_row(
            f"Local fallback engine: {local_name}",
            str(local_path) if local_path else "No local Myna inference snap detected",
        )
        self._local_stt_row.add_suffix(test_stt_btn)
        stt_group.add(self._local_stt_row)

        # 2. Rewrite LLM Provider (Google Gemini & OpenAI-compatible)
        llm_group = Adw.PreferencesGroup(title="Rewrite LLM provider")
        self.add(llm_group)

        prov_labels = Gtk.StringList.new(["Google Gemini", "OpenAI-compatible API"])
        self._llm_provider_row = Adw.ComboRow(
            title="Provider",
            model=prov_labels,
        )
        self._llm_provider_row.set_selected(
            LLM_PROVIDERS.index(win.cfg.llm.provider)
            if win.cfg.llm.provider in LLM_PROVIDERS
            else 0
        )
        self._llm_provider_row.connect("notify::selected", self._on_llm_provider_changed)
        llm_group.add(self._llm_provider_row)

        self._google_llm_entry = Adw.EntryRow(
            title="Google Gemini rewrite model",
            text=win.cfg.llm.google_model,
        )
        self._google_llm_entry.set_show_apply_button(True)
        self._google_llm_entry.connect("apply", self._on_llm_fields_changed)
        self._google_llm_entry.connect("changed", self._on_llm_fields_changed)
        llm_group.add(self._google_llm_entry)

        preset_names = Gtk.StringList.new(["Custom", *[p[0] for p in OPENAI_COMPAT_PRESETS]])
        self._preset_row = Adw.ComboRow(
            title="OpenAI-compatible preset",
            model=preset_names,
        )
        self._preset_row.connect("notify::selected", self._on_preset_selected)
        llm_group.add(self._preset_row)

        self._openai_url_entry = Adw.EntryRow(
            title="OpenAI-compatible base URL",
            text=win.cfg.llm.openai_base_url,
        )
        self._openai_url_entry.set_show_apply_button(True)
        self._openai_url_entry.connect("apply", self._on_llm_fields_changed)
        self._openai_url_entry.connect("changed", self._on_llm_fields_changed)
        llm_group.add(self._openai_url_entry)

        self._openai_model_entry = Adw.EntryRow(
            title="OpenAI-compatible model ID",
            text=win.cfg.llm.openai_model,
        )
        self._openai_model_entry.set_show_apply_button(True)
        self._openai_model_entry.connect("apply", self._on_llm_fields_changed)
        self._openai_model_entry.connect("changed", self._on_llm_fields_changed)
        llm_group.add(self._openai_model_entry)

        self._test_llm_btn = Gtk.Button(label="Test connection", valign=Gtk.Align.CENTER)
        self._test_llm_btn.add_css_class("suggested-action")
        self._test_llm_btn.connect("clicked", self._on_test_llm)
        self._llm_test_row = make_action_row(
            "Verify rewrite endpoint",
            "Sends a tiny test prompt using the configured model and keyring credential",
        )
        self._llm_test_row.add_suffix(self._test_llm_btn)
        llm_group.add(self._llm_test_row)

        # 3. GNOME Keyring Credentials
        creds_group = Adw.PreferencesGroup(
            title="API credentials (GNOME Keyring)",
            description="Stored encrypted via libsecret; environment variables GEMINI_API_KEY / OPENAI_API_KEY work as fallback.",
        )
        self.add(creds_group)

        self._google_key_row = Adw.PasswordEntryRow(
            title="Google Gemini API Key",
            text=get_secret(SERVICE_GOOGLE) if has_keyring_secret(SERVICE_GOOGLE) else "",
        )
        self._google_key_row.set_show_apply_button(True)
        self._google_key_row.connect("apply", self._on_save_secret, SERVICE_GOOGLE)
        creds_group.add(self._google_key_row)

        self._openai_key_row = Adw.PasswordEntryRow(
            title="OpenAI-compatible API Key (optional for local Ollama)",
            text=get_secret(SERVICE_OPENAI) if has_keyring_secret(SERVICE_OPENAI) else "",
        )
        self._openai_key_row.set_show_apply_button(True)
        self._openai_key_row.connect("apply", self._on_save_secret, SERVICE_OPENAI)
        creds_group.add(self._openai_key_row)

        # 4. Google Gemini 3.8 TTS
        tts_group = Adw.PreferencesGroup(
            title="Google Gemini TTS (online)",
            description="Speak rewritten or highlighted text over PipeWire using Gemini 3.8 Flash TTS.",
        )
        self.add(tts_group)

        self._tts_enabled_switch = Adw.SwitchRow(
            title="Enable Google Gemini TTS",
            active=win.cfg.tts.enabled,
        )
        self._tts_enabled_switch.connect("notify::active", self._on_tts_changed)
        tts_group.add(self._tts_enabled_switch)

        tts_model_store = Gtk.StringList.new(list(TTS_GOOGLE_MODELS))
        self._tts_model_row = Adw.ComboRow(title="TTS model", model=tts_model_store)
        self._tts_model_row.set_selected(
            TTS_GOOGLE_MODELS.index(win.cfg.tts.model)
            if win.cfg.tts.model in TTS_GOOGLE_MODELS
            else 0
        )
        self._tts_model_row.connect("notify::selected", self._on_tts_changed)
        tts_group.add(self._tts_model_row)

        tts_voice_store = Gtk.StringList.new(list(TTS_VOICES))
        self._tts_voice_row = Adw.ComboRow(title="Voice", model=tts_voice_store)
        self._tts_voice_row.set_selected(
            TTS_VOICES.index(win.cfg.tts.voice) if win.cfg.tts.voice in TTS_VOICES else 0
        )
        self._tts_voice_row.connect("notify::selected", self._on_tts_changed)
        tts_group.add(self._tts_voice_row)

        self._tts_style_entry = Adw.EntryRow(
            title="Optional delivery style prompt (e.g. 'Speak calmly and clearly')",
            text=win.cfg.tts.style_instruction,
        )
        self._tts_style_entry.set_show_apply_button(True)
        self._tts_style_entry.connect("apply", self._on_tts_changed)
        self._tts_style_entry.connect("changed", self._on_tts_changed)
        tts_group.add(self._tts_style_entry)

        self._tts_autospeak_switch = Adw.SwitchRow(
            title="Automatically speak rewritten text",
            subtitle="Reads the polished transcript aloud after each rewrite",
            active=win.cfg.tts.auto_speak_rewritten,
        )
        self._tts_autospeak_switch.connect("notify::active", self._on_tts_changed)
        tts_group.add(self._tts_autospeak_switch)

        preview_tts_btn = Gtk.Button(label="Preview voice", valign=Gtk.Align.CENTER)
        preview_tts_btn.connect("clicked", self._on_preview_tts)
        preview_row = Adw.ActionRow(
            title="Test Gemini TTS playback",
            subtitle="Plays a short sample over PipeWire",
        )
        preview_row.add_suffix(preview_tts_btn)
        tts_group.add(preview_row)

        self._syncing = False
        self._update_provider_visibility()

    def apply_status(self, st: dict[str, Any]) -> None:
        if st.get("ok"):
            local_name = st.get("local_backend") or "none"
            local_sock = st.get("local_socket") or "not found"
            self._local_stt_row.set_title(f"Local fallback engine: {local_name}")
            self._local_stt_row.set_subtitle(str(local_sock))

    def _update_provider_visibility(self) -> None:
        is_google = self._win.cfg.llm.provider == "google"
        self._google_llm_entry.set_visible(is_google)
        self._preset_row.set_visible(not is_google)
        self._openai_url_entry.set_visible(not is_google)
        self._openai_model_entry.set_visible(not is_google)

    def _on_stt_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.stt.online_enabled = self._online_stt_switch.get_active()
        self._win.cfg.stt.google_model = STT_GOOGLE_MODELS[self._stt_model_row.get_selected()]
        self._win.cfg.stt.smart_cleanup = self._smart_cleanup_switch.get_active()
        self._win.cfg.stt.fallback_to_local = self._fallback_switch.get_active()
        self._win.save_and_reload()

    def _on_llm_provider_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.llm.provider = LLM_PROVIDERS[self._llm_provider_row.get_selected()]
        self._update_provider_visibility()
        self._win.save_and_reload()

    def _on_preset_selected(self, *_args: Any) -> None:
        if self._syncing:
            return
        idx = self._preset_row.get_selected()
        if idx <= 0:
            return
        _, base_url, model = OPENAI_COMPAT_PRESETS[idx - 1]
        self._syncing = True
        self._openai_url_entry.set_text(base_url)
        self._openai_model_entry.set_text(model)
        self._syncing = False
        self._win.cfg.llm.openai_base_url = base_url
        self._win.cfg.llm.openai_model = model
        self._win.save_and_reload()

    def _on_llm_fields_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        g_model = self._google_llm_entry.get_text().strip()
        o_url = self._openai_url_entry.get_text().strip()
        o_model = self._openai_model_entry.get_text().strip()
        if g_model:
            self._win.cfg.llm.google_model = g_model
        if o_url:
            self._win.cfg.llm.openai_base_url = o_url
        if o_model:
            self._win.cfg.llm.openai_model = o_model
        self._win.save_and_reload()

    def _on_save_secret(self, row: Adw.PasswordEntryRow, service: str) -> None:
        val = row.get_text()

        def worker() -> None:
            ok = set_secret(service, val)
            msg = "API key saved to GNOME Keyring" if ok else "Failed to store key in keyring"
            GLib.idle_add(self._win.show_toast, msg)
            GLib.idle_add(self._win.refresh_status)

        threading.Thread(target=worker, daemon=True).start()

    def _on_tts_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.tts.enabled = self._tts_enabled_switch.get_active()
        self._win.cfg.tts.model = TTS_GOOGLE_MODELS[self._tts_model_row.get_selected()]
        self._win.cfg.tts.voice = TTS_VOICES[self._tts_voice_row.get_selected()]
        self._win.cfg.tts.style_instruction = self._tts_style_entry.get_text().strip()
        self._win.cfg.tts.auto_speak_rewritten = self._tts_autospeak_switch.get_active()
        self._win.save_and_reload()

    def _on_test_llm(self, _btn: Gtk.Button) -> None:
        self._test_llm_btn.set_sensitive(False)
        self._llm_test_row.set_subtitle("Testing…")

        def done(resp: dict[str, Any]) -> bool:
            self._test_llm_btn.set_sensitive(True)
            if resp.get("ok"):
                msg = f"OK ({resp.get('latency_ms')} ms): {resp.get('detail')}"
                self._llm_test_row.set_subtitle(msg)
                self._win.show_toast("LLM connection OK")
            else:
                err = resp.get("detail") or resp.get("error") or "Unknown error"
                self._llm_test_row.set_subtitle(f"Failed: {err}")
                self._win.show_toast("LLM test failed")
            return False

        self._win.run_daemon_call("test_llm", timeout_s=25.0, on_result=done)

    def _on_test_stt(self, _btn: Gtk.Button) -> None:
        self._win.show_toast("Checking Google Gemini STT…")

        def done(resp: dict[str, Any]) -> bool:
            detail = resp.get("detail") or resp.get("error") or "Unknown"
            self._win.show_toast(detail, timeout=5)
            return False

        self._win.run_daemon_call("test_stt", timeout_s=12.0, on_result=done)

    def _on_preview_tts(self, _btn: Gtk.Button) -> None:
        sample = "Myna Companion is connected and ready for voice dictation."
        self._win.show_toast("Synthesizing preview with Gemini TTS…")

        def done(r: dict[str, Any]) -> bool:
            if not r.get("ok"):
                self._win.show_toast(f"TTS error: {r.get('error')}")
            return False

        self._win.run_daemon_call(
            "speak_text",
            {"text": sample},
            timeout_s=25.0,
            on_result=done,
        )
