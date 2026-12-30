"""Zero-ORM SQLite catalog engine: columnar snapshots, incremental deltas, FTS5 search, and SSE push.

This module powers instant (<1ms) client-side browsing in GAIA Manager and SIN Editor
while keeping SQLite as the authoritative local source of truth.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import gzip
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from . import database, link_kinds, paths, type_registry

SNAPSHOT_COLUMNS = (
    "id",
    "vault_id",
    "parent_id",
    "type",
    "title",
    "absolute_path",
    "size_bytes",
    "mime_type",
    "storage_mode",
    "availability",
    "updated_at",
    "bpm",
    "key",
    "is_loop",
    "duration_seconds",
    "source_kind",
    "source_path",
    "project_kind",
    "editor_engine",
    "content_count",
    "tag_ids",
    "audio_meta",
    "extra",
    "rating",
    "color",
)

_AUDIO_META_KEYS = (
    "author",
    "album",
    "album_artist",
    "release_year",
    "genre",
    "track_number",
    "disc_number",
    "comment",
)

_MAX_DELTA_ITEMS = 500
_CHANGELOG_PRUNE_THRESHOLD = 25000
_CHANGELOG_KEEP_ROWS = 10000
_SNAPSHOT_CACHE_MAX = 16


class _CatalogRuntime:
    """Thread-safe snapshot cache and async SSE broadcaster for catalog revisions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized_dbs: set[str] = set()
        # key -> (rev, raw_json_bytes, gzip_bytes)
        self._snapshot_cache: OrderedDict[tuple[Any, ...], tuple[int, bytes, bytes]] = OrderedDict()
        # (asyncio.AbstractEventLoop, asyncio.Queue)
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._last_known_rev: dict[str, int] = {}

    def db_identity(self, raw_conn) -> str:
        try:
            rows = raw_conn.execute("PRAGMA database_list").fetchall()
            for row in rows:
                if row[1] == "main":
                    db_file = row[2] or ""
                    if db_file:
                        return os.path.normcase(os.path.abspath(db_file))
        except Exception:
            pass
        return f"mem:{id(raw_conn)}"

    def ensure_schema(self, raw_conn) -> str:
        db_key = self.db_identity(raw_conn)
        with self._lock:
            already = db_key in self._initialized_dbs
        if already:
            # Verify cheaply for in-memory or recreated temp test DBs
            if not db_key.startswith("mem:"):
                try:
                    row = raw_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_meta'"
                    ).fetchone()
                    if row is not None:
                        return db_key
                except Exception:
                    pass
        database.ensure_catalog_acceleration_raw(raw_conn)
        try:
            raw_conn.commit()
        except Exception:
            pass
        with self._lock:
            self._initialized_dbs.add(db_key)
        return db_key

    def get_cached_snapshot(self, cache_key: tuple[Any, ...], rev: int) -> tuple[bytes, bytes] | None:
        with self._lock:
            entry = self._snapshot_cache.get(cache_key)
            if entry and entry[0] == rev:
                self._snapshot_cache.move_to_end(cache_key)
                return entry[1], entry[2]
        return None

    def put_cached_snapshot(self, cache_key: tuple[Any, ...], rev: int, raw_bytes: bytes, gz_bytes: bytes) -> None:
        with self._lock:
            self._snapshot_cache[cache_key] = (rev, raw_bytes, gz_bytes)
            self._snapshot_cache.move_to_end(cache_key)
            while len(self._snapshot_cache) > _SNAPSHOT_CACHE_MAX:
                self._snapshot_cache.popitem(last=False)

    def invalidate_db(self, db_key: str, new_rev: int | None = None) -> None:
        with self._lock:
            stale_keys = [k for k in self._snapshot_cache if k[0] == db_key]
            for key in stale_keys:
                self._snapshot_cache.pop(key, None)
            prev_rev = self._last_known_rev.get(db_key)
            if new_rev is not None:
                if prev_rev == new_rev:
                    return
                self._last_known_rev[db_key] = new_rev
            subscribers = list(self._subscribers)

        if new_rev is not None and subscribers:
            for loop, queue in subscribers:
                try:
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(_enqueue_event, queue, "rev", {"rev": new_rev})
                except Exception:
                    pass

    def broadcast_activity(self, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        if not subscribers:
            return
        for loop, queue in subscribers:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(_enqueue_event, queue, "activity", payload)
            except Exception:
                pass

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add((loop, queue))
        return queue

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, queue))


def _enqueue_event(queue: asyncio.Queue, event_type: str, payload: dict[str, Any]) -> None:
    try:
        while queue.full():
            queue.get_nowait()
        queue.put_nowait((event_type, payload))
    except Exception:
        pass


catalog_runtime = _CatalogRuntime()


def unwrap_raw_connection(db: Session):
    """Return the underlying sqlite3.Connection from a SQLAlchemy Session."""
    sa_conn = db.connection()
    raw = sa_conn.connection
    return getattr(raw, "driver_connection", raw)


def get_library_rev(raw_conn) -> int:
    try:
        row = raw_conn.execute("SELECT value FROM library_meta WHERE key = 'library_rev'").fetchone()
        if row and row[0] is not None:
            return int(row[0])
    except Exception:
        pass
    return 1


def _on_session_after_commit(session: Session) -> None:
    """Notify SSE listeners and invalidate snapshot caches whenever a commit advances library_rev."""
    try:
        bind = session.get_bind()
        if bind is None or "sqlite" not in str(getattr(bind, "url", "")):
            return
        raw_conn = bind.raw_connection()
        try:
            driver = getattr(raw_conn, "driver_connection", raw_conn)
            db_key = catalog_runtime.db_identity(driver)
            rev = get_library_rev(driver)
        finally:
            raw_conn.close()
        catalog_runtime.invalidate_db(db_key, rev)
    except Exception:
        pass


event.listen(Session, "after_commit", _on_session_after_commit)


def _vault_paths_from_row(storage_key: str, custom_path: str | None, custom_layout: str | None) -> tuple[str, str]:
    root = Path(custom_path).expanduser().resolve() if custom_path else paths.vaults_directory().resolve()
    if custom_path and (custom_layout or "root") == "vault":
        store = root
    else:
        store = root / storage_key
    return str(store), str(root)


def _load_vaults_raw(raw_conn) -> list[dict[str, Any]]:
    from . import portable_vaults

    cols = {r[1] for r in raw_conn.execute("PRAGMA table_info(vaults)").fetchall()}
    has_portable = {"is_portable", "vault_uid", "volume_label", "portable_rev", "last_portable_sync_at"}.issubset(cols)
    has_is_permanent = "is_permanent" in cols
    select_cols = (
        "id, name, description, preset, storage_key, custom_path, custom_layout, preview, created_at, "
        "is_portable, vault_uid, volume_label, portable_rev, last_portable_sync_at"
        + (", is_permanent" if has_is_permanent else "")
        if has_portable
        else "id, name, description, preset, storage_key, custom_path, custom_layout, preview, created_at"
    )
    vault_rows = raw_conn.execute(
        f"""
        SELECT {select_cols}
        FROM vaults
        ORDER BY name ASC
        """
    ).fetchall()
    mirrors_by_vault: dict[int, list[dict[str, Any]]] = {}
    try:
        mirror_rows = raw_conn.execute(
            """
            SELECT id, vault_id, source_path, target_folder_path, root_item_id, mode, enabled,
                   last_synced_at, created_at, updated_at
            FROM vault_mirrors
            ORDER BY id ASC
            """
        ).fetchall()
        for m in mirror_rows:
            mirrors_by_vault.setdefault(int(m[1]), []).append(
                {
                    "id": int(m[0]),
                    "vault_id": int(m[1]),
                    "source_path": m[2],
                    "target_folder_path": m[3] or "",
                    "root_item_id": int(m[4]) if m[4] is not None else None,
                    "mode": m[5] or "reference_1to1",
                    "mirror_mode": m[5] or "reference_1to1",
                    "enabled": bool(m[6]),
                    "last_synced_at": m[7],
                    "created_at": m[8],
                    "updated_at": m[9],
                }
            )
    except Exception:
        pass

    result: list[dict[str, Any]] = []
    for row in vault_rows:
        vid = int(row[0])
        is_portable = bool(row[9]) if has_portable else False
        vault_uid = row[10] if has_portable else None
        volume_label = row[11] if has_portable else None
        portable_rev = int(row[12] or 0) if has_portable else 0
        last_portable_sync_at = row[13] if has_portable else None
        is_permanent = bool(row[14]) if (has_portable and has_is_permanent) else True
        store_path, root_path = _vault_paths_from_row(row[4], row[5], row[6])
        online = portable_vaults.is_vault_online_raw(
            is_portable=is_portable,
            storage_key=row[4],
            custom_path=row[5],
            custom_layout=row[6] or "root",
            vault_uid=vault_uid,
        )
        result.append(
            {
                "id": vid,
                "name": row[1],
                "description": row[2],
                "preset": row[3] or "general",
                "storage_key": row[4],
                "custom_path": row[5],
                "custom_layout": row[6] or "root",
                "preview": row[7] or "quick",
                "path": store_path,
                "root_path": root_path,
                "is_portable": is_portable,
                "is_permanent": is_permanent,
                "vault_uid": vault_uid,
                "volume_label": volume_label,
                "online": online,
                "portable_rev": portable_rev,
                "last_portable_sync_at": last_portable_sync_at,
                "created_at": row[8],
                "mirrors": mirrors_by_vault.get(vid, []),
            }
        )
    return result


