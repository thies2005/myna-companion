"""Google transcription prices in USD for the paid Gemini Developer API tier.

Checked November 23, 2026 against https://ai.google.dev/gemini-api/docs/pricing.
"""

from __future__ import annotations

from dataclasses import dataclass

from myna_companion.config import STT_BATCH_MODEL, STT_LIVE_MODEL, stt_models_for_mode

# How Google turns a minute of dictation into billed transcription tokens.
AUDIO_TOKENS_PER_SECOND = 25
TEXT_TOKENS_PER_MINUTE = 175


@dataclass(frozen=True)
class SttPrice:
    """Prices per million tokens for one transcription model."""

    audio_input: float
    text_output: float

    @property
    def usd_per_minute(self) -> float:
        audio = AUDIO_TOKENS_PER_SECOND * 60 * self.audio_input / 1_000_000
        text = TEXT_TOKENS_PER_MINUTE * self.text_output / 1_000_000
        return audio + text


STT_PRICES: dict[str, SttPrice] = {
    STT_LIVE_MODEL: SttPrice(audio_input=3.50, text_output=21.00),
    STT_BATCH_MODEL: SttPrice(audio_input=2.00, text_output=12.00),
}


def stt_usd_per_minute(mode: str) -> float:
    """Paid-tier cost of one minute of continuous speech in an STT mode.

    The estimate includes audio sent to Google and assumes 175 output text tokens per minute.
    Actual cost varies with the length of the recording and the resulting transcript.
    """
    return sum(STT_PRICES[model].usd_per_minute for model in stt_models_for_mode(mode))


def format_usd_per_minute(mode: str) -> str:
    return f"≈ ${stt_usd_per_minute(mode):.3f}/min"
