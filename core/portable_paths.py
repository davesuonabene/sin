"""Cross-OS portable volume & path resolution for shared external GAIA vaults.

Maps OS-specific external drive paths (macOS ``/Volumes/<Label>/...``,
Windows ``X:\\...``) and portable URIs (``volume://<Label>/...``,
``vault://...``) across machines without requiring identical drive letters or
mount points.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import sys
import threading
import time
from typing import Any, Optional
from urllib.parse import quote, unquote


_VOLUME_CACHE_TTL_SEC = 2.0
_VOLUME_CACHE_LOCK = threading.Lock()
_VOLUME_CACHE_EXPIRES = 0.0
_VOLUME_CACHE: list[dict[str, str]] = []

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:[/\\](.*))?$")
_MAC_VOLUME_RE = re.compile(r"^/Volumes/([^/]+)(?:/(.*))?$")


def invalidate_volume_cache() -> None:
    """Force the next ``list_mounted_volumes()`` call to re-scan OS mounts."""
    global _VOLUME_CACHE_EXPIRES
    with _VOLUME_CACHE_LOCK:
        _VOLUME_CACHE_EXPIRES = 0.0


def _scan_windows_volumes() -> list[dict[str, str]]:
    import ctypes

    kernel32 = ctypes.windll.kernel32
    SEM_FAILCRITICALERRORS = 0x0001
    SEM_NOOPENFILEERRORBOX = 0x8000
    prev_mode = kernel32.SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX)
    volumes: list[dict[str, str]] = []
    try:
        buf_len = kernel32.GetLogicalDriveStringsW(0, None)
        if buf_len <= 0:
            return []
        buf = ctypes.create_unicode_buffer(buf_len + 1)
        written = kernel32.GetLogicalDriveStringsW(buf_len, buf)
        if written <= 0:
            return []
        raw = ctypes.wstring_at(buf, written)
        roots = [entry for entry in raw.split("\0") if entry]
        for root in roots:
            # Skip unready/empty drives (e.g., empty optical or card-reader slots)
            drive_type = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if drive_type in (0, 1, 5):  # UNKNOWN, NO_ROOT_DIR, CDROM
                continue
            vol_name = ctypes.create_unicode_buffer(261)
            fs_name = ctypes.create_unicode_buffer(261)
            serial = ctypes.c_uint32(0)
            max_comp = ctypes.c_uint32(0)
            flags = ctypes.c_uint32(0)
            ok = kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root),
                vol_name,
                261,
                ctypes.byref(serial),
                ctypes.byref(max_comp),
                ctypes.byref(flags),
                fs_name,
                261,
            )
            if not ok:
                continue
            label = vol_name.value.strip()
            if not label:
                continue
            volumes.append({
                "label": label,
                "mount": os.path.normpath(root),
                "filesystem": fs_name.value.strip(),
            })
    except Exception:
        return []
    finally:
        try:
            kernel32.SetErrorMode(prev_mode)
        except Exception:
            pass
    return volumes


def _scan_posix_volumes() -> list[dict[str, str]]:
    volumes: list[dict[str, str]] = []
    if sys.platform == "darwin":
        roots = [Path("/Volumes")]
        depth = 1
    else:
        roots = [Path("/media"), Path("/run/media"), Path("/mnt")]
        depth = 2
    for base in roots:
        if not base.is_dir():
            continue
        try:
            if depth == 1:
                for entry in sorted(base.iterdir()):
                    if entry.is_dir() and not entry.is_symlink():
                        volumes.append({"label": entry.name, "mount": str(entry), "filesystem": ""})
            else:
                for entry in sorted(base.iterdir()):
                    if not entry.is_dir():
                        continue
                    # /media/<user>/<label> or /mnt/<label>
                    try:
                        children = [c for c in entry.iterdir() if c.is_dir()]
                    except OSError:
                        children = []
                    if base.name in {"media"} and children:
                        for sub in sorted(children):
                            volumes.append({"label": sub.name, "mount": str(sub), "filesystem": ""})
                    else:
                        volumes.append({"label": entry.name, "mount": str(entry), "filesystem": ""})
        except OSError:
            continue
    return volumes


def list_mounted_volumes(*, force_refresh: bool = False) -> list[dict[str, str]]:
    """Return currently mounted labeled volumes as ``[{"label", "mount", "filesystem"}]``."""
    global _VOLUME_CACHE, _VOLUME_CACHE_EXPIRES
    now = time.monotonic()
    with _VOLUME_CACHE_LOCK:
        if not force_refresh and now < _VOLUME_CACHE_EXPIRES:
            return [dict(v) for v in _VOLUME_CACHE]

    if os.name == "nt":
        scanned = _scan_windows_volumes()
    else:
        scanned = _scan_posix_volumes()

    with _VOLUME_CACHE_LOCK:
        _VOLUME_CACHE = scanned
        _VOLUME_CACHE_EXPIRES = time.monotonic() + _VOLUME_CACHE_TTL_SEC
        return [dict(v) for v in _VOLUME_CACHE]


def find_volume_mount(volume_label: str | None) -> Path | None:
    """Find the mount root directory for ``volume_label`` (case-insensitive)."""
    needle = (volume_label or "").strip().casefold()
    if not needle:
        return None
    for entry in list_mounted_volumes():
        if entry["label"].strip().casefold() == needle:
            return Path(entry["mount"])
    return None


def get_volume_for_path(path: str | Path) -> tuple[str | None, Path | None, str | None]:
    """Return ``(volume_label, mount_root, rel_posix)`` if ``path`` sits on a labeled volume."""
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(path)))

    best: tuple[int, str, Path, str] | None = None
    for entry in list_mounted_volumes():
        mount = Path(entry["mount"])
        try:
            mount_res = mount.resolve()
        except OSError:
            mount_res = mount
        try:
            rel = resolved.relative_to(mount_res)
        except ValueError:
            # Windows normcase fallback if drive casing differs
            r_norm = os.path.normcase(str(resolved))
            m_norm = os.path.normcase(str(mount_res))
            if r_norm == m_norm:
                rel = Path(".")
            elif r_norm.startswith(m_norm.rstrip("\\/") + os.sep):
                rel = Path(str(resolved)[len(str(mount_res).rstrip("\\/")) + 1 :])
            else:
                continue
        rel_posix = "" if str(rel) in {"", "."} else rel.as_posix()
        score = len(str(mount_res))
        if best is None or score > best[0]:
            best = (score, entry["label"], mount_res, rel_posix)

    if best is None:
        return None, None, None
    return best[1], best[2], best[3]


def _clean_rel_posix(rel: str) -> str:
    cleaned = rel.replace("\\", "/").lstrip("/")
    parts = [p for p in PurePosixPath(cleaned).parts if p not in {"", "."}]
    return "/".join(parts)


def to_portable_uri(
    path: str | Path,
    *,
    vault_store: Path | None = None,
    project_root: Path | None = None,
) -> str:
    """Serialize ``path`` as project-relative, ``vault://``, ``volume://``, or POSIX fallback."""
    raw_str = str(path or "").strip()
    if not raw_str:
        return ""
    if raw_str.startswith(("vault://", "volume://")):
        return raw_str

    try:
        resolved = Path(raw_str).expanduser().resolve()
    except OSError:
        resolved = Path(os.path.abspath(raw_str))

    if project_root is not None:
        try:
            rel_proj = resolved.relative_to(Path(project_root).expanduser().resolve())
            return rel_proj.as_posix()
        except ValueError:
            pass

    if vault_store is not None:
        try:
            rel_vault = resolved.relative_to(Path(vault_store).expanduser().resolve())
            rel_s = rel_vault.as_posix()
            return "vault://" if rel_s in {"", "."} else f"vault://{rel_s}"
        except ValueError:
            pass

    label, _mount, rel_posix = get_volume_for_path(resolved)
    if label:
        encoded_label = quote(label, safe=" -_.()")
        return f"volume://{encoded_label}/{rel_posix}" if rel_posix else f"volume://{encoded_label}"

    return resolved.as_posix()


