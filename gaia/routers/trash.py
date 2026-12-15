from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import database, history_service, portable_vaults, trash_service

router = APIRouter(prefix="/trash", tags=["trash"])


class TrashItemsRequest(BaseModel):
    item_ids: list[int] = Field(default_factory=list)


@router.get("/")
def list_trash(
    vault_id: int | None = None,
    db: Session = Depends(database.get_db),
):
    return trash_service.list_trash(db, vault_id=vault_id)


@router.post("/items")
def move_items_to_trash(
    req: TrashItemsRequest,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return trash_service.trash_items(db, req.item_ids, actor=actor)
    except portable_vaults.VaultOfflineError:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{trash_id}/restore")
def restore_trash_item(
    trash_id: int,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return trash_service.restore_trash_entry(db, trash_id, actor=actor)
    except portable_vaults.VaultOfflineError:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{trash_id}")
def purge_trash_item(
    trash_id: int,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return trash_service.purge_trash_entry(db, trash_id, actor=actor)
    except portable_vaults.VaultOfflineError:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/empty")
def empty_trash(
    request: Request,
    vault_id: int | None = None,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return trash_service.empty_trash(db, vault_id=vault_id, actor=actor)
    except portable_vaults.VaultOfflineError:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