def _load_playlists_raw(raw_conn) -> list[dict[str, Any]]:
    try:
        pl_rows = raw_conn.execute(
            "SELECT id, name, created_at, updated_at FROM playlists ORDER BY name ASC"
        ).fetchall()
        entry_rows = raw_conn.execute(
            "SELECT playlist_id, item_id FROM playlist_items ORDER BY playlist_id ASC, position ASC, id ASC"
        ).fetchall()
    except Exception:
        return []

    items_by_playlist: dict[int, list[int]] = {}
    for pl_id, item_id in entry_rows:
        items_by_playlist.setdefault(int(pl_id), []).append(int(item_id))

    result: list[dict[str, Any]] = []
    for row in pl_rows:
        pid = int(row[0])
        item_ids = items_by_playlist.get(pid, [])
        result.append(
            {
                "id": pid,
                "name": row[1],
                "item_count": len(item_ids),
                "item_ids": item_ids,
                "created_at": row[2],
                "updated_at": row[3],
            }
        )
    return result


def _pack_item_rows(
    raw_conn,
    *,
    where_sql: str = "",
    params: tuple[Any, ...] = (),
) -> list[list[Any]]:
    """Run one zero-ORM joined SQLite query and pack items into compact positional arrays."""
    sql = f"""
        SELECT i.id, i.vault_id, i.parent_id, i.type, i.absolute_path,
               i.size_bytes, i.mime_type, i.storage_mode, i.availability,
               i.updated_at, i.metadata_json,
               COALESCE(s.bpm, m.bpm, mt.bpm) AS bpm,
               COALESCE(s.key, m.key, mt.key) AS key,
               s.is_loop,
               c.title AS col_title,
               c.source_kind,
               c.source_path AS col_source_path,
               c.content_count,
               p.project_kind,
               p.editor_engine,
               mt.stems_json,
               mt.is_valid_length,
               mt.length_variance,
               t.lufs_integrated,
               t.lufs_short_term_max,
               t.lufs_momentary_max,
               t.lufs_median,
               t.true_peak_dbtp,
               i.rating,
               i.color
        FROM items i
        LEFT JOIN sample_items s ON s.id = i.id
        LEFT JOIN track_items t ON t.id = i.id
        LEFT JOIN midi_items m ON m.id = i.id
        LEFT JOIN multitrack_items mt ON mt.id = i.id
        LEFT JOIN collection_items c ON c.id = i.id
        LEFT JOIN project_items p ON p.id = i.id
        {where_sql}
    """
    rows = raw_conn.execute(sql, params).fetchall()
    if not rows:
        return []

    # Bulk-load tags for selected rows (or all rows if unfiltered)
    tags_by_item: dict[int, list[int]] = {}
    if not where_sql:
        for item_id, tag_id in raw_conn.execute("SELECT item_id, tag_id FROM item_tags").fetchall():
            tags_by_item.setdefault(int(item_id), []).append(int(tag_id))
    else:
        ids = [int(r[0]) for r in rows]
        for offset in range(0, len(ids), 900):
            batch = ids[offset : offset + 900]
            ph = ",".join("?" for _ in batch)
            for item_id, tag_id in raw_conn.execute(
                f"SELECT item_id, tag_id FROM item_tags WHERE item_id IN ({ph})", batch
            ).fetchall():
                tags_by_item.setdefault(int(item_id), []).append(int(tag_id))

    packed: list[list[Any]] = []
    for row in rows:
        (
            item_id,
            vault_id,
            parent_id,
            item_type,
            abs_path,
            size_bytes,
            mime_type,
            storage_mode,
            availability,
            updated_at,
            metadata_json,
            bpm,
            key,
            is_loop,
            col_title,
            source_kind,
            col_source_path,
            content_count,
            project_kind,
            editor_engine,
            stems_json,
            is_valid_length,
            length_variance,
            lufs_integrated,
            lufs_short_term_max,
            lufs_momentary_max,
            lufs_median,
            true_peak_dbtp,
            rating,
            color,
        ) = row

        attrs: dict[str, Any] = {}
        if metadata_json and metadata_json != "{}":
            try:
                parsed = json.loads(metadata_json)
                if isinstance(parsed, dict):
                    attrs = parsed
            except (TypeError, ValueError):
                pass

        analysis = attrs.get("analysis") if isinstance(attrs.get("analysis"), dict) else {}
        video_meta = attrs.get("video_metadata") if isinstance(attrs.get("video_metadata"), dict) else {}
        audio_meta_raw = attrs.get("audio_metadata") if isinstance(attrs.get("audio_metadata"), dict) else {}
        import_meta = attrs.get("import") if isinstance(attrs.get("import"), dict) else {}

        itype = item_type or "item"
        path_str = abs_path or ""
        basename = os.path.basename(path_str.rstrip("/\\"))

        if itype in {"audio", "track", "sample"}:
            title = audio_meta_raw.get("title") or col_title or attrs.get("title") or basename
        else:
            title = col_title or attrs.get("title") or basename

        eff_bpm = bpm if bpm is not None else analysis.get("bpm")
        eff_key = key if key is not None else analysis.get("key")
        eff_is_loop = bool(is_loop) if is_loop is not None else analysis.get("is_loop")
        duration = analysis.get("duration_seconds")
        if duration is None:
            duration = video_meta.get("duration_seconds")

        eff_source_path = col_source_path or import_meta.get("source_path")
        eff_avail = "ready" if availability in {"ready", "available", None, ""} else availability
        is_plain_folder = itype in {"folder", "collection"} and attrs.get("profile_id") != "sample_pack"
        eff_rating = None if is_plain_folder or rating is None else round(float(rating), 1)

        audio_meta: dict[str, Any] | None = None
        if audio_meta_raw:
            compact_audio = {k: audio_meta_raw[k] for k in _AUDIO_META_KEYS if audio_meta_raw.get(k) not in (None, "")}
            if compact_audio:
                audio_meta = compact_audio

        extra: dict[str, Any] = {}
        if attrs.get("is_folder"):
            extra["is_folder"] = True
        if attrs.get("folder"):
            extra["folder"] = attrs["folder"]
        if attrs.get("profile_id"):
            extra["profile_id"] = attrs["profile_id"]
        if attrs.get("profile_label"):
            extra["profile_label"] = attrs["profile_label"]
        if attrs.get("profile_bundle_id"):
            extra["profile_bundle_id"] = attrs["profile_bundle_id"]
        if stems_json:
            try:
                stems = json.loads(stems_json)
                if isinstance(stems, list) and stems:
                    extra["stems"] = stems
                    if is_valid_length is not None:
                        extra["is_valid_length"] = bool(is_valid_length)
                    if length_variance is not None:
                        extra["length_variance"] = float(length_variance)
            except (TypeError, ValueError):
                pass
        for field_name, field_val in (
            ("lufs_integrated", lufs_integrated),
            ("lufs_short_term_max", lufs_short_term_max),
            ("lufs_momentary_max", lufs_momentary_max),
            ("lufs_median", lufs_median),
            ("true_peak_dbtp", true_peak_dbtp),
        ):
            if field_val is not None:
                extra[field_name] = float(field_val)

        packed.append(
            [
                int(item_id),
                int(vault_id),
                int(parent_id) if parent_id is not None else None,
                itype,
                title,
                path_str,
                size_bytes,
                mime_type,
                storage_mode or "managed",
                eff_avail,
                updated_at,
                eff_bpm,
                eff_key,
                eff_is_loop,
                duration,
                source_kind,
                eff_source_path,
                project_kind,
                editor_engine,
                content_count,
                tags_by_item.get(int(item_id), []),
                audio_meta,
                extra or None,
                eff_rating,
                color or None,
            ]
        )

    return packed


