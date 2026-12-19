"""Project workspaces, generic links, and project-owned files."""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import uuid

from sqlalchemy.orm import Session

from . import (
    collection_importer,
    crud,
    disk_guard,
    integrity,
    link_kinds,
    midi_parser,
    models,
    reference_service,
    schemas,
    text_analyzer,
    type_registry,
    vaults,
)


PROJECT_FILES_DIRECTORY = "files"
PROJECT_DERIVED_DIRECTORY = "derived"


def project_root_path(project: models.ProjectItem) -> Path:
    return Path(project.absolute_path).resolve()


def project_document_path(project: models.ProjectItem) -> Path:
    return project_root_path(project) / "project.json"


def project_files_dir(project: models.ProjectItem) -> Path:
    return project_root_path(project) / PROJECT_FILES_DIRECTORY


def project_derived_dir(project: models.ProjectItem) -> Path:
    return project_files_dir(project) / PROJECT_DERIVED_DIRECTORY


def _safe_name(value: str, *, field_name: str = "Name") -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (value or "").strip()).strip(". ")
    name = re.sub(r"\s+", " ", name)
    if not name:
        raise ValueError(f"{field_name} cannot be empty")
    if len(name) > 100:
        raise ValueError(f"{field_name} must be 100 characters or fewer")
    return name


def project_stage_directory(project: models.ProjectItem, stage_name: str) -> Path:
    """Return the canonical directory for project-owned generated files."""
    stage = _safe_name(stage_name, field_name="Stage name")
    if stage == "derived":
        return project_derived_dir(project)
    return project_files_dir(project) / stage


def _project_schema(project_type: str):
    if project_type == "project":
        return schemas.ProjectItemCreate
    raise ValueError(f"Unsupported project type: {project_type}")


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _unique_destination(folder: Path, filename: str) -> Path:
    candidate = folder / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem or "asset"
    suffix = Path(filename).suffix
    counter = 2
    while True:
        candidate = folder / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _remove_empty_loose_parents(start: Path, files_root: Path) -> None:
    """Prune legacy per-import folders while preserving the vault's loose-file root."""
    current = start.resolve()
    boundary = files_root.resolve()
    try:
        current.relative_to(boundary)
    except ValueError:
        return
    while current != boundary:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _find_owning_project(db: Session, item: models.Item | None) -> models.ProjectItem | None:
    curr = item
    while curr:
        if isinstance(curr, models.ProjectItem) or getattr(curr, "type", None) == "project":
            return curr
        pid = getattr(curr, "parent_id", None)
        curr = db.query(models.FolderItem).filter(models.FolderItem.id == pid).first() if pid is not None else None
    return None


def _folder_label(folder: models.Item, context_project: models.ProjectItem | None) -> str | None:
    if context_project:
        if folder.id == context_project.id:
            return None
        try:
            rel = Path(folder.absolute_path).relative_to(Path(context_project.absolute_path)).as_posix()
            if rel and rel != ".":
                return rel
            return None
        except ValueError:
            pass
    if isinstance(folder, models.ProjectItem) or getattr(folder, "type", None) == "project":
        return None
    title = getattr(folder, "title", None) or Path(folder.absolute_path).name
    return title if title and title != "." else None


def _count_folder_contents(db: Session, folder_id: int, context_project_id: int | None, folder_label: str | None) -> int:
    ref_count = 0
    if context_project_id:
        refs = db.query(models.ItemReference).filter(models.ItemReference.context_id == context_project_id).all()
        if folder_label:
            ref_count = sum(1 for r in refs if (r.attributes or {}).get("folder") == folder_label)
        elif folder_id == context_project_id:
            ref_count = len(refs)
    else:
        ref_count = (
            db.query(models.ItemReference.id)
            .filter(
                models.ItemReference.context_id == folder_id,
                *link_kinds.visible_membership_orm_clauses(models.ItemReference),
            )
            .count()
        )
    return db.query(models.Item).filter(models.Item.parent_id == folder_id).count() + ref_count


def file_schema_for_path(path: Path, vault_id: int, parent_id: int | None = None):
    """Register files as generic media until a user classifies them otherwise."""
    extension = path.suffix.lower()
    mime_type = mimetypes.guess_type(str(path))[0]
    size_bytes = path.stat().st_size
    file_hash = integrity.calculate_file_hash(str(path))
    duration = None
    video_meta = None
    if extension in collection_importer.VIDEO_EXTENSIONS:
        video_meta = collection_importer._video_metadata(path)
        duration = video_meta.get("duration_seconds")
    elif extension in collection_importer.AUDIO_EXTENSIONS:
        duration = collection_importer._audio_metadata(path).get("duration_seconds")
    analysis = text_analyzer.analyze_path(str(path), duration_seconds=duration)
    analysis_attr = {
        "is_loop": bool(analysis.get("is_loop")),
        "bpm": analysis.get("bpm"),
        "key": analysis.get("key"),
    }
    if duration is not None:
        analysis_attr["duration_seconds"] = duration
    attrs: dict[str, object] = {"analysis": analysis_attr}
    if video_meta:
        attrs["video_metadata"] = video_meta
    common = {
        "absolute_path": str(path.resolve()),
        "vault_id": vault_id,
        "parent_id": parent_id,
        "file_hash": file_hash,
        "size_bytes": size_bytes,
        "mime_type": mime_type,
        "attributes": attrs,
    }
    if extension in collection_importer.MIDI_EXTENSIONS:
        try:
            midi_values = midi_parser.parse_midi_file(str(path))
        except Exception:
            midi_values = {}
        return schemas.MidiItemCreate(
            **common,
            bpm=midi_values.get("bpm") or analysis.get("bpm"),
            key=midi_values.get("key") or analysis.get("key"),
        ), analysis.get("tags", [])
    if extension in collection_importer.VIDEO_EXTENSIONS:
        return schemas.VideoItemCreate(**common), analysis.get("tags", [])
    if extension in collection_importer.AUDIO_EXTENSIONS:
        return schemas.AudioItemCreate(**common), analysis.get("tags", [])
    return schemas.ItemCreate(**common, type="item"), analysis.get("tags", [])


def _clone_item_file(
    db: Session,
    source: models.Item,
    source_path: Path,
    destination: Path,
    target_vault_id: int,
    target_parent_id: int | None,
) -> models.Item:
    """Copy a file and preserve its GAIA metadata and database row."""
    disk_guard.assert_disk_write_allowed(db, destination, reason="place_items_copy")
    shutil.copy2(source_path, destination)
    item_schema, _ = file_schema_for_path(destination, target_vault_id, target_parent_id)
    common = item_schema.model_dump() if hasattr(item_schema, "model_dump") else item_schema.dict()
    common["attributes"] = dict(source.attributes)
    common["type"] = source.type
    common["file_hash"] = source.file_hash
    common["size_bytes"] = source.size_bytes
    common["mime_type"] = source.mime_type
    if source.type == "sample":
        item_schema = schemas.SampleItemCreate(
            **common,
            key=getattr(source, "key", None),
            bpm=getattr(source, "bpm", None),
            is_loop=bool(getattr(source, "is_loop", False)),
        )
    elif source.type == "track":
        item_schema = schemas.TrackItemCreate(**common)
    elif source.type == "video":
        item_schema = schemas.VideoItemCreate(**common)
    elif source.type == "audio":
        item_schema = schemas.AudioItemCreate(**common)
    elif source.type == "midi":
        item_schema = schemas.MidiItemCreate(
            **common,
            key=getattr(source, "key", None),
            bpm=getattr(source, "bpm", None),
        )
    else:
        item_schema = schemas.ItemCreate(**common)
    cloned = crud.create_item(db, item_schema, commit=False)
    source_tags = [tag.name for tag in source.tags]
    if source_tags:
        crud.set_item_tags(db, cloned.id, source_tags, commit=False)
    return cloned


def _resolve_project_parent_dir(
    db: Session,
    vault,
    parent_id: int | None,
) -> tuple[models.FolderItem | None, Path]:
    """Resolve and validate the parent directory for a project (vault root or standard managed folder)."""
    vault_root = vaults.vault_store(vault).resolve()
    vault_root.mkdir(parents=True, exist_ok=True)
    if parent_id is None:
        return None, vault_root
    parent_folder = db.query(models.FolderItem).filter(models.FolderItem.id == parent_id).first()
    if not parent_folder:
        raise ValueError("Parent folder not found")
    if parent_folder.vault_id != vault.id:
        raise ValueError("Parent folder must belong to the same vault")
    if (
        isinstance(parent_folder, (models.ProjectItem, models.MultitrackItem, models.ZoomH4Item))
        or parent_folder.type in {"project", "multitrack", "zoom_h4"}
        or _find_owning_project(db, parent_folder) is not None
        or (parent_folder.attributes or {}).get("profile_id") == "sample_pack"
    ):
        raise ValueError("Projects can only be placed at the vault root or inside standard folders")
    if getattr(parent_folder, "storage_mode", "managed") != "managed":
        raise ValueError("Projects cannot be placed inside an external reference folder")
    parent_dir = Path(parent_folder.absolute_path).resolve()
    if not _is_within(vault_root, parent_dir) or not parent_dir.is_dir():
        raise ValueError("Parent folder is missing from its owning vault")
    return parent_folder, parent_dir


