"""Update-safe user installation, systemd units, GNOME shortcut hook, and diagnostics."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio  # noqa: E402

from myna_companion import APP_ID, __version__
from myna_companion.microphone import preferred_microphone
from myna_companion.paths import (
    COMPANION_SERVICE_PATH,
    COMPANION_SOCKET_PATH,
    CONFIG_PATH,
    LOCAL_APPLICATIONS_DIR,
    LOCAL_BIN_DIR,
    LOCAL_ICON_DIR,
    MYNA_CUSTOM_KEYBINDING_BASE,
    MYNA_DEFAULT_KEYBINDING_ID,
    MYNA_DROPIN_DIR,
    MYNA_DROPIN_PATH,
    MYNA_MICROPHONE_DROPIN_PATH,
    PROXY_SOCKET_PATH,
    STATE_PATH,
)
from myna_companion.security_utils import ensure_private_dir
from myna_companion.stt_providers import discover_local_provider_socket
from myna_companion.vocabulary import read_myna_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
VENV_BIN_DIR = REPO_ROOT / ".venv" / "bin"
ASSET_ICON_PATH = Path(__file__).resolve().parent / "assets" / f"{APP_ID}.svg"
TRIGGER_C_PATH = REPO_ROOT / "csrc" / "trigger.c"

MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_KB_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"


@dataclass(frozen=True)
class ShortcutStatus:
    path: str
    name: str
    binding: str
    command: str
    hooked: bool
    original_command: str


def _load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return dict(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    ensure_private_dir(STATE_PATH.parent)
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(STATE_PATH, 0o600)


def _systemctl_user(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=15,
    )


def _quote_desktop_exec(path: Path) -> str:
    raw = str(path)
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Executable path cannot contain control characters")
    escaped_pct = raw.replace("%", "%%")
    if any(ch in escaped_pct for ch in (' ', '"', '\\', '$', '`')):
        escaped = (
            escaped_pct.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"{escaped}"'
    return escaped_pct


def _quote_systemd_exec(path: Path) -> str:
    raw = str(path)
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Executable path cannot contain control characters")
    if any(ch in raw for ch in (' ', '"', '\\', '%')):
        escaped = raw.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'"{escaped}"'
    return raw


def trigger_binary_path() -> Path:
    return LOCAL_BIN_DIR / "myna-companion-trigger"


def install_executables() -> None:
    LOCAL_BIN_DIR.mkdir(parents=True, exist_ok=True)
    py_quoted = shlex.quote(str(VENV_BIN_DIR / "python"))

    for name in ("myna-companion", "myna-companiond", "myna-companionctl"):
        target = VENV_BIN_DIR / name
        dest = LOCAL_BIN_DIR / name
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        if target.exists():
            dest.symlink_to(target)
        else:
            mod = {
                "myna-companion": "myna_companion.ui.app",
                "myna-companiond": "myna_companion.daemon",
                "myna-companionctl": "myna_companion.cli",
            }[name]
            dest.write_text(
                f"#!/bin/sh\nexec {py_quoted} -m {mod} \"$@\"\n",
                encoding="utf-8",
            )
            os.chmod(dest, 0o755)

    trig_dest = trigger_binary_path()
    gcc = shutil.which("gcc")
    if gcc and TRIGGER_C_PATH.exists():
        if trig_dest.exists() or trig_dest.is_symlink():
            trig_dest.unlink()
        subprocess.run(
            [
                gcc,
                "-O2",
                "-Wall",
                "-Wextra",
                "-fstack-protector-strong",
                "-D_FORTIFY_SOURCE=2",
                "-fPIE",
                "-pie",
                "-Wl,-z,relro,-z,now",
                "-o",
                str(trig_dest),
                str(TRIGGER_C_PATH),
            ],
            check=True,
            timeout=20,
        )
        os.chmod(trig_dest, 0o755)
    else:
        if trig_dest.exists() or trig_dest.is_symlink():
            trig_dest.unlink()
        trig_dest.write_text(
            f"#!/bin/sh\nexec {py_quoted} -m myna_companion.trigger \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(trig_dest, 0o755)


def install_desktop_assets() -> None:
    LOCAL_ICON_DIR.mkdir(parents=True, exist_ok=True)
    icon_dest = LOCAL_ICON_DIR / f"{APP_ID}.svg"
    shutil.copy2(ASSET_ICON_PATH, icon_dest)

    LOCAL_APPLICATIONS_DIR.mkdir(parents=True, exist_ok=True)
    desktop_path = LOCAL_APPLICATIONS_DIR / f"{APP_ID}.desktop"
    desktop_path.write_text(
        "\n".join(
            [
                "[Desktop Entry]",
                "Type=Application",
                "Name=Myna Companion",
                "GenericName=Dictation AI Companion",
                "Comment=AI rewrite, online Google STT & TTS companion for Myna dictation",
                f"Exec={_quote_desktop_exec(LOCAL_BIN_DIR / 'myna-companion')}",
                f"Icon={APP_ID}",
                "Terminal=false",
                "Categories=Utility;Accessibility;GNOME;GTK;",
                f"StartupWMClass={APP_ID}",
                "StartupNotify=true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    if updater := shutil.which("gtk-update-icon-cache"):
        subprocess.run(
            [updater, "-f", "-t", str(LOCAL_ICON_DIR.parent.parent)],
            capture_output=True,
            timeout=10,
        )


def install_systemd_units() -> None:
    COMPANION_SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)

    COMPANION_SOCKET_PATH.write_text(
        "\n".join(
            [
                "[Unit]",
                "Description=Myna Companion Backend Proxy Socket",
                "",
                "[Socket]",
                "ListenStream=%t/snap.myna/companion-backend.sock",
                "DirectoryMode=0700",
                "SocketMode=0600",
                "RemoveOnStop=true",
                "",
                "[Install]",
                "WantedBy=sockets.target",
                "",
            ]
        ),
        encoding="utf-8",
    )

    COMPANION_SERVICE_PATH.write_text(
        "\n".join(
            [
                "[Unit]",
                "Description=Myna Companion Daemon (STT Proxy, AI Rewrite & TTS)",
                "Requires=myna-companion.socket",
                "After=myna-companion.socket graphical-session.target",
                "PartOf=graphical-session.target",
                "",
                "[Service]",
                "Type=simple",
                f"ExecStart={_quote_systemd_exec(LOCAL_BIN_DIR / 'myna-companiond')}",
                "Restart=on-failure",
                "RestartSec=2s",
                "Environment=PYTHONUNBUFFERED=1",
                "",
                "[Install]",
                "WantedBy=default.target",
                "",
            ]
        ),
        encoding="utf-8",
    )

    write_myna_dropin()


def write_myna_dropin() -> None:
    MYNA_DROPIN_DIR.mkdir(parents=True, exist_ok=True)
    MYNA_DROPIN_PATH.write_text(
        "\n".join(
            [
                "[Unit]",
                "Wants=myna-companion.socket myna-companion.service",
                "After=myna-companion.socket",
                "",
                "[Service]",
                "Environment=MYNA_BACKEND_SOCKET=%t/snap.myna/companion-backend.sock",
                "",
            ]
        ),
        encoding="utf-8",
    )


def is_proxy_dropin_enabled() -> bool:
    return MYNA_DROPIN_PATH.exists()


def enable_proxy_dropin() -> None:
    write_myna_dropin()
    _systemctl_user("daemon-reload")
    _systemctl_user("enable", "--now", "myna-companion.socket", "myna-companion.service")
    _systemctl_user("restart", "snap.myna.myna.service", check=False)


def bypass_proxy_dropin() -> None:
    if MYNA_DROPIN_PATH.exists():
        MYNA_DROPIN_PATH.unlink()
    _systemctl_user("daemon-reload")
    _systemctl_user("restart", "snap.myna.myna.service", check=False)


def _find_myna_keybinding_path() -> str | None:
    try:
        mk = Gio.Settings.new(MEDIA_KEYS_SCHEMA)
        paths = list(mk.get_strv("custom-keybindings"))
    except Exception:
        return None

    default_path = f"{MYNA_CUSTOM_KEYBINDING_BASE}/{MYNA_DEFAULT_KEYBINDING_ID}/"
    if default_path in paths:
        return default_path

    for p in paths:
        try:
            kb = Gio.Settings.new_with_path(CUSTOM_KB_SCHEMA, p)
            cmd = kb.get_string("command").lower()
            if "myna.toggle" in cmd or "myna-companion-trigger" in cmd:
                return p
        except Exception:
            continue
    return None


def get_shortcut_status() -> ShortcutStatus | None:
    path = _find_myna_keybinding_path()
    if not path:
        return None
    kb = Gio.Settings.new_with_path(CUSTOM_KB_SCHEMA, path)
    cmd = kb.get_string("command")
    name = kb.get_string("name")
    binding = kb.get_string("binding")
    state = _load_state()
    orig = str(state.get("original_shortcut_command") or "/snap/bin/myna.toggle")
    trig_raw = str(trigger_binary_path())
    trig = shlex.quote(trig_raw) if any(ch in trig_raw for ch in (' ', '"', "'", '\\')) else trig_raw
    hooked = cmd == trig or "myna-companion-trigger" in cmd
    return ShortcutStatus(
        path=path,
        name=name,
        binding=binding,
        command=cmd,
        hooked=hooked,
        original_command=orig,
    )


def hook_gnome_shortcut() -> ShortcutStatus | None:
    status = get_shortcut_status()
    if status is None:
        return None
    trig_raw = str(trigger_binary_path())
    trig = shlex.quote(trig_raw) if any(ch in trig_raw for ch in (' ', '"', "'", '\\')) else trig_raw
    if not status.hooked:
        state = _load_state()
        state["original_shortcut_path"] = status.path
        state["original_shortcut_command"] = status.command
        state["original_shortcut_binding"] = status.binding
        _save_state(state)

    kb = Gio.Settings.new_with_path(CUSTOM_KB_SCHEMA, status.path)
    kb.set_string("command", trig)
    Gio.Settings.sync()
    return get_shortcut_status()


def restore_gnome_shortcut() -> ShortcutStatus | None:
    state = _load_state()
    status = get_shortcut_status()
    path = status.path if status else state.get("original_shortcut_path")
    if not path:
        return None
    orig = str(state.get("original_shortcut_command") or "/snap/bin/myna.toggle")
    kb = Gio.Settings.new_with_path(CUSTOM_KB_SCHEMA, str(path))
    kb.set_string("command", orig)
    Gio.Settings.sync()
    return get_shortcut_status()


def install_all(*, hook_shortcut: bool = True) -> dict[str, Any]:
    install_executables()
    install_desktop_assets()
    install_systemd_units()

    _systemctl_user("daemon-reload")
    _systemctl_user("enable", "myna-companion.socket", "myna-companion.service")
    _systemctl_user("restart", "myna-companion.socket")
    _systemctl_user("restart", "myna-companion.service")
    _systemctl_user("restart", "snap.myna.myna.service", check=False)

    kb_status = hook_gnome_shortcut() if hook_shortcut else get_shortcut_status()
    return {
        "executables_dir": str(LOCAL_BIN_DIR),
        "proxy_dropin": str(MYNA_DROPIN_PATH),
        "shortcut_hooked": kb_status.hooked if kb_status else False,
        "shortcut_binding": kb_status.binding if kb_status else None,
    }


def uninstall_all() -> None:
    restore_gnome_shortcut()
    _systemctl_user(
        "disable", "--now", "myna-companion.service", "myna-companion.socket", check=False
    )
    for path in (
        MYNA_DROPIN_PATH,
        MYNA_MICROPHONE_DROPIN_PATH,
        COMPANION_SERVICE_PATH,
        COMPANION_SOCKET_PATH,
        LOCAL_APPLICATIONS_DIR / f"{APP_ID}.desktop",
        LOCAL_ICON_DIR / f"{APP_ID}.svg",
        LOCAL_BIN_DIR / "myna-companion",
        LOCAL_BIN_DIR / "myna-companiond",
        LOCAL_BIN_DIR / "myna-companionctl",
        trigger_binary_path(),
    ):
        if path.exists() or path.is_symlink():
            path.unlink()
    _systemctl_user("daemon-reload", check=False)
    _systemctl_user("restart", "snap.myna.myna.service", check=False)


def _cmd_out(cmd: list[str], timeout_s: float = 3.0) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        out = res.stdout.strip()
        return out if out else res.stderr.strip()
    except Exception as exc:
        return f"error: {exc}"


def get_system_packages_summary() -> dict[str, str]:
    myna_ver = _cmd_out(["snap", "list", "myna"])
    parakeet_ver = _cmd_out(["snap", "list", "myna-parakeet"])
    config_ver = _cmd_out(["dpkg-query", "-W", "-f=${Version}", "myna-config"])
    return {
        "myna_snap": myna_ver.splitlines()[-1] if myna_ver else "unknown",
        "myna_parakeet_snap": parakeet_ver.splitlines()[-1] if parakeet_ver else "unknown",
        "myna_config_deb": config_ver or "unknown",
    }


def collect_diagnostics(daemon_status: dict[str, Any] | None = None) -> str:
    pkgs = get_system_packages_summary()
    local_sock, local_name = discover_local_provider_socket()
    shortcut = get_shortcut_status()
    myna_settings = read_myna_settings()

    sock_state = _cmd_out(["systemctl", "--user", "is-active", "myna-companion.socket"])
    svc_state = _cmd_out(["systemctl", "--user", "is-active", "myna-companion.service"])
    myna_state = _cmd_out(["systemctl", "--user", "is-active", "snap.myna.myna.service"])

    lines = [
        f"Myna Companion v{__version__}",
        f"Config file: {CONFIG_PATH} ({'exists' if CONFIG_PATH.exists() else 'defaults'})",
        "",
        "[Upstream Myna Packages — untouched]",
        f"  myna snap:         {pkgs['myna_snap']}",
        f"  myna-parakeet:     {pkgs['myna_parakeet_snap']}",
        f"  myna-config deb:   {pkgs['myna_config_deb']}",
        f"  Myna vocabulary:   {len(myna_settings.vocabulary)} entries",
        f"  Myna HUD / mode:   {myna_settings.hud_style} / {myna_settings.streaming_mode}",
        "",
        "[Systemd & Sockets]",
        f"  myna-companion.socket: {sock_state}",
        f"  myna-companion.service:{svc_state}",
        f"  snap.myna.myna.service:{myna_state}",
        f"  Proxy drop-in:         {'enabled' if is_proxy_dropin_enabled() else 'bypassed'} ({MYNA_DROPIN_PATH})",
        f"  Proxy socket path:     {PROXY_SOCKET_PATH} ({'exists' if PROXY_SOCKET_PATH.exists() else 'absent'})",
        f"  Local provider:        {local_name} -> {local_sock}",
        "",
        "[Wayland Input & Audio]",
        f"  /dev/uinput writable:  {os.access('/dev/uinput', os.W_OK)}",
        f"  ydotool:               {shutil.which('ydotool') or 'missing'}",
        f"  wl-copy / wl-paste:    {shutil.which('wl-copy') or 'missing'}",
        f"  pw-play:               {shutil.which('pw-play') or 'missing'}",
        f"  Preferred microphone:  {preferred_microphone() or 'system default'}",
    ]
    if shortcut:
        lines.extend(
            [
                "",
                "[GNOME Shortcut]",
                f"  Name:    {shortcut.name}",
                f"  Binding: {shortcut.binding}",
                f"  Command: {shortcut.command} ({'hooked' if shortcut.hooked else 'stock'})",
            ]
        )
    if daemon_status:
        safe = {
            k: v
            for k, v in daemon_status.items()
            if "key" not in k.lower() or k.endswith("_configured")
        }
        lines.extend(["", "[Live Daemon Status]", json.dumps(safe, indent=2)])
    return "\n".join(lines)