def build_snapshot_dict(
    db: Session,
    *,
    vault_id: int | None = None,
    vault_preview: str | None = None,
) -> dict[str, Any]:
    """Build the compact columnar catalog snapshot dict directly from SQLite."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    rev = get_library_rev(raw_conn)

    vaults_list = _load_vaults_raw(raw_conn)
    playlists_list = _load_playlists_raw(raw_conn)
    tags_map = {str(r[0]): r[1] for r in raw_conn.execute("SELECT id, name FROM tags").fetchall()}

    where_sql = ""
    params: tuple[Any, ...] = ()
    if vault_id is not None:
        where_sql = "WHERE i.vault_id = ?"
        params = (int(vault_id),)
    elif vault_preview is not None:
        matching_vids = [v["id"] for v in vaults_list if v["preview"] == vault_preview]
        if matching_vids:
            ph = ",".join("?" for _ in matching_vids)
            where_sql = f"WHERE i.vault_id IN ({ph})"
            params = tuple(matching_vids)
        else:
            where_sql = "WHERE 1 = 0"

    rows = _pack_item_rows(raw_conn, where_sql=where_sql, params=params)
    return {
        "schema": "gaia-catalog-v2",
        "rev": rev,
        "total_items": len(rows),
        "columns": list(SNAPSHOT_COLUMNS),
        "tags": tags_map,
        "vaults": vaults_list,
        "playlists": playlists_list,
        "types": type_registry.type_definitions(),
        "rows": rows,
    }


def get_snapshot_payload(
    db: Session,
    *,
    vault_id: int | None = None,
    vault_preview: str | None = None,
    accept_gzip: bool = False,
) -> tuple[int, bytes, bool]:
    """Return (rev, payload_bytes, is_gzipped) using the in-memory revision cache."""
    raw_conn = unwrap_raw_connection(db)
    db_key = catalog_runtime.ensure_schema(raw_conn)
    rev = get_library_rev(raw_conn)
    cache_key = (db_key, vault_id, vault_preview)

    cached = catalog_runtime.get_cached_snapshot(cache_key, rev)
    if cached is not None:
        raw_bytes, gz_bytes = cached
        return rev, (gz_bytes if accept_gzip else raw_bytes), accept_gzip

    doc = build_snapshot_dict(db, vault_id=vault_id, vault_preview=vault_preview)
    raw_bytes = json.dumps(doc, separators=(",", ":"), default=str).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes, compresslevel=1)
    catalog_runtime.put_cached_snapshot(cache_key, rev, raw_bytes, gz_bytes)
    return rev, (gz_bytes if accept_gzip else raw_bytes), accept_gzip


def get_catalog_delta(
    db: Session,
    *,
    since_rev: int,
    vault_id: int | None = None,
    vault_preview: str | None = None,
) -> dict[str, Any]:
    """Return incremental item/vault/playlist deltas since `since_rev`, or `full_reload: True`."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    current_rev = get_library_rev(raw_conn)

    if since_rev >= current_rev:
        return {
            "rev": current_rev,
            "full_reload": False,
            "upserted": [],
            "deleted_ids": [],
            "changed_project_ids": [],
        }

    min_row = raw_conn.execute("SELECT MIN(rev), COUNT(*) FROM library_changelog").fetchone()
    min_rev = int(min_row[0]) if min_row and min_row[0] is not None else current_rev
    total_log_rows = int(min_row[1]) if min_row and min_row[1] is not None else 0

    if since_rev > 0 and since_rev < min_rev - 1:
        return {"rev": current_rev, "full_reload": True}

    changes = raw_conn.execute(
        "SELECT rev, entity, entity_id, op, vault_id FROM library_changelog WHERE rev > ? ORDER BY rev ASC",
        (int(since_rev),),
    ).fetchall()

    item_ops: dict[int, str] = {}
    vaults_changed = False
    playlists_changed = False
    tags_changed = False
    changed_project_ids: set[int] = set()

    for _rev, entity, entity_id, op, _vid in changes:
        eid = int(entity_id)
        if entity == "item":
            item_ops[eid] = op
        elif entity == "vault":
            vaults_changed = True
        elif entity == "playlist":
            playlists_changed = True
        elif entity == "tag":
            tags_changed = True
        elif entity == "project_ref":
            changed_project_ids.add(eid)

    if len(item_ops) > _MAX_DELTA_ITEMS:
        return {"rev": current_rev, "full_reload": True}

    deleted_ids = [iid for iid, op in item_ops.items() if op == "delete"]
    upsert_ids = [iid for iid, op in item_ops.items() if op != "delete"]

    upserted_rows: list[list[Any]] = []
    if upsert_ids:
        ph = ",".join("?" for _ in upsert_ids)
        extra_clauses = [f"i.id IN ({ph})"]
        params: list[Any] = list(upsert_ids)
        if vault_id is not None:
            extra_clauses.append("i.vault_id = ?")
            params.append(int(vault_id))
        elif vault_preview is not None:
            extra_clauses.append("i.vault_id IN (SELECT id FROM vaults WHERE preview = ?)")
            params.append(vault_preview)
        upserted_rows = _pack_item_rows(
            raw_conn,
            where_sql="WHERE " + " AND ".join(extra_clauses),
            params=tuple(params),
        )
        # If an item moved OUT of the filtered vault scope, tell the scoped client to delete it.
        returned_ids = {row[0] for row in upserted_rows}
        for uid in upsert_ids:
            if uid not in returned_ids:
                deleted_ids.append(uid)

    # Opportunistic changelog pruning so the table stays tiny over months of use
    if total_log_rows > _CHANGELOG_PRUNE_THRESHOLD:
        try:
            cutoff = current_rev - _CHANGELOG_KEEP_ROWS
            raw_conn.execute("DELETE FROM library_changelog WHERE rev < ?", (cutoff,))
            raw_conn.commit()
        except Exception:
            pass

    payload: dict[str, Any] = {
        "rev": current_rev,
        "full_reload": False,
        "columns": list(SNAPSHOT_COLUMNS),
        "upserted": upserted_rows,
        "deleted_ids": deleted_ids,
        "changed_project_ids": sorted(changed_project_ids),
    }
    if tags_changed or upserted_rows:
        payload["tags"] = {str(r[0]): r[1] for r in raw_conn.execute("SELECT id, name FROM tags").fetchall()}
    if vaults_changed:
        payload["vaults"] = _load_vaults_raw(raw_conn)
    if playlists_changed:
        payload["playlists"] = _load_playlists_raw(raw_conn)
    return payload


def get_direct_children_rows(db: Session, parent_id: int) -> dict[str, Any]:
    """Return 1-level direct children of a folder/collection using a single raw SQL query."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    rows = _pack_item_rows(
        raw_conn,
        where_sql="WHERE i.parent_id = ? ORDER BY (i.type NOT IN ('folder', 'collection', 'multitrack', 'zoom_h4', 'project')), LOWER(i.absolute_path), i.id",
        params=(int(parent_id),),
    )
    tags_map = {str(r[0]): r[1] for r in raw_conn.execute("SELECT id, name FROM tags").fetchall()}
    return {
        "parent_id": int(parent_id),
        "rev": get_library_rev(raw_conn),
        "columns": list(SNAPSHOT_COLUMNS),
        "tags": tags_map,
        "rows": rows,
    }


def _extract_fts_row_fields(row: tuple[Any, ...], tags_str: str) -> tuple[Any, ...]:
    item_id, vault_id, itype, abs_path, meta_json, col_title, key_val, bpm_val = row
    path_str = abs_path or ""
    fname = os.path.basename(path_str.rstrip("/\\"))
    attrs: dict[str, Any] = {}
    if meta_json and meta_json != "{}":
        try:
            parsed = json.loads(meta_json)
            if isinstance(parsed, dict):
                attrs = parsed
        except (TypeError, ValueError):
            pass
    audio_meta = attrs.get("audio_metadata") if isinstance(attrs.get("audio_metadata"), dict) else {}
    title = audio_meta.get("title") or col_title or attrs.get("title") or fname
    meta_parts = [
        str(audio_meta.get(k) or "")
        for k in ("author", "album", "album_artist", "genre", "comment")
    ]
    if key_val:
        meta_parts.append(str(key_val))
    if bpm_val is not None:
        meta_parts.append(str(bpm_val))
    if attrs.get("folder"):
        meta_parts.append(str(attrs["folder"]))
    if attrs.get("profile_label"):
        meta_parts.append(str(attrs["profile_label"]))
    if attrs.get("profile_id"):
        meta_parts.append(str(attrs["profile_id"]))
    meta_text = " ".join(p for p in meta_parts if p)
    return (
        int(item_id),
        int(vault_id),
        itype or "item",
        fname,
        str(title or fname),
        path_str,
        tags_str,
        meta_text,
    )


def sync_fts_index(raw_conn) -> bool:
    """Incrementally bring `items_fts` up to `library_rev` using `library_changelog`."""
    try:
        fts_exists = raw_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='items_fts'"
        ).fetchone()
        if not fts_exists:
            return False
    except Exception:
        return False

    current_rev = get_library_rev(raw_conn)
    synced_row = raw_conn.execute(
        "SELECT value FROM library_meta WHERE key = 'fts_synced_rev'"
    ).fetchone()
    synced_rev = int(synced_row[0]) if synced_row and synced_row[0] is not None else 0

    if synced_rev >= current_rev and synced_rev > 0:
        return True

    min_row = raw_conn.execute("SELECT MIN(rev) FROM library_changelog").fetchone()
    min_rev = int(min_row[0]) if min_row and min_row[0] is not None else current_rev

    full_rebuild = synced_rev == 0 or (synced_rev < min_rev - 1)
    if not full_rebuild:
        changed_rows = raw_conn.execute(
            "SELECT DISTINCT entity_id, op FROM library_changelog WHERE rev > ? AND entity = 'item'",
            (synced_rev,),
        ).fetchall()
        tag_changed = raw_conn.execute(
            "SELECT 1 FROM library_changelog WHERE rev > ? AND entity = 'tag' LIMIT 1",
            (synced_rev,),
        ).fetchone()
        if tag_changed:
            full_rebuild = True

    if full_rebuild:
        raw_conn.execute("DELETE FROM items_fts")
        rows = raw_conn.execute(
            """
            SELECT i.id, i.vault_id, i.type, i.absolute_path, i.metadata_json,
                   c.title, COALESCE(s.key, m.key, mt.key), COALESCE(s.bpm, m.bpm, mt.bpm)
            FROM items i
            LEFT JOIN collection_items c ON c.id = i.id
            LEFT JOIN sample_items s ON s.id = i.id
            LEFT JOIN midi_items m ON m.id = i.id
            LEFT JOIN multitrack_items mt ON mt.id = i.id
            """
        ).fetchall()
        tags_map: dict[int, list[str]] = {}
        for iid, tname in raw_conn.execute(
            "SELECT it.item_id, t.name FROM item_tags it JOIN tags t ON t.id = it.tag_id"
        ).fetchall():
            tags_map.setdefault(int(iid), []).append(tname)

        fts_rows = [
            _extract_fts_row_fields(r, " ".join(tags_map.get(int(r[0]), [])))
            for r in rows
        ]
        raw_conn.executemany(
            "INSERT INTO items_fts(item_id, vault_id, type, filename, title, path_text, tags, meta_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            fts_rows,
        )
    else:
        affected_ids = sorted({int(r[0]) for r in changed_rows})
        if affected_ids:
            for offset in range(0, len(affected_ids), 500):
                batch = affected_ids[offset : offset + 500]
                ph = ",".join("?" for _ in batch)
                raw_conn.execute(f"DELETE FROM items_fts WHERE item_id IN ({ph})", batch)
                rows = raw_conn.execute(
                    f"""
                    SELECT i.id, i.vault_id, i.type, i.absolute_path, i.metadata_json,
                           c.title, COALESCE(s.key, m.key, mt.key), COALESCE(s.bpm, m.bpm, mt.bpm)
                    FROM items i
                    LEFT JOIN collection_items c ON c.id = i.id
                    LEFT JOIN sample_items s ON s.id = i.id
                    LEFT JOIN midi_items m ON m.id = i.id
                    LEFT JOIN multitrack_items mt ON mt.id = i.id
                    WHERE i.id IN ({ph})
                    """,
                    batch,
                ).fetchall()
                if not rows:
                    continue
                tags_map = {}
                for iid, tname in raw_conn.execute(
                    f"SELECT it.item_id, t.name FROM item_tags it JOIN tags t ON t.id = it.tag_id WHERE it.item_id IN ({ph})",
                    batch,
                ).fetchall():
                    tags_map.setdefault(int(iid), []).append(tname)
                fts_rows = [
                    _extract_fts_row_fields(r, " ".join(tags_map.get(int(r[0]), [])))
                    for r in rows
                ]
                raw_conn.executemany(
                    "INSERT INTO items_fts(item_id, vault_id, type, filename, title, path_text, tags, meta_text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    fts_rows,
                )

    raw_conn.execute(
        "INSERT OR REPLACE INTO library_meta(key, value) VALUES ('fts_synced_rev', ?)",
        (str(current_rev),),
    )
    raw_conn.commit()
    return True


def _build_fts_query(query: str) -> str | None:
    tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
    if not tokens:
        return None
    return " ".join(f'"{tok}"*' for tok in tokens)


def search_fts_item_ids(
    db: Session,
    query: str,
    *,
    vault_id: int | None = None,
    vault_preview: str | None = None,
    limit: int = 500,
) -> tuple[list[int], list[int]]:
    """Search `items_fts` and return `(matched_item_ids, matched_root_ids)` in <3ms."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    needle = (query or "").strip()
    if not needle:
        return [], []

    fts_expr = _build_fts_query(needle)
    matched_ids: list[int] = []
    if fts_expr and sync_fts_index(raw_conn):
        clauses = ["items_fts MATCH ?"]
        params: list[Any] = [fts_expr]
        if vault_id is not None:
            clauses.append("vault_id = ?")
            params.append(int(vault_id))
        elif vault_preview is not None:
            clauses.append("vault_id IN (SELECT id FROM vaults WHERE preview = ?)")
            params.append(vault_preview)
        params.append(max(1, min(int(limit), 50000)))
        rows = raw_conn.execute(
            f"SELECT item_id FROM items_fts WHERE {' AND '.join(clauses)} LIMIT ?",
            params,
        ).fetchall()
        matched_ids = [int(r[0]) for r in rows]

    if not matched_ids:
        # Substring fallback (e.g., query contains non-token chars or mid-word substring)
        pattern = f"%{needle}%"
        clauses = [
            "(i.type LIKE ? OR i.absolute_path LIKE ? OR i.metadata_json LIKE ? OR EXISTS ("
            "SELECT 1 FROM item_tags it JOIN tags t ON t.id = it.tag_id "
            "WHERE it.item_id = i.id AND t.name LIKE ?))"
        ]
        params = [pattern, pattern, pattern, pattern]
        if vault_id is not None:
            clauses.append("i.vault_id = ?")
            params.append(int(vault_id))
        elif vault_preview is not None:
            clauses.append("i.vault_id IN (SELECT id FROM vaults WHERE preview = ?)")
            params.append(vault_preview)
        params.append(max(1, min(int(limit), 50000)))
        rows = raw_conn.execute(
            f"SELECT i.id FROM items i WHERE {' AND '.join(clauses)} LIMIT ?",
            params,
        ).fetchall()
        matched_ids = [int(r[0]) for r in rows]

    if not matched_ids:
        return [], []

    # Resolve root ancestor IDs in a single recursive CTE
    ph = ",".join("?" for _ in matched_ids)
    root_rows = raw_conn.execute(
        f"""
        WITH RECURSIVE anc(id, parent_id) AS (
            SELECT id, parent_id FROM items WHERE id IN ({ph})
            UNION
            SELECT i.id, i.parent_id FROM items i JOIN anc a ON i.id = a.parent_id
        )
        SELECT DISTINCT id FROM anc WHERE parent_id IS NULL
        """,
        matched_ids,
    ).fetchall()
    root_ids = [int(r[0]) for r in root_rows]
    return matched_ids, root_ids


