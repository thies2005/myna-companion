import json
import subprocess
from array import array

import pytest

from myna_companion import microphone as audio


def test_list_microphones_excludes_playback_monitors(monkeypatch):
    sources = [
        {"name": "built-in", "description": "Built-in mic", "mute": True},
        {"name": "usb", "mute": False},
        {"name": "speakers.monitor", "mute": False},
        {"name": "loopback", "mute": False, "monitor_of_sink": 7},
    ]
    monkeypatch.setattr(audio, "_run", lambda *_args: json.dumps(sources))

    assert audio.list_microphones() == [
        audio.Microphone("built-in", "Built-in mic", True),
        audio.Microphone("usb", "usb", False),
    ]


def test_selection_sets_myna_target_and_system_default_removes_it(monkeypatch, tmp_path):
    dropin = tmp_path / "snap.myna.myna.service.d" / "companion-microphone.conf"
    calls = []
    monkeypatch.setattr(audio, "MYNA_MICROPHONE_DROPIN_PATH", dropin)
    monkeypatch.setattr(audio, "list_microphones", lambda: [audio.Microphone("usb%mic", "USB", False)])
    monkeypatch.setattr(audio, "_run", lambda *args: calls.append(args))

    audio.apply_microphone("usb%mic")

    assert audio.preferred_microphone() == "usb%mic"
    assert dropin.read_text() == '[Service]\nExecStart=\nExecStart=:/usr/bin/snap run myna --target "usb%%mic"\n'
    expected_calls = [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "restart", "snap.myna.myna.service"),
    ]
    assert calls == expected_calls

    audio.apply_microphone("usb%mic")
    assert calls == expected_calls

    with pytest.raises(RuntimeError, match="disconnected"):
        audio.apply_microphone("unplugged")
    assert audio.preferred_microphone() == "usb%mic"

    audio.apply_microphone("")
    assert not dropin.exists()
    assert audio.preferred_microphone() == ""
    assert calls == expected_calls * 2


def test_failed_restart_restores_previous_microphone(monkeypatch, tmp_path):
    dropin = tmp_path / "companion-microphone.conf"
    previous = f'[Service]\nExecStart=\n{audio.TARGET_COMMAND}"old"\n'
    dropin.write_text(previous)
    restarts = []

    def run(*args):
        if "restart" in args:
            restarts.append(audio.preferred_microphone())
            if len(restarts) == 1:
                raise RuntimeError("restart failed")

    monkeypatch.setattr(audio, "MYNA_MICROPHONE_DROPIN_PATH", dropin)
    monkeypatch.setattr(audio, "list_microphones", lambda: [audio.Microphone("usb", "USB", False)])
    monkeypatch.setattr(audio, "_run", run)

    with pytest.raises(RuntimeError, match="restart failed"):
        audio.apply_microphone("usb")

    assert dropin.read_text() == previous
    assert restarts == ["usb", "old"]


def test_test_microphone_identifies_muted_system_default(monkeypatch):
    monkeypatch.setattr(audio, "_run", lambda *_args: "built-in")
    monkeypatch.setattr(audio, "list_microphones", lambda: [audio.Microphone("built-in", "Built-in", True)])
    assert "Built-in is muted" in audio.test_microphone("")


@pytest.mark.parametrize("selection", ["", "usb"])
def test_test_microphone_uses_default_route_or_pins_selected_input(monkeypatch, selection):
    monkeypatch.setattr(audio, "list_microphones", lambda: [audio.Microphone("usb", "USB", False)])
    monkeypatch.setattr(audio, "default_microphone_name", lambda: "usb")

    def record(command, *, capture_output, timeout, check):
        assert [arg for arg in command if arg.startswith("--target=")] == (["--target=usb"] if selection else [])
        props = next(arg for arg in command if arg.startswith("--properties="))
        assert "node.dont-move = true" in props
        assert "state.restore-target = false" in props
        assert ("node.dont-fallback = true" in props) == bool(selection)
        assert "--raw" in command
        assert command[-1] == "-"
        assert timeout == 3
        raise subprocess.TimeoutExpired(command, timeout, output=array("h", [8192, -8192]).tobytes())

    monkeypatch.setattr(audio.subprocess, "run", record)
    assert audio.test_microphone(selection) == "Input detected on USB (-12 dBFS peak)."


def test_missing_pipewire_target_has_a_readable_error(monkeypatch):
    monkeypatch.setattr(audio, "list_microphones", lambda: [audio.Microphone("usb", "USB", False)])

    def record(command, **_kwargs):
        raise subprocess.CalledProcessError(
            1, command, stderr=b"stream node 74 error: defined target not found\nremote error: id=2 seq:37 res:-2"
        )

    monkeypatch.setattr(audio.subprocess, "run", record)
    assert audio.test_microphone("usb") == "Could not open USB. Refresh the microphone list and try again."


@pytest.mark.parametrize(
    ("samples", "message"),
    [([], "No audio received"), ([0], "No input signal"), ([1], "Very low input")],
)
def test_quiet_or_empty_input_is_reported(samples, message):
    assert audio.microphone_test_result(array("h", samples).tobytes(), "USB").startswith(message)
