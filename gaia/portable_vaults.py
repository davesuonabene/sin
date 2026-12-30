"""Portable shared vault metadata sidecar, cross-OS sync, and offline protection."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from sqlalchemy.orm import Session, selectin_polymorphic, selectinload
import soundfile as sf

from core import portable_paths
from . import collection_importer, crud, link_kinds, mime_types, models, paths, project_manifest, project_service, reconciler, reference_service, schemas

VAULT_MANIFEST_REL = Path(".gaia") / "vault.json"
VAULT_MANIFEST_FORMAT = "gaia-portable-vault"
VAULT_MANIFEST_VERSION = 1

_SYNCABLE_AUDIO_TYPES = {"audio", "track", "sample"}
_DISCOVERY_LOCK = threading.RLock()
_MANIFEST_HEADER_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_SKIP_MOUNT_SCAN_DIRS = {
    "System Volume Information",
    "Windows",
    "Program Files",
    "Program Files (x86)",
    "Users",
    "ProgramData",
    "Recovery",
}


class VaultOfflineError(ValueError):
    """Raised when a mutation targets a portable vault whose storage is disconnected."""


def vault_manifest_path(store: Path) -> Path:
    return Path(store) / VAULT_MANIFEST_REL


def read_vault_manifest(store: Path) -> dict[str, Any] | None:
    manifest = vault_manifest_path(store)
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("format") == VAULT_MANIFEST_FORMAT:
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _vault_store_from_fields(
    storage_key: str,
    custom_path: str | None,
    custom_layout: str | None,
) -> Path:
    if custom_path:
        root = Path(custom_path).expanduser().resolve()
        if (custom_layout or "root") == "vault":
            return root
        return root / storage_key
    return paths.vaults_directory().resolve() / storage_key


def is_vault_online_raw(
    *,
    is_portable: bool,
    storage_key: str,
    custom_path: str | None,
    custom_layout: str | None,
    vault_uid: str | None = None,
) -> bool:
    store = _vault_store_from_fields(storage_key, custom_path, custom_layout)
    if not is_portable:
        # Non-portable vaults in the default asset store are always considered online.
        if not custom_path:
            return True
        return store.is_dir()
    if not store.is_dir():
        return False
    if vault_uid:
        doc = read_vault_manifest(store)
        if doc and doc.get("vault_uid") and doc.get("vault_uid") != vault_uid:
            return False
    return True


def is_vault_online(vault: models.Vault) -> bool:
    return is_vault_online_raw(
        is_portable=bool(getattr(vault, "is_portable", False)),
        storage_key=vault.storage_key,
        custom_path=vault.custom_path,
        custom_layout=getattr(vault, "custom_layout", "root"),
        vault_uid=getattr(vault, "vault_uid", None),
    )


def _rewrite_vault_store_paths(
    db: Session,
    vault: models.Vault,
    old_store: Path,
    new_store: Path,
) -> None:
    from . import vaults as vaults_service

    operations: list[dict[str, str]] = []
    if os.path.normcase(str(old_store)) != os.path.normcase(str(new_store)):
        operations.append({"source": str(old_store), "target": str(new_store)})

    # If the vault sits on a labeled volume whose mount point changed (e.g., H:\ -> I:\),
    # rewrite sibling external_reference items on the same volume too.
    old_vol_root: Path | None = None
    if vault.volume_rel_path:
        rel_parts = [p for p in vault.volume_rel_path.replace("\\", "/").strip("/").split("/") if p]
        if rel_parts and len(old_store.parts) >= len(rel_parts):
            cand_root = old_store
            for _ in rel_parts:
                cand_root = cand_root.parent
            old_vol_root = cand_root
    elif old_store.parent != old_store:
        old_vol_root = old_store.parent

    _lbl, new_vol_root, _rel = portable_paths.get_volume_for_path(new_store)
    if (
        old_vol_root is not None
        and new_vol_root is not None
        and os.path.normcase(str(old_vol_root)) != os.path.normcase(str(new_vol_root))
    ):
        operations.append({"source": str(old_vol_root), "target": str(new_vol_root)})

    if not operations:
        return

    vaults_service.rewrite_managed_paths(db.connection(), operations, preserve_source_paths=True)
    # Also rewrite mirror source paths inside this vault
    for mirror in db.query(models.VaultMirror).filter(models.VaultMirror.vault_id == vault.id).all():
        if mirror.source_path:
            updated_src = vaults_service._replace_path(mirror.source_path, operations)
            if updated_src and updated_src != mirror.source_path:
                mirror.source_path = updated_src


def try_auto_relocate_vault(db: Session, vault: models.Vault) -> bool:
    """If a portable vault's drive letter / mount point changed, rebind via volume label + UID."""
    if not getattr(vault, "is_portable", False):
        return False
    if is_vault_online(vault):
        return False
    label = (getattr(vault, "volume_label", None) or "").strip()
    if not label:
        return False

    mount = portable_paths.find_volume_mount(label)
    if mount is None:
        return False

    rel_path = (getattr(vault, "volume_rel_path", None) or vault.storage_key or "").strip("/\\")
    if not rel_path:
        return False
    candidate_store = (mount / Path(*[p for p in rel_path.split("/") if p])).resolve()
    if not candidate_store.is_dir():
        return False

    doc = read_vault_manifest(candidate_store)
    if getattr(vault, "vault_uid", None) and doc and doc.get("vault_uid") != vault.vault_uid:
        return False

    old_store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    )
    _rewrite_vault_store_paths(db, vault, old_store, candidate_store)
    key_conflict = (
        db.query(models.Vault.id)
        .filter(models.Vault.storage_key == candidate_store.name, models.Vault.id != vault.id)
        .first()
    )
    if key_conflict:
        vault.custom_path = str(candidate_store)
        vault.custom_layout = "vault"
    else:
        vault.custom_path = str(candidate_store.parent)
        vault.custom_layout = "root"
        vault.storage_key = candidate_store.name
    vault.volume_rel_path = rel_path
    db.commit()
    return True


def ensure_vault_online(db: Session, vault_or_id: models.Vault | int | None) -> models.Vault | None:
    """Raise ``VaultOfflineError`` if a portable vault is disconnected."""
    if vault_or_id is None:
        return None
    if isinstance(vault_or_id, int):
        vault = db.query(models.Vault).filter(models.Vault.id == vault_or_id).first()
    else:
        vault = vault_or_id
    if vault is None:
        return None
    if not getattr(vault, "is_portable", False):
        return vault
    if not is_vault_online(vault):
        try_auto_relocate_vault(db, vault)
    if not is_vault_online(vault):
        vol_hint = getattr(vault, "volume_label", None) or vault.custom_path or vault.storage_key
        raise VaultOfflineError(
            f"Portable vault '{vault.name}' is offline — connect '{vol_hint}' or relocate its path to edit."
        )
    return vault


def ensure_items_vaults_online(db: Session, item_ids: list[int]) -> set[int]:
    """Ensure every vault owning any of ``item_ids`` is online; returns affected vault IDs."""
    unique_ids = [int(i) for i in dict.fromkeys(item_ids) if i is not None]
    if not unique_ids:
        return set()
    rows = (
        db.query(models.Item.vault_id)
        .filter(models.Item.id.in_(unique_ids))
        .distinct()
        .all()
    )
    vault_ids = {int(r[0]) for r in rows if r[0] is not None}
    for vid in vault_ids:
        ensure_vault_online(db, vid)
    return vault_ids


