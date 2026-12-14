"""Control-socket RPC client + Python fallback for trigger hotkey invocation."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

from myna_companion.paths import CONTROL_SOCKET_PATH

_MAX_RESPONSE_BYTES = 256 * 1024


def call_daemon(
    action: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 5.0,
    socket_path: Path = CONTROL_SOCKET_PATH,
) -> dict[str, Any]:
    req: dict[str, Any] = {**(payload or {}), "action": action}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + max(0.1, timeout_s)
    try:
        s.settimeout(max(0.05, deadline - time.monotonic()))
        s.connect(str(socket_path))
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        total_bytes = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for daemon response")
            s.settimeout(remaining)
            data = s.recv(4096)
            if not data:
                break
            total_bytes += len(data)
            if total_bytes > _MAX_RESPONSE_BYTES:
                return {"ok": False, "error": "Daemon response exceeded size limit"}
            chunks.append(data)
            if b"\n" in data:
                break
        if not chunks:
            return {"ok": False, "error": "Empty daemon response"}
        raw_lines = b"".join(chunks).decode("utf-8", errors="replace").splitlines()
        if not raw_lines or not raw_lines[0].strip():
            return {"ok": False, "error": "Empty daemon response"}
        try:
            parsed = json.loads(raw_lines[0])
        except ValueError:
            return {"ok": False, "error": "Malformed JSON response from daemon"}
        if not isinstance(parsed, dict):
            return {"ok": False, "error": "Invalid response structure from daemon"}
        return parsed
    finally:
        s.close()


def _fallback_toggle() -> None:
    if os.path.exists("/snap/bin/myna.toggle"):
        os.execv("/snap/bin/myna.toggle", ["/snap/bin/myna.toggle"])
    if os.path.exists("/usr/bin/snap"):
        os.execv("/usr/bin/snap", ["/usr/bin/snap", "run", "myna.toggle"])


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
    except TimeoutError:
        return 1
    except OSError:
        if action == "trigger":
            _fallback_toggle()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
