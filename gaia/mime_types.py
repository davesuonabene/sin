"""Canonical MIME-type normalization for cross-OS consistency (macOS/Windows/Linux)."""

from __future__ import annotations

import mimetypes
from pathlib import Path

MIME_ALIASES: dict[str, str] = {
    "audio/x-wav": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/wave": "audio/wav",
}


def normalize_mime_type(mime_type: str | None) -> str | None:
    """Normalize OS-specific MIME aliases (e.g. macOS ``audio/x-wav``) to canonical forms."""
    if mime_type is None:
        return None
    cleaned = mime_type.strip()
    if not cleaned:
        return None
    return MIME_ALIASES.get(cleaned.lower(), cleaned)


def guess_mime_type(path: str | Path) -> str | None:
    """Guess a file's MIME type and normalize OS-specific aliases."""
    return normalize_mime_type(mimetypes.guess_type(str(path))[0])