def _item_portable_key(item: models.Item, store: Path) -> str:
    return portable_paths.to_portable_uri(item.absolute_path, vault_store=store)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_vault_identity_fields(vault: models.Vault, store: Path) -> None:
    if not vault.vault_uid:
        vault.vault_uid = str(uuid.uuid4())
    label, _mount, rel_posix = portable_paths.get_volume_for_path(store)
    if label:
        vault.volume_label = label
        vault.volume_rel_path = rel_posix or vault.storage_key
    elif not vault.volume_rel_path:
        vault.volume_rel_path = vault.storage_key


def export_portable_vault_manifest(
    db: Session,
    vault_id: int,
    *,
    bump_rev: bool = True,
) -> dict[str, Any] | None:
    """Serialize portable vault state from ``db`` to ``<vault_store>/.gaia/vault.json``."""
    vault = db.query(models.Vault).filter(models.Vault.id == vault_id).first()
    if not vault or not getattr(vault, "is_portable", False):
        return None
    if not is_vault_online(vault):
        return None

    store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    ).resolve()
    _ensure_vault_identity_fields(vault, store)

    all_ids = [
        r[0]
        for r in db.query(models.Item.id)
        .filter(models.Item.vault_id == vault.id)
        .order_by(models.Item.id.asc())
        .all()
    ]
    items: list[models.Item] = []
    for offset in range(0, len(all_ids), 900):
        batch = all_ids[offset : offset + 900]
        items.extend(
            db.query(models.Item)
            .options(
                selectin_polymorphic(models.Item, crud.ITEM_POLYMORPHIC_TYPES),
                selectinload(models.Item.tags),
            )
            .filter(models.Item.id.in_(batch))
            .order_by(models.Item.id.asc())
            .all()
        )
    key_by_id: dict[int, str] = {}
    for it in items:
        key_by_id[it.id] = _item_portable_key(it, store)

    serialized_items: list[dict[str, Any]] = []
    for it in items:
        p_key = key_by_id[it.id]
        parent_key = key_by_id.get(it.parent_id) if it.parent_id is not None else None
        attrs = portable_paths.rewrite_portable_value(
            dict(it.attributes or {}),
            vault_store=store,
            to_portable=True,
        )
        entry: dict[str, Any] = {
            "portable_path": p_key,
            "parent_portable_path": parent_key,
            "type": it.type,
            "storage_mode": getattr(it, "storage_mode", "managed") or "managed",
            "availability": getattr(it, "availability", "ready") or "ready",
            "file_hash": it.file_hash,
            "size_bytes": it.size_bytes,
            "mime_type": it.mime_type,
            "tags": sorted({t.name for t in (it.tags or [])}),
            "attributes": attrs,
        }
        if crud.supports_rating(it) and getattr(it, "rating", None) is not None:
            entry["rating"] = float(it.rating)
        if getattr(it, "color", None) is not None:
            entry["color"] = str(it.color)
        if isinstance(it, models.FolderItem):
            entry["title"] = it.title
            entry["source_kind"] = it.source_kind
            if it.source_path:
                entry["source_portable_path"] = portable_paths.to_portable_uri(it.source_path, vault_store=store)
            entry["content_count"] = int(it.content_count or 0)
        if isinstance(it, models.ProjectItem):
            entry["project_kind"] = getattr(it, "project_kind", "audio") or "audio"
            entry["editor_engine"] = getattr(it, "editor_engine", "sin") or "sin"
        if isinstance(it, models.MultitrackItem):
            entry["bpm"] = it.bpm
            entry["key"] = it.key
            entry["is_valid_length"] = bool(it.is_valid_length)
            entry["length_variance"] = float(it.length_variance or 0.0)
            if it.stems_json:
                try:
                    raw_stems = json.loads(it.stems_json)
                    entry["stems"] = portable_paths.rewrite_portable_value(
                        raw_stems, vault_store=store, to_portable=True
                    )
                except (TypeError, ValueError):
                    pass
        if isinstance(it, models.SampleItem):
            entry["bpm"] = it.bpm
            entry["key"] = it.key
            entry["is_loop"] = bool(it.is_loop)
        elif isinstance(it, models.MidiItem):
            entry["bpm"] = it.bpm
            entry["key"] = it.key
        serialized_items.append(entry)

    serialized_refs: list[dict[str, Any]] = []
    if key_by_id:
        refs = (
            db.query(models.ItemReference)
            .join(models.Item, models.ItemReference.context_id == models.Item.id)
            .filter(models.Item.vault_id == vault.id)
            .order_by(models.ItemReference.id.asc())
            .all()
        )
        for ref in refs:
            ctx_k = key_by_id.get(ref.context_id)
            from_k = key_by_id.get(ref.from_item_id)
            to_k = key_by_id.get(ref.to_item_id)
            if not (ctx_k and from_k and to_k):
                continue
            try:
                canonical_kind = link_kinds.normalize_relation_kind(ref.relation_kind, default=link_kinds.KIND_USE)
            except ValueError:
                canonical_kind = ref.relation_kind or link_kinds.KIND_USE
            serialized_refs.append({
                "context_portable_path": ctx_k,
                "from_portable_path": from_k,
                "to_portable_path": to_k,
                "relation_kind": canonical_kind,
                "visible_in_folder": bool(getattr(ref, "visible_in_folder", False)),
                "stage_name": ref.stage_name,
                "revision_label": ref.revision_label,
                "is_master": bool(ref.is_master),
                "attributes": dict(ref.attributes or {}),
            })

    serialized_mirrors: list[dict[str, Any]] = []
    for m in (
        db.query(models.VaultMirror)
        .filter(models.VaultMirror.vault_id == vault.id)
        .order_by(models.VaultMirror.id.asc())
        .all()
    ):
        serialized_mirrors.append({
            "source_portable_path": portable_paths.to_portable_uri(m.source_path, vault_store=store),
            "target_folder_path": m.target_folder_path,
            "root_portable_path": key_by_id.get(m.root_item_id) if m.root_item_id else None,
            "mode": m.mode,
            "enabled": bool(m.enabled),
        })

    new_rev = int(vault.portable_rev or 0) + (1 if bump_rev else 0)
    if new_rev <= 0:
        new_rev = 1
    now = datetime.datetime.utcnow()

    doc = {
        "format": VAULT_MANIFEST_FORMAT,
        "version": VAULT_MANIFEST_VERSION,
        "vault_uid": vault.vault_uid,
        "name": vault.name,
        "description": vault.description,
        "storage_key": vault.storage_key,
        "volume_label": vault.volume_label,
        "volume_rel_path": vault.volume_rel_path,
        "preview": vault.preview,
        "rev": new_rev,
        "updated_at": now.replace(tzinfo=datetime.timezone.utc).isoformat(),
        "items": serialized_items,
        "references": serialized_refs,
        "mirrors": serialized_mirrors,
    }
    _atomic_write_json(vault_manifest_path(store), doc)
    _MANIFEST_HEADER_CACHE.pop(os.path.normcase(str(vault_manifest_path(store))), None)
    vault.portable_rev = new_rev
    vault.last_portable_sync_at = now
    db.commit()
    return doc


