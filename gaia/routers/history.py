from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .. import database, history_service

router = APIRouter(tags=["history"])


@router.get("/history/")
def read_history(
    vault_id: int | None = None,
    actor: str | None = None,
    op: str | None = None,
    limit: int = 50,
    db: Session = Depends(database.get_db),
):
    return history_service.list_history(db, vault_id=vault_id, actor=actor, op=op, limit=limit)


@router.post("/history/{op_id}/undo")
def undo_history_entry(
    op_id: int,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        return history_service.undo_op(db, op_id, actor=actor)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/vaults/{vault_id}/structure")
def read_vault_structure(
    vault_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        return history_service.export_vault_structure(db, vault_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
