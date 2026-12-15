"""Isolate every GAIA test run from the developer's real data.

Import this module before any gaia or api import (tests/__init__.py and
tests/conftest.py do it too). It sets GAIA_TESTING=1, which arms the guard in
gaia.database, and points GAIA_DATABASE_URL and GAIA_ASSET_STORE (and so the
default GAIA home next to it) at a throwaway directory, so neither the repo's gaia.db nor its asset store can be
opened by a test.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

TESTING_ENV_FLAG = "GAIA_TESTING"
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DEVELOPER_DATABASE = (_PROJECT_ROOT / "gaia.db").resolve()
_DEVELOPER_ASSETS = (_PROJECT_ROOT / "assets").resolve()
_DEVELOPER_GAIA_HOME = (_PROJECT_ROOT / ".gaia").resolve()


def _is_unsafe_path(raw: str | None, forbidden: Path) -> bool:
    if not raw or not raw.strip():
        return True
    resolved = Path(raw).expanduser().resolve()
    return os.path.normcase(str(resolved)) == os.path.normcase(str(forbidden))


def _is_unsafe_database_url(url: str | None) -> bool:
    if not url:
        return True
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return False
    raw = url[len(prefix):].split("?", 1)[0]
    if raw in ("", ":memory:"):
        return False
    if not Path(raw).is_absolute():
        return True
    return os.path.normcase(str(Path(raw).resolve())) == os.path.normcase(str(_DEVELOPER_DATABASE))


def _install() -> str:
    os.environ[TESTING_ENV_FLAG] = "1"
    unsafe_db = _is_unsafe_database_url(os.environ.get("GAIA_DATABASE_URL"))
    unsafe_assets = _is_unsafe_path(os.environ.get("GAIA_ASSET_STORE"), _DEVELOPER_ASSETS)
    raw_home = os.environ.get("GAIA_HOME")
    unsafe_home = bool(raw_home and raw_home.strip()) and _is_unsafe_path(raw_home, _DEVELOPER_GAIA_HOME)
    if unsafe_db or unsafe_assets or unsafe_home:
        sandbox = Path(tempfile.mkdtemp(prefix="gaia-test-sandbox-"))
        atexit.register(shutil.rmtree, sandbox, True)
        if unsafe_db:
            os.environ["GAIA_DATABASE_URL"] = "sqlite:///" + (sandbox / "gaia-test.db").as_posix()
        if unsafe_assets:
            os.environ["GAIA_ASSET_STORE"] = str(sandbox / "assets")
        if unsafe_home:
            os.environ["GAIA_HOME"] = str(sandbox / ".gaia")
    loaded = sys.modules.get("gaia.database")
    if loaded is not None and _is_unsafe_database_url(getattr(loaded, "SQLALCHEMY_DATABASE_URL", None)):
        raise RuntimeError(
            "gaia.database was imported before tests.gaia_test_isolation and points at the real gaia.db; "
            "import tests.gaia_test_isolation first."
        )
    return os.environ["GAIA_DATABASE_URL"]


ISOLATED_DATABASE_URL = _install()

