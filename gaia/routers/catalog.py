"""Fast catalog snapshot, incremental delta, FTS5 search, and SSE push endpoints."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import catalog, crud, database, history_service, portable_vaults

router = APIRouter(prefix="/catalog", tags=["catalog"])


class CatalogBatchRequest(BaseModel):
    operations: list[dict[str, Any]] = Field(default_factory=list)
    dry_run: bool = False
    actor: str | None = None


@router.get("/snapshot")
def read_catalog_snapshot(
    request: Request,
    vault_id: int | None = None,
    vault_preview: str | None = None,
    db: Session = Depends(database.get_db),
):
    """Serve the compact columnar catalog snapshot (pre-gzipped & ETag-validated in RAM)."""
    if vault_preview is not None and vault_preview not in {"quick", "lazy", "hidden"}:
        raise HTTPException(status_code=400, detail="Vault preview must be quick, lazy, or hidden")

    portable_vaults.discover_ssd_portable_vaults(db)

    accept_encoding = (request.headers.get("accept-encoding") or "").lower()
    want_gzip = "gzip" in accept_encoding

    rev, body, is_gzipped = catalog.get_snapshot_payload(
        db,
        vault_id=vault_id,
        vault_preview=vault_preview,
        accept_gzip=want_gzip,
    )
    etag = f'"rev-{rev}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "X-Gaia-Rev": str(rev),
    }
    if is_gzipped:
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/delta")
def read_catalog_delta(
    since_rev: int = 0,
    vault_id: int | None = None,
    vault_preview: str | None = None,
    db: Session = Depends(database.get_db),
):
    """Return incremental changes since `since_rev` (or `full_reload: true`)."""
    if vault_preview is not None and vault_preview not in {"quick", "lazy", "hidden"}:
        raise HTTPException(status_code=400, detail="Vault preview must be quick, lazy, or hidden")
    portable_vaults.discover_ssd_portable_vaults(db, refresh_volumes=True)
    return catalog.get_catalog_delta(
        db,
        since_rev=since_rev,
        vault_id=vault_id,
        vault_preview=vault_preview,
    )


@router.get("/search")
def search_catalog(
    q: str = "",
    vault_id: int | None = None,
    vault_preview: str | None = None,
    limit: int = 500,
    db: Session = Depends(database.get_db),
):
    """FTS5-backed sub-3ms server search returning matched item IDs and root ancestor IDs."""
    if vault_preview is not None and vault_preview not in {"quick", "lazy", "hidden"}:
        raise HTTPException(status_code=400, detail="Vault preview must be quick, lazy, or hidden")
    matched_ids, root_ids = catalog.search_fts_item_ids(
        db,
        q,
        vault_id=vault_id,
        vault_preview=vault_preview,
        limit=limit,
    )
    return {
        "query": q,
        "item_ids": matched_ids,
        "root_ids": root_ids,
        "count": len(matched_ids),
    }


@router.get("/query")
def query_catalog_endpoint(
    vault_id: int | None = None,
    parent_id: int | None = None,
    root_only: bool = False,
    subtree_of: int | None = None,
    q: str = "",
    type: str | None = None,
    tag: str | None = None,
    any_tag: str | None = None,
    exclude_tag: str | None = None,
    untagged: bool = False,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    key: str | None = None,
    is_loop: bool | None = None,
    storage_mode: str | None = None,
    availability: str | None = None,
    ext: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    duplicates: bool = False,
    sort: str = "path",
    order: str = "asc",
    limit: int = 50,
    offset: int = 0,
    fields: str = "compact",
    db: Session = Depends(database.get_db),
):
    """Zero-ORM filtered catalog query returning compact items + pagination metadata."""
    return catalog.query_catalog(
        db,
        vault_id=vault_id,
        parent_id=parent_id,
        root_only=root_only,
        subtree_of=subtree_of,
        q=q,
        item_types=type,
        tags=tag,
        any_tags=any_tag,
        exclude_tags=exclude_tag,
        untagged=untagged,
        bpm_min=bpm_min,
        bpm_max=bpm_max,
        key=key,
        is_loop=is_loop,
        storage_mode=storage_mode,
        availability=availability,
        ext=ext,
        min_size=min_size,
        max_size=max_size,
        duplicates=duplicates,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
        fields=fields,
    )


@router.get("/tree")
def read_catalog_tree(
    vault_id: int | None = None,
    root_item_id: int | None = None,
    depth: int = 3,
    db: Session = Depends(database.get_db),
):
    """Return compact folder hierarchy with item counts and type breakdowns."""
    try:
        return catalog.build_catalog_tree(db, vault_id=vault_id, root_item_id=root_item_id, depth=depth)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/batch")
def run_catalog_batch(
    req: CatalogBatchRequest,
    request: Request,
    db: Session = Depends(database.get_db),
):
    """Validate and execute a multi-step folder/metadata routine atomically."""
    actor = history_service.actor_from_request(request, fallback=req.actor or "cli")
    try:
        return catalog.execute_batch(db, req.operations, dry_run=req.dry_run, actor=actor)
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict during batch: {exc.orig}") from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/notify")
def notify_catalog_change(db: Session = Depends(database.get_db)):
    """Force-refresh in-memory snapshot cache and push SSE rev if external DB writes occurred."""
    raw_conn = catalog.unwrap_raw_connection(db)
    db_key = catalog.catalog_runtime.ensure_schema(raw_conn)
    rev = catalog.get_library_rev(raw_conn)
    catalog.catalog_runtime.invalidate_db(db_key, rev)
    return {"rev": rev}


@router.get("/events")
async def stream_catalog_events(request: Request):
    """Server-Sent Events stream pushing library revision ticks and activity events."""
    loop = asyncio.get_running_loop()
    queue = catalog.catalog_runtime.subscribe(loop)

    async def _event_generator():
        try:
            with database.SessionLocal() as db:
                raw_conn = catalog.unwrap_raw_connection(db)
                db_key = catalog.catalog_runtime.ensure_schema(raw_conn)
                last_rev = catalog.get_library_rev(raw_conn)
            yield f"event: rev\ndata: {json.dumps({'rev': last_rev})}\n\n"
            last_keepalive = time.monotonic()

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event_type, payload = await asyncio.wait_for(queue.get(), timeout=2.5)
                    if event_type == "rev":
                        last_rev = int(payload.get("rev") or last_rev)
                    yield f"event: {event_type}\ndata: {json.dumps(payload, default=str)}\n\n"
                except asyncio.TimeoutError:
                    try:
                        with database.SessionLocal() as db:
                            raw_conn = catalog.unwrap_raw_connection(db)
                            db_rev = catalog.get_library_rev(raw_conn)
                        if db_rev != last_rev:
                            last_rev = db_rev
                            catalog.catalog_runtime.invalidate_db(db_key, db_rev)
                            yield f"event: rev\ndata: {json.dumps({'rev': db_rev})}\n\n"
                    except Exception:
                        pass
                    now = time.monotonic()
                    if now - last_keepalive >= 25.0:
                        last_keepalive = now
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            catalog.catalog_runtime.unsubscribe(loop, queue)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
