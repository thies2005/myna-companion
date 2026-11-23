# Myna Companion

An update-safe companion daemon and native GTK4/Libadwaita app for [Canonical Myna](https://github.com/canonical/myna) on Ubuntu Desktop (GNOME / Wayland).

## Features

- **Update-safe Myna integration** — Never modifies `/snap/myna`, `/snap/myna-parakeet`, or `myna-config` PPA files. Uses `MYNA_BACKEND_SOCKET` via a systemd user drop-in and hooks GNOME's custom dictation keybinding cleanly (with 1-click **Bypass** / **Restore stock**).
- **Double-tap & Auto-rewrite AI modes** —
  - **Double-tap mode:** Single tap dictates as normal (0 ms added delay when starting or stopping). Double-tapping your dictation key within the post-dictation window rewrites your last utterance (or highlighted selection) in place using `/dev/uinput` BackSpace + IBus `CommitText` (or clipboard paste fallback).
  - **Auto-rewrite mode:** Holds the commit inside the backend proxy, polishes the transcript with your active profile, and hands Myna the final text with zero flicker.
- **Google Gemini & OpenAI-compatible LLMs** — Supports Google Gemini models (`gemini-2.5-flash`, etc.) and any `/v1/chat/completions` endpoint (OpenAI, OpenRouter, Groq, or local Ollama), with API keys encrypted in GNOME Keyring (`libsecret`).
- **Online Google STT with seamless offline fallback** — Streams 16 kHz PCM audio (plus your Myna vocabulary) to `gemini-3.5-transcribe-live` / `gemini-3.5-transcribe` when online, and transparently replays buffered audio to local `myna-parakeet` if offline or unreachable.
- **Google Gemini 3.8 Flash TTS** — Optional PipeWire speech output (`gemini-3.8-flash-tts` / `gemini-3.8-flash-lite-tts`) for previewing, auto-speaking rewrites, or reading history entries/selections aloud.
- **Native GTK4 / Libadwaita UI** — Matches `myna-config` design conventions with **Rewrite**, **Models**, **History**, and **System** views.

## Installation

```bash
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/myna-companionctl install
```

Launch the settings UI via the GNOME app grid (**Myna Companion**) or `.venv/bin/myna-companion`.

## CLI Commands

```bash
myna-companionctl status            # Live JSON daemon status
myna-companionctl diagnostics       # Non-sensitive system diagnostics report
myna-companionctl bypass            # Bypass backend proxy without uninstalling
myna-companionctl enable-proxy      # Re-enable backend proxy
myna-companionctl restore-shortcut  # Restore stock /snap/bin/myna.toggle binding
myna-companionctl hook-shortcut     # Re-hook GNOME shortcut to myna-companion-trigger
myna-companionctl uninstall         # Cleanly remove units and restore stock Myna
```

## License

MIT