def sync_after_mutation(db: Session, vault_ids: set[int] | list[int] | int | None) -> None:
    """Export sidecar manifests for any online portable vaults in ``vault_ids``."""
    if vault_ids is None:
        return
    ids = {int(vault_ids)} if isinstance(vault_ids, int) else {int(v) for v in vault_ids if v is not None}
    for vid in sorted(ids):
        vault = db.query(models.Vault).filter(models.Vault.id == vid).first()
        if vault and getattr(vault, "is_portable", False) and is_vault_online(vault):
            export_portable_vault_manifest(db, vid, bump_rev=True)


def _clear_vault_local_rows(db: Session, vault_id: int) -> None:
    """Delete only local DB rows belonging to ``vault_id`` without touching disk."""
    vault_item_ids_q = db.query(models.Item.id).filter(models.Item.vault_id == vault_id)
    vault_item_ids = [r[0] for r in vault_item_ids_q.all()]
    if vault_item_ids:
        from sqlalchemy import or_

        affected_playlist_ids: set[int] = set()
        for offset in range(0, len(vault_item_ids), 900):
            batch = vault_item_ids[offset : offset + 900]
            db.query(models.ItemReference).filter(
                or_(
                    models.ItemReference.context_id.in_(batch),
                    models.ItemReference.from_item_id.in_(batch),
                    models.ItemReference.to_item_id.in_(batch),
                )
            ).delete(synchronize_session=False)
            db.execute(models.item_tags.delete().where(models.item_tags.c.item_id.in_(batch)))
            affected_playlist_ids.update(
                int(row[0])
                for row in db.query(models.PlaylistItem.playlist_id)
                .filter(models.PlaylistItem.item_id.in_(batch))
                .distinct()
                .all()
            )
            db.query(models.PlaylistItem).filter(models.PlaylistItem.item_id.in_(batch)).delete(synchronize_session=False)
            db.query(models.VaultImportLog).filter(models.VaultImportLog.item_id.in_(batch)).update(
                {models.VaultImportLog.item_id: None}, synchronize_session=False
            )
        if affected_playlist_ids:
            db.flush()
            for pid in sorted(affected_playlist_ids):
                crud.normalize_playlist_positions(db, pid, touch_updated_at=True, commit=False)

    db.query(models.VaultImportLog).filter(models.VaultImportLog.vault_id == vault_id).delete(synchronize_session=False)
    db.query(models.VaultMirror).filter(models.VaultMirror.vault_id == vault_id).delete(synchronize_session=False)

    # Delete concrete items bottom-up by tree depth so SQLAlchemy joined-table
    # inheritance and SQLite foreign_keys=ON delete leaves before parents.
    all_items = db.query(models.Item).filter(models.Item.vault_id == vault_id).all()
    parent_by_id = {it.id: it.parent_id for it in all_items}
    depth_cache: dict[int, int] = {}

    def _depth(iid: int, seen: set[int]) -> int:
        if iid in depth_cache:
            return depth_cache[iid]
        pid = parent_by_id.get(iid)
        if pid is None or pid not in parent_by_id or pid in seen:
            depth_cache[iid] = 0
            return 0
        seen.add(iid)
        d = 1 + _depth(pid, seen)
        depth_cache[iid] = d
        return d

    by_depth: dict[int, list[models.Item]] = {}
    for it in all_items:
        d = _depth(it.id, set())
        by_depth.setdefault(d, []).append(it)

    for d in sorted(by_depth.keys(), reverse=True):
        for item in by_depth[d]:
            db.delete(item)
        db.flush()


def _create_item_from_entry(
    db: Session,
    *,
    vault_id: int,
    parent_id: int | None,
    abs_path: Path,
    entry: dict[str, Any],
    store: Path,
    vol_label: str | None,
) -> models.Item:
    item_type = entry.get("type") or "item"
    storage_mode = entry.get("storage_mode") or "managed"
    availability = "ready" if abs_path.exists() else "missing"
    attrs = portable_paths.rewrite_portable_value(
        dict(entry.get("attributes") or {}),
        vault_store=store,
        to_portable=False,
        volume_label_hint=vol_label,
    )
    is_sample_pack = item_type in {"folder", "collection"} and attrs.get("profile_id") == "sample_pack"
    raw_rating = entry.get("rating")
    restored_rating = None
    if raw_rating is not None and (crud.supports_rating(item_type) or is_sample_pack):
        try:
            restored_rating = crud.normalize_rating(raw_rating)
        except ValueError:
            restored_rating = None
    raw_color = entry.get("color")
    restored_color = None
    if raw_color is not None:
        try:
            restored_color = crud.normalize_color(raw_color)
        except ValueError:
            restored_color = None
    common = dict(
        absolute_path=str(abs_path),
        vault_id=vault_id,
        parent_id=parent_id,
        file_hash=entry.get("file_hash"),
        size_bytes=entry.get("size_bytes"),
        mime_type=entry.get("mime_type"),
        storage_mode=storage_mode,
        availability=availability,
        rating=restored_rating,
        color=restored_color,
        metadata_json=json.dumps(attrs),
    )

    if item_type == "project":
        obj: models.Item = models.ProjectItem(
            **common,
            title=entry.get("title") or abs_path.name,
            source_kind=entry.get("source_kind") or "managed",
            source_path=str(
                portable_paths.resolve_portable_path(
                    entry.get("source_portable_path"),
                    vault_store=store,
                    volume_label_hint=vol_label,
                )
                or abs_path
            ),
            content_count=int(entry.get("content_count") or 0),
            project_kind=entry.get("project_kind") or "audio",
            editor_engine=entry.get("editor_engine") or "sin",
        )
    elif item_type in {"multitrack", "zoom_h4"}:
        stems_raw = entry.get("stems")
        stems_resolved = (
            portable_paths.rewrite_portable_value(
                stems_raw,
                vault_store=store,
                to_portable=False,
                volume_label_hint=vol_label,
            )
            if stems_raw is not None
            else None
        )
        cls = models.ZoomH4Item if item_type == "zoom_h4" else models.MultitrackItem
        obj = cls(
            **common,
            title=entry.get("title") or abs_path.name,
            source_kind=entry.get("source_kind") or "folder",
            source_path=str(
                portable_paths.resolve_portable_path(
                    entry.get("source_portable_path"),
                    vault_store=store,
                    volume_label_hint=vol_label,
                )
                or abs_path
            ),
            content_count=int(entry.get("content_count") or 0),
            bpm=entry.get("bpm"),
            key=entry.get("key"),
            is_valid_length=bool(entry.get("is_valid_length", True)),
            length_variance=float(entry.get("length_variance") or 0.0),
            stems_json=json.dumps(stems_resolved) if stems_resolved is not None else None,
        )
    elif item_type in {"folder", "collection"}:
        cls = models.CollectionItem if item_type == "collection" else models.FolderItem
        obj = cls(
            **common,
            title=entry.get("title") or abs_path.name,
            source_kind=entry.get("source_kind") or "managed",
            source_path=str(
                portable_paths.resolve_portable_path(
                    entry.get("source_portable_path"),
                    vault_store=store,
                    volume_label_hint=vol_label,
                )
                or abs_path
            ),
            content_count=int(entry.get("content_count") or 0),
        )
    elif item_type == "sample":
        obj = models.SampleItem(
            **common,
            bpm=entry.get("bpm"),
            key=entry.get("key"),
            is_loop=bool(entry.get("is_loop", False)),
        )
    elif item_type == "track":
        obj = models.TrackItem(**common)
    elif item_type == "audio":
        obj = models.AudioItem(**common)
    elif item_type == "midi":
        obj = models.MidiItem(**common, bpm=entry.get("bpm"), key=entry.get("key"))
    elif item_type == "video":
        obj = models.VideoItem(**common)
    elif item_type == "sequence":
        obj = models.SequenceItem(**common)
    else:
        obj = models.Item(**common, type=item_type)

    db.add(obj)
    db.flush()
    tags = [str(t).strip() for t in (entry.get("tags") or []) if str(t).strip()]
    if tags:
        crud.set_item_tags(db, obj.id, tags, commit=False)
    return obj


