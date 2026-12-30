from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import crud, database, deletion_service, history_service, link_kinds, media_editor, models, portable_vaults, profiles, project_service, reference_service, schemas


router = APIRouter(prefix="/projects", tags=["projects"])


def _bad_request(exc: Exception):
    if isinstance(exc, portable_vaults.VaultOfflineError):
        raise exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/profiles")
def list_profiles():
    try:
        return [
            {
                "id": profile.id,
                "bundle_id": profile.bundle_id,
                "label": profile.label,
                "description": profile.description,
                "container_type": profile.container_type,
            }
            for profile in profiles.discover_profiles()
        ]
    except profiles.ProfileValidationError as exc:
        _bad_request(exc)


@router.post("/", response_model=schemas.Item)
def create_project(
    req: schemas.ProjectCreateRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        proj = project_service.create_project(
            db,
            req.name,
            req.project_type,
            req.vault_id,
            parent_id=req.parent_id,
            project_kind=req.project_kind,
            editor_engine=req.editor_engine,
        )
        history_service.record_op(
            db,
            op="create_project",
            summary=f"Created project '{proj.title or req.name}'",
            vault_id=proj.vault_id,
            actor=history_service.actor_from_request(request),
            after={"project_id": proj.id, "title": proj.title, "editor_engine": getattr(proj, "editor_engine", None)},
        )
        return proj
    except (ValueError, OSError) as exc:
        _bad_request(exc)


@router.post("/from-items", response_model=list[schemas.Item])
def create_projects_from_items(
    req: schemas.ProjectFromItemsRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return project_service.create_from_items(
            db,
            req.item_ids,
            req.mode,
            req.name,
            req.project_type,
            req.vault_id,
            req.move_files,
            req.move_item_ids,
            parent_id=req.parent_id,
            project_kind=req.project_kind,
            editor_engine=req.editor_engine,
            initial_session=req.initial_session,
        )
    except (ValueError, OSError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/items", response_model=schemas.Item)
def add_items_to_project(
    project_id: int,
    req: schemas.ProjectAddItemsRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return project_service.add_items(db, project_id, req.item_ids)
    except (ValueError, OSError) as exc:
        _bad_request(exc)


@router.get("/{project_id}/table", response_model=list[schemas.ProjectTableRow])
def get_project_table(project_id: int, db: Session = Depends(database.get_db)):
    try:
        return reference_service.project_table(db, project_id)
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/links", response_model=schemas.Item)
@router.post("/{project_id}/sources", response_model=schemas.Item, include_in_schema=False)
def add_links_to_project(
    project_id: int,
    req: schemas.ProjectAddItemsRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return project_service.add_items(db, project_id, req.item_ids)
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/adopt-orphans")
def adopt_project_orphans(project_id: int, db: Session = Depends(database.get_db)):
    try:
        return project_service.adopt_orphans(db, project_id)
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/files", response_model=schemas.Item)
def add_files_to_project(
    project_id: int,
    req: schemas.ProjectAddPathsRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return project_service.add_paths(db, project_id, req.source_paths)
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.get("/{project_id}/editor-state")
def get_project_editor_state(
    project_id: int,
    target_id: str | None = None,
    db: Session = Depends(database.get_db),
):
    try:
        return media_editor.read_project_editor_state(db, project_id, target_id=target_id)
    except ValueError as exc:
        _bad_request(exc)


@router.put("/{project_id}/editor-state")
def put_project_editor_state(
    project_id: int,
    req: schemas.MediaEditorState,
    db: Session = Depends(database.get_db),
):
    try:
        return media_editor.save_project_editor_state(db, project_id, req)
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.get("/{project_id}/referenced-items", response_model=list[schemas.Item])
def get_project_referenced_items(project_id: int, db: Session = Depends(database.get_db)):
    try:
        references = reference_service.list_references(db, project_id)
        items = []
        seen_ids = set()
        for reference in references:
            if reference.to_item_id in seen_ids:
                continue
            item = db.query(models.Item).filter(models.Item.id == reference.to_item_id).first()
            if not item:
                continue
            seen_ids.add(item.id)
            items.append(crud.get_item(db, item.id))
        return items
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.get("/{project_id}/references", response_model=list[schemas.ItemReference])
def get_project_references(project_id: int, db: Session = Depends(database.get_db)):
    try:
        return reference_service.list_references(db, project_id)
    except reference_service.ReferenceError as exc:
        _bad_request(exc)


@router.post("/{project_id}/references", response_model=schemas.ItemReference)
def create_project_reference(
    project_id: int,
    req: schemas.ProjectReferenceCreate,
    db: Session = Depends(database.get_db),
):
    try:
        proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
        folder = proj or db.query(models.FolderItem).filter(models.FolderItem.id == project_id).first()
        if proj:
            portable_vaults.ensure_vault_online(db, proj.vault_id)
        reference = reference_service.create_reference(db, req, context_id=project_id, commit=False)
        if proj is not None and proj.storage_mode == "managed":
            project_service.sync_project_manifest(db, project_id, commit=False)
        elif folder is not None and link_kinds.is_visible_membership(reference):
            folder.content_count = project_service._count_folder_contents(db, folder.id, None, None)
        db.commit()
        db.refresh(reference)
        if proj is not None:
            portable_vaults.sync_after_mutation(db, proj.vault_id)
        return reference
    except crud.ConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Reference conflict: {exc.orig}") from exc
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        db.rollback()
        _bad_request(exc)


@router.patch("/{project_id}/references/{reference_id}", response_model=schemas.ItemReference)
def update_project_reference(
    project_id: int,
    reference_id: int,
    req: schemas.ProjectReferenceUpdate,
    db: Session = Depends(database.get_db),
):
    try:
        proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
        if proj:
            portable_vaults.ensure_vault_online(db, proj.vault_id)
        reference = reference_service.update_reference(db, project_id, reference_id, req, commit=False)
        if proj is not None and proj.storage_mode == "managed":
            project_service.sync_project_manifest(db, project_id, commit=False)
        db.commit()
        db.refresh(reference)
        if proj is not None:
            portable_vaults.sync_after_mutation(db, proj.vault_id)
        return reference
    except crud.ConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Reference conflict: {exc.orig}") from exc
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        db.rollback()
        _bad_request(exc)


@router.delete("/{project_id}/references/{reference_id}")
def remove_project_reference(
    project_id: int,
    reference_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        deletion_service.delete_entries(
            db,
            [
                schemas.ProjectReferenceDeleteLocator(
                    project_id=project_id,
                    reference_id=reference_id,
                )
            ],
        )
        return {"status": "deleted", "id": reference_id}
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/references/{reference_id}/master", response_model=schemas.ItemReference)
def set_project_master(
    project_id: int,
    reference_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
        if proj:
            portable_vaults.ensure_vault_online(db, proj.vault_id)
        reference = reference_service.set_master(db, project_id, reference_id, commit=False)
        if proj is not None and proj.storage_mode == "managed":
            project_service.sync_project_manifest(db, project_id, commit=False)
        db.commit()
        db.refresh(reference)
        if proj is not None:
            portable_vaults.sync_after_mutation(db, proj.vault_id)
        return reference
    except crud.ConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Reference conflict: {exc.orig}") from exc
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        db.rollback()
        _bad_request(exc)


@router.get("/{project_id}/master")
def get_project_master(project_id: int, db: Session = Depends(database.get_db)):
    try:
        return reference_service.resolve_master(db, project_id)
    except reference_service.ReferenceError as exc:
        _bad_request(exc)


@router.get("/{project_id}/graph/{item_id}")
def get_project_graph(
    project_id: int,
    item_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        return reference_service.graph_for_item(db, item_id, project_id)
    except reference_service.ReferenceError as exc:
        _bad_request(exc)


@router.post("/{project_id}/profiles", response_model=list[schemas.ItemReference])
def apply_project_profile(
    project_id: int,
    req: schemas.ProjectProfileApplyRequest,
    db: Session = Depends(database.get_db),
):
    try:
        references = reference_service.apply_profile(
            db,
            project_id,
            req.source_item_id,
            req.profile_id,
            mark_suggested_master=req.mark_suggested_master,
        )
        project_service.sync_project_manifest(db, project_id)
        return references
    except (reference_service.ReferenceError, profiles.ProfileValidationError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/derived", response_model=schemas.ProjectDerivedPathResult)
def register_project_derived_file(
    project_id: int,
    req: schemas.ProjectDerivedPathRequest,
    db: Session = Depends(database.get_db),
):
    try:
        artifact, reference = project_service.register_derived_path(db, project_id, req)
        return {
            "item": schemas.Item.model_validate(artifact),
            "reference": schemas.ItemReference.model_validate(reference),
        }
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)


@router.post("/{project_id}/manifest")
def sync_project_manifest(project_id: int, db: Session = Depends(database.get_db)):
    try:
        result = project_service.sync_project_manifest(db, project_id)
        return {
            "manifest": result["manifest"],
            "removed_markdown": result["removed_markdown"],
        }
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        _bad_request(exc)
