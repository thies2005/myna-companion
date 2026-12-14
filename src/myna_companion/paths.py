"""Filesystem, socket, and systemd path definitions for Myna Companion."""

from __future__ import annotations

import os
from pathlib import Path


def _absolute_env_path(var_name: str, default: Path) -> Path:
    raw = os.environ.get(var_name, "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return default


def xdg_config_home() -> Path:
    return _absolute_env_path("XDG_CONFIG_HOME", Path.home() / ".config")


def xdg_data_home() -> Path:
    return _absolute_env_path("XDG_DATA_HOME", Path.home() / ".local" / "share")


def xdg_runtime_dir() -> Path:
    return _absolute_env_path("XDG_RUNTIME_DIR", Path(f"/run/user/{os.getuid()}"))


CONFIG_DIR = xdg_config_home() / "myna-companion"
CONFIG_PATH = CONFIG_DIR / "config.toml"
STATE_PATH = CONFIG_DIR / "state.json"

DATA_DIR = xdg_data_home() / "myna-companion"
HISTORY_DB_PATH = DATA_DIR / "history.db"

RUNTIME_DIR = xdg_runtime_dir() / "myna-companion"
CONTROL_SOCKET_PATH = RUNTIME_DIR / "control.sock"

# Must live under /run/user/<uid>/snap.myna/ so confined snap.myna.myna can connect under AppArmor.
SNAP_MYNA_RUNTIME_DIR = xdg_runtime_dir() / "snap.myna"
PROXY_SOCKET_PATH = SNAP_MYNA_RUNTIME_DIR / "companion-backend.sock"
MYNA_DESKTOP_CONTROL_SOCKET = SNAP_MYNA_RUNTIME_DIR / "myna-desktop.sock"

# Canonical Myna snap user settings keyfile (read-only).
MYNA_KEYFILE_PATH = Path.home() / "snap" / "myna" / "common" / ".config" / "glib-2.0" / "settings" / "keyfile"

# Local inference snap share root.
SNAP_PROVIDER_GLOB_BASE = Path("/var/snap")

# User installation targets.
LOCAL_BIN_DIR = Path.home() / ".local" / "bin"
LOCAL_APPLICATIONS_DIR = xdg_data_home() / "applications"
LOCAL_ICON_DIR = xdg_data_home() / "icons" / "hicolor" / "scalable" / "apps"
SYSTEMD_USER_DIR = xdg_config_home() / "systemd" / "user"
MYNA_DROPIN_DIR = SYSTEMD_USER_DIR / "snap.myna.myna.service.d"
MYNA_DROPIN_PATH = MYNA_DROPIN_DIR / "companion.conf"
MYNA_MICROPHONE_DROPIN_PATH = MYNA_DROPIN_DIR / "companion-microphone.conf"
COMPANION_SERVICE_PATH = SYSTEMD_USER_DIR / "myna-companion.service"
COMPANION_SOCKET_PATH = SYSTEMD_USER_DIR / "myna-companion.socket"

MYNA_DBUS_NAME = "com.canonical.Myna.Dictation"
MYNA_DBUS_PATH = "/com/canonical/Myna/Dictation"
MYNA_DBUS_IFACE = "com.canonical.Myna.Dictation"

MYNA_CUSTOM_KEYBINDING_BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"
MYNA_DEFAULT_KEYBINDING_ID = "myna-copilot-key"