def sync_from_portable_manifest(
    db: Session,
    vault: models.Vault,
    *,
    reset_local: bool = True,
) -> dict[str, Any]:
    """Reconstruct local ``gaia.db`` rows for ``vault`` from ``<vault_store>/.gaia/vault.json``."""
    store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    ).resolve()
    doc = read_vault_manifest(store)
    if not doc:
        return {"synced": False, "reason": "no_manifest"}

    if reset_local:
        _clear_vault_local_rows(db, vault.id)

    vol_label = doc.get("volume_label") or getattr(vault, "volume_label", None)
    raw_items: list[dict[str, Any]] = list(doc.get("items") or [])
    by_portable: dict[str, dict[str, Any]] = {}
    for entry in raw_items:
        p = entry.get("portable_path")
        if p:
            by_portable[p] = entry

    created_by_portable: dict[str, models.Item] = {}

    def ensure_entry(p_key: str, visiting: set[str]) -> models.Item | None:
        if p_key in created_by_portable:
            return created_by_portable[p_key]
        entry = by_portable.get(p_key)
        if not entry or p_key in visiting:
            return None
        visiting.add(p_key)
        parent_id: int | None = None
        parent_key = entry.get("parent_portable_path")
        if parent_key:
            parent_obj = ensure_entry(parent_key, visiting)
            if parent_obj is not None:
                parent_id = parent_obj.id
        resolved_path = portable_paths.resolve_portable_path(
            p_key,
            vault_store=store,
            volume_label_hint=vol_label,
        )
        if resolved_path is None:
            resolved_path = store / p_key.replace("vault://", "").lstrip("/")
        obj = _create_item_from_entry(
            db,
            vault_id=vault.id,
            parent_id=parent_id,
            abs_path=resolved_path,
            entry=entry,
            store=store,
            vol_label=vol_label,
        )
        created_by_portable[p_key] = obj
        visiting.remove(p_key)
        return obj

    for entry in raw_items:
        p_key = entry.get("portable_path")
        if p_key:
            ensure_entry(p_key, set())

    refs_created = 0
    seen_ref_keys: set[tuple[int, int, int, str]] = set()
    for ref in doc.get("references") or []:
        ctx_obj = created_by_portable.get(ref.get("context_portable_path") or "")
        from_obj = created_by_portable.get(ref.get("from_portable_path") or "")
        to_obj = created_by_portable.get(ref.get("to_portable_path") or "")
        if not (ctx_obj and from_obj and to_obj) or from_obj.id == to_obj.id:
            continue
        canonical_kind, visible, ref_attrs = link_kinds.normalize_kind_and_defaults(
            ref.get("relation_kind") or link_kinds.KIND_USE,
            visible_in_folder=ref.get("visible_in_folder"),
            attributes=ref.get("attributes") or {},
            default_kind=link_kinds.KIND_USE,
        )
        ref_key = (int(ctx_obj.id), int(from_obj.id), int(to_obj.id), canonical_kind)
        if ref_key in seen_ref_keys:
            continue
        seen_ref_keys.add(ref_key)
        ref_row = models.ItemReference(
            context_id=ctx_obj.id,
            from_item_id=from_obj.id,
            to_item_id=to_obj.id,
            relation_kind=canonical_kind,
            visible_in_folder=visible,
            stage_name=ref.get("stage_name"),
            revision_label=ref.get("revision_label"),
            is_master=bool(ref.get("is_master", False)),
            metadata_json=json.dumps(ref_attrs),
        )
        db.add(ref_row)
        refs_created += 1

    for m in doc.get("mirrors") or []:
        src_p = portable_paths.resolve_portable_path(
            m.get("source_portable_path"),
            vault_store=store,
            volume_label_hint=vol_label,
        )
        if src_p is None:
            continue
        root_obj = created_by_portable.get(m.get("root_portable_path") or "")
        mirror = models.VaultMirror(
            vault_id=vault.id,
            source_path=str(src_p),
            target_folder_path=m.get("target_folder_path") or src_p.name,
            root_item_id=root_obj.id if root_obj else None,
            mode=m.get("mode") or "reference_1to1",
            enabled=bool(m.get("enabled", True)),
        )
        db.add(mirror)

    doc_name = (doc.get("name") or "").strip()
    if doc_name and doc_name != vault.name:
        conflict = (
            db.query(models.Vault.id)
            .filter(models.Vault.name == doc_name, models.Vault.id != vault.id)
            .first()
        )
        if not conflict:
            vault.name = doc_name
    if "description" in doc:
        vault.description = doc.get("description")
    doc_preview = (doc.get("preview") or "").strip().lower()
    if doc_preview in {"quick", "lazy", "hidden"}:
        vault.preview = doc_preview

    vault.is_portable = True
    vault.vault_uid = doc.get("vault_uid") or vault.vault_uid or str(uuid.uuid4())
    label_now, _mount, rel_now = portable_paths.get_volume_for_path(store)
    vault.volume_label = label_now or doc.get("volume_label") or vault.volume_label
    vault.volume_rel_path = rel_now or doc.get("volume_rel_path") or vault.storage_key
    vault.portable_rev = int(doc.get("rev") or 1)
    vault.last_portable_sync_at = datetime.datetime.utcnow()

    from . import mirrors as mirrors_service

    mirrors_service._refresh_folder_counts(db, vault.id)
    db.commit()
    return {
        "synced": True,
        "items_count": len(created_by_portable),
        "references_count": refs_created,
        "rev": vault.portable_rev,
    }


def _should_skip_name(name: str) -> bool:
    return (
        not name
        or name in reconciler.IGNORE_DIRNAMES
        or name.startswith((".", "._", "~$", ".deleting-"))
    )


def _find_project_dirs(store: Path) -> list[Path]:
    """Walk ``store`` to find project directories containing ``project.json`` without recursing inside projects."""
    found: list[Path] = []
    stack = [store]
    while stack:
        curr = stack.pop()
        try:
            with os.scandir(curr) as it:
                entries = list(it)
        except OSError:
            continue
        names = {e.name for e in entries}
        if curr != store and "project.json" in names:
            found.append(curr)
            continue
        subdirs = [
            Path(e.path)
            for e in entries
            if e.is_dir(follow_symlinks=False) and not _should_skip_name(e.name)
        ]
        for sd in sorted(subdirs, reverse=True):
            stack.append(sd)
    found.sort(key=lambda p: str(p).casefold())
    return found


