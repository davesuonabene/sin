"""Filesystem write guard protecting 1-1 Reference mirrors and external references."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import models


class MirrorWriteError(PermissionError):
    """Raised when GAIA attempts to write inside a read-only external mirror or reference path."""


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(Path(path).resolve(strict=False))))


def _is_within(child: Path, parent: Path) -> bool:
    c_norm = _norm_path(child)
    p_norm = _norm_path(parent)
    try:
        return os.path.commonpath([c_norm, p_norm]) == p_norm
    except ValueError:
        return False


def _ancestor_candidates(target: Path) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    cur = target
    while True:
        raw_s = str(cur)
        for variant in (raw_s, raw_s.replace("\\", "/")):
            low = variant.lower()
            if low not in seen:
                seen.add(low)
                candidates.append(low)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return candidates


def assert_disk_write_allowed(
    db: Optional[Session],
    path: str | Path,
    *,
    reason: str = "",
) -> None:
    """Raise MirrorWriteError if `path` targets a reference_1to1 mirror or external_reference."""
    if db is None:
        return
    target = Path(path).resolve(strict=False)

    mirrors = (
        db.query(models.VaultMirror)
        .filter(models.VaultMirror.mode == "reference_1to1")
        .all()
    )
    for mirror in mirrors:
        if not mirror.source_path:
            continue
        if _is_within(target, Path(mirror.source_path)):
            ctx = f" ({reason})" if reason else ""
            raise MirrorWriteError(
                f"Refusing disk write{ctx}: '{target}' is inside 1-1 Reference mirror '{mirror.source_path}'"
            )

    candidates = _ancestor_candidates(target)
    if candidates:
        ext_item = (
            db.query(models.Item.id, models.Item.absolute_path)
            .filter(
                models.Item.storage_mode == "external_reference",
                func.lower(models.Item.absolute_path).in_(candidates),
            )
            .first()
        )
        if ext_item is not None:
            ctx = f" ({reason})" if reason else ""
            raise MirrorWriteError(
                f"Refusing disk write{ctx}: '{target}' belongs to external_reference item #{ext_item[0]}"
            )
