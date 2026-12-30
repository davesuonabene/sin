"""Shared GAIA HTTP/SQLite connection and fallback rules (pure stdlib).

Single source of truth used by `core/playlist_resolver.py`, `cli.py`, `api.py`,
and `core/audio_object.py` so DB discovery, `GAIA_TESTING=1` isolation, and
HTTP-to-SQLite fallback policy never drift.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GAIA_URL = "http://127.0.0.1:8001"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_isolated_testing() -> bool:
    """Return True when running inside isolated tests without integration opt-in."""
    return (
        os.environ.get("GAIA_TESTING") == "1"
        and os.environ.get("SIN_TEST_INTEGRATION") != "1"
    )


def configured_gaia_db_path() -> Optional[Path]:
    """Return the resolved SQLite path from ``GAIA_DATABASE_URL`` if it exists on disk."""
    env_url = (os.environ.get("GAIA_DATABASE_URL") or "").strip()
    if not env_url:
        return None
    raw_db = env_url
    if env_url.startswith("sqlite:///"):
        raw_db = env_url[len("sqlite:///"):].split("?", 1)[0]
    elif "://" in env_url:
        return None
    if not raw_db or raw_db == ":memory:":
        return None
    cand = Path(raw_db).expanduser()
    return cand.resolve() if cand.is_file() else None


def resolve_gaia_db_path() -> Optional[Path]:
    """Resolve the authoritative local GAIA SQLite database path."""
    configured = configured_gaia_db_path()
    if configured is not None:
        return configured
    if (os.environ.get("GAIA_DATABASE_URL") or "").strip():
        return None
    if is_isolated_testing():
        return None
    for cand in (PROJECT_ROOT / "gaia.db", PROJECT_ROOT / "gaia" / "gaia.db"):
        if cand.is_file():
            return cand.resolve()
    return None


def is_default_loopback_gaia_url(url: str) -> bool:
    """Return True iff ``url`` targets the default local GAIA loopback port."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS and parsed.port == 8001


@dataclass(frozen=True)
class GaiaConnectionConfig:
    gaia_url: str
    explicit_gaia_url: Optional[str]
    configured_db: Optional[Path]
    in_testing: bool
    skip_default_http: bool


def get_gaia_connection_config(gaia_url_override: Optional[str] = None) -> GaiaConnectionConfig:
    """Compute effective GAIA HTTP URL and whether default HTTP probing should be skipped."""
    explicit = (gaia_url_override or os.environ.get("GAIA_URL") or "").strip() or None
    gaia_url = (explicit or DEFAULT_GAIA_URL).rstrip("/")
    configured_db = configured_gaia_db_path()
    in_testing = is_isolated_testing()
    skip_default_http = (in_testing or configured_db is not None) and explicit is None
    return GaiaConnectionConfig(
        gaia_url=gaia_url,
        explicit_gaia_url=explicit,
        configured_db=configured_db,
        in_testing=in_testing,
        skip_default_http=skip_default_http,
    )


def resolve_sqlite_fallback_path(
    cfg: GaiaConnectionConfig,
    *,
    http_status: Optional[int] = None,
    transport_error: bool = False,
) -> Optional[Path]:
    """Return a SQLite fallback DB path when allowed by the fallback policy.

    Rules:
    - Never fall back on HTTP 404 (authoritative "not found" from a live server).
    - If ``GAIA_DATABASE_URL`` is explicitly configured, allow fallback (except 404).
    - Otherwise, allow fallback only on a transport-level failure when ``GAIA_URL``
      is unset or points to default loopback (``http://127.0.0.1:8001`` / ``localhost`` / ``::1``).
    """
    if http_status == 404:
        return None
    if cfg.configured_db is not None:
        return cfg.configured_db
    if not transport_error:
        return None
    if cfg.explicit_gaia_url is not None and not is_default_loopback_gaia_url(cfg.gaia_url):
        return None
    return resolve_gaia_db_path()