def parse_portable_uri(raw_path: str | None) -> tuple[str, str, str]:
    """Parse a portable or legacy volume path into ``(kind, scope, rel_posix)``.

    ``kind`` is one of ``"vault"``, ``"volume"``, ``"legacy_mac_volume"``,
    ``"legacy_win_drive"``, ``"relative"``, ``"absolute"``, or ``"empty"``.
    """
    if not raw_path or not isinstance(raw_path, str):
        return "empty", "", ""
    s = raw_path.strip()
    if not s:
        return "empty", "", ""
    if s.startswith("vault://"):
        rel = _clean_rel_posix(s[len("vault://") :])
        return "vault", "", rel
    if s.startswith("volume://"):
        rest = s[len("volume://") :].lstrip("/")
        if "/" in rest:
            raw_label, raw_rel = rest.split("/", 1)
        else:
            raw_label, raw_rel = rest, ""
        return "volume", unquote(raw_label), _clean_rel_posix(raw_rel)

    mac_match = _MAC_VOLUME_RE.match(s.replace("\\", "/"))
    if mac_match:
        return "legacy_mac_volume", mac_match.group(1), _clean_rel_posix(mac_match.group(2) or "")

    win_match = _WIN_DRIVE_RE.match(s)
    if win_match:
        return "legacy_win_drive", win_match.group(1).upper(), _clean_rel_posix(win_match.group(2) or "")

    if s.startswith("/"):
        return "absolute", "", s

    return "relative", "", s.replace("\\", "/")


def infer_vault_store(path: Path | str | None) -> Path | None:
    """Walk up from a project/item path to find its owning GAIA vault store."""
    if not path:
        return None
    try:
        cur = Path(path).expanduser().resolve()
    except OSError:
        return None
    for cand in (cur, *cur.parents):
        if (cand / ".gaia" / "portable_vault.json").is_file():
            return cand
        if (cand / ".gaia").is_dir() and cand.name != ".gaia":
            # Skip nested project `.gaia` dirs that only hold project manifests/checkpoints
            if (cand / "project.json").is_file():
                continue
            return cand
    return None


