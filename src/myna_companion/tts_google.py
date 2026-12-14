"""Google Gemini 3.8 Flash TTS engine with PipeWire playback."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import re
import shutil
import tempfile
import wave

from myna_companion.config import TtsConfig

log = logging.getLogger(__name__)


def wrap_tts_audio_as_wav(audio_bytes: bytes, mime_type: str | None) -> tuple[bytes, str]:
    """Convert raw PCM inline_data to WAV if needed, returning (bytes, extension)."""
    mt = (mime_type or "").lower()
    if "wav" in mt:
        return audio_bytes, ".wav"
    if "mpeg" in mt or "mp3" in mt:
        return audio_bytes, ".mp3"
    if "ogg" in mt or "opus" in mt:
        return audio_bytes, ".ogg"
    if audio_bytes[:4] == b"RIFF":
        return audio_bytes, ".wav"

    # Gemini TTS inline_data defaults to linear 16-bit PCM (audio/L16 or audio/pcm;rate=24000).
    rate = 24_000
    m = re.search(r"rate=(\d+)", mt)
    if m:
        parsed_rate = int(m.group(1))
        if 8_000 <= parsed_rate <= 192_000:
            rate = parsed_rate
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(audio_bytes)
    return buf.getvalue(), ".wav"


def _find_audio_player(ext: str) -> list[str] | None:
    if ext == ".wav":
        for cmd in ("pw-play", "paplay", "aplay"):
            if path := shutil.which(cmd):
                return [path]
    for cmd in ("pw-play", "ffplay", "mpv"):
        if path := shutil.which(cmd):
            if cmd == "ffplay":
                return [path, "-nodisp", "-autoexit", "-loglevel", "quiet"]
            if cmd == "mpv":
                return [path, "--no-video", "--really-quiet"]
            return [path]
    return None


class GoogleTtsEngine:
    """Synthesizes speech with Gemini 3.8 Flash TTS and plays it over PipeWire."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._generation = 0

    async def stop(self) -> None:
        self._generation += 1
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        self._proc = None

    async def synthesize(
        self,
        text: str,
        *,
        api_key: str,
        tts_cfg: TtsConfig,
        timeout_s: float = 20.0,
    ) -> tuple[bytes, str]:
        from google import genai
        from google.genai import types

        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Nothing to speak")
        if not api_key.strip():
            raise ValueError("Google Gemini API key is not configured")

        client = genai.Client(
            api_key=api_key.strip(),
            http_options=types.HttpOptions(api_version="v1beta"),
        )
        prompt = (
            f"{tts_cfg.style_instruction.strip()}: {cleaned}"
            if tts_cfg.style_instruction.strip()
            else cleaned
        )
        cfg = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=tts_cfg.voice)
                )
            ),
        )
        try:
            async with asyncio.timeout(timeout_s):
                response = await client.aio.models.generate_content(
                    model=tts_cfg.model,
                    contents=prompt,
                    config=cfg,
                )
        finally:
            with contextlib.suppress(Exception):
                await client.aio.aclose()
            with contextlib.suppress(Exception):
                client.close()

        candidates = getattr(response, "candidates", None) or []
        for cand in candidates:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    return wrap_tts_audio_as_wav(
                        bytes(inline.data), getattr(inline, "mime_type", None)
                    )
        raise RuntimeError("Gemini TTS returned no audio data")

    async def speak(self, text: str, *, api_key: str, tts_cfg: TtsConfig) -> None:
        # Interrupt any active playback immediately before waiting on the playback lock.
        await self.stop()
        my_gen = self._generation
        async with self._lock:
            if my_gen != self._generation:
                return
            audio_bytes, ext = await self.synthesize(text, api_key=api_key, tts_cfg=tts_cfg)
            if my_gen != self._generation:
                return
            player = _find_audio_player(ext)
            if not player:
                raise RuntimeError("No audio player found (expected pw-play, paplay, or ffplay)")

            fd, tmp_path = tempfile.mkstemp(prefix="myna-tts-", suffix=ext)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(audio_bytes)
                self._proc = await asyncio.create_subprocess_exec(
                    *player,
                    tmp_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await self._proc.wait()
            finally:
                self._proc = None
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
