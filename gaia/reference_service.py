"""Generic project-scoped relationships and master resolution for GAIA."""

from __future__ import annotations

from pathlib import Path
import re

from sqlalchemy.orm import Session

from . import integrity, link_kinds, models, profiles, schemas


RELATION_KINDS = link_kinds.LINK_KINDS

_VERSION_SUFFIX_RE = re.compile(r"^(?P<base>.+)\.(?P<revision>\d+)(?P<extension>\.[^.]+)$", re.IGNORECASE)


class ReferenceError(ValueError):
    """Raised when a graph operation would violate GAIA's project model."""


def _project(db: Session, project_id: int) -> models.ProjectItem:
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise ReferenceError("Project not found")
    return project


def _folder_context(db: Session, context_id: int) -> models.FolderItem:
    folder = db.query(models.FolderItem).filter(models.FolderItem.id == context_id).first()
    if not folder:
        raise ReferenceError("Folder context not found")
    return folder


def _item(db: Session, item_id: int) -> models.Item:
    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item:
        raise ReferenceError("Referenced item not found")
    return item


def _clean_optional_label(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 120:
        raise ReferenceError(f"{field_name} must be 120 characters or fewer")
    return cleaned


def _clean_tags(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    cleaned: list[str] = []
    for value in values or []:
        tag = str(value).strip()
        if not tag or tag in cleaned:
            continue
        if len(tag) > 120:
            raise ReferenceError("Relationship tags must be 120 characters or fewer")
        cleaned.append(tag)
    return cleaned


def relation_tags(reference: models.ItemReference) -> list[str]:
    values = reference.attributes.get("tags", [])
    return _clean_tags(values)


def file_version_info(path_or_name: str | Path) -> dict[str, str | None]:
    """Return the filename group and two-digit revision encoded by ``.nn``."""
    name = Path(path_or_name).name
    match = _VERSION_SUFFIX_RE.match(name)
    if not match:
        return {"group": name.casefold(), "revision": None, "base_name": name}
    base_name = f"{match.group('base')}{match.group('extension')}"
    return {
        "group": base_name.casefold(),
        "revision": match.group("revision"),
        "base_name": base_name,
    }


def _reference_payload(reference: models.ItemReference) -> dict:
    try:
        canonical_kind = link_kinds.normalize_relation_kind(reference.relation_kind)
    except ValueError:
        canonical_kind = reference.relation_kind
    return {
        "id": reference.id,
        "context_id": reference.context_id,
        "from_item_id": reference.from_item_id,
        "to_item_id": reference.to_item_id,
        "relation_kind": canonical_kind,
        "visible_in_folder": bool(getattr(reference, "visible_in_folder", False)),
        "stage_name": reference.stage_name,
        "revision_label": reference.revision_label,
        "is_master": bool(reference.is_master),
        "tags": relation_tags(reference),
        "attributes": reference.attributes,
        "created_at": reference.created_at,
        "updated_at": reference.updated_at,
    }


def _clear_master(db: Session, project_id: int) -> None:
    db.query(models.ItemReference).filter(
        models.ItemReference.context_id == project_id,
        models.ItemReference.is_master.is_(True),
    ).update({models.ItemReference.is_master: False}, synchronize_session=False)
    db.flush()


def _would_create_master_cycle(db: Session, project_id: int, target_item_id: int) -> bool:
    """Return whether making ``target_item_id`` a project's master would cycle."""
    target = _item(db, target_item_id)
    if not isinstance(target, models.ProjectItem):
        return False

    visited: set[int] = set()
    current: models.Item = target
    while isinstance(current, models.ProjectItem):
        if current.id == project_id or current.id in visited:
            return True
        visited.add(current.id)
        master = (
            db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == current.id,
                models.ItemReference.is_master.is_(True),
            )
            .first()
        )
        if not master:
            return False
        current = _item(db, master.to_item_id)
    return False


def create_reference(
    db: Session,
    data: schemas.ItemReferenceCreate | schemas.ProjectReferenceCreate,
    *,
    context_id: int | None = None,
    commit: bool = True,
) -> models.ItemReference:
    project_id = context_id if context_id is not None else getattr(data, "context_id", None)
    if project_id is None:
        raise ReferenceError("A folder context is required")
    _folder_context(db, project_id)
    _item(db, data.from_item_id)
    _item(db, data.to_item_id)
    try:
        canonical_kind, visible_in_folder, attributes = link_kinds.normalize_kind_and_defaults(
            data.relation_kind,
            visible_in_folder=getattr(data, "visible_in_folder", None),
            attributes=getattr(data, "attributes", {}) or {},
            default_kind=link_kinds.KIND_USE,
        )
    except ValueError as exc:
        raise ReferenceError("Unknown relationship kind") from exc
    if data.from_item_id == data.to_item_id:
        raise ReferenceError("A relationship cannot point to the same item")

    # Stage metadata is retained only for reading legacy rows. New project
    # links keep the same context as a generic relation tag.
    stage_tag = _clean_optional_label(data.stage_name, "Stage name")
    stage_name = None
    revision_label = _clean_optional_label(data.revision_label, "Revision label")
    explicit_tags = getattr(data, "tags", None) or []
    stored_tags = attributes.get("tags", [])
    if isinstance(stored_tags, str):
        stored_tags = [stored_tags]
    if stage_tag:
        stored_tags = [*stored_tags, stage_tag]
    attributes["tags"] = _clean_tags([*stored_tags, *explicit_tags])
    if data.is_master:
        _project(db, project_id)
        if _would_create_master_cycle(db, project_id, data.to_item_id):
            raise ReferenceError("Master assignment would create a project cycle")
        _clear_master(db, project_id)

    existing = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == project_id,
            models.ItemReference.from_item_id == data.from_item_id,
            models.ItemReference.to_item_id == data.to_item_id,
            models.ItemReference.relation_kind == canonical_kind,
        )
        .first()
    )
    if existing is not None:
        merged_attrs = dict(existing.attributes or {})
        for k, v in attributes.items():
            if k != "tags":
                merged_attrs[k] = v
        merged_tags = _clean_tags([*relation_tags(existing), *attributes.get("tags", [])])
        if merged_tags or "tags" in merged_attrs or "tags" in attributes:
            merged_attrs["tags"] = merged_tags
        existing.attributes = merged_attrs
        if canonical_kind == link_kinds.KIND_LINK and visible_in_folder and not existing.visible_in_folder:
            existing.visible_in_folder = True
        if revision_label is not None:
            existing.revision_label = revision_label
        if data.is_master:
            existing.is_master = True
        if commit:
            db.commit()
            db.refresh(existing)
        else:
            db.flush()
        return existing

    reference = models.ItemReference(
        context_id=project_id,
        from_item_id=data.from_item_id,
        to_item_id=data.to_item_id,
        relation_kind=canonical_kind,
        visible_in_folder=visible_in_folder,
        stage_name=stage_name,
        revision_label=revision_label,
        is_master=bool(data.is_master),
        attributes=attributes,
    )
    db.add(reference)
    if commit:
        db.commit()
        db.refresh(reference)
    else:
        db.flush()
    return reference


