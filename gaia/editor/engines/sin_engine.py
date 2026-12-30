"""SIN Node Editor engine backend for GAIA audio projects."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
from typing import Any
import uuid

from core import portable_paths
from ermes.py.compiler import compute_auto_layout_positions
from ermes.py.snapshot import SNAPSHOT_FORMAT, apply_snapshot, validate_snapshot
import soundfile as sf
from sqlalchemy import func
from sqlalchemy.orm import Session

from ... import crud, graph_builder, link_kinds, media_editor, models, project_manifest, project_service, reference_service, vaults
from ..base import EditorEngine

AUDIO_TYPES = frozenset({"audio", "track", "sample"})


def empty_sin_graph(bpm: float = 120.0) -> dict[str, Any]:
    """Return a valid master-only sin-graph for an empty SIN project."""
    return {
        "format": "sin-graph",
        "version": 1,
        "settings": {
            "bpm": float(bpm),
            "total_bars": "auto",
            "output": {
                "export_directory": "files/derived",
                "format": "wav",
                "normalize": False,
                "target_peak_db": -1.0,
            },
        },
        "output": "master",
        "nodes": [
            {
                "id": "master",
                "type": "track",
                "role": "master",
                "properties": {
                    "node_name": "Master Output",
                    "total_bars": "auto",
                    "chain": [],
                },
            }
        ],
        "connections": [],
    }


def _project_audio_items(db: Session, project: models.ProjectItem) -> list[models.Item]:
    """Collect distinct audio assets attached to a project via references or children."""
    items: list[models.Item] = []
    seen: set[int] = set()
    for reference in reference_service.list_references(db, project.id):
        item = db.query(models.Item).filter(models.Item.id == reference.to_item_id).first()
        if item and item.type in AUDIO_TYPES and item.id not in seen:
            items.append(item)
            seen.add(item.id)
    for child in sorted(project.children or [], key=lambda value: value.absolute_path.casefold()):
        if child.type in AUDIO_TYPES and child.id not in seen:
            items.append(child)
            seen.add(child.id)
    return items


def _project_multitrack_items(db: Session, project: models.ProjectItem) -> list[models.MultitrackItem]:
    """Collect distinct multitrack / Zoom H4 folders attached to a project."""
    mts: list[models.MultitrackItem] = []
    seen: set[int] = set()
    for reference in reference_service.list_references(db, project.id):
        item = db.query(models.Item).filter(models.Item.id == reference.to_item_id).first()
        if isinstance(item, models.MultitrackItem) and item.id not in seen:
            mts.append(item)
            seen.add(item.id)
    for child in sorted(project.children or [], key=lambda value: value.absolute_path.casefold()):
        if isinstance(child, models.MultitrackItem) and child.id not in seen:
            mts.append(child)
            seen.add(child.id)
    return mts


def _build_portable_context(
    db: Session,
    project: models.ProjectItem,
) -> tuple[Path, Path | None, str | None, dict[str, models.Item]]:
    project_root = Path(project.absolute_path).resolve()
    project_vault = vaults.get_vault(db, project.vault_id) if project.vault_id else None
    project_vault_store = vaults.vault_store(project_vault).resolve() if project_vault else None
    project_vol_label = getattr(project_vault, "volume_label", None) if project_vault else None

    # Populate lazily per resolved path so large vaults (e.g. 90k+ items) never
    # trigger a full-table polymorphic ORM load on every session open.
    vault_item_by_norm: dict[str, models.Item] = {}

    return project_root, project_vault_store, project_vol_label, vault_item_by_norm


def _resolve_portable_path_and_item(
    db: Session,
    raw_path: Any,
    raw_item_id: Any,
    *,
    project: models.ProjectItem,
    project_root: Path,
    project_vault_store: Path | None,
    project_vol_label: str | None,
    vault_item_by_norm: dict[str, models.Item],
) -> tuple[Path | None, models.Item | None]:
    raw_fp = str(raw_path).strip() if isinstance(raw_path, str) and raw_path.strip() else None
    resolved_path: Path | None = None
    if raw_fp:
        cand = portable_paths.resolve_portable_path(
            raw_fp,
            project_root=project_root,
            vault_store=project_vault_store,
            volume_label_hint=project_vol_label,
        )
        if cand is not None and cand.is_file():
            resolved_path = cand.resolve()

    item: models.Item | None = None
    if resolved_path is not None:
        res_str = str(resolved_path)
        norm_res = os.path.normcase(os.path.normpath(res_str))
        item = vault_item_by_norm.get(norm_res)
        if item is None and project.vault_id:
            item = (
                db.query(models.Item)
                .filter(
                    models.Item.vault_id == project.vault_id,
                    models.Item.absolute_path == res_str,
                )
                .first()
            )
            if item is None:
                item = (
                    db.query(models.Item)
                    .filter(
                        models.Item.vault_id == project.vault_id,
                        func.lower(models.Item.absolute_path) == res_str.lower(),
                    )
                    .first()
                )
        if item is None:
            item = crud.get_item_by_path(db, res_str)
        if item is not None:
            vault_item_by_norm[norm_res] = item

    numeric_id: int | None = None
    if raw_item_id is not None:
        try:
            s_id = str(raw_item_id).strip()
            if s_id.isdigit():
                numeric_id = int(s_id)
        except (TypeError, ValueError):
            numeric_id = None

    if item is None and numeric_id is not None:
        cand_item = crud.get_item(db, numeric_id)
        # Guard against cross-DB integer ID collisions: only accept asset_ref if
        # it belongs to this project's vault AND (when filepath is known) matches filename.
        if cand_item is not None and not isinstance(cand_item, models.FolderItem):
            same_vault = cand_item.vault_id == project.vault_id
            name_ok = (not raw_fp) or (Path(cand_item.absolute_path).name == Path(raw_fp).name)
            if same_vault and name_ok:
                item = cand_item

    if isinstance(item, models.FolderItem):
        return resolved_path, None

    if resolved_path is None and item is not None and Path(item.absolute_path).is_file():
        resolved_path = Path(item.absolute_path).resolve()

    return resolved_path, item


def _rebind_portable_nodes_in_list(
    db: Session,
    project: models.ProjectItem,
    nodes: list[Any],
    *,
    project_root: Path,
    project_vault_store: Path | None,
    project_vol_label: str | None,
    vault_item_by_norm: dict[str, models.Item],
) -> None:
    """Rebind portable paths and cross-DB IDs in memory on asset_filter and sample nodes."""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        props = node.get("properties")
        if not isinstance(props, dict):
            continue
        ntype = str(node.get("type") or "")
        nkind = str(props.get("node_type") or "")

        is_pool = ntype in {"asset_filter", "Audio/AssetFilter"} or nkind == "asset_filter" or (
            "selected_items" in props or "output_value" in props
        )
        if is_pool:
            out_val = props.get("output_value")
            if isinstance(out_val, str) and out_val.strip():
                res_out, item_out = _resolve_portable_path_and_item(
                    db,
                    out_val,
                    props.get("output_item_id"),
                    project=project,
                    project_root=project_root,
                    project_vault_store=project_vault_store,
                    project_vol_label=project_vol_label,
                    vault_item_by_norm=vault_item_by_norm,
                )
                if res_out is not None:
                    props["output_value"] = str(res_out)
                if item_out is not None:
                    props["output_item_id"] = int(item_out.id)

            sel_items = props.get("selected_items")
            if isinstance(sel_items, list):
                for sel in sel_items:
                    if not isinstance(sel, dict):
                        continue
                    if sel.get("source") == "inline" or sel.get("is_inline"):
                        continue
                    raw_sel_path = sel.get("absolute_path") or sel.get("filepath") or sel.get("path")
                    res_sel, item_sel = _resolve_portable_path_and_item(
                        db,
                        raw_sel_path,
                        sel.get("id"),
                        project=project,
                        project_root=project_root,
                        project_vault_store=project_vault_store,
                        project_vol_label=project_vol_label,
                        vault_item_by_norm=vault_item_by_norm,
                    )
                    if res_sel is not None:
                        sel_str = str(res_sel)
                        sel["absolute_path"] = sel_str
                        sel["filepath"] = sel_str
                    if item_sel is not None:
                        sel["id"] = int(item_sel.id)
                        sel["vault_id"] = int(item_sel.vault_id)
                        sel["collection_id"] = int(item_sel.parent_id) if item_sel.parent_id is not None else None

        is_sample = ntype in {"sample", "Audio/Sample"} or nkind == "sample"
        if is_sample:
            if ntype == "Audio/Sample":
                raw_fp = props.get("filepath")
                hint_id = props.get("asset_ref") if props.get("asset_ref") is not None else props.get("library_item_id")
                res_fp, item_fp = _resolve_portable_path_and_item(
                    db,
                    raw_fp,
                    hint_id,
                    project=project,
                    project_root=project_root,
                    project_vault_store=project_vault_store,
                    project_vol_label=project_vol_label,
                    vault_item_by_norm=vault_item_by_norm,
                )
                if res_fp is not None:
                    props["filepath"] = str(res_fp)
                if item_fp is not None:
                    props["asset_ref"] = int(item_fp.id)
                    props["library_item_id"] = int(item_fp.id)

            slots = props.get("slots")
            if isinstance(slots, list):
                for slot in slots:
                    if not isinstance(slot, dict):
                        continue
                    slot_fp = slot.get("filepath")
                    if not isinstance(slot_fp, str) or not slot_fp.strip():
                        continue
                    slot_hint = slot.get("library_item_id") if slot.get("library_item_id") is not None else slot.get("asset_ref")
                    res_slot, item_slot = _resolve_portable_path_and_item(
                        db,
                        slot_fp,
                        slot_hint,
                        project=project,
                        project_root=project_root,
                        project_vault_store=project_vault_store,
                        project_vol_label=project_vol_label,
                        vault_item_by_norm=vault_item_by_norm,
                    )
                    if res_slot is not None:
                        slot["filepath"] = str(res_slot)
                    if item_slot is not None:
                        slot["library_item_id"] = int(item_slot.id)
                        slot["asset_ref"] = int(item_slot.id)


def _extract_layers_and_assets(
    db: Session,
    project: models.ProjectItem,
    graph: dict[str, Any],
    *,
    portable_ctx: tuple[Path, Path | None, str | None, dict[str, models.Item]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    nodes = graph.get("nodes") or []
    connections = graph.get("connections") or []
    node_by_id = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("id")}
    downstream: dict[str, str] = {}
    for conn in connections:
        if isinstance(conn, dict) and conn.get("from") and conn.get("to"):
            downstream[str(conn["from"])] = str(conn["to"])

    project_root, project_vault_store, project_vol_label, vault_item_by_norm = (
        portable_ctx if portable_ctx is not None else _build_portable_context(db, project)
    )
    _rebind_portable_nodes_in_list(
        db,
        project,
        nodes,
        project_root=project_root,
        project_vault_store=project_vault_store,
        project_vol_label=project_vol_label,
        vault_item_by_norm=vault_item_by_norm,
    )

    layers: list[dict[str, Any]] = []
    graph_item_ids: set[int] = set()

    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "sample":
            continue
        src_id = str(node.get("id") or "")
        props = dict(node.get("properties") or {})
        asset_ref = props.get("asset_ref")
        if asset_ref is None and src_id.startswith("src-") and src_id[4:].isdigit():
            asset_ref = int(src_id[4:])

        raw_fp = props.get("filepath")
        resolved_path, item = _resolve_portable_path_and_item(
            db,
            raw_fp,
            asset_ref,
            project=project,
            project_root=project_root,
            project_vault_store=project_vault_store,
            project_vol_label=project_vol_label,
            vault_item_by_norm=vault_item_by_norm,
        )
        if item is None and resolved_path is None:
            # Skip invalid folder references if any legacy manifest still carried one
            if raw_fp and asset_ref is not None:
                cand_check = crud.get_item(db, int(asset_ref)) if str(asset_ref).isdigit() else None
                if isinstance(cand_check, models.FolderItem):
                    continue

        frames = None
        sample_rate = None
        channels = None
        duration_seconds = None
        if resolved_path is not None:
            try:
                info = sf.info(str(resolved_path))
                frames = int(info.frames)
                sample_rate = int(info.samplerate)
                channels = int(info.channels)
                duration_seconds = float(info.duration)
            except Exception:
                pass

        ch_id = downstream.get(src_id)
        if not ch_id and src_id.startswith("src-"):
            cand_ch = f"ch-{src_id[4:]}"
            if cand_ch in node_by_id:
                ch_id = cand_ch
        ch_node = node_by_id.get(ch_id) if ch_id else None
        grp_id = downstream.get(ch_id) if ch_id else None
        if grp_id and not grp_id.startswith("grp-"):
            grp_id = None

        pre_gain_db = 0.0
        volume = 1.0
        muted = bool((ch_node or {}).get("properties", {}).get("muted", False) or props.get("muted", False))
        # Read Sample node input staging gain (pre_gain_src_* / post_gain_src_*)
        for mod in list(props.get("chain") or []):
            if not isinstance(mod, dict) or not mod.get("enabled", True):
                continue
            if str(mod.get("type") or "").lower() != "gain":
                continue
            params = mod.get("params") or {}
            if params.get("gain_db") is not None:
                pre_gain_db += float(params["gain_db"])
            elif params.get("gain") is not None:
                g = float(params["gain"])
                pre_gain_db += (-60.0 if g <= 1e-4 else 20.0 * math.log10(g))

        chain = list((ch_node or {}).get("properties", {}).get("chain") or [])
        for mod in chain:
            if not isinstance(mod, dict):
                continue
            mid = str(mod.get("id") or "").lower()
            mtype = str(mod.get("type") or "").lower()
            params = mod.get("params") or {}
            if mid == "mute":
                if bool(mod.get("enabled", False)):
                    muted = True
                continue
            if not mod.get("enabled", True) or mtype != "gain":
                continue
            if mid == "pre" or mid.startswith("pre_gain"):
                if params.get("gain_db") is not None:
                    pre_gain_db += float(params["gain_db"])
                else:
                    g = float(params.get("gain", 1.0) or 1.0)
                    pre_gain_db += (-60.0 if g <= 1e-4 else 20.0 * math.log10(g))
            elif mid == "fader" or mid == "post" or mid.startswith("post_gain"):
                if params.get("gain") is not None:
                    volume *= max(0.0, float(params["gain"]))
                elif params.get("gain_db") is not None:
                    db_v = float(params["gain_db"])
                    volume *= (0.0 if db_v <= -35.9 else 10.0 ** (db_v / 20.0))
        pre_gain_db = round(pre_gain_db, 2)
        volume = round(max(0.0, min(4.0, volume)), 6)

        item_id = item.id if item else (int(asset_ref) if asset_ref is not None else None)
        if item_id is not None:
            graph_item_ids.add(int(item_id))

        # Rebind in-memory node properties (never persisted to disk here) so
        # downstream SIN workspace conversion & /api/library/resolve receive
        # local DB IDs and resolved paths instead of colliding cross-DB Mac IDs.
        node_props = node.get("properties")
        if isinstance(node_props, dict):
            if item is not None:
                node_props["asset_ref"] = int(item.id)
            if resolved_path is not None:
                try:
                    node_props["filepath"] = resolved_path.relative_to(project_root).as_posix()
                except ValueError:
                    node_props["filepath"] = str(resolved_path)

        is_mixdown = bool(item and (item.attributes or {}).get("profile_role") == "mixdown")
        layers.append({
            "src_node_id": src_id,
            "ch_node_id": ch_id,
            "group_node_id": grp_id,
            "item_id": item_id,
            "label": props.get("node_name") or (getattr(item, "title", None) if item else None) or (resolved_path.name if resolved_path else src_id),
            "filename": resolved_path.name if resolved_path else Path(str(props.get("filepath") or src_id)).name,
            "filepath": props.get("filepath"),
            "absolute_path": str(resolved_path) if resolved_path else None,
            "waveform_url": f"/items/{item_id}/waveform" if item_id is not None else None,
            "stream_url": f"/items/{item_id}/stream" if item_id is not None else None,
            "frames": frames,
            "sample_rate": sample_rate,
            "channels": channels,
            "duration_seconds": duration_seconds,
            "crop_start": max(0.0, min(1.0, float(props.get("crop_start", 0.0) or 0.0))),
            "crop_end": max(0.0, min(1.0, float(props.get("crop_end", 1.0) if props.get("crop_end") is not None else 1.0))),
            "pre_gain_db": pre_gain_db,
            "volume": volume,
            "muted": muted,
            "is_mixdown": is_mixdown,
        })

    project_assets: list[dict[str, Any]] = []
    seen_assets: set[int] = set()
    for mt in _project_multitrack_items(db, project):
        stems = media_editor._multitrack_layers(mt)
        stem_ids = {s.id for s in stems}
        in_graph = bool(stem_ids) and stem_ids.issubset(graph_item_ids)
        project_assets.append({
            "id": mt.id,
            "label": getattr(mt, "title", None) or Path(mt.absolute_path).name,
            "type": mt.type,
            "is_multitrack": True,
            "stem_count": len(stems),
            "in_graph": in_graph,
        })
        seen_assets.add(mt.id)
    for item in _project_audio_items(db, project):
        if item.id in seen_assets:
            continue
        project_assets.append({
            "id": item.id,
            "label": getattr(item, "title", None) or Path(item.absolute_path).name,
            "type": item.type,
            "is_multitrack": False,
            "stem_count": 0,
            "in_graph": item.id in graph_item_ids,
        })
        seen_assets.add(item.id)

    return layers, project_assets


def _item_total_frames_and_duration(item: models.Item) -> tuple[int | None, float | None]:
    try:
        info = sf.info(str(Path(item.absolute_path).resolve()))
        return int(info.frames), float(info.duration)
    except Exception:
        return None, None


def _resolve_target_node_id(target_id: str | None) -> tuple[int | None, str | None]:
    if not target_id:
        return None, None
    match = re.fullmatch(r"(?:root|item|stem):(?P<item_id>\d+)", str(target_id).strip())
    if not match:
        return None, None
    item_id = int(match.group("item_id"))
    return item_id, f"src-{item_id}"


class SinEditorEngine(EditorEngine):
    engine_id = "sin"

    def default_session_data(self, db: Session, project: models.ProjectItem) -> dict[str, Any]:
        multitracks = _project_multitrack_items(db, project)
        audio_items = _project_audio_items(db, project)
        if multitracks:
            graph = graph_builder._build_graph_from_items([*multitracks, *audio_items], project=project)
        elif audio_items:
            graph = graph_builder._build_graph_from_items(audio_items, project=project)
        else:
            graph = empty_sin_graph()
        return {
            "graph": graph,
            "workspace": None,
            "snapshots": [],
            "active_snapshot_id": None,
        }

    def reset_project_graph(self, db: Session, project: models.ProjectItem) -> dict[str, Any]:
        """Reset a SIN project's manifest & session to a clean start point.

        Multitrack projects are auto-configured as multitrack SIN graphs (stems -> group -> master,
        Zoom mixdowns muted). Single/loose projects reset to an empty master-only SIN graph so
        wrongly generated legacy graphs do not linger.
        """
        multitracks = _project_multitrack_items(db, project)
        if multitracks:
            graph = graph_builder._build_graph_from_items(multitracks, project=project)
        else:
            graph = empty_sin_graph()

        session_envelope = {
            "engine": self.engine_id,
            "schema_version": 1,
            "data": {
                "graph": graph,
                "workspace": None,
                "snapshots": [],
                "active_snapshot_id": None,
            },
        }
        doc = project_manifest.read_project_manifest(project)
        for stale_key in ("editor", "edits", "checkpoints"):
            doc.pop(stale_key, None)
        doc["version"] = 3
        doc["schema"] = "gaia-project-state"
        doc["project_kind"] = getattr(project, "project_kind", None) or "audio"
        doc["editor_engine"] = self.engine_id
        doc["session"] = session_envelope
        doc["graph"] = graph
        doc["snapshots"] = []
        doc["view"] = {}
        project_manifest.write_project_manifest(project, doc)
        return session_envelope

    def build_session_from_simple_media(
        self,
        db: Session,
        project: models.ProjectItem,
        simple_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Translate an ephemeral simple_media edit into a canonical sin-graph + sin-snapshots."""
        simple_data = dict(simple_data or {})
        raw_targets = simple_data.get("targets")
        target_entries: list[dict[str, Any]] = []
        if isinstance(raw_targets, dict) and raw_targets:
            for tid, entry in raw_targets.items():
                if isinstance(entry, dict):
                    copied = dict(entry)
                    copied.setdefault("target_id", str(tid))
                    target_entries.append(copied)
        elif (
            simple_data.get("item_id") is not None
            or simple_data.get("source_item_id") is not None
            or simple_data.get("target_id") is not None
        ):
            target_entries.append(simple_data)

        item_ids: list[int] = []
        entry_by_item_id: dict[int, dict[str, Any]] = {}
        for entry in target_entries:
            raw_id = entry.get("item_id") if entry.get("item_id") is not None else entry.get("source_item_id")
            if raw_id is None and isinstance(entry.get("target_id"), str):
                parsed_id, _ = _resolve_target_node_id(entry["target_id"])
                raw_id = parsed_id
            if raw_id is None:
                continue
            item_id = int(raw_id)
            if item_id not in entry_by_item_id:
                item_ids.append(item_id)
                entry_by_item_id[item_id] = entry

        items: list[models.Item] = []
        for item_id in item_ids:
            item = crud.get_item(db, item_id)
            if item and (item.type in AUDIO_TYPES or isinstance(item, models.MultitrackItem)):
                items.append(item)

        if not items:
            items = [*_project_multitrack_items(db, project), *_project_audio_items(db, project)]
        if not items:
            return self.default_session_data(db, project)

        graph = graph_builder._build_graph_from_items(items, project=project)
        snapshots: list[dict[str, Any]] = []
        node_by_id = {n["id"]: n for n in graph.get("nodes", []) if isinstance(n, dict) and "id" in n}

        for item in items:
            entry = entry_by_item_id.get(item.id)
            if not entry:
                continue

            if entry.get("normalize"):
                graph.setdefault("settings", {})["output"] = {
                    "normalize": True,
                    "target_peak_db": float(entry.get("target_peak_db", -1.0)),
                }

            if isinstance(item, models.MultitrackItem):
                stems = media_editor._multitrack_layers(item)
                if not stems:
                    continue

                stem_meta: list[tuple[models.Item, int | None, float | None, int]] = []
                for stem in stems:
                    s_frames, s_sec = _item_total_frames_and_duration(stem)
                    s_sr = int(round(s_frames / s_sec)) if (s_frames and s_sec and s_sec > 0) else 44100
                    stem_meta.append((stem, s_frames, s_sec, s_sr))

                common_sr = stem_meta[0][3] if stem_meta else 44100
                valid_secs = [s_sec for _, _, s_sec, _ in stem_meta if s_sec and s_sec > 0]
                common_sec = min(valid_secs) if valid_secs else None

                main_start_sec = entry.get("main_start_sec")
                if main_start_sec is None and entry.get("main_start_frame") is not None and common_sr > 0:
                    main_start_sec = float(entry["main_start_frame"]) / float(common_sr)
                main_end_sec = entry.get("main_end_sec")
                if main_end_sec is None and entry.get("main_end_frame") is not None and common_sr > 0:
                    main_end_sec = float(entry["main_end_frame"]) / float(common_sr)

                raw_layers = entry.get("layers") if isinstance(entry.get("layers"), list) else []
                layer_by_id: dict[int, dict[str, Any]] = {
                    int(l["item_id"]): l
                    for l in raw_layers
                    if isinstance(l, dict) and l.get("item_id") is not None
                }
                any_solo = any(bool(l.get("solo")) for l in layer_by_id.values())
                default_muted_ids = graph_builder._default_muted_ids_for_multitrack(stems)

                global_pre_db = float(entry.get("pre_gain_db") or 0.0)
                global_vol = max(0.0, min(1.0, float(entry.get("volume", 1.0) if entry.get("volume") is not None else 1.0)))
                grp_node = node_by_id.get(f"grp-{item.id}")

                for stem, s_frames, s_sec, _s_sr in stem_meta:
                    start_ratio = 0.0
                    end_ratio = 1.0
                    ref_sec = s_sec or common_sec
                    if ref_sec and ref_sec > 0:
                        if main_start_sec is not None:
                            start_ratio = max(0.0, min(1.0, float(main_start_sec) / ref_sec))
                        if main_end_sec is not None:
                            end_ratio = max(start_ratio, min(1.0, float(main_end_sec) / ref_sec))

                    src_node = node_by_id.get(f"src-{stem.id}")
                    if src_node:
                        src_props = src_node.setdefault("properties", {})
                        src_props["crop_start"] = round(start_ratio, 6)
                        src_props["crop_end"] = round(end_ratio, 6)

                    l_cfg = layer_by_id.get(stem.id)
                    l_pre_db = float(l_cfg.get("pre_gain_db") or 0.0) if l_cfg else 0.0
                    l_vol = max(
                        0.0,
                        min(1.0, float(l_cfg.get("volume", 1.0) if (l_cfg and l_cfg.get("volume") is not None) else 1.0)),
                    )
                    if any_solo:
                        l_muted = not bool(l_cfg and l_cfg.get("solo"))
                    elif l_cfg is not None and "muted" in l_cfg:
                        l_muted = bool(l_cfg["muted"])
                    else:
                        l_muted = stem.id in default_muted_ids

                    if grp_node is None:
                        l_pre_db += global_pre_db
                        l_vol *= global_vol

                    ch_node = node_by_id.get(f"ch-{stem.id}")
                    if ch_node:
                        ch_node.setdefault("properties", {})["chain"] = graph_builder.default_channel_chain(
                            volume=l_vol,
                            pre_gain=10.0 ** (l_pre_db / 20.0),
                            muted=l_muted,
                        )

                if grp_node is not None and (abs(global_pre_db) > 1e-4 or abs(global_vol - 1.0) > 1e-4):
                    grp_node.setdefault("properties", {})["chain"] = graph_builder.default_channel_chain(
                        volume=global_vol,
                        pre_gain=10.0 ** (global_pre_db / 20.0),
                        muted=False,
                    )

                cuts = entry.get("cuts") if isinstance(entry.get("cuts"), list) else entry.get("segments")
                if isinstance(cuts, list):
                    for idx, cut in enumerate(cuts, start=1):
                        if not isinstance(cut, dict):
                            continue
                        c_start_sec = cut.get("start_sec")
                        if c_start_sec is None and cut.get("start_frame") is not None and common_sr > 0:
                            c_start_sec = float(cut["start_frame"]) / float(common_sr)
                        c_end_sec = cut.get("end_sec")
                        if c_end_sec is None and cut.get("end_frame") is not None and common_sr > 0:
                            c_end_sec = float(cut["end_frame"]) / float(common_sr)

                        overrides: dict[str, dict[str, float]] = {}
                        for stem, _s_frames, s_sec, _s_sr in stem_meta:
                            ref_sec = s_sec or common_sec
                            c_s0 = 0.0
                            c_s1 = 1.0
                            if ref_sec and ref_sec > 0:
                                if c_start_sec is not None:
                                    c_s0 = max(0.0, min(1.0, float(c_start_sec) / ref_sec))
                                if c_end_sec is not None:
                                    c_s1 = max(c_s0, min(1.0, float(c_end_sec) / ref_sec))
                            overrides[f"src-{stem.id}"] = {
                                "crop_start": round(c_s0, 6),
                                "crop_end": round(c_s1, 6),
                            }

                        cut_id = str(cut.get("id") or f"cut-{idx}-{uuid.uuid4().hex[:6]}")
                        snapshots.append({
                            "format": SNAPSHOT_FORMAT,
                            "version": 1,
                            "id": cut_id,
                            "label": str(cut.get("label") or f"Cut {idx}"),
                            "root": "master",
                            "overrides": overrides,
                            "meta": {"source_engine": "simple_media"},
                        })
                continue

            total_frames, total_sec = _item_total_frames_and_duration(item)

            start_ratio = 0.0
            end_ratio = 1.0
            if total_frames and total_frames > 0 and entry.get("main_start_frame") is not None:
                start_ratio = max(0.0, min(1.0, float(entry["main_start_frame"]) / total_frames))
            elif total_sec and total_sec > 0 and entry.get("main_start_sec") is not None:
                start_ratio = max(0.0, min(1.0, float(entry["main_start_sec"]) / total_sec))

            if total_frames and total_frames > 0 and entry.get("main_end_frame") is not None:
                end_ratio = max(start_ratio, min(1.0, float(entry["main_end_frame"]) / total_frames))
            elif total_sec and total_sec > 0 and entry.get("main_end_sec") is not None:
                end_ratio = max(start_ratio, min(1.0, float(entry["main_end_sec"]) / total_sec))

            src_node = node_by_id.get(f"src-{item.id}")
            if src_node:
                src_props = src_node.setdefault("properties", {})
                src_props["crop_start"] = round(start_ratio, 6)
                src_props["crop_end"] = round(end_ratio, 6)

            pre_db = float(entry.get("pre_gain_db") or 0.0)
            pre_linear = 10.0 ** (pre_db / 20.0)
            volume = float(entry.get("volume", 1.0))
            volume = max(0.0, min(1.0, volume))
            ch_node = node_by_id.get(f"ch-{item.id}")
            if ch_node:
                ch_node.setdefault("properties", {})["chain"] = graph_builder.default_channel_chain(
                    volume=volume,
                    pre_gain=pre_linear,
                    muted=False,
                )

            cuts = entry.get("cuts") if isinstance(entry.get("cuts"), list) else entry.get("segments")
            if isinstance(cuts, list):
                for idx, cut in enumerate(cuts, start=1):
                    if not isinstance(cut, dict):
                        continue
                    c_start_ratio = 0.0
                    c_end_ratio = 1.0
                    if total_frames and total_frames > 0 and cut.get("start_frame") is not None:
                        c_start_ratio = max(0.0, min(1.0, float(cut["start_frame"]) / total_frames))
                    elif total_sec and total_sec > 0 and cut.get("start_sec") is not None:
                        c_start_ratio = max(0.0, min(1.0, float(cut["start_sec"]) / total_sec))

                    if total_frames and total_frames > 0 and cut.get("end_frame") is not None:
                        c_end_ratio = max(c_start_ratio, min(1.0, float(cut["end_frame"]) / total_frames))
                    elif total_sec and total_sec > 0 and cut.get("end_sec") is not None:
                        c_end_ratio = max(c_start_ratio, min(1.0, float(cut["end_sec"]) / total_sec))

                    cut_id = str(cut.get("id") or f"cut-{idx}-{uuid.uuid4().hex[:6]}")
                    snapshots.append({
                        "format": SNAPSHOT_FORMAT,
                        "version": 1,
                        "id": cut_id,
                        "label": str(cut.get("label") or f"Cut {idx}"),
                        "root": "master",
                        "overrides": {
                            f"src-{item.id}": {
                                "crop_start": round(c_start_ratio, 6),
                                "crop_end": round(c_end_ratio, 6),
                            }
                        },
                        "meta": {"source_engine": "simple_media"},
                    })

        return {
            "graph": graph,
            "workspace": None,
            "snapshots": snapshots,
            "active_snapshot_id": None,
        }

    def build_project_session(
        self,
        db: Session,
        project: models.ProjectItem,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        stored = project_manifest.read_project_session(project)
        if isinstance(stored, dict) and stored.get("engine") == self.engine_id:
            data = copy.deepcopy(stored.get("data") or {})
        else:
            data = self.default_session_data(db, project)

        graph = data.get("graph")
        if not isinstance(graph, dict) or graph.get("format") != "sin-graph":
            graph = empty_sin_graph()
        data["graph"] = graph
        data.setdefault("workspace", None)
        data.setdefault("snapshots", [])
        data.setdefault("active_snapshot_id", None)

        positions = compute_auto_layout_positions(graph)
        control_map = graph_builder.get_control_map(graph)
        portable_ctx = _build_portable_context(db, project)
        layers, project_assets = _extract_layers_and_assets(db, project, graph, portable_ctx=portable_ctx)
        ws_obj = data.get("workspace")
        if isinstance(ws_obj, dict) and isinstance(ws_obj.get("graph"), dict):
            ws_nodes = ws_obj["graph"].get("nodes")
            if isinstance(ws_nodes, list):
                p_root, p_vstore, p_vlabel, v_by_norm = portable_ctx
                _rebind_portable_nodes_in_list(
                    db,
                    project,
                    ws_nodes,
                    project_root=p_root,
                    project_vault_store=p_vstore,
                    project_vol_label=p_vlabel,
                    vault_item_by_norm=v_by_norm,
                )
        focus_item_id, focus_node_id = _resolve_target_node_id(target_id)
        if focus_node_id and not any(n.get("id") == focus_node_id for n in graph.get("nodes", [])):
            focus_node_id = None

        audio_items = _project_audio_items(db, project)
        targets = [
            {
                "id": f"item:{item.id}",
                "item_id": item.id,
                "label": getattr(item, "title", None) or Path(item.absolute_path).name,
                "type": item.type,
                "media_kind": "audio",
            }
            for item in audio_items
        ]
        node_count = len([n for n in graph.get("nodes", []) if n.get("id") != "master"])
        has_workspace = bool(isinstance(data.get("workspace"), dict) and data["workspace"].get("graph"))
        is_multitrack = any(str(n.get("id", "")).startswith("grp-") for n in graph.get("nodes", [])) or len(layers) > 1

        return {
            "project_root": str(Path(project.absolute_path).resolve()),
            "session_data": data,
            "positions": positions,
            "control_map": control_map,
            "layers": layers,
            "project_assets": project_assets,
            "targets": targets,
            "focus_item_id": focus_item_id,
            "focus_node_id": focus_node_id,
            "has_workspace": has_workspace,
            "is_multitrack": is_multitrack,
            "is_empty": len(layers) == 0 and node_count == 0 and not has_workspace,
            "capabilities": {
                "graph": True,
                "timeline": True,
                "mixer": True,
                "cut": True,
                "open_in_sin": True,
                "snapshots": True,
                "checkpoints": True,
                "export": True,
            },
        }

    def validate_and_merge_session(
        self,
        db: Session,
        project: models.ProjectItem,
        incoming_data: dict[str, Any],
        existing_data: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(incoming_data, dict):
            raise ValueError("SIN session data must be a JSON object")

        merged = copy.deepcopy(existing_data or {})
        if "graph" in incoming_data and incoming_data["graph"] is not None:
            graph = incoming_data["graph"]
            if not isinstance(graph, dict) or graph.get("format") != "sin-graph":
                raise ValueError("SIN session graph must use format 'sin-graph'")
            merged["graph"] = graph
        elif not isinstance(merged.get("graph"), dict):
            merged["graph"] = empty_sin_graph()

        if "workspace" in incoming_data:
            workspace = incoming_data["workspace"]
            if workspace is not None:
                if not isinstance(workspace, dict) or not isinstance(workspace.get("graph"), dict):
                    raise ValueError("SIN workspace payload must contain a serialized LiteGraph 'graph'")
            merged["workspace"] = workspace
        else:
            merged.setdefault("workspace", None)

        if "snapshots" in incoming_data and incoming_data["snapshots"] is not None:
            snapshots = incoming_data["snapshots"]
            if not isinstance(snapshots, list):
                raise ValueError("Snapshots must be a list")
            for snap in snapshots:
                if not isinstance(snap, dict) or not snap.get("id"):
                    raise ValueError("Every SIN snapshot must be an object with an 'id'")
                if snap.get("format") == SNAPSHOT_FORMAT:
                    ok, errors = validate_snapshot(merged["graph"], snap)
                    if not ok:
                        raise ValueError("; ".join(errors))
            merged["snapshots"] = snapshots
        else:
            merged.setdefault("snapshots", [])

        if "active_snapshot_id" in incoming_data:
            merged["active_snapshot_id"] = incoming_data["active_snapshot_id"]
        else:
            merged.setdefault("active_snapshot_id", None)

        if "extracted_from" in incoming_data and incoming_data["extracted_from"] is not None:
            merged["extracted_from"] = copy.deepcopy(incoming_data["extracted_from"])

        # For portable vaults, normalize sample and asset_filter filepaths to project-relative or portable URIs
        proj_vault = vaults.get_vault(db, project.vault_id) if project.vault_id else None
        if proj_vault and getattr(proj_vault, "is_portable", False):
            proj_root = Path(project.absolute_path).resolve()
            v_store = vaults.vault_store(proj_vault).resolve()
            vol_label_hint = getattr(proj_vault, "volume_label", None)

            def _to_portable_str(raw_val: str) -> str:
                if raw_val.startswith(("vault://", "volume://")):
                    return raw_val
                resolved_fp = portable_paths.resolve_portable_path(
                    raw_val,
                    project_root=proj_root,
                    vault_store=v_store,
                    volume_label_hint=vol_label_hint,
                )
                return portable_paths.to_portable_uri(
                    resolved_fp if resolved_fp is not None else raw_val,
                    vault_store=v_store,
                    project_root=proj_root,
                )

            def _normalize_portable_nodes(node_list: Any) -> None:
                if not isinstance(node_list, list):
                    return
                for node in node_list:
                    if not isinstance(node, dict):
                        continue
                    props = node.get("properties")
                    if not isinstance(props, dict):
                        continue
                    ntype = str(node.get("type") or "")
                    nkind = str(props.get("node_type") or "")
                    if ntype in {"sample", "Audio/Sample"} or nkind == "sample":
                        fp = props.get("filepath")
                        if fp and isinstance(fp, str):
                            props["filepath"] = _to_portable_str(fp)
                        if isinstance(props.get("slots"), list):
                            for slot in props["slots"]:
                                if isinstance(slot, dict) and isinstance(slot.get("filepath"), str) and slot["filepath"]:
                                    slot["filepath"] = _to_portable_str(slot["filepath"])
                    if ntype in {"asset_filter", "Audio/AssetFilter"} or nkind == "asset_filter" or (
                        "selected_items" in props or "output_value" in props
                    ):
                        ov = props.get("output_value")
                        if ov and isinstance(ov, str):
                            props["output_value"] = _to_portable_str(ov)
                        if isinstance(props.get("selected_items"), list):
                            for sel in props["selected_items"]:
                                if not isinstance(sel, dict):
                                    continue
                                if sel.get("source") == "inline" or sel.get("is_inline"):
                                    continue
                                for key in ("filepath", "absolute_path"):
                                    val = sel.get(key)
                                    if val and isinstance(val, str):
                                        sel[key] = _to_portable_str(val)

            _normalize_portable_nodes((merged.get("graph") or {}).get("nodes"))
            ws_merged = merged.get("workspace")
            if isinstance(ws_merged, dict) and isinstance(ws_merged.get("graph"), dict):
                _normalize_portable_nodes(ws_merged["graph"].get("nodes"))

        return merged

    def save_snapshot(
        self,
        db: Session,
        project: models.ProjectItem,
        snapshot: dict[str, Any],
        *,
        make_active: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(snapshot, dict) or not snapshot.get("id"):
            raise ValueError("Snapshot must have an 'id'")
        stored = project_manifest.read_project_session(project)
        existing_data = dict((stored or {}).get("data") or self.default_session_data(db, project))
        snapshots = list(existing_data.get("snapshots") or [])
        snap_copy = dict(snapshot)
        snap_copy.setdefault("format", SNAPSHOT_FORMAT)
        snap_copy.setdefault("version", 1)
        idx = next((i for i, s in enumerate(snapshots) if isinstance(s, dict) and s.get("id") == snap_copy["id"]), -1)
        if idx >= 0:
            snapshots[idx] = snap_copy
        else:
            snapshots.append(snap_copy)
        existing_data["snapshots"] = snapshots
        if make_active:
            existing_data["active_snapshot_id"] = snap_copy["id"]
        merged = self.validate_and_merge_session(db, project, existing_data, existing_data)
        project_manifest.write_project_session(
            db,
            project.id,
            {"engine": self.engine_id, "schema_version": 1, "data": merged},
        )
        return merged

    def extract_snapshot_to_project(
        self,
        db: Session,
        project: models.ProjectItem,
        snapshot_id: str,
        *,
        name: str | None = None,
    ) -> models.ProjectItem:
        """Bake a cut snapshot into a standalone SIN project in the same folder."""
        from ... import portable_vaults
        from .. import checkpoints, session_service

        stored = project_manifest.read_project_session(project)
        existing_data = dict((stored or {}).get("data") or {})
        base_graph = existing_data.get("graph")
        if not isinstance(base_graph, dict) or base_graph.get("format") != "sin-graph":
            raise ValueError("Project does not have a valid SIN graph")

        snapshots = existing_data.get("snapshots") or []
        snapshot = next(
            (s for s in snapshots if isinstance(s, dict) and s.get("id") == snapshot_id),
            None,
        )
        if not snapshot:
            raise ValueError("Snapshot not found")

        project_title = getattr(project, "title", None) or Path(project.absolute_path).name
        snap_label = str(snapshot.get("label") or snapshot_id).strip() or snapshot_id
        target_name = (name or "").strip() or f"{project_title} - {snap_label}"

        baked_graph = apply_snapshot(base_graph, snapshot)
        initial_session = {
            "engine": self.engine_id,
            "schema_version": 1,
            "data": {
                "graph": baked_graph,
                "workspace": None,
                "snapshots": [],
                "active_snapshot_id": None,
                "extracted_from": {
                    "project_id": project.id,
                    "project_title": project_title,
                    "snapshot_id": snapshot_id,
                    "snapshot_label": snap_label,
                    "extracted_at": datetime.now(timezone.utc).isoformat(),
                },
            },
        }

        source_item_ids: list[int] = []
        seen_ids: set[int] = set()
        for ref in reference_service.list_references(db, project.id):
            if link_kinds.is_non_source_project_ref(ref):
                continue
            item = db.query(models.Item).filter(models.Item.id == ref.to_item_id).first()
            if item and (isinstance(item, models.MultitrackItem) or item.type in AUDIO_TYPES):
                if item.id not in seen_ids:
                    source_item_ids.append(item.id)
                    seen_ids.add(item.id)
        for child in sorted(project.children or [], key=lambda value: value.absolute_path.casefold()):
            if (isinstance(child, models.MultitrackItem) or child.type in AUDIO_TYPES) and child.id not in seen_ids:
                source_item_ids.append(child.id)
                seen_ids.add(child.id)

        if source_item_ids:
            created = project_service.create_from_items(
                db,
                source_item_ids,
                "single",
                target_name,
                "project",
                project.vault_id,
                move_files=False,
                parent_id=project.parent_id,
                project_kind=getattr(project, "project_kind", "audio"),
                editor_engine=self.engine_id,
                initial_session=initial_session,
            )
            new_project = created[0]
        else:
            new_project = project_service.create_project(
                db,
                target_name,
                "project",
                project.vault_id,
                parent_id=project.parent_id,
                project_kind=getattr(project, "project_kind", "audio"),
                editor_engine=self.engine_id,
            )
            session_service.initialize_project_session_on_create(
                db,
                new_project,
                initial_session=initial_session,
            )

        checkpoints.create_checkpoint(
            db,
            new_project.id,
            label=f"Extracted baseline ({project_title} - {snap_label})",
        )
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return new_project

    def delete_snapshot(
        self,
        db: Session,
        project: models.ProjectItem,
        snapshot_id: str,
    ) -> dict[str, Any]:
        stored = project_manifest.read_project_session(project)
        existing_data = dict((stored or {}).get("data") or self.default_session_data(db, project))
        snapshots = [
            s for s in (existing_data.get("snapshots") or [])
            if isinstance(s, dict) and s.get("id") != snapshot_id
        ]
        existing_data["snapshots"] = snapshots
        if existing_data.get("active_snapshot_id") == snapshot_id:
            existing_data["active_snapshot_id"] = None
        merged = self.validate_and_merge_session(db, project, existing_data, existing_data)
        project_manifest.write_project_session(
            db,
            project.id,
            {"engine": self.engine_id, "schema_version": 1, "data": merged},
        )
        return merged

    def extract_snapshot_to_project(
        self,
        db: Session,
        project: models.ProjectItem,
        snapshot_id: str,
        *,
        name: str | None = None,
    ) -> models.ProjectItem:
        """Bake a cut snapshot into a standalone SIN project in the same folder."""
        from ... import portable_vaults
        from .. import checkpoints, session_service

        stored = project_manifest.read_project_session(project)
        existing_data = dict((stored or {}).get("data") or {})
        base_graph = existing_data.get("graph")
        if not isinstance(base_graph, dict) or base_graph.get("format") != "sin-graph":
            raise ValueError("Project does not have a valid SIN graph")

        snapshots = existing_data.get("snapshots") or []
        snapshot = next(
            (s for s in snapshots if isinstance(s, dict) and s.get("id") == snapshot_id),
            None,
        )
        if not snapshot:
            raise ValueError("Snapshot not found")

        project_title = getattr(project, "title", None) or Path(project.absolute_path).name
        snap_label = str(snapshot.get("label") or snapshot_id).strip() or snapshot_id
        target_name = (name or "").strip() or f"{project_title} - {snap_label}"

        baked_graph = apply_snapshot(base_graph, snapshot)
        initial_session = {
            "engine": self.engine_id,
            "schema_version": 1,
            "data": {
                "graph": baked_graph,
                "workspace": None,
                "snapshots": [],
                "active_snapshot_id": None,
                "extracted_from": {
                    "project_id": project.id,
                    "project_title": project_title,
                    "snapshot_id": snapshot_id,
                    "snapshot_label": snap_label,
                    "extracted_at": datetime.now(timezone.utc).isoformat(),
                },
            },
        }

        source_item_ids: list[int] = []
        seen_ids: set[int] = set()
        for ref in reference_service.list_references(db, project.id):
            if link_kinds.is_non_source_project_ref(ref):
                continue
            item = db.query(models.Item).filter(models.Item.id == ref.to_item_id).first()
            if item and (isinstance(item, models.MultitrackItem) or item.type in AUDIO_TYPES):
                if item.id not in seen_ids:
                    source_item_ids.append(item.id)
                    seen_ids.add(item.id)
        for child in sorted(project.children or [], key=lambda value: value.absolute_path.casefold()):
            if (isinstance(child, models.MultitrackItem) or child.type in AUDIO_TYPES) and child.id not in seen_ids:
                source_item_ids.append(child.id)
                seen_ids.add(child.id)

        if source_item_ids:
            created = project_service.create_from_items(
                db,
                source_item_ids,
                "single",
                target_name,
                "project",
                project.vault_id,
                move_files=False,
                parent_id=project.parent_id,
                project_kind=getattr(project, "project_kind", "audio"),
                editor_engine=self.engine_id,
                initial_session=initial_session,
            )
            new_project = created[0]
        else:
            new_project = project_service.create_project(
                db,
                target_name,
                "project",
                project.vault_id,
                parent_id=project.parent_id,
                project_kind=getattr(project, "project_kind", "audio"),
                editor_engine=self.engine_id,
            )
            session_service.initialize_project_session_on_create(
                db,
                new_project,
                initial_session=initial_session,
            )

        checkpoints.create_checkpoint(
            db,
            new_project.id,
            label=f"Extracted baseline ({project_title} - {snap_label})",
        )
        portable_vaults.sync_after_mutation(db, project.vault_id)
        return new_project


sin_engine = SinEditorEngine()


def reset_all_projects_to_clean_start(db: Session) -> dict[str, int]:
    """Normalize all audio projects in DB to clean SIN graphs (multitrack auto-setup or empty master)."""
    projects = db.query(models.ProjectItem).filter(models.ProjectItem.type == "project").all()
    reset_count = 0
    multitrack_count = 0
    for proj in projects:
        if getattr(proj, "project_kind", "audio") != "audio":
            continue
        proj.editor_engine = "sin"
        db.add(proj)
        db.flush()
        env = sin_engine.reset_project_graph(db, proj)
        nodes = ((env.get("data") or {}).get("graph") or {}).get("nodes") or []
        if len([n for n in nodes if n.get("id") != "master"]) > 0:
            multitrack_count += 1
        reset_count += 1
    db.commit()
    return {"projects_reset": reset_count, "multitracks_configured": multitrack_count}
