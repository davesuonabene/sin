"""Compact token-efficient TSV and JSON formatters for the GAIA CLI."""

from __future__ import annotations

import json
import sys
from typing import Any

from core.api_errors import format_cli_error_human, format_cli_error_json
from .client import GaiaCliError


def format_size(size_bytes: int | float | None) -> str:
    if size_bytes is None:
        return "-"
    val = float(size_bytes)
    for unit in ("B", "K", "M", "G", "T"):
        if abs(val) < 1024.0 or unit == "T":
            return f"{int(val)}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{int(size_bytes)}B"


def parse_fields_spec(fields: str | None) -> list[str] | None:
    """Return a list of requested field names, or None for preset modes ('compact'/'full'/None)."""
    if not fields:
        return None
    raw = str(fields).strip()
    if not raw or raw.lower() in {"compact", "full"}:
        return None
    parsed = [f.strip() for f in raw.split(",") if f.strip()]
    return parsed or None


def project_fields(data: Any, fields: str | None) -> Any:
    """Project a dict or list of dicts to only the comma-separated field names in `fields`."""
    cols = parse_fields_spec(fields)
    if not cols:
        return data
    if isinstance(data, list):
        return [
            {k: row.get(k) for k in cols if k in row} if isinstance(row, dict) else row
            for row in data
        ]
    if isinstance(data, dict):
        return {k: data.get(k) for k in cols if k in data}
    return data


def print_json(data: Any, *, rev: int | None = None, meta: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"ok": True}
    if rev is not None:
        payload["rev"] = rev
    payload["data"] = data
    if meta is not None:
        payload["meta"] = meta
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def print_error(err: GaiaCliError | Exception, *, as_json: bool = False) -> None:
    exit_code = err.exit_code if isinstance(err, GaiaCliError) else 1
    msg = err.message if isinstance(err, GaiaCliError) else (str(err) or err.__class__.__name__)
    err_code = err.error_code if isinstance(err, GaiaCliError) else "internal_error"
    hint = err.hint if isinstance(err, GaiaCliError) else "Run 'gaia status --json' or 'gaia schema --json' for diagnostics."
    if as_json:
        print(
            format_cli_error_json(err_code, msg, hint=hint, exit_code=exit_code),
            file=sys.stderr,
        )
    else:
        print(
            format_cli_error_human(err_code, msg, hint=hint, exit_code=exit_code),
            file=sys.stderr,
        )


def print_tsv(headers: list[str], rows: list[list[Any]]) -> None:
    print("\t".join(headers))
    for row in rows:
        print("\t".join("-" if v is None or v == "" else str(v).replace("\t", " ").replace("\n", " ") for v in row))


def emit_items(
    items: list[dict[str, Any]],
    *,
    total: int | None = None,
    offset: int = 0,
    truncated: bool = False,
    rev: int | None = None,
    as_json: bool = False,
    ids_only: bool = False,
    fields: str | None = None,
) -> None:
    if ids_only:
        ids = [it["id"] for it in items if isinstance(it, dict) and "id" in it]
        if as_json:
            meta = {
                "total": total if total is not None else len(ids),
                "returned": len(ids),
                "offset": offset,
                "truncated": truncated,
            }
            print_json(ids, rev=rev, meta=meta)
            return
        for iid in ids:
            print(iid)
        return

    projected = project_fields(items, fields)
    if as_json:
        meta = {
            "total": total if total is not None else len(items),
            "returned": len(items),
            "offset": offset,
            "truncated": truncated,
        }
        print_json(projected, rev=rev, meta=meta)
        return

    if not items:
        print("(no items)")
        return

    custom_cols = parse_fields_spec(fields)
    if custom_cols:
        rows = [
            [
                ",".join(str(x) for x in it.get(col)) if isinstance(it.get(col), list) else it.get(col)
                for col in custom_cols
            ]
            for it in projected
        ]
        print_tsv([c.upper() for c in custom_cols], rows)
        if truncated and total is not None:
            next_off = offset + len(items)
            print(f"# showing {len(items)} of {total} (rev {rev}); use --offset {next_off} for more")
        return

    rows: list[list[Any]] = []
    for it in items:
        loc = it.get("relative_path") or it.get("path") or "-"
        if it.get("vault") and it.get("relative_path"):
            loc = f"{it['vault']}:/{it['relative_path']}"
        if it.get("is_alias"):
            loc = f"[alias] {loc}"
        tags_str = ",".join(it.get("tags") or []) or "-"
        bpm = it.get("bpm") if it.get("bpm") is not None else "-"
        key = it.get("key") or "-"
        rows.append([
            it["id"],
            it.get("type", "item"),
            it.get("title") or "-",
            loc,
            format_size(it.get("size_bytes")),
            bpm,
            key,
            tags_str,
        ])
    print_tsv(["ID", "TYPE", "TITLE", "LOCATION", "SIZE", "BPM", "KEY", "TAGS"], rows)
    if truncated and total is not None:
        next_off = offset + len(items)
        print(f"# showing {len(items)} of {total} (rev {rev}); use --offset {next_off} for more")


def emit_tree(tree_data: dict[str, Any], *, as_json: bool = False) -> None:
    if as_json:
        print_json(tree_data, rev=tree_data.get("rev"))
        return

    def _fmt_types(tmap: dict[str, int]) -> str:
        if not tmap:
            return ""
        parts = [f"{k}:{v}" for k, v in sorted(tmap.items())]
        return " [" + ", ".join(parts) + "]"

    def _fmt_counts(node: dict[str, Any]) -> str:
        alias_total = int(node.get("total_aliases") or 0)
        alias_suffix = f", {alias_total} refs" if alias_total > 0 else ""
        return f"({node['total_items']} items, {format_size(node.get('total_bytes'))}{alias_suffix})"

    def _walk(node: dict[str, Any], prefix: str, is_last: bool) -> None:
        branch = "`-- " if is_last else "|-- "
        print(
            f"{prefix}{branch}[{node['id']}] {node['title']}/ "
            f"{_fmt_counts(node)}{_fmt_types(node.get('type_counts') or {})}"
        )
        children = node.get("children") or []
        child_prefix = prefix + ("    " if is_last else "|   ")
        for idx, ch in enumerate(children):
            _walk(ch, child_prefix, idx == len(children) - 1)

    if "root" in tree_data:
        root = tree_data["root"]
        print(f"[{root['id']}] {root['title']}/ {_fmt_counts(root)}{_fmt_types(root.get('type_counts') or {})}")
        children = root.get("children") or []
        for idx, ch in enumerate(children):
            _walk(ch, "", idx == len(children) - 1)
        return

    for v in tree_data.get("vaults") or []:
        status = "online" if v.get("online", True) else "OFFLINE"
        print(
            f"vault:{v['storage_key']} (id={v['vault_id']}, {status}, "
            f"{v['total_items']} items, {format_size(v.get('total_bytes'))}){_fmt_types(v.get('type_counts') or {})}"
        )
        folders = v.get("folders") or []
        for idx, f in enumerate(folders):
            _walk(f, "", idx == len(folders) - 1)
