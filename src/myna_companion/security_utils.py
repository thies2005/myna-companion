"""Shared defensive helpers: error redaction, private directories, peer UID checks, URL validation."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import struct
from pathlib import Path
from urllib.parse import urlparse

_QUERY_SECRET_RE = re.compile(
    r"([?&](?:key|api_key|apikey|token|access_token|secret)=)[^&\s'\"]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE)
_KEY_TOKEN_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,})\b")

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def sanitize_error(exc: BaseException | str, *, max_len: int = 240) -> str:
    """Redact potential credentials/query params and bound error text for IPC, logs, and UI."""
    raw = str(exc) if isinstance(exc, BaseException) else exc
    text = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", raw)
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    text = _KEY_TOKEN_RE.sub("[REDACTED]", text)
    text = " ".join(text.splitlines()).strip()
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text or (type(exc).__name__ if isinstance(exc, BaseException) else "Unknown error")


def ensure_private_dir(path: Path) -> None:
    """Create a directory (and parents) and restrict the leaf directory to 0o700."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def verify_peer_uid(sock: socket.socket | None) -> bool:
    """Verify via Linux SO_PEERCRED that a Unix socket peer belongs to the current UID."""
    if sock is None:
        return False
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return True
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("iII", creds)
        return uid == os.getuid()
    except OSError:
        return False


def validate_openai_base_url(url: str) -> tuple[bool, str]:
    """Require HTTPS for remote OpenAI-compatible endpoints; allow HTTP only on loopback."""
    cleaned = url.strip()
    if not cleaned:
        return False, "Base URL cannot be empty"
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return False, "Base URL cannot contain control characters"
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError:
        return False, "Base URL is malformed or has an invalid port"
    if parsed.username or parsed.password:
        return False, "Base URL must not contain embedded credentials"
    if parsed.query or parsed.fragment:
        return False, "Base URL must not contain query parameters or fragments"
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http"):
        return False, "Base URL must use https:// (or http:// for localhost)"
    if not host:
        return False, "Base URL must include a valid host"
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        return False, "Plaintext http:// is only allowed for localhost/127.0.0.1/::1; use https://"
    return True, cleaned
