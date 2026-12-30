"""Small, dependency-free entry point for inspecting and editing track metadata.

Deprecated: prefer ``gaia meta set`` (which targets GAIA :8001 with full
history, undo, revision, and actor tracking). This CLI is kept for existing
scripts and offline SQLite maintenance:

- When GAIA :8001 is reachable (and no explicit ``--database`` / ``--offline``
  override targets an offline DB), edits route through GAIA's HTTP API
  (``PATCH /items/{id}`` and ``POST /catalog/batch``) with ``X-Gaia-Actor``.
- In offline/direct SQLite mode, edits reproduce the same side effects inside
  the transaction: ``library_changelog`` / ``library_meta.library_rev`` bump,
  reversible ``vault_history`` (``op="patch"``) audit row, and ``GAIA_ACTOR``
  attribution.

Examples, run from the repository root::

    python -m gaia.metadata_cli list --query "artist or title"
    python -m gaia.metadata_cli show 42
    python -m gaia.metadata_cli set 42 release_year=1997 album="Archive Session"
    python -m gaia.metadata_cli apply metadata-changes.json --dry-run

The ``apply`` file is a JSON array of objects with an ``item_id`` or exact
``path`` and either a nested ``changes`` object or metadata fields beside the
selector. All changes are validated before the transaction is committed.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Iterable
import urllib.error
import urllib.parse
import urllib.request


TRACK_METADATA_FIELDS = (
    "title",
    "author",
    "album",
    "album_artist",
    "release_year",
    "genre",
    "track_number",
    "disc_number",
    "comment",
)
INTEGER_FIELDS = {"release_year", "track_number", "disc_number"}


class MetadataEditError(ValueError):
    pass


def resolve_actor(actor: str | None = None) -> str:
    raw = (actor or os.environ.get("GAIA_ACTOR") or "cli").strip()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_", ".", ":")).strip()
    return cleaned[:48] or "cli"


def _schema_tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _items_has_vault_id(connection: sqlite3.Connection) -> bool:
    return any(row[1] == "vault_id" for row in connection.execute("PRAGMA table_info(items)").fetchall())


def _has_items_update_rev_trigger(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='items' AND name='trg_gaia_rev_items_au'"
    ).fetchone()
    return row is not None


def _bump_library_rev_if_needed(
    connection: sqlite3.Connection,
    item_id: int,
    vault_id: int | None,
) -> int:
    """Ensure library_changelog / library_meta.library_rev advance even when SQLite triggers are absent."""
    tables = _schema_tables(connection)
    if not _has_items_update_rev_trigger(connection):
        cur_rev = 0
        if "library_meta" in tables:
            cur_row = connection.execute("SELECT value FROM library_meta WHERE key = 'library_rev'").fetchone()
            if cur_row is not None:
                try:
                    cur_rev = int(cur_row[0])
                except (TypeError, ValueError):
                    cur_rev = 0
        changelog_rev = 0
        if "library_changelog" in tables:
            cur = connection.execute(
                "INSERT INTO library_changelog(entity, entity_id, op, vault_id) VALUES ('item', ?, 'upsert', ?)",
                (item_id, vault_id),
            )
            changelog_rev = int(cur.lastrowid or 0)
        if "library_meta" in tables:
            new_rev = max(cur_rev + 1, changelog_rev)
            connection.execute(
                "INSERT OR REPLACE INTO library_meta(key, value) VALUES ('library_rev', ?)",
                (str(new_rev),),
            )
    if "library_meta" in tables:
        row = connection.execute("SELECT value FROM library_meta WHERE key = 'library_rev'").fetchone()
        if row is not None:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                return 0
    return 0


def _record_sqlite_history_patch(
    connection: sqlite3.Connection,
    *,
    before_items: list[dict[str, Any]],
    updated_ids: list[int],
    changed_fields: list[str],
    vault_ids: set[int | None],
    actor: str,
) -> int | None:
    """Write a reversible op='patch' row to vault_history matching gaia.history_service.record_op."""
    tables = _schema_tables(connection)
    if "vault_history" not in tables or not updated_ids:
        return None
    non_null_vids = {v for v in vault_ids if v is not None}
    primary_vid = next(iter(non_null_vids)) if len(non_null_vids) == 1 else None
    rev = 0
    if "library_meta" in tables:
        rev_row = connection.execute("SELECT value FROM library_meta WHERE key = 'library_rev'").fetchone()
        if rev_row is not None:
            try:
                rev = int(rev_row[0])
            except (TypeError, ValueError):
                rev = 0
    fields_sorted = sorted(set(changed_fields))
    if len(updated_ids) == 1:
        summary = f"Updated {', '.join(fields_sorted)} on item #{updated_ids[0]}"
    else:
        summary = f"Updated {', '.join(fields_sorted)} on {len(updated_ids)} item(s)"
    ts = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")
    before_payload = {"items": before_items}
    after_payload = {"updated_ids": updated_ids, "fields": fields_sorted}
    cursor = connection.execute(
        """
        INSERT INTO vault_history
            (ts, vault_id, rev, actor, op, batch_id, summary, before_json, after_json, undone_at)
        VALUES (?, ?, ?, ?, 'patch', NULL, ?, ?, ?, NULL)
        """,
        (
            ts,
            primary_vid,
            rev,
            actor[:48],
            summary[:500],
            json.dumps(before_payload, ensure_ascii=False, separators=(",", ":"), default=str),
            json.dumps(after_payload, ensure_ascii=False, separators=(",", ":"), default=str),
        ),
    )
    return int(cursor.lastrowid) if cursor.lastrowid is not None else None


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATABASE_PATH = (_PROJECT_ROOT / "gaia.db").resolve()


def database_path(value: str | None = None) -> Path:
    configured = (value or os.environ.get("GAIA_DATABASE_URL") or "").strip()
    if not configured:
        return DEFAULT_DATABASE_PATH
    if configured.startswith("sqlite:///"):
        configured = configured.removeprefix("sqlite:///").split("?", 1)[0]
    elif "://" in configured:
        raise MetadataEditError("The metadata CLI currently supports GAIA's SQLite database only")
    return Path(configured).expanduser().resolve()


def connect(value: str | None = None) -> sqlite3.Connection:
    path = database_path(value)
    if not path.is_file():
        raise MetadataEditError(f"GAIA database not found: {path}")
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def _attributes(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        value = {}
    return value if isinstance(value, dict) else {}


def _record(row: sqlite3.Row) -> dict[str, Any]:
    attributes = _attributes(row)
    metadata = attributes.get("audio_metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    return {
        "item_id": row["id"],
        "type": row["type"],
        "path": row["absolute_path"],
        **{field: metadata.get(field) for field in TRACK_METADATA_FIELDS},
    }


def _find_item(connection: sqlite3.Connection, selector: int | str) -> sqlite3.Row:
    selector_text = str(selector).strip()
    cols = "id, type, absolute_path, metadata_json, vault_id" if _items_has_vault_id(connection) else "id, type, absolute_path, metadata_json"
    if selector_text.isdigit():
        row = connection.execute(
            f"SELECT {cols} FROM items WHERE id = ?",
            (int(selector_text),),
        ).fetchone()
    else:
        row = connection.execute(
            f"SELECT {cols} FROM items WHERE absolute_path = ?",
            (str(Path(selector_text).expanduser().resolve()),),
        ).fetchone()
    if row is None:
        raise MetadataEditError(f"No GAIA item matches {selector!r}")
    if row["type"] != "track":
        raise MetadataEditError(f"GAIA item {row['id']} is {row['type']!r}, not a track")
    return row


def list_tracks(connection: sqlite3.Connection, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
    limit = min(1000, max(1, int(limit)))
    if query.strip():
        pattern = f"%{query.strip()}%"
        rows = connection.execute(
            """
            SELECT id, type, absolute_path, metadata_json
            FROM items
            WHERE type = 'track' AND (absolute_path LIKE ? OR metadata_json LIKE ?)
            ORDER BY id
            LIMIT ?
            """,
            (pattern, pattern, limit),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT id, type, absolute_path, metadata_json
            FROM items WHERE type = 'track' ORDER BY id LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_record(row) for row in rows]


def show_track(connection: sqlite3.Connection, selector: int | str) -> dict[str, Any]:
    return _record(_find_item(connection, selector))


def normalize_changes(changes: dict[str, Any]) -> dict[str, Any]:
    unknown = set(changes) - set(TRACK_METADATA_FIELDS)
    if unknown:
        raise MetadataEditError(f"Unsupported metadata fields: {', '.join(sorted(unknown))}")
    if not changes:
        raise MetadataEditError("No metadata changes were supplied")

    normalized: dict[str, Any] = {}
    for field, value in changes.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            normalized[field] = None
            continue
        if field in INTEGER_FIELDS:
            if isinstance(value, bool):
                raise MetadataEditError(f"{field} must be an integer")
            try:
                value = int(value)
            except (TypeError, ValueError) as exc:
                raise MetadataEditError(f"{field} must be an integer") from exc
            if field == "release_year" and not 1 <= value <= 9999:
                raise MetadataEditError("release_year must be between 1 and 9999")
            if field in {"track_number", "disc_number"} and value < 1:
                raise MetadataEditError(f"{field} must be at least 1")
            normalized[field] = value
        elif isinstance(value, (str, int, float)):
            normalized[field] = str(value).strip()
        else:
            raise MetadataEditError(f"{field} must be text or null")
    return normalized


def update_track(
    connection: sqlite3.Connection,
    selector: int | str,
    changes: dict[str, Any],
    *,
    dry_run: bool = False,
    actor: str | None = None,
    record_history: bool = True,
) -> dict[str, Any]:
    row = _find_item(connection, selector)
    normalized = normalize_changes(changes)
    before = _record(row)
    attributes = _attributes(row)
    metadata = attributes.get("audio_metadata") or {}
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    prev_fields = {field: metadata.get(field) for field in normalized}
    for field, value in normalized.items():
        if value is None:
            metadata.pop(field, None)
        else:
            metadata[field] = value
    if metadata:
        attributes["audio_metadata"] = metadata
    else:
        attributes.pop("audio_metadata", None)
    after = {**before, **{field: metadata.get(field) for field in TRACK_METADATA_FIELDS}}
    if not dry_run:
        vault_id = row["vault_id"] if "vault_id" in row.keys() else None
        connection.execute(
            "UPDATE items SET metadata_json = ?, updated_at = ? WHERE id = ?",
            (
                json.dumps(attributes, ensure_ascii=False, separators=(",", ":")),
                dt.datetime.now(dt.timezone.utc).isoformat(),
                row["id"],
            ),
        )
        _bump_library_rev_if_needed(connection, int(row["id"]), vault_id)
        if record_history:
            _record_sqlite_history_patch(
                connection,
                before_items=[{"id": int(row["id"]), "fields": prev_fields}],
                updated_ids=[int(row["id"])],
                changed_fields=list(normalized.keys()),
                vault_ids={vault_id},
                actor=resolve_actor(actor),
            )
    return {"before": before, "after": after}


def _batch_entries(document: Any) -> Iterable[tuple[int | str, dict[str, Any]]]:
    entries = document.get("changes") if isinstance(document, dict) else document
    if not isinstance(entries, list):
        raise MetadataEditError("Batch JSON must be an array or an object containing a changes array")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise MetadataEditError(f"Batch entry {index} must be an object")
        selector = entry.get("item_id", entry.get("path"))
        if selector is None:
            raise MetadataEditError(f"Batch entry {index} needs item_id or path")
        changes = entry.get("changes")
        if changes is None:
            changes = {field: entry[field] for field in TRACK_METADATA_FIELDS if field in entry}
        if not isinstance(changes, dict):
            raise MetadataEditError(f"Batch entry {index} changes must be an object")
        yield selector, changes


def apply_batch(
    connection: sqlite3.Connection,
    document: Any,
    *,
    dry_run: bool = False,
    actor: str | None = None,
) -> list[dict[str, Any]]:
    entries = list(_batch_entries(document))
    resolved_ids: set[int] = set()
    validated: list[tuple[int, int | None, dict[str, Any], dict[str, Any]]] = []
    for selector, changes in entries:
        row = _find_item(connection, selector)
        if row["id"] in resolved_ids:
            raise MetadataEditError(f"Track {row['id']} occurs more than once in the batch")
        resolved_ids.add(row["id"])
        norm = normalize_changes(changes)
        before_rec = _record(row)
        prev_fields = {field: before_rec.get(field) for field in norm}
        vault_id = row["vault_id"] if "vault_id" in row.keys() else None
        validated.append((int(row["id"]), vault_id, norm, prev_fields))

    results = [
        update_track(connection, item_id, changes, dry_run=dry_run, actor=actor, record_history=False)
        for item_id, _vid, changes, _prev in validated
    ]
    if not dry_run and validated:
        all_fields: list[str] = []
        before_items: list[dict[str, Any]] = []
        updated_ids: list[int] = []
        vault_ids: set[int | None] = set()
        for item_id, vid, norm, prev_fields in validated:
            updated_ids.append(item_id)
            vault_ids.add(vid)
            before_items.append({"id": item_id, "fields": prev_fields})
            all_fields.extend(norm.keys())
        _record_sqlite_history_patch(
            connection,
            before_items=before_items,
            updated_ids=updated_ids,
            changed_fields=all_fields,
            vault_ids=vault_ids,
            actor=resolve_actor(actor),
        )
    return results


def _assignment(value: str) -> tuple[str, Any]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("changes must use field=value")
    field, raw_value = value.split("=", 1)
    field = field.strip()
    if field not in TRACK_METADATA_FIELDS:
        raise argparse.ArgumentTypeError(f"unsupported metadata field: {field}")
    if raw_value.strip().casefold() in {"null", "none"}:
        return field, None
    return field, raw_value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect and edit GAIA track metadata (deprecated: prefer 'gaia meta set')"
    )
    parser.add_argument("--database", help="SQLite path or sqlite:/// URL (forces offline SQLite mode)")
    parser.add_argument("--url", help="GAIA HTTP server URL (defaults to GAIA_URL or http://127.0.0.1:8001)")
    parser.add_argument("--actor", help="Actor label for VaultHistory attribution (defaults to GAIA_ACTOR or 'cli')")
    parser.add_argument("--offline", action="store_true", help="Skip GAIA HTTP API and edit SQLite directly (still records history/rev/actor)")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON errors on stderr (stdout is always JSON)")
    commands = parser.add_subparsers(dest="command", required=True)

    list_command = commands.add_parser("list", help="List track metadata")
    list_command.add_argument("--query", default="", help="Match the managed path or metadata")
    list_command.add_argument("--limit", type=int, default=100)

    show_command = commands.add_parser("show", help="Show one track by item ID or exact managed path")
    show_command.add_argument("selector")

    set_command = commands.add_parser("set", help="Set field=value pairs on one track")
    set_command.add_argument("selector")
    set_command.add_argument("assignments", nargs="+", type=_assignment)
    set_command.add_argument("--dry-run", action="store_true")

    apply_command = commands.add_parser("apply", help="Atomically apply a JSON batch file")
    apply_command.add_argument("file", type=Path)
    apply_command.add_argument("--dry-run", action="store_true")
    return parser


class _GaiaApiUnavailable(OSError):
    pass


def _api_request(
    base_url: str,
    method: str,
    path: str,
    *,
    actor: str,
    params: dict[str, Any] | None = None,
    body: Any = None,
    timeout: float = 10.0,
) -> Any:
    url = f"{base_url.rstrip('/')}{path}"
    if params:
        clean = [(k, str(v)) for k, v in params.items() if v is not None and v != ""]
        if clean:
            url = f"{url}?{urllib.parse.urlencode(clean)}"
    headers = {"Accept": "application/json", "X-Gaia-Actor": actor}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")
        detail = raw_err
        try:
            parsed = json.loads(raw_err)
            if isinstance(parsed, dict) and parsed.get("detail"):
                detail = str(parsed["detail"])
        except Exception:
            pass
        raise MetadataEditError(f"GAIA API error (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise _GaiaApiUnavailable(str(exc)) from exc


def _record_from_api_item(item: dict[str, Any]) -> dict[str, Any]:
    audio_meta = item.get("audio_metadata") or {}
    if not isinstance(audio_meta, dict):
        audio_meta = {}
    attrs = item.get("attributes") or {}
    if not audio_meta and isinstance(attrs, dict) and isinstance(attrs.get("audio_metadata"), dict):
        audio_meta = attrs["audio_metadata"]
    rec: dict[str, Any] = {
        "item_id": int(item["id"]),
        "type": item.get("type"),
        "path": item.get("absolute_path") or item.get("path"),
    }
    for field in TRACK_METADATA_FIELDS:
        val = audio_meta.get(field) if field in audio_meta else item.get(field)
        rec[field] = val
    return rec


def _api_find_track(base_url: str, selector: int | str, *, actor: str) -> dict[str, Any]:
    selector_text = str(selector).strip()
    try:
        if selector_text.isdigit():
            item = _api_request(base_url, "GET", f"/items/{int(selector_text)}", actor=actor)
        else:
            resolved = str(Path(selector_text).expanduser().resolve())
            item = _api_request(base_url, "GET", "/items/resolve", actor=actor, params={"path": resolved})
    except MetadataEditError as exc:
        raise MetadataEditError(f"No GAIA item matches {selector!r}") from exc
    if not isinstance(item, dict) or item.get("id") is None:
        raise MetadataEditError(f"No GAIA item matches {selector!r}")
    if item.get("type") != "track":
        raise MetadataEditError(f"GAIA item {item['id']} is {item.get('type')!r}, not a track")
    return item


def _run_via_gaia_api(args: argparse.Namespace, *, base_url: str, actor: str) -> Any:
    # Probe availability cheaply before doing any multi-step work
    _api_request(base_url, "GET", "/health", actor=actor, timeout=1.5)

    if args.command == "list":
        limit = min(1000, max(1, int(args.limit)))
        payload = _api_request(
            base_url,
            "GET",
            "/catalog/query",
            actor=actor,
            params={"type": "track", "q": args.query.strip() or None, "limit": limit},
        )
        items = payload.get("items") if isinstance(payload, dict) else []
        out: list[dict[str, Any]] = []
        for entry in items or []:
            meta = entry.get("audio_meta") if isinstance(entry.get("audio_meta"), dict) else {}
            out.append({
                "item_id": int(entry["id"]),
                "type": entry.get("type") or "track",
                "path": entry.get("path"),
                "title": entry.get("title"),
                **{f: meta.get(f) for f in TRACK_METADATA_FIELDS if f != "title"},
            })
        return out

    if args.command == "show":
        return _record_from_api_item(_api_find_track(base_url, args.selector, actor=actor))

    if args.command == "set":
        item = _api_find_track(base_url, args.selector, actor=actor)
        normalized = normalize_changes(dict(args.assignments))
        before = _record_from_api_item(item)
        if args.dry_run:
            after = {**before, **normalized}
            return {"before": before, "after": after}
        updated = _api_request(base_url, "PATCH", f"/items/{before['item_id']}", actor=actor, body=normalized)
        after = _record_from_api_item(updated) if isinstance(updated, dict) and updated.get("id") is not None else {**before, **normalized}
        return {"before": before, "after": after}

    with args.file.open("r", encoding="utf-8") as source:
        document = json.load(source)
    entries = list(_batch_entries(document))
    resolved_ids: set[int] = set()
    validated: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for selector, changes in entries:
        item = _api_find_track(base_url, selector, actor=actor)
        item_id = int(item["id"])
        if item_id in resolved_ids:
            raise MetadataEditError(f"Track {item_id} occurs more than once in the batch")
        resolved_ids.add(item_id)
        validated.append((_record_from_api_item(item), normalize_changes(changes)))

    if not args.dry_run and validated:
        operations = [
            {"op": "patch", "item_ids": [before["item_id"]], "fields": norm}
            for before, norm in validated
        ]
        _api_request(
            base_url,
            "POST",
            "/catalog/batch",
            actor=actor,
            body={"operations": operations, "dry_run": False, "actor": actor},
        )
    return [{"before": before, "after": {**before, **norm}} for before, norm in validated]


def _should_try_gaia_api(args: argparse.Namespace) -> bool:
    if getattr(args, "offline", False) or args.database:
        return False
    explicit_url = bool(getattr(args, "url", None) or os.environ.get("GAIA_URL"))
    if explicit_url:
        return True
    if os.environ.get("GAIA_TESTING") == "1" and os.environ.get("SIN_TEST_INTEGRATION") != "1":
        return False
    env_db = (os.environ.get("GAIA_DATABASE_URL") or "").strip()
    if env_db:
        # Caller explicitly targeted a specific SQLite database via GAIA_DATABASE_URL
        return False
    return True


def _notify_gaia_server(base_url: str | None = None) -> None:
    """Best-effort notification to the running GAIA server so SSE clients refresh."""
    if (
        os.environ.get("GAIA_TESTING") == "1"
        and os.environ.get("SIN_TEST_INTEGRATION") != "1"
        and not base_url
        and not os.environ.get("GAIA_URL")
    ):
        return
    resolved_url = (base_url or os.environ.get("GAIA_URL") or "http://127.0.0.1:8001").rstrip("/")
    req = urllib.request.Request(f"{resolved_url}/catalog/notify", data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=0.5):
            pass
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    actor = resolve_actor(getattr(args, "actor", None))
    base_url = (getattr(args, "url", None) or os.environ.get("GAIA_URL") or "http://127.0.0.1:8001").rstrip("/")
    print(
        "Warning: 'python -m gaia.metadata_cli' is deprecated; prefer 'gaia meta set'.",
        file=sys.stderr,
    )
    try:
        if _should_try_gaia_api(args):
            try:
                result = _run_via_gaia_api(args, base_url=base_url, actor=actor)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            except _GaiaApiUnavailable:
                if getattr(args, "url", None):
                    raise MetadataEditError(f"GAIA server unreachable at {base_url}")

        committed = False
        with contextlib.closing(connect(args.database)) as connection:
            if args.command == "list":
                result: Any = list_tracks(connection, args.query, args.limit)
            elif args.command == "show":
                result = show_track(connection, args.selector)
            elif args.command == "set":
                result = update_track(
                    connection,
                    args.selector,
                    dict(args.assignments),
                    dry_run=args.dry_run,
                    actor=actor,
                )
                if not args.dry_run:
                    connection.commit()
                    committed = True
            else:
                with args.file.open("r", encoding="utf-8") as source:
                    document = json.load(source)
                result = apply_batch(connection, document, dry_run=args.dry_run, actor=actor)
                if not args.dry_run:
                    connection.commit()
                    committed = True
        if committed and not getattr(args, "offline", False) and not args.database:
            _notify_gaia_server(getattr(args, "url", None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (MetadataEditError, OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        if getattr(args, "json", False):
            from core.api_errors import format_cli_error_json
            print(
                format_cli_error_json(
                    "metadata_edit_failed",
                    str(exc),
                    hint="Use 'gaia meta set <items...> field=value' or check track ID/path via 'gaia search --type track --json'.",
                    exit_code=2,
                ),
                file=sys.stderr,
            )
        else:
            print(f"metadata edit failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
