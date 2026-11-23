"""Control-socket RPC client + Python fallback for trigger hotkey invocation."""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

from myna_companion.paths import CONTROL_SOCKET_PATH


def call_daemon(
    action: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 5.0,
    socket_path: Path = CONTROL_SOCKET_PATH,
) -> dict[str, Any]:
    req = {"action": action, **(payload or {})}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout_s)
    try:
        s.connect(str(socket_path))
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        if not chunks:
            return {"ok": False, "error": "Empty daemon response"}
        return dict(json.loads(b"".join(chunks).decode("utf-8").splitlines()[0]))
    finally:
        s.close()


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    action = "trigger"
    if "--rewrite-selection" in args:
        action = "rewrite_selection"
    elif "--speak-selection" in args:
        action = "speak_selection"
    elif "--status" in args:
        action = "status"

    try:
        resp = call_daemon(action, timeout_s=3.0 if action == "status" else 1.5)
        if action == "status":
            print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    except OSError:
        if action == "trigger" and os.path.exists("/snap/bin/myna.toggle"):
            os.execv("/snap/bin/myna.toggle", ["/snap/bin/myna.toggle"])
        return 1