def create_source_reference(
    db: Session,
    project_id: int,
    source_item_id: int,
    *,
    commit: bool = True,
) -> models.ItemReference:
    # Kept as a compatibility shim for older callers. Projects now store a
    # generic link rather than a source relationship.
    return create_reference(
        db,
        schemas.ProjectReferenceCreate(
            from_item_id=project_id,
            to_item_id=source_item_id,
            relation_kind=link_kinds.KIND_USE,
        ),
        context_id=project_id,
        commit=commit,
    )


def list_references(db: Session, project_id: int) -> list[models.ItemReference]:
    _folder_context(db, project_id)
    return (
        db.query(models.ItemReference)
        .filter(models.ItemReference.context_id == project_id)
        .order_by(models.ItemReference.created_at, models.ItemReference.id)
        .all()
    )


def _find_item_version_siblings(
    db: Session,
    item: models.Item,
    context_id: int | None = None,
) -> list[models.Item]:
    info = file_version_info(item.absolute_path)
    target_group = info.get("group")
    if not target_group:
        return [item]

    siblings_map: dict[int, models.Item] = {item.id: item}

    # 1. Physical directory siblings (same vault_id, parent_id, same parent directory)
    item_dir = str(Path(item.absolute_path).parent).replace("\\", "/")
    candidates = (
        db.query(models.Item)
        .filter(
            models.Item.vault_id == item.vault_id,
            models.Item.parent_id == item.parent_id,
        )
        .all()
    )
    for candidate in candidates:
        cand_dir = str(Path(candidate.absolute_path).parent).replace("\\", "/")
        if cand_dir.casefold() == item_dir.casefold():
            cand_info = file_version_info(candidate.absolute_path)
            if cand_info.get("group") == target_group:
                siblings_map[candidate.id] = candidate

    # 2. In project context, also find sibling versions within the project or referenced by the project
    if context_id is not None:
        project_item = db.query(models.ProjectItem).filter(models.ProjectItem.id == context_id).first()
        if project_item:
            # Query items directly parented to the project
            proj_items = (
                db.query(models.Item)
                .filter(models.Item.parent_id == context_id)
                .all()
            )
            for cand in proj_items:
                cand_info = file_version_info(cand.absolute_path)
                if cand_info.get("group") == target_group:
                    siblings_map[cand.id] = cand

            # Subfolders of the project
            subfolders = (
                db.query(models.Item)
                .filter(models.Item.parent_id == context_id, models.Item.type.in_(["collection", "folder"]))
                .all()
            )
            if subfolders:
                sub_items = (
                    db.query(models.Item)
                    .filter(models.Item.parent_id.in_([sf.id for sf in subfolders]))
                    .all()
                )
                for cand in sub_items:
                    cand_info = file_version_info(cand.absolute_path)
                    if cand_info.get("group") == target_group:
                        siblings_map[cand.id] = cand

            # Referenced items in this project
            ref_items = (
                db.query(models.Item)
                .join(models.ItemReference, models.ItemReference.to_item_id == models.Item.id)
                .filter(models.ItemReference.context_id == context_id)
                .all()
            )
            for cand in ref_items:
                cand_info = file_version_info(cand.absolute_path)
                if cand_info.get("group") == target_group:
                    siblings_map[cand.id] = cand

    return list(siblings_map.values()) or [item]