def _prepare_project(
    db: Session,
    name: str,
    project_type: str,
    vault,
    parent_id: int | None = None,
    project_kind: str | None = None,
    editor_engine: str | None = None,
) -> tuple[models.ProjectItem, Path]:
    if not type_registry.is_project_type(project_type):
        raise ValueError(f"Unsupported project type: {project_type}")
    from .editor import registry as editor_registry

    resolved_kind, resolved_engine = editor_registry.resolve_project_engine(
        project_kind,
        editor_engine,
    )
    title = _safe_name(name, field_name="Project name")
    parent_folder, parent_dir = _resolve_project_parent_dir(db, vault, parent_id)
    destination = parent_dir / title
    disk_guard.assert_disk_write_allowed(db, destination, reason="create_project")
    if destination.exists():
        raise ValueError(f"A managed project folder named '{title}' already exists")
    files_root = destination / PROJECT_FILES_DIRECTORY
    files_root.mkdir(parents=True, exist_ok=True)
    (files_root / PROJECT_DERIVED_DIRECTORY).mkdir(parents=True, exist_ok=True)
    for stage_name in ("edit", "source"):
        (files_root / stage_name).mkdir(parents=True, exist_ok=True)
    project_json = destination / "project.json"
    if not project_json.exists():
        project_json.write_text("{}\n", encoding="utf-8")
    schema = _project_schema(project_type)(
        absolute_path=str(destination),
        vault_id=vault.id,
        parent_id=parent_folder.id if parent_folder is not None else None,
        title=title,
        source_kind="managed",
        source_path=str(destination),
        project_kind=resolved_kind,
        editor_engine=resolved_engine,
        contents=[],
        warnings=[],
    )
    try:
        project = crud.create_item(db, schema, commit=False)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    if parent_folder is not None:
        parent_folder.content_count = _count_folder_contents(db, parent_folder.id, None, None)
    return project, destination


def _run_transaction(
    db: Session,
    operation,
    created_paths: list[Path] | None = None,
    rollback_operation=None,
):
    created = created_paths if created_paths is not None else []
    try:
        result = operation()
        db.commit()
        return result
    except Exception:
        db.rollback()
        if rollback_operation is not None:
            try:
                rollback_operation()
            except OSError:
                pass
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        raise


