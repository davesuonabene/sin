import os
import io
import json
import hashlib
import logging
import re
import threading
import uuid
from time import perf_counter
from pathlib import Path
from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, WebSocket
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager, closing
from pydantic import BaseModel
from typing import List, Optional, Literal, Dict, Any, Union
import soundfile as sf
import numpy as np

from core.env_config import get_env_config, load_sin_env
from core.system import System
from core.audio_object import ItemPoolObject
from core.realtime_host import RealtimeAudioHost
from core.runtime_trace import collect_runtime_trace, trace_runtime
from ermes.py.slot_language import is_external_pool_item as _is_external_pool_item, is_inline_pool_item as _is_inline_pool_item

load_sin_env()

PROJECT_ROOT = Path(__file__).resolve().parent
STATIC_DIR = PROJECT_ROOT / "static"
SAVES_DIR = PROJECT_ROOT / "saves"
EXTERNAL_SAMPLES_DIR = PROJECT_ROOT / ".runtime" / "external_samples"
# The editor has one continuously saved working stage.  It deliberately lives
# alongside named workspace presets, but is hidden from the preset list.
STAGE_SAVE_PATH = SAVES_DIR / ".current-stage.json"

logger = logging.getLogger("sin.api")
# Suppress noisy numba internal bytecode and compiler debug logging
logging.getLogger("numba").setLevel(logging.WARNING)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_RENDER_ALLOWED_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".aif", ".aiff", ".m4a"})
_AUDIO_SERVABLE_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".aif", ".aiff", ".m4a", ".opus", ".w64", ".gcut"})
_SEQUENCE_SERVABLE_EXTS = frozenset({".seq", ".json"})
_MIDI_SERVABLE_EXTS = frozenset({".mid", ".midi"})
_FORBIDDEN_EXPORT_DIR_PARTS = frozenset({".git", ".gaia", ".venv", ".runtime"})
_SESSION_RENDER_DIRS_LOCK = threading.RLock()
_SESSION_RENDER_DIRS: set[Path] = set()


_GAIA_ROOTS_CACHE_LOCK = threading.RLock()
_GAIA_ROOTS_CACHE: dict[str, dict[str, Any]] = {}
_PROJECT_SNAP_COUNT_CACHE_LOCK = threading.RLock()
_PROJECT_SNAP_COUNT_CACHE: dict[tuple[str, int, int], int] = {}


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path.resolve(strict=False))))


def _norm_root_pair(path: Path) -> tuple[str, str]:
    r_norm = _norm_path_key(path)
    r_prefix = r_norm if r_norm.endswith(os.sep) else r_norm + os.sep
    return r_norm, r_prefix


def _is_within_norm_roots(norm_roots: tuple[tuple[str, str], ...], cand_norm: str) -> bool:
    return any(cand_norm == r or cand_norm.startswith(p) for r, p in norm_roots)


def _is_within_root(root: Path, candidate: Path) -> bool:
    """Return True iff `candidate` (after resolving symlinks & `..`) lies inside `root`."""
    try:
        r_norm, r_prefix = _norm_root_pair(root)
        c_norm = _norm_path_key(candidate)
        return c_norm == r_norm or c_norm.startswith(r_prefix)
    except (ValueError, OSError):
        return False


def _is_within_any_root(roots: List[Path], candidate: Path) -> bool:
    try:
        c_norm = _norm_path_key(candidate)
    except (ValueError, OSError):
        return False
    for root in roots:
        try:
            r_norm, r_prefix = _norm_root_pair(root)
        except (ValueError, OSError):
            continue
        if c_norm == r_norm or c_norm.startswith(r_prefix):
            return True
    return False


def _unquote_path_safely(raw: str) -> str:
    from urllib.parse import unquote

    if "\x00" in raw:
        raise HTTPException(status_code=400, detail="Invalid path: NUL byte is not allowed.")
    decoded = unquote(raw)
    if "\x00" in decoded:
        raise HTTPException(status_code=400, detail="Invalid path: NUL byte is not allowed.")
    # Catch double-encoded separators / traversal (e.g. %252e%252e%252f or %255c)
    if re.search(r"%(?:2[ef]|5c|00)", decoded, re.IGNORECASE):
        decoded = unquote(decoded)
        if "\x00" in decoded:
            raise HTTPException(status_code=400, detail="Invalid path: NUL byte is not allowed.")
    return decoded


def _is_foreign_windows_or_unc_path(path_str: str) -> bool:
    """Detect Windows drive-letter or UNC paths so POSIX never treats them as relative paths."""
    if path_str.startswith(("\\\\", "//")):
        return True
    if _WINDOWS_DRIVE_RE.match(path_str):
        return True
    return False


def _validate_safe_filename(filename: str, *, label: str = "filename") -> str:
    """Validate that `filename` is a single safe basename with no directory components or traversal."""
    if not isinstance(filename, str):
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")
    raw = filename.strip()
    if not raw:
        raise HTTPException(status_code=400, detail=f"Missing {label}.")
    decoded = _unquote_path_safely(raw)
    for candidate in (raw, decoded):
        if not candidate or candidate in (".", ".."):
            raise HTTPException(status_code=400, detail=f"Invalid {label}: traversal is not allowed.")
        if "/" in candidate or "\\" in candidate or ":" in candidate:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {label}: path separators and drive prefixes are not allowed.",
            )
        if any(ord(ch) < 32 for ch in candidate):
            raise HTTPException(status_code=400, detail=f"Invalid {label}: control characters are not allowed.")
    if Path(decoded).name != decoded or decoded in (".", ".."):
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")
    return decoded


def _parse_extra_root_env(env_name: str) -> List[Path]:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return []
    chunks = [c for seg in raw.split(os.pathsep) for c in seg.split(",")]
    roots: List[Path] = []
    for chunk in chunks:
        cleaned = chunk.strip()
        if not cleaned:
            continue
        p = Path(os.path.expandvars(cleaned)).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        roots.append(p.resolve(strict=False))
    return roots


def _dedupe_paths(paths: List[Path]) -> List[Path]:
    seen: set[str] = set()
    out: List[Path] = []
    for p in paths:
        try:
            rp = p.resolve(strict=False)
            key = os.path.normcase(os.path.abspath(str(rp)))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(rp)
    return out


def _get_directory_roots() -> List[Path]:
    roots: List[Path] = [Path.cwd().resolve(strict=False)]
    roots.extend(_parse_extra_root_env("SIN_EXPORT_DIR"))
    return _dedupe_paths(roots)


def _get_render_roots() -> List[Path]:
    cwd = Path.cwd().resolve(strict=False)
    roots: List[Path] = [
        cwd / "exports",
        cwd / "export",
        cwd / "temp_renders",
        PROJECT_ROOT / "exports",
        PROJECT_ROOT / "export",
        PROJECT_ROOT / "temp_renders",
    ]
    roots.extend(_parse_extra_root_env("SIN_EXPORT_DIR"))
    with _SESSION_RENDER_DIRS_LOCK:
        roots.extend(_SESSION_RENDER_DIRS)
    return _dedupe_paths(roots)


def _gaia_db_cache_token(db_path: Path) -> tuple[Any, ...]:
    try:
        st = db_path.stat()
        wal = Path(f"{db_path}-wal")
        try:
            wst = wal.stat()
            wal_sig: tuple[int, int] = (wst.st_mtime_ns, wst.st_size)
        except OSError:
            wal_sig = (0, 0)
        return (os.path.normcase(str(db_path)), st.st_ino, st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1])
    except OSError:
        return (os.path.normcase(str(db_path)), 0, 0, 0, 0, 0)


def _open_gaia_ro_sqlite(db_path: Path):
    import sqlite3
    try:
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        return sqlite3.connect(uri, uri=True)
    except Exception:
        return sqlite3.connect(str(db_path))


def _load_gaia_roots_cache_entry(db_path: Path) -> dict[str, Any]:
    """Load and cache fast GAIA roots (default dirs + vaults + vault_mirrors) keyed by DB stat token."""
    db_key = os.path.normcase(str(db_path))
    token = _gaia_db_cache_token(db_path)
    with _GAIA_ROOTS_CACHE_LOCK:
        cached = _GAIA_ROOTS_CACHE.get(db_key)
        if cached is not None and cached["token"] == token:
            return cached

    roots: List[Path] = []
    default_vaults_dir: Optional[Path] = None
    try:
        from gaia import paths as gaia_paths
        default_vaults_dir = gaia_paths.vaults_directory().resolve(strict=False)
        roots.extend([
            gaia_paths.asset_store(),
            default_vaults_dir,
            gaia_paths.irs_directory(),
        ])
    except Exception:
        default_vaults_dir = (PROJECT_ROOT / "assets" / "vaults").resolve(strict=False)

    tables: frozenset[str] = frozenset()
    has_vault_lower_idx = False
    try:
        with closing(_open_gaia_ro_sqlite(db_path)) as conn:
            conn.row_factory = __import__("sqlite3").Row
            tables = frozenset(
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            )
            has_vault_lower_idx = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_items_vault_lower_path' LIMIT 1"
                ).fetchone()
            )
            if "vaults" in tables:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(vaults)").fetchall()}
                select_cols = ["storage_key"]
                if "custom_path" in cols:
                    select_cols.append("custom_path")
                if "custom_layout" in cols:
                    select_cols.append("custom_layout")
                for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM vaults").fetchall():
                    cpath = row["custom_path"] if "custom_path" in cols else None
                    clayout = (row["custom_layout"] if "custom_layout" in cols else "root") or "root"
                    skey = row["storage_key"] or ""
                    if cpath:
                        base = Path(cpath).expanduser().resolve(strict=False)
                        roots.append(base if clayout == "vault" else (base / skey))
                    elif skey and default_vaults_dir is not None:
                        roots.append(default_vaults_dir / skey)

            if "vault_mirrors" in tables:
                for row in conn.execute(
                    "SELECT source_path FROM vault_mirrors WHERE source_path IS NOT NULL"
                ).fetchall():
                    if row["source_path"]:
                        roots.append(Path(row["source_path"]).expanduser().resolve(strict=False))
    except Exception:
        pass

    deduped = _dedupe_paths(roots)
    norm_roots = tuple(_norm_root_pair(p) for p in deduped)
    entry: dict[str, Any] = {
        "token": token,
        "fast_roots_paths": deduped,
        "fast_roots_norm": norm_roots,
        "tables": tables,
        "has_vault_lower_idx": has_vault_lower_idx,
        "collection_roots_norm": None,
    }
    with _GAIA_ROOTS_CACHE_LOCK:
        _GAIA_ROOTS_CACHE[db_key] = entry
    return entry


def _get_collection_roots_norm(db_path: Path, entry: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Lazily load and cache normalized collection_items source_path roots only after fast checks miss."""
    existing = entry.get("collection_roots_norm")
    if existing is not None:
        return existing
    if "collection_items" not in entry["tables"]:
        with _GAIA_ROOTS_CACHE_LOCK:
            entry["collection_roots_norm"] = ()
        return ()

    fast_norm: tuple[tuple[str, str], ...] = entry["fast_roots_norm"]
    seen_raw: set[str] = set()
    seen_norm: set[str] = set()
    col_pairs: list[tuple[str, str]] = []
    try:
        with closing(_open_gaia_ro_sqlite(db_path)) as conn:
            for (raw_sp,) in conn.execute(
                "SELECT DISTINCT source_path FROM collection_items WHERE source_path IS NOT NULL"
            ).fetchall():
                if not raw_sp or raw_sp in seen_raw:
                    continue
                seen_raw.add(raw_sp)
                try:
                    rp = Path(raw_sp).expanduser().resolve(strict=False)
                    r_norm, r_prefix = _norm_root_pair(rp)
                except OSError:
                    continue
                if r_norm in seen_norm or _is_within_norm_roots(fast_norm, r_norm):
                    continue
                seen_norm.add(r_norm)
                col_pairs.append((r_norm, r_prefix))
    except Exception:
        return ()

    result = tuple(col_pairs)
    with _GAIA_ROOTS_CACHE_LOCK:
        entry["collection_roots_norm"] = result
    return result


def _gaia_registered_roots_and_match(candidate: Optional[Path] = None) -> tuple[List[Path], bool]:
    """Return fast GAIA roots and whether `candidate` matches a registered GAIA asset.

    Checks in strict fast-to-slow order:
      1. Cached default dirs + vaults + vault_mirrors (zero SQLite opens when warm).
      2. Exact indexed lookup on `items.absolute_path`, falling back to indexed
         case-insensitive lookup (`ix_items_vault_lower_path`) or `multitrack_items`.
      3. Lazily cached `collection_items.source_path` roots only if checks 1 & 2 miss.
    """
    base_roots: List[Path] = []
    try:
        from gaia import paths as gaia_paths
        base_roots.extend([
            gaia_paths.asset_store(),
            gaia_paths.vaults_directory(),
            gaia_paths.irs_directory(),
        ])
    except Exception:
        pass

    db_path = _gaia_db_path()
    if not db_path:
        return _dedupe_paths(base_roots), False

    entry = _load_gaia_roots_cache_entry(db_path)
    fast_paths: List[Path] = entry["fast_roots_paths"]
    if candidate is None:
        return list(fast_paths), False

    cand_resolved = candidate.resolve(strict=False)
    cand_raw = str(cand_resolved)
    cand_norm = _norm_path_key(cand_resolved)

    # 1. Fast cached root match (vaults, mirrors, default GAIA dirs)
    if _is_within_norm_roots(entry["fast_roots_norm"], cand_norm):
        return list(fast_paths), True

    tables: frozenset[str] = entry["tables"]
    exact_match = False
    try:
        with closing(_open_gaia_ro_sqlite(db_path)) as conn:
            # 2a. Exact indexed lookup on items.absolute_path first (~0.05 ms)
            if "items" in tables:
                matches = conn.execute(
                    "SELECT absolute_path FROM items WHERE absolute_path = ? LIMIT 5",
                    (cand_raw,),
                ).fetchall()
                if not matches:
                    if entry["has_vault_lower_idx"] and "vaults" in tables:
                        matches = conn.execute(
                            "SELECT absolute_path FROM items WHERE vault_id IN (SELECT id FROM vaults) AND LOWER(absolute_path) = LOWER(?) LIMIT 5",
                            (cand_raw,),
                        ).fetchall()
                    else:
                        matches = conn.execute(
                            "SELECT absolute_path FROM items WHERE LOWER(absolute_path) = LOWER(?) LIMIT 5",
                            (cand_raw,),
                        ).fetchall()
                for (m_path,) in matches:
                    if m_path and _norm_path_key(Path(m_path)) == cand_norm:
                        exact_match = True
                        break

            # 2b. Multitrack parent directory / stems_json fallback
            if not exact_match and "multitrack_items" in tables:
                parent_dir = str(cand_resolved.parent)
                mt_rows = conn.execute(
                    """
                    SELECT i.absolute_path, mt.stems_json
                    FROM items i
                    JOIN multitrack_items mt ON i.id = mt.id
                    WHERE i.absolute_path = ?
                    LIMIT 10
                    """,
                    (parent_dir,),
                ).fetchall()
                if not mt_rows:
                    mt_rows = conn.execute(
                        """
                        SELECT i.absolute_path, mt.stems_json
                        FROM items i
                        JOIN multitrack_items mt ON i.id = mt.id
                        WHERE LOWER(i.absolute_path) = LOWER(?)
                           OR mt.stems_json LIKE ?
                        LIMIT 20
                        """,
                        (parent_dir, f"%{cand_resolved.name}%"),
                    ).fetchall()
                for mt_abs, stems_json in mt_rows:
                    if mt_abs and _is_within_root(Path(mt_abs), cand_resolved):
                        exact_match = True
                        break
                    if stems_json:
                        try:
                            for stem in json.loads(stems_json):
                                sp = stem.get("absolute_path") if isinstance(stem, dict) else None
                                if sp and _norm_path_key(Path(sp)) == cand_norm:
                                    exact_match = True
                                    break
                        except Exception:
                            pass
                    if exact_match:
                        break
    except Exception:
        return list(fast_paths), False

    if exact_match:
        return list(fast_paths), True

    # 3. Lazily cached collection_items roots (only reached when checks 1 & 2 miss)
    col_norm = _get_collection_roots_norm(db_path, entry)
    if col_norm and _is_within_norm_roots(col_norm, cand_norm):
        return list(fast_paths), True
    return list(fast_paths), False


def _get_static_asset_roots() -> List[Path]:
    cwd = Path.cwd().resolve(strict=False)
    roots: List[Path] = [
        PROJECT_ROOT / "assets",
        cwd / "assets",
        EXTERNAL_SAMPLES_DIR,
        SAVES_DIR,
        cwd / "saves",
        *_get_render_roots(),
        *_parse_extra_root_env("SIN_ALLOWED_AUDIO_ROOTS"),
    ]
    try:
        from gaia import paths as gaia_paths
        roots.extend([
            gaia_paths.asset_store(),
            gaia_paths.vaults_directory(),
            gaia_paths.irs_directory(),
        ])
    except Exception:
        pass
    return _dedupe_paths(roots)


def _resolve_contained_path(
    raw_path: str,
    *,
    allowed_roots: List[Path],
    relative_bases: List[Path],
    allow_gaia_db_assets: bool = False,
    allowed_exts: Optional[frozenset[str]] = None,
    require_file: bool = True,
    not_found_detail: str = "File not found",
    forbidden_detail: str = "Access denied: path is outside allowed roots",
) -> Path:
    """Resolve `raw_path` safely with symlink-aware containment before any disk access."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(status_code=400, detail="Missing path parameter")

    clean = _unquote_path_safely(raw_path.strip())
    if not clean:
        raise HTTPException(status_code=400, detail="Missing path parameter")

    is_foreign = _is_foreign_windows_or_unc_path(clean)
    if is_foreign and os.name != "nt":
        raise HTTPException(status_code=403, detail=forbidden_detail)

    is_abs = os.path.isabs(clean) or is_foreign
    if not is_abs and os.name != "nt":
        clean = clean.replace("\\", "/")

    raw_candidates: List[Path] = []
    if is_abs:
        raw_candidates.append(Path(clean))
    else:
        for base in _dedupe_paths(relative_bases):
            raw_candidates.append(base / clean)

    all_roots = _dedupe_paths(allowed_roots)
    authorized_candidates: List[Path] = []

    for raw_cand in raw_candidates:
        cand = raw_cand.resolve(strict=False)
        is_allowed = _is_within_any_root(all_roots, cand)
        if not is_allowed and allow_gaia_db_assets:
            gaia_roots, exact_ok = _gaia_registered_roots_and_match(cand)
            is_allowed = exact_ok or _is_within_any_root(gaia_roots, cand)
        if is_allowed:
            authorized_candidates.append(cand)
        elif raw_cand.is_symlink() or raw_cand.exists():
            # Existing entry or symlink escaped every allowed root — reject immediately
            # rather than falling through to another base and masking it as 404.
            raise HTTPException(status_code=403, detail=forbidden_detail)

    if not authorized_candidates:
        raise HTTPException(status_code=403, detail=forbidden_detail)

    chosen: Optional[Path] = None
    for cand in authorized_candidates:
        if cand.exists():
            chosen = cand
            break

    if chosen is None:
        if allowed_exts is not None and authorized_candidates[0].suffix.lower() not in allowed_exts:
            raise HTTPException(
                status_code=403,
                detail=f"Access denied: unsupported file extension '{authorized_candidates[0].suffix or '(none)'}'.",
            )
        if require_file:
            raise HTTPException(status_code=404, detail=not_found_detail)
        return authorized_candidates[0]

    if require_file and not chosen.is_file():
        raise HTTPException(status_code=404, detail=not_found_detail)

    if allowed_exts is not None and chosen.suffix.lower() not in allowed_exts:
        raise HTTPException(
            status_code=403,
            detail=f"Access denied: unsupported file extension '{chosen.suffix or '(none)'}'.",
        )

    return chosen


def workspace_save_path(name: str) -> Path:
    """Return a safe, project-local JSON path for a named workspace preset."""
    clean_name = name.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}", clean_name):
        from fastapi import HTTPException
        raise HTTPException(
            status_code=400,
            detail="Workspace names must be 1-64 letters, numbers, spaces, underscores, or hyphens."
        )
    return SAVES_DIR / f"{clean_name}.json"