def resolve_stream_target(db: Session, item_id: int) -> dict[str, Any] | None:
    """Fast scalar lookup for `/items/{item_id}/stream` and native audio preview (<0.5ms)."""
    raw_conn = unwrap_raw_connection(db)
    row = raw_conn.execute(
        """
        SELECT i.id, i.absolute_path, i.type, i.mime_type, i.availability, mt.stems_json
        FROM items i
        LEFT JOIN multitrack_items mt ON mt.id = i.id
        WHERE i.id = ?
        """,
        (int(item_id),),
    ).fetchone()
    if not row:
        return None
    iid, abs_path, itype, mime_type, availability, stems_json = row
    eff_avail = "ready" if availability in {"ready", "available", None, ""} else availability
    target_path = abs_path
    resolved_mime = mime_type
    if str(abs_path or "").lower().endswith(".gcut"):
        resolved_mime = "audio/wav"
    elif itype in {"multitrack", "zoom_h4"} and stems_json:
        try:
            stems = json.loads(stems_json)
            if isinstance(stems, list) and stems and stems[0].get("absolute_path"):
                stem0 = stems[0]["absolute_path"]
                if os.path.exists(stem0):
                    target_path = stem0
                    resolved_mime = "audio/wav"
        except (TypeError, ValueError):
            pass
    return {
        "id": int(iid),
        "absolute_path": target_path,
        "type": itype or "item",
        "mime_type": resolved_mime,
        "availability": eff_avail,
    }


def resolve_collection_content_stream_target(
    db: Session,
    collection_id: int,
    content_index: int,
) -> dict[str, Any] | None:
    """Fast scalar lookup for `/items/{id}/contents/{idx}/stream` without hydrating the folder."""
    raw_conn = unwrap_raw_connection(db)
    col_row = raw_conn.execute(
        """
        SELECT i.id, i.absolute_path, i.type, c.manifest_json
        FROM items i
        JOIN collection_items c ON c.id = i.id
        WHERE i.id = ?
        """,
        (int(collection_id),),
    ).fetchone()
    if not col_row:
        return None

    col_id, col_path, _col_type, manifest_json = col_row
    # 1. Direct child by id == content_index
    direct = raw_conn.execute(
        "SELECT id, absolute_path, mime_type, availability FROM items WHERE parent_id = ? AND id = ?",
        (int(col_id), int(content_index)),
    ).fetchone()
    if direct and direct[1] and os.path.isfile(direct[1]):
        return {
            "path": os.path.abspath(direct[1]),
            "mime_type": direct[2],
            "availability": "ready" if direct[3] in {"ready", "available", None, ""} else direct[3],
        }

    # 2. Check manifest entry matching index (only if present)
    if manifest_json and manifest_json != "[]":
        try:
            entries = json.loads(manifest_json)
            if isinstance(entries, list):
                entry = next((e for e in entries if isinstance(e, dict) and e.get("index") == content_index), None)
                if entry:
                    avail = entry.get("availability", "ready")
                    if avail in {"available", None, ""}:
                        avail = "ready"
                    child_id = entry.get("child_id")
                    if child_id:
                        ch = raw_conn.execute(
                            "SELECT absolute_path, mime_type, availability FROM items WHERE id = ?",
                            (int(child_id),),
                        ).fetchone()
                        if ch and ch[0] and os.path.isfile(ch[0]):
                            ch_avail = "ready" if ch[2] in {"ready", "available", None, ""} else ch[2]
                            return {"path": os.path.abspath(ch[0]), "mime_type": ch[1] or entry.get("mime_type"), "availability": ch_avail}
                    rel = entry.get("relative_path", "")
                    if rel and col_path:
                        col_root = os.path.abspath(col_path)
                        cand = os.path.abspath(os.path.join(col_root, rel))
                        if not os.path.isfile(cand):
                            stripped = re.sub(r"^extracted/[^/]+/", "", rel)
                            alt = os.path.abspath(os.path.join(col_root, stripped))
                            if os.path.isfile(alt):
                                cand = alt
                        if os.path.commonpath([col_root, cand]) == col_root and os.path.isfile(cand):
                            return {"path": cand, "mime_type": entry.get("mime_type"), "availability": avail}
        except (TypeError, ValueError):
            pass

    # 3. Positional fallback over sorted subtree children (SQL OFFSET 1 row!)
    if content_index >= 0:
        row = raw_conn.execute(
            """
            WITH RECURSIVE sub(id) AS (
                SELECT ?
                UNION ALL
                SELECT i.id FROM items i JOIN sub s ON i.parent_id = s.id
                WHERE i.type IN ('folder', 'collection')
            )
            SELECT i.absolute_path, i.mime_type, i.availability
            FROM items i
            WHERE i.parent_id IN (SELECT id FROM sub)
              AND i.type NOT IN ('folder', 'collection')
            ORDER BY i.absolute_path, i.id
            LIMIT 1 OFFSET ?
            """,
            (int(col_id), int(content_index)),
        ).fetchone()
        if row and row[0] and os.path.isfile(row[0]):
            return {
                "path": os.path.abspath(row[0]),
                "mime_type": row[1],
                "availability": "ready" if row[2] in {"ready", "available", None, ""} else row[2],
            }
    return None


def _vault_store_map(raw_conn) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for v in _load_vaults_raw(raw_conn):
        result[int(v["id"])] = v
    return result


def _relative_to_vault(abs_path: str, storage_mode: str, store_path: str | None) -> str | None:
    if not abs_path or not store_path or storage_mode != "managed":
        return None
    try:
        return str(Path(abs_path).resolve().relative_to(Path(store_path).resolve())).replace("\\", "/")
    except ValueError:
        return None