def bootstrap_vault_from_disk(db: Session, vault: models.Vault) -> dict[str, Any]:
    """Bootstrap a newly attached vault from on-disk ``project.json`` files & media without slow hashing."""
    store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    ).resolve()
    _ensure_vault_identity_fields(vault, store)
    vol_label = vault.volume_label

    folder_cache: dict[str, models.FolderItem] = {}

    def ensure_folder_chain(dir_path: Path) -> models.FolderItem | None:
        try:
            rel = dir_path.relative_to(store)
        except ValueError:
            return None
        parts = [p for p in rel.parts if p and p != "."]
        if not parts:
            return None
        curr_parent_id: int | None = None
        curr_folder: models.FolderItem | None = None
        for idx in range(len(parts)):
            sub = (store / Path(*parts[: idx + 1])).resolve()
            key = os.path.normcase(str(sub))
            existing = folder_cache.get(key)
            if existing is None:
                existing = models.FolderItem(
                    absolute_path=str(sub),
                    vault_id=vault.id,
                    parent_id=curr_parent_id,
                    title=sub.name,
                    source_kind="managed",
                    source_path=str(sub),
                    content_count=0,
                    type="folder",
                    storage_mode="managed",
                    availability="ready",
                    metadata_json=json.dumps({
                        "is_folder": True,
                        "profile_id": "folder",
                        "profile_label": "Folder",
                    }),
                )
                db.add(existing)
                db.flush()
                folder_cache[key] = existing
            curr_folder = existing
            curr_parent_id = existing.id
        return curr_folder

    ext_folder_cache: dict[str, models.FolderItem] = {}

    def ensure_external_folder_chain(dir_path: Path) -> models.FolderItem | None:
        """Synthesize an ``external_reference`` FolderItem chain for off-vault files on a volume."""
        _lbl, vol_mount, rel_posix = portable_paths.get_volume_for_path(dir_path)
        if vol_mount is None or not rel_posix:
            key = os.path.normcase(str(dir_path))
            existing = ext_folder_cache.get(key)
            if existing is None:
                existing = models.FolderItem(
                    absolute_path=str(dir_path),
                    vault_id=vault.id,
                    parent_id=None,
                    title=dir_path.name or str(dir_path),
                    source_kind="folder",
                    source_path=str(dir_path),
                    content_count=0,
                    type="folder",
                    storage_mode="external_reference",
                    availability="ready" if dir_path.is_dir() else "missing",
                    metadata_json=json.dumps({
                        "is_folder": True,
                        "profile_id": "folder",
                        "profile_label": "Folder",
                    }),
                )
                db.add(existing)
                db.flush()
                ext_folder_cache[key] = existing
            return existing

        parts = [p for p in rel_posix.split("/") if p and p != "."]
        if not parts:
            return None
        curr_parent_id: int | None = None
        curr_folder: models.FolderItem | None = None
        for idx in range(len(parts)):
            sub = (vol_mount / Path(*parts[: idx + 1])).resolve()
            key = os.path.normcase(str(sub))
            existing = ext_folder_cache.get(key)
            if existing is None:
                existing = models.FolderItem(
                    absolute_path=str(sub),
                    vault_id=vault.id,
                    parent_id=curr_parent_id,
                    title=sub.name,
                    source_kind="folder",
                    source_path=str(sub),
                    content_count=0,
                    type="folder",
                    storage_mode="external_reference",
                    availability="ready" if sub.is_dir() else "missing",
                    metadata_json=json.dumps({
                        "is_folder": True,
                        "profile_id": "folder",
                        "profile_label": "Folder",
                    }),
                )
                db.add(existing)
                db.flush()
                ext_folder_cache[key] = existing
            curr_folder = existing
            curr_parent_id = existing.id
        return curr_folder

    def resolve_parent_for_path(
        file_path: Path,
        proj: models.ProjectItem,
        *,
        is_inside_project: bool,
        is_inside_store: bool,
    ) -> int | None:
        if is_inside_project:
            return proj.id
        if is_inside_store:
            pf = ensure_folder_chain(file_path.parent)
            return pf.id if pf else None
        ef = ensure_external_folder_chain(file_path.parent)
        return ef.id if ef else None

    item_by_norm: dict[str, models.Item] = {}
    project_dirs = _find_project_dirs(store)
    project_roots_norm = {os.path.normcase(str(p.resolve())) for p in project_dirs}

    def create_leaf_fast(
        file_path: Path,
        *,
        parent_id: int | None,
        storage_mode: str,
        item_type: str | None = None,
        file_hash: str | None = None,
        size_bytes: int | None = None,
        mime_type: str | None = None,
        title: str | None = None,
        extra_attrs: dict[str, Any] | None = None,
    ) -> models.Item:
        norm = os.path.normcase(str(file_path))
        if norm in item_by_norm:
            return item_by_norm[norm]
        resolved_type = item_type or reconciler.infer_file_type(file_path.name)
        exists = file_path.is_file()
        if size_bytes is None and exists:
            try:
                size_bytes = file_path.stat().st_size
            except OSError:
                size_bytes = None
        if mime_type is None:
            mime_type = mime_types.guess_mime_type(file_path) or (
                "audio/wav" if resolved_type in _SYNCABLE_AUDIO_TYPES else None
            )
        attrs = dict(extra_attrs or {})
        if title:
            attrs.setdefault("title", title)
        entry = {
            "type": resolved_type,
            "storage_mode": storage_mode,
            "file_hash": file_hash,
            "size_bytes": size_bytes,
            "mime_type": mime_type,
            "attributes": attrs,
        }
        obj = _create_item_from_entry(
            db,
            vault_id=vault.id,
            parent_id=parent_id,
            abs_path=file_path,
            entry=entry,
            store=store,
            vol_label=vol_label,
        )
        item_by_norm[norm] = obj
        return obj

    projects_created = 0
    refs_created = 0

    for proj_dir in project_dirs:
        parent_folder = ensure_folder_chain(proj_dir.parent) if proj_dir.parent != store else None
        doc_path = proj_dir / "project.json"
        try:
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            doc = {}
        if not isinstance(doc, dict):
            doc = {}

        proj_kind = doc.get("project_kind") or "audio"
        ed_engine = doc.get("editor_engine") or "sin"
        proj = models.ProjectItem(
            absolute_path=str(proj_dir),
            vault_id=vault.id,
            parent_id=parent_folder.id if parent_folder else None,
            title=proj_dir.name,
            source_kind="managed",
            source_path=str(proj_dir),
            content_count=0,
            type="project",
            storage_mode="managed",
            availability="ready",
            project_kind=proj_kind,
            editor_engine=ed_engine,
            metadata_json=json.dumps({
                "title": proj_dir.name,
                "project_kind": proj_kind,
                "editor_engine": ed_engine,
            }),
        )
        db.add(proj)
        db.flush()
        item_by_norm[os.path.normcase(str(proj_dir))] = proj
        projects_created += 1

        # Keep track of referenced item IDs and canonical link tuples for this project to avoid duplicates
        linked_target_ids: set[int] = set()
        seen_proj_ref_keys: set[tuple[int, int, int, str]] = {
            (int(r.context_id), int(r.from_item_id), int(r.to_item_id), str(r.relation_kind))
            for r in db.query(models.ItemReference).filter(models.ItemReference.context_id == proj.id).all()
        }

        for ref_entry in doc.get("references") or []:
            if not isinstance(ref_entry, dict):
                continue
            item_info = ref_entry.get("item") or {}
            path_desc = item_info.get("path") or {}
            scope = path_desc.get("scope")
            raw_path = path_desc.get("relative_path") if scope == "project" else (
                path_desc.get("portable_path") or path_desc.get("absolute_path")
            )
            resolved = portable_paths.resolve_portable_path(
                raw_path,
                project_root=proj_dir,
                vault_store=store,
                volume_label_hint=vol_label,
            )
            if resolved is None:
                continue

            is_inside_project = False
            try:
                resolved.relative_to(proj_dir)
                is_inside_project = True
            except ValueError:
                pass
            is_inside_store = False
            try:
                resolved.relative_to(store)
                is_inside_store = True
            except ValueError:
                pass

            ref_type = item_info.get("type") or reconciler.infer_file_type(resolved.name)
            norm_res = os.path.normcase(str(resolved))

            if ref_type in {"multitrack", "zoom_h4"} and resolved.is_dir():
                target_obj = item_by_norm.get(norm_res)
                if target_obj is None:
                    cls = models.ZoomH4Item if ref_type == "zoom_h4" else models.MultitrackItem
                    target_obj = cls(
                        absolute_path=str(resolved),
                        vault_id=vault.id,
                        parent_id=proj.id if is_inside_project else None,
                        title=item_info.get("title") or resolved.name,
                        source_kind="folder",
                        source_path=str(resolved),
                        content_count=0,
                        type=ref_type,
                        storage_mode="managed" if is_inside_store else "external_reference",
                        availability="ready",
                        metadata_json=json.dumps({"title": item_info.get("title") or resolved.name}),
                    )
                    db.add(target_obj)
                    db.flush()
                    item_by_norm[norm_res] = target_obj
                    stems_meta: list[dict[str, Any]] = []
                    try:
                        for child_entry in sorted(os.scandir(resolved), key=lambda e: e.name.casefold()):
                            if not child_entry.is_file(follow_symlinks=False):
                                continue
                            if child_entry.name.startswith((".", "._", "~$")):
                                continue
                            ext = os.path.splitext(child_entry.name)[1].lower()
                            if ext not in collection_importer.AUDIO_EXTENSIONS:
                                continue
                            child_p = Path(child_entry.path).resolve()
                            create_leaf_fast(
                                child_p,
                                parent_id=target_obj.id,
                                storage_mode="managed" if is_inside_store else "external_reference",
                                item_type="sample",
                                size_bytes=child_entry.stat(follow_symlinks=False).st_size,
                            )
                            dur_s = 0.0
                            sr = 44100
                            ch = 2
                            fr = 0
                            try:
                                info = sf.info(str(child_p))
                                dur_s = float(info.duration or 0.0)
                                sr = int(info.samplerate or 44100)
                                ch = int(info.channels or 2)
                                fr = int(info.frames or 0)
                            except Exception:
                                pass
                            stems_meta.append({
                                "filename": child_p.name,
                                "relative_path": child_p.name,
                                "absolute_path": str(child_p),
                                "duration_seconds": dur_s,
                                "sample_rate": sr,
                                "channels": ch,
                                "frames": fr,
                            })
                    except OSError:
                        pass
                    if stems_meta:
                        target_obj.stems_json = json.dumps(stems_meta)
                        target_obj.content_count = len(stems_meta)
            else:
                storage_mode = "managed" if is_inside_store else "external_reference"
                parent_id = resolve_parent_for_path(
                    resolved,
                    proj,
                    is_inside_project=is_inside_project,
                    is_inside_store=is_inside_store,
                )
                target_obj = create_leaf_fast(
                    resolved,
                    parent_id=parent_id,
                    storage_mode=storage_mode,
                    item_type=ref_type,
                    file_hash=item_info.get("file_hash"),
                    size_bytes=item_info.get("size_bytes"),
                    mime_type=item_info.get("mime_type"),
                    title=item_info.get("title"),
                )

            if target_obj.id not in linked_target_ids:
                raw_attrs = {
                    **dict(ref_entry.get("attributes") or {}),
                    "tags": list(ref_entry.get("tags") or []),
                }
                canonical_kind, visible, ref_attrs = link_kinds.normalize_kind_and_defaults(
                    ref_entry.get("relation_kind") or link_kinds.KIND_USE,
                    visible_in_folder=ref_entry.get("visible_in_folder"),
                    attributes=raw_attrs,
                    default_kind=link_kinds.KIND_USE,
                )
                ref_key = (int(proj.id), int(proj.id), int(target_obj.id), canonical_kind)
                if ref_key not in seen_proj_ref_keys and int(target_obj.id) != int(proj.id):
                    seen_proj_ref_keys.add(ref_key)
                    ref_row = models.ItemReference(
                        context_id=proj.id,
                        from_item_id=proj.id,
                        to_item_id=target_obj.id,
                        relation_kind=canonical_kind,
                        visible_in_folder=visible,
                        stage_name=ref_entry.get("stage_name"),
                        revision_label=ref_entry.get("revision_label"),
                        is_master=bool(ref_entry.get("is_master", False)),
                        metadata_json=json.dumps(ref_attrs),
                    )
                    db.add(ref_row)
                    refs_created += 1
                linked_target_ids.add(target_obj.id)

        # Also inspect SIN graph sample nodes so any unreferenced sample filepath is registered
        graph = (doc.get("session") or {}).get("data", {}).get("graph") or doc.get("graph") or {}
        for node in graph.get("nodes") or []:
            if not isinstance(node, dict) or node.get("type") != "sample":
                continue
            props = node.get("properties") or {}
            raw_fp = props.get("filepath")
            if not raw_fp or not isinstance(raw_fp, str):
                continue
            resolved = portable_paths.resolve_portable_path(
                raw_fp,
                project_root=proj_dir,
                vault_store=store,
                volume_label_hint=vol_label,
            )
            if resolved is None:
                continue
            norm_res = os.path.normcase(str(resolved))
            if norm_res not in item_by_norm:
                is_inside_project = False
                try:
                    resolved.relative_to(proj_dir)
                    is_inside_project = True
                except ValueError:
                    pass
                is_inside_store = False
                try:
                    resolved.relative_to(store)
                    is_inside_store = True
                except ValueError:
                    pass
                parent_id = resolve_parent_for_path(
                    resolved,
                    proj,
                    is_inside_project=is_inside_project,
                    is_inside_store=is_inside_store,
                )
                obj = create_leaf_fast(
                    resolved,
                    parent_id=parent_id,
                    storage_mode="managed" if is_inside_store else "external_reference",
                    item_type="sample",
                    title=props.get("node_name") or resolved.name,
                )
                if obj.id not in linked_target_ids:
                    ref_key = (int(proj.id), int(proj.id), int(obj.id), link_kinds.KIND_USE)
                    if ref_key not in seen_proj_ref_keys and int(obj.id) != int(proj.id):
                        seen_proj_ref_keys.add(ref_key)
                        db.add(models.ItemReference(
                            context_id=proj.id,
                            from_item_id=proj.id,
                            to_item_id=obj.id,
                            relation_kind=link_kinds.KIND_USE,
                        ))
                        refs_created += 1
                    linked_target_ids.add(obj.id)

    # Register any loose media files inside <vault_store> outside project directories
    stack = [store]
    while stack:
        curr = stack.pop()
        if os.path.normcase(str(curr.resolve())) in project_roots_norm:
            continue
        try:
            with os.scandir(curr) as it:
                for entry in it:
                    if _should_skip_name(entry.name):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in reconciler.IGNORE_EXTENSIONS or entry.name.lower() in reconciler.IGNORE_FILENAMES:
                            continue
                        fp = Path(entry.path).resolve()
                        if os.path.normcase(str(fp)) in item_by_norm:
                            continue
                        parent_folder = ensure_folder_chain(fp.parent) if fp.parent != store else None
                        create_leaf_fast(
                            fp,
                            parent_id=parent_folder.id if parent_folder else None,
                            storage_mode="managed",
                            size_bytes=entry.stat(follow_symlinks=False).st_size,
                        )
        except OSError:
            continue

    from . import mirrors as mirrors_service

    mirrors_service._refresh_folder_counts(db, vault.id)
    db.commit()
    export_portable_vault_manifest(db, vault.id, bump_rev=True)
    return {
        "bootstrapped": True,
        "projects": projects_created,
        "items": len(item_by_norm),
        "references": refs_created,
    }