def create_project(
    db: Session,
    name: str,
    project_type: str,
    vault_id: int | None,
    parent_id: int | None = None,
    project_kind: str | None = None,
    editor_engine: str | None = None,
):
    vault = vaults.ensure_default_vault(db) if vault_id is None else vaults.get_vault(db, vault_id)
    if not vault:
        raise ValueError("Vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)
    created_paths: list[Path] = []

    def operation():
        project, path = _prepare_project(
            db,
            name,
            project_type,
            vault,
            parent_id=parent_id,
            project_kind=project_kind or "audio",
            editor_engine=editor_engine,
        )
        created_paths.append(path)
        db.flush()
        return project.id

    project_id = _run_transaction(db, operation, created_paths)
    project = crud.get_item(db, project_id)
    vaults.log_import(db, vault.id, project.absolute_path, "created", "project_created", project.id)
    sync_project_manifest(db, project.id)
    from .editor import session_service as editor_session_service

    editor_session_service.initialize_project_session_on_create(db, project)
    return crud.get_item(db, project.id)


def rename_project(db: Session, project_id: int, name: str):
    """Rename a managed project and its folder as one recoverable operation."""
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ValueError("Project not found")
    vault = vaults.get_vault(db, project.vault_id)
    if not vault:
        raise ValueError("Vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)

    title = _safe_name(name, field_name="Project name")
    source = Path(project.absolute_path).resolve()
    vault_root = vaults.vault_store(vault).resolve()
    if project.parent_id is not None:
        parent_folder = db.query(models.FolderItem).filter(models.FolderItem.id == project.parent_id).first()
        if not parent_folder:
            raise ValueError("Parent folder not found")
        expected_parent_dir = Path(parent_folder.absolute_path).resolve()
    else:
        expected_parent_dir = vault_root
    if not _is_within(vault_root, source) or source.parent != expected_parent_dir or not source.is_dir():
        raise ValueError("Project folder is missing from its owning vault")
    destination = (expected_parent_dir / title).resolve()
    if str(source) == str(destination):
        project.title = title
        db.commit()
        db.refresh(project)
        sync_project_manifest(db, project.id)
        return crud.get_item(db, project.id)
    if os.path.normcase(str(source)) != os.path.normcase(str(destination)) and destination.exists():
        raise ValueError(f"A managed project folder named '{title}' already exists")

    temporary = None
    try:
        if os.path.normcase(str(source)) == os.path.normcase(str(destination)):
            temporary = expected_parent_dir / f".gaia-rename-{project.id}-{uuid.uuid4().hex}"
            source.replace(temporary)
            temporary.replace(destination)
            temporary = None
        else:
            source.replace(destination)
        project.title = title
        db.flush()
        vaults.rewrite_managed_paths(
            db.connection(),
            [{"source": str(source), "target": str(destination)}],
        )
        db.commit()
    except Exception:
        db.rollback()
        if temporary and temporary.exists() and not source.exists():
            temporary.replace(source)
        elif destination.exists() and not source.exists():
            destination.replace(source)
        raise

    sync_project_manifest(db, project.id)
    return crud.get_item(db, project.id)


def rename_folder(
    db: Session,
    folder_id: int,
    name: str,
    *,
    title_only: bool = False,
):
    """Rename a managed FolderItem on disk (updating descendant paths), or title-only."""
    folder = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
    if not folder:
        raise ValueError("Folder not found")
    if isinstance(folder, models.ProjectItem):
        return rename_project(db, folder_id, name)

    vault = vaults.get_vault(db, folder.vault_id)
    if not vault:
        raise ValueError("Vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)

    title = _safe_name(name, field_name="Folder name")
    source = Path(folder.absolute_path).resolve()
    vault_root = vaults.vault_store(vault).resolve()
    is_managed_local = (
        getattr(folder, "storage_mode", "managed") == "managed"
        and _is_within(vault_root, source)
        and source != vault_root
    )

    if not is_managed_local:
        if not title_only:
            raise ValueError(
                "External reference folders cannot be renamed on disk; pass title_only=true to rename display title only"
            )
        folder.title = title
        db.commit()
        db.refresh(folder)
        portable_vaults.sync_after_mutation(db, vault.id)
        return crud.get_item(db, folder.id)

    if title_only:
        folder.title = title
        db.commit()
        db.refresh(folder)
        portable_vaults.sync_after_mutation(db, vault.id)
        return crud.get_item(db, folder.id)

    if not source.is_dir():
        raise ValueError("Managed folder is missing from disk")
    destination = (source.parent / title).resolve()
    if str(source) == str(destination):
        folder.title = title
        db.commit()
        db.refresh(folder)
        portable_vaults.sync_after_mutation(db, vault.id)
        return crud.get_item(db, folder.id)
    if os.path.normcase(str(source)) != os.path.normcase(str(destination)) and destination.exists():
        raise ValueError(f"A folder named '{title}' already exists in this directory")

    temporary = None
    try:
        if os.path.normcase(str(source)) == os.path.normcase(str(destination)):
            temporary = source.parent / f".gaia-rename-{folder.id}-{uuid.uuid4().hex}"
            source.replace(temporary)
            temporary.replace(destination)
            temporary = None
        else:
            source.replace(destination)
        folder.title = title
        if folder.source_path and os.path.normcase(str(Path(folder.source_path).resolve())) == os.path.normcase(str(source)):
            folder.source_path = str(destination)
        db.flush()
        vaults.rewrite_managed_paths(
            db.connection(),
            [{"source": str(source), "target": str(destination)}],
            preserve_source_paths=True,
        )
        db.commit()
    except Exception:
        db.rollback()
        if temporary and temporary.exists() and not source.exists():
            temporary.replace(source)
        elif destination.exists() and not source.exists():
            destination.replace(source)
        raise

    context_project = _find_owning_project(db, folder)
    if context_project:
        sync_project_manifest(db, context_project.id)
    else:
        portable_vaults.sync_after_mutation(db, vault.id)
    return crud.get_item(db, folder.id)


def sync_project_manifest(db: Session, project_id: int, *, commit: bool = True):
    """Refresh the one JSON project manifest from canonical graph rows."""
    from . import portable_vaults, project_manifest

    res = project_manifest.sync_project_manifest(db, project_id, commit=commit)
    if commit:
        proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
        if proj:
            portable_vaults.sync_after_mutation(db, proj.vault_id)
    return res


def add_items(db: Session, project_id: int, item_ids: list[int]):
    """Link existing library items without moving the underlying assets."""
    from . import portable_vaults

    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ValueError("Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    unique_ids = list(dict.fromkeys(item_ids))
    if not unique_ids:
        raise ValueError("Select at least one item")
    items = db.query(models.Item).filter(models.Item.id.in_(unique_ids)).all()
    if len(items) != len(unique_ids):
        raise ValueError("One or more items no longer exist")

    existing_links = {
        row.to_item_id
        for row in db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == project_id,
            models.ItemReference.from_item_id == project_id,
        )
        .all()
    }

    def operation():
        for item in items:
            if item.id in existing_links:
                continue
            reference_service.create_reference(
                db,
                schemas.ProjectReferenceCreate(
                    from_item_id=project.id,
                    to_item_id=item.id,
                    relation_kind=link_kinds.KIND_USE,
                ),
                context_id=project.id,
                commit=False,
            )
            existing_links.add(item.id)
        return project.id

    _run_transaction(db, operation)
    sync_project_manifest(db, project.id)
    return crud.get_item(db, project.id)


def _project_link_exists(db: Session, context_id: int, item_id: int) -> bool:
    return (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == context_id,
            models.ItemReference.from_item_id == context_id,
            models.ItemReference.to_item_id == item_id,
        )
        .first()
        is not None
    )


def _top_level_selection(items: list[models.Item]) -> list[models.Item]:
    selected_ids = {item.id for item in items}
    result = []
    for item in items:
        parent = item.parent
        seen = set()
        while parent is not None and parent.id not in seen:
            if parent.id in selected_ids:
                break
            seen.add(parent.id)
            parent = parent.parent
        else:
            result.append(item)
    return result


def place_items(
    db: Session,
    target_id: int,
    item_ids: list[int],
    mode: str,
    folder: str | None = None,
    source_context_ids: list[int] | None = None,
) -> dict:
    """Place library items in a folder by physical move or generic link."""
    from . import portable_vaults

    target = db.query(models.FolderItem).filter(models.FolderItem.id == target_id).first()
    if not target:
        raise ValueError("Target folder not found")
    portable_vaults.ensure_vault_online(db, target.vault_id)
    if mode not in {"move", "reference", "copy"}:
        raise ValueError("Choose move, reference, or copy")

    unique_ids = list(dict.fromkeys(item_ids))
    if not unique_ids:
        raise ValueError("Choose at least one item")
    items = db.query(models.Item).filter(models.Item.id.in_(unique_ids)).all()
    if mode == "move":
        for it in items:
            portable_vaults.ensure_vault_online(db, it.vault_id)
    by_id = {item.id: item for item in items}
    if len(by_id) != len(unique_ids):
        raise ValueError("One or more items no longer exist")
    ordered_items = [by_id[item_id] for item_id in unique_ids]
    if target.id in by_id:
        raise ValueError("A folder cannot be placed inside itself")

    context_project = _find_owning_project(db, target)
    context_project_id = context_project.id if context_project else None
    effective_project_id = context_project_id or (target.id if isinstance(target, models.ProjectItem) else None)

    if folder is not None:
        folder_clean = folder.strip().strip("/")
        folder_label = folder_clean if folder_clean and folder_clean != "." else None
    else:
        folder_label = _folder_label(target, context_project)

    # Virtual folder / bin check: per AGENTS.md, folders in vaults and projects are logical bins.
    # Organizing items into/between folders never moves files on disk.
    is_virtual_folder = (
        effective_project_id is not None
        or folder_label is not None
        or getattr(target, "type", None) == "folder"
        or bool((getattr(target, "attributes", None) or {}).get("is_folder"))
        or ("is_folder" in str(getattr(target, "metadata_json", "")))
    )

    if mode == "reference":
        created_reference_ids: list[int] = []
        updated_reference_ids: list[int] = []
        updated_references_before: list[dict] = []
        reference_ids: list[int] = []
        skipped_item_ids: list[int] = []

        def link_operation():
            for item in ordered_items:
                if effective_project_id:
                    refs = db.query(models.ItemReference).filter(
                        models.ItemReference.context_id == effective_project_id,
                        models.ItemReference.to_item_id == item.id,
                    ).all()
                    if refs:
                        for ref in refs:
                            ref_attrs = dict(ref.attributes or {})
                            if folder_label:
                                ref_attrs["folder"] = folder_label
                            else:
                                ref_attrs.pop("folder", None)
                            ref.attributes = ref_attrs
                            reference_ids.append(ref.id)
                    else:
                        revision_label = None
                        stage_name = None
                        tags = []
                        if hasattr(item, "attributes") and isinstance(item.attributes, dict):
                            revision_label = item.attributes.get("cut_label") or item.attributes.get("revision_label")
                            stage_name = item.attributes.get("stage")
                        existing_ref = (
                            db.query(models.ItemReference)
                            .filter(
                                models.ItemReference.to_item_id == item.id,
                                link_kinds.blocking_kind_orm_clause(models.ItemReference),
                            )
                            .first()
                        )
                        if existing_ref:
                            if not revision_label:
                                revision_label = existing_ref.revision_label
                            if not stage_name:
                                stage_name = existing_ref.stage_name
                            tags = reference_service.relation_tags(existing_ref)

                        created_ref = reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=effective_project_id,
                                to_item_id=item.id,
                                relation_kind=link_kinds.KIND_USE,
                                stage_name=stage_name,
                                revision_label=revision_label,
                                tags=tags,
                                attributes={"folder": folder_label} if folder_label else {},
                            ),
                            context_id=effective_project_id,
                            commit=False,
                        )
                        created_reference_ids.append(created_ref.id)
                        reference_ids.append(created_ref.id)
                elif target.type == "folder":
                    # Standard virtual folder: create a visible, non-blocking folder link
                    # without touching files on disk, moving the original, or rewriting other kinds.
                    if item.parent_id == target.id:
                        skipped_item_ids.append(item.id)
                        continue
                    existing_link = (
                        db.query(models.ItemReference)
                        .filter(
                            models.ItemReference.context_id == target.id,
                            models.ItemReference.from_item_id == target.id,
                            models.ItemReference.to_item_id == item.id,
                            models.ItemReference.relation_kind == link_kinds.KIND_LINK,
                        )
                        .first()
                    )
                    if existing_link:
                        if not existing_link.visible_in_folder:
                            updated_references_before.append(
                                {
                                    "id": int(existing_link.id),
                                    "visible_in_folder": False,
                                    "attributes": dict(existing_link.attributes or {}),
                                    "revision_label": existing_link.revision_label,
                                }
                            )
                            existing_link.visible_in_folder = True
                            updated_reference_ids.append(int(existing_link.id))
                        else:
                            skipped_item_ids.append(item.id)
                        reference_ids.append(existing_link.id)
                    else:
                        created_ref = reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=target.id,
                                to_item_id=item.id,
                                relation_kind=link_kinds.KIND_LINK,
                                visible_in_folder=True,
                                attributes={},
                            ),
                            context_id=target.id,
                            commit=False,
                        )
                        created_reference_ids.append(created_ref.id)
                        reference_ids.append(created_ref.id)
                else:
                    # Non-project CollectionItem / typed container retains legacy 'use' reference
                    if not _project_link_exists(db, target.id, item.id):
                        revision_label = None
                        stage_name = None
                        tags = []
                        if hasattr(item, "attributes") and isinstance(item.attributes, dict):
                            revision_label = item.attributes.get("cut_label") or item.attributes.get("revision_label")
                            stage_name = item.attributes.get("stage")
                        existing_ref = (
                            db.query(models.ItemReference)
                            .filter(
                                models.ItemReference.to_item_id == item.id,
                                link_kinds.blocking_kind_orm_clause(models.ItemReference),
                            )
                            .first()
                        )
                        if existing_ref:
                            if not revision_label:
                                revision_label = existing_ref.revision_label
                            if not stage_name:
                                stage_name = existing_ref.stage_name
                            tags = reference_service.relation_tags(existing_ref)
                        created_ref = reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=target.id,
                                to_item_id=item.id,
                                relation_kind=link_kinds.KIND_USE,
                                stage_name=stage_name,
                                revision_label=revision_label,
                                tags=tags,
                                attributes={"folder": folder_label} if folder_label else {},
                            ),
                            context_id=target.id,
                            commit=False,
                        )
                        created_reference_ids.append(created_ref.id)
                        reference_ids.append(created_ref.id)
                    else:
                        refs = db.query(models.ItemReference).filter(
                            models.ItemReference.context_id == target.id,
                            models.ItemReference.to_item_id == item.id,
                        ).all()
                        for ref in refs:
                            ref_attrs = dict(ref.attributes or {})
                            if folder_label:
                                ref_attrs["folder"] = folder_label
                            else:
                                ref_attrs.pop("folder", None)
                            ref.attributes = ref_attrs
                            reference_ids.append(ref.id)
            target.content_count = _count_folder_contents(db, target.id, effective_project_id, folder_label)
            return target.id

        _run_transaction(db, link_operation)
        if effective_project_id:
            sync_project_manifest(db, effective_project_id)
        return {
            "target": crud.item_summary(target),
            "target_id": target.id,
            "mode": mode,
            "item_ids": unique_ids,
            "reference_ids": reference_ids,
            "created_reference_ids": created_reference_ids,
            "updated_reference_ids": updated_reference_ids,
            "updated_references_before": updated_references_before,
            "skipped_item_ids": skipped_item_ids,
        }


    if mode == "copy":
        if isinstance(target, models.ProjectItem):
            target_root = project_files_dir(target)
            disk_guard.assert_disk_write_allowed(db, target_root, reason="place_items_copy")
            target_root.mkdir(parents=True, exist_ok=True)
        else:
            target_root = Path(target.absolute_path).resolve()
            disk_guard.assert_disk_write_allowed(db, target_root, reason="place_items_copy")
            if not target_root.exists() or not target_root.is_dir():
                raise ValueError("Target folder is missing from disk")
        copied_items = _top_level_selection(ordered_items)
        created_paths: list[Path] = []
        cloned_ids: list[int] = []

        def copy_operation():
            for item in copied_items:
                source = Path(item.absolute_path).resolve()
                if not source.exists():
                    raise ValueError(f"'{source.name}' is missing from disk")
                destination = _unique_destination(target_root, source.name)
                created_paths.append(destination)
                cloned = _clone_item_file(db, item, source, destination, target.vault_id, target.id)
                cloned_ids.append(cloned.id)
                if isinstance(target, models.ProjectItem):
                    revision_label = None
                    stage_name = None
                    if hasattr(item, "attributes") and isinstance(item.attributes, dict):
                        revision_label = item.attributes.get("cut_label") or item.attributes.get("revision_label")
                        stage_name = item.attributes.get("stage")
                    existing_ref = (
                        db.query(models.ItemReference)
                        .filter(models.ItemReference.to_item_id == item.id)
                        .first()
                    )
                    if existing_ref:
                        if not revision_label:
                            revision_label = existing_ref.revision_label
                        if not stage_name:
                            stage_name = existing_ref.stage_name
                    reference_service.create_reference(
                        db,
                        schemas.ProjectReferenceCreate(
                            from_item_id=target.id,
                            to_item_id=cloned.id,
                            relation_kind=link_kinds.KIND_USE,
                            stage_name=stage_name,
                            revision_label=revision_label,
                        ),
                        context_id=target.id,
                        commit=False,
                    )
            return target.id

        _run_transaction(db, copy_operation, created_paths)
        if isinstance(target, models.ProjectItem):
            sync_project_manifest(db, target.id)
        return {
            "target": crud.item_summary(target),
            "target_id": target.id,
            "mode": mode,
            "item_ids": cloned_ids,
        }

    moved_items = _top_level_selection(ordered_items)
    moved_project_ids = [item.id for item in moved_items if isinstance(item, models.ProjectItem)]
    if moved_project_ids:
        if (
            isinstance(target, (models.ProjectItem, models.MultitrackItem, models.ZoomH4Item))
            or target.type in {"project", "multitrack", "zoom_h4"}
            or _find_owning_project(db, target) is not None
            or (target.attributes or {}).get("profile_id") == "sample_pack"
            or getattr(target, "storage_mode", "managed") != "managed"
        ):
            raise ValueError("Projects can only be moved to the vault root or standard managed folders")

    target_vault = vaults.get_vault(db, target.vault_id)
    if not target_vault:
        raise ValueError("Target vault not found")
    target_root = Path(target.absolute_path).resolve()
    target_store = vaults.vault_store(target_vault).resolve()
    if not _is_within(target_store, target_root) or not target_root.is_dir():
        raise ValueError("Target folder is missing from its owning vault")
    destination_root = target_root

    validated: list[tuple[models.Item, Path]] = []
    external_items: list[models.Item] = []
    context_project = _find_owning_project(db, target)
    context_project_id = context_project.id if context_project else None
    if folder is not None:
        folder_clean = folder.strip().strip("/")
        folder_label = folder_clean if folder_clean and folder_clean != "." else None
    else:
        folder_label = _folder_label(target, context_project)

    for item in moved_items:
        source = Path(item.absolute_path).resolve()
        if _is_within(source, target_root):
            raise ValueError("A folder cannot be moved into one of its descendants")

        is_external = (
            getattr(item, "storage_mode", None) == "external_reference"
            or getattr(item, "source_kind", None) == "external"
            or (isinstance(getattr(item, "attributes", None), dict) and item.attributes.get("storage_mode") == "external_reference")
        )
        if not is_external and item.vault_id:
            source_vault = vaults.get_vault(db, item.vault_id)
            if source_vault and not _is_within(vaults.vault_store(source_vault), source):
                is_external = True

        # If placing inside a project and the item is already a project reference,
        # keep it as a reference without altering original file on disk.
        is_project_ref = False
        if context_project_id:
            existing_ref = db.query(models.ItemReference).filter(
                models.ItemReference.context_id == context_project_id,
                models.ItemReference.to_item_id == item.id,
            ).first()
            if existing_ref:
                is_project_ref = True

        if is_external or is_project_ref:
            external_items.append(item)
        else:
            if not source.exists():
                raise ValueError(f"'{source.name}' is missing from disk")
            source_vault = vaults.get_vault(db, item.vault_id)
            if not source_vault or not _is_within(vaults.vault_store(source_vault), source):
                raise ValueError(f"'{source.name}' is outside its owning vault")
            validated.append((item, source))

    moves: list[tuple[Path, Path]] = []
    created_destination_root = not destination_root.exists()
    old_parent_ids: set[int] = set()
    try:
        destination_root.mkdir(parents=False, exist_ok=True)
        operations = []
        for item, source in validated:
            old_parent_id = item.parent_id
            if old_parent_id is not None and old_parent_id != target.id:
                crud._remove_child_from_parent_manifest(db, item)
                old_parent_ids.add(old_parent_id)
            if source.parent == destination_root:
                destination = source
            else:
                destination = _unique_destination(destination_root, source.name)
                source.replace(destination)
                moves.append((source, destination))
                operations.append({"source": str(source), "target": str(destination)})

            stack = [(item, destination)]
            while stack:
                current, current_dest = stack.pop()
                current.vault_id = target.vault_id
                current.absolute_path = str(current_dest.resolve())
                for child in getattr(current, "children", []) or []:
                    try:
                        child_rel = Path(child.absolute_path).resolve().relative_to(source)
                        stack.append((child, destination / child_rel))
                    except ValueError:
                        stack.append((child, destination / Path(child.absolute_path).name))
            item.parent_id = target.id
            if (
                isinstance(item, models.FolderItem)
                and getattr(item, "source_kind", None) == "managed"
                and item.source_path
                and os.path.normcase(str(Path(item.source_path).resolve())) == os.path.normcase(str(source))
            ):
                item.source_path = str(destination.resolve())
            if context_project_id:
                refs = db.query(models.ItemReference).filter(
                    models.ItemReference.context_id == context_project_id,
                    models.ItemReference.to_item_id == item.id,
                ).all()
                if refs:
                    for ref in refs:
                        ref_attrs = dict(ref.attributes or {})
                        if folder_label:
                            ref_attrs["folder"] = folder_label
                        else:
                            ref_attrs.pop("folder", None)
                        ref.attributes = ref_attrs
                elif not _project_link_exists(db, context_project_id, item.id):
                    reference_service.create_reference(
                        db,
                        schemas.ProjectReferenceCreate(
                            from_item_id=context_project_id,
                            to_item_id=item.id,
                            relation_kind=link_kinds.KIND_USE,
                            attributes={"folder": folder_label} if folder_label else {},
                        ),
                        context_id=context_project_id,
                        commit=False,
                    )
            elif isinstance(target, models.ProjectItem) and not _project_link_exists(db, target.id, item.id):
                reference_service.create_reference(
                    db,
                    schemas.ProjectReferenceCreate(
                        from_item_id=target.id,
                        to_item_id=item.id,
                        relation_kind=link_kinds.KIND_USE,
                    ),
                    context_id=target.id,
                    commit=False,
                )

        for item in external_items:
            is_proj_ref = False
            if context_project_id:
                refs = db.query(models.ItemReference).filter(
                    models.ItemReference.context_id == context_project_id,
                    models.ItemReference.to_item_id == item.id,
                ).all()
                if refs:
                    is_proj_ref = True
                    for ref in refs:
                        ref_attrs = dict(ref.attributes or {})
                        if folder_label:
                            ref_attrs["folder"] = folder_label
                        else:
                            ref_attrs.pop("folder", None)
                        ref.attributes = ref_attrs

            if not is_proj_ref:
                if context_project_id:
                    if not _project_link_exists(db, context_project_id, item.id):
                        reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=context_project_id,
                                to_item_id=item.id,
                                relation_kind=link_kinds.KIND_USE,
                                attributes={"folder": folder_label} if folder_label else {},
                            ),
                            context_id=context_project_id,
                            commit=False,
                        )
                else:
                    item.parent_id = target.id
                    item.vault_id = target.vault_id
                    attrs = dict(item.attributes or {})
                    if folder_label:
                        attrs["folder"] = folder_label
                    else:
                        attrs.pop("folder", None)
                    item.attributes = attrs

        target.content_count = _count_folder_contents(db, target.id, context_project_id, folder_label)
        for old_pid in old_parent_ids:
            old_parent = db.query(models.FolderItem).filter(models.FolderItem.id == old_pid).first()
            if old_parent is not None:
                old_ctx = _find_owning_project(db, old_parent)
                old_label = _folder_label(old_parent, old_ctx)
                old_parent.content_count = _count_folder_contents(
                    db, old_parent.id, old_ctx.id if old_ctx else None, old_label
                )

        if source_context_ids:
            for src_id in source_context_ids:
                if src_id != target.id and src_id != context_project_id:
                    db.query(models.ItemReference).filter(
                        models.ItemReference.context_id == src_id,
                        models.ItemReference.to_item_id.in_(unique_ids),
                    ).delete(synchronize_session=False)
                    try:
                        sync_project_manifest(db, src_id)
                    except Exception:
                        pass

        db.flush()
        if operations:
            vaults.rewrite_managed_paths(db.connection(), operations, preserve_source_paths=True)
        db.commit()
        db.expire_all()
    except Exception:
        db.rollback()
        for source, destination in reversed(moves):
            if destination.exists() and not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(source)
        if created_destination_root:
            try:
                destination_root.rmdir()
            except OSError:
                pass
        raise

    if context_project:
        sync_project_manifest(db, context_project.id)
    for moved_proj_id in moved_project_ids:
        try:
            sync_project_manifest(db, moved_proj_id)
        except Exception:
            pass
    portable_vaults.sync_after_mutation(db, target.vault_id)
    return {
        "target": crud.item_summary(target),
        "target_id": target.id,
        "mode": mode,
        "item_ids": [item.id for item in moved_items],
    }