def _parse_csv_list(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def query_catalog(
    db: Session,
    *,
    vault_id: int | None = None,
    parent_id: int | None = None,
    root_only: bool = False,
    subtree_of: int | None = None,
    q: str = "",
    item_types: str | list[str] | None = None,
    tags: str | list[str] | None = None,
    any_tags: str | list[str] | None = None,
    exclude_tags: str | list[str] | None = None,
    untagged: bool = False,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    key: str | None = None,
    is_loop: bool | None = None,
    storage_mode: str | None = None,
    availability: str | None = None,
    ext: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    duplicates: bool = False,
    sort: str = "path",
    order: str = "asc",
    limit: int = 50,
    offset: int = 0,
    fields: str = "compact",
) -> dict[str, Any]:
    """Zero-ORM filtered catalog query backed by SQLite + FTS5."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    rev = get_library_rev(raw_conn)

    safe_limit = max(1, min(int(limit), 1000))
    safe_offset = max(0, int(offset))

    ctes: list[str] = []
    cte_params: list[Any] = []
    clauses: list[str] = ["1 = 1"]
    params: list[Any] = []

    needle = (q or "").strip()
    if needle:
        fts_vault_id = None if (parent_id is not None or subtree_of is not None) else vault_id
        matched_ids, _roots = search_fts_item_ids(db, needle, vault_id=fts_vault_id, limit=50000)
        if not matched_ids:
            return {
                "rev": rev,
                "total": 0,
                "returned": 0,
                "offset": safe_offset,
                "truncated": False,
                "items": [],
            }
        ph = ",".join("?" for _ in matched_ids)
        clauses.append(f"i.id IN ({ph})")
        params.extend(matched_ids)

    if parent_id is not None:
        vis_sql = link_kinds.visible_membership_sql("r")
        if vault_id is not None:
            clauses.append(
                "((i.parent_id = ? AND i.vault_id = ?) OR EXISTS ("
                "SELECT 1 FROM item_references r JOIN items rf ON rf.id = r.context_id "
                f"WHERE r.context_id = ? AND rf.vault_id = ? AND r.to_item_id = i.id AND {vis_sql}))"
            )
            params.extend([int(parent_id), int(vault_id), int(parent_id), int(vault_id)])
        else:
            clauses.append(
                "(i.parent_id = ? OR EXISTS ("
                "SELECT 1 FROM item_references r "
                f"WHERE r.context_id = ? AND r.to_item_id = i.id AND {vis_sql}))"
            )
            params.extend([int(parent_id), int(parent_id)])
    elif root_only:
        if vault_id is not None:
            clauses.append("i.vault_id = ?")
            params.append(int(vault_id))
        clauses.append("i.parent_id IS NULL")
    elif subtree_of is None and vault_id is not None:
        clauses.append("i.vault_id = ?")
        params.append(int(vault_id))
    if subtree_of is not None:
        vis_sql = link_kinds.visible_membership_sql("r")
        ctes.append(
            """
            sub(id) AS (
                SELECT ?
                UNION ALL
                SELECT ch.id FROM items ch JOIN sub s ON ch.parent_id = s.id
            )
            """
        )
        cte_params.append(int(subtree_of))
        clauses.append(
            "(i.parent_id IN (SELECT id FROM sub) OR EXISTS ("
            "SELECT 1 FROM item_references r "
            f"WHERE r.context_id IN (SELECT id FROM sub) AND r.to_item_id = i.id AND {vis_sql}))"
        )

    type_list = _parse_csv_list(item_types)
    if type_list:
        type_conds: list[str] = []
        for t in type_list:
            t_low = t.lower()
            if t_low == "sample_pack":
                type_conds.append(
                    "(i.type IN ('folder', 'collection') AND i.metadata_json LIKE '%\"profile_id\"%' AND i.metadata_json LIKE '%\"sample_pack\"%')"
                )
            else:
                type_conds.append("LOWER(i.type) = ?")
                params.append(t_low)
        clauses.append("(" + " OR ".join(type_conds) + ")")

    for tg in _parse_csv_list(tags):
        clauses.append(
            "EXISTS (SELECT 1 FROM item_tags it JOIN tags t ON t.id = it.tag_id "
            "WHERE it.item_id = i.id AND LOWER(t.name) = LOWER(?))"
        )
        params.append(tg)

    any_tag_list = _parse_csv_list(any_tags)
    if any_tag_list:
        ph = ",".join("LOWER(?)" for _ in any_tag_list)
        clauses.append(
            f"EXISTS (SELECT 1 FROM item_tags it JOIN tags t ON t.id = it.tag_id "
            f"WHERE it.item_id = i.id AND LOWER(t.name) IN ({ph}))"
        )
        params.extend(any_tag_list)

    for tg in _parse_csv_list(exclude_tags):
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM item_tags it JOIN tags t ON t.id = it.tag_id "
            "WHERE it.item_id = i.id AND LOWER(t.name) = LOWER(?))"
        )
        params.append(tg)

    if untagged:
        clauses.append("NOT EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id)")

    if bpm_min is not None:
        clauses.append("COALESCE(s.bpm, m.bpm, mt.bpm) >= ?")
        params.append(float(bpm_min))
    if bpm_max is not None:
        clauses.append("COALESCE(s.bpm, m.bpm, mt.bpm) <= ?")
        params.append(float(bpm_max))
    if key:
        clauses.append("LOWER(COALESCE(s.key, m.key, mt.key, '')) = LOWER(?)")
        params.append(key.strip())
    if is_loop is not None:
        clauses.append("COALESCE(s.is_loop, 0) = ?")
        params.append(1 if is_loop else 0)
    if storage_mode:
        clauses.append("i.storage_mode = ?")
        params.append(storage_mode.strip())
    if availability:
        if availability.strip() == "ready":
            clauses.append("(i.availability IN ('ready', 'available') OR i.availability IS NULL)")
        else:
            clauses.append("i.availability = ?")
            params.append(availability.strip())
    if ext:
        clean_ext = ext.strip().lower().lstrip(".")
        if clean_ext:
            clauses.append("LOWER(i.absolute_path) LIKE ?")
            params.append(f"%.{clean_ext}")
    if min_size is not None:
        clauses.append("COALESCE(i.size_bytes, 0) >= ?")
        params.append(int(min_size))
    if max_size is not None:
        clauses.append("COALESCE(i.size_bytes, 0) <= ?")
        params.append(int(max_size))
    if duplicates:
        clauses.append(
            "i.file_hash IS NOT NULL AND i.file_hash != '' AND i.file_hash IN ("
            "SELECT file_hash FROM items WHERE file_hash IS NOT NULL AND file_hash != '' "
            "GROUP BY file_hash HAVING COUNT(*) > 1)"
        )

    cte_sql = ("WITH RECURSIVE " + ", ".join(ctes) + " ") if ctes else ""
    joins_sql = """
        FROM items i
        LEFT JOIN sample_items s ON s.id = i.id
        LEFT JOIN track_items t ON t.id = i.id
        LEFT JOIN midi_items m ON m.id = i.id
        LEFT JOIN multitrack_items mt ON mt.id = i.id
        LEFT JOIN collection_items c ON c.id = i.id
        LEFT JOIN project_items p ON p.id = i.id
    """
    where_sql = "WHERE " + " AND ".join(clauses)
    all_params = tuple(cte_params + params)

    total = int(
        raw_conn.execute(f"{cte_sql}SELECT COUNT(*) {joins_sql} {where_sql}", all_params).fetchone()[0]
    )

    dir_sql = "DESC" if str(order).lower() == "desc" else "ASC"
    sort_map = {
        "id": f"i.id {dir_sql}",
        "path": f"LOWER(i.absolute_path) {dir_sql}, i.id {dir_sql}",
        "name": f"LOWER(COALESCE(c.title, i.absolute_path)) {dir_sql}, i.id {dir_sql}",
        "updated": f"i.updated_at {dir_sql}, i.id {dir_sql}",
        "size": f"COALESCE(i.size_bytes, 0) {dir_sql}, i.id {dir_sql}",
        "bpm": f"COALESCE(s.bpm, m.bpm, mt.bpm, 0) {dir_sql}, i.id {dir_sql}",
    }
    order_sql = sort_map.get(str(sort).lower(), sort_map["path"])

    id_rows = raw_conn.execute(
        f"{cte_sql}SELECT i.id {joins_sql} {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        all_params + (safe_limit, safe_offset),
    ).fetchall()
    page_ids = [int(r[0]) for r in id_rows]
    if not page_ids:
        return {
            "rev": rev,
            "total": total,
            "returned": 0,
            "offset": safe_offset,
            "truncated": False,
            "items": [],
        }

    ph = ",".join("?" for _ in page_ids)
    packed_rows = _pack_item_rows(raw_conn, where_sql=f"WHERE i.id IN ({ph})", params=tuple(page_ids))
    packed_by_id = {int(r[0]): r for r in packed_rows}
    tags_map = {str(r[0]): r[1] for r in raw_conn.execute("SELECT id, name FROM tags").fetchall()}
    vault_map = _vault_store_map(raw_conn)

    # Identify items surfaced via visible folder link rather than direct ownership
    def _safe_json_dict(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    alias_info_by_item: dict[int, tuple[int, int, str | None]] = {}
    subtree_folder_ids: set[int] = set()
    if parent_id is not None:
        vis_plain = link_kinds.visible_membership_sql("")
        for ref_id, ctx_id, to_id, meta_raw in raw_conn.execute(
            f"SELECT id, context_id, to_item_id, metadata_json FROM item_references "
            f"WHERE context_id = ? AND {vis_plain} AND to_item_id IN ({ph})",
            (int(parent_id), *page_ids),
        ).fetchall():
            meta = _safe_json_dict(meta_raw)
            role = meta.get("role")
            alias_info_by_item.setdefault(int(to_id), (int(ref_id), int(ctx_id), role))
    elif subtree_of is not None:
        subtree_folder_ids = {
            int(r[0])
            for r in raw_conn.execute(
                """
                WITH RECURSIVE sub(id) AS (
                    SELECT ?
                    UNION ALL
                    SELECT ch.id FROM items ch JOIN sub s ON ch.parent_id = s.id
                )
                SELECT id FROM sub
                """,
                (int(subtree_of),),
            ).fetchall()
        }
        if subtree_folder_ids:
            vis_r = link_kinds.visible_membership_sql("r")
            for ref_id, ctx_id, to_id, meta_raw in raw_conn.execute(
                f"""
                WITH RECURSIVE sub(id) AS (
                    SELECT ?
                    UNION ALL
                    SELECT ch.id FROM items ch JOIN sub s ON ch.parent_id = s.id
                )
                SELECT r.id, r.context_id, r.to_item_id, r.metadata_json
                FROM item_references r
                WHERE r.context_id IN (SELECT id FROM sub)
                  AND {vis_r}
                  AND r.to_item_id IN ({ph})
                """,
                (int(subtree_of), *page_ids),
            ).fetchall():
                meta = _safe_json_dict(meta_raw)
                role = meta.get("role")
                alias_info_by_item.setdefault(int(to_id), (int(ref_id), int(ctx_id), role))

    items_out: list[dict[str, Any]] = []
    raw_fields = str(fields or "compact").strip()
    raw_fields_low = raw_fields.lower()
    requested_fields: list[str] | None = None
    if raw_fields_low not in ("", "compact", "full"):
        requested_fields = [f.strip() for f in raw_fields.split(",") if f.strip()]
    full_only_keys = {
        "updated_at", "source_kind", "source_path", "project_kind",
        "editor_engine", "content_count", "audio_metadata", "extra",
    }
    include_full = raw_fields_low == "full" or bool(requested_fields and full_only_keys.intersection(requested_fields))
    for iid in page_ids:
        row = packed_by_id.get(iid)
        if not row:
            continue
        vid = int(row[1])
        vinfo = vault_map.get(vid, {})
        storage_m = row[8] or "managed"
        abs_p = row[5] or ""
        rel_p = _relative_to_vault(abs_p, storage_m, vinfo.get("path"))
        tag_names = [tags_map[str(tid)] for tid in (row[20] or []) if str(tid) in tags_map]
        eff_type = row[3]
        if eff_type in {"folder", "collection"} and (row[22] or {}).get("profile_id") == "sample_pack":
            eff_type = "sample_pack"
        item_parent_id = int(row[2]) if row[2] is not None else None
        is_alias_entry = False
        alias_meta = alias_info_by_item.get(iid)
        if alias_meta is not None:
            if parent_id is not None and item_parent_id != int(parent_id):
                is_alias_entry = True
            elif subtree_of is not None and (item_parent_id is None or item_parent_id not in subtree_folder_ids):
                is_alias_entry = True
        item_dict: dict[str, Any] = {
            "id": iid,
            "vault_id": vid,
            "vault": vinfo.get("storage_key"),
            "parent_id": item_parent_id,
            "type": eff_type,
            "title": row[4],
            "relative_path": rel_p,
            "path": abs_p,
            "storage_mode": storage_m,
            "availability": row[9],
            "size_bytes": row[6],
            "bpm": row[11],
            "key": row[12],
            "is_loop": row[13],
            "duration_seconds": row[14],
            "tags": tag_names,
        }
        if is_alias_entry and alias_meta is not None:
            item_dict["is_alias"] = True
            item_dict["is_link"] = True
            item_dict["link_role"] = alias_meta[2]
            item_dict["reference_id"] = alias_meta[0]
            item_dict["alias_folder_id"] = alias_meta[1]
        if include_full:
            item_dict["updated_at"] = row[10]
            item_dict["source_kind"] = row[15]
            item_dict["source_path"] = row[16]
            item_dict["project_kind"] = row[17]
            item_dict["editor_engine"] = row[18]
            item_dict["content_count"] = row[19]
            item_dict["audio_metadata"] = row[21]
            item_dict["extra"] = row[22]
        if requested_fields is not None:
            item_dict = {k: item_dict.get(k) for k in requested_fields if k in item_dict or k in full_only_keys}
        items_out.append(item_dict)

    return {
        "rev": rev,
        "total": total,
        "returned": len(items_out),
        "offset": safe_offset,
        "truncated": (safe_offset + len(items_out)) < total,
        "items": items_out,
    }


def build_catalog_tree(
    db: Session,
    *,
    vault_id: int | None = None,
    root_item_id: int | None = None,
    depth: int = 3,
) -> dict[str, Any]:
    """Return a compact folder hierarchy with per-folder counts and type breakdowns."""
    raw_conn = unwrap_raw_connection(db)
    catalog_runtime.ensure_schema(raw_conn)
    rev = get_library_rev(raw_conn)
    max_depth = max(0, min(int(depth), 12))

    vault_map = _vault_store_map(raw_conn)
    if root_item_id is not None and vault_id is None:
        r_row = raw_conn.execute("SELECT vault_id FROM items WHERE id = ?", (int(root_item_id),)).fetchone()
        if r_row:
            vault_id = int(r_row[0])

    where_sql = "WHERE i.vault_id = ?" if vault_id is not None else ""
    params = (int(vault_id),) if vault_id is not None else ()
    rows = raw_conn.execute(
        f"""
        SELECT i.id, i.vault_id, i.parent_id, i.type, i.absolute_path, i.size_bytes,
               i.storage_mode, i.metadata_json, c.title
        FROM items i
        LEFT JOIN collection_items c ON c.id = i.id
        {where_sql}
        """,
        params,
    ).fetchall()

    container_types = {"folder", "collection", "multitrack", "zoom_h4", "project"}
    nodes: dict[int, dict[str, Any]] = {}
    children_folders: dict[tuple[int, int | None], list[int]] = {}
    direct_leaf_stats: dict[tuple[int, int | None], dict[str, Any]] = {}
    vault_unique_stats: dict[int, dict[str, Any]] = {}

    def _stats_slot(vid: int, pid: int | None) -> dict[str, Any]:
        key = (vid, pid)
        if key not in direct_leaf_stats:
            direct_leaf_stats[key] = {"count": 0, "alias_count": 0, "bytes": 0, "types": {}}
        return direct_leaf_stats[key]

    def _vault_slot(vid: int) -> dict[str, Any]:
        if vid not in vault_unique_stats:
            vault_unique_stats[vid] = {"count": 0, "bytes": 0, "types": {}}
        return vault_unique_stats[vid]

    for iid, vid, pid, itype, abs_p, size_b, smode, meta_j, col_title in rows:
        vid = int(vid)
        pid_int = int(pid) if pid is not None else None
        is_container = (itype in container_types) or ('"is_folder": true' in (meta_j or "").lower())
        if is_container:
            vstore = vault_map.get(vid, {}).get("path")
            title = col_title or os.path.basename((abs_p or "").rstrip("/\\")) or f"Folder {iid}"
            eff_type = itype or "folder"
            if eff_type in {"folder", "collection"} and meta_j and '"sample_pack"' in meta_j:
                eff_type = "sample_pack"
            nodes[int(iid)] = {
                "id": int(iid),
                "vault_id": vid,
                "parent_id": pid_int,
                "type": eff_type,
                "title": title,
                "relative_path": _relative_to_vault(abs_p or "", smode or "managed", vstore),
                "path": abs_p or "",
                "storage_mode": smode or "managed",
            }
            children_folders.setdefault((vid, pid_int), []).append(int(iid))
        else:
            slot = _stats_slot(vid, pid_int)
            slot["count"] += 1
            slot["bytes"] += int(size_b or 0)
            t_key = itype or "item"
            slot["types"][t_key] = slot["types"].get(t_key, 0) + 1

            vslot = _vault_slot(vid)
            vslot["count"] += 1
            vslot["bytes"] += int(size_b or 0)
            vslot["types"][t_key] = vslot["types"].get(t_key, 0) + 1

    # Include visible virtual-folder link memberships in folder counts/breakdowns
    alias_where = "AND f.vault_id = ?" if vault_id is not None else ""
    alias_params = (int(vault_id),) if vault_id is not None else ()
    vis_r = link_kinds.visible_membership_sql("r")
    alias_rows = raw_conn.execute(
        f"""
        SELECT r.context_id, i.type, i.size_bytes
        FROM item_references r
        JOIN items f ON f.id = r.context_id
        JOIN items i ON i.id = r.to_item_id
        WHERE {vis_r}
          AND (i.parent_id IS NULL OR i.parent_id != r.context_id)
          {alias_where}
        """,
        alias_params,
    ).fetchall()
    for ctx_id, itype, size_b in alias_rows:
        fid = int(ctx_id)
        fnode = nodes.get(fid)
        if not fnode:
            continue
        slot = _stats_slot(fnode["vault_id"], fid)
        slot["count"] += 1
        slot["alias_count"] += 1
        slot["bytes"] += int(size_b or 0)
        t_key = itype or "item"
        slot["types"][t_key] = slot["types"].get(t_key, 0) + 1

    memo_totals: dict[int, tuple[int, int, int, dict[str, int]]] = {}

    def _agg_folder(fid: int) -> tuple[int, int, int, dict[str, int]]:
        if fid in memo_totals:
            return memo_totals[fid]
        node = nodes[fid]
        slot = direct_leaf_stats.get((node["vault_id"], fid)) or {"count": 0, "alias_count": 0, "bytes": 0, "types": {}}
        total_items = slot["count"]
        total_aliases = slot["alias_count"]
        total_bytes = slot["bytes"]
        type_counts = dict(slot["types"])
        for child_fid in children_folders.get((node["vault_id"], fid), []):
            c_items, c_aliases, c_bytes, c_types = _agg_folder(child_fid)
            total_items += c_items
            total_aliases += c_aliases
            total_bytes += c_bytes
            for tk, tv in c_types.items():
                type_counts[tk] = type_counts.get(tk, 0) + tv
        memo_totals[fid] = (total_items, total_aliases, total_bytes, type_counts)
        return memo_totals[fid]

    def _build_folder_node(fid: int, current_depth: int) -> dict[str, Any]:
        node = nodes[fid]
        slot = direct_leaf_stats.get((node["vault_id"], fid)) or {"count": 0, "alias_count": 0, "bytes": 0, "types": {}}
        total_items, total_aliases, total_bytes, type_counts = _agg_folder(fid)
        sub_ids = sorted(
            children_folders.get((node["vault_id"], fid), []),
            key=lambda x: (nodes[x]["title"] or "").lower(),
        )
        out = {
            **node,
            "direct_items": slot["count"],
            "direct_aliases": slot["alias_count"],
            "subfolder_count": len(sub_ids),
            "total_items": total_items,
            "total_aliases": total_aliases,
            "total_bytes": total_bytes,
            "type_counts": type_counts,
        }
        if current_depth < max_depth:
            out["children"] = [_build_folder_node(cid, current_depth + 1) for cid in sub_ids]
        return out

    if root_item_id is not None:
        if int(root_item_id) not in nodes:
            raise LookupError("Folder not found")
        return {
            "rev": rev,
            "depth": max_depth,
            "root": _build_folder_node(int(root_item_id), 0),
        }

    vaults_out: list[dict[str, Any]] = []
    target_vaults = (
        [vault_map[int(vault_id)]]
        if vault_id is not None and int(vault_id) in vault_map
        else list(vault_map.values())
    )
    for v in target_vaults:
        vid = int(v["id"])
        root_slot = direct_leaf_stats.get((vid, None)) or {"count": 0, "alias_count": 0, "bytes": 0, "types": {}}
        v_unique = vault_unique_stats.get(vid) or {"count": 0, "bytes": 0, "types": {}}
        root_fids = sorted(
            children_folders.get((vid, None), []),
            key=lambda x: (nodes[x]["title"] or "").lower(),
        )
        v_entry: dict[str, Any] = {
            "vault_id": vid,
            "name": v["name"],
            "storage_key": v["storage_key"],
            "online": v["online"],
            "direct_items": root_slot["count"],
            "total_items": v_unique["count"],
            "total_bytes": v_unique["bytes"],
            "type_counts": dict(v_unique["types"]),
            "folders": [_build_folder_node(fid, 1) for fid in root_fids] if max_depth >= 1 else [],
        }
        vaults_out.append(v_entry)

    return {"rev": rev, "depth": max_depth, "vaults": vaults_out}


def execute_batch(
    db: Session,
    operations: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    actor: str = "cli",
) -> dict[str, Any]:
    """Validate and execute a multi-step folder/metadata routine atomically with $ref support."""
    import uuid
    from . import crud, history_service, models, portable_vaults, project_service, schemas, trash_service, vaults
    from .routers import items as items_router

    if not isinstance(operations, list) or not operations:
        raise ValueError("Batch requires a non-empty list of operations")

    refs: dict[str, Any] = {}
    planned: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _resolve_ref(val: Any) -> Any:
        if isinstance(val, str) and val.startswith("$"):
            if val not in refs:
                raise ValueError(f"Unresolved batch symbolic ref '{val}'")
            return refs[val]
        return val

    def _resolve_id_list(vals: Any) -> list[int]:
        out: list[int] = []
        for v in (vals or []):
            resolved = _resolve_ref(v)
            if isinstance(resolved, str) and resolved.startswith("<new:"):
                raise ValueError("Symbolic folder ref cannot be used as numeric ID here")
            out.append(int(resolved))
        return out

    if dry_run:
        for idx, step in enumerate(operations):
            op = (step.get("op") or "").strip().lower()
            if not op:
                raise ValueError(f"Step {idx}: missing 'op'")
            if op == "mkdir":
                name = (step.get("name") or "").strip()
                if not name:
                    raise ValueError(f"Step {idx} mkdir: missing 'name'")
                pid = _resolve_ref(step.get("parent_id"))
                vid = step.get("vault_id")
                if pid is not None and not (isinstance(pid, str) and pid.startswith("<new:")):
                    parent = db.query(models.FolderItem).filter(models.FolderItem.id == int(pid)).first()
                    if not parent:
                        raise LookupError(f"Step {idx} mkdir: parent folder {pid} not found")
                    portable_vaults.ensure_vault_online(db, parent.vault_id)
                elif vid is not None:
                    v = vaults.get_vault(db, int(vid))
                    if not v:
                        raise LookupError(f"Step {idx} mkdir: vault {vid} not found")
                    portable_vaults.ensure_vault_online(db, v)
                ref_name = step.get("ref")
                if ref_name:
                    refs[str(ref_name)] = f"<new:{name}>"
                planned.append({"step": idx, "op": "mkdir", "name": name, "parent_id": pid, "vault_id": vid, "ref": ref_name})
            elif op in {"move", "copy", "reference"}:
                raw_ids = [_resolve_ref(x) for x in (step.get("item_ids") or [])]
                if not raw_ids:
                    raise ValueError(f"Step {idx} {op}: empty item_ids")
                numeric_ids = [int(x) for x in raw_ids if not (isinstance(x, str) and x.startswith("<new:"))]
                if numeric_ids:
                    found = {r[0] for r in db.query(models.Item.id).filter(models.Item.id.in_(numeric_ids)).all()}
                    missing = [x for x in numeric_ids if x not in found]
                    if missing:
                        raise LookupError(f"Step {idx} {op}: missing items {missing}")
                tfid = _resolve_ref(step.get("target_folder_id"))
                tvid = step.get("target_vault_id")
                if tfid is not None:
                    if not (isinstance(tfid, str) and tfid.startswith("<new:")):
                        tf = db.query(models.FolderItem).filter(models.FolderItem.id == int(tfid)).first()
                        if not tf:
                            raise LookupError(f"Step {idx} {op}: target folder {tfid} not found")
                        portable_vaults.ensure_vault_online(db, tf.vault_id)
                elif tvid is not None:
                    v = vaults.get_vault(db, int(tvid))
                    if not v:
                        raise LookupError(f"Step {idx} {op}: target vault {tvid} not found")
                    portable_vaults.ensure_vault_online(db, v)
                else:
                    raise ValueError(f"Step {idx} {op}: specify target_folder_id or target_vault_id")
                planned.append({"step": idx, "op": op, "count": len(raw_ids), "target_folder_id": tfid, "target_vault_id": tvid})
            elif op == "unreference":
                raw_ids = [_resolve_ref(x) for x in (step.get("item_ids") or [])]
                if not raw_ids:
                    raise ValueError(f"Step {idx} unreference: empty item_ids")
                tfid = _resolve_ref(step.get("target_folder_id"))
                if tfid is None:
                    raise ValueError(f"Step {idx} unreference: missing target_folder_id")
                if not (isinstance(tfid, str) and tfid.startswith("<new:")):
                    tf = db.query(models.FolderItem).filter(models.FolderItem.id == int(tfid)).first()
                    if not tf:
                        raise LookupError(f"Step {idx} unreference: target folder {tfid} not found")
                planned.append({"step": idx, "op": "unreference", "count": len(raw_ids), "target_folder_id": tfid})
            elif op == "rename":
                iid = _resolve_ref(step.get("item_id"))
                name = (step.get("name") or "").strip()
                if not name:
                    raise ValueError(f"Step {idx} rename: missing 'name'")
                if not (isinstance(iid, str) and iid.startswith("<new:")):
                    item = crud.get_item(db, int(iid))
                    if not item:
                        raise LookupError(f"Step {idx} rename: item {iid} not found")
                    if getattr(item, "storage_mode", "managed") == "external_reference" and isinstance(item, models.FolderItem) and not step.get("title_only"):
                        raise ValueError(f"Step {idx} rename: external_reference folder cannot be renamed on disk without title_only=true")
                planned.append({"step": idx, "op": "rename", "item_id": iid, "name": name})
            elif op == "dissolve":
                fid = _resolve_ref(step.get("folder_id"))
                if not (isinstance(fid, str) and fid.startswith("<new:")):
                    folder = db.query(models.FolderItem).filter(models.FolderItem.id == int(fid)).first()
                    if not folder:
                        raise LookupError(f"Step {idx} dissolve: folder {fid} not found")
                planned.append({"step": idx, "op": "dissolve", "folder_id": fid})
            elif op in {"tag_add", "tag_remove", "tag_set", "patch", "collect", "trash"}:
                raw_ids = [_resolve_ref(x) for x in (step.get("item_ids") or [])]
                if not raw_ids:
                    raise ValueError(f"Step {idx} {op}: empty item_ids")
                numeric_ids = [int(x) for x in raw_ids if not (isinstance(x, str) and x.startswith("<new:"))]
                if numeric_ids:
                    found = {r[0] for r in db.query(models.Item.id).filter(models.Item.id.in_(numeric_ids)).all()}
                    missing = [x for x in numeric_ids if x not in found]
                    if missing:
                        raise LookupError(f"Step {idx} {op}: missing items {missing}")
                if op == "patch":
                    raw_fields_patch = dict(step.get("fields") or {})
                    if not raw_fields_patch:
                        raise ValueError(f"Step {idx} patch: no metadata fields provided")
                    try:
                        schemas.ItemUpdate(**raw_fields_patch)
                    except Exception as exc:
                        raise ValueError(f"Step {idx} patch: invalid fields ({exc})") from exc
                    planned.append({
                        "step": idx,
                        "op": op,
                        "count": len(raw_ids),
                        "item_ids": raw_ids,
                        "fields": sorted(raw_fields_patch.keys()),
                        "recursive": bool(step.get("recursive", False)),
                    })
                elif op in {"tag_add", "tag_remove", "tag_set"}:
                    planned.append({
                        "step": idx,
                        "op": op,
                        "count": len(raw_ids),
                        "item_ids": raw_ids,
                        "tags": list(step.get("tags") or []),
                        "recursive": bool(step.get("recursive", False)),
                    })
                else:
                    if op == "trash":
                        warnings.append(f"Step {idx}: {len(raw_ids)} item(s) will be moved to Virtual Trash (restorable)")
                    planned.append({"step": idx, "op": op, "count": len(raw_ids), "item_ids": raw_ids})
            elif op in {"playlist_add", "playlist_remove"}:
                pid = int(step["playlist_id"])
                if not crud.get_playlist(db, pid):
                    raise LookupError(f"Step {idx} {op}: playlist {pid} not found")
                raw_ids = [_resolve_ref(x) for x in (step.get("item_ids") or [])]
                planned.append({"step": idx, "op": op, "playlist_id": pid, "count": len(raw_ids)})
            else:
                raise ValueError(f"Step {idx}: unsupported batch op '{op}'")
        return {"dry_run": True, "ok": True, "planned": planned, "warnings": warnings}

    batch_id = uuid.uuid4().hex[:12]
    results: list[dict[str, Any]] = []
    undo_steps: list[dict[str, Any]] = []
    touched_vault_ids: set[int] = set()

    for idx, step in enumerate(operations):
        op = (step.get("op") or "").strip().lower()
        if op == "mkdir":
            raw_name = (step.get("name") or "").strip()
            vid = int(step["vault_id"]) if step.get("vault_id") is not None else None
            pid = _resolve_ref(step.get("parent_id"))
            pid_int = int(pid) if pid is not None else None
            if pid_int is None and vid is None:
                vid = vaults.ensure_default_vault(db).id
            parts = [p.strip() for p in raw_name.replace("\\", "/").split("/") if p.strip()] if step.get("parents") else [raw_name]
            curr_parent = pid_int
            last_folder = None
            for part in parts:
                if curr_parent is not None:
                    existing = db.query(models.FolderItem).filter(
                        models.FolderItem.parent_id == curr_parent,
                        models.FolderItem.title == part,
                    ).first()
                else:
                    existing = db.query(models.FolderItem).filter(
                        models.FolderItem.vault_id == vid,
                        models.FolderItem.parent_id.is_(None),
                        models.FolderItem.title == part,
                    ).first()
                if existing and step.get("parents"):
                    last_folder = existing
                    curr_parent = existing.id
                else:
                    last_folder = project_service.create_folder(db, name=part, vault_id=vid, parent_id=curr_parent)
                    curr_parent = last_folder.id
                    undo_steps.append({"op": "mkdir", "before": {}, "after": {"folder_id": last_folder.id}})
                touched_vault_ids.add(last_folder.vault_id)
            if step.get("ref") and last_folder is not None:
                refs[str(step["ref"])] = last_folder.id
            results.append({"step": idx, "op": "mkdir", "folder_id": last_folder.id if last_folder else None, "title": last_folder.title if last_folder else raw_name})

        elif op in {"move", "copy", "reference"}:
            item_ids = _resolve_id_list(step.get("item_ids"))
            tfid = _resolve_ref(step.get("target_folder_id"))
            tvid = step.get("target_vault_id")
            before_items = [
                {"id": it.id, "parent_id": it.parent_id, "vault_id": it.vault_id}
                for it in db.query(models.Item).filter(models.Item.id.in_(item_ids)).all()
            ]
            if tfid is not None:
                res = project_service.place_items(db, int(tfid), item_ids, mode=op)
                tf = db.query(models.Item).filter(models.Item.id == int(tfid)).first()
                if tf:
                    touched_vault_ids.add(tf.vault_id)
            else:
                res = vaults.place_items_in_vault(db, int(tvid), item_ids, mode=op)
                touched_vault_ids.add(int(tvid))
            if op == "move":
                undo_steps.append({"op": "move", "before": {"items": before_items}, "after": {"target_folder_id": tfid, "target_vault_id": tvid}})
            elif op == "reference":
                if tfid is not None:
                    created_refs = list(res.get("created_reference_ids") or [])
                    updated_refs = list(res.get("updated_reference_ids") or [])
                    updated_before = list(res.get("updated_references_before") or [])
                    if created_refs or updated_refs:
                        undo_steps.append({
                            "op": "reference",
                            "before": {"updated": updated_before} if updated_before else {},
                            "after": {
                                "target_folder_id": int(tfid),
                                "created_reference_ids": created_refs,
                                "updated_reference_ids": updated_refs,
                                "item_ids": item_ids,
                            },
                        })
                else:
                    created_items = list(res.get("created_item_ids") or [])
                    if created_items:
                        undo_steps.append({
                            "op": "reference",
                            "before": {},
                            "after": {
                                "target_vault_id": int(tvid),
                                "created_item_ids": created_items,
                                "item_ids": item_ids,
                            },
                        })
            results.append({"step": idx, "op": op, "result": res})

        elif op == "unreference":
            item_ids = _resolve_id_list(step.get("item_ids"))
            tfid = int(_resolve_ref(step.get("target_folder_id")))
            res = project_service.unreference_items(db, tfid, item_ids)
            tf = db.query(models.Item).filter(models.Item.id == tfid).first()
            if tf:
                touched_vault_ids.add(tf.vault_id)
            if res.get("removed_reference_ids"):
                undo_steps.append({
                    "op": "unreference",
                    "before": {
                        "target_folder_id": tfid,
                        "removed_item_ids": res.get("removed_item_ids", []),
                        "references": res.get("removed_references", []),
                    },
                    "after": {"target_folder_id": tfid, "removed_reference_ids": res["removed_reference_ids"]},
                })
            results.append({"step": idx, "op": "unreference", "result": res})

        elif op == "rename":
            iid = int(_resolve_ref(step.get("item_id")))
            new_name = (step.get("name") or "").strip()
            title_only = bool(step.get("title_only", False))
            item = crud.get_item(db, iid)
            if not item:
                raise LookupError(f"Item {iid} not found")
            prev_title = getattr(item, "title", None) or Path(item.absolute_path).name
            if isinstance(item, models.FolderItem):
                updated = project_service.rename_folder(db, iid, new_name, title_only=title_only)
            else:
                updated = items_router._apply_item_update(item, schemas.ItemUpdate(title=new_name), db)
            touched_vault_ids.add(updated.vault_id)
            undo_steps.append({
                "op": "rename",
                "before": {"item_id": iid, "title": prev_title},
                "after": {"title": new_name, "title_only": title_only},
            })
            results.append({"step": idx, "op": "rename", "item_id": iid, "title": new_name})

        elif op == "dissolve":
            fid = int(_resolve_ref(step.get("folder_id")))
            res = project_service.dissolve_folder(db, fid)
            results.append({"step": idx, "op": "dissolve", "result": res})

        elif op in {"tag_add", "tag_remove", "tag_set"}:
            item_ids = _resolve_id_list(step.get("item_ids"))
            tags = [str(t).strip() for t in (step.get("tags") or []) if str(t).strip()]
            recursive = bool(step.get("recursive", False))
            mode = op.replace("tag_", "")
            res = items_router.apply_bulk_tags(
                db,
                item_ids=item_ids,
                add=tags if mode == "add" else [],
                remove=tags if mode == "remove" else [],
                set_tags=tags if mode == "set" else None,
                recursive=recursive,
                actor=actor,
                record_history=False,
            )
            undo_steps.append({"op": "tag", "before": {"items": res["before"]}, "after": {"updated_ids": res["updated_ids"]}})
            touched_vault_ids.update(res["vault_ids"])
            results.append({"step": idx, "op": op, "updated_count": len(res["updated_ids"])})

        elif op == "patch":
            item_ids = _resolve_id_list(step.get("item_ids"))
            fields = dict(step.get("fields") or {})
            recursive = bool(step.get("recursive", False))
            res = items_router.apply_bulk_patch(
                db,
                item_ids=item_ids,
                fields=fields,
                recursive=recursive,
                actor=actor,
                record_history=False,
            )
            undo_steps.append({"op": "patch", "before": {"items": res["before"]}, "after": {"updated_ids": res["updated_ids"]}})
            touched_vault_ids.update(res["vault_ids"])
            results.append({"step": idx, "op": "patch", "updated_count": len(res["updated_ids"])})

        elif op == "collect":
            item_ids = _resolve_id_list(step.get("item_ids"))
            collected = vaults.collect_items_into_vault(db, item_ids)
            for it in collected:
                touched_vault_ids.add(it.vault_id)
            results.append({"step": idx, "op": "collect", "collected_count": len(collected)})

        elif op == "playlist_add":
            pid = int(step["playlist_id"])
            item_ids = _resolve_id_list(step.get("item_ids"))
            added = crud.add_playlist_items(db, pid, item_ids)
            results.append({"step": idx, "op": "playlist_add", "added_count": len(added)})

        elif op == "playlist_remove":
            pid = int(step["playlist_id"])
            item_ids = _resolve_id_list(step.get("item_ids"))
            removed = sum(1 for iid in item_ids if crud.remove_playlist_item(db, pid, iid))
            results.append({"step": idx, "op": "playlist_remove", "removed_count": removed})

        elif op == "trash":
            item_ids = _resolve_id_list(step.get("item_ids"))
            res = trash_service.trash_items(db, item_ids, actor=actor, record_history=False)
            trash_ids = [e["id"] for e in res["entries"]]
            for e in res["entries"]:
                touched_vault_ids.add(int(e["vault_id"]))
            undo_steps.append({"op": "trash", "before": {"item_ids": item_ids}, "after": {"trash_ids": trash_ids}})
            results.append({"step": idx, "op": "trash", "trashed_count": res["trashed_count"], "trash_ids": trash_ids})

        else:
            raise ValueError(f"Step {idx}: unsupported batch op '{op}'")

    primary_vid = next(iter(touched_vault_ids)) if len(touched_vault_ids) == 1 else None
    hist = history_service.record_op(
        db,
        op="batch",
        summary=f"Executed {len(operations)}-step batch routine",
        vault_id=primary_vid,
        actor=actor,
        batch_id=batch_id,
        before={"steps": undo_steps},
        after={"step_count": len(operations), "results": results},
    )
    raw_conn = unwrap_raw_connection(db)
    new_rev = get_library_rev(raw_conn)
    return {
        "dry_run": False,
        "ok": True,
        "rev": new_rev,
        "batch_id": batch_id,
        "history_op_id": hist.id,
        "results": results,
        "refs": refs,
    }
