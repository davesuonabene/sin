from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import List

from .. import crud, database, history_service, mirrors, models, portable_vaults, reconciler, schemas, vaults

router = APIRouter(prefix="/vaults", tags=["vaults"])

@router.get("/", response_model=List[schemas.Vault])
def read_vaults(preview: str | None = None, db: Session = Depends(database.get_db)):
    from core import portable_paths

    portable_paths.invalidate_volume_cache()
    records = vaults.get_vaults(db)
    if preview is None:
        return records
    if preview not in {"quick", "lazy", "hidden"}:
        raise HTTPException(status_code=400, detail="Vault preview must be quick, lazy, or hidden")
    return [vault for vault in records if vault.preview == preview]

@router.post("/", response_model=schemas.Vault)
def create_vault(request: schemas.VaultCreate, db: Session = Depends(database.get_db)):
    try:
        return vaults.create_vault(
            db,
            request.name.strip(),
            request.description,
            request.path,
            request.preview,
            mirrors_list=request.mirrors,
            is_portable=request.is_portable,
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@router.post("/attach", response_model=schemas.Vault)
def attach_vault(request: schemas.VaultAttach, db: Session = Depends(database.get_db)):
    try:
        return vaults.attach_vault(
            db,
            request.path,
            name=request.name,
            preview=request.preview,
            is_permanent=request.is_permanent,
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@router.patch("/{vault_id}", response_model=schemas.Vault)
def update_vault(vault_id: int, request: schemas.VaultUpdate, db: Session = Depends(database.get_db)):
    try:
        return vaults.update_vault(
            db,
            vault_id,
            request.name.strip(),
            request.description,
            request.preview,
            is_portable=request.is_portable,
            is_permanent=request.is_permanent,
        )
    except portable_vaults.VaultOfflineError:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{vault_id}/migrate", response_model=schemas.Vault)
def migrate_vault(vault_id: int, request: schemas.VaultMigrate, db: Session = Depends(database.get_db)):
    try:
        return vaults.migrate_vault(db, vault_id, request.path)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{vault_id}/relocate", response_model=schemas.Vault)
def relocate_vault(vault_id: int, request: schemas.VaultRelocate, db: Session = Depends(database.get_db)):
    try:
        return vaults.relocate_vault(db, vault_id, request.path)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{vault_id}/detach", status_code=status.HTTP_204_NO_CONTENT)
def detach_vault(vault_id: int, db: Session = Depends(database.get_db)):
    try:
        vaults.detach_vault(db, vault_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{vault_id}/portable-sync", response_model=schemas.Vault)
def portable_sync_vault(vault_id: int, db: Session = Depends(database.get_db)):
    vault = db.query(models.Vault).filter(models.Vault.id == vault_id).first()
    if not vault:
        raise HTTPException(status_code=404, detail="Vault not found")
    p_res = portable_vaults.reconcile_portable_vault(db, vault)
    if p_res.get("is_portable"):
        if not p_res.get("online"):
            raise portable_vaults.VaultOfflineError(
                f"Portable vault '{vault.name}' is offline — connect '{vault.volume_label or vault.path}' or relocate its path."
            )
        if not p_res.get("synced"):
            portable_vaults.export_portable_vault_manifest(db, vault.id, bump_rev=False)
        db.refresh(vault)
    return vaults._populate(vault)


@router.post("/{vault_id}/portable-cache")
def set_portable_cache(
    vault_id: int,
    request: schemas.VaultPortableCacheRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return portable_vaults.set_portable_vault_permanent(
            db,
            vault_id,
            permanent=bool(request.permanent),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{vault_id}/place-items")
def place_items_in_vault(
    vault_id: int,
    req: schemas.FolderPlacementRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    before_items = [
        {"id": it.id, "parent_id": it.parent_id, "vault_id": it.vault_id}
        for it in db.query(models.Item).filter(models.Item.id.in_(req.item_ids or [])).all()
    ]
    try:
        res = vaults.place_items_in_vault(db, vault_id, req.item_ids, req.mode, source_context_ids=req.source_context_ids)
        after_payload = {"target_vault_id": vault_id, "item_ids": res.get("item_ids", req.item_ids)}
        if req.mode == "reference":
            after_payload["created_item_ids"] = list(res.get("created_item_ids") or [])
        history_service.record_op(
            db,
            op=req.mode,
            summary=f"{req.mode.title()}d {len(req.item_ids)} item(s) to vault root #{vault_id}",
            vault_id=vault_id,
            actor=history_service.actor_from_request(request),
            before={"items": before_items} if req.mode == "move" else {},
            after=after_payload,
        )
        return res
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Conflict placing items in vault: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@router.delete("/{vault_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_vault(
    vault_id: int,
    background_tasks: BackgroundTasks,
    delete_contents: bool = False,
    db: Session = Depends(database.get_db),
):
    try:
        vaults.delete_vault(
            db,
            vault_id,
            delete_contents=delete_contents,
            background_tasks=background_tasks,
        )
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)

@router.get("/{vault_id}/imports", response_model=List[schemas.VaultImportLog])
def read_import_log(vault_id: int, limit: int = 100, db: Session = Depends(database.get_db)):
    if not vaults.get_vault(db, vault_id):
        raise HTTPException(status_code=404, detail="Vault not found")
    return vaults.get_logs(db, vault_id, limit)


@router.get("/sync-status", response_model=schemas.VaultSyncStatus)
def read_all_vaults_sync_status(db: Session = Depends(database.get_db)):
    return reconciler.scan_all_vaults_sync_status(db) if hasattr(reconciler, "scan_all_vaults_sync_status") else reconciler.scan_all_vaults_discrepancies(db)


@router.post("/reconcile", response_model=schemas.VaultReconcileResponse)
def reconcile_all_vaults_endpoint(
    request: schemas.VaultReconcileRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return reconciler.reconcile_all_vaults(db, request)
    except portable_vaults.VaultOfflineError:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{vault_id}/sync-status", response_model=schemas.VaultSyncStatus)
def read_vault_sync_status(vault_id: int, db: Session = Depends(database.get_db)):
    if vault_id <= 0:
        return reconciler.scan_all_vaults_discrepancies(db)
    try:
        return reconciler.scan_vault_discrepancies(db, vault_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{vault_id}/reconcile", response_model=schemas.VaultReconcileResponse)
def reconcile_vault_endpoint(
    vault_id: int,
    request: schemas.VaultReconcileRequest,
    db: Session = Depends(database.get_db),
):
    if vault_id <= 0:
        return reconciler.reconcile_all_vaults(db, request)
    try:
        return reconciler.reconcile_vault(db, vault_id, request)
    except portable_vaults.VaultOfflineError:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{vault_id}/mirrors", response_model=List[schemas.VaultMirrorSummary])
def read_vault_mirrors(vault_id: int, db: Session = Depends(database.get_db)):
    if not vaults.get_vault(db, vault_id):
        raise HTTPException(status_code=404, detail="Vault not found")
    return mirrors.list_vault_mirrors(db, vault_id)


@router.post("/{vault_id}/mirrors", response_model=schemas.VaultMirrorSummary)
def create_vault_mirror(
    vault_id: int,
    request: schemas.VaultMirrorCreate,
    db: Session = Depends(database.get_db),
):
    try:
        return mirrors.create_mirror(db, vault_id, request)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{vault_id}/mirrors/{mirror_id}", response_model=schemas.VaultMirrorSummary)
def update_vault_mirror(
    vault_id: int,
    mirror_id: int,
    request: schemas.VaultMirrorUpdate,
    db: Session = Depends(database.get_db),
):
    try:
        return mirrors.update_mirror(db, vault_id, mirror_id, request)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{vault_id}/mirrors/{mirror_id}")
def delete_vault_mirror(
    vault_id: int,
    mirror_id: int,
    untrack_uncollected: bool = True,
    db: Session = Depends(database.get_db),
):
    try:
        return mirrors.delete_mirror(db, vault_id, mirror_id, untrack_uncollected=untrack_uncollected)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{vault_id}/mirrors/{mirror_id}/sync")
def sync_vault_mirror(
    vault_id: int,
    mirror_id: int,
    db: Session = Depends(database.get_db),
):
    mirror = (
        db.query(models.VaultMirror)
        .filter(
            models.VaultMirror.id == mirror_id,
            models.VaultMirror.vault_id == vault_id,
        )
        .first()
    )
    if not mirror:
        raise HTTPException(status_code=404, detail="Mirror not found")
    try:
        return mirrors.sync_mirror(db, mirror)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