def _is_path_external(path_str: str | None, project_root: Path) -> bool:
    if not path_str:
        return True
    try:
        resolved = Path(path_str).resolve()
        if resolved == project_root or resolved.is_relative_to(project_root):
            return False
    except Exception:
        pass
    try:
        c_str = str(Path(path_str).resolve()).casefold().replace("\\", "/") + "/"
        p_str = str(project_root.resolve()).casefold().replace("\\", "/")
        if not p_str.endswith("/"):
            p_str += "/"
        return not c_str.startswith(p_str)
    except Exception:
        return True


def project_table(db: Session, project_id: int) -> list[dict]:
    """Return one visible row per filename revision group.

    The individual assets and reference rows remain intact. This projection is
    only for consumers that want a compact project table with a version
    selector. References automatically inherit newly created sibling versions.
    """
    from . import crud

    project_item = _folder_context(db, project_id)
    project_root = Path(project_item.absolute_path).resolve()

    references = list_references(db, project_id)
    referenced_map = {ref.to_item_id: ref for ref in references}
    new_refs_created = False

    expanded_refs: list[models.ItemReference] = []
    seen_ref_ids: set[int] = set()

    for reference in references:
        if reference.id in seen_ref_ids:
            continue
        seen_ref_ids.add(reference.id)
        expanded_refs.append(reference)

        item = _item(db, reference.to_item_id)
        siblings = _find_item_version_siblings(db, item, context_id=project_id)
        for sibling in siblings:
            if sibling.id in referenced_map:
                sib_ref = referenced_map[sibling.id]
                if sib_ref.id not in seen_ref_ids:
                    seen_ref_ids.add(sib_ref.id)
                    expanded_refs.append(sib_ref)
            else:
                ref_attrs = dict(reference.attributes or {})
                if sibling.parent_id and sibling.parent_id != project_id:
                    parent = db.query(models.FolderItem).filter(models.FolderItem.id == sibling.parent_id).first()
                    if parent and parent.id != project_id:
                        flabel = getattr(parent, "title", None) or Path(parent.absolute_path).name
                        if flabel:
                            ref_attrs["folder"] = flabel

                sib_ref = create_reference(
                    db,
                    schemas.ProjectReferenceCreate(
                        from_item_id=project_id,
                        to_item_id=sibling.id,
                        relation_kind=reference.relation_kind,
                        stage_name=reference.stage_name,
                        revision_label=reference.revision_label,
                        tags=relation_tags(reference),
                        attributes=ref_attrs,
                    ),
                    context_id=project_id,
                    commit=False,
                )
                referenced_map[sibling.id] = sib_ref
                if sib_ref.id not in seen_ref_ids:
                    seen_ref_ids.add(sib_ref.id)
                    expanded_refs.append(sib_ref)
                new_refs_created = True

    if new_refs_created:
        db.commit()

    # Bulk-load all referenced items in one polymorphic query instead of 2x N+1 crud.get_item() loops.
    from sqlalchemy.orm import selectin_polymorphic, selectinload

    target_ids = list({ref.to_item_id for ref in expanded_refs})
    loaded_items = (
        db.query(models.Item)
        .options(
            selectin_polymorphic(models.Item, crud.ITEM_POLYMORPHIC_TYPES),
            selectinload(models.Item.tags),
        )
        .filter(models.Item.id.in_(target_ids))
        .all()
        if target_ids
        else []
    )
    leaves_map = crud._bulk_load_subtrees(db, loaded_items)
    items_by_id = {
        item.id: crud._populate_item_fields(item, preloaded_leaves=leaves_map.get(item.id))
        for item in loaded_items
    }

    groups: dict[str, list[tuple[models.ItemReference, models.Item, dict]]] = {}
    for reference in expanded_refs:
        item = items_by_id.get(reference.to_item_id) or _item(db, reference.to_item_id)
        info = file_version_info(item.absolute_path)
        groups.setdefault(str(info["group"]), []).append((reference, item, info))

    rows: list[dict] = []
    for group, entries in groups.items():
        def sort_key(entry):
            revision = entry[2].get("revision")
            return (revision is not None, int(revision or 0), entry[1].absolute_path.casefold())

        ordered = sorted(entries, key=sort_key)
        selected = ordered[-1]
        versions = []
        for reference, item, info in ordered:
            rev = info.get("revision")
            base_label = reference.revision_label
            if base_label:
                if rev and not base_label.endswith(f".{rev}"):
                    label = f"{base_label} .{rev}"
                else:
                    label = base_label
            elif rev:
                label = f".{rev}"
            else:
                label = "Original"
            is_ext = _is_path_external(item.absolute_path, project_root)
            versions.append({
                "item": item,
                "reference": _reference_payload(reference),
                "label": str(label),
                "is_external": is_ext,
            })
        sel_item = selected[1]
        sel_is_ext = _is_path_external(sel_item.absolute_path, project_root)
        rows.append({
            "item": sel_item,
            "reference": _reference_payload(selected[0]),
            "version_group": group,
            "is_external": sel_is_ext,
            "versions": versions,
        })
    return rows


