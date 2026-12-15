"""Compact token-efficient TSV and JSON formatters for the GAIA CLI."""

from __future__ import annotations

import json
import sys
from typing import Any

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


def print_json(data: Any, *, rev: int | None = None, meta: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"ok": True}
    if rev is not None:
        payload["rev"] = rev
    payload["data"] = data
    if meta is not None:
        payload["meta"] = meta
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def print_error(err: GaiaCliError | Exception, *, as_json: bool = False) -> None:
    code = err.exit_code if isinstance(err, GaiaCliError) else 1
    msg = err.message if isinstance(err, GaiaCliError) else str(err)
    if as_json:
        print(json.dumps({"ok": False, "error": msg, "code": code}, ensure_ascii=False), file=sys.stdout)
    else:
        print(f"error ({code}): {msg}", file=sys.stderr)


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
) -> None:
    if ids_only:
        for it in items:
            print(it["id"])
        return
    if as_json:
        meta = {
            "total": total if total is not None else len(items),
            "returned": len(items),
            "offset": offset,
            "truncated": truncated,
        }
        print_json(items, rev=rev, meta=meta)
        return

    if not items:
        print("(no items)")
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
