from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import crud, database, disk_guard, history_service, link_service, portable_vaults, reference_service, schemas

router = APIRouter(tags=["links"])


@router.post("/links")
def create_links_endpoint(
    req: schemas.LinkBatchCreateRequest,
    request: Request = None,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return link_service.create_links(db, req.links, actor=actor)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except crud.ConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Link conflict: {exc.orig}") from exc
    except (reference_service.ReferenceError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except disk_guard.MirrorWriteError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except portable_vaults.VaultOfflineError:
        db.rollback()
        raise


@router.post("/links/delete")
def delete_links_endpoint(
    req: schemas.LinkBatchDeleteRequest,
    request: Request = None,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return link_service.delete_links(db, req.reference_ids, actor=actor)
    except disk_guard.MirrorWriteError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/links/{reference_id}")
def delete_single_link_endpoint(
    reference_id: int,
    request: Request = None,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    result = link_service.delete_links(db, [reference_id], actor=actor)
    if result["removed_count"] == 0:
        raise HTTPException(status_code=404, detail=f"Link {reference_id} not found")
    return result


@router.get("/items/resolve")
def resolve_item_by_path_endpoint(
    path: str = Query(...),
    vault_id: Optional[int] = Query(None),
    db: Session = Depends(database.get_db),
):
    resolved = link_service.resolve_item_by_path(db, path=path, vault_id=vault_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail=f"Item not found for path '{path}'")
    return resolved


@router.get("/items/{item_id}/links")
def get_item_links_endpoint(
    item_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        return link_service.get_item_links(db, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/links/propose-exports")
def propose_exports_endpoint(
    req: schemas.ProposeExportsRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return link_service.propose_exports(
            db,
            exports_folder_id=req.exports_folder_id,
            scope_folder_id=req.scope_folder_id,
            vault_id=req.vault_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