def update_reference(
    db: Session,
    context_id: int,
    reference_id: int,
    data: schemas.ProjectReferenceUpdate,
    *,
    commit: bool = True,
) -> models.ItemReference:
    _folder_context(db, context_id)
    reference = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.id == reference_id,
            models.ItemReference.context_id == context_id,
        )
        .first()
    )
    if not reference:
        raise ReferenceError("Reference not found")
    reference.revision_label = _clean_optional_label(data.revision_label, "Revision label")
    if data.tags is not None:
        attributes = dict(reference.attributes)
        attributes["tags"] = _clean_tags(data.tags)
        reference.attributes = attributes
    if commit:
        db.commit()
        db.refresh(reference)
    else:
        db.flush()
    return reference


def delete_reference(db: Session, project_id: int, reference_id: int) -> None:
    reference = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.id == reference_id,
            models.ItemReference.context_id == project_id,
        )
        .first()
    )
    if not reference:
        raise ReferenceError("Reference not found")
    db.delete(reference)
    db.commit()


def set_master(
    db: Session,
    project_id: int,
    reference_id: int,
    *,
    commit: bool = True,
) -> models.ItemReference:
    reference = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.id == reference_id,
            models.ItemReference.context_id == project_id,
        )
        .first()
    )
    if not reference:
        raise ReferenceError("Reference not found")
    if _would_create_master_cycle(db, project_id, reference.to_item_id):
        raise ReferenceError("Master assignment would create a project cycle")
    _clear_master(db, project_id)
    reference.is_master = True
    if commit:
        db.commit()
        db.refresh(reference)
    else:
        db.flush()
    return reference


