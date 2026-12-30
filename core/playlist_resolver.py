"""Single-boundary resolver for GAIA playlist-backed asset pools (pure stdlib).

Follows SIN's single-backend contract:
- Prefers the running GAIA HTTP API (`GAIA_URL`, `X-Gaia-Actor`).
- Falls back to read-only SQLite (`?mode=ro`) when the API is unreachable, honoring
  `GAIA_DATABASE_URL` and `GAIA_TESTING=1` isolation.
- Never falls back to SQLite when a live GAIA API explicitly returns 404.
- Never silently returns an empty pool or stale cached `selected_items`.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

from core.gaia_connection import (
    get_gaia_connection_config,
    resolve_gaia_db_path,
    resolve_sqlite_fallback_path,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_POOL_NODE_TYPES = frozenset({"asset_filter", "asset_pool", "item_pool", "audio/assetfilter"})


class PlaylistResolutionError(RuntimeError):
    """Structured error raised when a playlist-backed asset pool cannot be resolved."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str = "",
        playlist_id: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.playlist_id = playlist_id


def validate_playlist_source_errors(source: Any, node_label: str = "pool") -> List[str]:
    """Return validation error strings for a pool `source` field (empty list if valid or None)."""
    if source is None:
        return []
    if not isinstance(source, dict):
        return [f"Node '{node_label}': pool 'source' must be an object."]
    errors: List[str] = []
    if source.get("type") != "playlist":
        errors.append(
            f"Node '{node_label}': pool source.type must be 'playlist' (got {source.get('type')!r})."
        )
    pl_id = source.get("id")
    if isinstance(pl_id, bool) or not isinstance(pl_id, int) or pl_id <= 0:
        errors.append(
            f"Node '{node_label}': pool source.id must be a positive integer (got {pl_id!r})."
        )
    name = source.get("name")
    if name is not None and not isinstance(name, str):
        errors.append(f"Node '{node_label}': pool source.name must be a string.")
    return errors


def validate_playlist_source(source: Any, node_label: str = "pool") -> Optional[Dict[str, Any]]:
    """Validate a pool `source` dict or raise PlaylistResolutionError."""
    if source is None:
        return None
    errors = validate_playlist_source_errors(source, node_label=node_label)
    if errors:
        raise PlaylistResolutionError(
            "invalid_playlist_source",
            errors[0],
            hint="Use source: {'type': 'playlist', 'id': <positive int>, 'name': '<optional>'}. Run 'gaia playlist list --json' to list IDs.",
        )
    return {
        "type": "playlist",
        "id": int(source["id"]),
        **({"name": str(source["name"])} if source.get("name") is not None else {}),
    }


