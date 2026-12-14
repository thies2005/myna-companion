"""Discover PipeWire inputs, configure Myna capture, and measure input levels."""

from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
from array import array
from dataclasses import dataclass
from pathlib import Path

from myna_companion.paths import MYNA_MICROPHONE_DROPIN_PATH

MYNA_SERVICE = "snap.myna.myna.service"
TARGET_COMMAND = "ExecStart=:/usr/bin/snap run myna --target "
TEST_SECONDS = 3


@dataclass(frozen=True)
class Microphone:
    name: str
    description: str
    muted: bool


def _run(*args: str) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=10, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr.strip() or f"{args[0]} exited with status {exc.returncode}") from exc
    return result.stdout.strip()


def list_microphones() -> list[Microphone]:
    sources = json.loads(_run("pactl", "--format=json", "list", "sources"))
    return [
        Microphone(source["name"], source.get("description") or source["name"], source["mute"])
        for source in sources
        if not source["name"].endswith(".monitor")
        and source.get("monitor_of_sink") in (None, "", 4294967295)
        and source.get("properties", {}).get("device.class") != "monitor"
    ]


def default_microphone_name() -> str:
    return _run("pactl", "get-default-source")


def preferred_microphone() -> str:
    try:
        config = MYNA_MICROPHONE_DROPIN_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in config.splitlines():
        if line.startswith(TARGET_COMMAND):
            try:
                parsed = json.loads(line.removeprefix(TARGET_COMMAND))
            except (ValueError, TypeError):
                return ""
            return parsed.replace("%%", "%") if isinstance(parsed, str) else ""
    return ""


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mic-", suffix=".conf", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def apply_microphone(name: str) -> None:
    """Set Myna's native --target without changing the desktop's default input."""
    if name == preferred_microphone():
        return
    if name and not any(mic.name == name for mic in list_microphones()):
        raise RuntimeError("The selected microphone is disconnected. Refresh the device list.")

    path = MYNA_MICROPHONE_DROPIN_PATH
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        if name:
            argument = json.dumps(name.replace("%", "%%"), ensure_ascii=False)
            _atomic_write(path, f"[Service]\nExecStart=\n{TARGET_COMMAND}{argument}\n")
        else:
            path.unlink(missing_ok=True)

        _run("systemctl", "--user", "daemon-reload")
        _run("systemctl", "--user", "restart", MYNA_SERVICE)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, previous)
        try:
            _run("systemctl", "--user", "daemon-reload")
            _run("systemctl", "--user", "restart", MYNA_SERVICE)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as restore_error:
            raise RuntimeError(f"{exc}. Could not restart Myna with the previous input: {restore_error}") from exc
        raise


def microphone_test_result(pcm: bytes, description: str) -> str:
    samples = array("h", pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return f"No audio received from {description}. Check the connection and try again."

    peak = max(abs(sample) for sample in samples) / 32768
    if peak == 0:
        return f"No input signal from {description}. Check the microphone mute and input volume."

    dbfs = 20 * math.log10(peak)
    if dbfs < -42:
        return f"Very low input from {description} ({dbfs:.0f} dBFS peak). Try raising the input volume."
    return f"Input detected on {description} ({dbfs:.0f} dBFS peak)."


def test_microphone(name: str) -> str:
    """Measure three seconds of local PCM in memory."""
    source_name = name or default_microphone_name()
    mic = next((mic for mic in list_microphones() if mic.name == source_name), None)
    if mic is None:
        return "The microphone is unavailable. Refresh the device list or choose another input."
    if mic.muted:
        return f"{mic.description} is muted. Unmute it in system Sound settings or choose another input."

    # Keep WirePlumber's saved streams and target metadata out of this short probe.
    properties = "node.dont-move = true state.restore-target = false state.restore-props = false"
    target = []
    if name:
        target = [f"--target={name}"]
        properties += " node.dont-fallback = true"
    try:
        result = subprocess.run(
            [
                "pw-record", "--raw", "--format=s16", "--rate=16000", "--channels=1",
                f"--properties={{ {properties} }}", *target, "-",
            ],
            capture_output=True,
            timeout=TEST_SECONDS,
            check=True,
        )
        pcm = result.stdout
    except subprocess.TimeoutExpired as exc:
        pcm = exc.stdout or b""
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        if "defined target not found" in detail:
            return f"Could not open {mic.description}. Refresh the microphone list and try again."
        first_line = detail.splitlines()[0] if detail else "No details from PipeWire"
        raise RuntimeError(f"Could not open {mic.description} ({first_line})") from exc
    return microphone_test_result(pcm, mic.description)