def _try_relocate_unmarked_portable_vault(db: Session, vault: models.Vault) -> bool:
    """Locate a non-portable custom vault if its volume moved and now carries ``.gaia/vault.json``."""
    if not vault.custom_path:
        return False
    old_store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    )
    if old_store.is_dir():
        return False

    kind, scope, rel = portable_paths.parse_portable_uri(vault.custom_path)
    volumes = portable_paths.list_mounted_volumes()
    # Prioritize matching volume label if the legacy path carried one (e.g. /Volumes/<Label>/...).
    ordered_vols = sorted(
        volumes,
        key=lambda v: 0 if (kind == "legacy_mac_volume" and v["label"].casefold() == scope.casefold()) else 1,
    )
    existing_stores = {
        os.path.normcase(
            str(
                _vault_store_from_fields(
                    other.storage_key,
                    other.custom_path,
                    getattr(other, "custom_layout", "root"),
                ).resolve()
            )
        )
        for other in db.query(models.Vault).filter(models.Vault.id != vault.id).all()
    }

    for vol in ordered_vols:
        mount = Path(vol["mount"])
        candidates: list[Path] = []
        if rel:
            rel_parts = [p for p in rel.split("/") if p]
            if getattr(vault, "custom_layout", "root") == "vault":
                candidates.append(mount / Path(*rel_parts))
            else:
                candidates.append(mount / Path(*rel_parts) / vault.storage_key)
        candidates.append(mount / vault.storage_key)

        for cand in candidates:
            try:
                cand_resolved = cand.resolve()
            except OSError:
                continue
            if not cand_resolved.is_dir():
                continue
            if os.path.normcase(str(cand_resolved)) in existing_stores:
                continue
            doc = read_vault_manifest(cand_resolved)
            if not doc:
                continue
            if doc.get("storage_key") and doc.get("storage_key") != vault.storage_key:
                continue
            if vault.vault_uid and doc.get("vault_uid") and doc.get("vault_uid") != vault.vault_uid:
                continue

            _rewrite_vault_store_paths(db, vault, old_store, cand_resolved)
            vault.custom_path = str(cand_resolved.parent)
            vault.custom_layout = "root"
            vault.storage_key = cand_resolved.name
            _lbl, _m, rel_posix = portable_paths.get_volume_for_path(cand_resolved)
            vault.volume_label = _lbl or vol["label"]
            vault.volume_rel_path = rel_posix or cand_resolved.name
            db.commit()
            return True
    return False