def create_folder(
    db: Session,
    name: str,
    vault_id: int | None = None,
    parent_id: int | None = None,
    item_ids: list[int] | None = None,
    reference_ids: list[int] | None = None,
) -> models.CollectionItem:
    """Create a folder directory and lightweight CollectionItem, optionally placing items."""
    folder_name = _safe_name(name, field_name="Folder name")
    from . import portable_vaults
    parent = None
    if parent_id is not None:
        parent = db.query(models.FolderItem).filter(models.FolderItem.id == parent_id).first()
        if not parent:
            raise ValueError("Parent folder not found")
        vault = vaults.get_vault(db, parent.vault_id)
        portable_vaults.ensure_vault_online(db, vault)
        parent_root = Path(parent.absolute_path).resolve()
        folder_path = _unique_destination(parent_root, folder_name)
    else:
        vault = vaults.ensure_default_vault(db) if vault_id is None else vaults.get_vault(db, vault_id)
        if not vault:
            raise ValueError("Vault not found")
        portable_vaults.ensure_vault_online(db, vault)
        store = vaults.vault_store(vault).resolve()
        folder_path = _unique_destination(store, folder_name)

    disk_guard.assert_disk_write_allowed(db, folder_path, reason="create_folder")
    folder_path.mkdir(parents=True, exist_ok=True)
    folder = models.FolderItem(
        absolute_path=str(folder_path.resolve()),
        vault_id=vault.id,
        parent_id=parent_id,
        title=folder_name,
        source_kind="managed",
        source_path=str(folder_path.resolve()),
        content_count=0,
        type="folder",
        storage_mode="managed",
        availability="ready",
        metadata_json=json.dumps({"is_folder": True, "profile_id": "folder", "profile_label": "Folder"}),
    )
    db.add(folder)
    db.flush()

    context_project = _find_owning_project(db, parent)
    folder_label = _folder_label(folder, context_project)

    if reference_ids:
        refs = db.query(models.ItemReference).filter(models.ItemReference.id.in_(reference_ids)).all()
        for ref in refs:
            ref_attrs = dict(ref.attributes or {})
            if folder_label:
                ref_attrs["folder"] = folder_label
            else:
                ref_attrs.pop("folder", None)
            ref.attributes = ref_attrs

    if item_ids:
        place_items(db, folder.id, item_ids, mode="move")

    folder.content_count = _count_folder_contents(db, folder.id, context_project.id if context_project else None, folder_label)
    vaults.log_import(db, vault.id, folder.absolute_path, "created", "folder_created", folder.id)
    if context_project:
        sync_project_manifest(db, context_project.id)
    db.commit()
    db.refresh(folder)
    portable_vaults.sync_after_mutation(db, vault.id)
    return folder


