"""Models tab: Google Gemini STT, Rewrite LLM (Google + OpenAI-compat), Keyring, and TTS."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from myna_companion.config import (
    DEFAULT_LLM_GOOGLE_MODEL,
    LLM_PROVIDERS,
    OPENAI_COMPAT_PRESETS,
    STT_BATCH_MODEL,
    STT_LIVE_MODEL,
    STT_MODES,
    STT_MODE_BATCH,
    STT_MODE_BOTH,
    STT_MODE_LIVE,
    TTS_GOOGLE_MODELS,
    TTS_VOICES,
)
from myna_companion.pricing import format_usd_per_minute
from myna_companion.secrets import (
    SERVICE_GOOGLE,
    SERVICE_OPENAI,
    clear_secret,
    get_secret,
    has_keyring_secret,
    set_secret,
)
from myna_companion.security_utils import validate_openai_base_url
from myna_companion.stt_providers import discover_local_provider_socket
from myna_companion.ui import ChoiceItem, make_action_row, make_choice_combo_row

if TYPE_CHECKING:
    from myna_companion.ui.window import MainWindow

# In STT_MODES order.
_STT_MODE_CHOICES: dict[str, tuple[str, str]] = {
    STT_MODE_LIVE: (
        "Live",
        f"{STT_LIVE_MODEL} · words appear as you speak and the result is ready when you stop",
    ),
    STT_MODE_BATCH: (
        "Batch at the end",
        f"{STT_BATCH_MODEL} · no live words; the whole recording is transcribed once you stop",
    ),
    STT_MODE_BOTH: (
        "Both",
        f"{STT_LIVE_MODEL} + {STT_BATCH_MODEL} · live words while you speak, final text from "
        "the batch model",
    ),
}


def _matching_preset_index(base_url: str, model: str) -> int:
    """Return 1-based preset index matching base_url/model, or 0 for Custom."""
    norm_url = base_url.strip().rstrip("/")
    for i, (_name, p_url, p_model) in enumerate(OPENAI_COMPAT_PRESETS, start=1):
        if p_url.rstrip("/") == norm_url and p_model == model.strip():
            return i
    for i, (_name, p_url, _p_model) in enumerate(OPENAI_COMPAT_PRESETS, start=1):
        if p_url.rstrip("/") == norm_url:
            return i
    return 0


class ModelsPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow) -> None:
        super().__init__(
            title="Models",
            icon_name="emblem-system-symbolic",
        )
        self._win = win
        self._syncing = True
        self._probe_gen = 0

        # 1. Online Google STT + offline Parakeet fallback
        stt_group = Adw.PreferencesGroup(
            title="Speech-to-Text (STT)",
            description="Proxied into Myna transparently. Automatically falls back to local Parakeet offline.",
        )
        self.add(stt_group)

        local_rewrite_row = make_action_row(
            "Local transcription + AI rewrite",
            "Dictate with Parakeet and use your configured model to rewrite the transcript.",
        )
        local_rewrite_button = Gtk.Button(label="Use preset", valign=Gtk.Align.CENTER)
        local_rewrite_button.connect("clicked", self._on_local_rewrite_preset)
        local_rewrite_row.add_suffix(local_rewrite_button)
        local_rewrite_row.set_activatable_widget(local_rewrite_button)
        stt_group.add(local_rewrite_row)

        self._online_stt_switch = Adw.SwitchRow(
            title="Use Google Gemini STT when online",
            subtitle="Streams audio to Google Gemini STT with your Myna vocabulary; local fallback if unreachable",
            active=win.cfg.stt.online_enabled,
        )
        self._online_stt_switch.connect("notify::active", self._on_stt_changed)
        stt_group.add(self._online_stt_switch)

        self._stt_mode_row = make_choice_combo_row(
            "Google STT mode",
            "How Google transcribes your speech. Estimated paid-tier cost per minute of dictation.",
            choices=[
                ChoiceItem(
                    title=_STT_MODE_CHOICES[mode][0],
                    subtitle=f"{_STT_MODE_CHOICES[mode][1]} · {format_usd_per_minute(mode)}",
                )
                for mode in STT_MODES
            ],
        )
        self._stt_mode_row.set_selected(
            STT_MODES.index(win.cfg.stt.mode) if win.cfg.stt.mode in STT_MODES else 0
        )
        self._stt_mode_row.connect("notify::selected", self._on_stt_changed)
        stt_group.add(self._stt_mode_row)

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

        self._test_stt_btn = Gtk.Button(label="Test STT", valign=Gtk.Align.CENTER)
        self._test_stt_btn.connect("clicked", self._on_test_stt)
        self._local_stt_row = make_action_row(
            "Local fallback engine: Checking…",
            "Inspecting local Myna inference snap…",
        )
        self._local_stt_row.add_suffix(self._test_stt_btn)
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
            title=f"Google Gemini rewrite model (default: {DEFAULT_LLM_GOOGLE_MODEL})",
            text=win.cfg.llm.google_model,
        )
        self._google_llm_entry.set_show_apply_button(True)
        self._google_llm_entry.connect("apply", self._on_llm_fields_changed)
        llm_group.add(self._google_llm_entry)

        preset_names = Gtk.StringList.new(["Custom", *[p[0] for p in OPENAI_COMPAT_PRESETS]])
        self._preset_row = Adw.ComboRow(
            title="OpenAI-compatible preset",
            model=preset_names,
        )
        self._preset_row.set_selected(
            _matching_preset_index(win.cfg.llm.openai_base_url, win.cfg.llm.openai_model)
        )
        self._preset_row.connect("notify::selected", self._on_preset_selected)
        llm_group.add(self._preset_row)

        self._openai_url_entry = Adw.EntryRow(
            title="OpenAI-compatible base URL",
            text=win.cfg.llm.openai_base_url,
        )
        self._openai_url_entry.set_show_apply_button(True)
        self._openai_url_entry.connect("apply", self._on_llm_fields_changed)
        llm_group.add(self._openai_url_entry)

        self._openai_model_entry = Adw.EntryRow(
            title="OpenAI-compatible model ID",
            text=win.cfg.llm.openai_model,
        )
        self._openai_model_entry.set_show_apply_button(True)
        self._openai_model_entry.connect("apply", self._on_llm_fields_changed)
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

        # 3. GNOME Keyring Credentials (write-only entries; never populate plaintext secrets)
        creds_group = Adw.PreferencesGroup(
            title="API credentials (GNOME Keyring)",
            description=(
                "Stored encrypted via libsecret; environment variables GEMINI_API_KEY / "
                "OPENAI_API_KEY work as fallback. Enter a new key and press Apply to update."
            ),
        )
        self.add(creds_group)

        self._google_key_row = Adw.PasswordEntryRow(
            title="Google Gemini API Key (Checking keyring…)",
        )
        self._google_key_row.set_show_apply_button(True)
        self._google_key_row.connect("apply", self._on_save_secret, SERVICE_GOOGLE)
        self._google_clear_btn = Gtk.Button(
            icon_name="edit-clear-symbolic",
            tooltip_text="Clear stored Google Gemini API key",
            valign=Gtk.Align.CENTER,
            sensitive=False,
        )
        self._google_clear_btn.add_css_class("flat")
        self._google_clear_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Clear stored Google Gemini API key"]
        )
        self._google_clear_btn.connect("clicked", self._on_clear_secret, SERVICE_GOOGLE)
        self._google_key_row.add_suffix(self._google_clear_btn)
        creds_group.add(self._google_key_row)

        self._openai_key_row = Adw.PasswordEntryRow(
            title="OpenAI-compatible API Key (Checking keyring…)",
        )
        self._openai_key_row.set_show_apply_button(True)
        self._openai_key_row.connect("apply", self._on_save_secret, SERVICE_OPENAI)
        self._openai_clear_btn = Gtk.Button(
            icon_name="edit-clear-symbolic",
            tooltip_text="Clear stored OpenAI-compatible API key",
            valign=Gtk.Align.CENTER,
            sensitive=False,
        )
        self._openai_clear_btn.add_css_class("flat")
        self._openai_clear_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Clear stored OpenAI-compatible API key"]
        )
        self._openai_clear_btn.connect("clicked", self._on_clear_secret, SERVICE_OPENAI)
        self._openai_key_row.add_suffix(self._openai_clear_btn)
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
        tts_group.add(self._tts_style_entry)

        self._tts_autospeak_switch = Adw.SwitchRow(
            title="Automatically speak rewritten text",
            subtitle="Reads the polished transcript aloud after each rewrite",
            active=win.cfg.tts.auto_speak_rewritten,
        )
        self._tts_autospeak_switch.connect("notify::active", self._on_tts_changed)
        tts_group.add(self._tts_autospeak_switch)

        self._preview_tts_btn = Gtk.Button(label="Preview voice", valign=Gtk.Align.CENTER)
        self._preview_tts_btn.connect("clicked", self._on_preview_tts)
        self._preview_tts_row = Adw.ActionRow(
            title="Test Gemini TTS playback",
            subtitle="Plays a short sample over PipeWire",
        )
        self._preview_tts_row.add_suffix(self._preview_tts_btn)
        tts_group.add(self._preview_tts_row)

        self._syncing = False
        self._update_provider_visibility()
        self._update_control_sensitivity()
        self._refresh_async_probes()

    def _refresh_async_probes(self) -> None:
        self._probe_gen += 1
        gen = self._probe_gen

        def worker() -> None:
            local_path, local_name = discover_local_provider_socket()
            g_keyring = has_keyring_secret(SERVICE_GOOGLE)
            g_any = g_keyring or bool(get_secret(SERVICE_GOOGLE))
            o_keyring = has_keyring_secret(SERVICE_OPENAI)
            o_any = o_keyring or bool(get_secret(SERVICE_OPENAI))
            GLib.idle_add(
                self._apply_async_probes,
                gen,
                local_path,
                local_name,
                g_keyring,
                g_any,
                o_keyring,
                o_any,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _apply_async_probes(
        self,
        gen: int,
        local_path: Any,
        local_name: str,
        g_keyring: bool,
        g_any: bool,
        o_keyring: bool,
        o_any: bool,
    ) -> bool:
        if getattr(self._win, "_closed", False) or gen != self._probe_gen:
            return False
        self._local_stt_row.set_title(f"Local fallback engine: {local_name}")
        self._local_stt_row.set_subtitle(
            str(local_path) if local_path else "No local Myna inference snap detected"
        )
        self._set_credential_row_status(
            self._google_key_row,
            self._google_clear_btn,
            "Google Gemini API Key",
            g_keyring,
            g_any,
        )
        self._set_credential_row_status(
            self._openai_key_row,
            self._openai_clear_btn,
            "OpenAI-compatible API Key",
            o_keyring,
            o_any,
        )
        return False

    def _set_credential_row_status(
        self,
        row: Adw.PasswordEntryRow,
        clear_btn: Gtk.Button,
        base_title: str,
        in_keyring: bool,
        has_any: bool,
    ) -> None:
        if in_keyring:
            status = "Stored in GNOME Keyring"
        elif has_any:
            status = "Set via environment variable"
        else:
            status = "Not set"
        row.set_title(f"{base_title} — {status}")
        clear_btn.set_sensitive(in_keyring)

    def sync_from_config(self) -> None:
        cfg = self._win.cfg
        self._syncing = True
        try:
            self._online_stt_switch.set_active(cfg.stt.online_enabled)
            self._stt_mode_row.set_selected(
                STT_MODES.index(cfg.stt.mode) if cfg.stt.mode in STT_MODES else 0
            )
            self._smart_cleanup_switch.set_active(cfg.stt.smart_cleanup)
            self._fallback_switch.set_active(cfg.stt.fallback_to_local)

            self._llm_provider_row.set_selected(
                LLM_PROVIDERS.index(cfg.llm.provider)
                if cfg.llm.provider in LLM_PROVIDERS
                else 0
            )
            self._google_llm_entry.set_text(cfg.llm.google_model)
            self._openai_url_entry.set_text(cfg.llm.openai_base_url)
            self._openai_url_entry.remove_css_class("error")
            self._openai_model_entry.set_text(cfg.llm.openai_model)
            self._preset_row.set_selected(
                _matching_preset_index(cfg.llm.openai_base_url, cfg.llm.openai_model)
            )

            self._tts_enabled_switch.set_active(cfg.tts.enabled)
            self._tts_model_row.set_selected(
                TTS_GOOGLE_MODELS.index(cfg.tts.model)
                if cfg.tts.model in TTS_GOOGLE_MODELS
                else 0
            )
            self._tts_voice_row.set_selected(
                TTS_VOICES.index(cfg.tts.voice) if cfg.tts.voice in TTS_VOICES else 0
            )
            self._tts_style_entry.set_text(cfg.tts.style_instruction)
            self._tts_autospeak_switch.set_active(cfg.tts.auto_speak_rewritten)
        finally:
            self._syncing = False
        self._update_provider_visibility()
        self._update_control_sensitivity()
        self._refresh_async_probes()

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

    def _on_local_rewrite_preset(self, _button: Gtk.Button) -> None:
        cfg = self._win.cfg
        cfg.stt.online_enabled = False
        cfg.tts.auto_speak_rewritten = False
        if cfg.rewrite.mode == "off":
            cfg.rewrite.mode = "auto"
            self._win.rewrite_page.sync_trigger_mode()

        self._syncing = True
        try:
            self._online_stt_switch.set_active(False)
            self._tts_autospeak_switch.set_active(False)
        finally:
            self._syncing = False
        self._update_control_sensitivity()
        self._win.save_and_reload(notify_toast=True)

    def _update_control_sensitivity(self) -> None:
        online_stt = self._online_stt_switch.get_active()
        self._stt_mode_row.set_sensitive(online_stt)
        self._smart_cleanup_switch.set_sensitive(online_stt)
        self._fallback_switch.set_sensitive(online_stt)

        tts_on = self._tts_enabled_switch.get_active()
        self._tts_model_row.set_sensitive(tts_on)
        self._tts_voice_row.set_sensitive(tts_on)
        self._tts_style_entry.set_sensitive(tts_on)
        self._tts_autospeak_switch.set_sensitive(tts_on)
        self._preview_tts_row.set_sensitive(tts_on)

    def _on_stt_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.stt.online_enabled = self._online_stt_switch.get_active()
        sel = self._stt_mode_row.get_selected()
        if 0 <= sel < len(STT_MODES):
            self._win.cfg.stt.mode = STT_MODES[sel]
        self._win.cfg.stt.smart_cleanup = self._smart_cleanup_switch.get_active()
        self._win.cfg.stt.fallback_to_local = self._fallback_switch.get_active()
        self._update_control_sensitivity()
        self._win.save_and_reload()

    def _on_llm_provider_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        sel = self._llm_provider_row.get_selected()
        if 0 <= sel < len(LLM_PROVIDERS):
            self._win.cfg.llm.provider = LLM_PROVIDERS[sel]
        self._update_provider_visibility()
        self._win.save_and_reload()

    def _on_preset_selected(self, *_args: Any) -> None:
        if self._syncing:
            return
        idx = self._preset_row.get_selected()
        if idx <= 0 or idx > len(OPENAI_COMPAT_PRESETS):
            return
        _, base_url, model = OPENAI_COMPAT_PRESETS[idx - 1]
        self._syncing = True
        try:
            self._openai_url_entry.set_text(base_url)
            self._openai_url_entry.remove_css_class("error")
            self._openai_model_entry.set_text(model)
        finally:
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
        if self._win.cfg.llm.provider == "openai_compat" and o_url:
            valid, validated_or_err = validate_openai_base_url(o_url)
            if not valid:
                self._openai_url_entry.add_css_class("error")
                self._win.show_toast(validated_or_err, timeout=5)
                return
            self._openai_url_entry.remove_css_class("error")
            self._win.cfg.llm.openai_base_url = validated_or_err
        if g_model:
            self._win.cfg.llm.google_model = g_model
        if o_model:
            self._win.cfg.llm.openai_model = o_model

        self._syncing = True
        try:
            self._preset_row.set_selected(
                _matching_preset_index(
                    self._win.cfg.llm.openai_base_url, self._win.cfg.llm.openai_model
                )
            )
        finally:
            self._syncing = False
        self._win.save_and_reload(notify_toast=True)

    def _on_save_secret(self, row: Adw.PasswordEntryRow, service: str) -> None:
        val = row.get_text().strip()
        row.set_sensitive(False)

        def worker() -> None:
            try:
                ok = set_secret(service, val)
                if ok:
                    msg = (
                        "API key saved to GNOME Keyring"
                        if val
                        else "API key cleared from GNOME Keyring"
                    )
                else:
                    msg = "Failed to update GNOME Keyring"
            except Exception as exc:
                ok = False
                msg = f"Keyring error: {exc}"

            def done() -> bool:
                if getattr(self._win, "_closed", False):
                    return False
                row.set_sensitive(True)
                if ok:
                    row.set_text("")
                self._win.show_toast(msg)
                self._refresh_async_probes()
                self._win.refresh_status()
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_clear_secret(self, btn: Gtk.Button, service: str) -> None:
        btn.set_sensitive(False)

        def worker() -> None:
            try:
                ok = clear_secret(service)
                msg = "API key cleared from GNOME Keyring" if ok else "No stored key to clear"
            except Exception as exc:
                msg = f"Keyring error: {exc}"

            def done() -> bool:
                if getattr(self._win, "_closed", False):
                    return False
                self._win.show_toast(msg)
                self._refresh_async_probes()
                self._win.refresh_status()
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_tts_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._win.cfg.tts.enabled = self._tts_enabled_switch.get_active()
        m_sel = self._tts_model_row.get_selected()
        if 0 <= m_sel < len(TTS_GOOGLE_MODELS):
            self._win.cfg.tts.model = TTS_GOOGLE_MODELS[m_sel]
        v_sel = self._tts_voice_row.get_selected()
        if 0 <= v_sel < len(TTS_VOICES):
            self._win.cfg.tts.voice = TTS_VOICES[v_sel]
        self._win.cfg.tts.style_instruction = self._tts_style_entry.get_text().strip()
        self._win.cfg.tts.auto_speak_rewritten = self._tts_autospeak_switch.get_active()
        self._update_control_sensitivity()
        self._win.save_and_reload()

    def _on_test_llm(self, _btn: Gtk.Button) -> None:
        self._test_llm_btn.set_sensitive(False)
        self._llm_test_row.set_subtitle("Testing…")

        def done(resp: dict[str, Any]) -> None:
            self._test_llm_btn.set_sensitive(True)
            if resp.get("ok"):
                msg = f"OK ({resp.get('latency_ms')} ms): {resp.get('detail')}"
                self._llm_test_row.set_subtitle(msg)
                self._win.show_toast("LLM connection OK")
            else:
                err = resp.get("detail") or resp.get("error") or "Unknown error"
                self._llm_test_row.set_subtitle(f"Failed: {err}")
                self._win.show_toast("LLM test failed")

        self._win.run_daemon_call("test_llm", timeout_s=25.0, on_result=done)

    def _on_test_stt(self, _btn: Gtk.Button) -> None:
        self._test_stt_btn.set_sensitive(False)
        self._win.show_toast("Checking Google Gemini STT…")

        def done(resp: dict[str, Any]) -> None:
            self._test_stt_btn.set_sensitive(True)
            detail = resp.get("detail") or resp.get("error") or "Unknown"
            self._win.show_toast(detail, timeout=5)

        self._win.run_daemon_call("test_stt", timeout_s=12.0, on_result=done)

    def _on_preview_tts(self, _btn: Gtk.Button) -> None:
        sample = "Myna Companion is connected and ready for voice dictation."
        self._preview_tts_btn.set_sensitive(False)
        self._win.show_toast("Synthesizing preview with Gemini TTS…")

        def done(r: dict[str, Any]) -> None:
            self._preview_tts_btn.set_sensitive(self._tts_enabled_switch.get_active())
            if not r.get("ok"):
                self._win.show_toast(f"TTS error: {r.get('error')}", timeout=5)

        self._win.run_daemon_call(
            "speak_text",
            {"text": sample, "wait": True},
            timeout_s=25.0,
            on_result=done,
        )
