"""Tests for TOML config persistence, SQLite history CRUD, and Myna vocabulary reading."""

from __future__ import annotations

from pathlib import Path

from myna_companion.config import CompanionConfig, RewriteProfile, load_config, save_config
from myna_companion.history import HistoryStore
from myna_companion.vocabulary import read_myna_settings


def test_config_roundtrip(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg = CompanionConfig()
    cfg.rewrite.mode = "auto"
    cfg.rewrite.double_tap_ms = 280
    cfg.llm.provider = "openai_compat"
    cfg.llm.openai_base_url = "https://openrouter.ai/api/v1"
    cfg.llm.openai_model = "google/gemini-2.5-flash"
    cfg.tts.voice = "Puck"
    cfg.profiles.append(
        RewriteProfile(
            id="anki",
            name="Anki Cloze",
            description="Format medical note",
            system_prompt="Line 1\nLine 2 \"quoted\"",
            builtin=False,
        )
    )
    cfg.rewrite.active_profile_id = "anki"

    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)

    assert loaded.rewrite.mode == "auto"
    assert loaded.rewrite.double_tap_ms == 280
    assert loaded.llm.provider == "openai_compat"
    assert loaded.llm.openai_base_url == "https://openrouter.ai/api/v1"
    assert loaded.tts.voice == "Puck"
    assert loaded.active_profile().id == "anki"
    assert loaded.active_profile().system_prompt == 'Line 1\nLine 2 "quoted"'


def test_history_crud_and_pruning(tmp_path: Path):
    db_path = tmp_path / "hist.db"
    store = HistoryStore(db_path, max_entries=10)

    for i in range(15):
        store.add_entry(
            stt_engine="parakeet",
            raw_text=f"utterance number {i}",
            mode="double_tap",
        )

    entries = store.list_entries(limit=50)
    assert len(entries) == 10
    assert entries[0].raw_text == "utterance number 14"

    updated = store.update_rewrite(
        entries[0].id,
        rewritten_text="Utterance number 14.",
        profile_id="cleanup",
        profile_name="Clean & Punctuate",
        llm_provider="google",
        llm_model="gemini-2.5-flash",
        rewrite_latency_ms=123,
    )
    assert updated is not None
    assert updated.effective_text == "Utterance number 14."

    found = store.list_entries(query="number 14")
    assert len(found) == 1

    assert store.delete_entry(updated.id) is True
    store.clear_all()
    assert store.list_entries() == []


def test_read_myna_vocabulary_keyfile(tmp_path: Path):
    kf = tmp_path / "keyfile"
    kf.write_text(
        "[com/canonical/myna/dictation]\n"
        "silence-timeout=20\n"
        "hud-style='ribbon'\n"
        "vocabulary=['Thies Schülken', 'Echokardiografie', 'Coolify']\n",
        encoding="utf-8",
    )
    settings = read_myna_settings(kf)
    assert settings.silence_timeout == 20
    assert settings.hud_style == "ribbon"
    assert settings.vocabulary == ("Thies Schülken", "Echokardiografie", "Coolify")