def resolve_portable_path(
    raw_path: str | Path | None,
    *,
    project_root: Path | None = None,
    vault_store: Path | None = None,
    volume_label_hint: str | None = None,
) -> Path | None:
    """Resolve portable URIs, legacy OS paths, or relative paths to a local ``Path``."""
    if raw_path is None:
        return None
    s = str(raw_path).strip()
    if not s:
        return None

    kind, scope, rel = parse_portable_uri(s)

    if kind == "vault":
        effective_store = vault_store if vault_store is not None else infer_vault_store(project_root)
        if effective_store is None:
            return None
        base = Path(effective_store).expanduser().resolve()
        return (base / rel).resolve() if rel else base

    if kind == "volume":
        mount = find_volume_mount(scope)
        if mount is not None:
            return (mount / rel).resolve() if rel else mount.resolve()
        # Fallback if vault_store itself carries volume_label_hint matching scope
        if vault_store is not None and volume_label_hint and scope.casefold() == volume_label_hint.casefold():
            lbl, vmount, _ = get_volume_for_path(vault_store)
            if vmount is not None:
                return (vmount / rel).resolve() if rel else vmount.resolve()
        return None

    if kind == "legacy_mac_volume":
        literal = Path(s)
        if os.name != "nt" and literal.exists():
            return literal.resolve()
        mount = find_volume_mount(scope)
        if mount is not None:
            return (mount / rel).resolve() if rel else mount.resolve()
        return literal if os.name != "nt" else None

    if kind == "legacy_win_drive":
        literal = Path(s)
        if os.name == "nt":
            # Prefer literal drive path only when the target itself exists; a mounted
            # drive letter hosting a different disk must still try volume rebinding.
            if literal.exists():
                return literal
        # Cross-OS fallback (or reassigned Windows drive letter): try vault's volume mount
        if volume_label_hint:
            mount = find_volume_mount(volume_label_hint)
            if mount is not None:
                cand = (mount / rel).resolve() if rel else mount.resolve()
                if cand.exists():
                    return cand
        if vault_store is not None:
            _lbl, vmount, _ = get_volume_for_path(vault_store)
            if vmount is not None:
                cand = (vmount / rel).resolve() if rel else vmount.resolve()
                if cand.exists():
                    return cand
        # Fallback when no volume hint is provided (e.g. SIN API resolving a legacy Windows path on macOS/Linux)
        if rel:
            for vol in list_mounted_volumes():
                vmount = Path(vol["mount"])
                try:
                    cand = (vmount / rel).resolve()
                    if cand.exists():
                        return cand
                except OSError:
                    continue
        return literal if os.name == "nt" else None

    if kind == "absolute":
        return Path(s)

    # Relative path
    if project_root is not None:
        root_path = Path(project_root).expanduser().resolve()
        cand = (root_path / rel).resolve()
        if cand.exists():
            return cand
        cand_in_files = (root_path / "files" / Path(rel).name).resolve()
        if cand_in_files.exists():
            return cand_in_files
    if vault_store is not None:
        cand_v = (Path(vault_store).expanduser().resolve() / rel).resolve()
        if cand_v.exists():
            return cand_v
    alt = Path("assets") / rel
    if alt.exists():
        return alt.resolve()
    if project_root is not None:
        return (Path(project_root).expanduser().resolve() / rel).resolve()
    return Path(s)


def rewrite_portable_value(
    value: Any,
    *,
    vault_store: Path | None = None,
    project_root: Path | None = None,
    to_portable: bool = True,
    volume_label_hint: str | None = None,
) -> Any:
    """Recursively convert path-like strings inside metadata/graph dicts."""
    if isinstance(value, str):
        if to_portable:
            if (
                value.startswith(("vault://", "volume://", "/Volumes/"))
                or _WIN_DRIVE_RE.match(value)
                or value.startswith("/")
            ):
                return to_portable_uri(value, vault_store=vault_store, project_root=project_root)
            return value
        if value.startswith(("vault://", "volume://", "/Volumes/")) or _WIN_DRIVE_RE.match(value):
            resolved = resolve_portable_path(
                value,
                project_root=project_root,
                vault_store=vault_store,
                volume_label_hint=volume_label_hint,
            )
            return str(resolved) if resolved is not None else value
        return value
    if isinstance(value, list):
        return [
            rewrite_portable_value(
                v,
                vault_store=vault_store,
                project_root=project_root,
                to_portable=to_portable,
                volume_label_hint=volume_label_hint,
            )
            for v in value
        ]
    if isinstance(value, dict):
        return {
            k: rewrite_portable_value(
                v,
                vault_store=vault_store,
                project_root=project_root,
                to_portable=to_portable,
                volume_label_hint=volume_label_hint,
            )
            for k, v in value.items()
        }
    return value