def integrity_status(item: models.Item) -> str:
    path = Path(item.absolute_path)
    if not path.exists():
        return "missing"
    if not item.file_hash or not path.is_file():
        return "unknown"
    return "verified" if integrity.verify_file_integrity(str(path), item.file_hash) else "modified"


def _profile_component_suggestions(
    profile: profiles.Profile,
    child_by_relative: dict[str, models.Item],
) -> list[profiles.ComponentSuggestion]:
    suggestions = {
        suggestion.relative_path: suggestion
        for suggestion in profiles.suggest_components(profile, child_by_relative)
    }
    if profile.id == "zoom_h4":
        for relative_path, child in child_by_relative.items():
            if child.attributes.get("profile_role") != "mixdown":
                continue
            suggestions[relative_path] = profiles.ComponentSuggestion(
                profile_id=profile.id,
                bundle_id=profile.bundle_id,
                relative_path=relative_path,
                label="mixdown",
                relation_kind=link_kinds.KIND_COMPONENT,
                stage_name="mixdown",
                suggested_master=True,
            )
    return [suggestions[path] for path in child_by_relative if path in suggestions]


def _profile_preview_item(db: Session, folder: models.FolderItem) -> models.Item | None:
    profile_id = folder.attributes.get("profile_id")
    if not profile_id and folder.type == "zoom_h4":
        profile_id = "zoom_h4"
    if not profile_id:
        return None
    profile = profiles.get_profile(profile_id)
    if not profile and profiles.TEMPLATE_DIRECTORY.is_dir():
        profile = profiles.get_profile(profile_id, profiles_dir=profiles.TEMPLATE_DIRECTORY)
    if not profile:
        for child in sorted(folder.children, key=lambda value: value.absolute_path.casefold()):
            if (getattr(child, "attributes", None) or {}).get("profile_role") == "mixdown":
                return child
        return None
    root = Path(folder.absolute_path)
    child_by_relative: dict[str, models.Item] = {}
    for child in folder.children:
        try:
            relative = child.absolute_path and Path(child.absolute_path).relative_to(root).as_posix()
        except ValueError:
            continue
        child_by_relative[relative] = child
    for suggestion in _profile_component_suggestions(profile, child_by_relative):
        if suggestion.suggested_master:
            return child_by_relative.get(suggestion.relative_path)
    return None


def resolve_master(db: Session, project_id: int, _visited: set[int] | None = None) -> dict:
    """Resolve a project's effective preview item without allowing cycles."""
    visited = set(_visited or set())
    if project_id in visited:
        return {"status": "cycle", "project_id": project_id, "trail": sorted(visited)}
    visited.add(project_id)
    _project(db, project_id)
    reference = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == project_id,
            models.ItemReference.is_master.is_(True),
        )
        .first()
    )
    if not reference:
        return {"status": "unset", "project_id": project_id, "trail": sorted(visited)}

    target = _item(db, reference.to_item_id)
    if isinstance(target, models.ProjectItem):
        nested = resolve_master(db, target.id, visited)
        return {
            "status": nested["status"],
            "project_id": project_id,
            "reference": _reference_payload(reference),
            "target_item_id": target.id,
            "resolved_item_id": nested.get("resolved_item_id", target.id),
            "trail": nested.get("trail", sorted(visited)),
        }

    if isinstance(target, models.FolderItem):
        preview = _profile_preview_item(db, target)
        resolved = preview or target
    else:
        resolved = target
    return {
        "status": "resolved",
        "project_id": project_id,
        "reference": _reference_payload(reference),
        "target_item_id": target.id,
        "resolved_item_id": resolved.id,
        "integrity_status": integrity_status(resolved),
        "trail": sorted(visited),
    }