def _gaia_db_path() -> Optional[Path]:
    """Resolve the authoritative SQLite database path for GAIA."""
    from core.gaia_connection import resolve_gaia_db_path
    return resolve_gaia_db_path()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.getLogger("numba").setLevel(logging.WARNING)
    logger.info("Initializing SIN server lifespan...")

    SAVES_DIR.mkdir(exist_ok=True)
    if not (STATIC_DIR / "index.html").is_file():
        logger.warning("SIN frontend is not built. Run: npm --prefix editor run build")
    yield
    sin_realtime_host.shutdown()
    logger.info("Shutting down SIN server lifespan...")


sin_realtime_host = RealtimeAudioHost(name="sin", include_scope=True)

from core.api_errors import install_fastapi_error_handlers

app = FastAPI(
    title="SIN API",
    description="Node editor, workspace, and audio-rendering API for SIN",
    version="0.1.0",
    lifespan=lifespan
)
install_fastapi_error_handlers(app, service="sin")
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=1)

api_router = APIRouter(prefix="/api")


@api_router.get("/realtime/status", tags=["Realtime"])
def realtime_status():
    return sin_realtime_host.status()


@api_router.websocket("/realtime/ws")
async def realtime_ws(websocket: WebSocket):
    await sin_realtime_host.handle_websocket(websocket)


@api_router.get("/health", tags=["System"])
def health_check():
    """
    Health check endpoint to verify API server is operational.
    """
    logger.debug("Health check requested.")
    return {
        "status": "ok",
        "service": "sin-api",
        "version": "0.1.0"
    }


from ermes import FxModuleModel, AudioNodeModel, PoolResolveRequest



from collections import OrderedDict
from core.engines import get_renderer_for_node, build_node_object

MAX_RAM_PREVIEW_ENTRIES = 64
RAM_PREVIEW_STORE: OrderedDict[str, Dict[str, Any]] = OrderedDict()


def _put_ram_preview(key: str, entry: Dict[str, Any]) -> None:
    RAM_PREVIEW_STORE[key] = entry
    RAM_PREVIEW_STORE.move_to_end(key)
    while len(RAM_PREVIEW_STORE) > MAX_RAM_PREVIEW_ENTRIES:
        RAM_PREVIEW_STORE.popitem(last=False)


