"""Simple Media Editor engine backend (audio, multitrack sum, and video trimming/cutting/export)."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any
import uuid

import numpy as np
import soundfile as sf
from sqlalchemy.orm import Session

from core import portable_paths, virtual_cut
from ... import (
    collection_importer,
    crud,
    disk_guard,
    graph_builder,
    integrity,
    link_kinds,
    media_editor,
    models,
    portable_vaults,
    project_manifest,
    project_service,
    reference_service,
    schemas,
    vaults,
)
from ..base import EditorEngine

AUDIO_TYPES = frozenset({"audio", "track", "sample"})
VIDEO_TYPES = frozenset({"video"})
SINGLE_MEDIA_TYPES = AUDIO_TYPES | VIDEO_TYPES
AUDIO_OUTPUT_FORMATS = frozenset({"wav", "mp3"})
VIDEO_OUTPUT_FORMATS = frozenset({"mp4", "mov", "mkv", "webm"})

_MIN_GAIN_DB = -60.0
_MAX_PRE_GAIN_DB = 48.0


def _title(item: models.Item) -> str:
    return getattr(item, "title", None) or Path(item.absolute_path).name


def _target_id(item: models.Item) -> str:
    return f"item:{item.id}"


def _parse_target_item_id(target_id: str | None) -> int | None:
    if not target_id:
        return None
    match = re.fullmatch(r"(?:root|item|stem):(?P<item_id>\d+)", str(target_id).strip())
    return int(match.group("item_id")) if match else None


def _media_kind(item: models.Item) -> str:
    return "video" if item.type in VIDEO_TYPES else "audio"


def _is_derived_child(project: models.ProjectItem, child: models.Item) -> bool:
    try:
        rel = Path(child.absolute_path).resolve().relative_to(Path(project.absolute_path).resolve())
        parts = rel.parts
        return len(parts) >= 2 and parts[0] == "files" and parts[1] in {"cuts", "derived", "mixdown"}
    except ValueError:
        return False


def _expand_item_to_targets(
    item: models.Item,
    *,
    role: str,
    allowed_types: frozenset[str],
    seen: set[int],
) -> list[tuple[str, models.Item]]:
    out: list[tuple[str, models.Item]] = []
    if isinstance(item, models.MultitrackItem):
        if AUDIO_TYPES & allowed_types:
            if _is_virtual_cut_item(item):
                if item.id not in seen:
                    seen.add(item.id)
                    out.append((role, item))
                return out
            stems = media_editor._multitrack_layers(item)
            if stems and item.id not in seen:
                seen.add(item.id)
                for stem in stems:
                    seen.add(stem.id)
                out.append((role, item))
        return out
    if item.type in allowed_types and item.id not in seen:
        seen.add(item.id)
        out.append((role, item))
    return out


def _collect_targets(
    db: Session,
    root: models.Item,
    *,
    project_kind: str | None = None,
) -> list[tuple[str, models.Item]]:
    """Collect playable targets (audio files, summed multitracks, or video files)."""
    seen: set[int] = set()
    targets: list[tuple[str, models.Item]] = []

    if isinstance(root, models.ProjectItem):
        kind = project_kind or getattr(root, "project_kind", None) or "audio"
        allowed_types = VIDEO_TYPES if kind == "video" else AUDIO_TYPES
        for reference in reference_service.list_references(db, root.id):
            item = db.query(models.Item).filter(models.Item.id == reference.to_item_id).first()
            if not item:
                continue
            role = "derived" if link_kinds.is_derived_link(reference) else "source"
            targets.extend(
                _expand_item_to_targets(item, role=role, allowed_types=allowed_types, seen=seen)
            )
        for child in sorted(root.children or [], key=lambda value: value.absolute_path.casefold()):
            role = "derived" if _is_derived_child(root, child) else "source"
            targets.extend(
                _expand_item_to_targets(child, role=role, allowed_types=allowed_types, seen=seen)
            )
        return targets

    if isinstance(root, models.MultitrackItem):
        return _expand_item_to_targets(root, role="source", allowed_types=AUDIO_TYPES, seen=seen)

    if root.type in SINGLE_MEDIA_TYPES:
        return [("source", root)]

    if isinstance(root, models.FolderItem):
        allowed_types = VIDEO_TYPES if project_kind == "video" else SINGLE_MEDIA_TYPES
        for child in sorted(root.children or [], key=lambda value: value.absolute_path.casefold()):
            targets.extend(
                _expand_item_to_targets(child, role="source", allowed_types=allowed_types, seen=seen)
            )
        return targets

    return []


def _is_virtual_cut_item(item: models.Item | None) -> bool:
    if item is None:
        return False
    return virtual_cut.is_virtual_cut_path(getattr(item, "absolute_path", None))


def _vault_store_resolver_for_db(db: Session):
    def _resolve(vault_uid: str) -> Path | None:
        if not vault_uid:
            return None
        v = db.query(models.Vault).filter(models.Vault.vault_uid == vault_uid).first()
        if v is None:
            return None
        return vaults.vault_store(v).resolve()
    return _resolve


def _cut_origin_summary(item: models.Item) -> dict[str, Any]:
    origin = (getattr(item, "attributes", None) or {}).get("cut_origin")
    if not isinstance(origin, dict):
        return {"has_origin": False, "available": False}
    return {
        "has_origin": True,
        "available": True,
        "export_mode": origin.get("export_mode", "mix"),
        "source_vault_name": origin.get("source_vault_name"),
        "start_frame": origin.get("start_frame"),
        "end_frame": origin.get("end_frame"),
        "sample_rate": origin.get("sample_rate"),
    }


def _describe_virtual_multitrack_target(item: models.MultitrackItem, role: str = "source") -> dict[str, Any]:
    path = Path(item.absolute_path).resolve()
    origin = dict((getattr(item, "attributes", None) or {}).get("cut_origin") or {})
    if path.is_file():
        try:
            doc = virtual_cut.read_cut_file(path)
            origin = {**origin, **doc}
        except Exception:
            pass
    sr = max(1, int(origin.get("sample_rate") or 48000))
    start_f = int(origin.get("start_frame") or 0)
    end_f = max(start_f, int(origin.get("end_frame") or start_f))
    frames = max(0, end_f - start_f)
    dur = float(origin.get("duration_seconds") or (frames / float(sr) if sr else 0.0))
    raw_layers = origin.get("layers") or []
    bpm_val = float(getattr(item, "bpm", None) or 120.0)

    layers: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []
    grp_id = f"grp-{item.id}"

    for idx, rl in enumerate(raw_layers):
        lid = int(rl.get("item_id") or (idx + 1))
        lbl = str(rl.get("label") or f"Layer {idx + 1}")
        pre_db = float(rl.get("pre_gain_db") or 0.0)
        vol = max(0.0, min(1.0, float(1.0 if rl.get("volume") is None else rl["volume"])))
        muted = bool(rl.get("muted", False))
        layers.append({
            "item_id": lid,
            "label": lbl,
            "filename": lbl,
            "filepath": str(path),
            "type": "sample",
            "waveform_url": f"/items/{item.id}/stems/{idx}/waveform",
            "stream_url": f"/items/{item.id}/stems/{idx}/stream",
            "duration_seconds": dur,
            "sample_rate": sr,
            "channels": 1,
            "frames": frames,
            "is_mixdown": False,
            "default_muted": muted,
            "pre_gain_db": pre_db,
            "volume": vol,
            "muted": muted,
            "solo": False,
            "cut_layer_index": idx,
        })
        src_nid = f"src-{lid}"
        ch_nid = f"ch-{lid}"
        nodes.append({
            "id": src_nid,
            "type": "sample",
            "properties": {
                "node_name": lbl,
                "filepath": str(path),
                "cut_layer_index": idx,
                "asset_ref": lid,
                "sample_type": "loop" if bool(getattr(item, "is_loop", False)) else "one_shot",
                "crop_start": 0.0,
                "crop_end": 1.0,
                "original_bpm": bpm_val,
                "target_bpm": bpm_val,
                "stretch_mode": "off",
                "stretch_factor": 1.0,
            },
        })
        nodes.append({
            "id": ch_nid,
            "type": "track",
            "properties": {
                "node_name": f"{lbl} Bus",
                "total_bars": "auto",
                "chain": [
                    {"id": "pre", "name": "Pre-Gain", "type": "gain", "enabled": True, "params": {"gain": 10.0 ** (pre_db / 20.0)}},
                    {"id": "fader", "name": "Fader", "type": "gain", "enabled": True, "params": {"gain": vol}},
                    {"id": "mute", "name": "Mute", "type": "gain", "enabled": muted, "params": {"gain": 0.0}},
                ],
            },
        })
        connections.append({"from": src_nid, "to": ch_nid, "type": "audio"})
        connections.append({"from": ch_nid, "to": grp_id, "type": "audio"})

    master_pre_db = float(origin.get("pre_gain_db") or 0.0)
    master_vol = max(0.0, min(1.0, float(1.0 if origin.get("volume") is None else origin["volume"])))
    nodes.append({
        "id": grp_id,
        "type": "track",
        "properties": {"node_name": _title(item), "total_bars": "auto", "chain": []},
    })
    nodes.append({
        "id": "master",
        "type": "track",
        "properties": {
            "node_name": "Master",
            "total_bars": "auto",
            "chain": [
                {"id": "pre", "name": "Pre-Gain", "type": "gain", "enabled": True, "params": {"gain": 10.0 ** (master_pre_db / 20.0)}},
                {"id": "fader", "name": "Fader", "type": "gain", "enabled": True, "params": {"gain": master_vol}},
                {"id": "mute", "name": "Mute", "type": "gain", "enabled": False, "params": {"gain": 0.0}},
            ],
        },
    })
    connections.append({"from": grp_id, "to": "master", "type": "audio"})

    realtime_graph = {
        "format": "sin-graph",
        "version": 1,
        "settings": {"bpm": bpm_val},
        "output": "master",
        "nodes": nodes,
        "connections": connections,
    } if nodes else None

    return {
        "id": _target_id(item),
        "item_id": item.id,
        "label": _title(item),
        "filename": path.name,
        "type": item.type,
        "media_kind": "audio",
        "role": role,
        "storage_mode": getattr(item, "storage_mode", "managed"),
        "is_multitrack": True,
        "is_virtual_cut": True,
        "layer_count": len(layers),
        "layers": layers,
        "realtime_graph": realtime_graph,
        "stream_url": f"/items/{item.id}/stream",
        "waveform_url": f"/items/{item.id}/waveform",
        "duration_seconds": dur,
        "sample_rate": sr,
        "channels": int(origin.get("channels") or 1),
        "frames": frames,
        "cut_origin_summary": _cut_origin_summary(item),
    }


def _describe_multitrack_target(item: models.MultitrackItem, role: str = "source") -> dict[str, Any]:
    if _is_virtual_cut_item(item):
        return _describe_virtual_multitrack_target(item, role=role)
    path = Path(item.absolute_path).resolve()
    stems = media_editor._multitrack_layers(item)
    active_ids = set(media_editor._default_active_layer_ids(stems))

    layers: list[dict[str, Any]] = []
    common_sr: int | None = None
    max_channels = 2
    durations: list[float] = []
    raw_frames_same_sr: list[int] = []
    same_sr = True

    for stem in stems:
        stem_path = Path(stem.absolute_path).resolve()
        stem_dur = None
        stem_sr = None
        stem_ch = None
        stem_frames = None
        if stem_path.is_file():
            try:
                info = sf.info(str(stem_path))
                stem_dur = float(info.duration)
                stem_sr = int(info.samplerate)
                stem_ch = int(info.channels)
                stem_frames = int(info.frames)
            except Exception:
                pass
        if stem_sr is not None:
            if common_sr is None:
                common_sr = stem_sr
            elif common_sr != stem_sr:
                same_sr = False
        if stem_ch is not None:
            max_channels = max(max_channels, stem_ch)
        if stem_dur is not None and stem_dur > 0:
            durations.append(stem_dur)
        if stem_frames is not None and stem_frames > 0:
            raw_frames_same_sr.append(stem_frames)

        is_mixdown = (stem.attributes or {}).get("profile_role") == "mixdown"
        default_muted = stem.id not in active_ids
        layers.append({
            "item_id": stem.id,
            "label": _title(stem),
            "filename": stem_path.name,
            "filepath": str(stem_path),
            "type": stem.type,
            "waveform_url": f"/items/{stem.id}/waveform",
            "stream_url": f"/items/{stem.id}/stream",
            "duration_seconds": stem_dur,
            "sample_rate": stem_sr,
            "channels": stem_ch,
            "frames": stem_frames,
            "is_mixdown": is_mixdown,
            "default_muted": default_muted,
            "pre_gain_db": 0.0,
            "volume": 1.0,
            "muted": default_muted,
            "solo": False,
        })

    sr = common_sr or 44100
    if same_sr and raw_frames_same_sr:
        common_frames = min(raw_frames_same_sr)
        common_duration = common_frames / float(sr)
    elif durations:
        common_duration = min(durations)
        common_frames = int(round(common_duration * sr))
    else:
        common_frames = None
        common_duration = None

    realtime_graph = graph_builder._build_graph_from_items(stems, multitrack=item) if stems else None

    return {
        "id": _target_id(item),
        "item_id": item.id,
        "label": _title(item),
        "filename": path.name,
        "type": item.type,
        "media_kind": "audio",
        "role": role,
        "storage_mode": getattr(item, "storage_mode", "managed"),
        "is_multitrack": True,
        "layer_count": len(layers),
        "layers": layers,
        "realtime_graph": realtime_graph,
        "stream_url": None,
        "waveform_url": None,
        "duration_seconds": common_duration,
        "sample_rate": sr if common_sr is not None else None,
        "channels": max_channels,
        "frames": common_frames,
        "cut_origin_summary": _cut_origin_summary(item),
    }


def _describe_target(item: models.Item, role: str = "source") -> dict[str, Any]:
    if isinstance(item, models.MultitrackItem):
        return _describe_multitrack_target(item, role=role)

    kind = _media_kind(item)
    path = Path(item.absolute_path).resolve()
    base: dict[str, Any] = {
        "id": _target_id(item),
        "item_id": item.id,
        "label": _title(item),
        "filename": path.name,
        "type": item.type,
        "media_kind": kind,
        "role": role,
        "storage_mode": getattr(item, "storage_mode", "managed"),
        "is_multitrack": False,
        "layer_count": 0,
        "layers": [],
        "stream_url": f"/items/{item.id}/stream",
    }
    if kind == "video":
        video_meta = dict((item.attributes or {}).get("video_metadata") or {})
        if not video_meta and path.is_file():
            video_meta = collection_importer._video_metadata(path)
        duration = video_meta.get("duration_seconds")
        if duration is None:
            duration = ((item.attributes or {}).get("analysis") or {}).get("duration_seconds")
        base.update({
            "waveform_url": None,
            "duration_seconds": float(duration) if duration is not None else None,
            "sample_rate": 1000,
            "channels": None,
            "frames": int(round(float(duration) * 1000)) if duration is not None else None,
            "width": video_meta.get("width"),
            "height": video_meta.get("height"),
            "fps": video_meta.get("fps"),
            "has_audio": bool(video_meta.get("has_audio", True)),
            "video_codec": video_meta.get("video_codec"),
            "audio_codec": video_meta.get("audio_codec"),
        })
        return base

    duration = None
    sample_rate = None
    channels = None
    frames = None
    is_virtual = _is_virtual_cut_item(item)
    if is_virtual and path.is_file():
        try:
            meta = virtual_cut.cut_metadata(path)
            duration = float(meta["duration_seconds"])
            sample_rate = int(meta["sample_rate"])
            channels = int(meta["channels"])
            frames = int(meta["frames"])
        except Exception:
            pass
    elif path.is_file():
        try:
            info = sf.info(str(path))
            duration = float(info.duration)
            sample_rate = int(info.samplerate)
            channels = int(info.channels)
            frames = int(info.frames)
        except Exception:
            pass
    base.update({
        "waveform_url": f"/items/{item.id}/waveform",
        "duration_seconds": duration,
        "sample_rate": sample_rate,
        "channels": channels,
        "frames": frames,
        "is_virtual_cut": is_virtual,
        "cut_origin_summary": _cut_origin_summary(item),
    })
    return base


def _default_output_format(media_kind: str) -> str:
    return "mp4" if media_kind == "video" else "wav"


def _normalize_target_state(
    target_id: str,
    raw_state: dict[str, Any],
    descriptor: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(raw_state, dict):
        raise ValueError(f"Invalid edit state for target '{target_id}'")

    media_kind = descriptor["media_kind"]
    pre_gain_db = float(raw_state.get("pre_gain_db", 0.0) or 0.0)
    if not _MIN_GAIN_DB <= pre_gain_db <= _MAX_PRE_GAIN_DB:
        raise ValueError("Pre-gain must be between -60 and +48 dB")

    volume = float(raw_state.get("volume", 1.0) if raw_state.get("volume") is not None else 1.0)
    if not 0.0 <= volume <= 1.0:
        raise ValueError("Volume must be between 0 and 1")

    target_peak_db = float(raw_state.get("target_peak_db", -1.0) if raw_state.get("target_peak_db") is not None else -1.0)
    if not -60.0 <= target_peak_db <= 0.0:
        raise ValueError("Normalization target must be between -60 and 0 dB")

    output_format = str(raw_state.get("output_format") or _default_output_format(media_kind)).lower()
    allowed_formats = VIDEO_OUTPUT_FORMATS if media_kind == "video" else AUDIO_OUTPUT_FORMATS
    if output_format not in allowed_formats:
        raise ValueError(f"Unsupported output format '{output_format}' for {media_kind}")

    total_frames = int(descriptor.get("frames") or 0)
    sample_rate = int(descriptor.get("sample_rate") or (1000 if media_kind == "video" else 44100))
    duration_sec = descriptor.get("duration_seconds")

    main_start_frame = raw_state.get("main_start_frame")
    main_end_frame = raw_state.get("main_end_frame")
    main_start_sec = raw_state.get("main_start_sec")
    main_end_sec = raw_state.get("main_end_sec")

    if media_kind == "audio":
        if total_frames <= 0:
            raise ValueError(f"Target '{descriptor['label']}' has no readable audio frames")
        if main_start_frame is None:
            start_f = int(round(float(main_start_sec) * sample_rate)) if main_start_sec is not None else 0
        else:
            start_f = int(main_start_frame)
        if main_end_frame is None:
            end_f = int(round(float(main_end_sec) * sample_rate)) if main_end_sec is not None else total_frames
        else:
            end_f = int(main_end_frame)
        if start_f < 0 or end_f <= start_f or end_f > total_frames:
            raise ValueError("Main range is outside the available audio")
        main_start_frame = start_f
        main_end_frame = end_f
        main_start_sec = round(start_f / sample_rate, 6)
        main_end_sec = round(end_f / sample_rate, 6)
    else:
        start_s = 0.0 if main_start_sec is None else float(main_start_sec)
        end_s = (
            float(duration_sec) if (main_end_sec is None and duration_sec is not None)
            else (float(main_end_sec) if main_end_sec is not None else None)
        )
        if start_s < 0:
            raise ValueError("Video main start cannot be negative")
        if end_s is not None:
            if end_s <= start_s:
                raise ValueError("Video main end must be greater than start")
            if duration_sec is not None and end_s > float(duration_sec) + 0.1:
                raise ValueError("Video main range exceeds video duration")
            end_s = min(end_s, float(duration_sec)) if duration_sec is not None else end_s
        main_start_sec = round(start_s, 6)
        main_end_sec = round(end_s, 6) if end_s is not None else None
        main_start_frame = int(round(start_s * 1000))
        main_end_frame = int(round(end_s * 1000)) if end_s is not None else None

    raw_cuts = raw_state.get("cuts") if isinstance(raw_state.get("cuts"), list) else raw_state.get("segments", [])
    if not isinstance(raw_cuts, list):
        raise ValueError("Cuts must be a list")

    normalized_cuts: list[dict[str, Any]] = []
    seen_cut_ids: set[str] = set()
    for idx, cut in enumerate(raw_cuts, start=1):
        if not isinstance(cut, dict):
            raise ValueError("Each cut entry must be an object")
        cut_id = str(cut.get("id") or f"cut-{idx}")
        if cut_id in seen_cut_ids:
            raise ValueError("Cut IDs must be unique")
        seen_cut_ids.add(cut_id)
        label = str(cut.get("label") or f"Cut {idx}").strip() or f"Cut {idx}"

        if media_kind == "audio":
            c_start = int(cut["start_frame"]) if cut.get("start_frame") is not None else int(round(float(cut.get("start_sec") or 0.0) * sample_rate))
            c_end = int(cut["end_frame"]) if cut.get("end_frame") is not None else int(round(float(cut.get("end_sec") or 0.0) * sample_rate))
            if c_start < 0 or c_end <= c_start or c_end > total_frames:
                raise ValueError(f"Cut '{label}' is outside the available audio")
            normalized_cuts.append({
                "id": cut_id,
                "label": label,
                "start_frame": c_start,
                "end_frame": c_end,
                "start_sec": round(c_start / sample_rate, 6),
                "end_sec": round(c_end / sample_rate, 6),
            })
        else:
            c_start_s = float(cut["start_sec"]) if cut.get("start_sec") is not None else (float(cut.get("start_frame") or 0) / 1000.0)
            c_end_s = float(cut["end_sec"]) if cut.get("end_sec") is not None else (float(cut.get("end_frame") or 0) / 1000.0)
            if c_start_s < 0 or c_end_s <= c_start_s:
                raise ValueError(f"Cut '{label}' must have a positive range")
            if duration_sec is not None and c_end_s > float(duration_sec) + 0.1:
                raise ValueError(f"Cut '{label}' exceeds the available video")
            normalized_cuts.append({
                "id": cut_id,
                "label": label,
                "start_frame": int(round(c_start_s * 1000)),
                "end_frame": int(round(c_end_s * 1000)),
                "start_sec": round(c_start_s, 6),
                "end_sec": round(c_end_s, 6),
            })

    view_raw = raw_state.get("view") if isinstance(raw_state.get("view"), dict) else {}
    zoom = float(view_raw.get("waveform_zoom") or view_raw.get("zoom") or 1.0)
    if not 1.0 <= zoom <= 512.0:
        raise ValueError("Zoom must be between 1 and 512")
    view_start_frame = int(view_raw.get("view_start_frame") or 0)
    if view_start_frame < 0 or (total_frames > 0 and view_start_frame >= total_frames):
        view_start_frame = 0
    selected_cut_id = view_raw.get("selected_cut_id") or view_raw.get("selected_segment_id")
    if selected_cut_id is not None and selected_cut_id not in seen_cut_ids:
        selected_cut_id = None

    normalized_layers: list[dict[str, Any]] = []
    if descriptor.get("is_multitrack"):
        incoming_layers_map: dict[int, dict[str, Any]] = {}
        raw_layers = raw_state.get("layers")
        if isinstance(raw_layers, list):
            for layer_entry in raw_layers:
                if isinstance(layer_entry, dict) and layer_entry.get("item_id") is not None:
                    incoming_layers_map[int(layer_entry["item_id"])] = layer_entry
        for desc_layer in descriptor.get("layers") or []:
            lid = int(desc_layer["item_id"])
            inc = incoming_layers_map.get(lid) or {}
            l_pre_gain = float(inc.get("pre_gain_db", desc_layer.get("pre_gain_db", 0.0)) or 0.0)
            if not _MIN_GAIN_DB <= l_pre_gain <= _MAX_PRE_GAIN_DB:
                raise ValueError("Track gain must be between -60 and +48 dB")
            l_vol_raw = inc.get("volume", desc_layer.get("volume", 1.0))
            l_vol = float(1.0 if l_vol_raw is None else l_vol_raw)
            if not 0.0 <= l_vol <= 1.0:
                raise ValueError("Track volume must be between 0 and 1")
            l_muted = bool(inc["muted"]) if "muted" in inc else bool(desc_layer.get("default_muted", False))
            l_solo = bool(inc.get("solo", False))
            normalized_layers.append({
                "item_id": lid,
                "pre_gain_db": l_pre_gain,
                "volume": l_vol,
                "muted": l_muted,
                "solo": l_solo,
            })

    result = {
        "item_id": descriptor["item_id"],
        "target_id": target_id,
        "is_multitrack": bool(descriptor.get("is_multitrack")),
        "main_start_frame": main_start_frame,
        "main_end_frame": main_end_frame,
        "main_start_sec": main_start_sec,
        "main_end_sec": main_end_sec,
        "cuts": normalized_cuts,
        "pre_gain_db": pre_gain_db,
        "volume": volume,
        "normalize": bool(raw_state.get("normalize", False)),
        "target_peak_db": target_peak_db,
        "output_format": output_format,
        "view": {
            "waveform_zoom": zoom,
            "view_start_frame": view_start_frame,
            "selected_cut_id": selected_cut_id,
        },
    }
    if descriptor.get("is_multitrack"):
        result["layers"] = normalized_layers
    return result


def _resolve_descriptor_target_id(
    target_id: str | None,
    by_id: dict[str, dict[str, Any]],
) -> str | None:
    if not target_id:
        return None
    parsed = _parse_target_item_id(target_id)
    candidate_tid = f"item:{parsed}" if parsed is not None else str(target_id)
    if candidate_tid in by_id:
        return candidate_tid
    if parsed is not None:
        for tid, desc in by_id.items():
            if desc.get("is_multitrack") and any(int(layer["item_id"]) == parsed for layer in (desc.get("layers") or [])):
                return tid
    return None


class SimpleMediaEditorEngine(EditorEngine):
    engine_id = "simple_media"

    def default_session_data(self, db: Session, project: models.ProjectItem) -> dict[str, Any]:
        targets = _collect_targets(db, project, project_kind=getattr(project, "project_kind", None))
        source_targets = [item for role, item in targets if role == "source"]
        first_item = source_targets[0] if source_targets else (targets[0][1] if targets else None)
        return {
            "active_target_id": _target_id(first_item) if first_item else None,
            "targets": {},
        }

    def build_project_session(
        self,
        db: Session,
        project: models.ProjectItem,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        target_pairs = _collect_targets(db, project, project_kind=getattr(project, "project_kind", None))
        descriptors = [_describe_target(item, role=role) for role, item in target_pairs]
        by_id = {d["id"]: d for d in descriptors}

        stored = project_manifest.read_project_session(project)
        if isinstance(stored, dict) and stored.get("engine") == self.engine_id:
            data = copy.deepcopy(stored.get("data") or {})
        else:
            data = self.default_session_data(db, project)

        data.setdefault("targets", {})
        if not by_id:
            return {
                "session_data": {"active_target_id": None, "targets": data["targets"]},
                "targets": [],
                "current_target": None,
                "is_empty": True,
                "capabilities": {
                    "cut": False,
                    "volume": False,
                    "normalize": False,
                    "export": False,
                    "checkpoints": True,
                },
            }

        requested_tid = None
        if target_id:
            resolved_tid = _resolve_descriptor_target_id(target_id, by_id)
            if not resolved_tid:
                raise ValueError("Editor target is not part of this project")
            requested_tid = resolved_tid
        elif data.get("active_target_id") in by_id:
            requested_tid = str(data["active_target_id"])
        else:
            source_first = next((d["id"] for d in descriptors if d["role"] == "source"), None)
            requested_tid = source_first or descriptors[0]["id"]

        current = by_id[requested_tid]
        data["active_target_id"] = requested_tid
        return {
            "session_data": data,
            "targets": descriptors,
            "current_target": current,
            "is_empty": False,
            "is_multitrack": bool(current.get("is_multitrack")),
            "capabilities": {
                "cut": True,
                "volume": current["media_kind"] == "audio" or bool(current.get("has_audio")),
                "normalize": current["media_kind"] == "audio",
                "export": True,
                "render_project": True,
                "checkpoints": True,
            },
        }

    def build_ephemeral_session(
        self,
        db: Session,
        root: models.Item,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        target_pairs = _collect_targets(db, root)
        descriptors = [_describe_target(item, role="source") for _, item in target_pairs]
        by_id = {d["id"]: d for d in descriptors}
        if not by_id:
            raise ValueError("This item has no playable media for the Simple Media Editor")

        requested_tid = None
        if target_id:
            resolved_tid = _resolve_descriptor_target_id(target_id, by_id)
            if not resolved_tid:
                raise ValueError("Editor target is not part of this item")
            requested_tid = resolved_tid
        else:
            requested_tid = descriptors[0]["id"]

        current = by_id[requested_tid]
        return {
            "session_data": {
                "active_target_id": requested_tid,
                "targets": {},
            },
            "targets": descriptors,
            "current_target": current,
            "is_empty": False,
            "is_multitrack": bool(current.get("is_multitrack")),
            "capabilities": {
                "cut": True,
                "volume": current["media_kind"] == "audio" or bool(current.get("has_audio")),
                "normalize": current["media_kind"] == "audio",
                "export": True,
                "render_project": False,
                "checkpoints": False,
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
            raise ValueError("Simple Media session data must be a JSON object")

        target_pairs = _collect_targets(db, project, project_kind=getattr(project, "project_kind", None))
        descriptors = {_target_id(item): _describe_target(item, role=role) for role, item in target_pairs}

        merged_targets = copy.deepcopy(existing_data.get("targets") or {})
        incoming_targets = incoming_data.get("targets")
        if isinstance(incoming_targets, dict):
            for tid, raw_state in incoming_targets.items():
                norm_tid = _resolve_descriptor_target_id(str(tid), descriptors)
                if not norm_tid:
                    raise ValueError(f"Target '{tid}' is not part of this project")
                merged_targets[norm_tid] = _normalize_target_state(norm_tid, raw_state, descriptors[norm_tid])

        # Support direct single-target payload (used during initial promotion)
        if not isinstance(incoming_targets, dict) and (
            incoming_data.get("target_id") is not None or incoming_data.get("item_id") is not None
        ):
            raw_tid = incoming_data.get("target_id") or f"item:{incoming_data.get('item_id')}"
            norm_tid = _resolve_descriptor_target_id(str(raw_tid), descriptors)
            if not norm_tid:
                raise ValueError(f"Target '{raw_tid}' is not part of this project")
            merged_targets[norm_tid] = _normalize_target_state(norm_tid, incoming_data, descriptors[norm_tid])

        active_target_id = incoming_data.get("active_target_id", existing_data.get("active_target_id"))
        if active_target_id is not None:
            norm_active = _resolve_descriptor_target_id(str(active_target_id), descriptors)
            if descriptors and not norm_active:
                raise ValueError("Active target is not part of this project")
            active_target_id = norm_active or str(active_target_id)

        return {
            "active_target_id": active_target_id,
            "targets": merged_targets,
        }


def _describe_explicit_layers_target(
    db: Session,
    source: models.Item,
    req_layers: list[schemas.MediaEditLayer],
) -> dict[str, Any]:
    """Build a virtual multitrack descriptor from explicit aligned audio item IDs."""
    seen_ids: set[int] = set()
    layer_items: list[models.Item] = []
    for entry in req_layers:
        lid = int(entry.item_id)
        if lid in seen_ids:
            continue
        seen_ids.add(lid)
        item = crud.get_item(db, lid)
        if not item or item.type not in AUDIO_TYPES:
            raise ValueError(f"Layer item #{lid} is not a playable audio item")
        if not Path(item.absolute_path).resolve().is_file():
            raise ValueError(f"Layer '{_title(item)}' is missing from disk")
        layer_items.append(item)
    if len(layer_items) < 2:
        raise ValueError("Multitrack layer export requires at least two audio layers")

    layers: list[dict[str, Any]] = []
    common_sr: int | None = None
    max_channels = 1
    durations: list[float] = []
    raw_frames: list[int] = []
    same_sr = True
    for item in layer_items:
        p = Path(item.absolute_path).resolve()
        info = sf.info(str(p))
        sr = int(info.samplerate)
        ch = int(info.channels)
        frames = int(info.frames)
        dur = float(info.duration)
        if common_sr is None:
            common_sr = sr
        elif common_sr != sr:
            same_sr = False
        max_channels = max(max_channels, ch)
        if dur > 0:
            durations.append(dur)
        if frames > 0:
            raw_frames.append(frames)
        layers.append({
            "item_id": item.id,
            "label": _title(item),
            "filename": p.name,
            "filepath": str(p),
            "type": item.type,
            "waveform_url": f"/items/{item.id}/waveform",
            "stream_url": f"/items/{item.id}/stream",
            "duration_seconds": dur,
            "sample_rate": sr,
            "channels": ch,
            "frames": frames,
            "is_mixdown": False,
            "default_muted": False,
            "pre_gain_db": 0.0,
            "volume": 1.0,
            "muted": False,
            "solo": False,
        })

    sr = common_sr or 44100
    if same_sr and raw_frames:
        common_frames = min(raw_frames)
        common_duration = common_frames / float(sr)
    elif durations:
        common_duration = min(durations)
        common_frames = int(round(common_duration * sr))
    else:
        raise ValueError("Selected audio layers have no readable frames")

    return {
        "id": _target_id(source),
        "item_id": source.id,
        "label": _title(source),
        "filename": Path(source.absolute_path).name,
        "type": source.type,
        "media_kind": "audio",
        "role": "source",
        "storage_mode": getattr(source, "storage_mode", "managed"),
        "is_multitrack": True,
        "layer_count": len(layers),
        "layers": layers,
        "realtime_graph": None,
        "stream_url": None,
        "waveform_url": None,
        "duration_seconds": common_duration,
        "sample_rate": sr,
        "channels": max_channels,
        "frames": common_frames,
        "cut_origin_summary": _cut_origin_summary(item),
    }


def _resolve_export_source(db: Session, request: schemas.MediaExportRequest) -> tuple[models.Item, dict[str, Any]]:
    source = crud.get_item(db, request.source_item_id)
    if not source:
        raise ValueError("Source item not found")
    export_mode = getattr(request, "export_mode", "mix")
    req_layers = list(request.layers or [])

    if isinstance(source, models.MultitrackItem):
        parsed = _parse_target_item_id(request.target_id)
        if parsed is not None and parsed != source.id and export_mode != "multitrack":
            stem = crud.get_item(db, parsed)
            if not stem or stem.parent_id != source.id or stem.type not in AUDIO_TYPES:
                raise ValueError("Selected stem is not part of this multitrack")
            source = stem
        else:
            descriptor = _describe_target(source)
            if not descriptor.get("layers") or not descriptor.get("frames"):
                raise ValueError(f"Multitrack '{_title(source)}' has no playable audio stems on disk")
            return source, descriptor
    elif len(req_layers) >= 2:
        # Allow exporting aligned sibling audio stems from any ProjectItem, FolderItem, or audio item
        return source, _describe_explicit_layers_target(db, source, req_layers)
    elif isinstance(source, models.FolderItem) and request.target_id:
        parsed = _parse_target_item_id(request.target_id)
        if parsed is not None:
            candidate = crud.get_item(db, parsed)
            if candidate and (candidate.type in SINGLE_MEDIA_TYPES or isinstance(candidate, models.MultitrackItem)):
                source = candidate
                if isinstance(source, models.MultitrackItem):
                    descriptor = _describe_target(source)
                    if not descriptor.get("layers") or not descriptor.get("frames"):
                        raise ValueError(f"Multitrack '{_title(source)}' has no playable audio stems on disk")
                    return source, descriptor

    if export_mode == "multitrack":
        raise ValueError("Multitrack export requires a multitrack source or at least two audio layers")
    if source.type not in SINGLE_MEDIA_TYPES:
        raise ValueError("Choose one playable audio or video file to export")
    source_path = Path(source.absolute_path).resolve()
    if not source_path.is_file():
        raise ValueError(f"'{_title(source)}' is missing from disk")
    descriptor = _describe_target(source)
    return source, descriptor


def _export_segments_for_request(
    request: schemas.MediaExportRequest,
    descriptor: dict[str, Any],
) -> list[dict[str, Any]]:
    media_kind = descriptor["media_kind"]
    if media_kind == "audio":
        total_frames = int(descriptor.get("frames") or 0)
        sample_rate = int(descriptor.get("sample_rate") or 44100)
        if total_frames <= 0:
            raise ValueError("Source audio has no readable frames")
        if request.segments:
            segments = media_editor._normalize_segments(request.segments, total_frames)
            for seg in segments:
                seg["start_sec"] = seg["start_frame"] / sample_rate
                seg["end_sec"] = seg["end_frame"] / sample_rate
            return segments
        start_f = 0 if request.main_start_frame is None else int(request.main_start_frame)
        end_f = total_frames if request.main_end_frame is None else int(request.main_end_frame)
        if request.main_start_frame is None and request.main_start_sec is not None:
            start_f = int(round(float(request.main_start_sec) * sample_rate))
        if request.main_end_frame is None and request.main_end_sec is not None:
            end_f = int(round(float(request.main_end_sec) * sample_rate))
        if start_f < 0 or end_f <= start_f or end_f > total_frames:
            raise ValueError("Export range is outside the available audio")
        return [{
            "id": "main",
            "start_frame": start_f,
            "end_frame": end_f,
            "start_sec": start_f / sample_rate,
            "end_sec": end_f / sample_rate,
            "label": "main",
        }]

    duration_sec = descriptor.get("duration_seconds")
    if request.segments:
        out = []
        for idx, seg in enumerate(request.segments, start=1):
            s_sec = float(seg.start_frame) / 1000.0
            e_sec = float(seg.end_frame) / 1000.0
            if s_sec < 0 or e_sec <= s_sec:
                raise ValueError(f"Cut segment {seg.id!r} must have a positive range")
            if duration_sec is not None and e_sec > float(duration_sec) + 0.1:
                raise ValueError(f"Cut segment {seg.id!r} exceeds the available video")
            out.append({
                "id": seg.id,
                "start_sec": s_sec,
                "end_sec": e_sec,
                "label": seg.label or f"part-{idx:02d}",
            })
        return out

    start_s = 0.0 if request.main_start_sec is None else float(request.main_start_sec)
    end_s = float(request.main_end_sec) if request.main_end_sec is not None else (
        float(duration_sec) if duration_sec is not None else None
    )
    if start_s < 0 or (end_s is not None and end_s <= start_s):
        raise ValueError("Export range must be positive")
    if duration_sec is not None and end_s is not None and end_s > float(duration_sec) + 0.1:
        raise ValueError("Export range exceeds the available video")
    return [{
        "id": "main",
        "start_sec": start_s,
        "end_sec": end_s,
        "label": "main",
    }]


def _resolve_export_destination_dir(
    db: Session,
    source: models.Item,
    destination: schemas.MediaExportDestination,
) -> tuple[Path, models.Vault | None, int | None, models.ProjectItem | None]:
    mode = destination.mode
    if mode == "project":
        if not destination.project_id:
            raise ValueError("Choose a project before rendering")
        project = db.query(models.ProjectItem).filter(models.ProjectItem.id == destination.project_id).first()
        if not project:
            raise ValueError("Project not found")
        vault = vaults.get_vault(db, project.vault_id)
        if destination.folder_id is not None:
            folder = db.query(models.FolderItem).filter(models.FolderItem.id == destination.folder_id).first()
            if not folder or folder.vault_id != project.vault_id:
                raise ValueError("Destination folder was not found in the selected project")
            owning = project_service._find_owning_project(db, folder)
            if folder.id != project.id and (owning is None or owning.id != project.id):
                raise ValueError("Destination folder does not belong to the selected project")
            if getattr(folder, "storage_mode", "managed") != "managed":
                raise ValueError("Cannot export into an external reference folder")
            output_dir = Path(folder.absolute_path).resolve()
            output_dir.mkdir(parents=True, exist_ok=True)
            return output_dir, vault, folder.id, project
        output_dir = project_service.project_stage_directory(project, "cuts")
        return output_dir, vault, project.id, project

    if mode == "external_folder":
        raw_dir = (destination.directory_path or "").strip()
        if not raw_dir:
            raise ValueError("Choose a destination folder on disk")
        directory = Path(raw_dir).resolve()
        if not directory.exists() or not directory.is_dir():
            raise ValueError("Destination folder does not exist on disk")
        return directory, None, None, None

    # mode == "vault" (default): strictly inside vault_store, never beside an external_reference!
    vault = (
        vaults.get_vault(db, destination.vault_id)
        if destination.vault_id is not None
        else vaults.get_vault(db, source.vault_id) or vaults.ensure_default_vault(db)
    )
    if not vault:
        raise ValueError("Destination vault not found")
    store = vaults.vault_store(vault).resolve()
    store.mkdir(parents=True, exist_ok=True)

    if destination.folder_id is not None:
        folder = db.query(models.FolderItem).filter(models.FolderItem.id == destination.folder_id).first()
        if not folder or folder.vault_id != vault.id:
            raise ValueError("Destination folder was not found in the selected vault")
        if isinstance(folder, models.ProjectItem):
            raise ValueError("Use project render mode to save directly inside a project")
        if getattr(folder, "storage_mode", "managed") != "managed":
            raise ValueError("Cannot export into an uncollected external reference folder")
        folder_path = Path(folder.absolute_path).resolve()
        if not project_service._is_within(store, folder_path):
            raise ValueError("Destination folder is outside its owning vault")
        folder_path.mkdir(parents=True, exist_ok=True)
        return folder_path, vault, folder.id, None

    # Default vault folder when folder_id is omitted:
    # Keep managed loose files in their same vault subfolder if outside any project;
    # keep external references (and project-owned sources) strictly in the vault root!
    source_path = Path(source.absolute_path).resolve()
    owning_project = project_service._find_owning_project(db, source)
    if (
        getattr(source, "storage_mode", "managed") == "managed"
        and source.vault_id == vault.id
        and owning_project is None
        and project_service._is_within(store, source_path)
    ):
        return source_path.parent, vault, source.parent_id, None
    return store, vault, None, None


def _plan_export_outputs(
    db: Session,
    source: models.Item,
    descriptor: dict[str, Any],
    request: schemas.MediaExportRequest,
) -> dict[str, Any]:
    media_kind = descriptor["media_kind"]
    export_mode = getattr(request, "export_mode", "mix")
    is_virtual = bool(getattr(request, "virtual", False))
    output_format = str(request.output_format or _default_output_format(media_kind)).lower()
    if is_virtual:
        if media_kind != "audio":
            raise ValueError("Virtual cuts are only supported for audio sources")
        if request.destination.mode == "external_folder":
            raise ValueError("External folder exports must render real audio files (disable Virtual cut)")
    if export_mode == "multitrack":
        if media_kind != "audio" or not descriptor.get("is_multitrack"):
            raise ValueError("Multitrack export requires a multitrack source or at least two audio layers")
        if not is_virtual and output_format != "wav":
            raise ValueError("Multitrack layer export only supports WAV output")
    allowed = VIDEO_OUTPUT_FORMATS if media_kind == "video" else AUDIO_OUTPUT_FORMATS
    if output_format not in allowed:
        raise ValueError(f"Output format '{output_format}' is not supported for {media_kind}")
    if output_format == "mp3" and not shutil.which("ffmpeg"):
        raise ValueError("MP3 conversion requires FFmpeg")
    if media_kind == "video" and not shutil.which("ffmpeg"):
        raise ValueError("Video export requires FFmpeg")
    if not _MIN_GAIN_DB <= float(request.pre_gain_db) <= _MAX_PRE_GAIN_DB:
        raise ValueError("Pre-gain must be between -60 and +48 dB")
    if not 0.0 <= float(request.volume) <= 1.0:
        raise ValueError("Volume must be between 0 and 1")
    if not -60.0 <= float(request.target_peak_db) <= 0.0:
        raise ValueError("Normalization target must be between -60 and 0 dB")
    if request.destination.bitrate_kbps < 32 or request.destination.bitrate_kbps > 512:
        raise ValueError("MP3 bitrate must be between 32 and 512 kbps")
    if descriptor.get("is_multitrack"):
        _resolve_multitrack_export_layers(descriptor, request)

    segments = _export_segments_for_request(request, descriptor)
    output_dir, vault, parent_id, project = _resolve_export_destination_dir(db, source, request.destination)

    source_path = Path(source.absolute_path).resolve()
    default_base = Path(source.absolute_path).stem or _title(source)
    if request.destination.filename:
        raw_stem = Path(request.destination.filename).stem or request.destination.filename
        base_name = media_editor._clean_name(raw_stem, default_base)
    elif request.destination.mode == "project":
        base_name = media_editor._clean_name(default_base, "export")
    else:
        base_name = media_editor._clean_name(f"{default_base}_export", "export")

    extension = virtual_cut.VIRTUAL_CUT_EXT if is_virtual else ("" if export_mode == "multitrack" else f".{output_format}")
    is_multi = len(segments) > 1 or bool(request.segments)
    plans: list[dict[str, Any]] = []
    for index, segment in enumerate(segments, start=1):
        if is_multi:
            label = media_editor._clean_name(segment.get("label") or f"part-{index:02d}", f"part-{index:02d}")
            filename = f"{base_name}-{label}{extension}"
        else:
            label = str(segment.get("label") or "main")
            filename = f"{base_name}{extension}"
        planned_path = (output_dir / filename).resolve()
        if planned_path == source_path:
            raise ValueError("Export destination cannot overwrite the source file; choose another name or folder")
        plans.append({
            "segment": segment,
            "label": label,
            "base_path": planned_path,
        })

    return {
        "source": source,
        "descriptor": descriptor,
        "media_kind": media_kind,
        "export_mode": export_mode,
        "output_format": output_format,
        "segments": segments,
        "output_dir": output_dir,
        "vault": vault,
        "parent_id": parent_id,
        "project": project,
        "plans": plans,
    }


def _path_exists_for_mode(db: Session, path: Path, mode: str) -> bool:
    if mode == "external_folder":
        return path.exists()
    return media_editor._output_path_exists(db, path)


def export_conflicts(db: Session, request: schemas.MediaExportRequest) -> list[dict[str, str]]:
    source, descriptor = _resolve_export_source(db, request)
    planned = _plan_export_outputs(db, source, descriptor, request)
    mode = request.destination.mode
    reserved: set[str] = set()
    conflicts: list[dict[str, str]] = []
    for plan in planned["plans"]:
        path = plan["base_path"]
        key = media_editor._path_key(path)
        if key in reserved or _path_exists_for_mode(db, path, mode):
            conflicts.append({"filename": path.name, "cut_label": plan["label"]})
        reserved.add(key)
    return conflicts


def _next_export_version_path(
    db: Session,
    base_path: Path,
    reserved: set[str],
    mode: str,
    *,
    is_dir: bool = False,
) -> Path:
    stem = base_path.name if is_dir else (base_path.stem or "export")
    suffix = "" if is_dir else base_path.suffix
    counter = 2
    while True:
        candidate = base_path.with_name(f"{stem}.{counter}{suffix}")
        if media_editor._path_key(candidate) not in reserved and not _path_exists_for_mode(db, candidate, mode):
            return candidate
        counter += 1


def _render_video_segment(
    source_path: Path,
    segment: dict[str, Any],
    final_path: Path,
    *,
    output_format: str,
    pre_gain_db: float,
    volume: float,
    has_audio: bool,
) -> Path:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise ValueError("Video export requires FFmpeg")
    final_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = final_path.parent / f".{final_path.stem}.{uuid.uuid4().hex}.{output_format}"

    start_sec = max(0.0, float(segment.get("start_sec") or 0.0))
    end_sec = segment.get("end_sec")
    duration_arg: list[str] = []
    if end_sec is not None:
        dur = max(0.01, float(end_sec) - start_sec)
        duration_arg = ["-t", f"{dur:.6f}"]

    gain_db = float(pre_gain_db) + (20.0 * (0.0 if volume <= 0 else __import__("math").log10(volume)) if volume > 0 else -60.0)
    needs_audio_filter = has_audio and (abs(float(pre_gain_db)) > 1e-4 or abs(float(volume) - 1.0) > 1e-4)
    same_container = source_path.suffix.lower() == f".{output_format}"

    try:
        if same_container and not needs_audio_filter:
            copy_cmd = [
                executable, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{start_sec:.6f}",
                "-i", str(source_path),
                *duration_arg,
                "-c", "copy",
                str(tmp_path),
            ]
            res = subprocess.run(copy_cmd, capture_output=True, text=True, check=False)
            if res.returncode == 0 and tmp_path.is_file():
                tmp_path.replace(final_path)
                return final_path
            tmp_path.unlink(missing_ok=True)

        vcodec = "libvpx-vp9" if output_format == "webm" else "libx264"
        acodec = "libopus" if output_format == "webm" else "aac"
        reencode_cmd = [
            executable, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start_sec:.6f}",
            "-i", str(source_path),
            *duration_arg,
            "-c:v", vcodec,
        ]
        if has_audio:
            if needs_audio_filter:
                reencode_cmd.extend(["-af", f"volume={gain_db:.3f}dB"])
            reencode_cmd.extend(["-c:a", acodec])
        else:
            reencode_cmd.append("-an")
        reencode_cmd.append(str(tmp_path))
        res = subprocess.run(reencode_cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0 or not tmp_path.is_file():
            raise ValueError(res.stderr.strip() or "FFmpeg could not export the video")
        tmp_path.replace(final_path)
        return final_path
    finally:
        tmp_path.unlink(missing_ok=True)


def _render_resampled_multitrack_wav(
    layers: list[dict[str, Any]],
    segment: dict[str, Any],
    output: Path,
    sample_rate: int,
    global_gain_db: float,
    normalize: bool,
    target_peak_db: float,
) -> None:
    """Fallback summed render when stems have mismatched sample rates."""
    start_sec = float(segment["start_frame"]) / float(sample_rate)
    end_sec = float(segment["end_frame"]) / float(sample_rate)
    frame_count = max(1, int(segment["end_frame"]) - int(segment["start_frame"]))
    mix = np.zeros((frame_count, 2), dtype=np.float32)
    global_gain = 10.0 ** (global_gain_db / 20.0)

    for layer in layers:
        if layer["muted"]:
            continue
        with sf.SoundFile(str(layer["path"]), "r") as reader:
            src_sr = int(reader.samplerate)
            src_start = max(0, min(len(reader), int(round(start_sec * src_sr))))
            src_end = max(src_start, min(len(reader), int(round(end_sec * src_sr))))
            reader.seek(src_start)
            data = reader.read(max(0, src_end - src_start), dtype="float32", always_2d=True)
        stereo = media_editor._to_stereo(data)
        if len(stereo) == 0:
            continue
        if len(stereo) != frame_count:
            x_old = np.linspace(0.0, 1.0, num=len(stereo), dtype=np.float64)
            x_new = np.linspace(0.0, 1.0, num=frame_count, dtype=np.float64)
            stereo = np.column_stack((
                np.interp(x_new, x_old, stereo[:, 0]),
                np.interp(x_new, x_old, stereo[:, 1]),
            )).astype(np.float32)
        gain = float(layer.get("pre_gain_linear", 1.0)) * float(layer.get("volume", 1.0))
        mix += stereo * gain

    mix *= global_gain
    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if normalize and peak > 0.0:
        mix *= (10.0 ** (target_peak_db / 20.0)) / peak
    sf.write(str(output), np.clip(mix, -1.0, 1.0), sample_rate, subtype="FLOAT")


def _resolve_multitrack_export_layers(
    descriptor: dict[str, Any],
    request: schemas.MediaExportRequest,
) -> list[dict[str, Any]]:
    req_by_id = {int(layer.item_id): layer for layer in (request.layers or [])}
    merged: list[dict[str, Any]] = []
    for desc_layer in descriptor.get("layers") or []:
        lid = int(desc_layer["item_id"])
        stem_path = Path(str(desc_layer.get("filepath") or "")).resolve()
        if not stem_path.is_file():
            continue
        req_layer = req_by_id.get(lid)
        pre_gain_db = float(req_layer.pre_gain_db if req_layer is not None else desc_layer.get("pre_gain_db", 0.0))
        if not _MIN_GAIN_DB <= pre_gain_db <= _MAX_PRE_GAIN_DB:
            raise ValueError("Track gain must be between -60 and +48 dB")
        if req_layer is not None and req_layer.volume is not None:
            volume = float(req_layer.volume)
        else:
            volume = float(desc_layer.get("volume", 1.0))
        if not 0.0 <= volume <= 1.0:
            raise ValueError("Track volume must be between 0 and 1")
        muted = bool(req_layer.muted) if req_layer is not None else bool(desc_layer.get("default_muted", False))
        solo = bool(getattr(req_layer, "solo", False)) if req_layer is not None else False
        merged.append({
            "item_id": lid,
            "path": stem_path,
            "pre_gain_db": pre_gain_db,
            "pre_gain_linear": 10.0 ** (pre_gain_db / 20.0),
            "volume": volume,
            "gain_db": 0.0,
            "muted": muted,
            "solo": solo,
            "sample_rate": int(desc_layer.get("sample_rate") or descriptor.get("sample_rate") or 44100),
            "channels": int(desc_layer.get("channels") or 2),
            "frames": int(desc_layer.get("frames") or 0),
        })

    if not merged:
        raise ValueError("Multitrack has no playable audio files on disk")
    any_solo = any(layer["solo"] for layer in merged)
    if any_solo:
        for layer in merged:
            layer["muted"] = not layer["solo"]
    if all(layer["muted"] for layer in merged):
        raise ValueError("Unmute or solo at least one track before exporting")
    return merged


def _render_single_channel_output(
    source: models.Item,
    descriptor: dict[str, Any],
    segment: dict[str, Any],
    final_path: Path,
    request: schemas.MediaExportRequest,
) -> Path:
    source_path = Path(source.absolute_path).resolve()
    if descriptor["media_kind"] == "video":
        return _render_video_segment(
            source_path,
            segment,
            final_path,
            output_format=str(request.output_format),
            pre_gain_db=float(request.pre_gain_db),
            volume=float(request.volume),
            has_audio=bool(descriptor.get("has_audio", True)),
        )

    sample_rate = int(descriptor.get("sample_rate") or 44100)
    output_format = str(request.output_format).lower()
    final_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path = final_path.parent / f".{final_path.stem}.{uuid.uuid4().hex}.wav"
    converted_path = final_path.parent / f".{final_path.stem}.{uuid.uuid4().hex}.{output_format}"
    try:
        if descriptor.get("is_multitrack"):
            resolved_layers = _resolve_multitrack_export_layers(descriptor, request)
            global_vol = max(0.0, min(1.0, float(request.volume)))
            global_gain_db = float(request.pre_gain_db) + (20.0 * math.log10(global_vol) if global_vol > 1e-6 else -120.0)
            active_layers = [l for l in resolved_layers if not l["muted"]]
            same_sr = all(l["sample_rate"] == sample_rate for l in active_layers)
            all_long_enough = all(l["frames"] >= int(segment["end_frame"]) for l in active_layers)
            if same_sr and all_long_enough:
                media_editor._render_mix_wav(
                    resolved_layers,
                    segment,
                    wav_path,
                    sample_rate,
                    global_gain_db,
                    bool(request.normalize),
                    float(request.target_peak_db),
                )
            else:
                _render_resampled_multitrack_wav(
                    resolved_layers,
                    segment,
                    wav_path,
                    sample_rate,
                    global_gain_db,
                    bool(request.normalize),
                    float(request.target_peak_db),
                )
        else:
            layer = {
                "item": source,
                "path": source_path,
                "pre_gain_db": float(request.pre_gain_db),
                "pre_gain_linear": 10.0 ** (float(request.pre_gain_db) / 20.0),
                "volume": float(request.volume),
                "gain_db": 0.0,
                "muted": False,
                "channels": int(descriptor.get("channels") or 2),
                "frames": int(descriptor.get("frames") or 0),
            }
            media_editor._render_mix_wav(
                [layer],
                segment,
                wav_path,
                sample_rate,
                0.0,
                bool(request.normalize),
                float(request.target_peak_db),
            )
        if output_format == "mp3":
            media_editor._convert_mp3(wav_path, converted_path, int(request.destination.bitrate_kbps))
            converted_path.replace(final_path)
        else:
            wav_path.replace(final_path)
        return final_path
    finally:
        wav_path.unlink(missing_ok=True)
        converted_path.unlink(missing_ok=True)


def _render_multitrack_cut_dir(
    db: Session,
    descriptor: dict[str, Any],
    segment: dict[str, Any],
    target_dir: Path,
    request: schemas.MediaExportRequest,
) -> list[dict[str, Any]]:
    """Slice active layers into a phase-aligned directory with uniform relative normalization."""
    resolved_layers = _resolve_multitrack_export_layers(descriptor, request)
    active_layers = [layer for layer in resolved_layers if not layer["muted"]]
    if not active_layers:
        raise ValueError("Unmute or solo at least one track before exporting")

    sample_rate = int(descriptor.get("sample_rate") or 44100)
    start_frame = int(segment["start_frame"])
    end_frame = int(segment["end_frame"])
    frame_count = max(1, end_frame - start_frame)
    start_sec = float(start_frame) / float(sample_rate)
    end_sec = float(end_frame) / float(sample_rate)
    global_vol = max(0.0, min(1.0, float(request.volume)))
    global_gain = (10.0 ** (float(request.pre_gain_db) / 20.0)) * global_vol

    desc_by_id = {int(d["item_id"]): d for d in (descriptor.get("layers") or [])}
    buffers: list[tuple[dict[str, Any], np.ndarray]] = []
    max_peak = 0.0

    for layer in active_layers:
        with sf.SoundFile(str(layer["path"]), "r") as reader:
            src_sr = int(reader.samplerate)
            src_ch = int(reader.channels)
            if src_sr == sample_rate:
                reader.seek(max(0, min(len(reader), start_frame)))
                data = reader.read(frame_count, dtype="float32", always_2d=True)
                if len(data) < frame_count:
                    padded = np.zeros((frame_count, src_ch), dtype=np.float32)
                    padded[: len(data)] = data
                    data = padded
            else:
                src_start = max(0, min(len(reader), int(round(start_sec * src_sr))))
                src_end = max(src_start, min(len(reader), int(round(end_sec * src_sr))))
                reader.seek(src_start)
                raw = reader.read(max(0, src_end - src_start), dtype="float32", always_2d=True)
                data = np.zeros((frame_count, src_ch), dtype=np.float32)
                if len(raw) > 0:
                    x_old = np.linspace(0.0, 1.0, num=len(raw), dtype=np.float64)
                    x_new = np.linspace(0.0, 1.0, num=frame_count, dtype=np.float64)
                    for ch_idx in range(src_ch):
                        data[:, ch_idx] = np.interp(x_new, x_old, raw[:, ch_idx]).astype(np.float32)

        gain = float(layer.get("pre_gain_linear", 1.0)) * float(layer.get("volume", 1.0)) * global_gain
        data = data * gain
        if data.size:
            max_peak = max(max_peak, float(np.max(np.abs(data))))
        buffers.append((layer, data))

    scale = 1.0
    if bool(request.normalize) and max_peak > 0.0:
        scale = (10.0 ** (float(request.target_peak_db) / 20.0)) / max_peak

    disk_guard.assert_disk_write_allowed(db, target_dir, reason="media_export_multitrack")
    target_dir.mkdir(parents=True, exist_ok=True)
    written: list[dict[str, Any]] = []
    for idx, (layer, data) in enumerate(buffers, start=1):
        desc = desc_by_id.get(int(layer["item_id"])) or {}
        raw_stem = Path(str(desc.get("filename") or layer["path"].name)).stem
        clean_label = media_editor._clean_name(raw_stem, f"layer_{idx:02d}")
        out_path = target_dir / f"{idx:02d}_{clean_label}.wav"
        scaled = np.clip(data * scale, -1.0, 1.0)
        sf.write(str(out_path), scaled, sample_rate, subtype="PCM_24")
        written.append({
            "path": out_path,
            "source_item_id": int(layer["item_id"]),
            "label": str(desc.get("label") or raw_stem),
            "sample_rate": sample_rate,
            "channels": int(scaled.shape[1]) if scaled.ndim == 2 else 1,
            "frames": int(scaled.shape[0]),
            "duration_seconds": float(scaled.shape[0]) / float(sample_rate),
        })
    return written


def _item_portable_ref(db: Session, item: models.Item) -> tuple[str | None, str | None, str | None]:
    v = vaults.get_vault(db, item.vault_id) if item.vault_id else None
    if not v:
        return None, None, None
    store = vaults.vault_store(v).resolve()
    try:
        uri = portable_paths.to_portable_uri(Path(item.absolute_path).resolve(), vault_store=store)
    except Exception:
        uri = str(item.absolute_path)
    return getattr(v, "vault_uid", None), v.name, uri


def _build_cut_origin(
    db: Session,
    source: models.Item,
    descriptor: dict[str, Any],
    segment: dict[str, Any],
    request: schemas.MediaExportRequest,
    export_mode: str,
) -> dict[str, Any]:
    src_uid, src_vname, src_uri = _item_portable_ref(db, source)
    layers_meta: list[dict[str, Any]] = []
    if descriptor.get("is_multitrack"):
        req_by_id = {int(l.item_id): l for l in (request.layers or [])}
        for dlayer in descriptor.get("layers") or []:
            lid = int(dlayer["item_id"])
            l_item = crud.get_item(db, lid)
            l_uid, _, l_uri = _item_portable_ref(db, l_item) if l_item else (None, None, None)
            rl = req_by_id.get(lid)
            layers_meta.append({
                "item_id": lid,
                "vault_uid": l_uid,
                "portable_uri": l_uri,
                "label": str(dlayer.get("label") or Path(str(dlayer.get("filename") or "")).stem),
                "pre_gain_db": float(rl.pre_gain_db if rl is not None else dlayer.get("pre_gain_db", 0.0)),
                "volume": float(rl.volume if (rl is not None and rl.volume is not None) else dlayer.get("volume", 1.0)),
                "muted": bool(rl.muted) if rl is not None else bool(dlayer.get("default_muted", False)),
            })
    return {
        "schema": 1,
        "export_mode": export_mode,
        "source_item_id": int(source.id),
        "source_vault_id": int(source.vault_id) if source.vault_id else None,
        "source_vault_uid": src_uid,
        "source_vault_name": src_vname,
        "source_portable_uri": src_uri,
        "start_frame": int(segment.get("start_frame") or 0),
        "end_frame": int(segment.get("end_frame") or 0),
        "sample_rate": int(descriptor.get("sample_rate") or 48000),
        "normalize": bool(request.normalize),
        "target_peak_db": float(request.target_peak_db),
        "pre_gain_db": float(request.pre_gain_db),
        "volume": float(request.volume),
        "output_format": str(request.output_format),
        "layers": layers_meta,
    }


def _resolve_origin_item(
    db: Session,
    item_id: int | None,
    vault_uid: str | None,
    portable_uri: str | None,
) -> tuple[models.Item | None, Path | None, str | None, str | None]:
    """Resolve an origin item across vaults and portable drive mounts."""
    if item_id is not None:
        it = crud.get_item(db, int(item_id))
        if it and it.type in AUDIO_TYPES:
            p = Path(it.absolute_path).resolve()
            if p.is_file():
                v = vaults.get_vault(db, it.vault_id) if it.vault_id else None
                return it, p, (v.name if v else None), None

    target_vault = None
    if vault_uid:
        target_vault = db.query(models.Vault).filter(models.Vault.vault_uid == vault_uid).first()
    if target_vault is not None and not portable_vaults.is_vault_online(target_vault):
        return None, None, target_vault.name, f"Source vault '{target_vault.name}' is offline"

    if target_vault is not None and portable_uri:
        try:
            store = vaults.vault_store(target_vault).resolve()
            resolved = portable_paths.resolve_portable_path(portable_uri, vault_store=store)
            if resolved and resolved.is_file():
                matched = db.query(models.Item).filter(models.Item.absolute_path == str(resolved)).first()
                if matched:
                    return matched, resolved, target_vault.name, None
        except Exception:
            pass
    return None, None, (target_vault.name if target_vault else None), "Source audio file is missing or its vault is offline"


def _resolve_origin_layers(db: Session, origin: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None, str | None]:
    raw_layers = origin.get("layers") or []
    resolved: list[dict[str, Any]] = []
    vname: str | None = origin.get("source_vault_name")
    if raw_layers:
        for rl in raw_layers:
            it, p, found_vname, err = _resolve_origin_item(
                db, rl.get("item_id"), rl.get("vault_uid"), rl.get("portable_uri")
            )
            if err or it is None or p is None:
                return [], found_vname or vname, err or "A source layer is unavailable"
            vname = found_vname or vname
            info = sf.info(str(p))
            resolved.append({
                "item": it,
                "item_id": int(it.id),
                "path": p,
                "label": rl.get("label") or _title(it),
                "filename": p.name,
                "sample_rate": int(info.samplerate),
                "channels": int(info.channels),
                "frames": int(info.frames),
                "duration_seconds": float(info.duration),
                "pre_gain_db": float(rl.get("pre_gain_db", 0.0)),
                "volume": float(rl.get("volume", 1.0)),
                "muted": bool(rl.get("muted", False)),
            })
        return resolved, vname, None

    it, p, found_vname, err = _resolve_origin_item(
        db, origin.get("source_item_id"), origin.get("source_vault_uid"), origin.get("source_portable_uri")
    )
    if err or it is None or p is None:
        return [], found_vname or vname, err or "Source audio is unavailable"
    info = sf.info(str(p))
    return [{
        "item": it,
        "item_id": int(it.id),
        "path": p,
        "label": _title(it),
        "filename": p.name,
        "sample_rate": int(info.samplerate),
        "channels": int(info.channels),
        "frames": int(info.frames),
        "duration_seconds": float(info.duration),
        "pre_gain_db": float(origin.get("pre_gain_db", 0.0)),
        "volume": float(origin.get("volume", 1.0)),
        "muted": False,
    }], found_vname or vname, None


def get_cut_origin_context(db: Session, item_id: int, context_sec: float = 10.0) -> dict[str, Any]:
    """Return a bounded ±context_sec waveform & playback slice of a cut's original source(s)."""
    item = crud.get_item(db, item_id)
    if not item:
        raise ValueError("Item not found")
    origin = (getattr(item, "attributes", None) or {}).get("cut_origin")
    if not isinstance(origin, dict):
        return {"has_origin": False, "available": False, "item_id": item.id}

    resolved_layers, vname, err = _resolve_origin_layers(db, origin)
    if err or not resolved_layers:
        return {
            "has_origin": True,
            "available": False,
            "item_id": item.id,
            "source_vault_name": vname,
            "reason": err or "Source unavailable",
            "cut_origin": origin,
        }

    sr = int(resolved_layers[0]["sample_rate"])
    total_frames = min(int(l["frames"]) for l in resolved_layers)
    s_frame = max(0, min(total_frames, int(origin.get("start_frame") or 0)))
    e_frame = max(s_frame + 1, min(total_frames, int(origin.get("end_frame") or total_frames)))
    ctx_f = int(round(max(1.0, min(60.0, float(context_sec))) * sr))
    ctx_start = max(0, s_frame - ctx_f)
    ctx_end = min(total_frames, e_frame + ctx_f)
    ctx_frames = max(1, ctx_end - ctx_start)
    ctx_dur = ctx_frames / float(sr)

    is_mt = len(resolved_layers) > 1
    ctx_layers = [
        {
            "item_id": l["item_id"],
            "label": l["label"],
            "filename": l["filename"],
            "filepath": str(l["path"]),
            "type": l["item"].type,
            "waveform_url": f"/items/{l['item_id']}/waveform?start_frame={ctx_start}&end_frame={ctx_end}",
            "stream_url": f"/items/{l['item_id']}/slice-stream?start_frame={ctx_start}&end_frame={ctx_end}",
            "duration_seconds": ctx_dur,
            "sample_rate": sr,
            "channels": l["channels"],
            "frames": ctx_frames,
            "is_mixdown": False,
            "default_muted": l["muted"],
            "pre_gain_db": l["pre_gain_db"],
            "volume": l["volume"],
            "muted": l["muted"],
            "solo": False,
        }
        for l in resolved_layers
    ]
    primary = ctx_layers[0]
    context_target = {
        "id": f"origin:{item.id}:{ctx_start}:{ctx_end}",
        "item_id": primary["item_id"],
        "label": f"{_title(item)} (Original Context)",
        "filename": primary["filename"],
        "type": "multitrack" if is_mt else primary["type"],
        "media_kind": "audio",
        "role": "origin_context",
        "storage_mode": "external_reference",
        "is_multitrack": is_mt,
        "layer_count": len(ctx_layers) if is_mt else 0,
        "layers": ctx_layers if is_mt else [],
        "stream_url": None if is_mt else primary["stream_url"],
        "waveform_url": None if is_mt else primary["waveform_url"],
        "duration_seconds": ctx_dur,
        "sample_rate": sr,
        "channels": max(l["channels"] for l in resolved_layers),
        "frames": ctx_frames,
    }
    return {
        "has_origin": True,
        "available": True,
        "item_id": item.id,
        "source_vault_name": vname,
        "context_sec": float(context_sec),
        "context_start_frame": ctx_start,
        "context_end_frame": ctx_end,
        "source_total_frames": total_frames,
        "selection_start_frame": s_frame - ctx_start,
        "selection_end_frame": e_frame - ctx_start,
        "cut_origin": origin,
        "context_target": context_target,
    }