def reconcile_portable_vault(
    db: Session,
    vault: models.Vault,
    *,
    refresh_volumes: bool = True,
    force_manifest_sync: bool = False,
) -> dict[str, Any]:
    """Auto-recognize ``.gaia/vault.json``, relocate mounted drives, and pull newer portable revisions."""
    if refresh_volumes:
        portable_paths.invalidate_volume_cache()

    if not getattr(vault, "is_portable", False):
        store = _vault_store_from_fields(
            vault.storage_key,
            vault.custom_path,
            getattr(vault, "custom_layout", "root"),
        ).resolve()
        relocated = False
        if not store.is_dir() and vault.custom_path:
            relocated = _try_relocate_unmarked_portable_vault(db, vault)
            if relocated:
                store = _vault_store_from_fields(
                    vault.storage_key,
                    vault.custom_path,
                    getattr(vault, "custom_layout", "root"),
                ).resolve()
        if store.is_dir():
            doc = read_vault_manifest(store)
            if doc:
                vault.is_portable = True
                sync_from_portable_manifest(db, vault, reset_local=True)
                return {
                    "is_portable": True,
                    "online": True,
                    "adopted": True,
                    "relocated": relocated,
                    "synced": True,
                }
        return {
            "is_portable": False,
            "online": store.is_dir() if vault.custom_path else True,
            "adopted": False,
            "relocated": False,
            "synced": False,
        }

    relocated = False
    if not is_vault_online(vault):
        relocated = try_auto_relocate_vault(db, vault)
    if not is_vault_online(vault):
        return {
            "is_portable": True,
            "online": False,
            "adopted": False,
            "relocated": relocated,
            "synced": False,
        }

    store = _vault_store_from_fields(
        vault.storage_key,
        vault.custom_path,
        getattr(vault, "custom_layout", "root"),
    ).resolve()
    doc = read_vault_manifest(store)
    if doc:
        disk_rev = int(doc.get("rev") or 0)
        uid_changed = bool(doc.get("vault_uid") and vault.vault_uid and doc.get("vault_uid") != vault.vault_uid)
        if force_manifest_sync or disk_rev > int(vault.portable_rev or 0) or uid_changed:
            sync_from_portable_manifest(db, vault, reset_local=True)
            return {
                "is_portable": True,
                "online": True,
                "adopted": False,
                "relocated": relocated,
                "synced": True,
            }

    return {
        "is_portable": True,
        "online": True,
        "adopted": False,
        "relocated": relocated,
        "synced": False,
    }


def _read_manifest_header_cached(store: Path) -> dict[str, Any] | None:
    """Fast header-only manifest check keyed by (path, mtime_ns, size)."""
    manifest = vault_manifest_path(store)
    try:
        st = manifest.stat()
    except OSError:
        return None
    if not manifest.is_file():
        return None
    key = os.path.normcase(str(manifest))
    cached = _MANIFEST_HEADER_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    data = read_vault_manifest(store)
    if not data:
        return None
    header = {
        "format": data.get("format"),
        "vault_uid": data.get("vault_uid"),
        "name": data.get("name"),
        "description": data.get("description"),
        "storage_key": data.get("storage_key"),
        "preview": data.get("preview"),
        "rev": int(data.get("rev") or 0),
    }
    _MANIFEST_HEADER_CACHE[key] = (st.st_mtime_ns, st.st_size, header)
    return header


