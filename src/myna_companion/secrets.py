"""API credential storage via GNOME Keyring (libsecret) with env fallback."""

from __future__ import annotations

import logging
import os

import gi

gi.require_version("Secret", "1")
from gi.repository import Secret  # noqa: E402

log = logging.getLogger(__name__)

CREDENTIAL_SCHEMA = Secret.Schema.new(
    "com.myna.Companion.Credential",
    Secret.SchemaFlags.NONE,
    {"service": Secret.SchemaAttributeType.STRING},
)

SERVICE_GOOGLE = "google_api_key"
SERVICE_OPENAI = "openai_api_key"


def _env_fallback(service: str) -> str:
    if service == SERVICE_GOOGLE:
        return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if service == SERVICE_OPENAI:
        return (os.environ.get("OPENAI_API_KEY") or "").strip()
    return ""


def get_secret(service: str) -> str:
    """Return secret from GNOME Keyring, or environment fallback if unset."""
    try:
        val = Secret.password_lookup_sync(CREDENTIAL_SCHEMA, {"service": service}, None)
        if val:
            return val.strip()
    except Exception as exc:
        log.debug("keyring lookup failed for %s: %s", service, type(exc).__name__)
    return _env_fallback(service)


def has_keyring_secret(service: str) -> bool:
    try:
        val = Secret.password_lookup_sync(CREDENTIAL_SCHEMA, {"service": service}, None)
        return bool(val and val.strip())
    except Exception:
        return False


def set_secret(service: str, value: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return clear_secret(service)
    label = (
        "Myna Companion — Google Gemini API Key"
        if service == SERVICE_GOOGLE
        else "Myna Companion — OpenAI-Compatible API Key"
    )
    return bool(
        Secret.password_store_sync(
            CREDENTIAL_SCHEMA,
            {"service": service},
            Secret.COLLECTION_DEFAULT,
            label,
            cleaned,
            None,
        )
    )


def clear_secret(service: str) -> bool:
    try:
        return bool(Secret.password_clear_sync(CREDENTIAL_SCHEMA, {"service": service}, None))
    except Exception as exc:
        log.debug("keyring clear failed for %s: %s", service, type(exc).__name__)
        return False
