"""Unified link creation, removal, inspection, exact path lookup, and export matching."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from . import (
    collection_importer,
    crud,
    history_service,
    link_kinds,
    link_matcher,
    models,
    portable_vaults,
    project_manifest,
    project_service,
    reference_service,
    schemas,
    vaults,
)

_EXPORT_MEDIA_TYPES = frozenset({"audio", "track", "sample", "video"})


def resolve_context(
    db: Session,
    from_item: models.Item,
    explicit_context_id: int | None = None,
) -> models.FolderItem:
    """Resolve the FolderItem context for a link according to the context rule.

    1. If ``explicit_context_id`` is provided, it must refer to a FolderItem.
    2. Else if ``from_item`` is a FolderItem, ``context = from_item``.
    3. Else ``context = from_item.parent`` (which must be a FolderItem).
    """
    if explicit_context_id is not None:
        ctx = (
            db.query(models.FolderItem)
            .filter(models.FolderItem.id == int(explicit_context_id))
            .first()
        )
        if not ctx:
            raise reference_service.ReferenceError("Explicit context_id must refer to an existing folder")
        return ctx
    if isinstance(from_item, models.FolderItem):
        return from_item
    if from_item.parent_id is not None:
        parent = (
            db.query(models.FolderItem)
            .filter(models.FolderItem.id == int(from_item.parent_id))
            .first()
        )
        if parent is not None:
            return parent
    raise reference_service.ReferenceError(
        "from_item has no parent folder; pass an explicit context_id"
    )


def serialize_link_row(ref: models.ItemReference) -> dict[str, Any]:
    """Serialize an ItemReference row with full fields for history/trash snapshots."""
    try:
        canonical_kind = link_kinds.normalize_relation_kind(ref.relation_kind)
    except ValueError:
        canonical_kind = ref.relation_kind
    return {
        "id": int(ref.id) if ref.id is not None else None,
        "context_id": int(ref.context_id),
        "from_item_id": int(ref.from_item_id),
        "to_item_id": int(ref.to_item_id),
        "relation_kind": canonical_kind,
        "visible_in_folder": bool(getattr(ref, "visible_in_folder", False)),
        "stage_name": ref.stage_name,
        "revision_label": ref.revision_label,
        "is_master": bool(ref.is_master),
        "attributes": dict(ref.attributes or {}),
    }


def _sync_real_project_manifests(db: Session, context_ids: Iterable[int]) -> set[int]:
    """Sync project.json ONLY for managed ProjectItem contexts; refresh counts for folders."""
    vault_ids: set[int] = set()
    for ctx_id in sorted({int(c) for c in context_ids}):
        folder = db.query(models.FolderItem).filter(models.FolderItem.id == ctx_id).first()
        if folder is None:
            continue
        vault_ids.add(int(folder.vault_id))
        ctx_proj = project_service._find_owning_project(db, folder)
        flabel = project_service._folder_label(folder, ctx_proj)
        folder.content_count = project_service._count_folder_contents(
            db,
            folder.id,
            ctx_proj.id if ctx_proj else None,
            flabel,
        )
        if isinstance(folder, models.ProjectItem) and folder.storage_mode == "managed":
            project_manifest.sync_project_manifest(db, folder.id, commit=False)
        elif ctx_proj is not None and ctx_proj.storage_mode == "managed":
            project_manifest.sync_project_manifest(db, ctx_proj.id, commit=False)
    return vault_ids


def create_links(
    db: Session,
    specs: Sequence[schemas.LinkCreateItem | dict[str, Any]],
    *,
    actor: str = "ui",
    record_history: bool = True,
    commit: bool = True,
) -> dict[str, Any]:
    """Create or make-visible one or more links atomically in a single transaction."""
    if not specs:
        return {
            "created_reference_ids": [],
            "existing_reference_ids": [],
            "updated_reference_ids": [],
            "references": [],
        }

    created_ids: list[int] = []
    existing_ids: list[int] = []
    updated_ids: list[int] = []
    updated_before: list[dict[str, Any]] = []
    affected_contexts: set[int] = set()
    result_refs: list[models.ItemReference] = []

    for raw_spec in specs:
        spec = (
            raw_spec
            if isinstance(raw_spec, schemas.LinkCreateItem)
            else schemas.LinkCreateItem.model_validate(raw_spec)
        )
        from_item = db.query(models.Item).filter(models.Item.id == int(spec.from_item_id)).first()
        if not from_item:
            raise LookupError(f"from_item {spec.from_item_id} not found")
        to_item = db.query(models.Item).filter(models.Item.id == int(spec.to_item_id)).first()
        if not to_item:
            raise LookupError(f"to_item {spec.to_item_id} not found")
        if int(from_item.id) == int(to_item.id):
            raise reference_service.ReferenceError("Self links are not allowed")

        ctx = resolve_context(db, from_item, spec.context_id)
        raw_attrs = dict(spec.attributes or {})
        if spec.role is not None and str(spec.role).strip():
            raw_attrs["role"] = str(spec.role).strip()

        canonical_kind, visible, attrs = link_kinds.normalize_kind_and_defaults(
            spec.kind,
            visible_in_folder=spec.visible_in_folder,
            attributes=raw_attrs,
            default_kind=link_kinds.KIND_LINK,
        )
        if visible and int(ctx.vault_id) != int(to_item.vault_id):
            raise crud.ConflictError(
                f"Cannot create a visible link across vaults: context folder #{ctx.id} "
                f"(vault #{ctx.vault_id}) and target item #{to_item.id} (vault #{to_item.vault_id}) "
                "belong to different vaults. Use visible_in_folder=false (--hidden) or kind='version' for cross-vault links."
            )
        revision_label = reference_service._clean_optional_label(spec.revision_label, "Revision label")

        existing = (
            db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == ctx.id,
                models.ItemReference.from_item_id == from_item.id,
                models.ItemReference.to_item_id == to_item.id,
                models.ItemReference.relation_kind == canonical_kind,
            )
            .first()
        )
        if existing is not None:
            changed = False
            prior = {
                "id": int(existing.id),
                "visible_in_folder": bool(existing.visible_in_folder),
                "attributes": dict(existing.attributes or {}),
                "revision_label": existing.revision_label,
            }
            if canonical_kind == link_kinds.KIND_LINK and visible and not existing.visible_in_folder:
                existing.visible_in_folder = True
                changed = True
            if spec.role is not None and str(spec.role).strip():
                cur_attrs = dict(existing.attributes or {})
                if not cur_attrs.get("role"):
                    cur_attrs["role"] = str(spec.role).strip()
                    existing.attributes = cur_attrs
                    changed = True
            if revision_label and not existing.revision_label:
                existing.revision_label = revision_label
                changed = True
            if changed:
                db.flush()
                updated_ids.append(int(existing.id))
                updated_before.append(prior)
                affected_contexts.add(int(ctx.id))
            else:
                existing_ids.append(int(existing.id))
            result_refs.append(existing)
            continue

        ref = models.ItemReference(
            context_id=ctx.id,
            from_item_id=from_item.id,
            to_item_id=to_item.id,
            relation_kind=canonical_kind,
            visible_in_folder=visible,
            stage_name=None,
            revision_label=revision_label,
            is_master=False,
            attributes=attrs,
        )
        db.add(ref)
        db.flush()
        created_ids.append(int(ref.id))
        affected_contexts.add(int(ctx.id))
        result_refs.append(ref)

    vault_ids = _sync_real_project_manifests(db, affected_contexts)
    if record_history and (created_ids or updated_ids):
        primary_vid = next(iter(sorted(vault_ids)), None)
        history_service.record_op(
            db,
            op="link",
            summary=f"Created {len(created_ids)} link(s)"
            + (f", updated {len(updated_ids)}" if updated_ids else ""),
            vault_id=primary_vid,
            actor=actor,
            before={"updated": updated_before},
            after={
                "created_reference_ids": created_ids,
                "updated_reference_ids": updated_ids,
            },
            commit=False,
        )

    if commit:
        db.commit()
        for vid in vault_ids:
            try:
                portable_vaults.sync_after_mutation(db, vid)
            except Exception:
                pass
        for ref in result_refs:
            db.refresh(ref)

    return {
        "created_reference_ids": created_ids,
        "existing_reference_ids": existing_ids,
        "updated_reference_ids": updated_ids,
        "references": [serialize_link_row(ref) for ref in result_refs],
    }


def delete_links(
    db: Session,
    reference_ids: Iterable[int],
    *,
    actor: str = "ui",
    record_history: bool = True,
    commit: bool = True,
) -> dict[str, Any]:
    """Delete ItemReference rows by ID and record one reversible 'unlink' history op."""
    unique_ids = list(dict.fromkeys(int(rid) for rid in reference_ids))
    if not unique_ids:
        return {"removed_count": 0, "removed_reference_ids": []}

    rows = (
        db.query(models.ItemReference)
        .filter(models.ItemReference.id.in_(unique_ids))
        .order_by(models.ItemReference.id.asc())
        .all()
    )
    if not rows:
        return {"removed_count": 0, "removed_reference_ids": []}

    snapshots = [serialize_link_row(row) for row in rows]
    removed_ids = [int(row.id) for row in rows]
    affected_contexts = {int(row.context_id) for row in rows}
    for row in rows:
        db.delete(row)
    db.flush()

    vault_ids = _sync_real_project_manifests(db, affected_contexts)
    if record_history:
        primary_vid = next(iter(sorted(vault_ids)), None)
        history_service.record_op(
            db,
            op="unlink",
            summary=f"Removed {len(removed_ids)} link(s)",
            vault_id=primary_vid,
            actor=actor,
            before={"references": snapshots},
            after={"removed_reference_ids": removed_ids},
            commit=False,
        )

    if commit:
        db.commit()
        for vid in vault_ids:
            try:
                portable_vaults.sync_after_mutation(db, vid)
            except Exception:
                pass

    return {
        "removed_count": len(removed_ids),
        "removed_reference_ids": removed_ids,
    }


def _item_summary_dict(item: models.Item) -> dict[str, Any]:
    title = getattr(item, "title", None) or Path(item.absolute_path).name
    return {
        "id": int(item.id),
        "title": title,
        "type": item.type,
        "path": item.absolute_path,
    }


def _context_summary_dict(item: models.Item | None, ctx_id: int) -> dict[str, Any]:
    if item is None:
        return {"id": int(ctx_id), "title": f"#{ctx_id}"}
    title = getattr(item, "title", None) or Path(item.absolute_path).name
    return {"id": int(item.id), "title": title}


def get_item_links(db: Session, item_id: int) -> dict[str, Any]:
    """Return outgoing and incoming links for `item_id`."""
    target = db.query(models.Item).filter(models.Item.id == int(item_id)).first()
    if not target:
        raise LookupError(f"Item {item_id} not found")

    rows = (
        db.query(models.ItemReference)
        .filter(
            or_(
                models.ItemReference.from_item_id == int(item_id),
                models.ItemReference.to_item_id == int(item_id),
            )
        )
        .order_by(models.ItemReference.id.asc())
        .all()
    )

    needed_ids: set[int] = set()
    for ref in rows:
        needed_ids.add(int(ref.context_id))
        needed_ids.add(int(ref.from_item_id))
        needed_ids.add(int(ref.to_item_id))

    items_by_id: dict[int, models.Item] = {}
    if needed_ids:
        for obj in db.query(models.Item).filter(models.Item.id.in_(list(needed_ids))).all():
            items_by_id[int(obj.id)] = obj

    outgoing: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []
    for ref in rows:
        try:
            kind = link_kinds.normalize_relation_kind(ref.relation_kind)
        except ValueError:
            kind = ref.relation_kind
        attrs = dict(ref.attributes or {})
        role = attrs.get("role") or attrs.get("stem_role")
        ctx_obj = items_by_id.get(int(ref.context_id))
        base = {
            "reference_id": int(ref.id),
            "kind": kind,
            "visible_in_folder": bool(getattr(ref, "visible_in_folder", False)),
            "role": role,
            "revision_label": ref.revision_label,
            "context": _context_summary_dict(ctx_obj, int(ref.context_id)),
        }
        if int(ref.from_item_id) == int(item_id):
            other = items_by_id.get(int(ref.to_item_id))
            if other is not None:
                outgoing.append({**base, "item": _item_summary_dict(other)})
        if int(ref.to_item_id) == int(item_id):
            other = items_by_id.get(int(ref.from_item_id))
            if other is not None:
                incoming.append({**base, "item": _item_summary_dict(other)})

    return {
        "item_id": int(item_id),
        "outgoing": outgoing,
        "incoming": incoming,
    }


def _split_vault_prefix_raw(ref: str) -> tuple[str | None, str]:
    text_val = (ref or "").strip()
    if len(text_val) >= 2 and text_val[1] == ":" and text_val[0].isalpha():
        return None, text_val
    if ":/" in text_val:
        prefix, rest = text_val.split(":/", 1)
        if prefix and "/" not in prefix and "\\" not in prefix:
            return prefix, rest.lstrip("/")
    if text_val.endswith(":") and "/" not in text_val and "\\" not in text_val:
        return text_val[:-1], ""
    return None, text_val


def _serialize_resolved_item(db: Session, item: models.Item) -> dict[str, Any]:
    vault = vaults.get_vault(db, item.vault_id)
    store = vaults.vault_store(vault) if vault else None
    rel_path = item.absolute_path
    if store is not None and item.storage_mode == "managed":
        try:
            rel_path = Path(item.absolute_path).resolve(strict=False).relative_to(store.resolve(strict=False)).as_posix()
        except ValueError:
            rel_path = Path(item.absolute_path).name
    elif item.storage_mode == "external_reference":
        rel_path = item.absolute_path
    title = getattr(item, "title", None) or Path(item.absolute_path).name
    return {
        "id": int(item.id),
        "vault_id": int(item.vault_id),
        "vault": vault.storage_key if vault else None,
        "parent_id": int(item.parent_id) if item.parent_id is not None else None,
        "type": item.type,
        "title": title,
        "path": item.absolute_path,
        "relative_path": rel_path,
        "storage_mode": item.storage_mode,
        "availability": item.availability,
    }


def _lookup_by_abs_path(
    db: Session,
    candidate_path: str | Path,
    *,
    vault_id: int | None = None,
) -> models.Item | None:
    raw_str = str(candidate_path)
    resolved_str = str(Path(candidate_path).resolve(strict=False))
    variants = list(dict.fromkeys([raw_str, resolved_str]))
    q = db.query(models.Item)
    if vault_id is not None:
        q = q.filter(models.Item.vault_id == int(vault_id))
    found = q.filter(models.Item.absolute_path.in_(variants)).first()
    if found is not None:
        return found
    lowered = [v.lower() for v in variants]
    q2 = db.query(models.Item)
    if vault_id is not None:
        q2 = q2.filter(models.Item.vault_id == int(vault_id))
    return q2.filter(func.lower(models.Item.absolute_path).in_(lowered)).first()


def resolve_item_by_path(
    db: Session,
    *,
    path: str,
    vault_id: int | None = None,
) -> dict[str, Any] | None:
    """Exact indexed lookup by absolute path or vault:/relative path (no 1000 cap)."""
    raw = (path or "").strip()
    if not raw:
        return None
    vault_prefix, rest = _split_vault_prefix_raw(raw)
    effective_vault_id = vault_id
    vault_obj = None
    if vault_prefix is not None:
        vault_obj = (
            db.query(models.Vault)
            .filter(func.lower(models.Vault.storage_key) == vault_prefix.lower())
            .first()
        )
        if vault_obj is None:
            vault_obj = (
                db.query(models.Vault)
                .filter(func.lower(models.Vault.name) == vault_prefix.lower())
                .first()
            )
        if vault_obj is None:
            return None
        effective_vault_id = int(vault_obj.id)
    elif effective_vault_id is not None:
        vault_obj = vaults.get_vault(db, int(effective_vault_id))

    if vault_prefix is None:
        p_obj = Path(rest)
        if p_obj.is_absolute() or (len(rest) >= 2 and rest[1] == ":" and rest[0].isalpha()):
            hit = _lookup_by_abs_path(db, p_obj, vault_id=effective_vault_id)
            return _serialize_resolved_item(db, hit) if hit is not None else None

    rel_norm = rest.replace("\\", "/").strip("/")
    if not rel_norm:
        return None

    candidate_vaults = [vault_obj] if vault_obj is not None else db.query(models.Vault).all()
    for v in candidate_vaults:
        if v is None:
            continue
        store = vaults.vault_store(v)
        hit = _lookup_by_abs_path(db, store / rel_norm, vault_id=v.id)
        if hit is not None:
            return _serialize_resolved_item(db, hit)

        mirrors = (
            db.query(models.VaultMirror)
            .filter(models.VaultMirror.vault_id == v.id)
            .all()
        )
        for mirror in mirrors:
            target_prefix = (mirror.target_folder_path or "").replace("\\", "/").strip("/")
            if not mirror.source_path:
                continue
            if not target_prefix:
                hit = _lookup_by_abs_path(db, Path(mirror.source_path) / rel_norm, vault_id=v.id)
                if hit is not None:
                    return _serialize_resolved_item(db, hit)
            elif rel_norm.lower() == target_prefix.lower():
                hit = _lookup_by_abs_path(db, Path(mirror.source_path), vault_id=v.id)
                if hit is not None:
                    return _serialize_resolved_item(db, hit)
            elif rel_norm.lower().startswith(target_prefix.lower() + "/"):
                tail = rel_norm[len(target_prefix) + 1 :]
                hit = _lookup_by_abs_path(db, Path(mirror.source_path) / tail, vault_id=v.id)
                if hit is not None:
                    return _serialize_resolved_item(db, hit)

        # Fallback: walk folder segments from vault root using indexed (vault_id, parent_id)
        parts = [seg for seg in rel_norm.split("/") if seg]
        if parts:
            parent_id: int | None = None
            current: models.Item | None = None
            matched_all = True
            for seg in parts:
                seg_low = seg.lower()
                q = db.query(models.Item).filter(models.Item.vault_id == v.id)
                if parent_id is None:
                    q = q.filter(models.Item.parent_id.is_(None))
                else:
                    q = q.filter(models.Item.parent_id == parent_id)
                children = q.all()
                match = None
                for ch in children:
                    ch_name = Path(ch.absolute_path).name.lower()
                    ch_title = (getattr(ch, "title", None) or "").lower()
                    if ch_name == seg_low or (ch_title and ch_title == seg_low):
                        match = ch
                        break
                if match is None:
                    matched_all = False
                    break
                current = match
                parent_id = int(match.id)
            if matched_all and current is not None:
                return _serialize_resolved_item(db, current)

    return None


def _collect_subtree_ids(db: Session, root_id: int) -> list[int]:
    rows = db.execute(
        text(
            """
            WITH RECURSIVE sub(id) AS (
                SELECT :root_id
                UNION ALL
                SELECT i.id FROM items i JOIN sub s ON i.parent_id = s.id
            )
            SELECT id FROM sub
            """
        ),
        {"root_id": int(root_id)},
    ).fetchall()
    return [int(r[0]) for r in rows]


def propose_exports(
    db: Session,
    *,
    exports_folder_id: int,
    scope_folder_id: int | None = None,
    vault_id: int | None = None,
) -> dict[str, Any]:
    """Read-only matcher scanning an exports folder against Ableton project folders in scope."""
    exports_folder = (
        db.query(models.FolderItem)
        .filter(models.FolderItem.id == int(exports_folder_id))
        .first()
    )
    if not exports_folder:
        raise LookupError(f"Exports folder {exports_folder_id} not found")

    export_rows = db.execute(
        text(
            """
            WITH RECURSIVE exp_sub(id) AS (
                SELECT :root_id
                UNION ALL
                SELECT i.id FROM items i JOIN exp_sub s ON i.parent_id = s.id
            )
            SELECT i.id, i.absolute_path, COALESCE(c.title, '')
            FROM items i
            LEFT JOIN collection_items c ON c.id = i.id
            WHERE i.id IN (SELECT id FROM exp_sub)
              AND i.type IN ('audio', 'track', 'sample', 'video')
            ORDER BY i.absolute_path ASC
            """
        ),
        {"root_id": int(exports_folder_id)},
    ).fetchall()
    exports = [
        link_matcher.ExportItem(
            id=int(row[0]),
            path=str(row[1]),
            title=str(row[2] or Path(str(row[1])).name),
        )
        for row in export_rows
    ]

    if scope_folder_id is not None:
        scope_folder = (
            db.query(models.FolderItem)
            .filter(models.FolderItem.id == int(scope_folder_id))
            .first()
        )
        if not scope_folder:
            raise LookupError(f"Scope folder {scope_folder_id} not found")
        als_rows = db.execute(
            text(
                """
                WITH RECURSIVE scope_sub(id) AS (
                    SELECT :scope_id
                    UNION ALL
                    SELECT i.id FROM items i JOIN scope_sub s ON i.parent_id = s.id
                )
                SELECT als.parent_id, pf.absolute_path, COALESCE(c.title, ''), als.absolute_path
                FROM items als
                JOIN items pf ON pf.id = als.parent_id
                LEFT JOIN collection_items c ON c.id = pf.id
                WHERE als.parent_id IN (SELECT id FROM scope_sub)
                  AND LOWER(als.absolute_path) LIKE '%.als'
                ORDER BY pf.id ASC, als.absolute_path ASC
                """
            ),
            {"scope_id": int(scope_folder_id)},
        ).fetchall()
    else:
        effective_vault_id = int(vault_id) if vault_id is not None else int(exports_folder.vault_id)
        als_rows = db.execute(
            text(
                """
                SELECT als.parent_id, pf.absolute_path, COALESCE(c.title, ''), als.absolute_path
                FROM items als
                JOIN items pf ON pf.id = als.parent_id
                LEFT JOIN collection_items c ON c.id = pf.id
                WHERE als.vault_id = :vault_id
                  AND pf.vault_id = :vault_id
                  AND als.parent_id IS NOT NULL
                  AND LOWER(als.absolute_path) LIKE '%.als'
                ORDER BY pf.id ASC, als.absolute_path ASC
                """
            ),
            {"vault_id": effective_vault_id},
        ).fetchall()

    cands_by_folder: dict[int, tuple[str, str, list[str]]] = {}
    for pf_id, pf_path, pf_title, als_path in als_rows:
        fid = int(pf_id)
        resolved_title = str(pf_title or "").strip() or Path(str(pf_path)).name
        if link_matcher.is_ableton_backup_folder(resolved_title, str(pf_path)):
            continue
        als_name = Path(str(als_path)).name
        if link_matcher.is_ableton_backup_als(als_name):
            continue
        entry = cands_by_folder.get(fid)
        if entry is None:
            cands_by_folder[fid] = (str(pf_path), resolved_title, [als_name])
        else:
            entry[2].append(als_name)

    candidates = [
        link_matcher.SourceCandidate(
            folder_id=fid,
            folder_path=fpath,
            folder_title=ftitle,
            als_names=tuple(als_list),
        )
        for fid, (fpath, ftitle, als_list) in cands_by_folder.items()
    ]

    export_ids = [exp.id for exp in exports]
    existing_links: list[link_matcher.ExistingLink] = []
    if export_ids:
        raw_link_rows: list[tuple[int, int, str, bool]] = []
        visible_from_folder_ids: set[int] = set()
        for chunk_start in range(0, len(export_ids), 450):
            batch = export_ids[chunk_start : chunk_start + 450]
            rows = (
                db.query(
                    models.ItemReference.from_item_id,
                    models.ItemReference.to_item_id,
                    models.ItemReference.relation_kind,
                    models.ItemReference.visible_in_folder,
                )
                .filter(
                    link_kinds.non_blocking_kind_orm_clause(models.ItemReference),
                    or_(
                        models.ItemReference.to_item_id.in_(batch),
                        models.ItemReference.from_item_id.in_(batch),
                    ),
                )
                .order_by(models.ItemReference.id.asc())
                .all()
            )
            for f_id, t_id, r_kind, vis in rows:
                f_int = int(f_id)
                t_int = int(t_id)
                k_str = str(r_kind)
                vis_bool = bool(vis)
                raw_link_rows.append((f_int, t_int, k_str, vis_bool))
                if vis_bool and k_str == link_kinds.KIND_LINK:
                    visible_from_folder_ids.add(f_int)

        als_folder_info: dict[int, tuple[str, str]] = {}
        if visible_from_folder_ids:
            fid_list = sorted(visible_from_folder_ids)
            for chunk_start in range(0, len(fid_list), 450):
                fid_batch = fid_list[chunk_start : chunk_start + 450]
                ph = ",".join(str(int(x)) for x in fid_batch)
                folder_rows = db.execute(
                    text(
                        f"""
                        SELECT DISTINCT als.parent_id, pf.absolute_path, COALESCE(c.title, '')
                        FROM items als
                        JOIN items pf ON pf.id = als.parent_id
                        LEFT JOIN collection_items c ON c.id = pf.id
                        WHERE als.parent_id IN ({ph})
                          AND LOWER(als.absolute_path) LIKE '%.als'
                        """
                    )
                ).fetchall()
                for pf_id, pf_path, pf_title in folder_rows:
                    resolved_title = str(pf_title or "").strip() or Path(str(pf_path)).name
                    als_folder_info[int(pf_id)] = (str(pf_path), resolved_title)

        for f_int, t_int, k_str, vis_bool in raw_link_rows:
            als_info = als_folder_info.get(f_int) if (vis_bool and k_str == link_kinds.KIND_LINK) else None
            existing_links.append(
                link_matcher.ExistingLink(
                    from_item_id=f_int,
                    to_item_id=t_int,
                    kind=k_str,
                    visible_in_folder=vis_bool,
                    folder_id=f_int if als_info is not None else None,
                    folder_path=als_info[0] if als_info is not None else None,
                    folder_title=als_info[1] if als_info is not None else None,
                    folder_has_als=als_info is not None,
                )
            )

    proposals = link_matcher.propose_export_links(
        exports,
        candidates,
        existing_links,
        exports_folder_id=int(exports_folder.id),
        exports_folder_path=exports_folder.absolute_path,
    )
    counts: dict[str, int] = {
        "unique": 0,
        "needs_review": 0,
        "ambiguous": 0,
        "unmatched": 0,
        "already_linked": 0,
    }
    for prop in proposals:
        counts[prop.status] = counts.get(prop.status, 0) + 1

    return {
        "exports_folder_id": int(exports_folder.id),
        "exports_folder_path": exports_folder.absolute_path,
        "candidate_folders": len(candidates),
        "total_exports": len(proposals),
        "counts": counts,
        "proposals": [p.to_dict() for p in proposals],
    }
