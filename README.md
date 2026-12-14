# Myna Companion

An update-safe companion daemon and native GTK4/Libadwaita app for [Canonical Myna](https://github.com/canonical/myna) on Ubuntu Desktop (GNOME / Wayland).

## Features

- **Update-safe Myna integration** — Never modifies `/snap/myna`, `/snap/myna-parakeet`, or `myna-config` PPA files. Uses `MYNA_BACKEND_SOCKET` via a systemd user drop-in and hooks GNOME's custom dictation keybinding cleanly (with 1-click **Bypass** / **Restore stock**).
- **Double-tap & Auto-rewrite AI modes** —
  - **Double-tap mode:** Single tap dictates as normal (0 ms added delay when starting or stopping). Double-tapping your dictation key within the post-dictation window rewrites your last utterance (or highlighted selection) in place using `/dev/uinput` BackSpace + IBus `CommitText` (or clipboard paste fallback).
  - **Auto-rewrite mode:** Holds the commit inside the backend proxy, polishes the transcript with your active profile, and hands Myna the final text with zero flicker.
- **Google Gemini & OpenAI-compatible LLMs** — Uses `gemini-3.5-flash-lite` by default for Google rewrites and supports other Gemini models and any `/v1/chat/completions` endpoint (OpenAI, OpenRouter, Groq, or local Ollama), with API keys encrypted in GNOME Keyring (`libsecret`).
- **Online Google STT with seamless offline fallback** — Choose live transcription, a single pass after recording, or both. With local fallback enabled, audio can be replayed to `myna-parakeet` if Google is unavailable.
- **Google Gemini 3.8 Flash TTS** — Optional PipeWire speech output (`gemini-3.8-flash-tts` / `gemini-3.8-flash-lite-tts`) for previewing, auto-speaking rewrites, or reading history entries/selections aloud.
- **Native GTK4 / Libadwaita UI** — Matches `myna-config` design conventions with **Rewrite**, **Models**, **History**, and **System** views.

## Installation

```bash
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/myna-companionctl install
```

Launch the settings UI via the GNOME app grid (**Myna Companion**) or `.venv/bin/myna-companion`.

## Microphone selection and testing

Open **System → Microphone** to choose Myna’s input. Select a device and click **Test**, then speak for three seconds. The test shows whether the device is muted, quiet, or picking up a signal. It measures levels locally without saving or uploading audio.

Click **Apply** to restart Myna with the selected input. The desktop’s default microphone stays as configured. If the selected device disconnects, reconnect it or choose **System default** and click **Apply**.

## Google transcription modes and costs

For local dictation with AI rewriting, open **Models → Local transcription + AI rewrite** and click **Use preset**. Parakeet transcribes locally, and the configured rewrite model receives the transcript. The preset turns off automatic read-aloud and keeps the current rewrite trigger. If rewriting was off, it enables Auto.

Choose a Google mode in **Models → Google STT mode**. Estimates are in USD for the paid Gemini Developer API tier, checked November 23, 2026.

| Mode | When text appears | Google model | Per minute | Per hour |
| --- | --- | --- | ---: | ---: |
| Live | Previews while speaking, final text from the live session | `gemini-3.5-transcribe-live` | $0.009 | $0.54 |
| Batch at the end | Final text after recording stops | `gemini-3.5-transcribe` | $0.005 | $0.31 |
| Both | Live previews while speaking, batch transcript after recording stops | `gemini-3.5-transcribe-live` and `gemini-3.5-transcribe` | $0.014 | $0.84 |

Both is the default for new configurations. Existing configurations keep the live or batch model they previously used. If the batch request fails in Both mode and live text is available, the companion uses the live text.

Google's estimates assume 25 audio tokens per second and 175 output text tokens per minute. Actual charges depend on audio sent, including recorded pauses, and the transcript length. Both sends the audio to both models when both requests succeed. Google currently lists a free tier for both models, with limits that depend on the project. Local Parakeet sends no audio to Google for transcription. Google rewrites and text-to-speech have separate rates. [Google Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-transcribe-live)

See request and quota usage for the API key's project in [Google AI Studio Usage](https://aistudio.google.com/usage). See billed costs for the project in [Google Cloud Billing Reports](https://console.cloud.google.com/billing/reports).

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