def recut_item(db: Session, item_id: int, req: schemas.RecutRequest) -> dict[str, Any]:
    """Re-slice an exported SampleItem or MultitrackItem from its original source stem(s)."""
    item = crud.get_item(db, item_id)
    if not item:
        raise ValueError("Item not found")
    origin = (getattr(item, "attributes", None) or {}).get("cut_origin")
    if not isinstance(origin, dict):
        raise ValueError("This item has no stored cut_origin metadata")

    resolved_layers, vname, err = _resolve_origin_layers(db, origin)
    if err or not resolved_layers:
        raise ValueError(err or f"Source vault '{vname or ''}' is offline")

    sr = int(resolved_layers[0]["sample_rate"])
    common_frames = min(int(l["frames"]) for l in resolved_layers)
    s_frame = int(req.start_frame)
    e_frame = int(req.end_frame)
    if s_frame < 0 or e_frame <= s_frame or e_frame > common_frames:
        raise ValueError("Recut frame range is outside the available source audio")

    is_mt_origin = len(resolved_layers) > 1
    export_mode = str(origin.get("export_mode") or ("multitrack" if isinstance(item, models.MultitrackItem) else "mix"))
    req_layer_map = {int(l.item_id): l for l in (req.layers or [])}
    merged_layers = [
        schemas.MediaEditLayer(
            item_id=l["item_id"],
            pre_gain_db=float(req_layer_map[l["item_id"]].pre_gain_db if l["item_id"] in req_layer_map else l["pre_gain_db"]),
            volume=float(
                req_layer_map[l["item_id"]].volume
                if (l["item_id"] in req_layer_map and req_layer_map[l["item_id"]].volume is not None)
                else l["volume"]
            ),
            muted=bool(req_layer_map[l["item_id"]].muted if l["item_id"] in req_layer_map else l["muted"]),
            solo=bool(req_layer_map[l["item_id"]].solo) if l["item_id"] in req_layer_map else False,
        )
        for l in resolved_layers
    ]
    pre_gain_db = float(req.pre_gain_db if req.pre_gain_db is not None else origin.get("pre_gain_db", 0.0))
    volume = float(req.volume if req.volume is not None else origin.get("volume", 1.0))
    normalize = bool(req.normalize if req.normalize is not None else origin.get("normalize", False))
    target_peak_db = float(req.target_peak_db if req.target_peak_db is not None else origin.get("target_peak_db", -1.0))
    output_format = str(origin.get("output_format") or "wav").lower()

    owning_proj = project_service._find_owning_project(db, item)
    if req.mode == "new_version":
        exp_req = schemas.MediaExportRequest(
            source_item_id=int(origin.get("source_item_id") or resolved_layers[0]["item_id"]),
            segments=[schemas.MediaEditSegment(id="cut-01", label=Path(item.absolute_path).stem, start_frame=s_frame, end_frame=e_frame)],
            layers=merged_layers if is_mt_origin else [],
            pre_gain_db=pre_gain_db,
            volume=volume,
            normalize=normalize,
            target_peak_db=target_peak_db,
            output_format=output_format,
            export_mode=export_mode,
            destination=schemas.MediaExportDestination(
                mode="project" if owning_proj else "vault",
                project_id=owning_proj.id if owning_proj else None,
                vault_id=item.vault_id,
                folder_id=item.parent_id if (item.parent_id and item.parent_id != (owning_proj.id if owning_proj else None)) else None,
                filename=Path(item.absolute_path).stem,
                existing_output="new_version",
                set_master=False,
                link_sources=False,
            ),
        )
        res = export_media(db, exp_req)
        if res.get("items"):
            new_id = int(res["items"][0]["id"])
            ctx_id = owning_proj.id if owning_proj else item.parent_id
            if ctx_id:
                reference_service.create_reference(
                    db,
                    schemas.ProjectReferenceCreate(
                        from_item_id=item.id,
                        to_item_id=new_id,
                        relation_kind=link_kinds.KIND_VERSION,
                        visible_in_folder=False,
                    ),
                    context_id=ctx_id,
                    commit=True,
                )
        return {"mode": "new_version", "item_id": item.id, "result": res}

    # mode == "replace": atomically re-render in place preserving ID, folder, title, tags, BPM, and derived link
    segment = {"id": "recut", "label": Path(item.absolute_path).stem, "start_frame": s_frame, "end_frame": e_frame}
    fake_req = schemas.MediaExportRequest(
        source_item_id=int(origin.get("source_item_id") or resolved_layers[0]["item_id"]),
        segments=[schemas.MediaEditSegment(**segment)],
        layers=merged_layers if is_mt_origin else [],
        pre_gain_db=pre_gain_db,
        volume=volume,
        normalize=normalize,
        target_peak_db=target_peak_db,
        output_format=output_format,
        export_mode=export_mode,
    )
    desc_layers = [
        {
            "item_id": l["item_id"],
            "label": l["label"],
            "filename": l["filename"],
            "filepath": str(l["path"]),
            "sample_rate": l["sample_rate"],
            "channels": l["channels"],
            "frames": l["frames"],
            "pre_gain_db": l["pre_gain_db"],
            "volume": l["volume"],
            "default_muted": l["muted"],
        }
        for l in resolved_layers
    ]
    descriptor = {
        "media_kind": "audio",
        "is_multitrack": is_mt_origin,
        "sample_rate": sr,
        "channels": max(l["channels"] for l in resolved_layers),
        "frames": common_frames,
        "layers": desc_layers if is_mt_origin else [],
    }
    new_origin = _build_cut_origin(
        db,
        crud.get_item(db, int(origin.get("source_item_id") or resolved_layers[0]["item_id"])) or resolved_layers[0]["item"],
        descriptor,
        segment,
        fake_req,
        export_mode,
    )

    target_path = Path(item.absolute_path).resolve()
    if _is_virtual_cut_item(item):
        v_store_res = _vault_store_resolver_for_db(db)
        layer_specs_for_norm = (
            [
                {
                    "portable_uri": l.get("portable_uri"),
                    "vault_uid": l.get("vault_uid"),
                    "filepath": str(l["path"]),
                    "label": l.get("label"),
                    "pre_gain_db": l["pre_gain_db"],
                    "volume": l["volume"],
                    "muted": l["muted"],
                    "solo": False,
                }
                for l in new_origin["layers"]
            ]
            if new_origin.get("layers")
            else [
                {
                    "portable_uri": new_origin.get("source_portable_uri"),
                    "vault_uid": new_origin.get("source_vault_uid"),
                    "filepath": str(resolved_layers[0]["path"]),
                    "label": _title(resolved_layers[0]["item"]),
                    "pre_gain_db": 0.0,
                    "volume": 1.0,
                    "muted": False,
                    "solo": False,
                }
            ]
        )
        # Attach resolved filepaths for measurement
        for idx_l, ls in enumerate(layer_specs_for_norm):
            if idx_l < len(resolved_layers):
                ls["filepath"] = str(resolved_layers[idx_l]["path"])
        norm_db, meas_sr, meas_ch = virtual_cut.measure_cut_norm_gain_db(
            layer_specs_for_norm,
            s_frame,
            e_frame,
            normalize=normalize,
            target_peak_db=target_peak_db,
            export_mode=export_mode,
            pre_gain_db=pre_gain_db,
            volume=volume,
            vault_store_for_uid=v_store_res,
        )
        dur_sec = float(e_frame - s_frame) / float(max(1, meas_sr))
        new_origin.update({
            "kind": virtual_cut.VIRTUAL_CUT_KIND,
            "sample_rate": int(meas_sr),
            "channels": int(meas_ch),
            "duration_seconds": dur_sec,
            "norm_gain_db": norm_db,
        })
        virtual_cut.write_cut_file(target_path, new_origin)
        item.size_bytes = target_path.stat().st_size
        item.file_hash = integrity.calculate_file_hash(str(target_path))
        if isinstance(item, models.MultitrackItem):
            item.stems_json = json.dumps([
                {
                    "filename": str(l.get("label") or f"layer_{idx_l + 1:02d}"),
                    "relative_path": f"layer_{idx_l + 1:02d}",
                    "absolute_path": str(target_path),
                    "duration_seconds": dur_sec,
                    "sample_rate": int(meas_sr),
                    "channels": 1,
                    "frames": int(e_frame - s_frame),
                    "stem_type": str(l.get("label") or f"layer_{idx_l + 1:02d}"),
                }
                for idx_l, l in enumerate(new_origin.get("layers") or [])
            ])
        attrs = dict(item.attributes or {})
        analysis = dict(attrs.get("analysis") or {})
        analysis["duration_seconds"] = dur_sec
        attrs["analysis"] = analysis
        attrs["virtual_cut"] = True
        attrs["cut_origin"] = new_origin
        item.attributes = attrs
        db.commit()
    elif export_mode == "multitrack" and isinstance(item, models.MultitrackItem):
        tmp_dir = target_path.parent / f".gaia-recut-{item.id}-{uuid.uuid4().hex}"
        backup_dir = target_path.parent / f".gaia-recut-backup-{item.id}-{uuid.uuid4().hex}"
        swapped = False
        try:
            written = _render_multitrack_cut_dir(db, descriptor, segment, tmp_dir, fake_req)
            if target_path.exists():
                target_path.replace(backup_dir)
            tmp_dir.replace(target_path)
            swapped = True
            # Remap written paths to final target_path
            final_written = []
            for w in written:
                fp = target_path / w["path"].name
                final_written.append({**w, "path": fp})

            existing_children = {
                Path(c.absolute_path).name: c
                for c in db.query(models.Item).filter(models.Item.parent_id == item.id).all()
            }
            kept_names = set()
            for w in final_written:
                fname = w["path"].name
                kept_names.add(fname)
                ch_schema, ch_tags = media_editor._artifact_schema(w["path"], item.vault_id, item.id, "sample")
                ch = existing_children.get(fname)
                if ch is not None:
                    ch.absolute_path = str(w["path"].resolve())
                    ch.file_hash = ch_schema.file_hash
                    ch.size_bytes = ch_schema.size_bytes
                    ch.mime_type = ch_schema.mime_type
                    ch.attributes = dict(ch_schema.attributes or {})
                else:
                    new_ch = crud.create_item(db, ch_schema, commit=False)
                    if ch_tags:
                        crud.set_item_tags(db, new_ch.id, ch_tags, commit=False)
            for fname, old_ch in existing_children.items():
                if fname not in kept_names:
                    db.delete(old_ch)

            item.stems_json = json.dumps([
                {
                    "filename": w["path"].name,
                    "relative_path": w["path"].name,
                    "absolute_path": str(w["path"].resolve()),
                    "duration_seconds": w["duration_seconds"],
                    "sample_rate": w["sample_rate"],
                    "channels": w["channels"],
                    "frames": w["frames"],
                    "stem_type": w["label"],
                }
                for w in final_written
            ])
            item.is_valid_length = True
            item.length_variance = 0.0
            attrs = dict(item.attributes or {})
            attrs["cut_origin"] = new_origin
            item.attributes = attrs
            db.commit()
            shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception:
            db.rollback()
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if swapped and backup_dir.exists():
                shutil.rmtree(target_path, ignore_errors=True)
                backup_dir.replace(target_path)
            raise
    else:
        tmp_path = target_path.parent / f".gaia-recut-{item.id}-{uuid.uuid4().hex}{target_path.suffix}"
        backup_path = target_path.parent / f".gaia-recut-backup-{item.id}-{uuid.uuid4().hex}{target_path.suffix}"
        replaced = False
        try:
            _render_single_channel_output(resolved_layers[0]["item"], descriptor, segment, tmp_path, fake_req)
            try:
                os.link(target_path, backup_path)
            except OSError:
                shutil.copy2(target_path, backup_path)
            os.replace(tmp_path, target_path)
            replaced = True
            info = sf.info(str(target_path))
            item.size_bytes = target_path.stat().st_size
            item.file_hash = integrity.calculate_file_hash(str(target_path))
            attrs = dict(item.attributes or {})
            analysis = dict(attrs.get("analysis") or {})
            analysis["duration_seconds"] = float(info.duration)
            attrs["analysis"] = analysis
            attrs["cut_origin"] = new_origin
            item.attributes = attrs
            db.commit()
            backup_path.unlink(missing_ok=True)
        except Exception:
            db.rollback()
            tmp_path.unlink(missing_ok=True)
            if replaced and backup_path.exists():
                os.replace(backup_path, target_path)
            else:
                backup_path.unlink(missing_ok=True)
            raise

    db.refresh(item)
    if owning_proj is not None:
        try:
            project_service.sync_project_manifest(db, owning_proj.id)
        except Exception:
            db.rollback()
    try:
        portable_vaults.sync_after_mutation(db, item.vault_id)
    except Exception:
        pass
    return {"mode": "replace", "item_id": item.id, "item": crud.item_summary(item), "cut_origin": new_origin}