def unreference_items(
    db: Session,
    folder_id: int,
    item_ids: list[int],
    *,
    kinds: list[str] | None = None,
) -> dict:
    """Remove folder link (or project link) memberships from a folder without touching originals."""
    folder = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
    if not folder:
        raise ValueError("Target folder not found")
    unique_ids = list(dict.fromkeys(int(i) for i in (item_ids or [])))
    if not unique_ids:
        raise ValueError("Choose at least one item to unreference")

    context_project = _find_owning_project(db, folder)
    effective_context_id = context_project.id if context_project else folder.id
    folder_label = _folder_label(folder, context_project)

    query = db.query(models.ItemReference).filter(
        models.ItemReference.context_id == effective_context_id,
        models.ItemReference.from_item_id == effective_context_id,
        models.ItemReference.to_item_id.in_(unique_ids),
    )
    if kinds is not None:
        norm_kinds = tuple(dict.fromkeys(link_kinds.normalize_relation_kind(k) for k in kinds))
        if not norm_kinds:
            return {
                "target_id": folder.id,
                "removed_reference_ids": [],
                "removed_item_ids": [],
                "removed_references": [],
                "removed_count": 0,
            }
        query = query.filter(models.ItemReference.relation_kind.in_(norm_kinds))
    elif context_project is None:
        # Plain folder default: remove ONLY visible 'link' membership rows.
        query = query.filter(*link_kinds.visible_membership_orm_clauses(models.ItemReference))

    refs = query.order_by(models.ItemReference.id.asc()).all()
    removed_ref_ids: list[int] = []
    removed_item_ids: list[int] = []
    removed_references: list[dict] = []
    for ref in refs:
        if context_project is not None and folder_label:
            if (ref.attributes or {}).get("folder") != folder_label:
                continue
        removed_references.append(
            {
                "id": int(ref.id),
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
        removed_ref_ids.append(ref.id)
        if ref.to_item_id not in removed_item_ids:
            removed_item_ids.append(int(ref.to_item_id))
        db.delete(ref)

    db.flush()
    folder.content_count = _count_folder_contents(
        db,
        folder.id,
        context_project.id if context_project else None,
        folder_label,
    )
    db.commit()
    if context_project and context_project.storage_mode == "managed":
        sync_project_manifest(db, context_project.id)
    return {
        "target_id": folder.id,
        "removed_reference_ids": removed_ref_ids,
        "removed_item_ids": removed_item_ids,
        "removed_references": removed_references,
        "removed_count": len(removed_ref_ids),
    }


def list_folder_aliases(db: Session, folder_id: int) -> list[dict]:
    """List visible folder-link references stored on a folder."""
    folder = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
    if not folder:
        raise ValueError("Folder not found")
    refs = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == folder.id,
            *link_kinds.visible_membership_orm_clauses(models.ItemReference),
        )
        .order_by(models.ItemReference.id.asc())
        .all()
    )
    out: list[dict] = []
    for ref in refs:
        target_item = crud.get_item(db, ref.to_item_id)
        if not target_item:
            continue
        attrs = dict(ref.attributes or {})
        out.append({
            "reference_id": ref.id,
            "folder_id": folder.id,
            "from_item_id": ref.from_item_id,
            "item_id": target_item.id,
            "item": crud.item_summary(target_item),
            "is_alias": True,
            "is_link": True,
            "role": attrs.get("role"),
            "revision_label": ref.revision_label,
            "created_at": ref.created_at.isoformat() if ref.created_at else None,
        })
    return out


