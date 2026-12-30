"""Pure-stdlib command dispatcher for the `gaia` CLI."""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import urllib.request

from .client import (
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_VALIDATION,
    GaiaCliError,
    GaiaClient,
)
from .formatters import (
    emit_items,
    emit_tree,
    format_size,
    parse_fields_spec,
    print_error,
    print_json,
    print_tsv,
    project_fields,
)
from .schema import introspect_argparse, summarize_openapi
from .selectors import (
    resolve_item,
    resolve_item_ids,
    resolve_playlist,
    resolve_vault,
    split_vault_prefix,
)

_CONTAINER_TYPES = {"folder", "collection", "multitrack", "zoom_h4", "project"}


class _GaiaArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that raises GaiaCliError so --json errors always hit stderr cleanly."""

    def error(self, message: str):
        raise GaiaCliError(
            message,
            EXIT_VALIDATION,
            error_code="usage_error",
            hint="Run 'gaia schema --json' or 'gaia <command> --help' to inspect valid commands and flags.",
        )


def _make_common_parser() -> argparse.ArgumentParser:
    p = _GaiaArgumentParser(add_help=False)
    p.add_argument("--url", default=argparse.SUPPRESS, help="GAIA server URL (default: GAIA_URL or http://127.0.0.1:8001)")
    p.add_argument("--actor", default=argparse.SUPPRESS, help="Actor label for X-Gaia-Actor header (default: GAIA_ACTOR or cli)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit structured JSON envelope")
    p.add_argument("--ids", "--ids-only", dest="ids", action="store_true", default=argparse.SUPPRESS, help="Emit matching item IDs only")
    p.add_argument("--fields", default=argparse.SUPPRESS, help="Comma-separated fields to project, or 'compact'/'full'")
    p.add_argument("--quiet", "-q", action="store_true", default=argparse.SUPPRESS, help="Minimal output")
    return p


def _vault_id_opt(client: GaiaClient, vault_ref: str | None) -> int | None:
    if vault_ref is None:
        return None
    return int(resolve_vault(client, vault_ref)["id"])


def _probe_sin_health() -> dict[str, Any]:
    """Best-effort, non-blocking check of SIN (:8000) health for one-call bootstrap."""
    sin_url = (os.environ.get("SIN_URL") or "http://127.0.0.1:8000").rstrip("/")
    if os.environ.get("GAIA_TESTING") == "1" and not os.environ.get("SIN_URL"):
        return {"url": sin_url, "online": False, "skipped_in_test": True}
    try:
        req = urllib.request.Request(f"{sin_url}/api/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=0.4) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return {"url": sin_url, "online": True, "health": payload}
    except Exception:
        return {"url": sin_url, "online": False}


def _cmd_status(client: GaiaClient, args: argparse.Namespace) -> None:
    health = client.request("GET", "/health")
    vaults = client.vaults(refresh=True)
    playlists = client.request("GET", "/playlists/")
    trash = client.request("GET", "/trash/")
    proposals = client.request("GET", "/sin-proposals/", params={"status": "pending"})
    try:
        proj_res = client.request(
            "GET",
            "/catalog/query",
            params={
                "type": "project",
                "limit": 100,
                "fields": "id,title,vault,vault_id,relative_path,editor_engine",
            },
        )
        projects = list(proj_res.get("items") or [])
    except GaiaCliError:
        projects = []

    sin_status = _probe_sin_health()
    data = {
        "health": health,
        "services": {
            "gaia": {"url": client.base_url, "online": True, "version": health.get("version"), "rev": health.get("rev")},
            "sin": sin_status,
        },
        "vaults": vaults,
        "projects": projects,
        "projects_count": len(projects),
        "playlists_count": len(playlists),
        "trash_count": len(trash),
        "pending_proposals_count": len(proposals),
        "discovery": {
            "schema_command": "gaia schema --json",
            "openapi_url": f"{client.base_url}/openapi.json",
        },
    }
    if args.json:
        print_json(project_fields(data, args.fields), rev=health.get("rev"))
        return

    print(
        f"GAIA v{health.get('version', '?')} | rev={health.get('rev')} | "
        f"vaults={len(vaults)} | projects={len(projects)} | playlists={len(playlists)} | "
        f"trash={len(trash)} | proposals={len(proposals)}"
    )
    if vaults:
        rows = [
            [
                v["id"],
                v["storage_key"],
                v["name"],
                v.get("preview", "quick"),
                "online" if v.get("online", True) else "OFFLINE",
                len(v.get("mirrors") or []),
                v.get("path"),
            ]
            for v in vaults
        ]
        print_tsv(["ID", "KEY", "NAME", "PREVIEW", "STATUS", "MIRRORS", "PATH"], rows)


def _cmd_schema(client: GaiaClient, args: argparse.Namespace) -> None:
    parser = build_parser()
    try:
        schema_doc = introspect_argparse(parser, command_filter=getattr(args, "command_name", None))
    except KeyError as exc:
        raise GaiaCliError(
            f"Unknown command '{exc.args[0]}'",
            EXIT_NOT_FOUND,
            error_code="not_found",
            hint="Run 'gaia schema --json' with no command filter to list all available commands.",
        ) from exc

    if getattr(args, "include_openapi", False):
        openapi_doc = client.request("GET", "/openapi.json")
        schema_doc["openapi"] = summarize_openapi(openapi_doc)

    if args.json:
        print_json(schema_doc)
        return

    if "command" in schema_doc:
        cmd = schema_doc["command"]
        print(f"gaia {cmd['name']}: {cmd.get('description') or '-'}")
        if cmd.get("positionals"):
            print("  Positionals: " + ", ".join(p["name"] for p in cmd["positionals"]))
        if cmd.get("options"):
            print("  Options:     " + ", ".join("/".join(o.get("flags") or [o["name"]]) for o in cmd["options"]))
        if cmd.get("subcommands"):
            print("  Subcommands: " + ", ".join(sorted(cmd["subcommands"].keys())))
        return

    rows = [
        [
            name,
            ",".join(sorted((spec.get("subcommands") or {}).keys())) or "-",
            spec.get("description") or "-",
        ]
        for name, spec in sorted((schema_doc.get("commands") or {}).items())
    ]
    print_tsv(["COMMAND", "SUBCOMMANDS", "DESCRIPTION"], rows)


def _cmd_tree(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    root_id: int | None = None
    if args.target:
        v_prefix, sub_ref = split_vault_prefix(args.target)
        if v_prefix is not None and not sub_ref:
            vid = int(resolve_vault(client, v_prefix)["id"])
        else:
            try:
                if vid is None and "/" not in args.target and "\\" not in args.target and not args.target.isdigit():
                    # Check if target matches a vault storage_key/name first
                    v = resolve_vault(client, args.target)
                    vid = int(v["id"])
                else:
                    raise GaiaCliError("not a vault", EXIT_NOT_FOUND)
            except GaiaCliError:
                root_id = int(resolve_item(client, args.target, vault_id=vid, folders_only=True)["id"])

    tree_data = client.request(
        "GET",
        "/catalog/tree",
        params={"vault_id": vid, "root_item_id": root_id, "depth": args.depth},
    )
    emit_tree(tree_data, as_json=args.json)


def _cmd_ls(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    parent_id: int | None = None
    root_only = False
    if args.target:
        v_prefix, sub_ref = split_vault_prefix(args.target)
        if v_prefix is not None and not sub_ref:
            vid = int(resolve_vault(client, v_prefix)["id"])
            root_only = True
        else:
            folder = resolve_item(client, args.target, vault_id=vid, folders_only=True)
            parent_id = int(folder["id"])
            vid = int(folder["vault_id"])
    else:
        root_only = True

    query_fields = args.fields or "compact"
    if args.ids and not args.fields:
        query_fields = "id"
    res = client.request(
        "GET",
        "/catalog/query",
        params={
            "vault_id": vid,
            "parent_id": parent_id,
            "root_only": root_only if parent_id is None else False,
            "limit": args.limit,
            "offset": args.offset,
            "sort": args.sort,
            "order": args.order,
            "fields": query_fields,
        },
    )
    emit_items(
        res.get("items") or [],
        total=res.get("total"),
        offset=res.get("offset", 0),
        truncated=bool(res.get("truncated")),
        rev=res.get("rev"),
        as_json=args.json,
        ids_only=args.ids,
        fields=args.fields,
    )


def _cmd_search(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    subtree_of: int | None = None
    if args.under:
        folder = resolve_item(client, args.under, vault_id=vid, folders_only=True)
        subtree_of = int(folder["id"])
        if vid is None:
            vid = int(folder["vault_id"])

    bpm_min = args.bpm_min
    bpm_max = args.bpm_max
    if args.bpm:
        if ".." in args.bpm:
            lo, hi = args.bpm.split("..", 1)
            if lo.strip():
                bpm_min = float(lo.strip())
            if hi.strip():
                bpm_max = float(hi.strip())
        else:
            bpm_min = bpm_max = float(args.bpm.strip())

    params: dict[str, Any] = {
        "vault_id": vid,
        "subtree_of": subtree_of,
        "q": " ".join(args.query) if args.query else "",
        "type": args.type,
        "tag": ",".join(args.tag) if args.tag else None,
        "any_tag": ",".join(args.any_tag) if args.any_tag else None,
        "exclude_tag": ",".join(args.exclude_tag) if args.exclude_tag else None,
        "untagged": True if args.untagged else None,
        "bpm_min": bpm_min,
        "bpm_max": bpm_max,
        "key": args.key,
        "is_loop": True if args.loop else (False if args.no_loop else None),
        "storage_mode": args.storage,
        "availability": "missing" if args.missing else args.availability,
        "ext": args.ext,
        "duplicates": True if args.duplicates else None,
        "sort": args.sort,
        "order": args.order,
        "limit": args.limit,
        "offset": args.offset,
        "fields": "id" if (args.ids and not args.fields) else (args.fields or "compact"),
    }
    res = client.request("GET", "/catalog/query", params=params)
    emit_items(
        res.get("items") or [],
        total=res.get("total"),
        offset=res.get("offset", 0),
        truncated=bool(res.get("truncated")),
        rev=res.get("rev"),
        as_json=args.json,
        ids_only=args.ids,
        fields=args.fields,
    )


def _cmd_inspect(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    resolved = resolve_item(client, args.item, vault_id=vid)
    iid = int(resolved["id"])
    item = client.request("GET", f"/items/{iid}")
    loc = client.request("GET", f"/items/{iid}/locate")
    payload = {"item": project_fields(item, args.fields), "location": loc} if args.fields else {"item": item, "location": loc}
    if args.json:
        print_json(payload)
        return
    tags = ", ".join(t["name"] if isinstance(t, dict) else str(t) for t in (item.get("tags") or [])) or "-"
    print(f"[{item['id']}] {item.get('title') or Path(item['absolute_path']).name} ({item.get('type')})")
    print(f"  Vault:        {loc.get('vault_name')} (id={item['vault_id']})")
    print(f"  Path:         {item.get('absolute_path')}")
    print(f"  Storage:      {item.get('storage_mode')} | Availability: {item.get('availability')} | Size: {format_size(item.get('size_bytes'))}")
    print(f"  BPM / Key:    {item.get('bpm') or '-'} / {item.get('key') or '-'} | Loop: {item.get('is_loop')}")
    print(f"  Tags:         {tags}")
    if loc.get("ancestor_ids"):
        print(f"  Ancestors:    {loc['ancestor_ids']}")
    alias_folders = loc.get("alias_folders") or []
    if alias_folders:
        formatted = ", ".join(f"[{af['folder_id']}] {af['title']}" for af in alias_folders)
        print(f"  Alias in:     {formatted}")


def _cmd_mkdir(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    v_prefix, raw_path = split_vault_prefix(args.path)
    if v_prefix is not None:
        vid = int(resolve_vault(client, v_prefix)["id"])

    parent_id: int | None = None
    if args.parent:
        parent = resolve_item(client, args.parent, vault_id=vid, folders_only=True)
        parent_id = int(parent["id"])
        vid = int(parent["vault_id"])

    if vid is None and parent_id is None:
        vaults = client.vaults()
        if not vaults:
            raise GaiaCliError("No vaults exist; create a vault first", EXIT_VALIDATION)
        vid = int(vaults[0]["id"])

    clean = raw_path.replace("\\", "/").strip("/")
    if not clean:
        raise GaiaCliError("Folder name cannot be empty", EXIT_VALIDATION)

    if "/" in clean and not args.parents:
        raise GaiaCliError("Nested folder path requires -p / --parents", EXIT_VALIDATION)

    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={
                "operations": [{"op": "mkdir", "name": clean, "vault_id": vid, "parent_id": parent_id, "parents": bool(args.parents)}],
                "dry_run": True,
            },
        )
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would create folder '{clean}' (vault_id={vid}, parent_id={parent_id})")
        return

    if args.parents or "/" in clean:
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "mkdir", "name": clean, "vault_id": vid, "parent_id": parent_id, "parents": True}]},
        )
        folder_id = res["results"][0]["folder_id"]
        folder = client.request("GET", f"/items/{folder_id}")
    else:
        folder = client.request(
            "POST",
            "/items/folders/create",
            body={"name": clean, "vault_id": vid, "parent_id": parent_id},
        )
    if args.json:
        print_json(folder)
    elif args.ids:
        print(folder["id"])
    elif not args.quiet:
        print(f"Created folder [{folder['id']}] {folder.get('title')} -> {folder.get('absolute_path')}")


def _cmd_mv(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item_ids = resolve_item_ids(client, args.items, vault_id=vid)
    mode = "copy" if args.copy else ("reference" if args.reference else "move")

    v_prefix, sub_ref = split_vault_prefix(args.dest)
    target_vault_id: int | None = None
    target_folder_id: int | None = None
    if v_prefix is not None and not sub_ref:
        target_vault = resolve_vault(client, v_prefix)
        target_vault_id = int(target_vault["id"])
    else:
        dest_folder = resolve_item(client, args.dest, vault_id=vid, folders_only=True)
        target_folder_id = int(dest_folder["id"])

    if getattr(args, "dry_run", False):
        op_spec: dict[str, Any] = {"op": mode, "item_ids": item_ids}
        if target_folder_id is not None:
            op_spec["target_folder_id"] = target_folder_id
        else:
            op_spec["target_vault_id"] = target_vault_id
        res = client.request("POST", "/catalog/batch", body={"operations": [op_spec], "dry_run": True})
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would {mode} {len(item_ids)} item(s) -> {args.dest}")
        return

    if target_vault_id is not None:
        res = client.request(
            "POST",
            f"/vaults/{target_vault_id}/place-items",
            body={"item_ids": item_ids, "mode": mode},
        )
    else:
        res = client.request(
            "POST",
            f"/items/{target_folder_id}/place-items",
            body={"item_ids": item_ids, "mode": mode},
        )
    if args.json:
        print_json(res)
    elif not args.quiet:
        if mode == "reference" and "created_reference_ids" in res:
            created_n = len(res.get("created_reference_ids") or [])
            updated_n = len(res.get("updated_reference_ids") or [])
            skipped_n = len(res.get("skipped_item_ids") or [])
            notes: list[str] = []
            if updated_n:
                notes.append(f"{updated_n} made visible")
            if skipped_n:
                notes.append(f"{skipped_n} already present")
            suffix = f" ({', '.join(notes)})" if notes else ""
            print(f"reference: aliased {created_n} item(s) -> {args.dest}{suffix}")
        else:
            print(f"{mode}: placed {len(item_ids)} item(s) -> {args.dest}")


def _cmd_unref(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item_ids = resolve_item_ids(client, args.items, vault_id=vid)
    dest_folder = resolve_item(client, args.dest, vault_id=vid, folders_only=True)
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "unreference", "item_ids": item_ids, "target_folder_id": int(dest_folder["id"])}], "dry_run": True},
        )
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would remove alias(es) for {len(item_ids)} item(s) from {args.dest}")
        return
    res = client.request(
        "POST",
        f"/items/{dest_folder['id']}/unreference",
        body={"item_ids": item_ids},
    )
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"unref: removed {res.get('removed_count', 0)} alias(es) from {args.dest}")


def _cmd_rename(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item = resolve_item(client, args.item, vault_id=vid)
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "rename", "item_id": int(item["id"]), "name": args.name, "title_only": bool(args.title_only)}], "dry_run": True},
        )
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would rename [{item['id']}] -> {args.name}")
        return
    if item.get("type") in _CONTAINER_TYPES:
        res = client.request(
            "POST",
            f"/items/folders/{item['id']}/rename",
            body={"name": args.name, "title_only": args.title_only},
        )
    else:
        res = client.request("PATCH", f"/items/{item['id']}", body={"title": args.name})
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Renamed [{res['id']}] -> {res.get('title')} ({res.get('absolute_path')})")


def _cmd_dissolve(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    folder = resolve_item(client, args.folder, vault_id=vid, folders_only=True)
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "dissolve", "folder_id": int(folder["id"])}], "dry_run": True},
        )
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would dissolve folder #{folder['id']} ('{folder.get('title')}')")
        return
    res = client.request("POST", f"/items/folders/{folder['id']}/dissolve")
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Dissolved folder #{folder['id']}; moved {res.get('moved_count', 0)} child(ren) to parent {res.get('parent_id')}")


def _cmd_rm(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item_ids = resolve_item_ids(client, args.items, vault_id=vid)
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "trash", "item_ids": item_ids}], "dry_run": True},
        )
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"[dry-run] Would move {len(item_ids)} item(s) to Virtual Trash (restorable)")
        return
    res = client.request("POST", "/trash/items", body={"item_ids": item_ids})
    if args.json:
        print_json(res)
        return
    if not args.quiet:
        entries = res.get("entries") or []
        tids = ", ".join(str(e["id"]) for e in entries)
        print(f"Moved {res.get('trashed_count', 0)} item(s) to Virtual Trash (trash_ids: [{tids}]). Restore with: gaia trash restore <id> or gaia undo {res.get('history_op_id')}")


def _cmd_trash(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, getattr(args, "vault", None))
    if args.trash_cmd == "list":
        entries = client.request("GET", "/trash/", params={"vault_id": vid})
        if args.ids:
            ids = [e["id"] for e in entries]
            if args.json:
                print_json(ids)
            else:
                for tid in ids:
                    print(tid)
            return
        if args.json:
            print_json(project_fields(entries, args.fields))
            return
        if not entries:
            print("(trash is empty)")
            return
        rows = [
            [
                e["id"],
                e["item_type"],
                e["title"],
                e.get("relative_path") or e.get("original_path"),
                e.get("storage_mode"),
                format_size(e.get("size_bytes")),
                e.get("actor"),
                (e.get("created_at") or "")[:19],
            ]
            for e in entries
        ]
        print_tsv(["TRASH_ID", "TYPE", "TITLE", "ORIGINAL", "MODE", "SIZE", "ACTOR", "DELETED_AT"], rows)
    elif args.trash_cmd == "restore":
        if getattr(args, "dry_run", False):
            entries = client.request("GET", "/trash/", params={"vault_id": vid})
            targets = [e for e in entries if e["id"] in set(args.trash_ids)]
            if args.json:
                print_json({"dry_run": True, "would_restore": targets})
            elif not args.quiet:
                print(f"[dry-run] Would restore {len(targets)} trash entry(ies).")
            return
        results = [client.request("POST", f"/trash/{int(tid)}/restore") for tid in args.trash_ids]
        if args.json:
            print_json(results if len(results) > 1 else results[0])
        elif not args.quiet:
            for r in results:
                print(f"Restored '{r.get('title')}' -> item #{r.get('restored_item_id')} ({r.get('path')})")
    elif args.trash_cmd == "purge":
        if getattr(args, "dry_run", False) or not args.yes:
            entries = client.request("GET", "/trash/", params={"vault_id": vid})
            targets = [e for e in entries if e["id"] in set(args.trash_ids)]
            if args.json:
                print_json({"dry_run": True, "would_purge": targets})
            else:
                print(f"[dry-run] Would permanently delete {len(targets)} trash entry(ies). Pass --yes to confirm.")
            return
        results = [client.request("DELETE", f"/trash/{int(tid)}") for tid in args.trash_ids]
        if args.json:
            print_json(results if len(results) > 1 else results[0])
        elif not args.quiet:
            print(f"Permanently deleted {len(results)} trash entry(ies).")
    elif args.trash_cmd == "empty":
        if getattr(args, "dry_run", False) or not args.yes:
            entries = client.request("GET", "/trash/", params={"vault_id": vid})
            if args.json:
                print_json({"dry_run": True, "would_purge_count": len(entries)})
            else:
                print(f"[dry-run] Would permanently delete {len(entries)} trash entry(ies). Pass --yes to confirm.")
            return
        res = client.request("POST", "/trash/empty", params={"vault_id": vid})
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Emptied trash ({res.get('purged_count', 0)} entry(ies) permanently deleted).")


def _cmd_history(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    rows_data = client.request(
        "GET",
        "/history/",
        params={"vault_id": vid, "actor": args.filter_actor, "op": args.op, "limit": args.limit},
    )
    if args.ids:
        ids = [r["id"] for r in rows_data]
        if args.json:
            print_json(ids)
        else:
            for hid in ids:
                print(hid)
        return
    if args.json:
        print_json(project_fields(rows_data, args.fields))
        return
    if not rows_data:
        print("(no history entries)")
        return
    rows = [
        [
            r["id"],
            r.get("rev"),
            r.get("actor"),
            r.get("op"),
            "undone" if r.get("undone_at") else ("yes" if r.get("reversible") else "no"),
            (r.get("ts") or "")[:19],
            r.get("summary"),
        ]
        for r in rows_data
    ]
    print_tsv(["OP_ID", "REV", "ACTOR", "OP", "UNDOABLE", "TIME", "SUMMARY"], rows)


def _cmd_undo(client: GaiaClient, args: argparse.Namespace) -> None:
    op_id = args.op_id
    rev_entry: dict[str, Any] | None = None
    if op_id is None:
        hist = client.request("GET", "/history/", params={"limit": 50})
        rev_entry = next((h for h in hist if h.get("reversible")), None)
        if not rev_entry:
            raise GaiaCliError("No reversible history entry found to undo", EXIT_NOT_FOUND)
        op_id = int(rev_entry["id"])
    if getattr(args, "dry_run", False):
        payload = {
            "dry_run": True,
            "action": "undo",
            "op_id": int(op_id),
            "entry": rev_entry,
        }
        if args.json:
            print_json(payload)
        else:
            summary = f" ({rev_entry.get('op')}: {rev_entry.get('summary')})" if rev_entry else ""
            print(f"[dry-run] Would undo history op #{op_id}{summary}")
        return
    res = client.request("POST", f"/history/{int(op_id)}/undo")
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Undid op #{res.get('undone_id')} (recorded undo #{res.get('undo_history_id')})")


def _cmd_tag(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.tag_cmd == "list":
        tags = client.request("GET", "/tags/", params={"include_counts": True, "limit": args.limit})
        if args.ids:
            ids = [t["id"] for t in tags]
            if args.json:
                print_json(ids)
            else:
                for tid in ids:
                    print(tid)
            return
        if args.json:
            print_json(project_fields(tags, args.fields))
            return
        if not tags:
            print("(no tags)")
            return
        cols = parse_fields_spec(args.fields)
        if cols:
            print_tsv([c.upper() for c in cols], [[t.get(c) for c in cols] for t in tags])
            return
        print_tsv(["ID", "NAME", "COUNT"], [[t["id"], t["name"], t.get("item_count", 0)] for t in tags])
    elif args.tag_cmd == "create":
        if_not_exists = bool(getattr(args, "if_not_exists", False))
        if getattr(args, "dry_run", False):
            tags = client.request("GET", "/tags/")
            existing = next((t for t in tags if t["name"].casefold() == args.name.casefold()), None)
            payload = {
                "dry_run": True,
                "action": "create_tag",
                "name": args.name,
                "already_exists": existing is not None,
                "if_not_exists": if_not_exists,
                "existing": existing,
            }
            if args.json:
                print_json(payload)
            else:
                note = f" (already exists as [{existing['id']}])" if existing else ""
                print(f"[dry-run] Would create tag '{args.name}'{note}")
            return
        params = {"if_not_exists": True} if if_not_exists else None
        t = client.request("POST", "/tags/", params=params, body={"name": args.name})
        if args.json:
            print_json(t)
        elif args.ids:
            print(t["id"])
        elif not args.quiet:
            print(f"Created tag [{t['id']}] {t['name']}")
    elif args.tag_cmd == "rename":
        tags = client.request("GET", "/tags/")
        target = next((t for t in tags if str(t["id"]) == args.old or t["name"].casefold() == args.old.casefold()), None)
        if not target:
            raise GaiaCliError(
                f"Tag '{args.old}' not found",
                EXIT_NOT_FOUND,
                error_code="not_found",
                hint="Run 'gaia tag list' to inspect valid tag IDs and names.",
            )
        if getattr(args, "dry_run", False):
            payload = {
                "dry_run": True,
                "action": "rename_tag",
                "tag_id": target["id"],
                "old_name": target["name"],
                "new_name": args.new,
            }
            if args.json:
                print_json(payload)
            else:
                print(f"[dry-run] Would rename tag [{target['id']}] '{target['name']}' -> '{args.new}'")
            return
        updated = client.request("PATCH", f"/tags/{target['id']}", body={"name": args.new})
        if args.json:
            print_json(updated)
        elif not args.quiet:
            print(f"Renamed tag -> [{updated['id']}] {updated['name']}")
    elif args.tag_cmd == "delete":
        tags = client.request("GET", "/tags/")
        target = next((t for t in tags if str(t["id"]) == args.tag or t["name"].casefold() == args.tag.casefold()), None)
        if not target:
            raise GaiaCliError(
                f"Tag '{args.tag}' not found",
                EXIT_NOT_FOUND,
                error_code="not_found",
                hint="Run 'gaia tag list' to inspect valid tag IDs and names.",
            )
        if getattr(args, "dry_run", False):
            payload = {"dry_run": True, "action": "delete_tag", "tag_id": target["id"], "name": target["name"]}
            if args.json:
                print_json(payload)
            else:
                print(f"[dry-run] Would delete tag [{target['id']}] {target['name']}")
            return
        res = client.request("DELETE", f"/tags/{target['id']}")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Deleted tag [{target['id']}] {target['name']}")
    elif args.tag_cmd in {"add", "rm", "set"}:
        vid = _vault_id_opt(client, getattr(args, "vault", None))
        item_ids = resolve_item_ids(client, [args.target], vault_id=vid)
        tag_list = [t.strip() for t in args.tags if t.strip()]
        if getattr(args, "dry_run", False):
            op_map = {"add": "tag_add", "rm": "tag_remove", "set": "tag_set"}
            res = client.request(
                "POST",
                "/catalog/batch",
                body={
                    "operations": [
                        {
                            "op": op_map[args.tag_cmd],
                            "item_ids": item_ids,
                            "tags": tag_list,
                            "recursive": bool(args.recursive),
                        }
                    ],
                    "dry_run": True,
                },
            )
            if args.json:
                print_json(res, rev=res.get("rev"))
            else:
                print(f"[dry-run] Would {args.tag_cmd} tags {tag_list} on {len(item_ids)} item(s)")
            return
        body: dict[str, Any] = {"item_ids": item_ids, "recursive": bool(args.recursive)}
        if args.tag_cmd == "add":
            body["add"] = tag_list
        elif args.tag_cmd == "rm":
            body["remove"] = tag_list
        else:
            body["set"] = tag_list
        res = client.request("POST", "/items/bulk-tags", body=body)
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Updated tags on {res.get('updated_count', 0)} item(s)")


def _parse_meta_assignments(pairs: list[str]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    int_fields = {"bpm", "release_year", "track_number", "disc_number"}
    float_fields = {"lufs_integrated", "lufs_short_term_max", "lufs_momentary_max", "lufs_median", "true_peak_dbtp"}
    bool_fields = {"is_loop"}
    for raw in pairs:
        if "=" not in raw:
            raise GaiaCliError(f"Assignment '{raw}' must be field=value", EXIT_VALIDATION)
        k, v = raw.split("=", 1)
        k = k.strip()
        v_s = v.strip()
        if not k:
            raise GaiaCliError(f"Invalid assignment '{raw}'", EXIT_VALIDATION)
        if v_s.casefold() in {"null", "none"}:
            fields[k] = None
        elif k in int_fields:
            try:
                fields[k] = int(float(v_s))
            except ValueError as exc:
                raise GaiaCliError(f"Field '{k}' expects an integer, got '{v_s}'", EXIT_VALIDATION) from exc
        elif k in float_fields:
            try:
                fields[k] = float(v_s)
            except ValueError as exc:
                raise GaiaCliError(f"Field '{k}' expects a number, got '{v_s}'", EXIT_VALIDATION) from exc
        elif k in bool_fields:
            fields[k] = v_s.casefold() in {"1", "true", "yes"}
        else:
            fields[k] = v_s
    return fields


def _cmd_meta(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    # Split targets vs field=value assignments (everything containing '=' at the tail is an assignment)
    assignments = [a for a in args.args if "=" in a]
    targets = [a for a in args.args if "=" not in a]
    if not targets or not assignments:
        raise GaiaCliError("Usage: gaia meta set <ITEMS...> field=value ...", EXIT_VALIDATION)
    item_ids = resolve_item_ids(client, targets, vault_id=vid)
    fields = _parse_meta_assignments(assignments)
    if args.type:
        fields["type"] = args.type
    type_filter = [t.strip() for t in args.type_filter.split(",") if t.strip()] if args.type_filter else None
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={
                "operations": [
                    {
                        "op": "patch",
                        "item_ids": item_ids,
                        "fields": fields,
                        "recursive": bool(args.recursive),
                        "type_filter": type_filter,
                    }
                ],
                "dry_run": True,
            },
        )
        if args.json:
            print_json(res, rev=res.get("rev"))
        else:
            print(f"[dry-run] Would patch {len(item_ids)} item(s) with {fields}")
        return
    res = client.request(
        "POST",
        "/items/bulk-patch",
        body={
            "item_ids": item_ids,
            "fields": fields,
            "recursive": bool(args.recursive),
            "type_filter": type_filter,
        },
    )
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Updated metadata on {res.get('updated_count', 0)} item(s)")


def _cmd_analyze(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item_ids = resolve_item_ids(client, args.items, vault_id=vid)
    if len(item_ids) == 1 and not args.wait:
        res = client.request("POST", f"/items/{item_ids[0]}/analyze")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Analyzed [{res['id']}] {res.get('title') or res.get('absolute_path')}")
        return
    job = client.request("POST", "/items/analyze-batch", body={"item_ids": item_ids})
    task_id = job.get("task_id")
    if args.wait and task_id:
        while job.get("status") in {"queued", "running"}:
            time.sleep(0.25)
            job = client.request("GET", f"/items/analyze-batch/{task_id}")
    if args.json:
        print_json(job)
    elif not args.quiet:
        print(f"Analysis task {task_id}: {job.get('status')} ({job.get('completed', 0)}/{job.get('total', len(item_ids))})")


def _cmd_collect(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    item_ids = resolve_item_ids(client, args.items, vault_id=vid)
    if getattr(args, "dry_run", False):
        res = client.request(
            "POST",
            "/catalog/batch",
            body={"operations": [{"op": "collect", "item_ids": item_ids}], "dry_run": True},
        )
        if args.json:
            print_json(res, rev=res.get("rev"))
        else:
            print(f"[dry-run] Would collect {len(item_ids)} external item(s) into owning vault(s)")
        return
    res = client.request("POST", "/items/collect", body={"item_ids": item_ids})
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Collected {len(res)} external item(s) into owning vault(s)")


def _cmd_vault(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.vault_cmd == "list":
        vaults = client.vaults(refresh=True)
        if args.ids:
            ids = [v["id"] for v in vaults]
            if args.json:
                print_json(ids)
            else:
                for vid in ids:
                    print(vid)
            return
        if args.json:
            print_json(project_fields(vaults, args.fields))
            return
        cols = parse_fields_spec(args.fields)
        if cols:
            print_tsv([c.upper() for c in cols], [[v.get(c) for c in cols] for v in vaults])
            return
        rows = [
            [v["id"], v["storage_key"], v["name"], v.get("preview", "quick"), "online" if v.get("online", True) else "OFFLINE", v.get("path")]
            for v in vaults
        ]
        print_tsv(["ID", "KEY", "NAME", "PREVIEW", "STATUS", "PATH"], rows)
    elif args.vault_cmd == "info":
        v = resolve_vault(client, args.vault)
        if args.json:
            print_json(project_fields(v, args.fields))
        else:
            print(f"[{v['id']}] {v['name']} (key={v['storage_key']}, preview={v.get('preview')}, online={v.get('online')})")
            print(f"  Path: {v.get('path')}")
            if v.get("mirrors"):
                print(f"  Mirrors: {len(v['mirrors'])}")
    elif args.vault_cmd == "create":
        if getattr(args, "dry_run", False):
            existing = [v for v in client.vaults(refresh=True) if v["name"].casefold() == args.name.casefold()]
            payload = {
                "dry_run": True,
                "action": "create_vault",
                "name": args.name,
                "path": args.path,
                "preview": args.preview,
                "is_portable": bool(args.portable),
                "name_conflict": bool(existing),
            }
            if args.json:
                print_json(payload)
            else:
                conflict_note = " (name conflict)" if existing else ""
                print(f"[dry-run] Would create vault '{args.name}' (preview={args.preview}, portable={bool(args.portable)}){conflict_note}")
            return
        v = client.request(
            "POST",
            "/vaults/",
            body={"name": args.name, "path": args.path, "preview": args.preview, "is_portable": args.portable},
        )
        if args.json:
            print_json(v)
        elif args.ids:
            print(v["id"])
        elif not args.quiet:
            print(f"Created vault [{v['id']}] {v['name']} ({v['storage_key']}) -> {v['path']}")
    elif args.vault_cmd == "attach":
        v = client.request("POST", "/vaults/attach", body={"path": args.path, "name": args.name, "preview": args.preview})
        if args.json:
            print_json(v)
        elif not args.quiet:
            print(f"Attached vault [{v['id']}] {v['name']} -> {v['path']}")
    elif args.vault_cmd == "relocate":
        v = resolve_vault(client, args.vault)
        res = client.request("POST", f"/vaults/{v['id']}/relocate", body={"path": args.path})
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Relocated vault [{res['id']}] -> {res['path']}")
    elif args.vault_cmd == "portable-sync":
        v = resolve_vault(client, args.vault)
        res = client.request("POST", f"/vaults/{v['id']}/portable-sync")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Portable sync complete for [{res['id']}] {res['name']} (portable_rev={res.get('portable_rev')})")
    elif args.vault_cmd == "structure":
        v = resolve_vault(client, args.vault)
        res = client.request("GET", f"/vaults/{v['id']}/structure")
        if args.json:
            print_json(res, rev=res.get("rev"))
        else:
            print(f"Structure snapshot: {res['vault']['name']} (rev={res['rev']}, folders={res['folder_count']}, items={res['item_count']}, history={res['history_count']})")


def _cmd_import(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.mode == "move" and not args.yes and not args.dry_run:
        raise GaiaCliError("Import with --mode move removes originals; pass --yes to confirm or --dry-run to preview", EXIT_VALIDATION)
    vid = _vault_id_opt(client, args.vault)
    preview = client.request(
        "POST",
        "/items/import/preview",
        body={"source_path": str(Path(args.source).expanduser().resolve()), "vault_id": vid, "progressive": False},
    )
    if args.dry_run:
        if args.json:
            print_json(preview)
        else:
            stats = preview.get("stats") or {}
            print(f"[dry-run] Import preview {preview.get('preview_id')}: files={stats.get('total_files', '?')}, folders={stats.get('total_folders', '?')}")
        return

    job = client.request(
        "POST",
        "/items/import/jobs",
        body={
            "preview_id": preview["preview_id"],
            "transfer_mode": args.mode,
            "move_confirmed": args.mode == "move",
            "skip_track_analysis": bool(args.skip_analysis),
        },
    )
    if args.wait and job.get("job_id"):
        while job.get("status") in {"queued", "running"}:
            time.sleep(0.25)
            job = client.request("GET", f"/items/import/jobs/{job['job_id']}")
    if args.json:
        print_json(job)
    elif not args.quiet:
        print(f"Import job {job.get('job_id')}: {job.get('status')}")


def _cmd_sync(client: GaiaClient, args: argparse.Namespace) -> None:
    vid = _vault_id_opt(client, args.vault)
    status_path = f"/vaults/{vid}/sync-status" if vid is not None else "/vaults/sync-status"
    status = client.request("GET", status_path)
    if args.sync_cmd == "status":
        if args.json:
            print_json(status)
            return
        print(
            f"Sync [{status.get('vault_name')}]: in_sync={status.get('in_sync')} | "
            f"untracked={len(status.get('untracked') or [])} | missing={len(status.get('missing') or [])} | "
            f"moved={len(status.get('moved') or [])} | mirrors={len(status.get('mirrors') or [])}"
        )
        return

    relink_moved = (
        [{"item_id": m["item_id"], "new_path": m["new_path"]} for m in (status.get("moved") or [])]
        if (args.relink or args.all)
        else None
    )
    payload = {
        "add_all_untracked": bool(args.add_untracked or args.all),
        "mark_all_missing": bool(args.mark_missing or args.all),
        "sync_all_mirrors": bool(args.sync_mirrors or args.all),
        "relink_moved": relink_moved,
    }
    if args.dry_run:
        if args.json:
            print_json({"dry_run": True, "status": status, "planned_reconcile": payload})
        else:
            print(
                f"[dry-run] Would reconcile [{status.get('vault_name')}]: "
                f"add_untracked={payload['add_all_untracked']}, relink={len(relink_moved or [])}, "
                f"mark_missing={payload['mark_all_missing']}, sync_mirrors={payload['sync_all_mirrors']}"
            )
        return
    rec_path = f"/vaults/{vid}/reconcile" if vid is not None else "/vaults/reconcile"
    res = client.request("POST", rec_path, body=payload)
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(
            f"Reconciled: added={res.get('added_count', 0)}, relinked={res.get('relinked_count', 0)}, "
            f"marked_missing={res.get('marked_missing_count', 0)}, mirrored={res.get('mirrored_count', 0)}, in_sync={res.get('in_sync')}"
        )


def _cmd_mirror(client: GaiaClient, args: argparse.Namespace) -> None:
    v = resolve_vault(client, args.vault)
    vid = int(v["id"])
    if args.mirror_cmd == "list":
        mirrors = client.request("GET", f"/vaults/{vid}/mirrors")
        if args.json:
            print_json(mirrors)
            return
        if not mirrors:
            print("(no mirrors)")
            return
        rows = [[m["id"], m["mode"], m.get("enabled"), m.get("target_folder_path") or "/", m["source_path"]] for m in mirrors]
        print_tsv(["ID", "MODE", "ENABLED", "TARGET", "SOURCE"], rows)
    elif args.mirror_cmd == "add":
        m = client.request(
            "POST",
            f"/vaults/{vid}/mirrors",
            body={
                "source_path": str(Path(args.source).expanduser().resolve()),
                "target_folder_path": args.target or "",
                "mode": args.mode,
                "enabled": True,
            },
        )
        if args.json:
            print_json(m)
        elif not args.quiet:
            print(f"Added mirror [{m['id']}] ({m['mode']}) {m['source_path']}")
    elif args.mirror_cmd == "sync":
        res = client.request("POST", f"/vaults/{vid}/mirrors/{int(args.mirror_id)}/sync")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Synced mirror #{args.mirror_id}")
    elif args.mirror_cmd == "rm":
        res = client.request("DELETE", f"/vaults/{vid}/mirrors/{int(args.mirror_id)}")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Removed mirror #{args.mirror_id}")


def _cmd_playlist(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.playlist_cmd == "list":
        pls = client.request("GET", "/playlists/")
        if args.ids:
            ids = [p["id"] for p in pls]
            if args.json:
                print_json(ids)
            else:
                for pid in ids:
                    print(pid)
            return
        if args.json:
            print_json(project_fields(pls, args.fields))
            return
        if not pls:
            print("(no playlists)")
            return
        cols = parse_fields_spec(args.fields)
        if cols:
            print_tsv([c.upper() for c in cols], [[p.get(c) for c in cols] for p in pls])
            return
        print_tsv(["ID", "NAME", "ITEMS"], [[p["id"], p["name"], p.get("item_count", 0)] for p in pls])
    elif args.playlist_cmd == "show":
        pl = resolve_playlist(client, args.playlist)
        detail = client.request("GET", f"/playlists/{pl['id']}")
        if args.ids:
            ids = [it["id"] for it in (detail.get("items") or [])]
            if args.json:
                print_json(ids)
            else:
                for iid in ids:
                    print(iid)
            return
        if args.json:
            print_json(project_fields(detail, args.fields))
            return
        print(f"Playlist [{detail['id']}] {detail['name']} ({detail.get('item_count', 0)} items)")
        emit_items(detail.get("items") or [], as_json=False, ids_only=args.ids, fields=args.fields)
    elif args.playlist_cmd == "create":
        if_not_exists = bool(getattr(args, "if_not_exists", False))
        if getattr(args, "dry_run", False):
            pls = client.request("GET", "/playlists/")
            existing = next((p for p in pls if p["name"].casefold() == args.name.casefold()), None)
            payload = {
                "dry_run": True,
                "action": "create_playlist",
                "name": args.name,
                "already_exists": existing is not None,
                "if_not_exists": if_not_exists,
                "existing": existing,
            }
            if args.json:
                print_json(payload)
            else:
                note = f" (already exists as [{existing['id']}])" if existing else ""
                print(f"[dry-run] Would create playlist '{args.name}'{note}")
            return
        params = {"if_not_exists": True} if if_not_exists else None
        pl = client.request("POST", "/playlists/", params=params, body={"name": args.name})
        if args.json:
            print_json(pl)
        elif args.ids:
            print(pl["id"])
        elif not args.quiet:
            print(f"Created playlist [{pl['id']}] {pl['name']}")
    elif args.playlist_cmd == "rename":
        pl = resolve_playlist(client, args.playlist)
        if getattr(args, "dry_run", False):
            payload = {
                "dry_run": True,
                "action": "rename_playlist",
                "playlist_id": pl["id"],
                "old_name": pl["name"],
                "new_name": args.name,
            }
            if args.json:
                print_json(payload)
            else:
                print(f"[dry-run] Would rename playlist [{pl['id']}] '{pl['name']}' -> '{args.name}'")
            return
        updated = client.request("PATCH", f"/playlists/{pl['id']}", body={"name": args.name})
        if args.json:
            print_json(updated)
        elif not args.quiet:
            print(f"Renamed playlist [{updated['id']}] -> {updated['name']}")
    elif args.playlist_cmd == "delete":
        pl = resolve_playlist(client, args.playlist)
        if getattr(args, "dry_run", False):
            payload = {"dry_run": True, "action": "delete_playlist", "playlist_id": pl["id"], "name": pl["name"]}
            if args.json:
                print_json(payload)
            else:
                print(f"[dry-run] Would delete playlist [{pl['id']}] {pl['name']}")
            return
        res = client.request("DELETE", f"/playlists/{pl['id']}")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Deleted playlist [{pl['id']}] {pl['name']}")
    elif args.playlist_cmd == "add":
        pl = resolve_playlist(client, args.playlist)
        item_ids = resolve_item_ids(client, args.items)
        if getattr(args, "dry_run", False):
            res = client.request(
                "POST",
                "/catalog/batch",
                body={
                    "operations": [{"op": "playlist_add", "playlist_id": int(pl["id"]), "item_ids": item_ids}],
                    "dry_run": True,
                },
            )
            if args.json:
                print_json(res, rev=res.get("rev"))
            else:
                print(f"[dry-run] Would add {len(item_ids)} item(s) to playlist '{pl['name']}'")
            return
        res = client.request("POST", f"/playlists/{pl['id']}/items", body={"item_ids": item_ids})
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Added {res.get('added_count', 0)} item(s) to playlist '{pl['name']}'")
    elif args.playlist_cmd == "rm":
        pl = resolve_playlist(client, args.playlist)
        item_ids = resolve_item_ids(client, args.items)
        if getattr(args, "dry_run", False):
            res = client.request(
                "POST",
                "/catalog/batch",
                body={
                    "operations": [{"op": "playlist_remove", "playlist_id": int(pl["id"]), "item_ids": item_ids}],
                    "dry_run": True,
                },
            )
            if args.json:
                print_json(res, rev=res.get("rev"))
            else:
                print(f"[dry-run] Would remove {len(item_ids)} item(s) from playlist '{pl['name']}'")
            return
        for iid in item_ids:
            client.request("DELETE", f"/playlists/{pl['id']}/items/{iid}")
        if args.json:
            print_json({"ok": True, "removed_ids": item_ids})
        elif not args.quiet:
            print(f"Removed {len(item_ids)} item(s) from playlist '{pl['name']}'")


def _cmd_proposals(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.prop_cmd == "list":
        props = client.request("GET", "/sin-proposals/", params={"status": args.status})
        if args.ids:
            ids = [p["id"] for p in props]
            if args.json:
                print_json(ids)
            else:
                for pid in ids:
                    print(pid)
            return
        if args.json:
            print_json(project_fields(props, args.fields))
            return
        if not props:
            print("(no proposals)")
            return
        cols = parse_fields_spec(args.fields)
        if cols:
            print_tsv([c.upper() for c in cols], [[p.get(c) for c in cols] for p in props])
            return
        rows = [[p["id"], p["status"], p["field"], p.get("previous_value"), p.get("proposed_value"), p.get("absolute_path")] for p in props]
        print_tsv(["ID", "STATUS", "FIELD", "PREV", "PROPOSED", "PATH"], rows)
    elif args.prop_cmd in {"accept", "reject"}:
        res = client.request("POST", f"/sin-proposals/{int(args.proposal_id)}/{args.prop_cmd}")
        if args.json:
            print_json(res)
        elif not args.quiet:
            print(f"Proposal #{args.proposal_id} -> {res.get('status')}")


def _cmd_batch(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.source == "-":
        raw = sys.stdin.read()
    else:
        p = Path(args.source)
        if not p.is_file():
            raise GaiaCliError(f"Batch file not found: {args.source}", EXIT_NOT_FOUND)
        raw = p.read_text(encoding="utf-8")
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GaiaCliError(f"Invalid batch JSON: {exc}", EXIT_VALIDATION) from exc

    ops = doc.get("operations") if isinstance(doc, dict) else doc
    if not isinstance(ops, list):
        raise GaiaCliError("Batch JSON must be a list of operations or {'operations': [...]}", EXIT_VALIDATION)

    res = client.request(
        "POST",
        "/catalog/batch",
        body={"operations": ops, "dry_run": bool(args.dry_run)},
    )
    if args.json:
        print_json(res, rev=res.get("rev"))
        return
    if args.dry_run:
        print(f"[dry-run] Validated {len(res.get('planned') or [])} batch step(s).")
        for w in res.get("warnings") or []:
            print(f"  warn: {w}")
    elif not args.quiet:
        print(f"Executed {len(res.get('results') or [])} batch step(s) (rev={res.get('rev')}, history_op_id={res.get('history_op_id')})")


def _cmd_link(client: GaiaClient, args: argparse.Namespace) -> None:
    from_item = resolve_item(client, args.from_ref)
    to_item = resolve_item(client, args.to_ref)
    context_id = None
    if args.context:
        ctx_folder = resolve_item(client, args.context, folders_only=True)
        context_id = int(ctx_folder["id"])
    spec: dict[str, Any] = {
        "from_item_id": int(from_item["id"]),
        "to_item_id": int(to_item["id"]),
        "kind": args.kind,
    }
    if args.hidden:
        spec["visible_in_folder"] = False
    if args.label:
        spec["role"] = args.label
    if args.revision:
        spec["revision_label"] = args.revision
    if context_id is not None:
        spec["context_id"] = context_id

    if getattr(args, "dry_run", False):
        payload = {"dry_run": True, "action": "link", "planned_links": [spec]}
        if args.json:
            print_json(payload)
        else:
            print(f"[dry-run] Would link ({args.kind}): {from_item['id']} -> {to_item['id']}")
        return

    res = client.request("POST", "/links", body={"links": [spec]})
    if args.json:
        print_json(res)
        return
    if args.ids:
        for rid in (
            list(res.get("created_reference_ids") or [])
            + list(res.get("updated_reference_ids") or [])
            + list(res.get("existing_reference_ids") or [])
        ):
            print(rid)
        return
    if not args.quiet:
        created_n = len(res.get("created_reference_ids") or [])
        updated_n = len(res.get("updated_reference_ids") or [])
        existing_n = len(res.get("existing_reference_ids") or [])
        print(
            f"link ({args.kind}): {from_item['id']} -> {to_item['id']} "
            f"(created={created_n}, updated={updated_n}, existing={existing_n})"
        )


def _cmd_unlink(client: GaiaClient, args: argparse.Namespace) -> None:
    targets = list(args.targets or [])
    if not targets:
        raise GaiaCliError("Provide reference ID(s) or <from> <to>", EXIT_VALIDATION)

    ref_ids: list[int] = []
    if args.kind is None and all(t.isdigit() for t in targets):
        ref_ids = [int(t) for t in targets]
    elif len(targets) == 2:
        from_item = resolve_item(client, targets[0])
        to_item = resolve_item(client, targets[1])
        links_data = client.request("GET", f"/items/{int(from_item['id'])}/links")
        kind_filter = (args.kind or "").strip().lower()
        kind_aliases = {"alias": "link", "derived": "link"}
        kind_filter = kind_aliases.get(kind_filter, kind_filter)
        for entry in links_data.get("outgoing") or []:
            if int(entry["item"]["id"]) != int(to_item["id"]):
                continue
            if kind_filter and str(entry.get("kind") or "").lower() != kind_filter:
                continue
            ref_ids.append(int(entry["reference_id"]))
        if not ref_ids:
            raise GaiaCliError(
                f"No matching link found from #{from_item['id']} to #{to_item['id']}",
                EXIT_NOT_FOUND,
            )
    else:
        raise GaiaCliError(
            "Usage: gaia unlink <reference_id...> | gaia unlink <from> <to> [--kind K]",
            EXIT_VALIDATION,
        )

    if getattr(args, "dry_run", False):
        payload = {"dry_run": True, "action": "unlink", "reference_ids": ref_ids}
        if args.json:
            print_json(payload)
        else:
            print(f"[dry-run] Would remove {len(ref_ids)} link(s): {ref_ids}")
        return

    res = client.request("POST", "/links/delete", body={"reference_ids": ref_ids})
    if args.json:
        print_json(res)
        return
    if not args.quiet:
        print(f"unlink: removed {res.get('removed_count', 0)} link(s)")


def _cmd_links(client: GaiaClient, args: argparse.Namespace) -> None:
    item = resolve_item(client, args.item)
    data = client.request("GET", f"/items/{int(item['id'])}/links")
    if args.ids:
        ref_ids = [
            entry["reference_id"]
            for entry in list(data.get("outgoing") or []) + list(data.get("incoming") or [])
        ]
        if args.json:
            print_json(ref_ids)
        else:
            for rid in ref_ids:
                print(rid)
        return
    if args.json:
        print_json(project_fields(data, args.fields))
        return
    outgoing = list(data.get("outgoing") or [])
    incoming = list(data.get("incoming") or [])
    if not outgoing and not incoming:
        print(f"(no links for #{item['id']})")
        return
    for label, rows in (("Outgoing", outgoing), ("Incoming", incoming)):
        if not rows:
            continue
        print(f"{label} ({len(rows)}):")
        print_tsv(
            ["REF_ID", "KIND", "VIS", "ROLE", "REV", "ITEM", "CONTEXT"],
            [
                [
                    entry["reference_id"],
                    entry["kind"],
                    "vis" if entry.get("visible_in_folder") else "hid",
                    entry.get("role") or "-",
                    entry.get("revision_label") or "-",
                    f"[{entry['item']['id']}] {entry['item']['title']}",
                    f"[{entry['context']['id']}] {entry['context']['title']}",
                ]
                for entry in rows
            ],
        )


def _cmd_project(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.project_cmd == "create":
        vid = _vault_id_opt(client, args.vault)
        parent_id = None
        if args.parent:
            parent_item = resolve_item(client, args.parent, vault_id=vid, folders_only=True)
            parent_id = int(parent_item["id"])
            if vid is None:
                vid = int(parent_item["vault_id"])
        body = {
            "name": args.name,
            "project_type": "project",
            "vault_id": vid,
            "parent_id": parent_id,
            "project_kind": args.kind,
            "editor_engine": args.engine,
        }
        if getattr(args, "dry_run", False):
            payload = {"dry_run": True, "action": "create_project", "planned": body}
            if args.json:
                print_json(payload)
            else:
                print(f"[dry-run] Would create project '{args.name}' (vault_id={vid}, parent_id={parent_id}, engine={args.engine})")
            return
        proj = client.request("POST", "/projects/", body=body)
        if args.json:
            print_json(proj)
        elif args.ids:
            print(proj["id"])
        elif not args.quiet:
            print(f"Created project [{proj['id']}] {proj.get('title') or args.name} (engine={proj.get('editor_engine')}) -> {proj.get('absolute_path')}")


def _parse_segment_arg(raw: str, idx: int) -> dict[str, Any]:
    parts = raw.split(":")
    if len(parts) == 3:
        label, s_raw, e_raw = parts
    elif len(parts) == 2:
        label, (s_raw, e_raw) = f"cut-{idx:02d}", parts
    else:
        raise GaiaCliError(f"Invalid --segment '{raw}' (expected LABEL:START_FRAME:END_FRAME)", EXIT_VALIDATION)
    try:
        start_f = int(s_raw)
        end_f = int(e_raw)
    except ValueError as exc:
        raise GaiaCliError(f"Invalid frame numbers in --segment '{raw}'", EXIT_VALIDATION) from exc
    if start_f < 0 or end_f <= start_f:
        raise GaiaCliError(f"Invalid range in --segment '{raw}'", EXIT_VALIDATION)
    return {"id": f"cut-{idx:02d}", "label": label.strip() or f"cut-{idx:02d}", "start_frame": start_f, "end_frame": end_f}


def _poll_media_job(client: GaiaClient, job_id: str) -> dict[str, Any]:
    while True:
        job = client.request("GET", f"/media-jobs/{job_id}")
        if job.get("status") in {"completed", "failed"}:
            return job
        time.sleep(0.2)


def _build_export_payload_from_args(client: GaiaClient, args: argparse.Namespace) -> dict[str, Any]:
    if not args.source:
        raise GaiaCliError("Provide <SOURCE> or --manifest FILE", EXIT_VALIDATION)
    source = resolve_item(client, args.source)
    vid = _vault_id_opt(client, args.vault)
    project_id = None
    folder_id = None
    dest_mode = "vault"
    if args.project:
        proj = resolve_item(client, args.project, vault_id=vid, folders_only=True)
        project_id = int(proj["id"])
        dest_mode = "project"
        if args.folder:
            folder = resolve_item(client, args.folder, vault_id=int(proj["vault_id"]), folders_only=True)
            folder_id = int(folder["id"])
    elif args.dir:
        dest_mode = "external_folder"
    elif args.folder:
        folder = resolve_item(client, args.folder, vault_id=vid, folders_only=True)
        folder_id = int(folder["id"])
        vid = int(folder["vault_id"])
        dest_mode = "vault"

    layers = []
    if args.layers:
        raw_layers = [tok.strip() for tok in args.layers.split(",") if tok.strip()]
        for lid in resolve_item_ids(client, raw_layers):
            layers.append({"item_id": int(lid), "pre_gain_db": 0.0, "volume": 1.0, "muted": False, "solo": False})

    segments = [_parse_segment_arg(s, i) for i, s in enumerate(args.segment or [], start=1)]
    return {
        "source_item_id": int(source["id"]),
        "main_start_frame": args.start_frame,
        "main_end_frame": args.end_frame,
        "main_start_sec": args.start_sec,
        "main_end_sec": args.end_sec,
        "segments": segments,
        "layers": layers,
        "normalize": bool(args.normalize),
        "target_peak_db": float(args.target_peak_db),
        "output_format": args.format,
        "export_mode": args.mode,
        "virtual": bool(getattr(args, "virtual", False)),
        "destination": {
            "mode": dest_mode,
            "vault_id": vid if dest_mode == "vault" else None,
            "folder_id": folder_id,
            "directory_path": str(Path(args.dir).expanduser().resolve()) if args.dir else None,
            "project_id": project_id,
            "filename": args.name,
            "existing_output": args.existing,
            "set_master": bool(args.set_master),
            "link_sources": not bool(args.no_source_links),
        },
    }


def _cmd_export(client: GaiaClient, args: argparse.Namespace) -> None:
    if args.manifest:
        if args.manifest == "-":
            raw = sys.stdin.read()
        else:
            p = Path(args.manifest)
            if not p.is_file():
                raise GaiaCliError(f"Export manifest not found: {args.manifest}", EXIT_NOT_FOUND)
            raw = p.read_text(encoding="utf-8")
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GaiaCliError(f"Invalid export manifest JSON: {exc}", EXIT_VALIDATION) from exc
        entries = doc.get("exports") if isinstance(doc, dict) else doc
        if not isinstance(entries, list) or not entries:
            raise GaiaCliError("Export manifest must be a non-empty JSON array or {'exports': [...]}", EXIT_VALIDATION)
    else:
        entries = [_build_export_payload_from_args(client, args)]

    if args.dry_run:
        conflicts_out = []
        errors_out = []
        for idx, payload in enumerate(entries):
            try:
                res = client.request("POST", "/editor/export/conflicts", body=payload)
                c = res.get("conflicts") or []
                if c:
                    conflicts_out.append({"index": idx, "conflicts": c})
            except GaiaCliError as exc:
                errors_out.append({"index": idx, "error": str(exc)})
        summary = {"dry_run": True, "count": len(entries), "conflicts": conflicts_out, "errors": errors_out}
        if args.json:
            print_json(summary)
        else:
            print(f"[dry-run] Checked {len(entries)} export(s): conflicts={len(conflicts_out)}, errors={len(errors_out)}")
            for e in errors_out:
                print(f"  error[{e['index']}]: {e['error']}")
            for c in conflicts_out:
                print(f"  conflict[{c['index']}]: {c['conflicts']}")
        if errors_out:
            raise GaiaCliError(f"Dry-run found {len(errors_out)} validation error(s)", EXIT_VALIDATION)
        return

    results = []
    errors = []
    created_ids = []
    for idx, payload in enumerate(entries):
        try:
            started = client.request("POST", "/editor/export", body=payload)
            job = _poll_media_job(client, started["job_id"])
            if job.get("status") != "completed":
                raise GaiaCliError(job.get("error") or f"Export job {started['job_id']} failed", 1)
            res = job.get("result") or {}
            items = res.get("items") or []
            created_ids.extend(int(it["id"]) for it in items if it.get("id") is not None)
            results.append({"index": idx, "status": "completed", "result": res})
        except GaiaCliError as exc:
            errors.append({"index": idx, "error": str(exc)})
            if not args.continue_on_error:
                raise

    if args.json:
        print_json({
            "completed": len(results),
            "failed": len(errors),
            "created_item_ids": created_ids,
            "errors": errors,
            "results": results,
        })
        return
    if args.ids:
        for cid in created_ids:
            print(cid)
        return
    if not args.quiet:
        print(f"Exported {len(results)} batch(es) ({len(created_ids)} item(s) created, {len(errors)} failed)")
        for e in errors:
            print(f"  error[{e['index']}]: {e['error']}")


def _cmd_render(client: GaiaClient, args: argparse.Namespace) -> None:
    item_ids: list[int] = []
    for ref in args.items:
        it = resolve_item(client, ref)
        item_ids.append(int(it["id"]))
    payload = {
        "item_ids": item_ids,
        "recursive": bool(args.recursive),
        "output_format": str(args.format or "wav"),
        "dry_run": bool(args.dry_run),
    }
    res = client.request("POST", "/items/materialize", body=payload)
    if args.json:
        print_json(res)
        return
    if args.dry_run:
        print(f"Dry-run: {res.get('count', 0)} virtual cut(s) would be rendered to {args.format.upper()}.")
        for it in res.get("items") or []:
            print(f"  #{it['id']} [{it['type']}] {it['title']}")
        return
    print(f"Rendered {res.get('count', 0)} virtual cut(s) ({res.get('failed', 0)} failed).")
    for err in res.get("errors") or []:
        print(f"  error #{err.get('item_id')}: {err.get('error')}")


def _cmd_origin(client: GaiaClient, args: argparse.Namespace) -> None:
    item = resolve_item(client, args.item)
    res = client.request("GET", f"/items/{int(item['id'])}/cut-origin", params={"context_sec": args.context_sec})
    if args.json:
        print_json(res)
        return
    if not res.get("has_origin"):
        print(f"#{item['id']} has no cut_origin metadata.")
        return
    orig = res.get("cut_origin") or {}
    status = "online" if res.get("available") else f"UNAVAILABLE ({res.get('reason')})"
    print(
        f"Origin for #{item['id']} [{status}] | vault={res.get('source_vault_name')} | "
        f"frames={orig.get('start_frame')}..{orig.get('end_frame')} @ {orig.get('sample_rate')}Hz | "
        f"mode={orig.get('export_mode')} | layers={len(orig.get('layers') or [])}"
    )


def _cmd_recut(client: GaiaClient, args: argparse.Namespace) -> None:
    item = resolve_item(client, args.item)
    cur = client.request("GET", f"/items/{int(item['id'])}/cut-origin", params={"context_sec": 1.0})
    if not cur.get("has_origin"):
        raise GaiaCliError(f"Item #{item['id']} has no cut_origin metadata", EXIT_VALIDATION)
    orig = cur.get("cut_origin") or {}
    sr = int(orig.get("sample_rate") or 48000)
    s_f = int(args.start_frame) if args.start_frame is not None else int(orig.get("start_frame") or 0)
    e_f = int(args.end_frame) if args.end_frame is not None else int(orig.get("end_frame") or 0)
    if args.nudge_start_ms is not None:
        s_f = max(0, s_f + int(round(float(args.nudge_start_ms) * sr / 1000.0)))
    if args.nudge_end_ms is not None:
        e_f = max(s_f + 1, e_f + int(round(float(args.nudge_end_ms) * sr / 1000.0)))
    mode = "new_version" if args.new_version else "replace"
    if getattr(args, "dry_run", False):
        payload = {
            "dry_run": True,
            "action": "recut",
            "item_id": int(item["id"]),
            "start_frame": s_f,
            "end_frame": e_f,
            "sample_rate": sr,
            "mode": mode,
        }
        if args.json:
            print_json(payload)
        else:
            print(f"[dry-run] Would recut #{item['id']} ({mode}): frames={s_f}..{e_f} @ {sr}Hz")
        return
    res = client.request(
        "POST",
        f"/items/{int(item['id'])}/recut",
        body={
            "start_frame": s_f,
            "end_frame": e_f,
            "mode": mode,
        },
    )
    if args.json:
        print_json(res)
    elif not args.quiet:
        print(f"Recut #{item['id']} ({res.get('mode')}): frames={s_f}..{e_f}")


def _cmd_link_exports(client: GaiaClient, args: argparse.Namespace) -> None:
    exports_folder = resolve_item(client, args.exports_folder, folders_only=True)
    scope_folder_id = None
    scope_vault_id = None
    if args.scope:
        v_prefix, sub_ref = split_vault_prefix(args.scope)
        if v_prefix is not None and not sub_ref:
            scope_vault_id = int(resolve_vault(client, v_prefix)["id"])
        else:
            scope_folder = resolve_item(client, args.scope, folders_only=True)
            scope_folder_id = int(scope_folder["id"])

    proposal_res = client.request(
        "POST",
        "/links/propose-exports",
        body={
            "exports_folder_id": int(exports_folder["id"]),
            "scope_folder_id": scope_folder_id,
            "vault_id": scope_vault_id,
        },
    )
    proposals = list(proposal_res.get("proposals") or [])

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow([
                "status",
                "export_id",
                "export_path",
                "source_folder_id",
                "source_folder_path",
                "rule",
                "role",
                "revision_label",
                "confidence",
                "reason",
            ])
            for p in proposals:
                writer.writerow([
                    p.get("status"),
                    p.get("export_id"),
                    p.get("export_path"),
                    p.get("source_folder_id") or "",
                    p.get("source_folder_path") or "",
                    p.get("rule") or "",
                    p.get("role") or "",
                    p.get("revision_label") or "",
                    p.get("confidence") or 0.0,
                    p.get("reason") or "",
                ])

    applied_batches: list[dict[str, Any]] = []
    created_count = 0
    if args.apply:
        unique_props = [p for p in proposals if p.get("status") == "unique" and p.get("source_folder_id")]
        batch_size = max(1, int(args.batch_size))
        for start in range(0, len(unique_props), batch_size):
            chunk = unique_props[start : start + batch_size]
            specs = []
            for p in chunk:
                attrs = {"stem_role": p["role"]} if p.get("role") else {}
                specs.append(
                    {
                        "from_item_id": int(p["source_folder_id"]),
                        "to_item_id": int(p["export_id"]),
                        "kind": "link",
                        "visible_in_folder": True,
                        "role": "export",
                        "revision_label": p.get("revision_label"),
                        "attributes": attrs,
                    }
                )
            res = client.request("POST", "/links", body={"links": specs})
            created_count += len(res.get("created_reference_ids") or [])
            applied_batches.append(res)

    payload = {
        **proposal_res,
        "dry_run": not bool(args.apply),
        "applied_created_count": created_count,
        "batches": len(applied_batches),
    }
    if args.json:
        print_json(payload)
        return
    if args.ids:
        for p in proposals:
            if p.get("status") == "unique":
                print(p["export_id"])
        return
    counts = proposal_res.get("counts") or {}
    mode_tag = "applied" if args.apply else "dry-run"
    print(
        f"link-exports [{mode_tag}] exports={proposal_res.get('total_exports', 0)} "
        f"unique={counts.get('unique', 0)} needs_review={counts.get('needs_review', 0)} "
        f"ambiguous={counts.get('ambiguous', 0)} "
        f"unmatched={counts.get('unmatched', 0)} already_linked={counts.get('already_linked', 0)}"
        + (f" created={created_count}" if args.apply else "")
    )
    if not args.quiet:
        shown = [p for p in proposals if p.get("status") in {"unique", "needs_review", "ambiguous"}]
        if shown:
            print_tsv(
                ["STATUS", "EXPORT_ID", "EXPORT", "FOLDER_ID", "SOURCE_FOLDER", "RULE", "ROLE", "REV", "REASON"],
                [
                    [
                        p["status"],
                        p["export_id"],
                        p.get("export_title") or "",
                        p.get("source_folder_id") or "-",
                        p.get("source_folder_title") or f"({len(p.get('candidates') or [])} candidates)",
                        p.get("rule") or "-",
                        p.get("role") or "-",
                        p.get("revision_label") or "-",
                        p.get("reason") or "-",
                    ]
                    for p in shown
                ],
            )


def build_parser() -> argparse.ArgumentParser:
    common = _make_common_parser()
    parser = _GaiaArgumentParser(
        prog="gaia",
        description="Lightweight agent-first CLI for GAIA vaults, folders, tags, trash, and history.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", parents=[common], help="Show GAIA server health, vaults, projects, playlists, trash, and proposals")

    p_schema = sub.add_parser(
        "schema",
        parents=[common],
        help="Emit dynamic CLI command/flag schema (and optional live OpenAPI summary)",
    )
    p_schema.add_argument("command_name", nargs="?", help="Optional top-level command name to inspect")
    p_schema.add_argument("--include-openapi", action="store_true", help="Include compact summary of live GAIA /openapi.json")

    p_tree = sub.add_parser("tree", parents=[common], help="Print compact folder tree with counts")
    p_tree.add_argument("target", nargs="?", help="Optional vault or folder selector")
    p_tree.add_argument("--vault", "-v", help="Filter by vault ID, storage_key, or name")
    p_tree.add_argument("--depth", "-d", type=int, default=3)

    p_ls = sub.add_parser("ls", parents=[common], help="List direct children of a folder or vault root")
    p_ls.add_argument("target", nargs="?", help="Folder or vault:/ path")
    p_ls.add_argument("--vault", "-v")
    p_ls.add_argument("--sort", default="path")
    p_ls.add_argument("--order", default="asc")
    p_ls.add_argument("--limit", "-l", type=int, default=100)
    p_ls.add_argument("--offset", type=int, default=0)

    p_search = sub.add_parser("search", parents=[common], help="Search and filter items across vaults")
    p_search.add_argument("query", nargs="*", help="Optional search text")
    p_search.add_argument("--vault", "-v")
    p_search.add_argument("--under", help="Scope search inside folder subtree")
    p_search.add_argument("--type", "-t", help="Comma-separated types (sample,track,audio,folder,project,sample_pack...)")
    p_search.add_argument("--tag", action="append", help="Require tag (repeatable)")
    p_search.add_argument("--any-tag", action="append", help="Match any listed tag")
    p_search.add_argument("--exclude-tag", action="append", help="Exclude items with tag")
    p_search.add_argument("--untagged", action="store_true")
    p_search.add_argument("--bpm", help="Exact BPM or range MIN..MAX")
    p_search.add_argument("--bpm-min", type=float)
    p_search.add_argument("--bpm-max", type=float)
    p_search.add_argument("--key")
    p_search.add_argument("--loop", action="store_true")
    p_search.add_argument("--no-loop", action="store_true")
    p_search.add_argument("--storage", choices=["managed", "external_reference"])
    p_search.add_argument("--availability")
    p_search.add_argument("--missing", action="store_true")
    p_search.add_argument("--ext", help="File extension filter (e.g. wav)")
    p_search.add_argument("--duplicates", action="store_true")
    p_search.add_argument("--sort", default="path")
    p_search.add_argument("--order", default="asc")
    p_search.add_argument("--limit", "-l", type=int, default=50)
    p_search.add_argument("--offset", type=int, default=0)

    p_inspect = sub.add_parser("inspect", parents=[common], help="Inspect full item metadata & ancestry")
    p_inspect.add_argument("item")
    p_inspect.add_argument("--vault", "-v")

    p_mkdir = sub.add_parser("mkdir", parents=[common], help="Create a folder (supports -p for nested paths)")
    p_mkdir.add_argument("path")
    p_mkdir.add_argument("--vault", "-v")
    p_mkdir.add_argument("--parent")
    p_mkdir.add_argument("-p", "--parents", action="store_true")
    p_mkdir.add_argument("--dry-run", action="store_true", help="Preview folder creation without mutating disk or DB")

    p_mv = sub.add_parser(
        "mv",
        parents=[common],
        help="Move, copy, or alias-reference items into a folder or vault:/",
        description=(
            "Move, copy, or create visible virtual-folder aliases for items.\n"
            "Destination may be a folder ID, vault:/path/to/folder (must already exist; create with mkdir -p), "
            "or vault:/ for the vault root.\n"
            "Moves of external_reference items are DB-only and never touch files on disk.\n"
            "With --reference into a folder, GAIA creates visible, undoable folder aliases that show in "
            "tree, ls, and search --under without duplicating or locking the original file "
            "(remove aliases with 'gaia unref <items...> <folder>' or 'gaia undo')."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_mv.add_argument(
        "items",
        nargs="+",
        help="Item IDs/selectors (or '-' for stdin) followed by destination folder ID, vault:/path, or vault:/",
    )
    p_mv.add_argument("--vault", "-v", help="Scope item/folder resolution to vault")
    p_mv.add_argument("--copy", action="store_true", help="Copy files into the destination folder or vault")
    p_mv.add_argument(
        "--reference",
        action="store_true",
        help="Add visible, undoable alias references into a target folder (DB-only; never touches disk)",
    )
    p_mv.add_argument("--dry-run", action="store_true", help="Preview planned move/copy/reference without mutating")

    p_unref = sub.add_parser(
        "unref",
        parents=[common],
        help="Remove virtual-folder alias references without touching originals",
        description=(
            "Remove alias references of one or more items from a virtual folder.\n"
            "Does not move, delete, or alter the original items or any files on disk; undoable via 'gaia undo'."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_unref.add_argument(
        "items",
        nargs="+",
        help="Item IDs/selectors (or '-' for stdin) followed by folder ID or vault:/path",
    )
    p_unref.add_argument("--vault", "-v", help="Scope item/folder resolution to vault")
    p_unref.add_argument("--dry-run", action="store_true", help="Preview alias removal without mutating")

    p_ren = sub.add_parser("rename", parents=[common], help="Rename a managed folder on disk or item title")
    p_ren.add_argument("item")
    p_ren.add_argument("name")
    p_ren.add_argument("--vault", "-v")
    p_ren.add_argument("--title-only", action="store_true")
    p_ren.add_argument("--dry-run", action="store_true", help="Preview rename without mutating")

    p_dis = sub.add_parser("dissolve", parents=[common], help="Dissolve folder container into its parent")
    p_dis.add_argument("folder")
    p_dis.add_argument("--vault", "-v")
    p_dis.add_argument("--dry-run", action="store_true", help="Preview folder dissolve without mutating")

    p_rm = sub.add_parser("rm", parents=[common], help="Move items/folders to restorable Virtual Trash")
    p_rm.add_argument("items", nargs="+")
    p_rm.add_argument("--vault", "-v")
    p_rm.add_argument("--dry-run", action="store_true", help="Preview moving items to Virtual Trash without mutating")

    p_trash = sub.add_parser("trash", parents=[common], help="Inspect, restore, or empty the Virtual Trash Bin")
    tsub = p_trash.add_subparsers(dest="trash_cmd", required=True)
    pt_list = tsub.add_parser("list", parents=[common])
    pt_list.add_argument("--vault", "-v")
    pt_res = tsub.add_parser("restore", parents=[common])
    pt_res.add_argument("trash_ids", nargs="+", type=int)
    pt_res.add_argument("--dry-run", action="store_true", help="Preview trash restore without mutating")
    pt_purge = tsub.add_parser("purge", parents=[common])
    pt_purge.add_argument("trash_ids", nargs="+", type=int)
    pt_purge.add_argument("--vault", "-v")
    pt_purge.add_argument("--yes", action="store_true")
    pt_purge.add_argument("--dry-run", action="store_true", help="Preview permanent purge without deleting")
    pt_empty = tsub.add_parser("empty", parents=[common])
    pt_empty.add_argument("--vault", "-v")
    pt_empty.add_argument("--yes", action="store_true")
    pt_empty.add_argument("--dry-run", action="store_true", help="Preview emptying trash without deleting")

    p_hist = sub.add_parser("history", parents=[common], help="Show append-only vault operation history")
    p_hist.add_argument("--vault", "-v")
    p_hist.add_argument("--filter-actor")
    p_hist.add_argument("--op")
    p_hist.add_argument("--limit", "-l", type=int, default=20)

    p_undo = sub.add_parser("undo", parents=[common], help="Undo latest or specific reversible operation")
    p_undo.add_argument("op_id", nargs="?", type=int)
    p_undo.add_argument("--dry-run", action="store_true", help="Preview which history entry would be undone")

    p_tag = sub.add_parser("tag", parents=[common], help="Manage tags and bulk-tag items or folders")
    tag_sub = p_tag.add_subparsers(dest="tag_cmd", required=True)
    tl = tag_sub.add_parser("list", parents=[common])
    tl.add_argument("--limit", type=int, default=500)
    tc = tag_sub.add_parser("create", parents=[common])
    tc.add_argument("name")
    tc.add_argument("--if-not-exists", action="store_true", help="Return existing tag instead of 409 conflict")
    tc.add_argument("--dry-run", action="store_true", help="Preview tag creation without mutating")
    tr = tag_sub.add_parser("rename", parents=[common])
    tr.add_argument("old")
    tr.add_argument("new")
    tr.add_argument("--dry-run", action="store_true", help="Preview tag rename without mutating")
    td = tag_sub.add_parser("delete", parents=[common])
    td.add_argument("tag")
    td.add_argument("--dry-run", action="store_true", help="Preview tag deletion without mutating")
    for act in ("add", "rm", "set"):
        pt_act = tag_sub.add_parser(act, parents=[common])
        pt_act.add_argument("target", help="Item/folder selector or '-' for stdin IDs")
        pt_act.add_argument("tags", nargs="+")
        pt_act.add_argument("--vault", "-v")
        pt_act.add_argument("--recursive", "-r", action="store_true")
        pt_act.add_argument("--dry-run", action="store_true", help="Preview tag mutation without writing")

    p_meta = sub.add_parser("meta", parents=[common], help="Update item metadata in bulk")
    msub = p_meta.add_subparsers(dest="meta_cmd", required=True)
    pm_set = msub.add_parser("set", parents=[common], help="Set field=value pairs on items/folders")
    pm_set.add_argument("args", nargs="+", help="<ITEMS...> field=value ...")
    pm_set.add_argument("--vault", "-v")
    pm_set.add_argument("--type", help="Reclassify type (audio, sample, track)")
    pm_set.add_argument("--type-filter")
    pm_set.add_argument("--recursive", "-r", action="store_true")
    pm_set.add_argument("--dry-run", action="store_true", help="Validate and preview metadata patch without mutating")

    p_ana = sub.add_parser("analyze", parents=[common], help="Run audio metadata analysis")
    p_ana.add_argument("items", nargs="+")
    p_ana.add_argument("--vault", "-v")
    p_ana.add_argument("--wait", action="store_true")

    p_col = sub.add_parser("collect", parents=[common], help="Collect external references into owning vault")
    p_col.add_argument("items", nargs="+")
    p_col.add_argument("--vault", "-v")
    p_col.add_argument("--dry-run", action="store_true", help="Preview collecting external references without copying")

    p_vault = sub.add_parser("vault", parents=[common], help="Manage vaults and export structure")
    vsub = p_vault.add_subparsers(dest="vault_cmd", required=True)
    vsub.add_parser("list", parents=[common])
    vi = vsub.add_parser("info", parents=[common])
    vi.add_argument("vault")
    vc = vsub.add_parser("create", parents=[common])
    vc.add_argument("name")
    vc.add_argument("--path")
    vc.add_argument("--preview", default="quick", choices=["quick", "lazy", "hidden"])
    vc.add_argument("--portable", action="store_true")
    vc.add_argument("--dry-run", action="store_true", help="Preview vault creation without mutating")
    va = vsub.add_parser("attach", parents=[common])
    va.add_argument("path")
    va.add_argument("--name")
    va.add_argument("--preview", default="quick", choices=["quick", "lazy", "hidden"])
    vr = vsub.add_parser("relocate", parents=[common])
    vr.add_argument("vault")
    vr.add_argument("path")
    vp = vsub.add_parser("portable-sync", parents=[common])
    vp.add_argument("vault")
    vs = vsub.add_parser("structure", parents=[common])
    vs.add_argument("vault")

    p_imp = sub.add_parser("import", parents=[common], help="Preview or run folder/file import")
    p_imp.add_argument("source")
    p_imp.add_argument("--vault", "-v")
    p_imp.add_argument("--mode", default="copy", choices=["copy", "keep", "move"])
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.add_argument("--wait", action="store_true")
    p_imp.add_argument("--skip-analysis", action="store_true")
    p_imp.add_argument("--yes", action="store_true")

    p_sync = sub.add_parser("sync", parents=[common], help="Check disk sync status and reconcile discrepancies")
    ssub = p_sync.add_subparsers(dest="sync_cmd", required=True)
    ss = ssub.add_parser("status", parents=[common])
    ss.add_argument("--vault", "-v")
    sr = ssub.add_parser("reconcile", parents=[common])
    sr.add_argument("--vault", "-v")
    sr.add_argument("--add-untracked", action="store_true")
    sr.add_argument("--relink", action="store_true")
    sr.add_argument("--mark-missing", action="store_true")
    sr.add_argument("--sync-mirrors", action="store_true")
    sr.add_argument("--all", action="store_true")
    sr.add_argument("--dry-run", action="store_true")

    p_mir = sub.add_parser("mirror", parents=[common], help="Manage vault mirrors")
    mir_sub = p_mir.add_subparsers(dest="mirror_cmd", required=True)
    ml = mir_sub.add_parser("list", parents=[common])
    ml.add_argument("--vault", "-v", required=True)
    ma = mir_sub.add_parser("add", parents=[common])
    ma.add_argument("--vault", "-v", required=True)
    ma.add_argument("source")
    ma.add_argument("--target", default="")
    ma.add_argument("--mode", default="reference_1to1", choices=["reference_1to1", "distill_copy"])
    ms = mir_sub.add_parser("sync", parents=[common])
    ms.add_argument("--vault", "-v", required=True)
    ms.add_argument("mirror_id", type=int)
    mr = mir_sub.add_parser("rm", parents=[common])
    mr.add_argument("--vault", "-v", required=True)
    mr.add_argument("mirror_id", type=int)

    p_pl = sub.add_parser("playlist", parents=[common], help="Manage cross-vault playlists")
    pl_sub = p_pl.add_subparsers(dest="playlist_cmd", required=True)
    pl_sub.add_parser("list", parents=[common])
    ps = pl_sub.add_parser("show", parents=[common])
    ps.add_argument("playlist")
    pc = pl_sub.add_parser("create", parents=[common])
    pc.add_argument("name")
    pc.add_argument("--if-not-exists", action="store_true", help="Return existing playlist instead of 409 conflict")
    pc.add_argument("--dry-run", action="store_true", help="Preview playlist creation without mutating")
    pr = pl_sub.add_parser("rename", parents=[common])
    pr.add_argument("playlist")
    pr.add_argument("name")
    pr.add_argument("--dry-run", action="store_true", help="Preview playlist rename without mutating")
    pd = pl_sub.add_parser("delete", parents=[common])
    pd.add_argument("playlist")
    pd.add_argument("--dry-run", action="store_true", help="Preview playlist deletion without mutating")
    pa = pl_sub.add_parser("add", parents=[common])
    pa.add_argument("playlist")
    pa.add_argument("items", nargs="+")
    pa.add_argument("--dry-run", action="store_true", help="Preview adding items to playlist without mutating")
    prm = pl_sub.add_parser("rm", parents=[common])
    prm.add_argument("playlist")
    prm.add_argument("items", nargs="+")
    prm.add_argument("--dry-run", action="store_true", help="Preview removing items from playlist without mutating")

    p_prop = sub.add_parser("proposals", parents=[common], help="Review SIN metadata proposals")
    pr_sub = p_prop.add_subparsers(dest="prop_cmd", required=True)
    prl = pr_sub.add_parser("list", parents=[common])
    prl.add_argument("--status", default="pending", choices=["pending", "accepted", "rejected"])
    pra = pr_sub.add_parser("accept", parents=[common])
    pra.add_argument("proposal_id", type=int)
    prj = pr_sub.add_parser("reject", parents=[common])
    prj.add_argument("proposal_id", type=int)

    p_batch = sub.add_parser("batch", parents=[common], help="Execute or dry-run a multi-step routine JSON file (or '-' stdin)")
    p_batch.add_argument("source", help="Path to JSON batch file or '-' for stdin")
    p_batch.add_argument("--dry-run", action="store_true")

    p_link = sub.add_parser("link", parents=[common], help="Create a DB-only directional link between two items")
    p_link.add_argument("from_ref", metavar="from", help="Origin item/folder ID or path")
    p_link.add_argument("to_ref", metavar="to", help="Target item ID or path")
    p_link.add_argument(
        "--kind",
        default="link",
        choices=["link", "version", "use", "component", "source", "supersedes"],
        help="Canonical relation kind (default: link)",
    )
    p_link.add_argument("--hidden", action="store_true", help="Keep link hidden from folder listings")
    p_link.add_argument("--label", help="Optional role label (stored in attributes.role)")
    p_link.add_argument("--revision", help="Optional revision_label (e.g. '2')")
    p_link.add_argument("--context", help="Explicit context folder ID or path")
    p_link.add_argument("--dry-run", action="store_true", help="Preview link creation without mutating")

    p_unlink = sub.add_parser("unlink", parents=[common], help="Remove links by reference ID(s) or <from> <to>")
    p_unlink.add_argument("targets", nargs="+", help="<reference_id...> or <from> <to>")
    p_unlink.add_argument("--kind", help="Optional relation kind filter when specifying <from> <to>")
    p_unlink.add_argument("--dry-run", action="store_true", help="Preview link removal without mutating")

    p_links = sub.add_parser("links", parents=[common], help="Show outgoing and incoming links for an item")
    p_links.add_argument("item", help="Item ID or path")

    p_proj = sub.add_parser("project", parents=[common], help="Manage GAIA projects")
    proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)
    pc_new = proj_sub.add_parser("create", parents=[common], help="Create a managed project inside a vault")
    pc_new.add_argument("name")
    pc_new.add_argument("--vault", "-v")
    pc_new.add_argument("--parent")
    pc_new.add_argument("--kind", default="audio", choices=["audio", "video"])
    pc_new.add_argument("--engine", default="simple_media", choices=["simple_media", "sin"])
    pc_new.add_argument("--dry-run", action="store_true", help="Preview project creation without mutating")

    p_exp = sub.add_parser("export", parents=[common], help="Non-destructively cut & export media or multitrack layers")
    p_exp.add_argument("source", nargs="?", help="Source item/multitrack/project ID or path")
    p_exp.add_argument("--manifest", help="Batch JSON file (or '-' stdin) of MediaExportRequest objects")
    p_exp.add_argument("--mode", default="mix", choices=["mix", "multitrack"])
    p_exp.add_argument("--layers", help="Comma-separated audio item IDs to export as aligned layers")
    p_exp.add_argument("--segment", action="append", help="Cut segment LABEL:START_FRAME:END_FRAME (repeatable)")
    p_exp.add_argument("--start-frame", type=int)
    p_exp.add_argument("--end-frame", type=int)
    p_exp.add_argument("--start-sec", type=float)
    p_exp.add_argument("--end-sec", type=float)
    p_exp.add_argument("--project", help="Destination project ID or path")
    p_exp.add_argument("--vault", "-v", help="Destination vault key/name/ID")
    p_exp.add_argument("--folder", help="Destination folder ID or path inside vault")
    p_exp.add_argument("--dir", help="External destination directory on disk (unregistered)")
    p_exp.add_argument("--name", help="Output filename/prefix")
    p_exp.add_argument("--format", default="wav", choices=["wav", "mp3", "mp4", "mov", "mkv", "webm"])
    p_exp.add_argument("--normalize", action="store_true")
    p_exp.add_argument("--target-peak-db", type=float, default=-1.0)
    p_exp.add_argument("--existing", default="cancel", choices=["cancel", "new_version"])
    p_exp.add_argument("--set-master", action="store_true")
    p_exp.add_argument("--no-source-links", action="store_true", help="Do not add source stems as project 'use' links (keeps derived lineage)")
    p_exp.add_argument("--virtual", action="store_true", help="Create non-destructive virtual .gcut recipe(s) without rendering WAVs")
    p_exp.add_argument("--continue-on-error", action="store_true")
    p_exp.add_argument("--dry-run", action="store_true")

    p_render = sub.add_parser("render", parents=[common], help="Materialize virtual .gcut cut(s) into real WAV / multitrack WAV files in place")
    p_render.add_argument("items", nargs="+", help="Virtual cut, folder, or project IDs/paths")
    p_render.add_argument("--recursive", "-r", action="store_true", help="Recurse into folders and projects")
    p_render.add_argument("--format", default="wav", choices=["wav", "mp3"])
    p_render.add_argument("--dry-run", action="store_true")

    p_origin = sub.add_parser("origin", parents=[common], help="Inspect portable cross-vault cut_origin provenance for a cut")
    p_origin.add_argument("item", help="Cut item or multitrack ID or path")
    p_origin.add_argument("--context-sec", type=float, default=10.0)

    p_recut = sub.add_parser("recut", parents=[common], help="Re-slice a cut from its original source stem(s)")
    p_recut.add_argument("item", help="Cut item or multitrack ID or path")
    p_recut.add_argument("--start-frame", type=int)
    p_recut.add_argument("--end-frame", type=int)
    p_recut.add_argument("--nudge-start-ms", type=float)
    p_recut.add_argument("--nudge-end-ms", type=float)
    p_recut.add_argument("--new-version", action="store_true")
    p_recut.add_argument("--dry-run", action="store_true", help="Preview new cut boundaries without rendering")

    p_lexp = sub.add_parser(
        "link-exports",
        parents=[common],
        help="Match export files to Ableton project folders and optionally link them",
    )
    p_lexp.add_argument("exports_folder", help="Exports folder ID or path")
    p_lexp.add_argument("--scope", help="Candidate scope folder or vault:/")
    lexp_mode = p_lexp.add_mutually_exclusive_group()
    lexp_mode.add_argument("--dry-run", action="store_true", help="Preview proposals without writing (default)")
    lexp_mode.add_argument("--apply", action="store_true", help="Create visible link rows for unique matches")
    p_lexp.add_argument("--batch-size", type=int, default=100, help="Batch size for --apply (default: 100)")
    p_lexp.add_argument("--csv", help="Write full proposals CSV to FILE")

    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.stdin and hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except GaiaCliError as exc:
        print_error(exc, as_json=want_json)
        return exc.exit_code
    # Normalize SUPPRESS-backed global defaults
    for flag, default in (
        ("url", None),
        ("actor", None),
        ("json", False),
        ("ids", False),
        ("fields", None),
        ("quiet", False),
    ):
        if not hasattr(args, flag):
            setattr(args, flag, default)

    client = GaiaClient(base_url=args.url, actor=args.actor)
    try:
        if args.cmd in {"mv", "unref"}:
            if len(args.items) < 2:
                usage = "gaia mv <ITEMS...> <DEST>" if args.cmd == "mv" else "gaia unref <ITEMS...> <FOLDER>"
                raise GaiaCliError(f"Usage: {usage}", EXIT_VALIDATION)
            args.dest = args.items[-1]
            args.items = args.items[:-1]

        dispatch = {
            "status": _cmd_status,
            "schema": _cmd_schema,
            "tree": _cmd_tree,
            "ls": _cmd_ls,
            "search": _cmd_search,
            "inspect": _cmd_inspect,
            "mkdir": _cmd_mkdir,
            "mv": _cmd_mv,
            "unref": _cmd_unref,
            "rename": _cmd_rename,
            "dissolve": _cmd_dissolve,
            "rm": _cmd_rm,
            "trash": _cmd_trash,
            "history": _cmd_history,
            "undo": _cmd_undo,
            "tag": _cmd_tag,
            "meta": _cmd_meta,
            "analyze": _cmd_analyze,
            "collect": _cmd_collect,
            "vault": _cmd_vault,
            "import": _cmd_import,
            "sync": _cmd_sync,
            "mirror": _cmd_mirror,
            "playlist": _cmd_playlist,
            "proposals": _cmd_proposals,
            "batch": _cmd_batch,
            "project": _cmd_project,
            "export": _cmd_export,
            "render": _cmd_render,
            "origin": _cmd_origin,
            "recut": _cmd_recut,
            "link": _cmd_link,
            "unlink": _cmd_unlink,
            "links": _cmd_links,
            "link-exports": _cmd_link_exports,
        }
        handler = dispatch[args.cmd]
        handler(client, args)
        return EXIT_OK
    except GaiaCliError as exc:
        print_error(exc, as_json=bool(args.json))
        return exc.exit_code
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass
        return EXIT_OK
    except Exception as exc:
        print_error(exc, as_json=bool(args.json))
        return 1