def export_media(db: Session, request: schemas.MediaExportRequest) -> dict[str, Any]:
    """Non-destructively export audio or video cuts to a Vault folder, external disk path, or Project."""
    source, descriptor = _resolve_export_source(db, request)
    planned = _plan_export_outputs(db, source, descriptor, request)
    mode = request.destination.mode
    export_mode = planned["export_mode"]
    is_mt_export = export_mode == "multitrack"
    is_virtual = bool(getattr(request, "virtual", False))
    policy = request.destination.existing_output
    vault = planned["vault"]
    project = planned["project"]
    parent_id = planned["parent_id"]
    media_kind = planned["media_kind"]

    reserved: set[str] = set()
    resolved_plans: list[tuple[dict[str, Any], Path]] = []
    for plan in planned["plans"]:
        base_path = plan["base_path"]
        key = media_editor._path_key(base_path)
        exists = key in reserved or _path_exists_for_mode(db, base_path, mode)
        if exists:
            if policy == "new_version":
                final_path = _next_export_version_path(db, base_path, reserved, mode, is_dir=(is_mt_export and not is_virtual))
            else:
                raise ValueError(f"{base_path.name} already exists. Choose a new name or New version.")
        else:
            final_path = base_path
        if final_path.resolve() == Path(source.absolute_path).resolve():
            raise ValueError("Export destination cannot overwrite the source file")
        reserved.add(media_editor._path_key(final_path))
        resolved_plans.append((plan["segment"], final_path))

    created_paths: list[Path] = []
    items_out: list[dict[str, Any]] = []
    exported_paths: list[str] = []

    try:
        if mode == "project" and project is not None:
            if not is_mt_export and request.destination.link_sources:
                media_editor._ensure_project_source_link(db, project, source)

        v_store_res = _vault_store_resolver_for_db(db) if is_virtual else None
        for index, (segment, out_path) in enumerate(resolved_plans, start=1):
            if is_virtual:
                disk_guard.assert_disk_write_allowed(db, out_path, reason="virtual_cut_export")
                cut_origin = _build_cut_origin(db, source, descriptor, segment, request, export_mode)
                s_f = int(segment.get("start_frame") or 0)
                e_f = int(segment.get("end_frame") or 0)
                if descriptor.get("is_multitrack") and cut_origin.get("layers"):
                    desc_by_id = {int(d["item_id"]): d for d in (descriptor.get("layers") or [])}
                    req_by_id = {int(l.item_id): l for l in (request.layers or [])}
                    layer_specs = [
                        {
                            "portable_uri": l.get("portable_uri"),
                            "vault_uid": l.get("vault_uid"),
                            "filepath": (desc_by_id.get(int(l["item_id"])) or {}).get("filepath"),
                            "label": l.get("label"),
                            "pre_gain_db": l["pre_gain_db"],
                            "volume": l["volume"],
                            "muted": l["muted"],
                            "solo": bool(req_by_id[int(l["item_id"])].solo) if int(l["item_id"]) in req_by_id else False,
                        }
                        for l in cut_origin["layers"]
                    ]
                else:
                    layer_specs = [
                        {
                            "portable_uri": cut_origin.get("source_portable_uri"),
                            "vault_uid": cut_origin.get("source_vault_uid"),
                            "filepath": str(source.absolute_path),
                            "label": _title(source),
                            "pre_gain_db": 0.0,
                            "volume": 1.0,
                            "muted": False,
                            "solo": False,
                        }
                    ]
                norm_db, meas_sr, meas_ch = virtual_cut.measure_cut_norm_gain_db(
                    layer_specs,
                    s_f,
                    e_f,
                    normalize=bool(request.normalize),
                    target_peak_db=float(request.target_peak_db),
                    export_mode=export_mode,
                    pre_gain_db=float(request.pre_gain_db),
                    volume=float(request.volume),
                    vault_store_for_uid=v_store_res,
                )
                dur_sec = float(e_f - s_f) / float(max(1, meas_sr))
                cut_origin.update({
                    "kind": virtual_cut.VIRTUAL_CUT_KIND,
                    "sample_rate": int(meas_sr),
                    "channels": int(meas_ch),
                    "duration_seconds": dur_sec,
                    "norm_gain_db": norm_db,
                })
                virtual_cut.write_cut_file(out_path, cut_origin)
                created_paths.append(out_path)
                exported_paths.append(str(out_path.resolve()))

                target_parent_id = parent_id if (mode == "project" and parent_id is not None) else (project.id if (mode == "project" and project is not None) else parent_id)
                folder_label = None
                if mode == "project" and project is not None and target_parent_id != project.id:
                    pf_item = db.query(models.FolderItem).filter(models.FolderItem.id == target_parent_id).first()
                    if pf_item is not None:
                        folder_label = project_service._folder_label(pf_item, project)

                file_hash = integrity.calculate_file_hash(str(out_path))
                size_bytes = out_path.stat().st_size
                cut_label = str(segment.get("label") or out_path.stem)
                common_attrs = {
                    "virtual_cut": True,
                    "is_folder": False,
                    "stage": "cut",
                    "cut_label": cut_label,
                    "export_mode": export_mode,
                    "cut_origin": cut_origin,
                    "analysis": {"duration_seconds": dur_sec},
                }

                if is_mt_export:
                    stems = [
                        schemas.StemInfo(
                            filename=str(l.get("label") or f"layer_{idx_l + 1:02d}"),
                            relative_path=f"layer_{idx_l + 1:02d}",
                            absolute_path=str(out_path.resolve()),
                            duration_seconds=dur_sec,
                            sample_rate=int(meas_sr),
                            channels=1,
                            frames=max(0, e_f - s_f),
                            stem_type=str(l.get("label") or f"layer_{idx_l + 1:02d}"),
                        )
                        for idx_l, l in enumerate(cut_origin.get("layers") or [])
                    ]
                    mt_schema = schemas.MultitrackItemCreate(
                        absolute_path=str(out_path.resolve()),
                        vault_id=vault.id,
                        parent_id=target_parent_id,
                        title=cut_label,
                        file_hash=file_hash,
                        size_bytes=size_bytes,
                        mime_type=virtual_cut.VIRTUAL_CUT_MIME,
                        source_kind="managed",
                        source_path=str(out_path.resolve()),
                        stems=stems,
                        is_valid_length=True,
                        length_variance=0.0,
                        contents=[],
                        warnings=[],
                        attributes=common_attrs,
                    )
                    artifact = crud.create_item(db, mt_schema, commit=False)
                else:
                    sample_schema = schemas.SampleItemCreate(
                        absolute_path=str(out_path.resolve()),
                        vault_id=vault.id,
                        parent_id=target_parent_id,
                        title=cut_label,
                        file_hash=file_hash,
                        size_bytes=size_bytes,
                        mime_type=virtual_cut.VIRTUAL_CUT_MIME,
                        is_loop=False,
                        attributes=common_attrs,
                    )
                    artifact = crud.create_item(db, sample_schema, commit=False)

                if mode == "project" and project is not None:
                    ref_from_item = source
                    if is_mt_export and cut_origin.get("layers"):
                        src_items_for_links: list[models.Item] = []
                        for l in cut_origin["layers"]:
                            src_layer = crud.get_item(db, int(l["item_id"]))
                            if src_layer is not None:
                                if request.destination.link_sources:
                                    media_editor._ensure_project_source_link(db, project, src_layer)
                                src_items_for_links.append(src_layer)
                        if isinstance(source, models.ProjectItem) and src_items_for_links:
                            ref_from_item = src_items_for_links[0]
                    if ref_from_item.id != artifact.id:
                        ref_base_attrs = {"stage": "cut"}
                        if folder_label:
                            ref_base_attrs["folder"] = folder_label
                        canonical_kind, visible, ref_attrs = link_kinds.normalize_kind_and_defaults(
                            link_kinds.ROLE_DERIVED,
                            attributes=ref_base_attrs,
                            default_kind=link_kinds.KIND_LINK,
                        )
                        reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=ref_from_item.id,
                                to_item_id=artifact.id,
                                relation_kind=canonical_kind,
                                visible_in_folder=visible,
                                revision_label="CUT",
                                is_master=bool(request.destination.set_master and index == 1),
                                attributes=ref_attrs,
                            ),
                            context_id=project.id,
                            commit=False,
                        )
                items_out.append(artifact)
                continue

            if is_mt_export:
                written_layers = _render_multitrack_cut_dir(db, descriptor, segment, out_path, request)
                created_paths.append(out_path)
                exported_paths.append(str(out_path.resolve()))
                if mode == "external_folder":
                    continue

                mt_parent_id = parent_id if (mode == "project" and parent_id is not None) else (project.id if (mode == "project" and project is not None) else parent_id)
                mt_folder_label = None
                if mode == "project" and project is not None and mt_parent_id != project.id:
                    mt_folder_item = db.query(models.FolderItem).filter(models.FolderItem.id == mt_parent_id).first()
                    if mt_folder_item is not None:
                        mt_folder_label = project_service._folder_label(mt_folder_item, project)
                cut_origin = _build_cut_origin(db, source, descriptor, segment, request, export_mode)
                stems = [
                    schemas.StemInfo(
                        filename=w["path"].name,
                        relative_path=w["path"].name,
                        absolute_path=str(w["path"].resolve()),
                        duration_seconds=w["duration_seconds"],
                        sample_rate=w["sample_rate"],
                        channels=w["channels"],
                        frames=w["frames"],
                        stem_type=w["label"],
                    )
                    for w in written_layers
                ]
                mt_schema = schemas.MultitrackItemCreate(
                    absolute_path=str(out_path.resolve()),
                    vault_id=vault.id,
                    parent_id=mt_parent_id,
                    title=out_path.name,
                    source_kind="managed",
                    source_path=str(out_path.resolve()),
                    stems=stems,
                    is_valid_length=True,
                    length_variance=0.0,
                    contents=[],
                    warnings=[],
                    attributes={
                        "is_folder": True,
                        "stage": "cut",
                        "cut_label": str(segment.get("label") or out_path.name),
                        "export_mode": "multitrack",
                        "cut_origin": cut_origin,
                    },
                )
                mt_item = crud.create_item(db, mt_schema, commit=False)
                for w in written_layers:
                    child_schema, child_tags = media_editor._artifact_schema(
                        w["path"], vault.id, mt_item.id, "sample"
                    )
                    child_item = crud.create_item(db, child_schema, commit=False)
                    if child_tags:
                        crud.set_item_tags(db, child_item.id, child_tags, commit=False)

                if mode == "project" and project is not None:
                    src_items_for_links: list[models.Item] = []
                    for w in written_layers:
                        src_layer = crud.get_item(db, w["source_item_id"])
                        if src_layer is not None:
                            if request.destination.link_sources:
                                media_editor._ensure_project_source_link(db, project, src_layer)
                            src_items_for_links.append(src_layer)
                    ref_from_item = (
                        source
                        if not isinstance(source, models.ProjectItem)
                        else (src_items_for_links[0] if src_items_for_links else source)
                    )
                    if ref_from_item.id != mt_item.id:
                        ref_base_attrs = {"stage": "cut"}
                        if mt_folder_label:
                            ref_base_attrs["folder"] = mt_folder_label
                        canonical_kind, visible, ref_attrs = link_kinds.normalize_kind_and_defaults(
                            link_kinds.ROLE_DERIVED,
                            attributes=ref_base_attrs,
                            default_kind=link_kinds.KIND_LINK,
                        )
                        reference_service.create_reference(
                            db,
                            schemas.ProjectReferenceCreate(
                                from_item_id=ref_from_item.id,
                                to_item_id=mt_item.id,
                                relation_kind=canonical_kind,
                                visible_in_folder=visible,
                                revision_label="CUT",
                                is_master=bool(request.destination.set_master and index == 1),
                                attributes=ref_attrs,
                            ),
                            context_id=project.id,
                            commit=False,
                        )
                items_out.append(mt_item)
                continue

            rendered = _render_single_channel_output(source, descriptor, segment, out_path, request)
            created_paths.append(rendered)
            exported_paths.append(str(rendered.resolve()))

            if mode == "external_folder":
                # External disk exports are deliberately NOT registered in GAIA DB.
                continue

            cut_origin = _build_cut_origin(db, source, descriptor, segment, request, export_mode)
            if mode == "project" and project is not None:
                target_type = (
                    "video"
                    if media_kind == "video"
                    else ("sample" if len(resolved_plans) > 1 else (source.type if source.type in AUDIO_TYPES else "audio"))
                )
                proj_parent_id = parent_id if parent_id is not None else project.id
                proj_folder_label = None
                if proj_parent_id != project.id:
                    pf_item = db.query(models.FolderItem).filter(models.FolderItem.id == proj_parent_id).first()
                    if pf_item is not None:
                        proj_folder_label = project_service._folder_label(pf_item, project)
                artifact, _ = media_editor._register_project_artifact(
                    db,
                    project,
                    source,
                    rendered,
                    target_type,
                    link_kinds.ROLE_DERIVED,
                    "cut",
                    "CUT",
                    bool(request.destination.set_master and index == 1),
                    replace_existing=False,
                    parent_id=proj_parent_id,
                    folder_label=proj_folder_label,
                    extra_attributes={"cut_origin": cut_origin},
                )
                items_out.append(artifact)
            elif mode == "vault" and vault is not None:
                target_type = (
                    "video"
                    if media_kind == "video"
                    else ("sample" if len(resolved_plans) > 1 else (source.type if source.type in AUDIO_TYPES else "audio"))
                )
                schema, tags = media_editor._artifact_schema(rendered, vault.id, parent_id, target_type)
                merged_attrs = dict(getattr(schema, "attributes", {}) or {})
                merged_attrs["cut_origin"] = cut_origin
                schema.attributes = merged_attrs
                artifact = crud.create_item(db, schema, commit=False)
                if tags:
                    crud.set_item_tags(db, artifact.id, tags, commit=False)
                items_out.append(artifact)

        if mode != "external_folder":
            db.commit()
    except Exception:
        db.rollback()
        for p in created_paths:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
        raise

    warnings: list[str] = []
    if mode == "project" and project is not None:
        try:
            project_service.sync_project_manifest(db, project.id)
        except Exception as exc:
            db.rollback()
            warnings.append(f"Project manifest could not be refreshed: {exc}")
    if mode != "external_folder" and vault is not None:
        try:
            portable_vaults.sync_after_mutation(db, vault.id)
        except Exception as exc:
            warnings.append(f"Portable vault manifest could not be refreshed: {exc}")

    return {
        "mode": mode,
        "export_mode": export_mode,
        "virtual": is_virtual,
        "project_id": project.id if project else None,
        "vault_id": vault.id if vault else None,
        "registered": mode != "external_folder",
        "exported_paths": exported_paths,
        "items": [crud.item_summary(item) for item in items_out],
        "warnings": warnings,
    }