def dissolve_folder(db: Session, folder_id: int) -> dict:
    """Dissolve a FolderItem into its parent folder (or vault root), moving direct children up one level."""
    from . import mirrors

    folder = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
    if not folder:
        raise ValueError("Folder not found")
    if (
        isinstance(folder, (models.ProjectItem, models.MultitrackItem, models.ZoomH4Item))
        or folder.type in {"project", "multitrack", "zoom_h4"}
        or (getattr(folder, "attributes", None) or {}).get("profile_id") == "sample_pack"
    ):
        raise ValueError("Only standard folders can be dissolved")

    vault = vaults.get_vault(db, folder.vault_id)
    if not vault:
        raise ValueError("Owning vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)
    store = vaults.vault_store(vault).resolve()
    parent_id = folder.parent_id
    parent_folder = (
        db.query(models.FolderItem).filter(models.FolderItem.id == parent_id).first()
        if parent_id is not None
        else None
    )

    if parent_folder is not None and getattr(parent_folder, "storage_mode", "managed") == "managed":
        dest_dir = Path(parent_folder.absolute_path).resolve()
    else:
        dest_dir = store

    children = (
        db.query(models.Item)
        .filter(models.Item.parent_id == folder.id)
        .order_by(models.Item.id.asc())
        .all()
    )

    moves: list[tuple[Path, Path]] = []
    operations: list[dict[str, str]] = []
    dissolved_project_ids: list[int] = [
        child.id for child in children if isinstance(child, models.ProjectItem)
    ]
    folder_disk_path = Path(folder.absolute_path).resolve()
    context_project = _find_owning_project(db, folder)

    try:
        for child in children:
            if getattr(child, "storage_mode", "managed") == "managed":
                src_path = Path(child.absolute_path).resolve()
                if src_path.exists() and _is_within(store, src_path) and src_path.parent != dest_dir:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = _unique_destination(dest_dir, src_path.name)
                    src_path.replace(dest_path)
                    moves.append((src_path, dest_path))
                    operations.append({"source": str(src_path), "target": str(dest_path)})
            child.parent_id = parent_id
            attrs = dict(child.attributes or {})
            if parent_folder is None and "folder" in attrs:
                attrs.pop("folder", None)
                child.attributes = attrs

        if context_project:
            folder_label = _folder_label(folder, context_project)
            parent_label = _folder_label(parent_folder, context_project) if parent_folder else None
            if folder_label:
                refs = (
                    db.query(models.ItemReference)
                    .filter(models.ItemReference.context_id == context_project.id)
                    .all()
                )
                for ref in refs:
                    ref_folder = (ref.attributes or {}).get("folder")
                    if ref_folder == folder_label:
                        ref_attrs = dict(ref.attributes or {})
                        if parent_label:
                            ref_attrs["folder"] = parent_label
                        else:
                            ref_attrs.pop("folder", None)
                        ref.attributes = ref_attrs

        db.flush()
        if operations:
            vaults.rewrite_managed_paths(db.connection(), operations, preserve_source_paths=True)

        # Reject dissolving if the folder itself is externally referenced by a project.
        owner_context_ids = crud.owning_project_context_ids(db, folder)
        ext_project_refs = (
            db.query(models.ItemReference)
            .filter(
                (models.ItemReference.from_item_id == folder.id)
                | (models.ItemReference.to_item_id == folder.id)
            )
            .filter(link_kinds.blocking_kind_orm_clause(models.ItemReference))
            .filter(~models.ItemReference.context_id.in_({folder.id} | owner_context_ids))
            .count()
        )
        if ext_project_refs:
            raise ValueError("Folder is referenced by a project; remove those references before dissolving it")

        # Promote visible link memberships inside this folder up to parent_folder (if standard folder),
        # or drop them if dissolving into vault root / project.
        folder_aliases = (
            db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == folder.id,
                *link_kinds.visible_membership_orm_clauses(models.ItemReference),
            )
            .all()
        )
        if folder_aliases:
            can_promote_to_parent = (
                parent_folder is not None
                and not isinstance(parent_folder, models.ProjectItem)
                and _find_owning_project(db, parent_folder) is None
            )
            existing_parent_targets: set[int] = set()
            existing_parent_links_by_target: dict[int, models.ItemReference] = {}
            if can_promote_to_parent and parent_id is not None:
                existing_parent_targets = {
                    int(r[0])
                    for r in db.query(models.Item.id).filter(models.Item.parent_id == parent_id).all()
                }
                for existing_pl in (
                    db.query(models.ItemReference)
                    .filter(
                        models.ItemReference.context_id == parent_id,
                        models.ItemReference.from_item_id == parent_id,
                        models.ItemReference.relation_kind == link_kinds.KIND_LINK,
                    )
                    .all()
                ):
                    existing_parent_links_by_target[int(existing_pl.to_item_id)] = existing_pl
                    if existing_pl.visible_in_folder:
                        existing_parent_targets.add(int(existing_pl.to_item_id))
            for alias_ref in folder_aliases:
                if (
                    can_promote_to_parent
                    and parent_id is not None
                    and alias_ref.to_item_id != parent_id
                    and alias_ref.to_item_id not in existing_parent_targets
                ):
                    existing_hidden = existing_parent_links_by_target.get(int(alias_ref.to_item_id))
                    if existing_hidden is not None:
                        existing_hidden.visible_in_folder = True
                        db.delete(alias_ref)
                    else:
                        alias_ref.context_id = parent_id
                        alias_ref.from_item_id = parent_id
                    existing_parent_targets.add(int(alias_ref.to_item_id))
                else:
                    db.delete(alias_ref)
            db.flush()

        # Point any mirror using this folder as root_item_id to parent_id
        for m in db.query(models.VaultMirror).filter(models.VaultMirror.root_item_id == folder.id).all():
            m.root_item_id = parent_id

        crud._remove_child_from_parent_manifest(db, folder)
        # Clear dependent rows (vault_import_logs, item_tags, playlist_items, remaining refs)
        # so legacy SQLite schemas without ON DELETE SET NULL/CASCADE never fail with IntegrityError.
        crud.cleanup_item_dependents(
            db,
            [folder.id],
            clear_mirrors=False,
            clear_references=True,
        )
        db.delete(folder)
        db.flush()
        mirrors._refresh_folder_counts(db, vault.id)
        db.commit()
    except Exception:
        db.rollback()
        for src, dst in reversed(moves):
            if dst.exists() and not src.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                dst.replace(src)
        raise

    if (
        getattr(folder, "storage_mode", "managed") == "managed"
        and folder_disk_path != store
        and _is_within(store, folder_disk_path)
        and folder_disk_path.is_dir()
    ):
        try:
            if not any(folder_disk_path.iterdir()):
                folder_disk_path.rmdir()
        except OSError:
            pass

    if context_project:
        try:
            sync_project_manifest(db, context_project.id)
        except Exception:
            pass
    for dissolved_proj_id in dissolved_project_ids:
        try:
            sync_project_manifest(db, dissolved_proj_id)
        except Exception:
            pass
    portable_vaults.sync_after_mutation(db, vault.id)

    return {
        "dissolved_folder_id": folder_id,
        "parent_id": parent_id,
        "moved_count": len(children),
    }