def resolve_item_preview(
    db: Session,
    item_id: int,
    _visited: set[int] | None = None,
) -> models.Item | None:
    """Return the effective playable preview for a project or folder item.

    Projects prefer their resolved master. Folder-like sources prefer the
    profile-designated master and otherwise use their first playable child as
    a useful fallback for the library preview.
    """
    visited = set(_visited or set())
    if item_id in visited:
        return None
    visited.add(item_id)
    item = _item(db, item_id)

    if isinstance(item, models.ProjectItem):
        resolved = resolve_master(db, item.id)
        resolved_id = resolved.get("resolved_item_id")
        if resolved_id and resolved_id != item.id:
            candidate = _item(db, resolved_id)
            if isinstance(candidate, models.ProjectItem):
                return resolve_item_preview(db, candidate.id, visited)
            return candidate if candidate.type in {"audio", "track", "sample", "video"} else None

        # A newly-created project may not have an explicit master yet. Keep
        # the row useful by previewing its first referenced playable source.
        references = list_references(db, item.id)
        for reference in references:
            candidate = _item(db, reference.to_item_id)
            preview = resolve_item_preview(db, candidate.id, visited)
            if preview:
                return preview
        return None

    if isinstance(item, models.FolderItem):
        profile_preview = _profile_preview_item(db, item)
        if profile_preview:
            return profile_preview
        for child in sorted(item.children, key=lambda value: value.absolute_path.casefold()):
            if child.type in {"audio", "track", "sample", "video"}:
                return child
            if isinstance(child, models.FolderItem):
                nested = resolve_item_preview(db, child.id, visited)
                if nested:
                    return nested
        return None

    return item if item.type in {"audio", "track", "sample", "video"} else None


def graph_for_item(db: Session, item_id: int, project_id: int | None = None) -> dict:
    _item(db, item_id)
    query = db.query(models.ItemReference).filter(
        (models.ItemReference.from_item_id == item_id)
        | (models.ItemReference.to_item_id == item_id)
    )
    if project_id is not None:
        _project(db, project_id)
        query = query.filter(models.ItemReference.context_id == project_id)
    references = query.order_by(models.ItemReference.created_at, models.ItemReference.id).all()
    return {
        "item_id": item_id,
        "references": [_reference_payload(reference) for reference in references],
    }


def apply_profile(
    db: Session,
    project_id: int,
    source_item_id: int,
    profile_id: str,
    *,
    mark_suggested_master: bool = False,
) -> list[models.ItemReference]:
    _project(db, project_id)
    source = _item(db, source_item_id)
    source_reference = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.context_id == project_id,
            models.ItemReference.from_item_id == project_id,
            models.ItemReference.to_item_id == source_item_id,
            models.ItemReference.relation_kind == link_kinds.KIND_USE,
        )
        .first()
    )
    if not source_reference:
        raise ReferenceError("Link the folder to the project before applying a profile")
    if not isinstance(source, models.FolderItem):
        raise ReferenceError("Profiles can only interpret folder-like source items")
    profile = profiles.get_profile(profile_id)
    if not profile:
        raise ReferenceError("Profile not found")
    profile_matches = (
        source.type == profile.container_type
        or (profile.container_type == "multitrack" and source.type == "zoom_h4")
        or (profile.container_type in {"collection", "folder"} and source.type in {"collection", "folder"})
    )
    if not profile_matches:
        raise ReferenceError("Profile does not match this source item type")

    root = Path(source.absolute_path)
    child_by_relative: dict[str, models.Item] = {}
    for child in source.children:
        try:
            child_by_relative[Path(child.absolute_path).relative_to(root).as_posix()] = child
        except ValueError:
            continue
    suggestions = _profile_component_suggestions(profile, child_by_relative)
    created: list[models.ItemReference] = []
    for suggestion in suggestions:
        child = child_by_relative.get(suggestion.relative_path)
        if not child:
            continue
        try:
            canon_kind = link_kinds.normalize_relation_kind(suggestion.relation_kind)
        except ValueError:
            canon_kind = suggestion.relation_kind
        existing = (
            db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == project_id,
                models.ItemReference.from_item_id == source.id,
                models.ItemReference.to_item_id == child.id,
                models.ItemReference.relation_kind == canon_kind,
            )
            .first()
        )
        is_master = bool(mark_suggested_master and suggestion.suggested_master)
        attributes = {
            "label": suggestion.label,
            "profile_id": suggestion.profile_id,
            "profile_bundle_id": suggestion.bundle_id,
        }
        if existing:
            existing.attributes = attributes
            if is_master:
                _clear_master(db, project_id)
                existing.is_master = True
            created.append(existing)
            continue
        created.append(
            create_reference(
                db,
                schemas.ProjectReferenceCreate(
                    from_item_id=source.id,
                    to_item_id=child.id,
                    relation_kind=suggestion.relation_kind,
                    stage_name=suggestion.stage_name,
                    is_master=is_master,
                    attributes=attributes,
                ),
                context_id=project_id,
                commit=False,
            )
        )
    db.commit()
    for reference in created:
        db.refresh(reference)
    return created