def _collect_virtual_cut_descendants(db: Session, item_ids: list[int], *, recursive: bool = False) -> list[models.Item]:
    results: list[models.Item] = []
    seen: set[int] = set()
    stack = [int(i) for i in item_ids]
    while stack:
        iid = stack.pop(0)
        if iid in seen:
            continue
        seen.add(iid)
        it = crud.get_item(db, iid)
        if not it:
            continue
        if _is_virtual_cut_item(it):
            results.append(it)
            continue
        if recursive and isinstance(it, models.FolderItem):
            children = db.query(models.Item.id).filter(models.Item.parent_id == it.id).order_by(models.Item.id.asc()).all()
            for (cid,) in children:
                if int(cid) not in seen:
                    stack.append(int(cid))
    return results


def materialize_item(
    db: Session,
    item_id: int,
    *,
    output_format: str = "wav",
    sync_sidecars: bool = True,
) -> dict[str, Any]:
    """Render a virtual `.gcut` item into real WAV / multitrack WAV folder in place, preserving ID & metadata."""
    item = crud.get_item(db, int(item_id))
    if not item:
        raise ValueError("Item not found")
    if not _is_virtual_cut_item(item):
        raise ValueError(f"'{_title(item)}' is not a virtual cut")

    old_gcut = Path(item.absolute_path).resolve()
    attrs = dict(item.attributes or {})
    origin = dict(attrs.get("cut_origin") or {})
    if old_gcut.is_file():
        origin = {**origin, **virtual_cut.read_cut_file(old_gcut)}

    owning_proj = project_service._find_owning_project(db, item)
    # Merge any saved SimpleMediaEditor session edits for this item
    t_state = None
    if owning_proj is not None:
        stored = project_manifest.read_project_session(owning_proj)
        if isinstance(stored, dict) and stored.get("engine") == "simple_media":
            cand = ((stored.get("data") or {}).get("targets") or {}).get(f"item:{item.id}")
            if isinstance(cand, dict):
                t_state = cand

    resolved_layers, vname, err = _resolve_origin_layers(db, origin)
    if err or not resolved_layers:
        raise ValueError(err or f"Source vault '{vname or ''}' is offline")

    base_start = int(origin.get("start_frame") or 0)
    base_end = int(origin.get("end_frame") or base_start)
    base_frames = max(1, base_end - base_start)
    s_frame, e_frame = base_start, base_end
    if t_state:
        ts_start = t_state.get("main_start_frame")
        ts_end = t_state.get("main_end_frame")
        if ts_start is not None or ts_end is not None:
            rel_s = max(0, min(base_frames - 1, int(ts_start or 0)))
            rel_e = max(rel_s + 1, min(base_frames, int(base_frames if ts_end is None else ts_end)))
            s_frame = base_start + rel_s
            e_frame = base_start + rel_e

    is_mt = isinstance(item, models.MultitrackItem) or (str(origin.get("export_mode") or "") == "multitrack" and len(resolved_layers) > 1)
    eff_fmt = "wav" if is_mt else str(output_format or origin.get("output_format") or "wav").lower()
    if eff_fmt not in AUDIO_OUTPUT_FORMATS:
        eff_fmt = "wav"

    t_layers_map = {
        int(l["item_id"]): l
        for l in ((t_state or {}).get("layers") or [])
        if isinstance(l, dict) and l.get("item_id") is not None
    }
    req_layers = [
        schemas.MediaEditLayer(
            item_id=l["item_id"],
            pre_gain_db=float(t_layers_map[l["item_id"]].get("pre_gain_db", l["pre_gain_db"]) if l["item_id"] in t_layers_map else l["pre_gain_db"]),
            volume=float(
                t_layers_map[l["item_id"]].get("volume", l["volume"])
                if (l["item_id"] in t_layers_map and t_layers_map[l["item_id"]].get("volume") is not None)
                else l["volume"]
            ),
            muted=bool(t_layers_map[l["item_id"]].get("muted", l["muted"]) if l["item_id"] in t_layers_map else l["muted"]),
            solo=bool(t_layers_map[l["item_id"]].get("solo", False) if l["item_id"] in t_layers_map else False),
        )
        for l in resolved_layers
    ]
    pre_gain_db = float((t_state or {}).get("pre_gain_db", origin.get("pre_gain_db", 0.0)))
    volume = float((t_state or {}).get("volume", origin.get("volume", 1.0)))
    normalize = bool(origin.get("normalize", False))
    target_peak_db = float(origin.get("target_peak_db", -1.0))

    segment = {"id": "materialize", "label": old_gcut.stem, "start_frame": s_frame, "end_frame": e_frame}
    fake_req = schemas.MediaExportRequest(
        source_item_id=int(origin.get("source_item_id") or resolved_layers[0]["item_id"]),
        segments=[schemas.MediaEditSegment(**segment)],
        layers=req_layers if is_mt else [],
        pre_gain_db=pre_gain_db,
        volume=volume,
        normalize=normalize,
        target_peak_db=target_peak_db,
        output_format=eff_fmt,
        export_mode="multitrack" if is_mt else "mix",
    )
    desc_layers = [
        {
            "item_id": l["item_id"],
            "label": l["label"],
            "filename": l["filename"],
            "filepath": str(l["path"]),
            "sample_rate": l["sample_rate"],
            "channels": l["channels"],
            "frames": l["frames"],
            "pre_gain_db": l["pre_gain_db"],
            "volume": l["volume"],
            "default_muted": l["muted"],
        }
        for l in resolved_layers
    ]
    descriptor = {
        "media_kind": "audio",
        "is_multitrack": len(resolved_layers) > 1,
        "sample_rate": resolved_layers[0]["sample_rate"],
        "channels": max(l["channels"] for l in resolved_layers),
        "frames": min(l["frames"] for l in resolved_layers),
        "layers": desc_layers if len(resolved_layers) > 1 else [],
    }

    src_item = crud.get_item(db, int(origin.get("source_item_id") or resolved_layers[0]["item_id"])) or resolved_layers[0]["item"]
    new_origin = _build_cut_origin(db, src_item, descriptor, segment, fake_req, "multitrack" if is_mt else "mix")

    if is_mt and isinstance(item, models.MultitrackItem):
        target_dir = (old_gcut.parent / old_gcut.stem).resolve()
        disk_guard.assert_disk_write_allowed(db, target_dir, reason="materialize_virtual_cut")
        written = _render_multitrack_cut_dir(db, descriptor, segment, target_dir, fake_req)
        try:
            item.absolute_path = str(target_dir)
            item.mime_type = None
            item.size_bytes = sum(w["path"].stat().st_size for w in written)
            item.file_hash = None
            item.stems_json = json.dumps([
                {
                    "filename": w["path"].name,
                    "relative_path": w["path"].name,
                    "absolute_path": str(w["path"].resolve()),
                    "duration_seconds": w["duration_seconds"],
                    "sample_rate": w["sample_rate"],
                    "channels": w["channels"],
                    "frames": w["frames"],
                    "stem_type": w["label"],
                }
                for w in written
            ])
            item.is_valid_length = True
            item.length_variance = 0.0
            attrs["virtual_cut"] = False
            attrs["is_folder"] = True
            attrs["cut_origin"] = new_origin
            item.attributes = attrs
            for w in written:
                ch_schema, ch_tags = media_editor._artifact_schema(w["path"], item.vault_id, item.id, "sample")
                ch_item = crud.create_item(db, ch_schema, commit=False)
                if ch_tags:
                    crud.set_item_tags(db, ch_item.id, ch_tags, commit=False)
            db.commit()
        except Exception:
            db.rollback()
            shutil.rmtree(target_dir, ignore_errors=True)
            raise
    else:
        target_file = (old_gcut.parent / f"{old_gcut.stem}.{eff_fmt}").resolve()
        disk_guard.assert_disk_write_allowed(db, target_file, reason="materialize_virtual_cut")
        rendered = _render_single_channel_output(resolved_layers[0]["item"], descriptor, segment, target_file, fake_req)
        try:
            info = sf.info(str(rendered))
            item.absolute_path = str(rendered.resolve())
            item.size_bytes = rendered.stat().st_size
            item.file_hash = integrity.calculate_file_hash(str(rendered))
            item.mime_type = "audio/mpeg" if eff_fmt == "mp3" else "audio/wav"
            analysis = dict(attrs.get("analysis") or {})
            analysis["duration_seconds"] = float(info.duration)
            attrs["analysis"] = analysis
            attrs["virtual_cut"] = False
            attrs["is_folder"] = False
            attrs["cut_origin"] = new_origin
            item.attributes = attrs
            db.commit()
        except Exception:
            db.rollback()
            rendered.unlink(missing_ok=True)
            raise

    old_gcut.unlink(missing_ok=True)
    virtual_cut.invalidate_cut_cache(old_gcut)
    db.refresh(item)
    if sync_sidecars:
        if owning_proj is not None:
            try:
                project_service.sync_project_manifest(db, owning_proj.id)
            except Exception:
                db.rollback()
        try:
            portable_vaults.sync_after_mutation(db, item.vault_id)
        except Exception:
            pass
    return {"item_id": item.id, "path": item.absolute_path, "item": crud.item_summary(item)}