def adopt_orphans(db: Session, project_id: int) -> dict:
    """Move referenced, managed, unparented files into their project.

    Adoption changes physical and hierarchical ownership without changing item
    identity or relationship labels.  The project's existing generic reference
    graph is the adoption allow-list; unrelated vault orphans are never moved.
    """
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ValueError("Project not found")

    vault = vaults.get_vault(db, project.vault_id)
    if not vault:
        raise ValueError("Vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)
    store = vaults.vault_store(vault).resolve()
    project_root = Path(project.absolute_path).resolve()
    if not _is_within(store, project_root) or not project_root.is_dir():
        raise ValueError("Project folder is missing from its owning vault")

    project_references = (
        db.query(models.ItemReference)
        .filter(models.ItemReference.context_id == project.id)
        .all()
    )
    referenced_ids = {
        item_id
        for reference in project_references
        for item_id in (reference.from_item_id, reference.to_item_id)
        if item_id != project.id
    }
    if not referenced_ids:
        return {"project": crud.get_item(db, project.id), "adopted": 0, "item_ids": []}

    candidates = (
        db.query(models.Item)
        .filter(
            models.Item.vault_id == project.vault_id,
            models.Item.parent_id.is_(None),
            models.Item.id.in_(referenced_ids),
        )
        .order_by(models.Item.id)
        .all()
    )
    orphans = [item for item in candidates if not isinstance(item, models.FolderItem)]
    if not orphans:
        return {"project": crud.get_item(db, project.id), "adopted": 0, "item_ids": []}

    validated: list[tuple[models.Item, Path, bool]] = []
    for item in orphans:
        source = Path(item.absolute_path).resolve()
        is_external = getattr(item, "storage_mode", "managed") == "external_reference"
        if not is_external and not _is_within(store, source):
            raise ValueError(f"Orphan asset '{source.name}' is outside its owning vault")
        if not source.is_file():
            raise ValueError(f"Orphan asset '{source.name}' is missing from disk")
        validated.append((item, source, is_external))

    moves: list[tuple[Path, Path]] = []
    copied_paths: list[Path] = []
    try:
        for item, source, is_external in validated:
            destination_root = project_files_dir(project)
            disk_guard.assert_disk_write_allowed(db, destination_root, reason="adopt_orphans")
            destination_root.mkdir(parents=True, exist_ok=True)
            destination = destination_root / source.name
            if source.parent == destination_root:
                destination = source
            elif destination.exists():
                if destination != source:
                    destination = _unique_destination(destination_root, source.name)
            if source == destination:
                destination = source
            elif is_external:
                partial = destination.with_name(f".{destination.name}.gaia-adopt-{uuid.uuid4().hex}")
                try:
                    shutil.copy2(source, partial)
                    if partial.stat().st_size != source.stat().st_size:
                        raise OSError(f"Adopted copy size does not match '{source.name}'")
                    os.replace(partial, destination)
                    copied_paths.append(destination)
                finally:
                    partial.unlink(missing_ok=True)
            else:
                source.replace(destination)
                moves.append((source, destination))
            item.absolute_path = str(destination.resolve())
            item.parent_id = project.id
            item.storage_mode = "managed"
            item.availability = "ready"
            if is_external:
                item.file_hash = integrity.calculate_file_hash(str(destination))
        db.commit()
    except Exception:
        db.rollback()
        for source, destination in reversed(moves):
            if destination.exists() and not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(source)
        for copied in copied_paths:
            copied.unlink(missing_ok=True)
        raise

    files_root = store / "files"
    for source, _ in moves:
        _remove_empty_loose_parents(source.parent, files_root)
    sync_project_manifest(db, project.id)
    return {
        "project": crud.get_item(db, project.id),
        "adopted": len(orphans),
        "item_ids": [item.id for item in orphans],
    }


def _import_external_file(db: Session, project: models.ProjectItem, source_path: str) -> models.Item:
    source = Path(collection_importer.canonical_source_path(source_path)).resolve()
    if not source.is_file() or source.suffix.lower() == ".zip":
        raise ValueError("Project paths must be regular files already in GAIA or imported separately")
    existing = crud.get_item_by_path(db, str(source), project.vault_id)
    if existing:
        return existing

    target_dir = project_files_dir(project)
    target_dir.mkdir(parents=True, exist_ok=True)
    destination = source if _is_within(target_dir, source) else _unique_destination(target_dir, source.name)
    copied = False
    if destination != source:
        shutil.copy2(source, destination)
        copied = True
    try:
        item_schema, tags = file_schema_for_path(destination, project.vault_id, parent_id=project.id)
        item = crud.create_item(db, item_schema, commit=False)
        if tags:
            crud.set_item_tags(db, item.id, tags, commit=False)
        return item
    except Exception:
        if copied:
            destination.unlink(missing_ok=True)
        raise


def add_paths(db: Session, project_id: int, source_paths: list[str]):
    """Import external files into GAIA, then link them to the project."""
    from . import portable_vaults

    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ValueError("Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    paths = list(dict.fromkeys(path.strip() for path in source_paths if path and path.strip()))
    if not paths:
        raise ValueError("Choose at least one file")

    def operation():
        item_ids = [_import_external_file(db, project, path).id for path in paths]
        existing = {
            row.to_item_id
            for row in db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == project.id,
                models.ItemReference.from_item_id == project.id,
            )
            .all()
        }
        for item_id in item_ids:
            if item_id not in existing:
                reference_service.create_reference(
                    db,
                    schemas.ProjectReferenceCreate(
                        from_item_id=project.id,
                        to_item_id=item_id,
                        relation_kind=link_kinds.KIND_USE,
                    ),
                    context_id=project.id,
                    commit=False,
                )
                existing.add(item_id)
        return project.id

    _run_transaction(db, operation)
    linked_items = [
        row
        for row in db.query(models.Item)
        .join(
            models.ItemReference,
            models.ItemReference.to_item_id == models.Item.id,
        )
        .filter(
            models.ItemReference.context_id == project.id,
            models.ItemReference.from_item_id == project.id,
        )
        .all()
    ]
    sync_project_manifest(db, project.id)
    return crud.get_item(db, project.id)


def create_from_items(
    db: Session,
    item_ids: list[int],
    mode: str,
    name: str | None,
    project_type: str,
    vault_id: int | None,
    move_files: bool = False,
    move_item_ids: list[int] | None = None,
    parent_id: int | None = None,
    project_kind: str | None = None,
    editor_engine: str | None = None,
    initial_session: dict | None = None,
):
    unique_ids = list(dict.fromkeys(item_ids))
    if not unique_ids:
        raise ValueError("Select at least one item")
    items = db.query(models.Item).filter(models.Item.id.in_(unique_ids)).all()
    by_id = {item.id: item for item in items}
    if len(by_id) != len(unique_ids):
        raise ValueError("One or more items no longer exist")
    ordered_items = [by_id[item_id] for item_id in unique_ids]
    move_item_id_set = {int(item_id) for item_id in (move_item_ids or [])}
    vault = vaults.ensure_default_vault(db) if vault_id is None else vaults.get_vault(db, vault_id)
    if not vault:
        raise ValueError("Vault not found")
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)
    parent_folder, parent_dir = _resolve_project_parent_dir(db, vault, parent_id)
    if mode not in {"single", "one_per_item"}:
        raise ValueError("Unknown project creation mode")
    from .editor import registry as editor_registry, session_service as editor_session_service

    resolved_kind, resolved_engine = editor_registry.resolve_project_engine(
        project_kind,
        editor_engine,
        ordered_items,
    )
    if mode == "single" and not (name or "").strip():
        # The library UI uses the selected item as the natural project
        # name. Keep the API equally useful for callers that omit the name.
        first_source = ordered_items[0]
        name = getattr(first_source, "title", None) or Path(first_source.absolute_path).name

    created_paths: list[Path] = []
    moved_files: list[tuple[Path, Path]] = []
    moved_dirs: list[tuple[Path, Path]] = []
    staged_dirs: list[tuple[Path, Path]] = []

    def rollback_moved_files():
        rescued_dirs: list[tuple[Path, Path]] = []
        for original_source, destination in reversed(moved_dirs):
            if destination.exists():
                rescue = original_source.parent / f".gaia-rollback-{uuid.uuid4().hex}"
                rescue.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(rescue)
                rescued_dirs.append((original_source, rescue))
        for original_source, staged_path in reversed(staged_dirs):
            if staged_path.exists():
                rescued_dirs.append((original_source, staged_path))
        for source, destination in reversed(moved_files):
            if destination.exists() and not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(source)
        for path in reversed(created_paths):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        created_paths.clear()
        for original_source, temp_path in rescued_dirs:
            if temp_path.exists() and not original_source.exists():
                original_source.parent.mkdir(parents=True, exist_ok=True)
                temp_path.replace(original_source)

    def source_project(item: models.Item, target_project: models.ProjectItem) -> models.ProjectItem | None:
        """Return the project that physically owns a selected file, if any."""
        current = item.parent
        seen: set[int] = set()
        while current is not None and current.id not in seen:
            if isinstance(current, models.ProjectItem) and current.id != target_project.id:
                return current
            seen.add(current.id)
            current = current.parent

        # Keep legacy rows safe as well: a file can be inside a project folder
        # even when its parent_id was not persisted during an older migration.
        item_path = Path(item.absolute_path).resolve()
        for candidate in db.query(models.ProjectItem).all():
            if candidate.id == target_project.id:
                continue
            project_root = Path(candidate.absolute_path).resolve()
            if item_path != project_root and _is_within(project_root, item_path):
                return candidate
        return None

    def clone_project_file(
        source: models.Item,
        source_path: Path,
        destination: Path,
        target_project: models.ProjectItem,
    ) -> models.Item:
        """Copy a project-owned file and preserve its GAIA metadata."""
        return _clone_item_file(db, source, source_path, destination, target_project.vault_id, target_project.id)

    def _default_item_project_name(item: models.Item) -> str:
        if isinstance(item, models.FolderItem):
            return getattr(item, "title", None) or Path(item.absolute_path).name
        return Path(item.absolute_path).stem or Path(item.absolute_path).name

    def operation():
        project_ids: list[int] = []
        old_parent_ids: set[int] = set()
        project_groups = (
            [(name or "Project", ordered_items)]
            if mode == "single"
            else [(_default_item_project_name(item), [item]) for item in ordered_items]
        )
        for project_name, sources in project_groups:
            safe_title = _safe_name(project_name, field_name="Project name")
            planned_dest = (parent_dir / safe_title).resolve()

            # If upgrading a managed Multitrack folder in-place with the same name as the
            # project in the same parent folder, stage the multitrack folder aside first so
            # the new project folder can occupy that directory name and wrap the multitrack.
            staged_by_id: dict[int, tuple[Path, Path]] = {}
            for source in sources:
                if (move_files or source.id in move_item_id_set) and isinstance(source, models.MultitrackItem):
                    if getattr(source, "storage_mode", "managed") != "managed":
                        continue
                    source_path = Path(source.absolute_path).resolve()
                    if not source_path.is_dir():
                        raise ValueError(f"'{source_path.name}' is missing from disk")
                    if os.path.normcase(str(source_path)) == os.path.normcase(str(planned_dest)):
                        if _find_owning_project(db, source) is not None:
                            continue
                        staged_path = source_path.parent / f".gaia-upgrade-{source.id}-{uuid.uuid4().hex}"
                        source_path.replace(staged_path)
                        staged_dirs.append((source_path, staged_path))
                        staged_by_id[source.id] = (source_path, staged_path)
                        # Remove from parent manifest before vacating source_path so
                        # legacy manifest entries match orig_path, then vacate
                        # planned_dest in DB before _prepare_project inserts ProjectItem.
                        crud._remove_child_from_parent_manifest(db, source)
                        source.absolute_path = str(staged_path.resolve())
            if staged_by_id:
                db.flush()

            project, path = _prepare_project(
                db,
                project_name,
                project_type,
                vault,
                parent_id=parent_folder.id if parent_folder is not None else None,
                project_kind=resolved_kind,
                editor_engine=resolved_engine,
            )
            created_paths.append(path)
            db.flush()
            for source in sources:
                linked_item_id = source.id
                wants_move = move_files or source.id in move_item_id_set
                if wants_move and isinstance(source, models.MultitrackItem):
                    if getattr(source, "storage_mode", "managed") == "managed":
                        orig_path, actual_path = staged_by_id.get(
                            source.id,
                            (Path(source.absolute_path).resolve(), Path(source.absolute_path).resolve()),
                        )
                        if not actual_path.is_dir():
                            raise ValueError(f"'{orig_path.name}' is missing from disk")
                        owning_project = source_project(source, project)
                        if owning_project is None:
                            old_pid = source.parent_id
                            if old_pid is not None and old_pid != project.id:
                                crud._remove_child_from_parent_manifest(db, source)
                                old_parent_ids.add(old_pid)
                            mt_dest = _unique_destination(path, orig_path.name)
                            actual_path.replace(mt_dest)
                            if source.id in staged_by_id:
                                staged_dirs[:] = [
                                    pair for pair in staged_dirs if pair[1] != actual_path
                                ]
                            moved_dirs.append((orig_path, mt_dest))
                            mt_op = [{"source": str(orig_path), "target": str(mt_dest)}]

                            stack = [(source, mt_dest)]
                            while stack:
                                current, current_dest = stack.pop()
                                current.vault_id = project.vault_id
                                current.absolute_path = str(current_dest.resolve())
                                if current.metadata_json and current.metadata_json != "{}":
                                    try:
                                        current.metadata_json = json.dumps(
                                            vaults._replace_path_values(
                                                json.loads(current.metadata_json),
                                                mt_op,
                                                preserve_source_paths=True,
                                            )
                                        )
                                    except (TypeError, ValueError):
                                        pass
                                if isinstance(current, models.FolderItem) and current.manifest_json:
                                    try:
                                        current.manifest_json = json.dumps(
                                            vaults._replace_path_values(
                                                json.loads(current.manifest_json),
                                                mt_op,
                                                preserve_source_paths=True,
                                            )
                                        )
                                    except (TypeError, ValueError):
                                        pass
                                if isinstance(current, models.MultitrackItem) and current.stems_json:
                                    try:
                                        current.stems_json = json.dumps(
                                            vaults._replace_path_values(
                                                json.loads(current.stems_json),
                                                mt_op,
                                            )
                                        )
                                    except (TypeError, ValueError):
                                        pass
                                for child in getattr(current, "children", []) or []:
                                    try:
                                        child_rel = Path(child.absolute_path).resolve().relative_to(orig_path)
                                        stack.append((child, mt_dest / child_rel))
                                    except ValueError:
                                        stack.append((child, mt_dest / Path(child.absolute_path).name))
                            source.parent_id = project.id
                            if source.source_path and os.path.normcase(str(Path(source.source_path).resolve())) == os.path.normcase(str(orig_path)):
                                source.source_path = str(mt_dest.resolve())
                elif wants_move and not isinstance(source, models.FolderItem):
                    source_path = Path(source.absolute_path).resolve()
                    if not source_path.is_file():
                        raise ValueError(f"'{source_path.name}' is missing from disk")
                    owning_project = source_project(source, project)
                    target_dir = project_files_dir(project)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    if owning_project is not None:
                        destination = _unique_destination(target_dir, source_path.name)
                        linked_item_id = clone_project_file(source, source_path, destination, project).id
                    elif source.parent_id is None:
                        destination = _unique_destination(target_dir, source_path.name)
                        source_path.replace(destination)
                        moved_files.append((source_path, destination))
                        source.absolute_path = str(destination.resolve())
                        source.vault_id = project.vault_id
                        source.parent_id = project.id

                reference_service.create_reference(
                    db,
                    schemas.ProjectReferenceCreate(
                        from_item_id=project.id,
                        to_item_id=linked_item_id,
                        relation_kind=link_kinds.KIND_USE,
                    ),
                    context_id=project.id,
                    commit=False,
                )
            project_ids.append(project.id)

        db.flush()
        if parent_folder is not None:
            old_parent_ids.add(parent_folder.id)
        for pid in old_parent_ids:
            folder_row = db.query(models.FolderItem).filter(models.FolderItem.id == pid).first()
            if folder_row is not None:
                folder_row.content_count = _count_folder_contents(db, folder_row.id, None, None)
        return project_ids

    project_ids = _run_transaction(
        db,
        operation,
        created_paths,
        rollback_operation=rollback_moved_files,
    )
    db.expire_all()
    result = [crud.get_item(db, project_id) for project_id in project_ids]
    for project in result:
        vaults.log_import(db, vault.id, project.absolute_path, "created", "project_created_from_items", project.id)
        sync_project_manifest(db, project.id)
        editor_session_service.initialize_project_session_on_create(
            db,
            project,
            initial_session=initial_session,
        )
    return [crud.get_item(db, project_id) for project_id in project_ids]