def _scan_mounted_portable_vaults() -> list[tuple[Path, str, str, dict[str, Any]]]:
    """Scan mounted volumes (root and 1-level subfolders) for ``.gaia/vault.json``."""
    found: list[tuple[Path, str, str, dict[str, Any]]] = []
    seen_stores: set[str] = set()
    for vol in portable_paths.list_mounted_volumes():
        label = (vol.get("label") or "").strip() or "External Drive"
        mount = Path(vol["mount"])
        try:
            mount_res = mount.resolve()
        except OSError:
            continue
        if not mount_res.is_dir() or mount_res == Path("/"):
            continue

        # Check root of volume (<mount>/.gaia/vault.json)
        root_header = _read_manifest_header_cached(mount_res)
        if root_header:
            k = os.path.normcase(str(mount_res))
            if k not in seen_stores:
                seen_stores.add(k)
                found.append((mount_res, "vault", label, root_header))

        # Check immediate subfolders (<mount>/<folder>/.gaia/vault.json)
        try:
            with os.scandir(mount_res) as it:
                for entry in it:
                    name = entry.name
                    if not name or name.startswith((".", "$")) or name in _SKIP_MOUNT_SCAN_DIRS:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        sub_res = Path(entry.path).resolve()
                    except OSError:
                        continue
                    sub_header = _read_manifest_header_cached(sub_res)
                    if sub_header:
                        k = os.path.normcase(str(sub_res))
                        if k not in seen_stores:
                            seen_stores.add(k)
                            found.append((sub_res, "root", label, sub_header))
        except OSError:
            continue
    return found


def discover_ssd_portable_vaults(
    db: Session,
    *,
    refresh_volumes: bool = False,
) -> dict[str, Any]:
    """Discover connected SSD portable vaults, sync revisions, and prune disconnected transient ones."""
    with _DISCOVERY_LOCK:
        if refresh_volumes:
            portable_paths.invalidate_volume_cache()

        stats: dict[str, Any] = {
            "relocated": 0,
            "synced": 0,
            "adopted": 0,
            "discovered": 0,
            "pruned": 0,
            "synced_vault_ids": set(),
        }
        all_vaults = db.query(models.Vault).order_by(models.Vault.id.asc()).all()
        total_vaults = len(all_vaults)

        for vault in all_vaults:
            p_res = reconcile_portable_vault(db, vault, refresh_volumes=False)
            if p_res["relocated"]:
                stats["relocated"] += 1
            if p_res["adopted"]:
                stats["adopted"] += 1
            elif p_res["synced"]:
                stats["synced"] += 1
            if p_res["synced"]:
                stats["synced_vault_ids"].add(vault.id)

            # Prune non-permanent (transient) portable vaults once their SSD is disconnected.
            if (
                p_res["is_portable"]
                and not p_res["online"]
                and not bool(getattr(vault, "is_permanent", True))
                and total_vaults > 1
            ):
                _clear_vault_local_rows(db, vault.id)
                db.delete(vault)
                db.commit()
                total_vaults -= 1
                stats["pruned"] += 1

        remaining_vaults = db.query(models.Vault).order_by(models.Vault.id.asc()).all()
        by_uid = {v.vault_uid: v for v in remaining_vaults if getattr(v, "vault_uid", None)}
        by_store = {
            os.path.normcase(
                str(
                    _vault_store_from_fields(
                        v.storage_key,
                        v.custom_path,
                        getattr(v, "custom_layout", "root"),
                    ).resolve()
                )
            ): v
            for v in remaining_vaults
        }
        used_names = {v.name for v in remaining_vaults}
        used_keys = {v.storage_key for v in remaining_vaults}

        for cand_store, cand_layout, vol_label, header in _scan_mounted_portable_vaults():
            cand_uid = header.get("vault_uid")
            cand_key_norm = os.path.normcase(str(cand_store))
            if (cand_uid and cand_uid in by_uid) or (cand_key_norm in by_store):
                continue

            base_name = (header.get("name") or "").strip() or cand_store.name
            resolved_name = base_name
            if resolved_name in used_names:
                resolved_name = f"{base_name} ({vol_label})"
                idx = 2
                while resolved_name in used_names:
                    resolved_name = f"{base_name} ({vol_label} {idx})"
                    idx += 1

            raw_key = cand_store.name if cand_layout == "root" else ((header.get("storage_key") or "").strip() or cand_store.name)
            if cand_layout == "root" and raw_key not in used_keys:
                storage_key = raw_key
                custom_path = str(cand_store.parent.resolve())
                custom_layout = "root"
            else:
                uid_suffix = (cand_uid or uuid.uuid4().hex)[:8]
                storage_key = f"{raw_key}-{uid_suffix}"
                idx = 2
                while storage_key in used_keys:
                    storage_key = f"{raw_key}-{uid_suffix}-{idx}"
                    idx += 1
                custom_path = str(cand_store.resolve())
                custom_layout = "vault"

            preview = (header.get("preview") or "quick").strip().lower()
            if preview not in {"quick", "lazy", "hidden"}:
                preview = "quick"
            _lbl, _m, rel_posix = portable_paths.get_volume_for_path(cand_store)
            new_vault = models.Vault(
                name=resolved_name,
                description=header.get("description"),
                storage_key=storage_key,
                custom_path=custom_path,
                custom_layout=custom_layout,
                preview=preview,
                is_portable=True,
                is_permanent=False,
                vault_uid=cand_uid or str(uuid.uuid4()),
                volume_label=_lbl or vol_label,
                volume_rel_path=rel_posix or cand_store.name,
                portable_rev=0,
            )
            db.add(new_vault)
            db.commit()
            db.refresh(new_vault)
            sync_from_portable_manifest(db, new_vault, reset_local=True)

            used_names.add(new_vault.name)
            used_keys.add(new_vault.storage_key)
            if new_vault.vault_uid:
                by_uid[new_vault.vault_uid] = new_vault
            by_store[cand_key_norm] = new_vault
            stats["discovered"] += 1
            stats["synced_vault_ids"].add(new_vault.id)

        return stats


def set_portable_vault_permanent(
    db: Session,
    vault_id: int,
    *,
    permanent: bool,
) -> dict[str, Any]:
    """Save a connected portable vault as a permanent metadata image cache, or revert to SSD-only."""
    from . import vaults as vaults_service

    portable_paths.invalidate_volume_cache()
    vault = db.query(models.Vault).filter(models.Vault.id == vault_id).first()
    if not vault:
        raise ValueError("Vault not found")

    p_res = reconcile_portable_vault(db, vault, refresh_volumes=False)
    if not p_res["is_portable"]:
        raise ValueError("Only portable vaults can toggle permanent image caching")

    if permanent:
        vault.is_permanent = True
        db.commit()
        db.refresh(vault)
        return {
            "vault_id": vault.id,
            "is_permanent": True,
            "removed": False,
            "vault": vaults_service._populate(vault),
        }

    # Unpin permanent cache: if offline, delete the cached DB rows; if online, keep while SSD is connected.
    if not p_res["online"]:
        if db.query(models.Vault).count() <= 1:
            raise ValueError("The last vault cannot be removed")
        _clear_vault_local_rows(db, vault.id)
        db.delete(vault)
        db.commit()
        return {
            "vault_id": vault_id,
            "is_permanent": False,
            "removed": True,
            "vault": None,
        }

    vault.is_permanent = False
    db.commit()
    db.refresh(vault)
    return {
        "vault_id": vault.id,
        "is_permanent": False,
        "removed": False,
        "vault": vaults_service._populate(vault),
    }


def startup_sync_portable_vaults(db: Session) -> dict[str, int]:
    """Reconcile portable vaults, auto-discover connected SSD vaults, and prune offline transient ones."""
    res = discover_ssd_portable_vaults(db, refresh_volumes=True)
    return {
        "relocated": int(res["relocated"]),
        "synced": int(res["synced"]),
        "adopted": int(res["adopted"]),
        "discovered": int(res["discovered"]),
        "pruned": int(res["pruned"]),
    }
