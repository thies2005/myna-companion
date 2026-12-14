"""TOML configuration model, defaults, and atomic persistence."""

from __future__ import annotations

import logging
import os
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from myna_companion.paths import CONFIG_PATH
from myna_companion.security_utils import ensure_private_dir, validate_openai_base_url

log = logging.getLogger(__name__)

REWRITE_MODES = ("double_tap", "auto", "off")
STT_GOOGLE_MODELS = (
    "gemini-3.5-transcribe-live",
    "gemini-3.5-transcribe",
)
LLM_PROVIDERS = ("google", "openai_compat")
TTS_GOOGLE_MODELS = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
)
TTS_VOICES = ("Kore", "Puck", "Charon", "Fenrir", "Aoede", "Zephyr", "Leda", "Orus")
INJECT_METHODS = ("ibus", "clipboard")

OPENAI_COMPAT_PRESETS: list[tuple[str, str, str]] = [
    ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini"),
    ("OpenRouter", "https://openrouter.ai/api/v1", "google/gemini-2.5-flash"),
    ("Groq", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    ("Local Ollama", "http://127.0.0.1:11434/v1", "qwen2.5:7b"),
]


@dataclass
class RewriteProfile:
    id: str
    name: str
    description: str
    system_prompt: str
    builtin: bool = False


def default_profiles() -> list[RewriteProfile]:
    return [
        RewriteProfile(
            id="cleanup",
            name="Clean & Punctuate",
            description="Fix grammar, remove fillers, preserve original tone & language",
            system_prompt=(
                "Clean up the dictated speech transcript. Fix punctuation, capitalization, and grammar, "
                "remove verbal fillers (um, uh, ah, äh, öhm, like when used as filler), and resolve "
                "self-corrections cleanly. Keep the exact original language, meaning, and tone."
            ),
            builtin=True,
        ),
        RewriteProfile(
            id="formal",
            name="Email / Formal",
            description="Polished, concise prose suitable for emails & colleagues",
            system_prompt=(
                "Rewrite the dictated text into clear, polite, well-structured professional prose "
                "suitable for an email or workplace message. Keep the original language and facts intact."
            ),
            builtin=True,
        ),
        RewriteProfile(
            id="translate",
            name="Translate DE ↔ EN",
            description="Natural translation between German and English",
            system_prompt=(
                "If the dictated text is in German, translate it naturally into idiomatic English. "
                "If it is in English, translate it naturally into idiomatic German. Preserve names, "
                "technical terms, and numbers accurately."
            ),
            builtin=True,
        ),
        RewriteProfile(
            id="technical",
            name="Medical & Technical",
            description="Preserve clinical & engineering terminology and structure",
            system_prompt=(
                "Clean and format this dictated technical or medical note. Fix punctuation and phrasing, "
                "preserve all anatomical, clinical, scientific, and software engineering terminology "
                "accurately, and keep the original language."
            ),
            builtin=True,
        ),
        RewriteProfile(
            id="concise",
            name="Concise / Summary",
            description="Tighten rambling speech into crisp, direct sentences",
            system_prompt=(
                "Condense the dictated speech into clear, concise, direct wording without losing any key "
                "details, action items, or numbers. Keep the original language."
            ),
            builtin=True,
        ),
    ]


@dataclass
class RewriteConfig:
    mode: str = "double_tap"  # "double_tap" | "auto" | "off"
    double_tap_ms: int = 320
    rewrite_window_s: int = 60
    active_profile_id: str = "cleanup"
    include_myna_vocabulary: bool = True
    rewrite_selection_fallback: bool = True
    inject_method: str = "ibus"  # "ibus" | "clipboard"
    backspace_delay_ms: int = 3
    max_backspace_chars: int = 1500
    notify_on_rewrite: bool = True


@dataclass
class SttConfig:
    online_enabled: bool = True
    google_model: str = "gemini-3.5-transcribe-live"
    fallback_to_local: bool = True
    timeout_s: float = 12.0
    smart_cleanup: bool = True
    notify_on_fallback: bool = True


@dataclass
class LlmConfig:
    provider: str = "google"  # "google" | "openai_compat"
    google_model: str = "gemini-2.5-flash"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    temperature: float = 0.2
    timeout_s: float = 20.0


@dataclass
class TtsConfig:
    enabled: bool = True
    model: str = "gemini-3.8-flash-tts"
    voice: str = "Kore"
    style_instruction: str = ""
    auto_speak_rewritten: bool = False


@dataclass
class HistoryConfig:
    enabled: bool = True
    max_entries: int = 200


@dataclass
class CompanionConfig:
    rewrite: RewriteConfig = field(default_factory=RewriteConfig)
    stt: SttConfig = field(default_factory=SttConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    profiles: list[RewriteProfile] = field(default_factory=default_profiles)

    def active_profile(self) -> RewriteProfile:
        for p in self.profiles:
            if p.id == self.rewrite.active_profile_id:
                return p
        return self.profiles[0] if self.profiles else default_profiles()[0]

    def profile_by_id(self, profile_id: str | None) -> RewriteProfile:
        if profile_id:
            for p in self.profiles:
                if p.id == profile_id:
                    return p
        return self.active_profile()


def _merge_dataclass(dc_cls: type[Any], raw: dict[str, Any] | None) -> Any:
    defaults = dc_cls()
    if not isinstance(raw, dict):
        return defaults
    kwargs = {}
    for field_name in defaults.__dataclass_fields__:
        default_val = getattr(defaults, field_name)
        val = raw.get(field_name, default_val)
        expected = type(default_val)
        try:
            if expected is bool:
                kwargs[field_name] = bool(val)
            elif expected is int:
                if isinstance(val, bool):
                    raise TypeError("bool is not int")
                kwargs[field_name] = int(val)
            elif expected is float:
                if isinstance(val, bool):
                    raise TypeError("bool is not float")
                kwargs[field_name] = float(val)
            elif expected is str:
                kwargs[field_name] = str(val)
            else:
                kwargs[field_name] = val
        except (ValueError, TypeError):
            log.warning(
                "Invalid config value for %s.%s=%r; using default %r",
                dc_cls.__name__,
                field_name,
                val,
                default_val,
            )
            kwargs[field_name] = default_val
    return dc_cls(**kwargs)


def _validate_config(cfg: CompanionConfig) -> CompanionConfig:
    if cfg.rewrite.mode not in REWRITE_MODES:
        cfg.rewrite.mode = "double_tap"
    cfg.rewrite.double_tap_ms = max(150, min(800, cfg.rewrite.double_tap_ms))
    cfg.rewrite.rewrite_window_s = max(5, min(600, cfg.rewrite.rewrite_window_s))
    cfg.rewrite.backspace_delay_ms = max(1, min(30, cfg.rewrite.backspace_delay_ms))
    cfg.rewrite.max_backspace_chars = max(50, min(5000, cfg.rewrite.max_backspace_chars))
    if cfg.rewrite.inject_method not in INJECT_METHODS:
        cfg.rewrite.inject_method = "ibus"

    if cfg.stt.google_model not in STT_GOOGLE_MODELS:
        cfg.stt.google_model = STT_GOOGLE_MODELS[0]
    cfg.stt.timeout_s = max(2.0, min(60.0, cfg.stt.timeout_s))

    if cfg.llm.provider not in LLM_PROVIDERS:
        cfg.llm.provider = "google"
    ok_url, url_or_err = validate_openai_base_url(cfg.llm.openai_base_url)
    if ok_url:
        cfg.llm.openai_base_url = url_or_err
    else:
        log.warning("Invalid openai_base_url (%s); falling back to default", url_or_err)
        cfg.llm.openai_base_url = LlmConfig.openai_base_url
    cfg.llm.temperature = max(0.0, min(2.0, cfg.llm.temperature))
    cfg.llm.timeout_s = max(2.0, min(120.0, cfg.llm.timeout_s))

    if cfg.tts.model not in TTS_GOOGLE_MODELS:
        cfg.tts.model = TTS_GOOGLE_MODELS[0]
    if cfg.tts.voice not in TTS_VOICES:
        cfg.tts.voice = TTS_VOICES[0]

    cfg.history.max_entries = max(10, min(5000, cfg.history.max_entries))

    if not cfg.profiles:
        cfg.profiles = default_profiles()
    if not any(p.id == cfg.rewrite.active_profile_id for p in cfg.profiles):
        cfg.rewrite.active_profile_id = cfg.profiles[0].id
    return cfg


def load_config(path: Path = CONFIG_PATH) -> CompanionConfig:
    if not path.exists():
        return CompanionConfig()
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.warning("Failed to parse config %s (%s); using defaults", path, exc)
        return CompanionConfig()

    profiles_raw = raw.get("profiles")
    profiles: list[RewriteProfile] = []
    if isinstance(profiles_raw, list) and profiles_raw:
        for item in profiles_raw:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            name = str(item.get("name") or pid).strip()
            prompt = str(item.get("system_prompt") or "").strip()
            if pid and name and prompt:
                profiles.append(
                    RewriteProfile(
                        id=pid,
                        name=name,
                        description=str(item.get("description") or "").strip(),
                        system_prompt=prompt,
                        builtin=bool(item.get("builtin", False)),
                    )
                )
    if not profiles:
        profiles = default_profiles()

    cfg = CompanionConfig(
        rewrite=_merge_dataclass(RewriteConfig, raw.get("rewrite")),
        stt=_merge_dataclass(SttConfig, raw.get("stt")),
        llm=_merge_dataclass(LlmConfig, raw.get("llm")),
        tts=_merge_dataclass(TtsConfig, raw.get("tts")),
        history=_merge_dataclass(HistoryConfig, raw.get("history")),
        profiles=profiles,
    )
    return _validate_config(cfg)


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    s = str(val)
    if "\n" in s and "\r" not in s and '"""' not in s and not s.endswith('"'):
        escaped = s.replace("\\", "\\\\")
        return f'"""\n{escaped}"""'
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def serialize_config(cfg: CompanionConfig) -> str:
    cfg = _validate_config(cfg)
    lines: list[str] = ["# Myna Companion configuration\n"]
    for section_name, obj in (
        ("rewrite", cfg.rewrite),
        ("stt", cfg.stt),
        ("llm", cfg.llm),
        ("tts", cfg.tts),
        ("history", cfg.history),
    ):
        lines.append(f"[{section_name}]")
        for key, val in asdict(obj).items():
            lines.append(f"{key} = {_toml_value(val)}")
        lines.append("")

    for profile in cfg.profiles:
        lines.append("[[profiles]]")
        for key, val in asdict(profile).items():
            lines.append(f"{key} = {_toml_value(val)}")
        lines.append("")
    return "\n".join(lines)


def save_config(cfg: CompanionConfig, path: Path = CONFIG_PATH) -> None:
    ensure_private_dir(path.parent)
    text = serialize_config(cfg)
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