def materialize_items(
    db: Session,
    item_ids: list[int],
    *,
    recursive: bool = False,
    output_format: str = "wav",
    dry_run: bool = False,
) -> dict[str, Any]:
    targets = _collect_virtual_cut_descendants(db, item_ids, recursive=recursive)
    if dry_run:
        return {
            "dry_run": True,
            "count": len(targets),
            "items": [{"id": t.id, "title": _title(t), "type": t.type, "path": t.absolute_path} for t in targets],
        }
    results = []
    errors = []
    touched_projects: set[int] = set()
    touched_vaults: set[int] = set()
    for t in targets:
        try:
            proj = project_service._find_owning_project(db, t)
            if proj is not None:
                touched_projects.add(proj.id)
            touched_vaults.add(t.vault_id)
            results.append(materialize_item(db, t.id, output_format=output_format, sync_sidecars=False))
        except Exception as exc:
            errors.append({"item_id": t.id, "title": _title(t), "error": str(exc)})
    for pid in sorted(touched_projects):
        try:
            project_service.sync_project_manifest(db, pid)
        except Exception:
            db.rollback()
    for vid in sorted(touched_vaults):
        try:
            portable_vaults.sync_after_mutation(db, vid)
        except Exception:
            pass
    return {
        "dry_run": False,
        "count": len(results),
        "failed": len(errors),
        "results": results,
        "errors": errors,
    }


class ExportJobManager:
    """In-process async queue for non-destructive simple media exports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gaia-export")

    def create(self, request: schemas.MediaExportRequest) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "status": "queued", "progress": 0, "result": None, "error": None}
        with self._lock:
            self._jobs[job_id] = job
        payload = request.model_dump() if hasattr(request, "model_dump") else request.dict()
        self._executor.submit(self._run, job_id, payload)
        return dict(job)

    def _update(self, job_id: str, **values: Any) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(values)

    def _run(self, job_id: str, payload: dict[str, Any]) -> None:
        db = None
        try:
            self._update(job_id, status="running", progress=10)
            req = schemas.MediaExportRequest(**payload)
            from ... import database

            db = database.SessionLocal()
            result = export_media(db, req)
            self._update(job_id, status="completed", progress=100, result=result)
        except Exception as exc:
            self._update(job_id, status="failed", progress=100, error=str(exc))
        finally:
            if db is not None:
                db.close()

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None


simple_media_engine = SimpleMediaEditorEngine()
export_job_manager = ExportJobManager()
