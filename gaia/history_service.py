"""Append-only vault history log, SSE activity broadcasting, undo, and structure export."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from . import catalog, disk_guard, link_kinds, models, vaults

REVERSIBLE_OPS = {
    "mkdir",
    "move",
    "rename",
    "tag",
    "patch",
    "trash",
    "batch",
    "reference",
    "unreference",
    "link",
    "unlink",
}


def actor_from_request(request: Request | None, fallback: str = "ui") -> str:
    if request is None:
        return fallback
    raw = (request.headers.get("x-gaia-actor") or "").strip()
    if not raw:
        return fallback
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_", ".", ":")).strip()
    return (cleaned[:48] or fallback)


def _safe_json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _append_history_jsonl(db: Session, vault_id: int | None, entry: dict[str, Any]) -> None:
    if not vault_id:
        return
    try:
        from . import portable_vaults

        vault = vaults.get_vault(db, vault_id)
        if not vault or not portable_vaults.is_vault_online(vault):
            return
        store = vaults.vault_store(vault).resolve()
        if not store.is_dir():
            return
        gaia_dir = store / ".gaia"
        log_path = gaia_dir / "history.jsonl"
        disk_guard.assert_disk_write_allowed(db, log_path, reason="history_jsonl")
        gaia_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def serialize_history_row(row: models.VaultHistory) -> dict[str, Any]:
    before = _safe_json_loads(row.before_json)
    after = _safe_json_loads(row.after_json)
    reversible = row.undone_at is None and row.op in REVERSIBLE_OPS
    if reversible and row.op == "batch" and not (before.get("steps")):
        reversible = False
    return {
        "id": row.id,
        "ts": row.ts.isoformat() if row.ts else None,
        "vault_id": row.vault_id,
        "rev": row.rev,
        "actor": row.actor,
        "op": row.op,
        "batch_id": row.batch_id,
        "summary": row.summary,
        "before": before,
        "after": after,
        "undone_at": row.undone_at.isoformat() if row.undone_at else None,
        "reversible": reversible,
    }


def record_op(
    db: Session,
    *,
    op: str,
    summary: str,
    vault_id: int | None = None,
    actor: str = "ui",
    batch_id: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    commit: bool = True,
    broadcast: bool = True,
) -> models.VaultHistory:
    """Persist an operation in `vault_history`, append to `.gaia/history.jsonl`, and notify SSE."""
    raw_conn = catalog.unwrap_raw_connection(db)
    rev = catalog.get_library_rev(raw_conn)
    row = models.VaultHistory(
        ts=datetime.datetime.utcnow(),
        vault_id=vault_id,
        rev=rev,
        actor=(actor or "ui")[:48],
        op=op,
        batch_id=batch_id,
        summary=summary[:500],
        before_json=json.dumps(before or {}, ensure_ascii=False, separators=(",", ":"), default=str),
        after_json=json.dumps(after or {}, ensure_ascii=False, separators=(",", ":"), default=str),
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()

    payload = serialize_history_row(row)
    _append_history_jsonl(db, vault_id, payload)
    if broadcast:
        catalog.catalog_runtime.broadcast_activity(
            {
                "id": payload["id"],
                "ts": payload["ts"],
                "vault_id": payload["vault_id"],
                "rev": payload["rev"],
                "actor": payload["actor"],
                "op": payload["op"],
                "summary": payload["summary"],
            }
        )
    return row


def list_history(
    db: Session,
    *,
    vault_id: int | None = None,
    actor: str | None = None,
    op: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(int(limit), 500))
    query = db.query(models.VaultHistory)
    if vault_id is not None:
        query = query.filter(models.VaultHistory.vault_id == int(vault_id))
    if actor:
        query = query.filter(models.VaultHistory.actor == actor.strip())
    if op:
        query = query.filter(models.VaultHistory.op == op.strip())
    rows = query.order_by(models.VaultHistory.id.desc()).limit(safe_limit).all()
    return [serialize_history_row(r) for r in rows]


def _undo_single_step(db: Session, op: str, before: dict[str, Any], after: dict[str, Any], *, actor: str) -> dict[str, Any]:
    from . import crud, deletion_service, project_service, schemas, trash_service
    from .routers import items as items_router

    if op == "trash":
        trash_ids = list(after.get("trash_ids") or [])
        restored: list[dict[str, Any]] = []
        for tid in trash_ids:
            restored.append(trash_service.restore_trash_entry(db, int(tid), actor=actor, record_history=False))
        return {"restored": restored}

    if op == "rename":
        item_id = int(before["item_id"])
        item = crud.get_item(db, item_id)
        if not item:
            raise ValueError(f"Item {item_id} no longer exists")
        prev_name = before.get("title") or before.get("name")
        if not prev_name:
            raise ValueError("Missing previous name in history record")
        if isinstance(item, models.FolderItem):
            project_service.rename_folder(
                db,
                item_id,
                str(prev_name),
                title_only=bool(after.get("title_only", False)),
            )
        else:
            items_router._apply_item_update(item, schemas.ItemUpdate(title=str(prev_name)), db)
        return {"renamed_item_id": item_id, "restored_name": prev_name}

    if op == "tag":
        prev_items = before.get("items") or []
        updated_ids: list[int] = []
        for entry in prev_items:
            iid = int(entry["id"])
            item = db.query(models.Item).filter(models.Item.id == iid).first()
            if item:
                crud.set_item_tags(db, iid, list(entry.get("tags") or []), commit=False)
                updated_ids.append(iid)
        db.commit()
        return {"tag_restored_ids": updated_ids}

    if op == "patch":
        prev_items = before.get("items") or []
        updated_ids: list[int] = []
        for entry in prev_items:
            iid = int(entry["id"])
            item = crud.get_item(db, iid)
            if item:
                fields = dict(entry.get("fields") or {})
                items_router._apply_item_update(item, schemas.ItemUpdate(**fields), db)
                updated_ids.append(iid)
        return {"patch_restored_ids": updated_ids}

    if op == "move":
        prev_items = before.get("items") or []
        grouped: dict[tuple[int, int | None], list[int]] = {}
        for entry in prev_items:
            iid = int(entry["id"])
            vid = int(entry["vault_id"])
            pid = int(entry["parent_id"]) if entry.get("parent_id") is not None else None
            grouped.setdefault((vid, pid), []).append(iid)
        moved_ids: list[int] = []
        for (vid, pid), ids in grouped.items():
            if pid is not None:
                project_service.place_items(db, pid, ids, mode="move")
            else:
                vaults.place_items_in_vault(db, vid, ids, mode="move")
            moved_ids.extend(ids)
        return {"moved_back_ids": moved_ids}

    if op == "mkdir":
        folder_id = int(after["folder_id"])
        folder = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
        if not folder:
            return {"already_removed": folder_id}
        child_count = db.query(models.Item.id).filter(models.Item.parent_id == folder_id).count()
        if child_count > 0:
            raise ValueError("Cannot undo mkdir: folder is no longer empty")
        disk_path = Path(folder.absolute_path)
        if disk_path.is_dir() and any(disk_path.iterdir()):
            raise ValueError("Cannot undo mkdir: folder directory on disk is no longer empty")
        deletion_service.delete_entries(db, [schemas.ItemDeleteLocator(item_id=folder_id)])
        return {"removed_folder_id": folder_id}

    if op == "reference":
        has_created_list = "created_reference_ids" in after or "updated_reference_ids" in after
        created_ref_ids = [int(r) for r in (after.get("created_reference_ids") or [])]
        updated_before = list(before.get("updated") or [])
        created_item_ids = [int(i) for i in (after.get("created_item_ids") or [])]
        target_folder_id = after.get("target_folder_id")
        removed_ref_ids: list[int] = []
        reverted_ref_ids: list[int] = []
        removed_item_ids: list[int] = []

        if has_created_list:
            affected_contexts: set[int] = set()
            if created_ref_ids:
                refs = (
                    db.query(models.ItemReference)
                    .filter(models.ItemReference.id.in_(created_ref_ids))
                    .all()
                )
                for ref in refs:
                    affected_contexts.add(int(ref.context_id))
                    removed_ref_ids.append(int(ref.id))
                    db.delete(ref)
            for prev in updated_before:
                ref_id = prev.get("id")
                if ref_id is None:
                    continue
                ref = db.query(models.ItemReference).filter(models.ItemReference.id == int(ref_id)).first()
                if ref is None:
                    continue
                ref.visible_in_folder = bool(prev.get("visible_in_folder", False))
                if "attributes" in prev:
                    ref.attributes = dict(prev.get("attributes") or {})
                if "revision_label" in prev:
                    ref.revision_label = prev.get("revision_label")
                affected_contexts.add(int(ref.context_id))
                reverted_ref_ids.append(int(ref.id))
            if created_ref_ids or updated_before:
                db.flush()
                for ctx_id in affected_contexts:
                    folder = db.query(models.FolderItem).filter(models.FolderItem.id == ctx_id).first()
                    if folder is not None:
                        ctx_proj = project_service._find_owning_project(db, folder)
                        flabel = project_service._folder_label(folder, ctx_proj)
                        folder.content_count = project_service._count_folder_contents(
                            db, folder.id, ctx_proj.id if ctx_proj else None, flabel
                        )
                        if ctx_proj is not None and ctx_proj.storage_mode == "managed":
                            try:
                                project_service.sync_project_manifest(db, ctx_proj.id, commit=False)
                            except Exception:
                                pass
                db.commit()
        elif target_folder_id is not None and after.get("item_ids"):
            res = project_service.unreference_items(
                db, int(target_folder_id), [int(i) for i in after["item_ids"]]
            )
            removed_ref_ids = list(res.get("removed_reference_ids") or [])

        if created_item_ids:
            for iid in created_item_ids:
                item = crud.get_item(db, iid)
                if item and getattr(item, "storage_mode", "managed") == "external_reference":
                    crud.delete_item(db, iid, commit=False)
                    removed_item_ids.append(iid)
            if removed_item_ids:
                db.commit()

        return {
            "removed_reference_ids": removed_ref_ids,
            "reverted_reference_ids": reverted_ref_ids,
            "removed_item_ids": removed_item_ids,
        }

    if op == "link":
        created_ref_ids = [int(r) for r in (after.get("created_reference_ids") or [])]
        updated_before = list(before.get("updated") or [])
        removed_ref_ids: list[int] = []
        reverted_ref_ids: list[int] = []
        affected_contexts: set[int] = set()

        if created_ref_ids:
            refs = (
                db.query(models.ItemReference)
                .filter(models.ItemReference.id.in_(created_ref_ids))
                .all()
            )
            for ref in refs:
                affected_contexts.add(int(ref.context_id))
                removed_ref_ids.append(int(ref.id))
                db.delete(ref)

        for prev in updated_before:
            ref_id = prev.get("id")
            if ref_id is None:
                continue
            ref = db.query(models.ItemReference).filter(models.ItemReference.id == int(ref_id)).first()
            if ref is None:
                continue
            ref.visible_in_folder = bool(prev.get("visible_in_folder", False))
            if "attributes" in prev:
                ref.attributes = dict(prev.get("attributes") or {})
            if "revision_label" in prev:
                ref.revision_label = prev.get("revision_label")
            affected_contexts.add(int(ref.context_id))
            reverted_ref_ids.append(int(ref.id))

        db.flush()
        for ctx_id in affected_contexts:
            folder = db.query(models.FolderItem).filter(models.FolderItem.id == ctx_id).first()
            if folder is not None:
                ctx_proj = project_service._find_owning_project(db, folder)
                flabel = project_service._folder_label(folder, ctx_proj)
                folder.content_count = project_service._count_folder_contents(
                    db, folder.id, ctx_proj.id if ctx_proj else None, flabel
                )
                if ctx_proj is not None and ctx_proj.storage_mode == "managed":
                    try:
                        project_service.sync_project_manifest(db, ctx_proj.id, commit=False)
                    except Exception:
                        pass
        db.commit()
        return {
            "removed_reference_ids": removed_ref_ids,
            "reverted_reference_ids": reverted_ref_ids,
        }

    if op in {"unlink", "unreference"}:
        snapshots = list(before.get("references") or [])
        if snapshots:
            restored_ids: list[int] = []
            affected_contexts: set[int] = set()
            for snap in snapshots:
                ctx_id = snap.get("context_id")
                from_id = snap.get("from_item_id")
                to_id = snap.get("to_item_id")
                if ctx_id is None or from_id is None or to_id is None:
                    continue
                ctx_obj = db.query(models.FolderItem).filter(models.FolderItem.id == int(ctx_id)).first()
                from_obj = db.query(models.Item.id).filter(models.Item.id == int(from_id)).first()
                to_obj = db.query(models.Item.id).filter(models.Item.id == int(to_id)).first()
                if not (ctx_obj and from_obj and to_obj):
                    continue
                canonical_kind, visible, attrs = link_kinds.normalize_kind_and_defaults(
                    snap.get("relation_kind") or link_kinds.KIND_LINK,
                    visible_in_folder=snap.get("visible_in_folder"),
                    attributes=snap.get("attributes") or {},
                    default_kind=link_kinds.KIND_LINK,
                )
                existing = (
                    db.query(models.ItemReference)
                    .filter(
                        models.ItemReference.context_id == int(ctx_id),
                        models.ItemReference.from_item_id == int(from_id),
                        models.ItemReference.to_item_id == int(to_id),
                        models.ItemReference.relation_kind == canonical_kind,
                    )
                    .first()
                )
                if existing is not None:
                    restored_ids.append(int(existing.id))
                    continue
                restored = models.ItemReference(
                    context_id=int(ctx_id),
                    from_item_id=int(from_id),
                    to_item_id=int(to_id),
                    relation_kind=canonical_kind,
                    visible_in_folder=visible,
                    stage_name=snap.get("stage_name"),
                    revision_label=snap.get("revision_label"),
                    is_master=bool(snap.get("is_master", False)),
                    attributes=attrs,
                )
                db.add(restored)
                db.flush()
                restored_ids.append(int(restored.id))
                affected_contexts.add(int(ctx_id))
            for ctx_id in affected_contexts:
                folder = db.query(models.FolderItem).filter(models.FolderItem.id == ctx_id).first()
                if folder is not None:
                    ctx_proj = project_service._find_owning_project(db, folder)
                    flabel = project_service._folder_label(folder, ctx_proj)
                    folder.content_count = project_service._count_folder_contents(
                        db, folder.id, ctx_proj.id if ctx_proj else None, flabel
                    )
                    if ctx_proj is not None and ctx_proj.storage_mode == "managed":
                        try:
                            project_service.sync_project_manifest(db, ctx_proj.id, commit=False)
                        except Exception:
                            pass
            db.commit()
            return {"restored_reference_ids": restored_ids}

        if op == "unlink":
            return {"restored_reference_ids": []}
        target_folder_id = before.get("target_folder_id")
        removed_item_ids = [int(i) for i in (before.get("removed_item_ids") or [])]
        if target_folder_id is None or not removed_item_ids:
            return {"restored_reference_ids": []}
        folder = db.query(models.FolderItem).filter(models.FolderItem.id == int(target_folder_id)).first()
        if not folder:
            raise ValueError(f"Folder {target_folder_id} no longer exists")
        existing_ids = [
            int(r[0])
            for r in db.query(models.Item.id).filter(models.Item.id.in_(removed_item_ids)).all()
        ]
        if not existing_ids:
            return {"restored_reference_ids": []}
        res = project_service.place_items(db, int(target_folder_id), existing_ids, mode="reference")
        return {"restored_reference_ids": list(res.get("created_reference_ids") or [])}

    if op == "batch":
        steps = list(before.get("steps") or [])
        step_results: list[dict[str, Any]] = []
        for step in reversed(steps):
            step_op = step.get("op")
            if step_op in REVERSIBLE_OPS and step_op != "batch":
                res = _undo_single_step(
                    db,
                    step_op,
                    dict(step.get("before") or {}),
                    dict(step.get("after") or {}),
                    actor=actor,
                )
                step_results.append({"op": step_op, "result": res})
        return {"reversed_steps": step_results}

    raise ValueError(f"Operation '{op}' is not reversible")


def undo_op(db: Session, op_id: int, *, actor: str = "ui") -> dict[str, Any]:
    row = db.query(models.VaultHistory).filter(models.VaultHistory.id == op_id).first()
    if not row:
        raise LookupError("History entry not found")
    if row.undone_at is not None:
        raise ValueError("History entry has already been undone")
    if row.op not in REVERSIBLE_OPS:
        raise ValueError(f"Operation '{row.op}' is not reversible")

    before = _safe_json_loads(row.before_json)
    after = _safe_json_loads(row.after_json)
    detail = _undo_single_step(db, row.op, before, after, actor=actor)

    row.undone_at = datetime.datetime.utcnow()
    db.commit()

    undo_row = record_op(
        db,
        op="undo",
        summary=f"Undid #{row.id}: {row.summary}",
        vault_id=row.vault_id,
        actor=actor,
        before={"undone_op_id": row.id, "undone_op": row.op},
        after=detail,
    )
    return {
        "ok": True,
        "undone_id": row.id,
        "undo_history_id": undo_row.id,
        "detail": detail,
    }


def export_vault_structure(db: Session, vault_id: int) -> dict[str, Any]:
    """Export a clean vault-relative structural snapshot for diffing or future vault reconstruction."""
    vault = vaults.get_vault(db, vault_id)
    if not vault:
        raise LookupError("Vault not found")
    store = vaults.vault_store(vault).resolve()
    raw_conn = catalog.unwrap_raw_connection(db)
    catalog.catalog_runtime.ensure_schema(raw_conn)
    rev = catalog.get_library_rev(raw_conn)

    rows = catalog._pack_item_rows(raw_conn, where_sql="WHERE i.vault_id = ?", params=(int(vault.id),))
    tags_map = {str(r[0]): r[1] for r in raw_conn.execute("SELECT id, name FROM tags").fetchall()}
    hashes_by_id = {
        int(r[0]): r[1]
        for r in raw_conn.execute("SELECT id, file_hash FROM items WHERE vault_id = ?", (int(vault.id),)).fetchall()
    }

    folders: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for row in rows:
        item_id = int(row[0])
        parent_id = int(row[2]) if row[2] is not None else None
        itype = row[3]
        title = row[4]
        abs_path = row[5] or ""
        storage_mode = row[8] or "managed"
        rel_path = None
        if abs_path and storage_mode == "managed":
            try:
                rel_path = Path(abs_path).resolve().relative_to(store).as_posix()
            except ValueError:
                rel_path = None
        tag_names = [tags_map[str(tid)] for tid in (row[20] or []) if str(tid) in tags_map]
        entry = {
            "id": item_id,
            "parent_id": parent_id,
            "type": itype,
            "title": title,
            "relative_path": rel_path,
            "path": abs_path if storage_mode != "managed" else None,
            "storage_mode": storage_mode,
            "availability": row[9],
            "size_bytes": row[6],
            "file_hash": hashes_by_id.get(item_id),
            "bpm": row[11],
            "key": row[12],
            "is_loop": row[13],
            "tags": tag_names,
            "audio_metadata": row[21],
            "extra": row[22],
        }
        if itype in {"folder", "collection", "multitrack", "zoom_h4", "project"}:
            folders.append(entry)
        else:
            items.append(entry)

    folders.sort(key=lambda x: ((x["relative_path"] or x["title"] or "").lower(), x["id"]))
    items.sort(key=lambda x: ((x["relative_path"] or x["title"] or "").lower(), x["id"]))

    history_count = (
        db.query(models.VaultHistory.id)
        .filter(models.VaultHistory.vault_id == vault.id)
        .count()
    )

    return {
        "schema": "gaia-vault-structure-v1",
        "rev": rev,
        "exported_at": datetime.datetime.utcnow().isoformat(),
        "vault": {
            "id": vault.id,
            "name": vault.name,
            "storage_key": vault.storage_key,
            "path": str(store),
            "is_portable": bool(getattr(vault, "is_portable", False)),
        },
        "folder_count": len(folders),
        "item_count": len(items),
        "history_count": history_count,
        "folders": folders,
        "items": items,
    }
