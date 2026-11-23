"""Tests for LLM rewrite (OpenAI-compat + Google), PCM->WAV, and TTS audio wrapping."""

from __future__ import annotations

import io
import json
import wave

import httpx

from myna_companion.config import LlmConfig, default_profiles
from myna_companion.llm_rewrite import RewriteEngine, build_system_instruction
from myna_companion.protocol import AudioFormat
from myna_companion.stt_providers import pcm_to_wav_bytes
from myna_companion.tts_google import wrap_tts_audio_as_wav


def test_pcm_to_wav_and_tts_wav_wrapper():
    pcm = b"\x00\x00" * 1600  # 0.1 s @ 16 kHz mono 16-bit
    wav_bytes = pcm_to_wav_bytes(pcm, AudioFormat(16_000, 1, 2))
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getframerate() == 16_000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.readframes(1600) == pcm

    tts_wav, ext = wrap_tts_audio_as_wav(b"\x01\x00" * 240, "audio/L16;rate=24000")
    assert ext == ".wav"
    with wave.open(io.BytesIO(tts_wav), "rb") as wf:
        assert wf.getframerate() == 24_000
        assert wf.getnchannels() == 1


def test_build_system_instruction_includes_vocab():
    prof = default_profiles()[0]
    prompt = build_system_instruction(prof, ("Echokardiografie", "Myna"))
    assert "Output ONLY the rewritten text" in prompt
    assert "Echokardiografie" in prompt


async def test_openai_compat_rewrite_with_mock_transport(monkeypatch):
    seen_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '"Check the echocardiography report."'}},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("myna_companion.llm_rewrite.httpx.AsyncClient", patched_async_client)

    engine = RewriteEngine()
    cfg = LlmConfig(
        provider="openai_compat",
        openai_base_url="https://api.example.test/v1/",
        openai_model="gpt-4o-mini",
    )
    res = await engine.rewrite(
        "uh check the echo cardiography report",
        profile=default_profiles()[0],
        llm_cfg=cfg,
        api_key="sk-test",
        vocabulary=("echocardiography",),
    )

    assert res.text == "Check the echocardiography report."
    assert seen_payloads[0]["url"] == "https://api.example.test/v1/chat/completions"
    assert seen_payloads[0]["auth"] == "Bearer sk-test"
    assert seen_payloads[0]["body"]["model"] == "gpt-4o-mini"