def _artifact_schema_for_type(
    target_type: str,
    path: Path,
    vault_id: int,
    parent_id: int,
):
    item_schema, tags = file_schema_for_path(path, vault_id, parent_id)
    common = item_schema.model_dump() if hasattr(item_schema, "model_dump") else item_schema.dict()
    if target_type == "track":
        common["type"] = "track"
        item_schema = schemas.TrackItemCreate(**common)
    elif target_type == "sample":
        analysis = common.get("attributes", {}).get("analysis", {})
        common["type"] = "sample"
        item_schema = schemas.SampleItemCreate(
            **common,
            bpm=analysis.get("bpm"),
            key=analysis.get("key"),
            is_loop=bool(analysis.get("is_loop")),
        )
    elif target_type == "video":
        common["type"] = "video"
        item_schema = schemas.VideoItemCreate(**common)
    elif target_type == "audio":
        common["type"] = "audio"
        item_schema = schemas.AudioItemCreate(**common)
    return item_schema, tags


def register_derived_path(
    db: Session,
    project_id: int,
    request: schemas.ProjectDerivedPathRequest,
):
    """Copy an externally created result into a project's files/derived dir and connect the graph.

    Preserved for backward compatibility with ``POST /projects/{id}/derived``.
    Stores canonical ``relation_kind="link"`` with ``visible_in_folder=False`` and
    ``attributes["role"] = "derived"`` (or ``"supersedes"`` when requested).
    The new unified link API (``POST /links``) is DB-only and never copies files.
    """
    from . import portable_vaults

    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ValueError("Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    source_item = db.query(models.Item).filter(models.Item.id == request.from_item_id).first()
    if not source_item:
        raise ValueError("Source item not found")
    source_path = Path(collection_importer.canonical_source_path(request.source_path)).resolve()
    if not source_path.exists():
        raise ValueError("Derived result is missing on disk")
    if request.target_type == "multitrack":
        raise ValueError("Project stages contain generated files; multitrack folders belong in the library")
    if source_path.is_dir():
        raise ValueError("Project results must be files")
    if (
        source_path.is_file()
        and request.target_type in {"audio", "track", "sample"}
        and source_path.suffix.lower() not in collection_importer.AUDIO_EXTENSIONS
    ):
        raise ValueError("Audio, track, and sample results must point to an audio file")
    if (
        source_path.is_file()
        and request.target_type == "video"
        and source_path.suffix.lower() not in collection_importer.VIDEO_EXTENSIONS
    ):
        raise ValueError("Video results must point to a video file")

    destination_root = project_stage_directory(project, request.stage_name or "derived")
    disk_guard.assert_disk_write_allowed(db, destination_root, reason="register_derived_path")
    destination_root.mkdir(parents=True, exist_ok=True)
    destination = _unique_destination(destination_root, source_path.name)
    disk_guard.assert_disk_write_allowed(db, destination, reason="register_derived_path")
    shutil.copy2(source_path, destination)
    created_paths = [destination]

    canonical_kind, visible, ref_attrs = link_kinds.normalize_kind_and_defaults(
        request.relation_kind,
        visible_in_folder=False,
        attributes=(
            {"role": link_kinds.ROLE_DERIVED}
            if link_kinds.normalize_relation_kind(request.relation_kind) == link_kinds.KIND_LINK
            else {}
        ),
        default_kind=link_kinds.KIND_LINK,
    )

    def operation():
        item_schema, tags = _artifact_schema_for_type(
            request.target_type, destination, project.vault_id, project.id
        )
        artifact = crud.create_item(db, item_schema, commit=False)
        if tags:
            crud.set_item_tags(db, artifact.id, tags, commit=False)
        reference = reference_service.create_reference(
            db,
            schemas.ProjectReferenceCreate(
                from_item_id=source_item.id,
                to_item_id=artifact.id,
                relation_kind=canonical_kind,
                visible_in_folder=visible,
                stage_name=request.stage_name,
                revision_label=request.revision_label,
                is_master=request.is_master,
                attributes=ref_attrs,
            ),
            context_id=project.id,
            commit=False,
        )
        return artifact.id, reference.id

    artifact_id, reference_id = _run_transaction(db, operation, created_paths)
    reference = db.query(models.ItemReference).filter(models.ItemReference.id == reference_id).first()
    sync_project_manifest(db, project.id)
    return crud.get_item(db, artifact_id), reference
