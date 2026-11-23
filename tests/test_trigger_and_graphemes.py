"""Tests for double-tap trigger FSM and Unicode grapheme counting."""

from __future__ import annotations

import asyncio

from myna_companion.config import CompanionConfig
from myna_companion.daemon import TriggerController
from myna_companion.history import HistoryEntry
from myna_companion.injector import grapheme_count


def test_grapheme_count_unicode_and_zwj():
    assert grapheme_count("") == 0
    assert grapheme_count("Hello") == 5
    # Precomposed vs decomposed German/Romanian diacritics must count identical BackSpaces
    assert grapheme_count("Thies Schülken") == 14
    assert grapheme_count("Thies Schu\u0308lken") == 14
    assert grapheme_count("Iuliu Hațieganu") == 15
    assert grapheme_count("line1\r\nline2") == 11
    # ZWJ family emoji = 1 grapheme cluster
    assert grapheme_count("a👨‍👩‍👧b") == 3


async def test_trigger_immediate_stop_when_recording():
    cfg = CompanionConfig()
    calls = []
    double_taps = []

    tc = TriggerController(
        get_config=lambda: cfg,
        get_myna_state=lambda: "recording",
        toggle_myna=lambda: calls.append("toggle") or True,
        on_double_tap=lambda: double_taps.append("rewrite"),
        has_selection=lambda: False,
    )
    outcome = await tc.handle_trigger()
    assert outcome == "toggled_stop"
    assert calls == ["toggle"]
    assert double_taps == []


async def test_trigger_single_tap_starts_immediately_without_recent_utterance():
    cfg = CompanionConfig()
    cfg.rewrite.mode = "double_tap"
    calls = []
    tc = TriggerController(
        get_config=lambda: cfg,
        get_myna_state=lambda: "idle",
        toggle_myna=lambda: calls.append("toggle") or True,
        on_double_tap=lambda: None,
        has_selection=lambda: False,
    )
    outcome = await tc.handle_trigger()
    assert outcome == "toggled_start"
    assert calls == ["toggle"]


async def test_trigger_double_tap_rewrites_without_toggling_myna():
    now = [100.0]
    cfg = CompanionConfig()
    cfg.rewrite.mode = "double_tap"
    cfg.rewrite.double_tap_ms = 250
    cfg.rewrite.rewrite_window_s = 60

    toggles = []
    rewrites = []

    async def do_rewrite():
        rewrites.append("rewritten")

    tc = TriggerController(
        get_config=lambda: cfg,
        get_myna_state=lambda: "idle",
        toggle_myna=lambda: toggles.append("toggle") or True,
        on_double_tap=do_rewrite,
        has_selection=lambda: False,
        clock=lambda: now[0],
    )
    tc.record_utterance(
        HistoryEntry(
            id=1,
            created_at=100.0,
            stt_engine="parakeet",
            raw_text="hello world",
            rewritten_text=None,
            profile_id=None,
            profile_name=None,
            llm_provider=None,
            llm_model=None,
            rewrite_latency_ms=None,
            mode="double_tap",
        ),
        "hello world",
    )

    now[0] = 102.0
    o1 = await tc.handle_trigger()
    assert o1 == "armed_double_tap"
    assert toggles == []

    o2 = await tc.handle_trigger()
    assert o2 == "double_tap_rewrite"
    await asyncio.sleep(0.02)
    assert rewrites == ["rewritten"]
    assert toggles == []


async def test_trigger_single_tap_after_utterance_fires_after_window():
    now = [100.0]
    cfg = CompanionConfig()
    cfg.rewrite.mode = "double_tap"
    cfg.rewrite.double_tap_ms = 160

    toggles = []
    tc = TriggerController(
        get_config=lambda: cfg,
        get_myna_state=lambda: "idle",
        toggle_myna=lambda: toggles.append("toggle") or True,
        on_double_tap=lambda: None,
        has_selection=lambda: False,
        clock=lambda: now[0],
    )
    tc.record_utterance(
        HistoryEntry(
            id=1,
            created_at=100.0,
            stt_engine="parakeet",
            raw_text="hello",
            rewritten_text=None,
            profile_id=None,
            profile_name=None,
            llm_provider=None,
            llm_model=None,
            rewrite_latency_ms=None,
            mode="double_tap",
        ),
        "hello",
    )
    o1 = await tc.handle_trigger()
    assert o1 == "armed_double_tap"
    await asyncio.sleep(0.22)
    assert toggles == ["toggle"]