def extract_pool_source(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract an optional pool `source` object from a pool node dict."""
    if not isinstance(node, dict):
        return None
    props = node.get("properties")
    if isinstance(props, dict):
        nested = props.get("asset_pool")
        if isinstance(nested, dict) and nested.get("source") is not None:
            return nested["source"]
    asset_pool = node.get("assetPool")
    if isinstance(asset_pool, dict) and asset_pool.get("source") is not None:
        return asset_pool["source"]

    raw_type = str(node.get("type") or "").strip().lower()
    raw_node_type = str(
        node.get("node_type")
        or (props.get("node_type") if isinstance(props, dict) else "")
        or ""
    ).strip().lower()
    if raw_type not in _POOL_NODE_TYPES and raw_node_type not in _POOL_NODE_TYPES:
        return None

    if isinstance(props, dict) and props.get("source") is not None:
        return props["source"]
    if node.get("source") is not None:
        return node["source"]
    return None


def _clean_key(raw_key: Any) -> Optional[str]:
    if raw_key is None:
        return None
    text = str(raw_key).strip()
    if not text or text.lower() in {"none", "unknown"}:
        return None
    return text


def _normalize_item(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a playlist entry dict into the shape expected by static pools and compiler."""
    item_id = int(raw["id"])
    raw_path = raw.get("absolute_path") or raw.get("filepath") or raw.get("path")
    filepath: Optional[str] = None
    if raw_path:
        cand = Path(str(raw_path))
        if not cand.is_file() and not cand.is_absolute() and (PROJECT_ROOT / cand).is_file():
            cand = PROJECT_ROOT / cand
        filepath = str(cand)

    name = raw.get("name") or (Path(filepath).name if filepath else None) or raw.get("title") or f"Item {item_id}"
    entry: Dict[str, Any] = {
        "id": item_id,
        "name": str(name),
    }
    if filepath:
        entry["filepath"] = filepath
        entry["absolute_path"] = filepath
    if raw.get("type") is not None:
        entry["type"] = raw["type"]
    key_val = _clean_key(raw.get("key"))
    if key_val is not None:
        entry["key"] = key_val
    bpm_val = raw.get("bpm") if raw.get("bpm") is not None else raw.get("original_bpm")
    if bpm_val is not None:
        entry["bpm"] = bpm_val
        entry["original_bpm"] = bpm_val
    if raw.get("duration_seconds") is not None:
        entry["duration_seconds"] = raw["duration_seconds"]
    if raw.get("storage_mode") is not None:
        entry["storage_mode"] = raw["storage_mode"]
    if raw.get("availability") is not None:
        entry["availability"] = raw["availability"]
    return entry


def _fetch_playlist_http(
    gaia_url: str,
    pl_id: int,
    *,
    actor: str,
    timeout: float,
) -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{gaia_url}/playlists/{pl_id}",
        headers={
            "Accept": "application/json",
            "X-Gaia-Actor": actor,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_playlist_sqlite(db_path: Path, pl_id: int) -> Dict[str, Any]:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        pl_row = conn.execute(
            "SELECT id, name, updated_at FROM playlists WHERE id = ?",
            (pl_id,),
        ).fetchone()
        if pl_row is None:
            raise PlaylistResolutionError(
                "playlist_not_found",
                f"Playlist #{pl_id} not found in GAIA database ({db_path}).",
                hint="Run 'gaia playlist list --json' to list available playlists.",
                playlist_id=pl_id,
            )

        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        item_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()
        }
        select_parts = ["i.id AS id", "i.absolute_path AS absolute_path"]
        for opt in ("title", "type", "storage_mode", "availability", "metadata_json"):
            if opt in item_cols:
                select_parts.append(f"i.{opt} AS {opt}")

        joins: List[str] = []
        key_exprs: List[str] = []
        bpm_exprs: List[str] = []
        for tbl, alias in (
            ("sample_items", "s"),
            ("midi_items", "m"),
            ("multitrack_items", "mt"),
        ):
            if tbl in tables:
                t_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                joins.append(f"LEFT JOIN {tbl} {alias} ON i.id = {alias}.id")
                if "key" in t_cols:
                    key_exprs.append(f"{alias}.key")
                if "bpm" in t_cols:
                    bpm_exprs.append(f"{alias}.bpm")
        if key_exprs:
            select_parts.append(f"COALESCE({', '.join(key_exprs)}) AS key")
        if bpm_exprs:
            select_parts.append(f"COALESCE({', '.join(bpm_exprs)}) AS bpm")

        sql = (
            f"SELECT {', '.join(select_parts)} "
            f"FROM playlist_items pi "
            f"JOIN items i ON i.id = pi.item_id "
            f"{' '.join(joins)} "
            f"WHERE pi.playlist_id = ? "
            f"ORDER BY pi.position ASC, pi.id ASC"
        )
        rows = conn.execute(sql, (pl_id,)).fetchall()

    items: List[Dict[str, Any]] = []
    for r in rows:
        row_dict = dict(r)
        meta_json = row_dict.pop("metadata_json", None)
        if meta_json:
            try:
                parsed = json.loads(meta_json) or {}
                analysis = parsed.get("analysis") if isinstance(parsed, dict) else {}
                if isinstance(analysis, dict):
                    if row_dict.get("key") is None and analysis.get("key") is not None:
                        row_dict["key"] = analysis.get("key")
                    if row_dict.get("bpm") is None and analysis.get("bpm") is not None:
                        row_dict["bpm"] = analysis.get("bpm")
                    if analysis.get("duration_seconds") is not None:
                        row_dict["duration_seconds"] = analysis.get("duration_seconds")
            except Exception:
                pass
        items.append(row_dict)

    return {
        "id": int(pl_row["id"]),
        "name": str(pl_row["name"]),
        "updated_at": str(pl_row["updated_at"]) if pl_row["updated_at"] is not None else None,
        "items": items,
    }


def resolve_playlist_source(
    source: Dict[str, Any],
    *,
    actor: Optional[str] = None,
    timeout: float = 2.0,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Resolve a playlist `source` dict into `(ordered_items, metadata)`.

    Preserves GAIA's canonical `(position ASC, id ASC)` order verbatim without re-sorting.
    """
    validated = validate_playlist_source(source)
    if validated is None:
        raise PlaylistResolutionError("invalid_playlist_source", "Missing playlist source.")
    pl_id = int(validated["id"])

    cfg = get_gaia_connection_config()
    eff_actor = (actor or os.environ.get("GAIA_ACTOR") or "sin").strip() or "sin"

    detail: Optional[Dict[str, Any]] = None
    backend = "none"
    http_status: Optional[int] = None
    transport_error = False
    last_error_msg = ""

    if not cfg.skip_default_http:
        try:
            detail = _fetch_playlist_http(cfg.gaia_url, pl_id, actor=eff_actor, timeout=timeout)
            backend = "http"
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise PlaylistResolutionError(
                    "playlist_not_found",
                    f"Playlist #{pl_id} not found in GAIA ({cfg.gaia_url}).",
                    hint="Run 'gaia playlist list --json' to list available playlists.",
                    playlist_id=pl_id,
                ) from exc
            http_status = exc.code
            last_error_msg = f"HTTP {exc.code}"
            detail = None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            transport_error = True
            last_error_msg = str(exc)
            detail = None
        except (json.JSONDecodeError, ValueError) as exc:
            last_error_msg = str(exc)
            detail = None

    if detail is None:
        db_path = (
            resolve_gaia_db_path()
            if cfg.skip_default_http
            else resolve_sqlite_fallback_path(
                cfg,
                http_status=http_status,
                transport_error=transport_error,
            )
        )
        if db_path is None:
            if http_status is not None:
                raise PlaylistResolutionError(
                    "gaia_http_error",
                    f"Cannot resolve playlist #{pl_id}: GAIA API ({cfg.gaia_url}) returned {last_error_msg}.",
                    hint="Check GAIA server logs or fix GAIA_URL / set GAIA_DATABASE_URL explicitly if offline fallback is intended.",
                    playlist_id=pl_id,
                )
            reason = f" ({last_error_msg})" if last_error_msg else ""
            raise PlaylistResolutionError(
                "gaia_unreachable",
                f"Cannot resolve playlist #{pl_id}: GAIA API ({cfg.gaia_url}) is unreachable{reason} and no allowed SQLite fallback was found.",
                hint="Start GAIA (:8001) or set GAIA_URL / GAIA_DATABASE_URL, or run 'gaia status --json'.",
                playlist_id=pl_id,
            )
        detail = _fetch_playlist_sqlite(db_path, pl_id)
        backend = "sqlite"

    pl_name = str(detail.get("name") or validated.get("name") or f"Playlist {pl_id}")
    raw_items = list(detail.get("items") or [])
    if not raw_items:
        raise PlaylistResolutionError(
            "playlist_empty",
            f"Playlist #{pl_id} ('{pl_name}') is empty.",
            hint=f"Add items with 'gaia playlist add {pl_id} <items...>' or inspect via 'gaia playlist show {pl_id} --json'.",
            playlist_id=pl_id,
        )

    items = [_normalize_item(it) for it in raw_items if isinstance(it, dict) and it.get("id") is not None]
    if not items:
        raise PlaylistResolutionError(
            "playlist_empty",
            f"Playlist #{pl_id} ('{pl_name}') contains no valid items.",
            hint=f"Inspect via 'gaia playlist show {pl_id} --json'.",
            playlist_id=pl_id,
        )

    updated_at = detail.get("updated_at")
    meta: Dict[str, Any] = {
        "playlist_id": pl_id,
        "playlist_name": pl_name,
        "updated_at": str(updated_at) if updated_at is not None else None,
        "item_count": len(items),
        "item_ids": [int(it["id"]) for it in items],
        "backend": backend,
    }
    return items, meta


def _iter_nodes(data: Dict[str, Any]) -> List[Tuple[Dict[str, Any], str, str, bool]]:
    """Return `(node_dict, node_id, node_name, is_model_dict)` tuples for any supported graph shape."""
    out: List[Tuple[Dict[str, Any], str, str, bool]] = []
    if not isinstance(data, dict):
        return out
    if data.get("format") == "sin-graph":
        for n in data.get("nodes", []) or []:
            if isinstance(n, dict):
                props = n.get("properties") if isinstance(n.get("properties"), dict) else {}
                nid = str(n.get("id") or "")
                nname = str(n.get("name") or props.get("node_name") or nid)
                out.append((n, nid, nname, False))
    elif isinstance(data.get("graph"), dict) and isinstance(data["graph"].get("nodes"), list):
        for n in data["graph"]["nodes"]:
            if isinstance(n, dict):
                props = n.get("properties") if isinstance(n.get("properties"), dict) else {}
                nid = str(n.get("id") or "")
                nname = str(props.get("node_name") or n.get("title") or nid)
                out.append((n, nid, nname, False))
    elif "node_name" in data and ("children" in data or "node_type" in data):
        def _walk_model(node: Dict[str, Any], fallback_id: str) -> None:
            nid = str(node.get("node_id") if node.get("node_id") is not None else fallback_id)
            nname = str(node.get("node_name") or nid)
            out.append((node, nid, nname, True))
            for idx, child in enumerate(node.get("children") or []):
                if isinstance(child, dict):
                    _walk_model(child, f"{nid}.{idx}")
        _walk_model(data, "root")
    return out


def resolve_graph_playlist_sources(
    data: Dict[str, Any],
    *,
    actor: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Resolve all playlist-backed asset pools in a graph/workspace/model dict.

    Zero-copy fast path: returns `(data, [])` immediately when no node declares `source`.
    When `source` is present, the live playlist always wins over any cached `selected_items`.
    """
    if not isinstance(data, dict):
        return data, []

    initial_nodes = _iter_nodes(data)
    if not any(extract_pool_source(n) is not None for n, _, _, _ in initial_nodes):
        return data, []

    resolved_data = copy.deepcopy(data)
    cache: Dict[int, Tuple[List[Dict[str, Any]], Dict[str, Any]]] = {}
    resolved_playlists: List[Dict[str, Any]] = []

    for node, node_id, node_name, is_model_dict in _iter_nodes(resolved_data):
        raw_source = extract_pool_source(node)
        if raw_source is None:
            continue
        validated = validate_playlist_source(raw_source, node_label=node_id or node_name)
        if validated is None:
            continue
        pl_id = int(validated["id"])
        if pl_id not in cache:
            cache[pl_id] = resolve_playlist_source(validated, actor=actor)
        items, meta = cache[pl_id]

        target = node if is_model_dict else node.setdefault("properties", {})
        target["selected_items"] = copy.deepcopy(items)
        target["source"] = {
            "type": "playlist",
            "id": meta["playlist_id"],
            "name": meta["playlist_name"],
        }
        resolved_playlists.append({
            **meta,
            "node_id": node_id,
            "node_name": node_name,
        })

    return resolved_data, resolved_playlists
