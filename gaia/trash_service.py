"""Restorable Virtual Trash Bin stored inside `<vault_store>/.gaia/trash/`."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Any
import uuid

from sqlalchemy import or_
from sqlalchemy.orm import Session, selectin_polymorphic, selectinload

from . import crud, history_service, link_kinds, models, paths, portable_vaults, project_service, vaults


def _trash_root(vault: models.Vault) -> Path:
    return vaults.vault_store(vault).resolve() / ".gaia" / "trash"


def _is_within(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _serialize_node(
    item: models.Item,
    *,
    store: Path,
    playlist_rows: list[tuple[int, int]],
    alias_folder_ids: list[int] | None = None,
    outgoing_alias_item_ids: list[int] | None = None,
) -> dict[str, Any]:
    abs_path = item.absolute_path or ""
    rel_path = None
    if abs_path and getattr(item, "storage_mode", "managed") == "managed":
        try:
            rel_path = Path(abs_path).resolve().relative_to(store).as_posix()
        except ValueError:
            rel_path = None

    node: dict[str, Any] = {
        "old_id": item.id,
        "old_parent_id": item.parent_id,
        "type": item.type or "item",
        "absolute_path": abs_path,
        "relative_path": rel_path,
        "file_hash": item.file_hash,
        "size_bytes": item.size_bytes,
        "mime_type": item.mime_type,
        "storage_mode": getattr(item, "storage_mode", "managed") or "managed",
        "availability": getattr(item, "availability", "ready") or "ready",
        "metadata_json": item.metadata_json or "{}",
        "tags": [t.name for t in (getattr(item, "tags", None) or [])],
        "playlist_entries": [{"playlist_id": pid, "position": pos} for pid, pos in playlist_rows],
        "alias_folder_ids": list(alias_folder_ids or []),
        "outgoing_alias_item_ids": list(outgoing_alias_item_ids or []),
    }

    if isinstance(item, (models.SampleItem, models.MidiItem, models.MultitrackItem)):
        node["bpm"] = getattr(item, "bpm", None)
        node["key"] = getattr(item, "key", None)
    if isinstance(item, models.SampleItem):
        node["is_loop"] = bool(getattr(item, "is_loop", False))
    if isinstance(item, models.TrackItem):
        for field in (
            "lufs_integrated",
            "lufs_short_term_max",
            "lufs_momentary_max",
            "lufs_median",
            "true_peak_dbtp",
            "loudness_file_hash",
        ):
            val = getattr(item, field, None)
            if val is not None:
                node[field] = val
    if isinstance(item, models.FolderItem):
        node["title"] = item.title
        node["source_kind"] = item.source_kind
        node["source_path"] = item.source_path
        node["manifest_json"] = item.manifest_json
        node["content_count"] = item.content_count
        node["warnings_json"] = item.warnings_json
    if isinstance(item, models.MultitrackItem):
        node["stems_json"] = item.stems_json
        node["is_valid_length"] = item.is_valid_length
        node["length_variance"] = item.length_variance
    if isinstance(item, models.ProjectItem):
        node["project_kind"] = item.project_kind
        node["editor_engine"] = item.editor_engine
    return node


def _collect_subtree_ids_excluding(
    db: Session,
    root_id: int,
    excluded_roots: set[int],
) -> list[int]:
    """Collect subtree IDs in top-down BFS order, excluding preserved subtrees."""
    excluded_all = set(excluded_roots)
    ex_frontier = list(excluded_roots)
    while ex_frontier:
        kids = [
            r[0]
            for r in db.query(models.Item.id).filter(models.Item.parent_id.in_(ex_frontier)).all()
            if r[0] not in excluded_all
        ]
        excluded_all.update(kids)
        ex_frontier = kids

    ordered: list[int] = [root_id]
    seen = {root_id}
    frontier = [root_id]
    while frontier:
        kids = [
            r[0]
            for r in db.query(models.Item.id)
            .filter(models.Item.parent_id.in_(frontier))
            .order_by(models.Item.id.asc())
            .all()
            if r[0] not in seen and r[0] not in excluded_all
        ]
        ordered.extend(kids)
        seen.update(kids)
        frontier = kids
    return ordered


def _serialize_item_subtree(db: Session, root_item: models.Item, store: Path) -> dict[str, Any]:
    excluded_roots: set[int] = set()
    if isinstance(root_item, models.FolderItem):
        excluded_roots = crud.externally_referenced_descendants_for_item(db, root_item)

    ordered_ids = _collect_subtree_ids_excluding(db, root_item.id, excluded_roots)
    loaded = (
        db.query(models.Item)
        .options(
            selectin_polymorphic(models.Item, crud.ITEM_POLYMORPHIC_TYPES),
            selectinload(models.Item.tags),
        )
        .filter(models.Item.id.in_(ordered_ids))
        .all()
    )
    by_id = {it.id: it for it in loaded}

    playlist_map: dict[int, list[tuple[int, int]]] = {}
    for iid, pid, pos in (
        db.query(models.PlaylistItem.item_id, models.PlaylistItem.playlist_id, models.PlaylistItem.position)
        .filter(models.PlaylistItem.item_id.in_(ordered_ids))
        .all()
    ):
        playlist_map.setdefault(int(iid), []).append((int(pid), int(pos)))

    incoming_aliases: dict[int, list[int]] = {}
    outgoing_aliases: dict[int, list[int]] = {}
    link_snapshots: list[dict[str, Any]] = []
    seen_ref_ids: set[int] = set()
    for start in range(0, len(ordered_ids), 450):
        batch_ids = ordered_ids[start : start + 450]
        for ref in (
            db.query(models.ItemReference)
            .filter(
                link_kinds.non_blocking_kind_orm_clause(models.ItemReference),
                or_(
                    models.ItemReference.context_id.in_(batch_ids),
                    models.ItemReference.from_item_id.in_(batch_ids),
                    models.ItemReference.to_item_id.in_(batch_ids),
                ),
            )
            .order_by(models.ItemReference.id.asc())
            .all()
        ):
            if int(ref.id) in seen_ref_ids:
                continue
            seen_ref_ids.add(int(ref.id))
            link_snapshots.append(
                {
                    "context_id": int(ref.context_id),
                    "from_item_id": int(ref.from_item_id),
                    "to_item_id": int(ref.to_item_id),
                    "relation_kind": ref.relation_kind,
                    "visible_in_folder": bool(getattr(ref, "visible_in_folder", False)),
                    "stage_name": ref.stage_name,
                    "revision_label": ref.revision_label,
                    "is_master": bool(ref.is_master),
                    "attributes": dict(ref.attributes or {}),
                }
            )
            if link_kinds.is_visible_membership(ref):
                if int(ref.to_item_id) in by_id:
                    incoming_aliases.setdefault(int(ref.to_item_id), []).append(int(ref.context_id))
                if int(ref.context_id) in by_id:
                    outgoing_aliases.setdefault(int(ref.context_id), []).append(int(ref.to_item_id))

    nodes = [
        _serialize_node(
            by_id[iid],
            store=store,
            playlist_rows=playlist_map.get(iid, []),
            alias_folder_ids=incoming_aliases.get(iid, []),
            outgoing_alias_item_ids=outgoing_aliases.get(iid, []),
        )
        for iid in ordered_ids
        if iid in by_id
    ]
    return {"root_old_id": root_item.id, "items": nodes, "links": link_snapshots}


def _display_title(item: models.Item) -> str:
    attrs = getattr(item, "attributes", {}) or {}
    audio_meta = attrs.get("audio_metadata") if isinstance(attrs.get("audio_metadata"), dict) else {}
    return (
        getattr(item, "title", None)
        or audio_meta.get("title")
        or attrs.get("title")
        or (Path(item.absolute_path).name if item.absolute_path else f"Item {item.id}")
    )


def _trash_entry_dict(entry: models.TrashEntry, vault_name: str | None = None) -> dict[str, Any]:
    return {
        "id": entry.id,
        "trash_uid": entry.trash_uid,
        "vault_id": entry.vault_id,
        "vault_name": vault_name,
        "original_item_id": entry.original_item_id,
        "original_parent_id": entry.original_parent_id,
        "original_path": entry.original_path,
        "relative_path": entry.relative_path,
        "item_type": entry.item_type,
        "title": entry.title,
        "storage_mode": entry.storage_mode,
        "trashed_path": entry.trashed_path,
        "size_bytes": entry.size_bytes,
        "actor": entry.actor,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
        "can_restore": True,
    }


def trash_items(
    db: Session,
    item_ids: list[int],
    *,
    actor: str = "ui",
    record_history: bool = True,
) -> dict[str, Any]:
    """Soft-delete items/folders into `<vault_store>/.gaia/trash/` without losing recovery metadata."""
    unique_ids = list(dict.fromkeys(int(i) for i in item_ids))
    if not unique_ids:
        raise ValueError("Choose at least one item to move to trash")

    loaded = (
        db.query(models.Item)
        .options(selectin_polymorphic(models.Item, crud.ITEM_POLYMORPHIC_TYPES))
        .filter(models.Item.id.in_(unique_ids))
        .all()
    )
    by_id = {it.id: it for it in loaded}
    if len(by_id) != len(unique_ids):
        missing = [iid for iid in unique_ids if iid not in by_id]
        raise LookupError(f"Item(s) not found: {missing}")

    top_items = project_service._top_level_selection([by_id[iid] for iid in unique_ids])

    moved_files: list[tuple[Path, Path, Path]] = []  # (src, dst, slot_dir)
    created_entries: list[models.TrashEntry] = []
    affected_vault_ids: set[int] = set()
    affected_project_ids: set[int] = set()

    try:
        for item in top_items:
            vault = vaults.get_vault(db, item.vault_id)
            if not vault:
                raise ValueError("Owning vault not found")
            portable_vaults.ensure_vault_online(db, vault)
            store = vaults.vault_store(vault).resolve()

            owner_context_ids = crud.owning_project_context_ids(db, item)
            affected_project_ids.update(owner_context_ids)
            ext_refs = (
                db.query(models.ItemReference)
                .filter(
                    (models.ItemReference.from_item_id == item.id)
                    | (models.ItemReference.to_item_id == item.id)
                )
                .filter(link_kinds.blocking_kind_orm_clause(models.ItemReference))
                .filter(~models.ItemReference.context_id.in_({item.id} | owner_context_ids))
                .count()
            )
            if ext_refs:
                raise ValueError(
                    f"Item '{_display_title(item)}' ({item.id}) is referenced by a project; remove project references first"
                )

            snapshot = _serialize_item_subtree(db, item, store)
            trash_uid = uuid.uuid4().hex[:12]
            orig_path = Path(item.absolute_path).resolve() if item.absolute_path else None
            rel_path = None
            if orig_path and _is_within(store, orig_path):
                try:
                    rel_path = orig_path.relative_to(store).as_posix()
                except ValueError:
                    rel_path = None

            trashed_path_str: str | None = None
            storage_mode = getattr(item, "storage_mode", "managed") or "managed"

            if (
                storage_mode == "managed"
                and orig_path is not None
                and orig_path != store
                and _is_within(store, orig_path)
                and orig_path.exists()
            ):
                # Preserve externally project-referenced managed descendants before moving folder
                if isinstance(item, models.FolderItem):
                    preserved_ids = crud.externally_referenced_descendants_for_item(db, item)
                    if preserved_ids:
                        dest_parent_dir = orig_path.parent
                        preserved_rows = (
                            db.query(models.Item)
                            .filter(models.Item.id.in_(preserved_ids))
                            .all()
                        )
                        for pres in preserved_rows:
                            if isinstance(pres, models.FolderItem) or getattr(pres, "storage_mode", "managed") != "managed":
                                continue
                            pres_path = Path(pres.absolute_path).resolve()
                            if _is_within(orig_path, pres_path) and pres_path.is_file():
                                target_path = project_service._unique_destination(dest_parent_dir, pres_path.name)
                                os.replace(pres_path, target_path)
                                pres.absolute_path = str(target_path.resolve())
                                moved_files.append((pres_path, target_path, target_path.parent))

                slot_dir = _trash_root(vault) / trash_uid
                slot_dir.mkdir(parents=True, exist_ok=True)
                dest = slot_dir / orig_path.name
                os.replace(orig_path, dest)
                trashed_path_str = str(dest.resolve())
                moved_files.append((orig_path, dest, slot_dir))
                meta_sidecar = {
                    "trash_uid": trash_uid,
                    "original_item_id": item.id,
                    "original_path": str(orig_path),
                    "relative_path": rel_path,
                    "type": item.type,
                    "title": _display_title(item),
                    "actor": actor,
                }
                (slot_dir / "meta.json").write_text(
                    json.dumps(meta_sidecar, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            crud.delete_item(db, item.id, commit=False)

            entry = models.TrashEntry(
                trash_uid=trash_uid,
                vault_id=vault.id,
                original_item_id=item.id,
                original_parent_id=item.parent_id,
                original_path=str(orig_path) if orig_path else (item.absolute_path or ""),
                relative_path=rel_path,
                item_type=item.type or "item",
                title=_display_title(item),
                storage_mode=storage_mode,
                trashed_path=trashed_path_str,
                size_bytes=item.size_bytes,
                snapshot_json=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str),
                actor=(actor or "ui")[:48],
            )
            db.add(entry)
            db.flush()
            created_entries.append(entry)
            affected_vault_ids.add(vault.id)

        db.commit()
    except Exception:
        db.rollback()
        for src, dst, slot_dir in reversed(moved_files):
            try:
                if dst.exists() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(dst, src)
                if slot_dir.is_dir() and slot_dir.parent.name == "trash":
                    paths.safe_rmtree(slot_dir)
            except Exception:
                pass
        raise

    for pid in affected_project_ids:
        try:
            project_service.sync_project_manifest(db, pid)
        except Exception:
            pass
    for vid in affected_vault_ids:
        portable_vaults.sync_after_mutation(db, vid)

    primary_vid = next(iter(affected_vault_ids)) if len(affected_vault_ids) == 1 else None
    hist_row = None
    if record_history:
        titles = [e.title for e in created_entries]
        summary = f"Trashed {titles[0]}" if len(titles) == 1 else f"Trashed {len(titles)} items"
        hist_row = history_service.record_op(
            db,
            op="trash",
            summary=summary,
            vault_id=primary_vid,
            actor=actor,
            before={"item_ids": [e.original_item_id for e in created_entries]},
            after={"trash_ids": [e.id for e in created_entries], "titles": titles},
        )
        for entry in created_entries:
            entry.history_op_id = hist_row.id
        db.commit()

    vault_names = {v.id: v.name for v in db.query(models.Vault).all()}
    return {
        "trashed_count": len(created_entries),
        "history_op_id": hist_row.id if hist_row else None,
        "entries": [_trash_entry_dict(e, vault_names.get(e.vault_id)) for e in created_entries],
    }


def list_trash(db: Session, vault_id: int | None = None) -> list[dict[str, Any]]:
    query = db.query(models.TrashEntry)
    if vault_id is not None:
        query = query.filter(models.TrashEntry.vault_id == int(vault_id))
    rows = query.order_by(models.TrashEntry.id.desc()).all()
    vault_names = {v.id: v.name for v in db.query(models.Vault).all()}
    return [_trash_entry_dict(r, vault_names.get(r.vault_id)) for r in rows]


def _instantiate_node(node: dict[str, Any], vault_id: int, parent_id: int | None, abs_path: str) -> models.Item:
    itype = node.get("type") or "item"
    common: dict[str, Any] = {
        "absolute_path": abs_path,
        "vault_id": vault_id,
        "file_hash": node.get("file_hash"),
        "size_bytes": node.get("size_bytes"),
        "mime_type": node.get("mime_type"),
        "parent_id": parent_id,
        "storage_mode": node.get("storage_mode") or "managed",
        "availability": node.get("availability") or "ready",
        "metadata_json": node.get("metadata_json") or "{}",
        "type": itype,
    }
    if itype == "sample":
        return models.SampleItem(
            **common,
            bpm=node.get("bpm"),
            key=node.get("key"),
            is_loop=bool(node.get("is_loop", False)),
        )
    if itype == "track":
        return models.TrackItem(
            **common,
            lufs_integrated=node.get("lufs_integrated"),
            lufs_short_term_max=node.get("lufs_short_term_max"),
            lufs_momentary_max=node.get("lufs_momentary_max"),
            lufs_median=node.get("lufs_median"),
            true_peak_dbtp=node.get("true_peak_dbtp"),
            loudness_file_hash=node.get("loudness_file_hash"),
        )
    if itype == "audio":
        return models.AudioItem(**common)
    if itype == "midi":
        return models.MidiItem(**common, bpm=node.get("bpm"), key=node.get("key"))
    if itype == "sequence":
        return models.SequenceItem(**common)
    if itype == "video":
        return models.VideoItem(**common)
    folder_common = {
        **common,
        "title": node.get("title") or Path(abs_path).name,
        "source_kind": node.get("source_kind") or "managed",
        "source_path": node.get("source_path"),
        "manifest_json": node.get("manifest_json"),
        "content_count": node.get("content_count") or 0,
        "warnings_json": node.get("warnings_json") or "[]",
    }
    if itype == "project":
        return models.ProjectItem(
            **folder_common,
            project_kind=node.get("project_kind") or "audio",
            editor_engine=node.get("editor_engine") or "sin",
        )
    if itype in {"multitrack", "zoom_h4"}:
        cls = models.ZoomH4Item if itype == "zoom_h4" else models.MultitrackItem
        return cls(
            **folder_common,
            stems_json=node.get("stems_json"),
            bpm=node.get("bpm"),
            key=node.get("key"),
            is_valid_length=bool(node.get("is_valid_length", True)),
            length_variance=float(node.get("length_variance") or 0.0),
        )
    if itype == "collection":
        return models.CollectionItem(**folder_common)
    if itype == "folder":
        return models.FolderItem(**folder_common)
    return models.Item(**common)


def _restore_alias_link(
    db: Session,
    folder_id: int,
    item_id: int,
    restored_pairs: set[tuple[int, int]],
) -> bool:
    """Re-create one visible folder link during restore unless pending or already in DB."""
    pair = (int(folder_id), int(item_id))
    if pair in restored_pairs:
        return False
    restored_pairs.add(pair)
    existing = (
        db.query(models.ItemReference.id)
        .filter(
            models.ItemReference.context_id == pair[0],
            models.ItemReference.from_item_id == pair[0],
            models.ItemReference.to_item_id == pair[1],
            models.ItemReference.relation_kind == link_kinds.KIND_LINK,
        )
        .first()
    )
    if existing is not None:
        return False
    db.add(
        models.ItemReference(
            context_id=pair[0],
            from_item_id=pair[0],
            to_item_id=pair[1],
            relation_kind=link_kinds.KIND_LINK,
            visible_in_folder=True,
            metadata_json="{}",
        )
    )
    return True


def _restore_link_payload(
    db: Session,
    payload: dict[str, Any],
    old_to_new_id: dict[int, int],
    restored_keys: set[tuple[int, int, int, str]],
    restored_alias_pairs: set[tuple[int, int]],
) -> int | None:
    """Restore one full link payload with ID remapping and deduplication. Returns context_id if visible membership."""
    raw_ctx = payload.get("context_id")
    raw_from = payload.get("from_item_id")
    raw_to = payload.get("to_item_id")
    if raw_ctx is None or raw_from is None or raw_to is None:
        return None
    ctx_id = old_to_new_id.get(int(raw_ctx), int(raw_ctx))
    from_id = old_to_new_id.get(int(raw_from), int(raw_from))
    to_id = old_to_new_id.get(int(raw_to), int(raw_to))
    if from_id == to_id:
        return None

    canonical_kind, visible, attrs = link_kinds.normalize_kind_and_defaults(
        payload.get("relation_kind") or link_kinds.KIND_LINK,
        visible_in_folder=payload.get("visible_in_folder"),
        attributes=payload.get("attributes") or {},
        default_kind=link_kinds.KIND_LINK,
    )
    key = (ctx_id, from_id, to_id, canonical_kind)
    if key in restored_keys:
        return None

    if not db.query(models.FolderItem.id).filter(models.FolderItem.id == ctx_id).first():
        return None
    if not db.query(models.Item.id).filter(models.Item.id == from_id).first():
        return None
    if not db.query(models.Item.id).filter(models.Item.id == to_id).first():
        return None

    restored_keys.add(key)
    if canonical_kind == link_kinds.KIND_LINK and visible and from_id == ctx_id:
        restored_alias_pairs.add((ctx_id, to_id))

    existing = (
        db.query(models.ItemReference.id)
        .filter(
            models.ItemReference.context_id == ctx_id,
            models.ItemReference.from_item_id == from_id,
            models.ItemReference.to_item_id == to_id,
            models.ItemReference.relation_kind == canonical_kind,
        )
        .first()
    )
    if existing is not None:
        return None

    db.add(
        models.ItemReference(
            context_id=ctx_id,
            from_item_id=from_id,
            to_item_id=to_id,
            relation_kind=canonical_kind,
            visible_in_folder=visible,
            stage_name=payload.get("stage_name"),
            revision_label=payload.get("revision_label"),
            is_master=bool(payload.get("is_master", False)),
            metadata_json=json.dumps(attrs),
        )
    )
    return ctx_id if (canonical_kind == link_kinds.KIND_LINK and visible and from_id == ctx_id) else None


def restore_trash_entry(
    db: Session,
    trash_id: int,
    *,
    actor: str = "ui",
    record_history: bool = True,
) -> dict[str, Any]:
    entry = db.query(models.TrashEntry).filter(models.TrashEntry.id == trash_id).first()
    if not entry:
        raise LookupError("Trash entry not found")

    vault = vaults.get_vault(db, entry.vault_id)
    if not vault:
        raise ValueError("Owning vault not found")
    portable_vaults.ensure_vault_online(db, vault)
    store = vaults.vault_store(vault).resolve()

    snapshot = json.loads(entry.snapshot_json or "{}")
    nodes: list[dict[str, Any]] = list(snapshot.get("items") or [])
    if not nodes:
        raise ValueError("Trash snapshot is empty and cannot be restored")

    orig_root_path = Path(entry.original_path).resolve() if entry.original_path else None
    restored_root_path = orig_root_path
    moved_back: tuple[Path, Path] | None = None

    if entry.storage_mode == "managed" and entry.trashed_path:
        trashed_src = Path(entry.trashed_path).resolve()
        if not trashed_src.exists():
            raise ValueError("Trashed file on disk is missing")
        if orig_root_path is None:
            orig_root_path = store / trashed_src.name
        parent_dir = orig_root_path.parent
        parent_dir.mkdir(parents=True, exist_ok=True)
        dest_path = (
            orig_root_path
            if not orig_root_path.exists()
            else project_service._unique_destination(parent_dir, orig_root_path.name)
        )
        os.replace(trashed_src, dest_path)
        moved_back = (trashed_src, dest_path)
        restored_root_path = dest_path

    # Determine effective parent_id for root node
    root_parent_id = None
    if entry.original_parent_id is not None:
        parent_exists = db.query(models.Item.id).filter(models.Item.id == entry.original_parent_id).first()
        if parent_exists:
            root_parent_id = entry.original_parent_id

    old_to_new_id: dict[int, int] = {}
    tag_assignments: list[tuple[models.Item, list[str]]] = []
    existing_playlist_ids = {r[0] for r in db.query(models.Playlist.id).all()}

    try:
        restored_playlist_ids: set[int] = set()
        for idx, node in enumerate(nodes):
            old_id = int(node["old_id"])
            old_parent = node.get("old_parent_id")
            if idx == 0:
                new_parent_id = root_parent_id
            else:
                new_parent_id = old_to_new_id.get(int(old_parent)) if old_parent is not None else root_parent_id

            node_abs = node.get("absolute_path") or ""
            if (
                orig_root_path is not None
                and restored_root_path is not None
                and os.path.normcase(str(orig_root_path)) != os.path.normcase(str(restored_root_path))
                and node_abs
            ):
                try:
                    rel_to_root = Path(node_abs).resolve().relative_to(orig_root_path)
                    node_abs = str((restored_root_path / rel_to_root).resolve())
                except ValueError:
                    pass

            if node.get("storage_mode") == "managed" and node_abs and not Path(node_abs).exists():
                avail = "missing"
            else:
                avail = node.get("availability") or "ready"

            new_item = _instantiate_node({**node, "availability": avail}, vault.id, new_parent_id, node_abs)
            db.add(new_item)
            db.flush()
            old_to_new_id[old_id] = new_item.id

            if node.get("tags"):
                tag_assignments.append((new_item, list(node["tags"])))

            for pl in node.get("playlist_entries") or []:
                pid = int(pl["playlist_id"])
                if pid in existing_playlist_ids:
                    db.add(models.PlaylistItem(playlist_id=pid, item_id=new_item.id, position=int(pl.get("position", 0))))
                    restored_playlist_ids.add(pid)

        if restored_playlist_ids:
            db.flush()
            for pid in sorted(restored_playlist_ids):
                crud.normalize_playlist_positions(db, pid, touch_updated_at=True, commit=False)

        if tag_assignments:
            crud.set_items_tags(db, tag_assignments, flush=True)

        # Restore full link snapshots first, then legacy alias_folder_ids / outgoing_alias_item_ids
        restored_alias_pairs: set[tuple[int, int]] = set()
        restored_keys: set[tuple[int, int, int, str]] = set()
        affected_link_folders: set[int] = set()
        for link_payload in snapshot.get("links") or []:
            if isinstance(link_payload, dict):
                ctx_hit = _restore_link_payload(
                    db, link_payload, old_to_new_id, restored_keys, restored_alias_pairs
                )
                if ctx_hit is not None:
                    affected_link_folders.add(ctx_hit)
        db.flush()

        for node in nodes:
            new_id = old_to_new_id.get(int(node["old_id"]))
            if not new_id:
                continue
            for afid in node.get("alias_folder_ids") or []:
                folder_id = old_to_new_id.get(int(afid), int(afid))
                if folder_id == new_id or (folder_id, new_id) in restored_alias_pairs:
                    continue
                if db.query(models.FolderItem.id).filter(models.FolderItem.id == folder_id).first():
                    if _restore_alias_link(db, folder_id, new_id, restored_alias_pairs):
                        affected_link_folders.add(folder_id)
            for target_old_id in node.get("outgoing_alias_item_ids") or []:
                target_id = old_to_new_id.get(int(target_old_id), int(target_old_id))
                if target_id == new_id or (new_id, target_id) in restored_alias_pairs:
                    continue
                if db.query(models.Item.id).filter(models.Item.id == target_id).first():
                    if _restore_alias_link(db, new_id, target_id, restored_alias_pairs):
                        affected_link_folders.add(new_id)

        db.flush()
        for fid in affected_link_folders:
            folder_obj = db.query(models.FolderItem).filter(models.FolderItem.id == fid).first()
            if folder_obj is not None and not isinstance(folder_obj, models.ProjectItem):
                folder_obj.content_count = project_service._count_folder_contents(db, fid, None, None)

        db.delete(entry)
        db.commit()
    except Exception:
        db.rollback()
        if moved_back is not None:
            src, dst = moved_back
            if dst.exists() and not src.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dst, src)
        raise

    # Clean up empty .gaia/trash/<uid> slot
    if entry.trashed_path:
        slot_dir = Path(entry.trashed_path).resolve().parent
        trash_root = _trash_root(vault)
        if _is_within(trash_root, slot_dir) and slot_dir != trash_root:
            paths.safe_rmtree(slot_dir)

    portable_vaults.sync_after_mutation(db, vault.id)

    restored_root_id = old_to_new_id[int(nodes[0]["old_id"])]
    if record_history:
        history_service.record_op(
            db,
            op="restore",
            summary=f"Restored '{entry.title}' from trash",
            vault_id=vault.id,
            actor=actor,
            before={"trash_id": entry.id},
            after={"item_id": restored_root_id, "path": str(restored_root_path) if restored_root_path else entry.original_path},
        )

    return {
        "ok": True,
        "restored_item_id": restored_root_id,
        "restored_count": len(old_to_new_id),
        "path": str(restored_root_path) if restored_root_path else entry.original_path,
        "title": entry.title,
    }


def _delete_trash_slot_disk(db: Session, entry: models.TrashEntry) -> None:
    if entry.storage_mode != "managed" or not entry.trashed_path:
        return
    vault = vaults.get_vault(db, entry.vault_id)
    if not vault:
        return
    trash_root = _trash_root(vault)
    slot_dir = Path(entry.trashed_path).resolve().parent
    if _is_within(trash_root, slot_dir) and slot_dir != trash_root and slot_dir.exists():
        paths.safe_rmtree(slot_dir)


def purge_trash_entry(db: Session, trash_id: int, *, actor: str = "ui") -> dict[str, Any]:
    entry = db.query(models.TrashEntry).filter(models.TrashEntry.id == trash_id).first()
    if not entry:
        raise LookupError("Trash entry not found")
    vault = vaults.get_vault(db, entry.vault_id)
    if vault and entry.storage_mode == "managed":
        portable_vaults.ensure_vault_online(db, vault)
    _delete_trash_slot_disk(db, entry)
    vid = entry.vault_id
    title = entry.title
    db.delete(entry)
    db.commit()
    if vault:
        portable_vaults.sync_after_mutation(db, vault.id)
    history_service.record_op(
        db,
        op="purge",
        summary=f"Permanently deleted '{title}' from trash",
        vault_id=vid,
        actor=actor,
        before={"trash_id": trash_id, "title": title},
    )
    return {"ok": True, "purged_id": trash_id, "title": title}


def empty_trash(db: Session, *, vault_id: int | None = None, actor: str = "ui") -> dict[str, Any]:
    query = db.query(models.TrashEntry)
    if vault_id is not None:
        query = query.filter(models.TrashEntry.vault_id == int(vault_id))
    entries = query.all()
    if not entries:
        return {"ok": True, "purged_count": 0}

    vault_ids = {e.vault_id for e in entries}
    for vid in vault_ids:
        v = vaults.get_vault(db, vid)
        if v:
            portable_vaults.ensure_vault_online(db, v)

    for entry in entries:
        _delete_trash_slot_disk(db, entry)
        db.delete(entry)
    db.commit()

    for vid in vault_ids:
        portable_vaults.sync_after_mutation(db, vid)

    history_service.record_op(
        db,
        op="purge",
        summary=f"Emptied trash ({len(entries)} item(s))",
        vault_id=vault_id,
        actor=actor,
        after={"purged_count": len(entries)},
    )
    return {"ok": True, "purged_count": len(entries)}
