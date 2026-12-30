"""Decoupled editor session, checkpoint, engine registry, and non-destructive export API."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import soundfile as sf
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.realtime_host import RealtimeAudioHost
from .. import catalog, crud, database, graph_builder, history_service, models, portable_vaults, project_manifest, project_service, schemas, vaults
from ..editor import checkpoints, registry, session_service
from ..editor.engines import simple_media, sin_engine
from ..editor.project_locks import project_locks


def _resolve_gaia_project_root(project_id: int | None) -> Path | None:
    if project_id is None:
        return None
    with database.SessionLocal() as db:
        target = catalog.resolve_stream_target(db, int(project_id))
        if target and target.get("absolute_path"):
            return Path(target["absolute_path"])
    return None


def _resolve_gaia_vault_store(project_id: int | None) -> Path | None:
    if project_id is None:
        return None
    with database.SessionLocal() as db:
        proj = crud.get_item(db, int(project_id))
        if proj and getattr(proj, "vault_id", None):
            v = vaults.get_vault(db, proj.vault_id)
            if v is not None:
                return vaults.vault_store(v).resolve()
    return None


def _resolve_gaia_item_path(item_id: int) -> str | None:
    with database.SessionLocal() as db:
        target = catalog.resolve_stream_target(db, int(item_id))
        if target and target.get("availability") == "ready" and target.get("absolute_path"):
            return str(target["absolute_path"])
    return None


def _build_gain_chain(pre_gain_db: float, volume: float, muted: bool) -> list[dict]:
    vol = max(0.0, min(1.0, float(1.0 if volume is None else volume)))
    pre = float(pre_gain_db or 0.0)
    return [
        {"id": "pre", "name": "Pre-Gain", "type": "gain", "enabled": True, "params": {"gain": 10.0 ** (pre / 20.0)}},
        {"id": "fader", "name": "Fader", "type": "gain", "enabled": True, "params": {"gain": vol}},
        {"id": "mute", "name": "Mute", "type": "gain", "enabled": bool(muted), "params": {"gain": 0.0}},
    ]


def _resolve_gaia_item_preview(item_id: int) -> dict | None:
    with database.SessionLocal() as db:
        item = crud.get_item(db, int(item_id))
        if not item:
            return None
        avail = getattr(item, "availability", None)
        if avail not in {"ready", "available", None, ""}:
            return None

        owning_proj = project_service._find_owning_project(db, item)
        proj_root = Path(owning_proj.absolute_path).resolve() if owning_proj else None
        v_store = None
        if getattr(item, "vault_id", None):
            v = vaults.get_vault(db, item.vault_id)
            if v is not None:
                v_store = vaults.vault_store(v).resolve()

        t_state = None
        if owning_proj is not None:
            stored = project_manifest.read_project_session(owning_proj)
            if isinstance(stored, dict) and stored.get("engine") == "simple_media":
                targets_map = (stored.get("data") or {}).get("targets") or {}
                if isinstance(targets_map, dict):
                    cand = targets_map.get(f"item:{item.id}")
                    if isinstance(cand, dict):
                        t_state = cand

        if isinstance(item, models.MultitrackItem):
            desc = simple_media._describe_multitrack_target(item)
            raw_graph = desc.get("realtime_graph")
            if not isinstance(raw_graph, dict):
                return None
            graph = copy.deepcopy(raw_graph)
            if t_state:
                total_frames = int(desc.get("frames") or 0)
                crop_start, crop_end = 0.0, 1.0
                if total_frames > 0:
                    sf_val = t_state.get("main_start_frame")
                    ef_val = t_state.get("main_end_frame")
                    if sf_val is not None or ef_val is not None:
                        cs = max(0.0, min(1.0, float(sf_val or 0) / float(total_frames)))
                        ce = max(0.0, min(1.0, float(total_frames if ef_val is None else ef_val) / float(total_frames)))
                        if ce > cs:
                            crop_start, crop_end = cs, ce
                layers = t_state.get("layers") or []
                by_layer_id = {
                    int(l["item_id"]): l
                    for l in layers
                    if isinstance(l, dict) and l.get("item_id") is not None
                }
                any_solo = any(bool(l.get("solo")) for l in by_layer_id.values())
                for node in graph.get("nodes") or []:
                    if not isinstance(node, dict):
                        continue
                    props = node.setdefault("properties", {})
                    nid = str(node.get("id") or "")
                    if node.get("type") == "sample":
                        props["crop_start"] = crop_start
                        props["crop_end"] = crop_end
                    elif nid.startswith("ch-"):
                        try:
                            stem_id = int(nid[3:])
                        except ValueError:
                            continue
                        lstate = by_layer_id.get(stem_id)
                        if lstate is not None:
                            eff_muted = (not bool(lstate.get("solo"))) if any_solo else bool(lstate.get("muted", False))
                            props["chain"] = _build_gain_chain(
                                float(lstate.get("pre_gain_db") or 0.0),
                                float(1.0 if lstate.get("volume") is None else lstate["volume"]),
                                eff_muted,
                            )
                    elif nid == "master":
                        props["chain"] = _build_gain_chain(
                            float(t_state.get("pre_gain_db") or 0.0),
                            float(1.0 if t_state.get("volume") is None else t_state["volume"]),
                            False,
                        )
            return {
                "kind": "canonical",
                "graph": graph,
                "project_id": owning_proj.id if owning_proj else None,
                "project_root": proj_root,
                "vault_store": v_store,
            }

        if item.type in {"audio", "sample", "track"}:
            p = Path(item.absolute_path).resolve()
            if not p.is_file():
                return None
            pre_gain_db = 0.0
            volume = 1.0
            crop_start = 0.0
            crop_end = 1.0
            if t_state:
                pre_gain_db = float(t_state.get("pre_gain_db") or 0.0)
                volume = float(1.0 if t_state.get("volume") is None else t_state["volume"])
                sf_val = t_state.get("main_start_frame")
                ef_val = t_state.get("main_end_frame")
                if sf_val is not None or ef_val is not None:
                    try:
                        from core import virtual_cut
                        if virtual_cut.is_virtual_cut_path(p):
                            total_frames = int(virtual_cut.cut_metadata(p)["frames"])
                        else:
                            total_frames = int(sf.info(str(p)).frames)
                    except Exception:
                        total_frames = 0
                    if total_frames > 0:
                        cs = max(0.0, min(1.0, float(sf_val or 0) / float(total_frames)))
                        ce = max(0.0, min(1.0, float(total_frames if ef_val is None else ef_val) / float(total_frames)))
                        if ce > cs:
                            crop_start, crop_end = cs, ce
            return {
                "kind": "file",
                "filepath": str(p),
                "pre_gain_db": pre_gain_db,
                "volume": volume,
                "crop_start": crop_start,
                "crop_end": crop_end,
            }
    return None


def _resolve_gaia_vault_store_by_uid(vault_uid: str) -> Path | None:
    if not vault_uid:
        return None
    with database.SessionLocal() as db:
        v = db.query(models.Vault).filter(models.Vault.vault_uid == vault_uid).first()
        if v is not None:
            return vaults.vault_store(v).resolve()
    return None


from core import virtual_cut as _virtual_cut_mod
_virtual_cut_mod.register_vault_store_resolver(_resolve_gaia_vault_store_by_uid)

gaia_realtime_host = RealtimeAudioHost(
    name="gaia",
    project_root_resolver=_resolve_gaia_project_root,
    vault_store_resolver=_resolve_gaia_vault_store,
    item_path_resolver=_resolve_gaia_item_path,
    item_preview_resolver=_resolve_gaia_item_preview,
    include_scope=False,
)


class GraphAddItemRequest(BaseModel):
    item_id: int
    crop_start: float = 0.0
    crop_end: float = 1.0
    pre_gain_db: float = 0.0
    volume: float = 1.0
    muted: bool = False
    cuts: list[dict] | None = None
    layers: list[dict] | None = None


class ProjectLockRequest(BaseModel):
    client_id: str
    owner: str = "sin"
    ttl_seconds: float | None = None


router = APIRouter(tags=["editor"])


def _bad_request(exc: Exception):
    if isinstance(exc, portable_vaults.VaultOfflineError):
        raise exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/editor/engines")
def list_editor_engines():
    return registry.registry_payload()


@router.get("/editor/realtime/status")
def realtime_status():
    return gaia_realtime_host.status()


@router.websocket("/editor/realtime/ws")
async def realtime_ws(websocket: WebSocket):
    await gaia_realtime_host.handle_websocket(websocket)


@router.get("/editor/locks")
def list_editor_locks():
    return {"locks": project_locks.list_locks()}


@router.post("/editor/locks/{project_id}/acquire")
def acquire_editor_lock(project_id: int, req: ProjectLockRequest):
    ttl = 15.0 if req.ttl_seconds is None else max(5.0, min(60.0, float(req.ttl_seconds)))
    try:
        return project_locks.acquire(
            project_id,
            req.client_id,
            owner=req.owner,
            ttl_seconds=ttl,
        )
    except ValueError as exc:
        _bad_request(exc)


@router.post("/editor/locks/{project_id}/release")
async def release_editor_lock(
    project_id: int,
    request: Request,
    client_id: str | None = None,
):
    resolved_client_id = (client_id or "").strip()
    if not resolved_client_id:
        raw_body = (await request.body()).decode("utf-8", errors="ignore").strip()
        if raw_body:
            if raw_body.startswith("{"):
                try:
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict):
                        resolved_client_id = str(parsed.get("client_id") or "").strip()
                except Exception:
                    resolved_client_id = ""
            else:
                resolved_client_id = raw_body
    if not resolved_client_id:
        raise HTTPException(status_code=400, detail="client_id is required")
    return project_locks.release(project_id, resolved_client_id)


@router.get("/editor/locks/events")
async def stream_editor_lock_events(request: Request):
    loop = asyncio.get_running_loop()
    queue = project_locks.subscribe(loop)

    async def _event_generator():
        try:
            yield f"event: locks\ndata: {json.dumps({'locks': project_locks.list_locks()})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    snapshot = await asyncio.wait_for(queue.get(), timeout=3.0)
                    yield f"event: locks\ndata: {json.dumps({'locks': snapshot})}\n\n"
                except asyncio.TimeoutError:
                    expired_snapshot = project_locks.prune_and_notify()
                    if expired_snapshot is not None:
                        yield f"event: locks\ndata: {json.dumps({'locks': expired_snapshot})}\n\n"
                    else:
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            project_locks.unsubscribe(loop, queue)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/editor/sessions/{item_id}")
def open_editor_session(
    item_id: int,
    target_id: str | None = None,
    ephemeral: bool = False,
    db: Session = Depends(database.get_db),
):
    try:
        return session_service.open_session(db, item_id, target_id=target_id, force_ephemeral=ephemeral)
    except ValueError as exc:
        _bad_request(exc)


@router.put("/projects/{project_id}/editor-session")
def save_project_editor_session(
    project_id: int,
    req: schemas.ProjectSessionSaveRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    editor_origin = ""
    if request is not None:
        editor_origin = (request.headers.get("x-gaia-editor-origin") or "").strip().lower()
        if editor_origin == "gaia-drawer" and project_locks.is_locked(project_id):
            raise HTTPException(status_code=423, detail="Project is currently open in SIN Editor")
    try:
        source = "gaia_drawer" if editor_origin == "gaia-drawer" else "sin"
        return session_service.save_project_session(
            db,
            project_id,
            req.engine,
            req.data,
            history_meta=req.history,
            source=source,
        )
    except ValueError as exc:
        _bad_request(exc)


@router.get("/projects/{project_id}/checkpoints")
def list_project_checkpoints(project_id: int, db: Session = Depends(database.get_db)):
    try:
        return {"project_id": project_id, "checkpoints": checkpoints.list_checkpoints(db, project_id)}
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/checkpoints")
def create_project_checkpoint(
    project_id: int,
    req: schemas.ProjectCheckpointCreateRequest = schemas.ProjectCheckpointCreateRequest(),
    db: Session = Depends(database.get_db),
):
    try:
        entry = checkpoints.create_checkpoint(db, project_id, req.label)
        return {"status": "created", "checkpoint": entry}
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/checkpoints/{checkpoint_id}/restore")
def restore_project_checkpoint(
    project_id: int,
    checkpoint_id: str,
    db: Session = Depends(database.get_db),
):
    try:
        result = checkpoints.restore_checkpoint(db, project_id, checkpoint_id)
        return {"status": "restored", **result}
    except ValueError as exc:
        _bad_request(exc)


@router.delete("/projects/{project_id}/checkpoints/{checkpoint_id}")
def delete_project_checkpoint(
    project_id: int,
    checkpoint_id: str,
    db: Session = Depends(database.get_db),
):
    try:
        remaining = checkpoints.delete_checkpoint(db, project_id, checkpoint_id)
        return {"status": "deleted", "checkpoints": remaining}
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/graph/add-item")
def add_item_to_project_graph(
    project_id: int,
    req: GraphAddItemRequest,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="Only SIN projects can load samples into a node graph")
    sample_item = crud.get_item(db, req.item_id)
    if not sample_item:
        raise HTTPException(status_code=404, detail="Item not found")
    portable_vaults.ensure_vault_online(db, sample_item.vault_id)
    try:
        graph_builder.add_sample_to_project_graph(
            db,
            project,
            sample_item,
            crop_start=req.crop_start,
            crop_end=req.crop_end,
            pre_gain_db=req.pre_gain_db,
            volume=req.volume,
            muted=req.muted,
            cuts=req.cuts,
            layers=req.layers,
        )
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return session_service.open_session(db, project_id)
    except ValueError as exc:
        _bad_request(exc)


@router.delete("/projects/{project_id}/graph/channels/{node_id}")
def remove_project_graph_channel(
    project_id: int,
    node_id: str,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="Only SIN projects support graph channel removal")
    try:
        graph_builder.remove_channel_from_project_graph(db, project, node_id)
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return session_service.open_session(db, project_id)
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/graph/reset")
def reset_project_sin_graph(
    project_id: int,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="Only SIN projects support resetting the SIN graph")
    try:
        sin_engine.sin_engine.reset_project_graph(db, project)
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return session_service.open_session(db, project_id)
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/snapshots")
def save_project_sin_snapshot(
    project_id: int,
    request: dict,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="SIN snapshots are only supported on SIN projects")
    snapshot = request.get("snapshot") if isinstance(request, dict) else None
    make_active = bool(request.get("make_active", False)) if isinstance(request, dict) else False
    try:
        data = sin_engine.sin_engine.save_snapshot(db, project, snapshot, make_active=make_active)
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return {
            "status": "ok",
            "snapshots": data.get("snapshots", []),
            "active_snapshot_id": data.get("active_snapshot_id"),
        }
    except ValueError as exc:
        _bad_request(exc)


@router.delete("/projects/{project_id}/snapshots/{snapshot_id}")
def delete_project_sin_snapshot(
    project_id: int,
    snapshot_id: str,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="SIN snapshots are only supported on SIN projects")
    try:
        data = sin_engine.sin_engine.delete_snapshot(db, project, snapshot_id)
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return {
            "status": "ok",
            "snapshots": data.get("snapshots", []),
            "active_snapshot_id": data.get("active_snapshot_id"),
        }
    except ValueError as exc:
        _bad_request(exc)


@router.post("/projects/{project_id}/snapshots/{snapshot_id}/extract")
def extract_project_sin_snapshot(
    project_id: int,
    snapshot_id: str,
    request: dict | None = None,
    db: Session = Depends(database.get_db),
):
    project = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    portable_vaults.ensure_vault_online(db, project.vault_id)
    if getattr(project, "editor_engine", "sin") != "sin":
        raise HTTPException(status_code=400, detail="SIN snapshots are only supported on SIN projects")
    name = request.get("name") if isinstance(request, dict) else None
    try:
        new_project = sin_engine.sin_engine.extract_snapshot_to_project(
            db,
            project,
            snapshot_id,
            name=name,
        )
        return {
            "status": "ok",
            "project": {
                "id": new_project.id,
                "title": getattr(new_project, "title", None),
                "vault_id": new_project.vault_id,
                "parent_id": new_project.parent_id,
                "absolute_path": new_project.absolute_path,
            },
        }
    except ValueError as exc:
        _bad_request(exc)


@router.get("/items/{item_id}/cut-origin")
def read_item_cut_origin(
    item_id: int,
    context_sec: float = 10.0,
    db: Session = Depends(database.get_db),
):
    try:
        return simple_media.get_cut_origin_context(db, item_id, context_sec=context_sec)
    except ValueError as exc:
        _bad_request(exc)


@router.post("/items/{item_id}/recut")
def recut_item_endpoint(
    item_id: int,
    req: schemas.RecutRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        res = simple_media.recut_item(db, item_id, req)
        item_row = crud.get_item(db, item_id)
        history_service.record_op(
            db,
            op="recut",
            summary=f"Recut item #{item_id} ({req.start_frame}..{req.end_frame})",
            vault_id=item_row.vault_id if item_row else None,
            actor=history_service.actor_from_request(request),
            after={"item_id": item_id, "start_frame": req.start_frame, "end_frame": req.end_frame, "mode": req.mode},
        )
        return res
    except ValueError as exc:
        _bad_request(exc)


@router.post("/items/{item_id}/materialize")
def materialize_single_item(
    item_id: int,
    req: schemas.MaterializeRequest = schemas.MaterializeRequest(),
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        res = simple_media.materialize_item(db, item_id, output_format=req.output_format)
        item_row = crud.get_item(db, item_id)
        history_service.record_op(
            db,
            op="materialize",
            summary=f"Materialized virtual cut #{item_id} to {req.output_format}",
            vault_id=item_row.vault_id if item_row else None,
            actor=history_service.actor_from_request(request),
            after={"item_id": item_id, "output_format": req.output_format},
        )
        return res
    except ValueError as exc:
        _bad_request(exc)


@router.post("/items/materialize")
def materialize_batch_items(
    req: schemas.MaterializeRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        res = simple_media.materialize_items(
            db,
            req.item_ids,
            recursive=req.recursive,
            output_format=req.output_format,
            dry_run=req.dry_run,
        )
        if not req.dry_run and int(res.get("count") or 0) > 0:
            history_service.record_op(
                db,
                op="materialize",
                summary=f"Materialized {res.get('count', 0)} virtual cut(s) to {req.output_format}",
                vault_id=None,
                actor=history_service.actor_from_request(request),
                after={"item_ids": list(req.item_ids), "count": res.get("count", 0), "output_format": req.output_format},
            )
        return res
    except ValueError as exc:
        _bad_request(exc)


@router.post("/editor/export/conflicts")
def check_export_conflicts(
    req: schemas.MediaExportRequest,
    db: Session = Depends(database.get_db),
):
    try:
        return {"conflicts": simple_media.export_conflicts(db, req)}
    except ValueError as exc:
        _bad_request(exc)


@router.post("/editor/export")
def start_media_export(
    req: schemas.MediaExportRequest,
    db: Session = Depends(database.get_db),
):
    try:
        source, descriptor = simple_media._resolve_export_source(db, req)
        simple_media._plan_export_outputs(db, source, descriptor, req)
        return simple_media.export_job_manager.create(req)
    except ValueError as exc:
        _bad_request(exc)


@router.get("/vaults/{vault_id}/folders")
def list_vault_export_folders(vault_id: int, db: Session = Depends(database.get_db)):
    vault = vaults.get_vault(db, vault_id)
    if not vault:
        raise HTTPException(status_code=404, detail="Vault not found")
    store = vaults.vault_store(vault).resolve()
    folders = (
        db.query(models.FolderItem)
        .filter(
            models.FolderItem.vault_id == vault.id,
            models.FolderItem.type == "folder",
            models.FolderItem.storage_mode == "managed",
        )
        .order_by(models.FolderItem.absolute_path.asc())
        .all()
    )
    items = []
    for folder in folders:
        if project_service._find_owning_project(db, folder) is not None:
            continue
        if (getattr(folder, "attributes", None) or {}).get("profile_id") == "sample_pack":
            continue
        folder_path = Path(folder.absolute_path).resolve()
        try:
            rel = folder_path.relative_to(store).as_posix()
        except ValueError:
            continue
        items.append({
            "id": folder.id,
            "title": folder.title or folder_path.name,
            "relative_path": rel,
        })
    return {"vault_id": vault.id, "folders": items}