def _encode_wav_bytes(audio_out: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(
        buf,
        np.moveaxis(audio_out, -1, 0) if audio_out.ndim > 1 else audio_out,
        int(sample_rate),
        format="WAV",
    )
    return buf.getvalue()


def _store_preview_and_stems(
    node_key: str,
    bytes_data: bytes,
    out_filename: str,
    node_name: str,
    sample_rate: int,
    payload_snapshot: Dict[str, Any],
    payload_fingerprint: str,
    manifest: Dict[str, Any],
    node_stems: Dict[Any, np.ndarray],
) -> None:
    nodes_manifest = manifest.get("nodes", {})
    for stem_id, stem_audio in node_stems.items():
        if node_key == str(stem_id) or node_key == f"export_{stem_id}" or node_key.endswith(f"_{stem_id}"):
            if stem_id in nodes_manifest:
                nodes_manifest[stem_id]["audio_url"] = f"/api/preview/stream/{node_key}?v={payload_fingerprint}"
            continue
        stem_key = f"stem_{node_key}_{stem_id}"
        _put_ram_preview(stem_key, {
            "wav_bytes": None,
            "stem_audio": stem_audio,
            "filename": f"stem_{stem_id}.wav",
            "node_name": f"Node_{stem_id}",
            "sample_rate": sample_rate,
            "payload_fingerprint": payload_fingerprint,
        })
        if stem_id in nodes_manifest:
            nodes_manifest[stem_id]["audio_url"] = f"/api/preview/stream/{stem_key}?v={payload_fingerprint}"

    _put_ram_preview(node_key, {
        "wav_bytes": bytes_data,
        "filename": out_filename,
        "node_name": node_name,
        "sample_rate": sample_rate,
        "payload": payload_snapshot,
        "payload_fingerprint": payload_fingerprint,
        "manifest": manifest,
    })

def resolve_render_export(payload: AudioNodeModel) -> tuple[str, str, str]:
    """
    Resolves the export directory, filename with variable substitution,
    and returns (target_directory, out_filename, file_url).
    Supports variables:
      {name}, {bpm}, {bars}, {key}, {date}, {time}, {datetime}, {idx}, {incremental}, {type}, {id}
    """
    from datetime import datetime
    import re
    from urllib.parse import quote

    # If both export_directory and export_pattern are unset, fall back to legacy temp_renders behavior
    if payload.export_directory is None and payload.export_pattern is None:
        temp_root = Path("temp_renders").resolve(strict=False)
        temp_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        raw_base = payload.filename or "output"
        if any(sep in str(raw_base) for sep in ("/", "\\", ":", "\x00")) or ".." in str(raw_base):
            raise HTTPException(status_code=400, detail="Invalid export filename: path separators and traversal are not allowed.")
        base_name = re.sub(r"[^\w\-.]", "_", str(raw_base)).strip("._") or "output"
        clean_node = re.sub(r"[^\w\-.]", "_", str(payload.node_name or "output")).strip("._") or "output"
        out_filename = _validate_safe_filename(f"{timestamp}_{base_name}_{clean_node}.wav", label="export filename")
        return str(temp_root), out_filename, f"/temp_renders/{out_filename}"

    raw_dir = (payload.export_directory or "exports").strip()
    base_dir_path = Path.cwd().resolve(strict=False)
    base_dir = str(base_dir_path)
    allowed_dir_roots = _get_directory_roots()
    target_path = _resolve_contained_path(
        raw_dir,
        allowed_roots=allowed_dir_roots,
        relative_bases=[base_dir_path],
        require_file=False,
        forbidden_detail="Export directory must stay within allowed workspace/export roots.",
    )
    if any(part in _FORBIDDEN_EXPORT_DIR_PARTS for part in target_path.parts):
        raise HTTPException(status_code=403, detail="Export directory cannot target internal system folders.")
    target_dir = str(target_path)

    os.makedirs(target_dir, exist_ok=True)
    with _SESSION_RENDER_DIRS_LOCK:
        _SESSION_RENDER_DIRS.add(target_path)

    clean_project = re.sub(r'[^\w\-.]', '_', payload.project_name or payload.project or "project").strip('_') or "project"
    clean_name = re.sub(r'[^\w\-.]', '_', payload.node_name or "output").strip('_') or "output"
    now = datetime.now()
    bpm_val = f"{int(payload.bpm)}" if float(payload.bpm).is_integer() else f"{payload.bpm:.1f}"
    bars_val = f"{int(payload.total_bars)}" if payload.total_bars and float(payload.total_bars).is_integer() else f"{payload.total_bars or 4}"
    key_val = re.sub(r'[^\w\-#]', '', payload.key or "").strip() or "nokey"
    type_val = re.sub(r'[^\w\-]', '', payload.node_type or "track").lower()
    id_val = str(payload.node_id or 0)
    date_val = now.strftime("%Y%m%d")
    time_val = now.strftime("%H%M%S")
    datetime_val = now.strftime("%Y%m%d_%H%M%S")

    pattern = (payload.export_pattern or "{project}_{name}_{idx}").strip()
    if any(sep in pattern for sep in ("/", "\\", ":", "\x00")) or ".." in pattern:
        raise HTTPException(
            status_code=400,
            detail="Invalid export_pattern: path separators, drive prefixes, and traversal are not allowed.",
        )
    if pattern.endswith(".wav"):
        pattern = pattern[:-4]

    token_map = {
        "{project}": clean_project,
        "{project_name}": clean_project,
        "{name}": clean_name,
        "{node_name}": clean_name,
        "{bpm}": bpm_val,
        "{bars}": bars_val,
        "{key}": key_val,
        "{type}": type_val,
        "{id}": id_val,
        "{date}": date_val,
        "{time}": time_val,
        "{datetime}": datetime_val,
    }

    subbed = pattern
    for token, val in token_map.items():
        subbed = subbed.replace(token, val)

    overwrite_mode = (payload.export_overwrite_mode or "incremental").lower()
    has_idx_token = "{idx}" in subbed or "{incremental}" in subbed

    if has_idx_token:
        idx_placeholder = "__IDX_TOKEN__"
        template = subbed.replace("{idx}", idx_placeholder).replace("{incremental}", idx_placeholder)
        escaped_template = re.escape(template).replace(idx_placeholder, r"(\d+)")
        regex = re.compile(rf"^{escaped_template}\.wav$", re.IGNORECASE)

        existing_indices: list[int] = []
        if os.path.exists(target_dir):
            for fname in os.listdir(target_dir):
                m = regex.match(fname)
                if m:
                    try:
                        existing_indices.append(int(m.group(1)))
                    except ValueError:
                        pass

        if overwrite_mode == "overwrite":
            next_idx = 1
        else:
            next_idx = (max(existing_indices) + 1) if existing_indices else 1

        idx_str = f"{next_idx:03d}"
        final_base = template.replace(idx_placeholder, idx_str)
        out_filename = f"{final_base}.wav"
    else:
        final_base = subbed
        if overwrite_mode == "overwrite":
            out_filename = f"{final_base}.wav"
        else:
            candidate = f"{final_base}.wav"
            if not os.path.exists(os.path.join(target_dir, candidate)):
                out_filename = candidate
            else:
                regex = re.compile(rf"^{re.escape(final_base)}_(\d+)\.wav$", re.IGNORECASE)
                existing_indices = []
                for fname in os.listdir(target_dir):
                    m = regex.match(fname)
                    if m:
                        try:
                            existing_indices.append(int(m.group(1)))
                        except ValueError:
                            pass
                next_idx = (max(existing_indices) + 1) if existing_indices else 1
                out_filename = f"{final_base}_{next_idx:03d}.wav"

    out_filename = _validate_safe_filename(out_filename, label="export filename")
    out_full = (target_path / out_filename).resolve(strict=False)
    if not _is_within_root(target_path, out_full):
        raise HTTPException(status_code=403, detail="Export filename escaped destination directory.")

    if _is_within_root(base_dir_path, out_full):
        rel_path = os.path.relpath(str(out_full), base_dir).replace("\\", "/")
    else:
        rel_path = str(out_full)
    file_url = f"/api/renders/file?path={quote(rel_path)}"
    return target_dir, out_filename, file_url

@api_router.post("/render", tags=["System"])
def render_graph(payload: AudioNodeModel):
    from fastapi import HTTPException
    logger.info(f"[API /render] Rendering node '{payload.node_name}' (type: {payload.node_type}) at {payload.bpm} BPM")
    try:
        with collect_runtime_trace() as runtime_entries:
            trace_runtime(f"Render request accepted: {payload.node_name} ({payload.node_type})", "common")
            sys = System(
                bpm=payload.bpm,
                render_mode="offline",
                allow_bypassed_export=bool(getattr(payload, "allow_bypassed_export", False)),
            )
            renderer = get_renderer_for_node(payload.node_type)
            trace_runtime(f"Renderer selected: {renderer.__class__.__name__}")

            render_started_at = perf_counter()
            audio_out = renderer.render(payload, sys)
            trace_runtime(
                f"Graph rendered: {audio_out.shape[-1]} samples "
                f"({(perf_counter() - render_started_at) * 1000.0:.1f} ms)"
            )
            logger.debug(f"[DSP] Render complete. Output length: {audio_out.shape[-1]} samples.")

            target_dir, out_filename, file_url = resolve_render_export(payload)
            out_path = os.path.join(target_dir, out_filename)

            write_started_at = perf_counter()
            sf.write(
                out_path,
                np.moveaxis(audio_out, -1, 0) if audio_out.ndim > 1 else audio_out,
                sys.sample_rate,
            )
            trace_runtime(
                f"Render file written: {out_filename} to {target_dir} "
                f"({(perf_counter() - write_started_at) * 1000.0:.1f} ms)",
                "common",
            )
            logger.info(f"[API /render] Rendered audio saved to '{out_path}'")

            return {
                "status": "success",
                "file_url": file_url,
                "filename": out_filename,
                "file_path": out_path,
                "directory": target_dir,
                "runtime_log": runtime_entries,
            }
    except HTTPException:
        raise
    except Exception as e:
        from core.processors.voice_isolator import ModelNotInstalledError

        if isinstance(e, ModelNotInstalledError):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "model_missing",
                    "model_id": e.model_id,
                    "message": str(e),
                    "model_status": e.model_status,
                },
            )
        logger.error(f"[API /render Error] {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@api_router.post("/preview", tags=["Preview"])
def preview_graph_ram(payload: AudioNodeModel):
    import io
    from fastapi import HTTPException
    logger.info(f"[API /preview] Rendering RAM preview for node '{payload.node_name}' (type: {payload.node_type}) at {payload.bpm} BPM")
    try:
        with collect_runtime_trace() as runtime_entries:
            trace_runtime(f"Preview request accepted: {payload.node_name} ({payload.node_type})", "common")
            payload_snapshot = (
                payload.model_dump(mode="json")
                if hasattr(payload, "model_dump")
                else payload.dict()
            )
            payload_fingerprint = hashlib.sha1(
                json.dumps(payload_snapshot, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()[:16]
            base_name = payload.filename or "preview"
            node_key = payload.filename or payload.node_name
            out_filename = f"{base_name}_{payload.node_name}.wav"
            cached_preview = RAM_PREVIEW_STORE.get(node_key)
            if cached_preview and cached_preview.get("payload_fingerprint") == payload_fingerprint:
                RAM_PREVIEW_STORE.move_to_end(node_key)
                trace_runtime(
                    f"Preview cache hit: {node_key} ({len(cached_preview['wav_bytes'])} bytes)",
                    "common",
                )
                return {
                    "status": "success",
                    "preview_id": node_key,
                    "audio_url": f"/api/preview/stream/{node_key}?v={payload_fingerprint}",
                    "filename": cached_preview["filename"],
                    "runtime_log": runtime_entries,
                    "manifest": cached_preview.get("manifest", {"nodes": {}}),
                    "cached": True,
                }

            sys = System(bpm=payload.bpm, render_mode="preview")
            renderer = get_renderer_for_node(payload.node_type)
            trace_runtime(f"Renderer selected: {renderer.__class__.__name__}")
            render_started_at = perf_counter()
            audio_out = renderer.render(payload, sys)
            trace_runtime(
                f"Graph rendered: {audio_out.shape[-1]} samples "
                f"({(perf_counter() - render_started_at) * 1000.0:.1f} ms)"
            )
            # Keep an intentionally silent/disconnected graph preview decodable by browsers.
            if audio_out.shape[-1] == 0:
                audio_out = np.zeros(max(1, sys.sample_rate // 10), dtype=np.float32)
                trace_runtime("Empty graph output replaced with a 100 ms silent preview", "warning")

            encode_started_at = perf_counter()
            bytes_data = _encode_wav_bytes(audio_out, sys.sample_rate)
            trace_runtime(
                f"Preview WAV encoded: {len(bytes_data)} bytes "
                f"({(perf_counter() - encode_started_at) * 1000.0:.1f} ms)"
            )

            manifest = getattr(sys, "manifest", {"nodes": {}})
            _store_preview_and_stems(
                node_key=node_key,
                bytes_data=bytes_data,
                out_filename=out_filename,
                node_name=payload.node_name,
                sample_rate=sys.sample_rate,
                payload_snapshot=payload_snapshot,
                payload_fingerprint=payload_fingerprint,
                manifest=manifest,
                node_stems=getattr(sys, "_node_stems", {}),
            )
            trace_runtime(f"RAM preview stored: {node_key}", "common")

            logger.info(f"[API /preview] Stored RAM preview for key '{node_key}' ({len(bytes_data)} bytes)")
            return {
                "status": "success",
                "preview_id": node_key,
                "audio_url": f"/api/preview/stream/{node_key}?v={payload_fingerprint}",
                "filename": out_filename,
                "runtime_log": runtime_entries,
                "manifest": manifest,
                "cached": False,
            }
    except Exception as e:
        logger.error(f"[API /preview Error] {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def _ensure_ram_preview_wav_bytes(data: Dict[str, Any]) -> bytes:
    wav_bytes = data.get("wav_bytes")
    if wav_bytes is not None:
        return wav_bytes
    stem_audio = data.get("stem_audio")
    if stem_audio is None:
        return b""
    wav_bytes = _encode_wav_bytes(stem_audio, int(data.get("sample_rate", 44100)))
    data["wav_bytes"] = wav_bytes
    data.pop("stem_audio", None)
    return wav_bytes


@api_router.get("/preview/stream/{node_id:path}", tags=["Preview"])
def stream_ram_preview(node_id: str, request: Request):
    from fastapi import Response, HTTPException
    data = RAM_PREVIEW_STORE.get(node_id)
    if not data:
        raise HTTPException(status_code=404, detail="RAM preview not found for specified node")
    RAM_PREVIEW_STORE.move_to_end(node_id)

    wav_bytes = _ensure_ram_preview_wav_bytes(data)
    total_size = len(wav_bytes)
    range_header = request.headers.get("range")
    etag = f'"{data.get("payload_fingerprint", node_id)}"'
    common_headers = {
        "Accept-Ranges": "bytes",
        # Each payload version has its own query-string URL. Let the audio
        # element and waveform decoder share the browser cache instead of
        # transferring the same in-memory WAV twice.
        "Cache-Control": "private, max-age=300, immutable",
        "ETag": etag,
    }

    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=common_headers)

    if not range_header:
        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={**common_headers, "Content-Length": str(total_size)},
        )

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        return Response(
            status_code=416,
            headers={**common_headers, "Content-Range": f"bytes */{total_size}"},
        )

    start_text, end_text = match.groups()
    if start_text:
        start = int(start_text)
        end = min(int(end_text), total_size - 1) if end_text else total_size - 1
    else:
        suffix_length = int(end_text)
        if suffix_length <= 0:
            return Response(
                status_code=416,
                headers={**common_headers, "Content-Range": f"bytes */{total_size}"},
            )
        start = max(0, total_size - suffix_length)
        end = total_size - 1

    if start >= total_size or start > end:
        return Response(
            status_code=416,
            headers={**common_headers, "Content-Range": f"bytes */{total_size}"},
        )

    partial = wav_bytes[start:end + 1]
    return Response(
        content=partial,
        status_code=206,
        media_type="audio/wav",
        headers={
            **common_headers,
            "Content-Length": str(len(partial)),
            "Content-Range": f"bytes {start}-{end}/{total_size}",
        },
    )

@api_router.post("/preview/clear", tags=["Preview"])
def clear_ram_preview_cache():
    from core.dag_cache import GLOBAL_DAG_CACHE
    logger.info(f"[API /preview] Wiping RAM preview store ({len(RAM_PREVIEW_STORE)} entries cleared)")
    RAM_PREVIEW_STORE.clear()
    GLOBAL_DAG_CACHE.clear()
    return {"status": "success", "cleared": True}


class InvalidateNodesRequest(BaseModel):
    node_ids: Optional[list[Any]] = None
    node_id: Optional[Any] = None


@api_router.post("/preview/invalidate", tags=["Preview"])
def invalidate_graph_nodes(payload: Optional[InvalidateNodesRequest] = None):
    from core.dag_cache import GLOBAL_DAG_CACHE
    invalidated_all: set[str] = set()
    ids_to_process = []
    if payload:
        if payload.node_ids:
            ids_to_process.extend(payload.node_ids)
        if payload.node_id is not None:
            ids_to_process.append(payload.node_id)
    if not ids_to_process:
        GLOBAL_DAG_CACHE.clear()
        RAM_PREVIEW_STORE.clear()
        logger.info("[API /preview/invalidate] Fully cleared DAG cache and RAM preview store")
        return {"status": "success", "invalidated": "all"}

    for nid in ids_to_process:
        inv = GLOBAL_DAG_CACHE.invalidate_downstream(nid)
        invalidated_all.update(inv)
        for k in list(RAM_PREVIEW_STORE.keys()):
            if k == str(nid) or k == f"export_{nid}" or f"_{nid}" in k:
                RAM_PREVIEW_STORE.pop(k, None)

    logger.info(f"[API /preview/invalidate] Invalidated {len(invalidated_all)} nodes downstream: {invalidated_all}")
    return {"status": "success", "invalidated": list(invalidated_all)}


@api_router.post("/preview/stream-progressive", tags=["Preview"])
def preview_graph_progressive(payload: AudioNodeModel, format: Optional[str] = None):
    import base64
    import io
    import struct
    from fastapi.responses import StreamingResponse
    from core.dag_cache import compute_waveform_peaks

    is_binary = (format == "binary")

    def generate_chunks():
        try:
            with collect_runtime_trace() as runtime_entries:
                trace_runtime(f"Progressive stream accepted: {payload.node_name} ({payload.node_type})", "common")
                dsp_start = perf_counter()
                sys = System(bpm=payload.bpm, render_mode="preview")
                renderer = get_renderer_for_node(payload.node_type)
                trace_runtime(f"Renderer selected: {renderer.__class__.__name__}")
                full_audio = renderer.render(payload, sys)
                render_duration_ms = (perf_counter() - dsp_start) * 1000.0
                trace_runtime(
                    f"Graph rendered: {full_audio.shape[-1] if full_audio.size > 0 else 0} samples "
                    f"({render_duration_ms:.1f} ms)"
                )
                payload_snapshot = (
                    payload.model_dump(mode="json")
                    if hasattr(payload, "model_dump")
                    else payload.dict()
                )
                payload_fingerprint = hashlib.sha1(
                    json.dumps(payload_snapshot, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                ).hexdigest()[:16]
                node_key = payload.filename or payload.node_name or "preview"

                bpm = float(sys.bpm or payload.bpm or 120.0)
                samples_per_bar = sys.samples_per_bar
                seconds_per_bar = sys.seconds_per_bar
                manifest = getattr(sys, "manifest", {"nodes": {}})

                if full_audio.size == 0:
                    full_audio = np.zeros(samples_per_bar, dtype=np.float32)

                total_samples = full_audio.shape[-1]
                total_bars = max(1, int(np.ceil(total_samples / max(1, samples_per_bar))))
                if payload.total_bars is not None and float(payload.total_bars) > 0:
                    total_bars = max(1, int(np.ceil(float(payload.total_bars))))

                manifest["total_bars"] = total_bars
                manifest["total_duration"] = total_samples / float(sys.sample_rate)
                manifest["bpm"] = bpm
                manifest["sample_rate"] = sys.sample_rate

                # Store full rendered WAV in RAM_PREVIEW_STORE for instant loops & zero-latency replays
                bytes_data = _encode_wav_bytes(full_audio, sys.sample_rate)
                out_filename = f"{node_key}.wav"
                _store_preview_and_stems(
                    node_key=node_key,
                    bytes_data=bytes_data,
                    out_filename=out_filename,
                    node_name=payload.node_name,
                    sample_rate=sys.sample_rate,
                    payload_snapshot=payload_snapshot,
                    payload_fingerprint=payload_fingerprint,
                    manifest=manifest,
                    node_stems=getattr(sys, "_node_stems", {}),
                )

            # Stream progressive bar chunks
            for bar_idx in range(total_bars):
                start_sample = bar_idx * samples_per_bar
                end_sample = min(total_samples, (bar_idx + 1) * samples_per_bar)

                if start_sample < total_samples:
                    bar_audio = full_audio[..., start_sample:end_sample]
                    if bar_audio.shape[-1] < samples_per_bar:
                        pad = np.zeros((*bar_audio.shape[:-1], samples_per_bar - bar_audio.shape[-1]), dtype=np.float32)
                        bar_audio = np.concatenate([bar_audio, pad], axis=-1)
                else:
                    channels = full_audio.shape[:-1] if full_audio.ndim > 1 else ()
                    bar_audio = np.zeros((*channels, samples_per_bar), dtype=np.float32)

                slice_bytes = _encode_wav_bytes(bar_audio, sys.sample_rate)
                bar_peaks = compute_waveform_peaks(bar_audio, columns=64)

                if is_binary:
                    chunk_obj = {
                        "chunk_type": "bar",
                        "bar_index": bar_idx,
                        "total_bars": total_bars,
                        "bpm": bpm,
                        "start_seconds": bar_idx * seconds_per_bar,
                        "duration_seconds": seconds_per_bar,
                        "peaks": bar_peaks,
                    }
                    meta_bytes = json.dumps(chunk_obj).encode("utf-8")
                    header = struct.pack(">4sII", b"SINB", len(meta_bytes), len(slice_bytes))
                    yield header + meta_bytes + slice_bytes
                else:
                    bar_b64 = base64.b64encode(slice_bytes).decode("ascii")
                    chunk_obj = {
                        "chunk_type": "bar",
                        "bar_index": bar_idx,
                        "total_bars": total_bars,
                        "bpm": bpm,
                        "start_seconds": bar_idx * seconds_per_bar,
                        "duration_seconds": seconds_per_bar,
                        "audio_base64": bar_b64,
                        "peaks": bar_peaks,
                    }
                    yield json.dumps(chunk_obj) + "\n"

            # Final completion chunk with telemetry & metrics
            final_obj = {
                "chunk_type": "complete",
                "preview_id": node_key,
                "audio_url": f"/api/preview/stream/{node_key}?v={payload_fingerprint}",
                "total_bars": total_bars,
                "total_duration": total_samples / float(sys.sample_rate),
                "manifest": manifest,
                "runtime_log": runtime_entries,
                "metrics": {
                    "render_ms": round(render_duration_ms, 2),
                    "total_bars": total_bars,
                    "sample_rate": sys.sample_rate,
                },
            }

            if is_binary:
                meta_bytes = json.dumps(final_obj).encode("utf-8")
                header = struct.pack(">4sII", b"SINB", len(meta_bytes), 0)
                yield header + meta_bytes
            else:
                yield json.dumps(final_obj) + "\n"

        except GeneratorExit:
            # Client aborted or disconnected from stream
            return
        except Exception as e:
            logger.error(f"[API /preview/stream-progressive Error] {e}", exc_info=True)
            err_obj = {"chunk_type": "error", "error": str(e)}
            if is_binary:
                meta_bytes = json.dumps(err_obj).encode("utf-8")
                header = struct.pack(">4sII", b"SINB", len(meta_bytes), 0)
                yield header + meta_bytes
            else:
                yield json.dumps(err_obj) + "\n"

    media_type = "application/octet-stream" if is_binary else "application/x-ndjson"
    return StreamingResponse(generate_chunks(), media_type=media_type)

@api_router.post("/preview/export/{node_id:path}", tags=["Preview"])
def export_ram_preview(node_id: str, payload: Optional[AudioNodeModel] = None):
    export_root = Path("export").resolve(strict=False)
    export_root.mkdir(parents=True, exist_ok=True)

    ram_data = RAM_PREVIEW_STORE.get(node_id)
    if ram_data:
        raw_name = str(ram_data.get("filename") or "preview.wav")
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(raw_name.replace("\\", "/"))).strip("._") or "preview.wav"
        filename = _validate_safe_filename(safe_name, label="export filename")
        export_path = (export_root / filename).resolve(strict=False)
        if not _is_within_root(export_root, export_path):
            raise HTTPException(status_code=403, detail="Export path escaped export directory.")
        with open(export_path, "wb") as f:
            f.write(_ensure_ram_preview_wav_bytes(ram_data))
        logger.info(f"[API /preview/export] Directly exported RAM preview '{filename}' to disk ({export_path})")
        return {"status": "success", "file_url": f"/export/{filename}", "filename": filename}

    if payload:
        sys = System(bpm=payload.bpm)
        renderer = get_renderer_for_node(payload.node_type)
        audio_out = renderer.render(payload, sys)
        clean_node = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(payload.node_name or "preview")).strip("._") or "preview"
        filename = _validate_safe_filename(f"{clean_node}.wav", label="export filename")
        export_path = (export_root / filename).resolve(strict=False)
        if not _is_within_root(export_root, export_path):
            raise HTTPException(status_code=403, detail="Export path escaped export directory.")
        sf.write(
            str(export_path),
            np.moveaxis(audio_out, -1, 0) if audio_out.ndim > 1 else audio_out,
            sys.sample_rate,
        )
        return {"status": "success", "file_url": f"/export/{filename}", "filename": filename}

    raise HTTPException(status_code=404, detail="No RAM preview found to export")

class ExportRequest(BaseModel):
    filename: str


class WorkspacePresetRequest(BaseModel):
    name: str
    preset: Dict[str, Any]


class StageSaveRequest(BaseModel):
    stage: Dict[str, Any]


@api_router.get("/stage", tags=["Stage"])
def load_current_stage():
    """Load the sole auto-saved editor stage, if one has been created."""
    if not STAGE_SAVE_PATH.exists():
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="No current stage has been saved")
    try:
        with STAGE_SAVE_PATH.open("r", encoding="utf-8") as handle:
            stage = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Could not read the current editor stage")
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="The current stage could not be read") from exc
    return {"stage": stage}


_STAGE_SAVE_LOCK = threading.Lock()


@api_router.put("/stage", tags=["Stage"])
@api_router.post("/stage", tags=["Stage"])
def save_current_stage(payload: StageSaveRequest):
    """Atomically replace the sole auto-saved editor stage (serialized & race-safe)."""
    SAVES_DIR.mkdir(exist_ok=True)
    temporary_path = STAGE_SAVE_PATH.with_name(f".{STAGE_SAVE_PATH.name}.{uuid.uuid4().hex}.tmp")
    with _STAGE_SAVE_LOCK:
        try:
            with temporary_path.open("w", encoding="utf-8") as handle:
                json.dump(payload.stage, handle, ensure_ascii=False, separators=(",", ":"))
            os.replace(temporary_path, STAGE_SAVE_PATH)
        except (OSError, TypeError) as exc:
            logger.exception("Could not save the current editor stage")
            temporary_path.unlink(missing_ok=True)
            from fastapi import HTTPException
            raise HTTPException(status_code=500, detail="The current stage could not be saved") from exc
    return {"status": "saved"}


@api_router.get("/workspaces", tags=["Workspaces"])
def list_workspace_presets():
    SAVES_DIR.mkdir(exist_ok=True)
    files = sorted(
        (path for path in SAVES_DIR.glob("*.json") if path != STAGE_SAVE_PATH),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return {
        "workspaces": [
            {
                "name": path.stem,
                "filename": path.name,
                "updated_at": path.stat().st_mtime,
                "size": path.stat().st_size,
            }
            for path in files
        ]
    }


@api_router.get("/workspaces/{name}", tags=["Workspaces"])
def load_workspace_preset(name: str):
    save_path = workspace_save_path(name)
    if not save_path.exists():
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Workspace preset not found")
    try:
        with save_path.open("r", encoding="utf-8") as handle:
            preset = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Could not read workspace preset '%s'", name)
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Workspace preset could not be read") from exc
    return {"name": save_path.stem, "preset": preset}


@api_router.post("/workspaces", tags=["Workspaces"])
def save_workspace_preset(payload: WorkspacePresetRequest):
    save_path = workspace_save_path(payload.name)
    SAVES_DIR.mkdir(exist_ok=True)
    temporary_path = save_path.with_suffix(".tmp")
    try:
        with temporary_path.open("w", encoding="utf-8") as handle:
            json.dump(payload.preset, handle, ensure_ascii=False, indent=2)
        os.replace(temporary_path, save_path)
    except (OSError, TypeError) as exc:
        logger.exception("Could not save workspace preset '%s'", payload.name)
        temporary_path.unlink(missing_ok=True)
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Workspace preset could not be saved") from exc
    return {"name": save_path.stem, "status": "saved"}


@api_router.delete("/workspaces/{name}", tags=["Workspaces"])
def delete_workspace_preset(name: str):
    save_path = workspace_save_path(name)
    if not save_path.exists():
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Workspace preset not found")
    save_path.unlink()
    return {"name": save_path.stem, "status": "deleted"}

@api_router.post("/graph/convert", tags=["Graph"])
def convert_canonical_graph(doc: Dict[str, Any]):
    from ermes.py.compiler import graph_to_workspace
    from fastapi import HTTPException
    try:
        raw_graph = doc.get("graph", doc)
        project_root = doc.get("project_root") if isinstance(doc, dict) else None
        return graph_to_workspace(raw_graph, project_root=project_root)
    except Exception as e:
        logger.exception("Failed to convert canonical graph")
        raise HTTPException(status_code=400, detail=str(e))


@api_router.get("/renders/temp", tags=["System"])
def get_temp_renders():
    temp_dir = "temp_renders"
    if not os.path.exists(temp_dir):
        return {"files": []}
    files = [f for f in os.listdir(temp_dir) if f.endswith(".wav")]
    # Sort files by creation time descending (newest first)
    files.sort(key=lambda x: os.path.getctime(os.path.join(temp_dir, x)), reverse=True)
    return {
        "files": [
            {
                "filename": f,
                "url": f"/temp_renders/{f}",
                "filepath": os.path.abspath(os.path.join(temp_dir, f)),
            }
            for f in files
        ]
    }

@api_router.post("/renders/export", tags=["System"])
def export_render(payload: ExportRequest):
    import shutil

    safe_filename = _validate_safe_filename(payload.filename, label="filename")
    temp_root = Path("temp_renders").resolve(strict=False)
    export_root = Path("export").resolve(strict=False)

    raw_temp = temp_root / safe_filename
    temp_path = raw_temp.resolve(strict=False)
    if not _is_within_root(temp_root, temp_path):
        raise HTTPException(status_code=403, detail="Source render path escapes temp_renders directory.")
    if not temp_path.is_file():
        raise HTTPException(status_code=404, detail="Temporary file not found")

    export_root.mkdir(parents=True, exist_ok=True)
    export_path = (export_root / safe_filename).resolve(strict=False)
    if not _is_within_root(export_root, export_path):
        raise HTTPException(status_code=403, detail="Export destination escapes export directory.")

    shutil.move(str(temp_path), str(export_path))

    return {"status": "success", "file_url": f"/export/{safe_filename}"}

@api_router.get("/renders/file", tags=["System"])
def get_rendered_file(path: str):
    cwd = Path.cwd().resolve(strict=False)
    full_path = _resolve_contained_path(
        path,
        allowed_roots=_get_render_roots(),
        relative_bases=[cwd, PROJECT_ROOT],
        allowed_exts=_RENDER_ALLOWED_EXTS,
        require_file=True,
        not_found_detail="Rendered file not found",
        forbidden_detail="Access denied: rendered file path is outside allowed render directories.",
    )
    return FileResponse(
        str(full_path),
        media_type="audio/wav",
        filename=full_path.name,
        headers={"Accept-Ranges": "bytes"},
    )

@api_router.get("/directories", tags=["System"])
def list_directories(path: Optional[str] = None):
    base_dir_path = Path.cwd().resolve(strict=False)
    allowed_roots = _get_directory_roots()

    if not path or path.strip() in (".", "", "/"):
        target_path = base_dir_path
    else:
        target_path = _resolve_contained_path(
            path,
            allowed_roots=allowed_roots,
            relative_bases=[base_dir_path],
            require_file=False,
            forbidden_detail="Access denied: directory path is outside allowed roots.",
        )

    if target_path.exists() and not target_path.is_dir():
        raise HTTPException(status_code=400, detail="Requested path is not a directory.")

    dirs: List[str] = []
    if target_path.is_dir():
        try:
            with os.scandir(target_path) as entries:
                for entry in entries:
                    try:
                        if entry.name.startswith("."):
                            continue
                        entry_resolved = Path(entry.path).resolve(strict=False)
                        if entry_resolved.is_dir() and _is_within_any_root(allowed_roots, entry_resolved):
                            dirs.append(entry.name)
                    except OSError:
                        pass
            dirs.sort(key=lambda s: s.lower())
        except Exception as exc:
            logger.debug("[API /directories] scan failed for %s: %s", target_path, exc)

    if _is_within_root(base_dir_path, target_path):
        rel_current = os.path.relpath(str(target_path), str(base_dir_path)).replace("\\", "/")
        if rel_current == ".":
            rel_current = ""
        parent_path = target_path.parent
        if _norm_path_key(target_path) == _norm_path_key(base_dir_path) or not _is_within_root(base_dir_path, parent_path):
            rel_parent: Optional[str] = None
        else:
            rel_parent = os.path.relpath(str(parent_path), str(base_dir_path)).replace("\\", "/")
            if rel_parent == ".":
                rel_parent = ""
    else:
        rel_current = str(target_path)
        parent_path = target_path.parent
        rel_parent = (
            str(parent_path)
            if parent_path != target_path and _is_within_any_root(allowed_roots, parent_path)
            else None
        )

    common_roots = [
        {"name": "exports", "path": "exports"},
        {"name": "workspace", "path": ""},
    ]
    if (base_dir_path / "assets").exists():
        common_roots.append({"name": "assets", "path": "assets"})

    return {
        "current_path": rel_current,
        "absolute_path": str(target_path),
        "parent_path": rel_parent,
        "directories": dirs,
        "roots": common_roots,
    }

def _get_gaia_metadata_batch(filepaths: List[str]) -> Dict[str, Dict[str, Any]]:
    results: Dict[str, Dict[str, Any]] = {fp: {"bpm": None, "key": None} for fp in filepaths if fp}
    if not results:
        return results
    db_path = _gaia_db_path()
    if not db_path:
        return results
    try:
        import sqlite3
        abs_to_orig: Dict[str, List[str]] = {}
        query_paths: List[str] = []
        for fp in results:
            abs_fp = os.path.abspath(fp)
            abs_to_orig.setdefault(abs_fp, []).append(fp)
            abs_to_orig.setdefault(fp, []).append(fp)
            query_paths.extend([fp, abs_fp])
        unique_paths = list(dict.fromkeys(query_paths))
        placeholders = ",".join("?" for _ in unique_paths)
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(f"""
                SELECT i.absolute_path, s.bpm, s.key
                FROM items i
                LEFT JOIN sample_items s ON i.id = s.id
                WHERE i.absolute_path IN ({placeholders})
            """, unique_paths).fetchall()
            unresolved = set(results.keys())
            for row in rows:
                row_path = row["absolute_path"]
                meta = {
                    "bpm": float(row["bpm"]) if row["bpm"] is not None else None,
                    "key": row["key"],
                }
                for orig in abs_to_orig.get(row_path, []):
                    results[orig] = meta
                    unresolved.discard(orig)

            if unresolved:
                colls = conn.execute("SELECT absolute_path, manifest_json FROM collection_items").fetchall()
                for c in colls:
                    root = c["absolute_path"] or ""
                    if not c["manifest_json"]:
                        continue
                    try:
                        manifest = json.loads(c["manifest_json"])
                        for entry in manifest:
                            rel = entry.get("relative_path") or ""
                            cand = os.path.abspath(os.path.join(root, rel))
                            fname = entry.get("filename")
                            for orig in list(unresolved):
                                if cand == os.path.abspath(orig) or fname == os.path.basename(orig):
                                    results[orig] = {"bpm": entry.get("bpm"), "key": entry.get("key")}
                                    unresolved.discard(orig)
                    except Exception:
                        pass
    except Exception:
        pass
    return results


def _get_gaia_metadata(filepath: str) -> Dict[str, Any]:
    if not filepath:
        return {"bpm": None, "key": None}
    return _get_gaia_metadata_batch([filepath]).get(filepath, {"bpm": None, "key": None})


def _get_gaia_bpm(filepath: str) -> Optional[float]:
    bpm = _get_gaia_metadata(filepath).get("bpm")
    return float(bpm) if bpm is not None else None


class LibraryResolveRequest(BaseModel):
    references: List[Dict[str, Any]] = []


def _resolve_library_references(references: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Read the small set of GAIA rows referenced by an editor graph.

    Preview and render paths should never hydrate the complete multi-vault
    library. IDs remain authoritative; an exact path is accepted only for
    legacy direct-asset nodes that do not yet carry an ID.
    """
    import sqlite3

    started_at = perf_counter()
    requested = [ref for ref in (references or []) if isinstance(ref, dict)]

    def diagnostics(query_count: int, resolved_count: int) -> Dict[str, Any]:
        return {
            "request_count": len(requested),
            "resolved_count": resolved_count,
            "query_count": query_count,
            "duration_ms": round((perf_counter() - started_at) * 1000.0, 2),
        }
    from core import portable_paths

    numeric_ids: list[int] = []
    exact_paths: list[str] = []
    resolved_path_by_idx: dict[int, str] = {}
    gaia_requested: list[dict[str, Any]] = []
    for ref in requested:
        if _is_external_pool_item(ref) or _is_inline_pool_item(ref):
            continue
        idx = len(gaia_requested)
        gaia_requested.append(ref)
        raw_id = ref.get("id")
        try:
            if raw_id is not None and str(raw_id).strip().isdigit():
                numeric_ids.append(int(raw_id))
        except (TypeError, ValueError):
            pass
        raw_path = ref.get("absolute_path") or ref.get("filepath") or ref.get("path")
        if raw_path:
            raw_str = str(raw_path).strip()
            exact_paths.extend([raw_str, os.path.abspath(raw_str)])
            resolved_p = portable_paths.resolve_portable_path(raw_str)
            if resolved_p is not None:
                res_str = str(resolved_p)
                exact_paths.extend([res_str, os.path.abspath(res_str)])
                resolved_path_by_idx[idx] = res_str
            else:
                resolved_path_by_idx[idx] = raw_str

    if not gaia_requested:
        return {"files": [], "missing": [], "diagnostics": diagnostics(0, 0)}

    db_path = _gaia_db_path()
    if not db_path:
        return {"files": [], "missing": gaia_requested, "diagnostics": diagnostics(0, 0)}

    clauses: list[str] = []
    params: list[Any] = []
    unique_ids = list(dict.fromkeys(numeric_ids))
    unique_paths = list(dict.fromkeys(exact_paths))
    if unique_ids:
        clauses.append(f"i.id IN ({','.join('?' for _ in unique_ids)})")
        params.extend(unique_ids)
    if unique_paths:
        clauses.append(f"i.absolute_path IN ({','.join('?' for _ in unique_paths)})")
        params.extend(unique_paths)
    if not clauses:
        return {"files": [], "missing": requested, "diagnostics": diagnostics(0, 0)}

    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(f"""
            SELECT i.id, i.absolute_path, i.type, i.vault_id, i.parent_id, i.metadata_json,
                   COALESCE(s.key, m.key, mt.key) AS key,
                   COALESCE(s.bpm, m.bpm, mt.bpm) AS bpm
            FROM items i
            LEFT JOIN sample_items s ON i.id = s.id
            LEFT JOIN midi_items m ON i.id = m.id
            LEFT JOIN multitrack_items mt ON i.id = mt.id
            WHERE {' OR '.join(clauses)}
        """, params).fetchall()
    finally:
        connection.close()

    by_id: dict[str, dict[str, Any]] = {}
    by_path: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            attributes = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            attributes = {}
        analysis = attributes.get("analysis") if isinstance(attributes, dict) else {}
        analysis = analysis if isinstance(analysis, dict) else {}
        filepath = row["absolute_path"] or ""
        record = {
            "id": row["id"],
            "vault_id": row["vault_id"],
            "collection_id": row["parent_id"],
            "absolute_path": filepath,
            "name": os.path.basename(filepath),
            "type": row["type"] or "asset",
            "key": row["key"] if row["key"] is not None else analysis.get("key"),
            "bpm": row["bpm"] if row["bpm"] is not None else analysis.get("bpm"),
            "duration_seconds": analysis.get("duration_seconds"),
        }
        by_id[str(record["id"])] = record
        by_path[os.path.normcase(os.path.abspath(filepath))] = record

    ordered: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for idx, ref in enumerate(gaia_requested):
        raw_id = ref.get("id")
        cand_path = resolved_path_by_idx.get(idx)
        path_record = by_path.get(os.path.normcase(os.path.abspath(cand_path))) if cand_path else None
        id_record = by_id.get(str(raw_id)) if raw_id is not None else None
        record = id_record
        if cand_path:
            if record is None:
                record = path_record
            elif path_record is not None and os.path.basename(record["absolute_path"]).casefold() != os.path.basename(cand_path).casefold():
                # Cross-DB integer ID collision: prefer the exact path match when the ID points to a different file.
                record = path_record
        if record is None:
            missing.append(ref)
            continue
        record_key = str(record["id"])
        if record_key not in emitted:
            emitted.add(record_key)
            ordered.append(record)
    return {"files": ordered, "missing": missing, "diagnostics": diagnostics(1, len(ordered))}


@api_router.post("/library/resolve", tags=["System"])
def resolve_library_references(payload: LibraryResolveRequest):
    return _resolve_library_references(payload.references)


def _resolve_pool_asset_keys(selected_items: Optional[List[Dict[str, Any]]]) -> list[dict[str, Any]]:
    """Resolve GAIA pool keys to the current exact asset records.

    Asset Pool membership is an ordered list, not a library query. A GAIA ID
    is authoritative within the same DB; when an ID is missing or collides
    across portable vaults/machines, fall back to portable path resolution.
    """
    from core import portable_paths

    raw_items = selected_items or []
    keyed_items = [
        item for item in raw_items
        if isinstance(item, dict)
        and (
            item.get("id") is not None
            or bool(item.get("absolute_path") or item.get("filepath") or item.get("path"))
        )
        and not _is_external_pool_item(item)
        and not _is_inline_pool_item(item)
    ]
    by_id: dict[str, dict[str, Any]] = {}
    by_path: dict[str, dict[str, Any]] = {}

    if keyed_items:
        library = get_library().get("files", [])

        def visit(entries: list[dict[str, Any]]) -> None:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if entry.get("id") is not None:
                    by_id[str(entry["id"])] = entry
                entry_path = entry.get("absolute_path") or entry.get("filepath") or entry.get("path")
                if entry_path:
                    try:
                        by_path[os.path.normcase(os.path.abspath(str(entry_path)))] = entry
                    except (TypeError, ValueError):
                        pass
                contents = entry.get("contents")
                if isinstance(contents, list):
                    visit(contents)

        visit(library if isinstance(library, list) else [])

    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            missing.append("invalid reference")
            continue

        if _is_inline_pool_item(raw_item):
            seq = raw_item.get("sequence")
            if not isinstance(seq, list):
                missing.append(str(raw_item.get("name") or raw_item.get("id") or "inline sequence"))
                continue
            resolved.append({
                **raw_item,
                "id": raw_item.get("id") or f"inline:{raw_item.get('name') or 'sequence'}",
                "is_inline": True,
                "source": "inline",
                "absolute_path": "",
                "filepath": "",
                "name": raw_item.get("name") or raw_item.get("sequence_name") or "Sequence",
                "type": "sequence",
            })
            continue

        if _is_external_pool_item(raw_item):
            ext_fp = raw_item.get("absolute_path") or raw_item.get("filepath") or raw_item.get("path")
            if not ext_fp:
                missing.append(str(raw_item.get("name") or raw_item.get("id") or "external sample"))
                continue
            ext_fp_str = str(ext_fp)
            if not os.path.exists(ext_fp_str):
                alt_ext = os.path.join("assets", ext_fp_str)
                if os.path.exists(alt_ext):
                    ext_fp_str = alt_ext
                else:
                    missing.append(ext_fp_str)
                    continue
            resolved.append({
                **raw_item,
                "id": raw_item.get("id") or f"ext:{hashlib.sha256(ext_fp_str.encode('utf-8')).hexdigest()[:16]}",
                "is_external": True,
                "source": "external",
                "absolute_path": ext_fp_str,
                "filepath": ext_fp_str,
                "name": raw_item.get("name") or os.path.basename(ext_fp_str),
                "type": raw_item.get("type") or "audio",
            })
            continue

        item_id = raw_item.get("id")
        raw_path = raw_item.get("absolute_path") or raw_item.get("filepath") or raw_item.get("path")
        cand_path: str | None = None
        if raw_path:
            resolved_p = portable_paths.resolve_portable_path(str(raw_path))
            cand_path = str(resolved_p) if resolved_p is not None else str(raw_path)

        id_record = by_id.get(str(item_id)) if item_id is not None else None
        path_record = None
        if cand_path:
            try:
                path_record = by_path.get(os.path.normcase(os.path.abspath(cand_path)))
            except (TypeError, ValueError):
                path_record = None

        current = id_record
        if cand_path:
            if current is None:
                current = path_record
            elif path_record is not None:
                cur_fp = current.get("absolute_path") or current.get("filepath") or current.get("path") or ""
                if os.path.basename(str(cur_fp)).casefold() != os.path.basename(cand_path).casefold():
                    current = path_record

        if current is None:
            if item_id is not None or raw_path:
                missing.append(str(item_id if item_id is not None else raw_path))
            else:
                missing.append("missing GAIA id")
            continue

        filepath = current.get("absolute_path") or current.get("filepath") or current.get("path")
        if not filepath:
            missing.append(str(item_id if item_id is not None else raw_path))
            continue
        resolved.append({
            **raw_item,
            "id": current.get("id", item_id),
            "absolute_path": filepath,
            "filepath": filepath,
            "name": current.get("name") or current.get("filename") or raw_item.get("name"),
            "type": current.get("type") or raw_item.get("type", "asset"),
            "key": current.get("key", raw_item.get("key")),
            "bpm": current.get("bpm", raw_item.get("bpm")),
            "original_bpm": current.get("bpm", raw_item.get("original_bpm")),
            "duration_seconds": current.get("duration_seconds", raw_item.get("duration_seconds")),
            "vault_id": current.get("vault_id", raw_item.get("vault_id")),
            "collection_id": current.get("collection_id", raw_item.get("collection_id")),
            "content_index": current.get("content_index", raw_item.get("content_index")),
        })

    if missing:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=422,
            detail=f"Asset Pool reference unavailable: {', '.join(missing)}."
        )
    return resolved


def _validate_resolved_pool_items(selected_items: Optional[List[Dict[str, Any]]]) -> list[dict[str, Any]]:
    """Validate the current GAIA/external/inline snapshot already resolved by this API."""
    from fastapi import HTTPException

    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    for index, raw_item in enumerate(selected_items or []):
        if not isinstance(raw_item, dict):
            missing.append(f"item {index}")
            continue
        if _is_inline_pool_item(raw_item):
            if not isinstance(raw_item.get("sequence"), list):
                missing.append(f"item {index}")
                continue
            resolved.append({
                **raw_item,
                "id": raw_item.get("id") or f"inline:{raw_item.get('name') or index}",
                "is_inline": True,
                "source": "inline",
                "absolute_path": "",
                "filepath": "",
            })
            continue
        if _is_external_pool_item(raw_item):
            filepath = raw_item.get("absolute_path") or raw_item.get("filepath") or raw_item.get("path")
            if not filepath:
                missing.append(f"item {index}")
                continue
            resolved.append({
                **raw_item,
                "id": raw_item.get("id") or f"ext:{hashlib.sha256(str(filepath).encode('utf-8')).hexdigest()[:16]}",
                "is_external": True,
                "source": "external",
                "absolute_path": str(filepath),
                "filepath": str(filepath),
            })
            continue
        if raw_item.get("id") is None:
            missing.append(f"item {index}")
            continue
        filepath = raw_item.get("absolute_path") or raw_item.get("filepath") or raw_item.get("path")
        if not filepath:
            missing.append(str(raw_item.get("id")))
            continue
        resolved.append({**raw_item, "absolute_path": filepath, "filepath": filepath})
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Asset Pool reference unavailable: {', '.join(missing)}."
        )
    return resolved


@api_router.post("/pool/resolve", tags=["System"])
def resolve_pool(payload: PoolResolveRequest):
    started_at = perf_counter()
    metadata_queries = 0
    resolved_items = (
        _validate_resolved_pool_items(payload.selected_items)
        if payload.items_resolved
        else _resolve_pool_asset_keys(payload.selected_items)
    )
    pool_obj = ItemPoolObject(
        selected_items=resolved_items,
        seed=payload.seed,
        playback_mode=payload.playbackMode
    )
    sample = pool_obj.getNextSample()
    if (
        payload.prefer_different
        and payload.previous_sample
        and sample == payload.previous_sample
        and len(pool_obj.current_pool) > 1
    ):
        # Resolve the no-immediate-repeat rule in the same request. The client
        # previously retried up to six complete HTTP requests with new seeds.
        pool_obj.last_played_index = (pool_obj.last_played_index + 1) % len(pool_obj.current_pool)
        sample = pool_obj.current_pool[pool_obj.last_played_index]["absolute_path"]
    chosen_item = None
    if pool_obj.last_played_index >= 0 and pool_obj.last_played_index < len(pool_obj.current_pool):
        chosen_item = pool_obj.current_pool[pool_obj.last_played_index]

    bpm = (chosen_item.get("bpm") or chosen_item.get("original_bpm")) if chosen_item else None
    key = chosen_item.get("key") if chosen_item else None
    # ``items_resolved`` snapshots came from the exact GAIA query immediately
    # before pool selection. A stored null is authoritative; querying the same
    # row again cannot add information and used to add one DB round-trip/pool.
    if sample and not payload.items_resolved and (bpm is None or key is None):
        metadata_queries += 1
        gaia_metadata = _get_gaia_metadata(sample)
        if bpm is None:
            bpm = gaia_metadata.get("bpm")
        if key is None:
            key = gaia_metadata.get("key")

    if bpm is None and sample:
        from core.analyzers import BPMAnalyzer
        bpm = BPMAnalyzer.from_filename(sample)

    return {
        "sample": sample,
        "bpm": bpm,
        "key": key,
        "item": chosen_item,
        "items": pool_obj.current_pool,
        "diagnostics": {
            "item_count": len(resolved_items),
            "metadata_queries": metadata_queries,
            "duration_ms": round((perf_counter() - started_at) * 1000.0, 2),
        },
    }



@api_router.get("/library", tags=["System"])
def get_library(vault_id: Optional[int] = None):
    """
    Fetch library from Gaia API, or fallback to Gaia SQLite db if offline.
    GAIA owns analysis; SIN only returns already-indexed metadata.
    """
    import urllib.request
    import json
    import sqlite3

    files = []
    files_by_key = {}

    raw_items = []

    def _read_project_snapshot_count(abs_path: str | None) -> int:
        if not abs_path:
            return 0
        manifest_path = os.path.join(abs_path, "project.json")
        try:
            st = os.stat(manifest_path)
        except OSError:
            return 0
        cache_key = (manifest_path, st.st_mtime_ns, st.st_size)
        with _PROJECT_SNAP_COUNT_CACHE_LOCK:
            hit = _PROJECT_SNAP_COUNT_CACHE.get(cache_key)
        if hit is not None:
            return hit
        try:
            with open(manifest_path, "r", encoding="utf-8") as mf:
                doc = json.load(mf)
            snaps = doc.get("snapshots")
            if not isinstance(snaps, list):
                snaps = ((doc.get("editor_session") or {}).get("data") or {}).get("snapshots")
            count = len(snaps) if isinstance(snaps, list) else 0
        except Exception:
            count = 0
        with _PROJECT_SNAP_COUNT_CACHE_LOCK:
            if len(_PROJECT_SNAP_COUNT_CACHE) > 2048:
                _PROJECT_SNAP_COUNT_CACHE.clear()
            _PROJECT_SNAP_COUNT_CACHE[cache_key] = count
        return count

    def prepare_and_filter_library(items_list: list[dict]) -> list[dict]:
        folder_types = {"collection", "sample_pack", "multitrack", "project", "folder"}
        organizer_types = {"collection", "sample_pack", "project", "folder"}
        has_loose_non_folder = any(
            item.get("type", "audio") not in folder_types
            and item.get("parent_id") is None
            and item.get("type", "audio") != "video"
            for item in items_list
        )
        pack_roots = []
        if has_loose_non_folder:
            for item in items_list:
                item_type = item.get("type", "audio")
                if item_type == "video":
                    continue
                if item_type == "project" and item.get("project_kind") == "video":
                    continue
                abs_path = item.get("absolute_path") or ""
                if item_type in folder_types and abs_path:
                    norm_root = os.path.abspath(abs_path).replace("\\", "/").lower()
                    pack_roots.append(norm_root)

        final_files = []
        files_by_key = {}

        for item in items_list:
            item_type = item.get("type", "audio")
            if item_type == "video":
                continue
            if item_type == "project" and item.get("project_kind") == "video":
                continue
            abs_path = item.get("absolute_path") or ""
            norm_path = os.path.abspath(abs_path).replace("\\", "/").lower() if abs_path else ""

            # Filter out loose child items inside pack roots or child items with explicit parent
            if item_type not in folder_types:
                if item.get("parent_id") is not None:
                    continue
                is_inside_pack = any(
                    norm_path != pack_root and norm_path.startswith(pack_root + "/")
                    for pack_root in pack_roots
                )
                if is_inside_pack:
                    continue

            # Ensure collection / sample_pack / project / folder items have prepared contents
            if item_type in organizer_types:
                root = item.get("absolute_path") or ""
                contents = item.get("contents") or []

                prepared_contents = []
                seen_content_keys = set()
                for content in contents:
                    if not isinstance(content, dict):
                        continue
                    if content.get("type") == "video":
                        continue
                    if content.get("type") == "project" and content.get("project_kind") == "video":
                        continue
                    relative_path = content.get("relative_path") or ""
                    content_abs = content.get("absolute_path")
                    if content_abs and (os.path.isabs(content_abs) or content.get("is_external") or os.path.exists(content_abs)):
                        candidate = content_abs
                    elif relative_path:
                        candidate = os.path.abspath(os.path.join(root, relative_path))
                    else:
                        candidate = content_abs or ""

                    collection_id = item.get("id")
                    content_index = content.get("index", len(prepared_contents))
                    child_id = content.get("child_id") if content.get("child_id") is not None else content.get("id")
                    content_id = child_id if child_id is not None else (
                        f"collection:{collection_id}:{content_index}" if collection_id is not None else None
                    )

                    unique_key = str(content_id or candidate or content_index)
                    if unique_key in seen_content_keys:
                        continue
                    seen_content_keys.add(unique_key)

                    folder = content.get("folder")
                    if not folder:
                        folder = (content.get("attributes") or {}).get("folder")
                    if not folder and relative_path:
                        norm_rel = relative_path.replace("\\", "/").strip("/")
                        if "/" in norm_rel:
                            folder = os.path.dirname(norm_rel)

                    prepared_entry = {
                        "id": content_id,
                        "child_id": child_id,
                        "reference_id": content.get("reference_id"),
                        "collection_id": collection_id,
                        "content_index": content_index,
                        "filename": content.get("filename") or os.path.basename(candidate),
                        "title": content.get("title") or content.get("filename") or os.path.basename(candidate),
                        "relative_path": relative_path,
                        "absolute_path": candidate,
                        "folder": folder or None,
                        "type": content.get("type", "sample"),
                        "tags": content.get("tags", []),
                        "key": content.get("key"),
                        "bpm": content.get("bpm"),
                        "duration_seconds": content.get("duration_seconds"),
                        "is_external": bool(content.get("is_external", False)),
                        "versions": content.get("versions"),
                        "version_group": content.get("version_group"),
                        "stream_url": content.get("stream_url") or (f"/api/library/stream/{content_id}" if content_id is not None else None),
                    }
                    if content.get("type") == "project":
                        prepared_entry["project_kind"] = content.get("project_kind")
                        prepared_entry["editor_engine"] = content.get("editor_engine")
                        prepared_entry["snapshot_count"] = (
                            int(content["snapshot_count"])
                            if content.get("snapshot_count") is not None
                            else _read_project_snapshot_count(candidate)
                        )
                        if isinstance(content.get("contents"), list):
                            prepared_entry["contents"] = content["contents"]
                    prepared_contents.append(prepared_entry)
                item["contents"] = prepared_contents

            key = str(item.get("id") or item.get("absolute_path") or len(final_files))
            if key not in files_by_key:
                files_by_key[key] = item
                final_files.append(item)

        return final_files

    # Try fetching from Gaia API first. Prefer the single-shot /catalog/snapshot
    # endpoint (pre-gzipped in RAM, ~1-15ms for 10k+ items) with automatic
    # compatibility for legacy list responses.
    from core.gaia_connection import get_gaia_connection_config
    _gaia_cfg = get_gaia_connection_config()
    try:
        if _gaia_cfg.skip_default_http:
            raise ConnectionError("skip_default_http")
        import gzip as _gzip
        from concurrent.futures import ThreadPoolExecutor

        def _fetch_url_json(url: str, timeout: float = 6.0):
            try:
                r = urllib.request.Request(url, headers={'Accept': 'application/json', 'Accept-Encoding': 'gzip'})
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    if resp.status == 200:
                        raw = resp.read()
                        headers_obj = getattr(resp, "headers", None)
                        encoding = (headers_obj.get("Content-Encoding", "") if headers_obj else "").lower()
                        if "gzip" in encoding or (len(raw) >= 2 and raw[:2] == b"\x1f\x8b"):
                            raw = _gzip.decompress(raw)
                        return json.loads(raw.decode('utf-8'))
            except Exception as e:
                logger.debug(f"[API /library] Query failed for {url}: {e}")
            return None

        snap_query = f"?vault_id={vault_id}" if vault_id is not None else "?vault_preview=quick"
        snap_req = urllib.request.Request(
            f"{_gaia_cfg.gaia_url}/catalog/snapshot{snap_query}",
            headers={'Accept': 'application/json', 'Accept-Encoding': 'gzip'},
        )
        with urllib.request.urlopen(snap_req, timeout=10.0) as response:
            if response.status == 200:
                raw_body = response.read()
                resp_headers = getattr(response, "headers", None)
                resp_enc = (resp_headers.get("Content-Encoding", "") if resp_headers else "").lower()
                if "gzip" in resp_enc or (len(raw_body) >= 2 and raw_body[:2] == b"\x1f\x8b"):
                    raw_body = _gzip.decompress(raw_body)
                payload = json.loads(raw_body.decode('utf-8'))
            else:
                payload = None

        if isinstance(payload, dict) and payload.get("schema") == "gaia-catalog-v2":
            tags_map = payload.get("tags") or {}
            rows = payload.get("rows") or []
            items_by_id: dict[int, dict[str, Any]] = {}
            children_by_parent: dict[int, list[dict[str, Any]]] = {}
            roots: list[dict[str, Any]] = []

            for r in rows:
                iid = int(r[0])
                vid = int(r[1])
                pid = int(r[2]) if r[2] is not None else None
                itype = r[3] or "item"
                abs_path = r[5] or ""
                fname = os.path.basename(abs_path.rstrip("/\\"))
                title = r[4] or fname
                tag_ids = r[20] if isinstance(r[20], list) else []
                tags = [{"id": tid, "name": tags_map[str(tid)]} for tid in tag_ids if str(tid) in tags_map]
                extra = r[22] if isinstance(r[22], dict) else {}
                attrs: dict[str, Any] = {}
                if extra.get("folder"):
                    attrs["folder"] = extra["folder"]
                if extra.get("is_folder"):
                    attrs["is_folder"] = True
                if extra.get("profile_id"):
                    attrs["profile_id"] = extra["profile_id"]
                if extra.get("profile_label"):
                    attrs["profile_label"] = extra["profile_label"]
                rec = {
                    "id": iid,
                    "child_id": iid,
                    "vault_id": vid,
                    "parent_id": pid,
                    "type": itype,
                    "name": title,
                    "title": title,
                    "filename": fname,
                    "absolute_path": abs_path,
                    "relative_path": fname,
                    "folder": extra.get("folder"),
                    "key": r[12],
                    "bpm": r[11],
                    "is_loop": r[13],
                    "duration_seconds": r[14],
                    "project_kind": r[17],
                    "editor_engine": r[18],
                    "tags": tags,
                    "stems": extra.get("stems"),
                    "is_valid_length": extra.get("is_valid_length"),
                    "length_variance": extra.get("length_variance"),
                    "is_external": (r[8] == "external_reference"),
                    "attributes": attrs,
                    "stream_url": f"/api/library/stream/{iid}",
                }
                items_by_id[iid] = rec
                if pid is None:
                    roots.append(rec)
                else:
                    children_by_parent.setdefault(pid, []).append(rec)

            # Fetch project tables concurrently for ALL projects in this scope (both root and nested inside folders)
            project_ids = [
                rec["id"] for rec in items_by_id.values()
                if rec["type"] == "project" and rec.get("project_kind") != "video"
            ]
            project_tables: dict[int, list[dict]] = {}
            if project_ids:
                with ThreadPoolExecutor(max_workers=8) as executor:
                    proj_futs = {
                        pid: executor.submit(_fetch_url_json, f"{_gaia_cfg.gaia_url}/projects/{pid}/table", 6.0)
                        for pid in project_ids
                    }
                    for pid, fut in proj_futs.items():
                        res = fut.result()
                        if isinstance(res, list):
                            project_tables[pid] = res

            def _build_project_contents(proj_id: int) -> list[dict[str, Any]]:
                table_rows = project_tables.get(proj_id, [])
                p_contents: list[dict[str, Any]] = []
                seen_ids: set[int] = set()
                for row in table_rows:
                    target_item = row.get("item") or {}
                    ref = row.get("reference") or {}
                    ref_attrs = ref.get("attributes") or {}
                    target_attrs = target_item.get("attributes") or {}
                    tid = target_item.get("id")
                    if tid in seen_ids:
                        continue
                    seen_ids.add(tid)
                    tpath = target_item.get("absolute_path") or ""
                    p_contents.append({
                        "id": tid,
                        "child_id": tid,
                        "reference_id": ref.get("id"),
                        "collection_id": proj_id,
                        "filename": os.path.basename(tpath),
                        "title": target_item.get("title") or os.path.basename(tpath),
                        "absolute_path": tpath,
                        "relative_path": target_item.get("relative_path") or os.path.basename(tpath),
                        "folder": ref_attrs.get("folder") or target_attrs.get("folder") or None,
                        "type": target_item.get("type", "sample"),
                        "tags": ref.get("tags") or target_item.get("tags") or [],
                        "key": target_item.get("key"),
                        "bpm": target_item.get("bpm"),
                        "duration_seconds": target_item.get("duration_seconds"),
                        "is_external": bool(row.get("is_external", False)),
                        "versions": row.get("versions"),
                        "version_group": row.get("version_group"),
                        "stream_url": f"/api/library/stream/{tid}" if tid is not None else None,
                    })
                for ch in _gather_descendants(proj_id):
                    if ch["id"] not in seen_ids:
                        p_contents.append(ch)
                return p_contents

            def _gather_descendants(cid: int, prefix: str = "", visited: set[int] | None = None) -> list[dict[str, Any]]:
                if visited is None:
                    visited = {cid}
                out: list[dict[str, Any]] = []
                for ch in children_by_parent.get(cid, []):
                    ch_id = ch["id"]
                    ch_type = ch["type"]
                    if ch_type in {"collection", "folder", "sample_pack"} and ch_id not in visited:
                        visited.add(ch_id)
                        ch_title = ch["title"] or ch["filename"] or ""
                        next_prefix = f"{prefix}/{ch_title}".strip("/") if prefix else ch_title
                        out.extend(_gather_descendants(ch_id, next_prefix, visited))
                    elif ch_type == "project" and ch_id not in visited:
                        visited.add(ch_id)
                        if ch.get("project_kind") == "video":
                            continue
                        ch_copy = dict(ch)
                        ch_copy["collection_id"] = cid
                        ch_copy["snapshot_count"] = _read_project_snapshot_count(ch.get("absolute_path"))
                        ch_copy["contents"] = _build_project_contents(ch_id)
                        cur_folder = ch_copy.get("folder") or ""
                        if prefix:
                            ch_copy["folder"] = f"{prefix}/{cur_folder}".strip("/") if cur_folder else prefix
                        out.append(ch_copy)
                    else:
                        ch_copy = dict(ch)
                        ch_copy["collection_id"] = cid
                        cur_folder = ch_copy.get("folder") or ""
                        if prefix:
                            ch_copy["folder"] = f"{prefix}/{cur_folder}".strip("/") if cur_folder else prefix
                        out.append(ch_copy)
                return out

            for root in roots:
                rid = root["id"]
                rtype = root["type"]
                contents: list[dict[str, Any]] = []
                extra_fields: dict[str, Any] = {}
                if rtype == "project":
                    contents = _build_project_contents(rid)
                    extra_fields["snapshot_count"] = _read_project_snapshot_count(root.get("absolute_path"))
                elif rtype in {"collection", "folder"}:
                    contents = _gather_descendants(rid)

                raw_items.append({**root, **extra_fields, "contents": contents})

            files = prepare_and_filter_library(raw_items)
            logger.debug(f"[API /library] Fast catalog snapshot loaded {len(files)} root records.")
            return {"files": files}

        # Compatibility path for legacy list responses (and unit test mocks)
        if isinstance(payload, list):
            for f in payload:
                abs_path = f.get("absolute_path") or ""
                display_name = f.get("title") or f.get("name") or os.path.basename(abs_path)
                raw_items.append({
                    "id": f.get("id"),
                    "vault_id": f.get("vault_id"),
                    "parent_id": f.get("parent_id"),
                    "absolute_path": abs_path,
                    "name": display_name,
                    "tags": f.get("tags", []),
                    "type": f.get("type", "audio"),
                    "key": f.get("key"),
                    "bpm": f.get("bpm"),
                    "duration_seconds": f.get("duration_seconds"),
                    "stems": f.get("stems"),
                    "is_valid_length": f.get("is_valid_length"),
                    "length_variance": f.get("length_variance"),
                    "contents": f.get("contents", []),
                    "project_kind": f.get("project_kind"),
                    "editor_engine": f.get("editor_engine"),
                    "attributes": f.get("attributes", {}),
                })
            files = prepare_and_filter_library(raw_items)
            return {"files": files}
    except Exception as e:
        logger.warning(f"[API /library] Gaia API unreachable ({e}). Falling back to SQLite.")
        raw_items.clear()

    # Fallback to direct SQLite read
    db_path = _gaia_db_path()
    if db_path:
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            project_cols = {
                column[1] for column in cursor.execute("PRAGMA table_info(project_items)").fetchall()
            }
            has_proj_engine = {"project_kind", "editor_engine"}.issubset(project_cols)
            proj_select = ", p.project_kind, p.editor_engine" if has_proj_engine else ""
            proj_join = " LEFT JOIN project_items p ON i.id = p.id" if has_proj_engine else ""
            query = f"""
                SELECT i.id, i.absolute_path, i.type, i.parent_id,
                       i.vault_id, i.metadata_json,
                       COALESCE(s.key, m.key, mt.key) as key,
                       COALESCE(s.bpm, m.bpm, mt.bpm) as bpm,
                       mt.stems_json, mt.is_valid_length, mt.length_variance,
                       ci.title as collection_title, ci.manifest_json
                       {proj_select}
                FROM items i
                LEFT JOIN sample_items s ON i.id = s.id
                LEFT JOIN midi_items m ON i.id = m.id
                LEFT JOIN multitrack_items mt ON i.id = mt.id
                LEFT JOIN collection_items ci ON i.id = ci.id
                {proj_join}
            """
            params = []
            if vault_id is not None:
                query += " WHERE i.vault_id = ?"
                params.append(vault_id)
            else:
                vault_columns = {
                    column[1] for column in cursor.execute("PRAGMA table_info(vaults)").fetchall()
                }
                if "preview" in vault_columns:
                    query += " WHERE i.vault_id IN (SELECT id FROM vaults WHERE preview = 'quick')"
            cursor.execute(query, params)
            rows = cursor.fetchall()
            row_ids = [row["id"] for row in rows]
            tags_by_item: dict[int, list[dict[str, Any]]] = {}
            if row_ids:
                if vault_id is not None and len(row_ids) <= 900:
                    tag_placeholders = ",".join("?" for _ in row_ids)
                    cursor.execute(f"""
                        SELECT it.item_id, t.id, t.name
                        FROM item_tags it
                        JOIN tags t ON t.id = it.tag_id
                        WHERE it.item_id IN ({tag_placeholders})
                    """, row_ids)
                else:
                    cursor.execute("""
                        SELECT it.item_id, t.id, t.name
                        FROM item_tags it
                        JOIN tags t ON t.id = it.tag_id
                    """)
                for tag_row in cursor.fetchall():
                    tags_by_item.setdefault(tag_row["item_id"], []).append({
                        "id": tag_row["id"],
                        "name": tag_row["name"],
                    })

            # For project items, query item_references
            project_ids = [row["id"] for row in rows if row["type"] == "project"]
            refs_by_project: dict[int, list[dict[str, Any]]] = {}
            if project_ids:
                placeholders = ",".join("?" for _ in project_ids)
                ref_rows = cursor.execute(f"""
                    SELECT r.id as ref_id, r.context_id, r.to_item_id, r.metadata_json as ref_metadata_json,
                           i.id as item_id, i.absolute_path, i.type, i.vault_id, i.metadata_json as item_metadata_json,
                           COALESCE(s.key, m.key, mt.key) as key,
                           COALESCE(s.bpm, m.bpm, mt.bpm) as bpm
                    FROM item_references r
                    JOIN items i ON r.to_item_id = i.id
                    LEFT JOIN sample_items s ON i.id = s.id
                    LEFT JOIN midi_items m ON i.id = m.id
                    LEFT JOIN multitrack_items mt ON i.id = mt.id
                    WHERE r.context_id IN ({placeholders})
                """, project_ids).fetchall()
                for rr in ref_rows:
                    pid = rr["context_id"]
                    try:
                        ref_attrs = json.loads(rr["ref_metadata_json"] or "{}")
                    except Exception:
                        ref_attrs = {}
                    try:
                        item_attrs = json.loads(rr["item_metadata_json"] or "{}")
                    except Exception:
                        item_attrs = {}
                    tpath = rr["absolute_path"] or ""
                    tid = rr["item_id"]
                    refs_by_project.setdefault(pid, []).append({
                        "id": tid,
                        "child_id": tid,
                        "reference_id": rr["ref_id"],
                        "collection_id": pid,
                        "filename": os.path.basename(tpath),
                        "title": item_attrs.get("title") or os.path.basename(tpath),
                        "absolute_path": tpath,
                        "relative_path": os.path.basename(tpath),
                        "folder": ref_attrs.get("folder") or item_attrs.get("folder") or None,
                        "type": rr["type"] or "sample",
                        "tags": [t["name"] for t in tags_by_item.get(tid, [])],
                        "key": rr["key"],
                        "bpm": rr["bpm"],
                        "stream_url": f"/api/library/stream/{tid}",
                    })

            # For collection items, query child items from items table if manifest_json is empty
            collection_ids = [row["id"] for row in rows if row["type"] in {"collection", "folder", "sample_pack"}]
            collection_id_set = set(collection_ids)
            children_by_parent: dict[int, list[dict[str, Any]]] = {}
            if collection_ids:
                placeholders = ",".join("?" for _ in collection_ids)
                proj_cols = ", pi.project_kind, pi.editor_engine" if has_proj_engine else ""
                proj_join = "LEFT JOIN project_items pi ON i.id = pi.id" if has_proj_engine else ""
                child_rows = cursor.execute(f"""
                    SELECT i.id, i.parent_id, i.absolute_path, i.type, i.metadata_json,
                           ci.title as collection_title,
                           COALESCE(s.key, m.key, mt.key) as key,
                           COALESCE(s.bpm, m.bpm, mt.bpm) as bpm
                           {proj_cols}
                    FROM items i
                    LEFT JOIN sample_items s ON i.id = s.id
                    LEFT JOIN midi_items m ON i.id = m.id
                    LEFT JOIN multitrack_items mt ON i.id = mt.id
                    LEFT JOIN collection_items ci ON i.id = ci.id
                    {proj_join}
                    WHERE i.parent_id IN ({placeholders})
                """, collection_ids).fetchall()
                for cr in child_rows:
                    cid = cr["parent_id"]
                    try:
                        c_attrs = json.loads(cr["metadata_json"] or "{}")
                    except Exception:
                        c_attrs = {}
                    cpath = cr["absolute_path"] or ""
                    c_type = cr["type"] or "sample"
                    child_entry: dict[str, Any] = {
                        "id": cr["id"],
                        "child_id": cr["id"],
                        "collection_id": cid,
                        "filename": os.path.basename(cpath),
                        "title": cr["collection_title"] or c_attrs.get("title") or os.path.basename(cpath),
                        "absolute_path": cpath,
                        "relative_path": os.path.basename(cpath),
                        "folder": c_attrs.get("folder") or None,
                        "type": c_type,
                        "tags": [t["name"] for t in tags_by_item.get(cr["id"], [])],
                        "key": cr["key"],
                        "bpm": cr["bpm"],
                        "stream_url": f"/api/library/stream/{cr['id']}",
                    }
                    if c_type == "project":
                        child_entry["project_kind"] = cr["project_kind"] if has_proj_engine else None
                        child_entry["editor_engine"] = cr["editor_engine"] if has_proj_engine else None
                        child_entry["snapshot_count"] = _read_project_snapshot_count(cpath)
                        child_entry["contents"] = refs_by_project.get(cr["id"], [])
                    children_by_parent.setdefault(cid, []).append(child_entry)

            def _gather_sql_descendants(cid: int, prefix: str = "", visited: set[int] | None = None) -> list[dict[str, Any]]:
                if visited is None:
                    visited = {cid}
                res = []
                for ch in children_by_parent.get(cid, []):
                    ch_id = ch["id"]
                    ch_type = ch.get("type")
                    ch_title = ch.get("title") or ch.get("filename") or ""
                    if ch_type in {"collection", "folder", "sample_pack"} and ch_id not in visited:
                        visited.add(ch_id)
                        next_prefix = f"{prefix}/{ch_title}".strip("/") if prefix else ch_title
                        res.extend(_gather_sql_descendants(ch_id, next_prefix, visited))
                    else:
                        ch_copy = dict(ch)
                        cur_folder = ch_copy.get("folder") or ""
                        if prefix:
                            ch_copy["folder"] = f"{prefix}/{cur_folder}".strip("/") if cur_folder else prefix
                        res.append(ch_copy)
                return res

            children_by_collection = {
                cid: _gather_sql_descendants(cid)
                for cid in collection_ids
            }

            for row in rows:
                item_id = row["id"]
                if row["parent_id"] is not None and (row["parent_id"] in collection_id_set or row["type"] in {"project", "multitrack"}):
                    continue
                tags = tags_by_item.get(item_id, [])

                abs_path = row["absolute_path"] or ""
                key = row["key"]
                bpm = row["bpm"]

                stems_list = None
                if row["stems_json"]:
                    try:
                        stems_list = json.loads(row["stems_json"])
                    except Exception:
                        stems_list = []

                contents = []
                if row["manifest_json"]:
                    try:
                        contents = json.loads(row["manifest_json"])
                    except Exception:
                        contents = []

                if row["type"] == "project" and item_id in refs_by_project:
                    seen_tids = {r["id"] for r in refs_by_project[item_id]}
                    contents = refs_by_project[item_id] + [c for c in contents if (c.get("child_id") or c.get("id")) not in seen_tids]
                elif row["type"] in {"collection", "folder", "sample_pack"} and not contents and item_id in children_by_collection:
                    contents = children_by_collection[item_id]

                metadata_json = row["metadata_json"]
                attributes = {}
                if metadata_json:
                    try:
                        attributes = json.loads(metadata_json)
                    except Exception:
                        attributes = {}
                display_name = row["collection_title"] or attributes.get("title") or attributes.get("name") or os.path.basename(abs_path)

                raw_items.append({
                    "id": item_id,
                    "vault_id": row["vault_id"],
                    "parent_id": row["parent_id"],
                    "absolute_path": abs_path,
                    "name": display_name,
                    "tags": tags,
                    "type": row["type"],
                    "key": key,
                    "bpm": bpm,
                    "stems": stems_list,
                    "is_valid_length": bool(row["is_valid_length"]) if row["is_valid_length"] is not None else None,
                    "length_variance": row["length_variance"],
                    "contents": contents,
                    "project_kind": row["project_kind"] if has_proj_engine else None,
                    "editor_engine": row["editor_engine"] if has_proj_engine else None,
                    "snapshot_count": _read_project_snapshot_count(abs_path) if row["type"] == "project" else None,
                    "attributes": attributes,
                })
            conn.close()
            files = prepare_and_filter_library(raw_items)
            logger.debug(f"[API /library] Fetched {len(files)} files from Gaia SQLite DB.")
        except Exception as e:
            logger.error(f"[API /library] Failed to read Gaia DB: {e}")
    else:
        logger.warning(f"[API /library] Gaia DB not found at {db_path}.")

    return {"files": files}


def _get_gaia_vaults():
    """Use GAIA directly when its companion server is not running."""
    from gaia import database, vaults
    db = database.SessionLocal()
    try:
        return [vault for vault in vaults.get_vaults(db) if vault.preview == "quick"]
    finally:
        db.close()


@api_router.get("/vaults", tags=["System"])
def get_vaults():
    import json
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8001/vaults/?preview=quick", timeout=5.0) as response:
            if response.status == 200:
                return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        logger.info("[API /vaults] Gaia API unavailable (%s); using local vault store.", exc)

    return _get_gaia_vaults()


class MidiParseRequest(BaseModel):
    filepath: Optional[str] = None
    file_id: Optional[int] = None


class SequenceSaveRequest(BaseModel):
    name: str
    format: str = "sin-sequence"
    version: int = 1
    channels: List[Dict[str, List[Union[int, float, bool]]]]


class SequenceParseRequest(BaseModel):
    filepath: Optional[str] = None
    file_id: Optional[int] = None


def _library_path(filepath: Optional[str], file_id: Optional[int]) -> Optional[str]:
    if filepath:
        return filepath
    if not file_id:
        return None
    import sqlite3
    resolved_db = _gaia_db_path()
    if resolved_db is None:
        return None
    conn = sqlite3.connect(str(resolved_db))
    try:
        row = conn.execute("SELECT absolute_path FROM items WHERE id = ?", (file_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@api_router.post("/sequence/save", tags=["System"])
def save_sequence_endpoint(payload: SequenceSaveRequest):
    """Delegate sequence persistence to GAIA, the sole library manager."""
    import urllib.error
    import urllib.request
    from fastapi import HTTPException

    request = urllib.request.Request(
        "http://127.0.0.1:8001/items/save-sequence",
        data=json.dumps(payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except json.JSONDecodeError:
            pass
        raise HTTPException(status_code=exc.code, detail=detail) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="GAIA library manager is unavailable") from exc


@api_router.post("/sequence/parse", tags=["System"])
def parse_sequence_endpoint(payload: SequenceParseRequest):
    if payload.filepath:
        path = _resolve_contained_path(
            payload.filepath,
            allowed_roots=_get_static_asset_roots(),
            relative_bases=[Path.cwd(), Path.cwd() / "assets", PROJECT_ROOT / "assets", SAVES_DIR],
            allow_gaia_db_assets=True,
            allowed_exts=_SEQUENCE_SERVABLE_EXTS,
            require_file=True,
            not_found_detail=f"File not found: {payload.filepath}",
            forbidden_detail="Access denied: sequence file path is outside allowed asset roots.",
        )
    else:
        actual_path = _library_path(None, payload.file_id)
        if not actual_path:
            raise HTTPException(status_code=400, detail="Must provide filepath or file_id")
        path = Path(actual_path)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {actual_path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Sequence file is not valid JSON") from exc
    if document.get("format") != "sin-sequence" or document.get("version") != 1:
        raise HTTPException(status_code=400, detail="Unsupported sequence format or version")
    channels = document.get("channels")
    required = ("on", "probability", "offset", "velocity", "subdivisions")
    if not isinstance(channels, list) or not channels:
        raise HTTPException(status_code=400, detail="Sequence file has no channels")
    for channel in channels:
        lengths = [len(channel.get(key, [])) for key in required if isinstance(channel.get(key), list)]
        if len(lengths) != len(required) or not lengths or len(set(lengths)) != 1 or lengths[0] == 0:
            raise HTTPException(status_code=400, detail="Sequence channel parameter arrays are incomplete")
        if lengths[0] > 256:
            raise HTTPException(status_code=400, detail="Sequences may contain at most 256 steps")
        if any(
            not isinstance(value, (int, float, bool))
            for key in required
            for value in channel[key]
        ):
            raise HTTPException(status_code=400, detail="Sequence parameter arrays must be numeric")
    return document

@api_router.post("/midi/parse", tags=["System"])
def parse_midi_endpoint(payload: MidiParseRequest):
    from gaia import midi_parser
    if payload.filepath:
        actual_path = str(
            _resolve_contained_path(
                payload.filepath,
                allowed_roots=_get_static_asset_roots(),
                relative_bases=[Path.cwd(), Path.cwd() / "assets", PROJECT_ROOT / "assets"],
                allow_gaia_db_assets=True,
                allowed_exts=_MIDI_SERVABLE_EXTS,
                require_file=True,
                not_found_detail=f"File not found: {payload.filepath}",
                forbidden_detail="Access denied: MIDI file path is outside allowed asset roots.",
            )
        )
    else:
        actual_path = _library_path(None, payload.file_id)
        if not actual_path:
            raise HTTPException(status_code=400, detail="Must provide filepath or file_id")
        if not os.path.isfile(actual_path):
            raise HTTPException(status_code=404, detail=f"File not found: {actual_path}")

    res = midi_parser.parse_midi_file(actual_path)
    return res



class LibraryMetadataProposalRequest(BaseModel):
    """A SIN-side request to stage, never apply, GAIA metadata."""

    filepath: str
    file_id: Optional[Union[str, int]] = None
    field: Literal["key", "bpm"]
    value: Any
    previous_value: Any = None
    source_node_id: Optional[int] = None


@api_router.post("/library/metadata-proposals", tags=["System"])
def submit_library_metadata_proposal(req: LibraryMetadataProposalRequest):
    """Delegate a staged SIN edit to GAIA without changing an asset in SIN."""
    import urllib.error
    import urllib.request
    from fastapi import HTTPException

    payload = {
        "asset_ref": str(req.file_id) if req.file_id is not None else None,
        "absolute_path": req.filepath,
        "field": req.field,
        "proposed_value": req.value,
        "previous_value": req.previous_value,
        "source_node_id": req.source_node_id,
    }
    request = urllib.request.Request(
        "http://127.0.0.1:8001/sin-proposals/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except json.JSONDecodeError:
            pass
        raise HTTPException(status_code=exc.code, detail=detail) from exc
    except OSError:
        # The companion server may be offline while its local GAIA database is
        # still available. Calling its proposal service keeps ownership in
        # GAIA; SIN itself never updates an asset row.
        from gaia import database, schemas as gaia_schemas
        from gaia.routers import sin_proposals

        db = database.SessionLocal()
        try:
            return sin_proposals.create_metadata_proposal(
                gaia_schemas.SinMetadataProposalCreate(**payload),
                db,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("[API /library/metadata-proposals] GAIA proposal service unavailable: %s", exc)
            raise HTTPException(status_code=503, detail="GAIA proposal queue is unavailable") from exc
        finally:
            db.close()


class LibraryBpmUpdateRequest(BaseModel):
    filepath: Optional[str] = None
    file_id: Optional[Union[str, int]] = None
    bpm: float

@api_router.patch("/library/bpm", tags=["System"])
def update_library_bpm(req: LibraryBpmUpdateRequest):
    # Kept as a compatibility route for already-open SIN windows. It now
    # stages the requested BPM instead of applying a GAIA library mutation.
    return submit_library_metadata_proposal(
        LibraryMetadataProposalRequest(
            filepath=req.filepath or "",
            file_id=req.file_id,
            field="bpm",
            value=req.bpm,
        )
    )

@api_router.get("/library/stream/{file_id}")
def stream_library_file(file_id: str):
    from fastapi.responses import FileResponse
    from fastapi import HTTPException
    import sqlite3
    import json
    
    db_path = _gaia_db_path()
    if not db_path:
        raise HTTPException(status_code=404, detail="Gaia DB not found")
        
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    if file_id.startswith("collection:"):
        try:
            _, collection_id, content_index = file_id.split(":", 2)
            collection_id, content_index = int(collection_id), int(content_index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid collection content reference") from exc
        cursor.execute("""
            SELECT i.absolute_path, ci.manifest_json
            FROM items i JOIN collection_items ci ON i.id = ci.id
            WHERE i.id = ?
        """, (collection_id,))
        collection = cursor.fetchone()
        conn.close()
        if not collection:
            raise HTTPException(status_code=404, detail="Collection not found")
        try:
            contents = json.loads(collection["manifest_json"] or "[]")
            content = next(entry for entry in contents if entry.get("index") == content_index)
        except (ValueError, StopIteration, TypeError) as exc:
            raise HTTPException(status_code=404, detail="Collection content not found") from exc
        root_path = Path(collection["absolute_path"]).resolve(strict=False)
        rel_path = content.get("relative_path") or ""
        content_path = (root_path / rel_path).resolve(strict=False)
        if not content_path.is_file():
            stripped_rel = re.sub(r'^extracted/[^/]+/', '', rel_path)
            alt_path = (root_path / stripped_rel).resolve(strict=False)
            if alt_path.is_file():
                content_path = alt_path

        if not _is_within_root(root_path, content_path) or not content_path.is_file():
            raise HTTPException(status_code=404, detail="Collection content is missing on disk")
        return FileResponse(path=str(content_path), media_type=content.get("mime_type") or "application/octet-stream")

    try:
        item_id = int(file_id)
    except ValueError as exc:
        conn.close()
        raise HTTPException(status_code=400, detail="Invalid library item reference") from exc
    cursor.execute("""
        SELECT i.absolute_path, i.type, mt.stems_json 
        FROM items i 
        LEFT JOIN multitrack_items mt ON i.id = mt.id 
        WHERE i.id = ?
    """, (item_id,))
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        raise HTTPException(status_code=404, detail="File not found in DB")
        
    abs_path = row["absolute_path"]
    if row["type"] in {"multitrack", "zoom_h4"} or os.path.isdir(abs_path):
        if row["stems_json"]:
            try:
                stems = json.loads(row["stems_json"])
                if stems and stems[0].get("absolute_path") and os.path.exists(stems[0]["absolute_path"]):
                    return FileResponse(path=stems[0]["absolute_path"], media_type="audio/wav")
            except Exception:
                pass
        # Fallback to search inside directory
        if os.path.isdir(abs_path):
            for root, _, files in os.walk(abs_path):
                for f in files:
                    if f.lower().endswith(('.wav', '.mp3', '.flac', '.ogg')):
                        return FileResponse(path=os.path.join(root, f))
        raise HTTPException(status_code=404, detail="No audio stem found in multitrack directory")
        
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="File missing on disk")
        
    return FileResponse(path=abs_path)

def _resolve_audio_filepath(filepath: str) -> str:
    if not filepath:
        raise HTTPException(status_code=400, detail="Missing filepath parameter")
    cwd = Path.cwd().resolve(strict=False)
    rel_bases = [cwd, cwd / "assets", PROJECT_ROOT / "assets"]
    try:
        from gaia import paths as gaia_paths
        rel_bases.append(gaia_paths.asset_store())
    except Exception:
        pass
    resolved = _resolve_contained_path(
        filepath,
        allowed_roots=_get_static_asset_roots(),
        relative_bases=rel_bases,
        allow_gaia_db_assets=True,
        allowed_exts=_AUDIO_SERVABLE_EXTS,
        require_file=True,
        not_found_detail=f"Audio file not found: {filepath}",
        forbidden_detail="Access denied: audio file path is outside allowed asset roots.",
    )
    return str(resolved)


@api_router.get("/audio/file", tags=["Audio"])
def get_audio_file(filepath: str):
    from fastapi import HTTPException, Response
    from fastapi.responses import FileResponse
    from core import virtual_cut
    actual_path = _resolve_audio_filepath(filepath)
    if virtual_cut.is_virtual_cut_path(actual_path):
        try:
            wav_bytes, _ = virtual_cut.render_cut_wav_bytes(actual_path)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not render virtual cut: {exc}") from exc
        return Response(content=wav_bytes, media_type="audio/wav", headers={"Cache-Control": "no-cache"})
    return FileResponse(path=actual_path)


@api_router.get("/audio/metadata", tags=["Audio"])
def get_audio_metadata(filepath: str):
    """Return read-only timing metadata used by arrangement visualizations."""
    from fastapi import HTTPException
    from core import virtual_cut
    actual_path = _resolve_audio_filepath(filepath)
    if virtual_cut.is_virtual_cut_path(actual_path):
        try:
            return virtual_cut.cut_metadata(actual_path)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not read virtual cut metadata: {exc}") from exc
    try:
        info = sf.info(actual_path)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not read audio metadata: {exc}") from exc
    return {
        "duration_seconds": float(info.duration),
        "sample_rate": int(info.samplerate),
        "frames": int(info.frames),
    }


@api_router.get("/audio/peaks", tags=["Audio"])
def get_audio_peaks(
    filepath: str,
    columns: int = 1024,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
):
    """Return lightweight interleaved [min, max] waveform peaks for any audio file (including 1h+ MP3s)
    without forcing the browser to download or decode 90+ MB into WebAudio RAM."""
    from fastapi import HTTPException
    from core import virtual_cut
    from core.processors.tile_cache import GLOBAL_PEAK_PYRAMID_CACHE

    actual_path = _resolve_audio_filepath(filepath)
    cols = max(32, min(2048, int(columns or 1024)))
    if virtual_cut.is_virtual_cut_path(actual_path):
        try:
            peaks, file_dur = virtual_cut.cut_peaks(
                actual_path,
                columns=cols,
                start_sec=max(0.0, float(start_sec or 0.0)),
                end_sec=max(0.0, float(end_sec or 0.0)),
            )
            return {
                "peaks": peaks,
                "duration_seconds": float(file_dur),
                "columns": len(peaks) // 2,
                "start_sec": max(0.0, float(start_sec or 0.0)),
                "end_sec": float(end_sec) if float(end_sec or 0.0) > float(start_sec or 0.0) else float(file_dur),
            }
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not extract virtual cut peaks: {exc}") from exc
    try:
        res = GLOBAL_PEAK_PYRAMID_CACHE.scan_quick_overview(
            actual_path,
            start_sec=max(0.0, float(start_sec or 0.0)),
            end_sec=max(0.0, float(end_sec or 0.0)),
            columns=cols,
        )
        if res is None:
            raise HTTPException(status_code=422, detail="Could not scan audio peaks")
        peaks, file_dur = res
        return {
            "peaks": peaks,
            "duration_seconds": float(file_dur),
            "columns": len(peaks) // 2,
            "start_sec": max(0.0, float(start_sec or 0.0)),
            "end_sec": float(end_sec) if float(end_sec or 0.0) > float(start_sec or 0.0) else float(file_dur),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not extract audio peaks: {exc}") from exc


_EXTERNAL_AUDIO_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".aif", ".aiff", ".m4a", ".gcut"})
_EXTERNAL_SEQUENCE_EXTS = frozenset({".mid", ".midi", ".seq"})
_EXTERNAL_ALLOWED_EXTS = _EXTERNAL_AUDIO_EXTS | _EXTERNAL_SEQUENCE_EXTS


def _sanitize_external_filename(filename: str) -> str:
    base = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base)
    return base or "external_sample.wav"


def _build_external_asset_response(dest_path: Path, display_name: str, ext_id: str) -> Dict[str, Any]:
    ext = dest_path.suffix.lower()
    abs_str = str(dest_path.resolve())
    if ext in _EXTERNAL_SEQUENCE_EXTS:
        item_type = "sequence" if ext == ".seq" else "midi"
        bpm = None
        if ext in (".mid", ".midi"):
            try:
                from gaia import midi_parser
                parsed = midi_parser.parse_midi_file(abs_str)
                bpm = parsed.get("bpm") if isinstance(parsed, dict) else None
            except Exception:
                bpm = None
        return {
            "id": ext_id,
            "is_external": True,
            "source": "external",
            "filepath": abs_str,
            "absolute_path": abs_str,
            "name": display_name,
            "type": item_type,
            "itemType": item_type,
            "bpm": bpm,
            "key": None,
            "duration_seconds": None,
        }

    duration_seconds: Optional[float] = None
    sample_rate: Optional[int] = None
    try:
        info = sf.info(abs_str)
        duration_seconds = float(info.duration)
        sample_rate = int(info.samplerate)
    except Exception:
        pass

    from core.analyzers import BPMAnalyzer
    bpm = BPMAnalyzer.from_filename(display_name)
    is_short_one_shot = duration_seconds is not None and duration_seconds < 2.0 and bpm is None
    item_type = "one_shot" if is_short_one_shot else "audio"

    return {
        "id": ext_id,
        "is_external": True,
        "source": "external",
        "filepath": abs_str,
        "absolute_path": abs_str,
        "name": display_name,
        "type": "audio",
        "itemType": item_type,
        "bpm": bpm,
        "key": None,
        "duration_seconds": duration_seconds,
        "sample_rate": sample_rate,
    }


@api_router.post("/external/stage", tags=["Audio"])
async def stage_external_file(filename: str, request: Request):
    """Stage a browser-dropped OS file into `.runtime/external_samples/<hash16>/<filename>` without touching GAIA."""
    from fastapi import HTTPException

    safe_name = _sanitize_external_filename(filename)
    ext = Path(safe_name).suffix.lower()
    if ext not in _EXTERNAL_ALLOWED_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported external file extension '{ext or '(none)'}'. Supported: {', '.join(sorted(_EXTERNAL_ALLOWED_EXTS))}",
        )

    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Dropped file is empty.")

    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
    dest_dir = EXTERNAL_SAMPLES_DIR / digest
    dest_path = dest_dir / safe_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    if not dest_path.is_file() or dest_path.stat().st_size != len(raw_bytes):
        dest_path.write_bytes(raw_bytes)

    return _build_external_asset_response(dest_path, safe_name, f"ext:{digest}")


class ExternalInspectRequest(BaseModel):
    filepath: str


@api_router.post("/external/inspect", tags=["Audio"])
def inspect_external_file(payload: ExternalInspectRequest):
    """Inspect a local OS file path directly (for desktop shells exposing `file.path`) without copying or writing to GAIA."""
    raw_fp = str(payload.filepath or "").strip()
    if not raw_fp:
        raise HTTPException(status_code=400, detail="Missing filepath")
    if "\x00" in raw_fp:
        raise HTTPException(status_code=400, detail="Invalid filepath")
    target = Path(raw_fp).resolve(strict=False)
    ext = target.suffix.lower()
    if ext not in _EXTERNAL_ALLOWED_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported external file extension '{ext or '(none)'}'.",
        )
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Local file not found: {raw_fp}")
    abs_norm = str(target)
    digest = hashlib.sha256(abs_norm.lower().encode("utf-8")).hexdigest()[:16]
    return _build_external_asset_response(target, target.name, f"ext:path:{digest}")

class PreampAnalyzeRequest(BaseModel):
    filepath: Optional[str] = None
    model: Optional[Dict[str, Any]] = None
    params: Dict[str, Any] = {}
    num_points: int = 128


@api_router.get("/dsp/runtime", tags=["DSP Processors"])
def get_dsp_runtime_status(refresh: bool = False):
    """Cross-OS runtime capabilities, `.env` resolved paths, and global tool discovery."""
    from core.processors.runtime_env import detect_runtime_capabilities

    cfg = get_env_config()
    caps = detect_runtime_capabilities(cfg=cfg, refresh=refresh)
    return {
        "env": cfg.to_public_dict(),
        "runtime": caps.to_dict(),
    }


@api_router.get("/dsp/models", tags=["DSP Processors"])
def list_dsp_models(node_type: Optional[str] = None):
    """List manifest models with local `.gaia/models/` + global HF/Torch cache resolution."""
    from core.processors.model_manager import GLOBAL_MODEL_MANAGER

    cfg = get_env_config()
    return {
        "models_dir": str(cfg.models_dir),
        "models": GLOBAL_MODEL_MANAGER.list_models_status(node_type=node_type),
    }


@api_router.post("/dsp/models/{model_id}/download", tags=["DSP Processors"])
def start_dsp_model_download(model_id: str):
    """Explicitly trigger lazy download of a model into `.gaia/models/<model_id>/`."""
    from fastapi import HTTPException
    from core.processors.model_manager import GLOBAL_MODEL_MANAGER

    if GLOBAL_MODEL_MANAGER.get_spec(model_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown model '{model_id}'")

    def _push_dl(dl_state: Dict[str, Any]) -> None:
        sin_realtime_host._broadcast_async_event({"type": "model_download", **dl_state})

    return GLOBAL_MODEL_MANAGER.start_download_async(model_id, on_progress=_push_dl)


@api_router.delete("/dsp/models/{model_id}/download", tags=["DSP Processors"])
def cancel_dsp_model_download(model_id: str):
    """Cancel an active lazy model download and clean up `.part` files."""
    from core.processors.model_manager import GLOBAL_MODEL_MANAGER

    return GLOBAL_MODEL_MANAGER.cancel_download(model_id)


@api_router.get("/dsp/preamp-profiles", tags=["DSP Processors"])
def list_dsp_preamp_profiles():
    """Read-only list of built-in + GAIA custom preamp profiles from `.gaia/profiles/preamp_profiles/`."""
    from core.processors.preamp_profiles import list_preamp_profiles, preamp_profiles_directory

    return {
        "profiles_dir": str(preamp_profiles_directory()),
        "profiles": [p.to_public_dict() for p in list_preamp_profiles()],
    }


@api_router.get("/dsp/irs", tags=["DSP Processors"])
def list_dsp_irs():
    """Strictly read-only inventory of GAIA default & user Impulse Responses."""
    from core.ir_library import list_ir_library

    return list_ir_library()


@api_router.get("/dsp/irs/preview", tags=["DSP Processors"])
def preview_dsp_ir(ir_id: str, columns: int = 128, spec_bins: int = 64):
    """Strictly read-only waveform envelope & log-spectrum preview for a GAIA/user IR."""
    from fastapi import HTTPException
    from core.ir_library import compute_ir_preview

    preview = compute_ir_preview(ir_id, columns=columns, spec_bins=spec_bins)
    if preview is None:
        raise HTTPException(status_code=404, detail=f"Impulse response not found: {ir_id}")
    return preview


@api_router.post("/dsp/preamp-denoise/analyze", tags=["DSP Processors"])
def analyze_preamp_denoise_preview(payload: PreampAnalyzeRequest):
    """Compute 128-point log-frequency input/noise/output PSD curves and suggested quietest window."""
    from fastapi import HTTPException
    from core.processors.preamp_denoise import compute_preview_curves

    audio: Optional[np.ndarray] = None
    sr = 48000
    if payload.filepath:
        resolved = _resolve_audio_filepath(payload.filepath)
        data, sr_read = sf.read(resolved, dtype="float32", always_2d=True)
        audio = data.T
        sr = int(sr_read)
    elif payload.model:
        try:
            node_model = AudioNodeModel(**payload.model)
            sys_obj = System(bpm=float(node_model.bpm or 120.0), sample_rate=sr, render_mode="preview")
            obj = build_node_object(node_model)
            audio = obj.render(sys_obj)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not analyze upstream audio: {exc}") from exc
    else:
        raise HTTPException(status_code=400, detail="Provide either 'filepath' or upstream 'model'.")

    if audio is None or audio.size == 0:
        raise HTTPException(status_code=422, detail="Upstream audio buffer is empty.")
    # Cap preview PSD analysis to first 30s for instant Inspector responsiveness
    max_frames = sr * 30
    if audio.shape[-1] > max_frames:
        audio = audio[..., :max_frames]
    return compute_preview_curves(audio, sr, payload.params, num_points=payload.num_points)


@api_router.post("/export/preflight", tags=["System"])
def export_preflight(payload: AudioNodeModel):
    """Hybrid export preflight: flags bypassed, stale manual, or model-missing processor nodes."""
    from core.processor_nodes import inspect_export_preflight

    return inspect_export_preflight(payload)


app.include_router(api_router)

# Mount assets directory for audio previews
if os.path.exists("assets"):
    app.mount("/assets", StaticFiles(directory="assets"), name="assets")

# Render/export folders are created lazily by their endpoints. Avoid creating
# workspace artifacts merely by importing the API (including during tests).
app.mount("/export", StaticFiles(directory="export", check_dir=False), name="export")
app.mount("/exports", StaticFiles(directory="exports", check_dir=False), name="exports")

# Mount temp_renders directory for temporary rendered audio
app.mount(
    "/temp_renders",
    StaticFiles(directory="temp_renders", check_dir=False),
    name="temp_renders",
)

# SIN is built into static/ and served with the API on the same port.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True, check_dir=False), name="sin")

if __name__ == "__main__":
    import uvicorn
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    logging.getLogger("numba").setLevel(logging.WARNING)
    logger.info("Starting uvicorn server directly from api.py with DEBUG logging...")
    uvicorn.run("api:app", host="127.0.0.1", port=8000, reload=True, log_level="debug")
