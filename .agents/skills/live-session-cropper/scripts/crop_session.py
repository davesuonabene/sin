#!/usr/bin/env python3
"""Conservative live multitrack song cropper for GAIA/SIN projects.

Implements the `live-session-cropper` skill rules:
  - Fast 1.0s strided `os.pread` multi-stem RMS scanning (soundfile fallback for RF64)
  - Conservative segmentation: keep >= 30s musical segments, split ONLY on >= 15s full-band stops
  - High-precision ~0.1s edge transient refinement around each segment's start & end
  - Generous non-overlapping 3.0s pre-roll / 5.0s tail padding
  - End-aligned late-armed stem crop math + automatic mute guard
  - Safety GAIA checkpoint + ERMES snapshot validation before saving
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import pathlib
import re
import struct
import sys
import time
from typing import Any

import numpy as np
import soundfile as sf

from ermes.py import compiler
from ermes.py.snapshot import apply_snapshot, validate_snapshot
from gaia import database, models, project_service
from gaia.editor import checkpoints, session_service

# ---------------------------------------------------------------------------
# Fast WAV reading & envelope extraction
# ---------------------------------------------------------------------------

def find_wav_data_chunk(path: str) -> tuple[int, int] | None:
    """Fast scan of standard RIFF WAVE header to locate PCM `data` chunk."""
    try:
        with open(path, "rb") as f:
            hdr = f.read(12)
            if len(hdr) < 12 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
                return None
            while True:
                chdr = f.read(8)
                if len(chdr) < 8:
                    return None
                cid = chdr[:4]
                csz = struct.unpack("<I", chdr[4:8])[0]
                if cid == b"data":
                    return f.tell(), csz
                f.seek(csz + (csz & 1), 1)
    except OSError:
        return None


def _decode_pcm_bytes(raw: bytes, bps: int, subtype: str) -> np.ndarray:
    if bps == 3:
        usable = len(raw) - (len(raw) % 3)
        if usable <= 0:
            return np.empty(0, dtype=np.float32)
        b = np.frombuffer(raw[:usable], dtype=np.uint8).reshape(-1, 3)
        s = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int8).astype(np.int32) << 16)
        )
        return s.astype(np.float32) * (1.0 / 8388608.0)
    if bps == 2:
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) * (1.0 / 32768.0)
    if subtype == "FLOAT":
        return np.frombuffer(raw, dtype="<f4")
    return np.frombuffer(raw, dtype="<i4").astype(np.float32) * (1.0 / 2147483648.0)


def compute_fast_envelope(
    path: str,
    frames: int,
    samplerate: int,
    channels: int,
    subtype: str,
    step_sec: float = 1.0,
    win_frames: int = 4096,
) -> np.ndarray:
    """Compute a 1.0s (or arbitrary step) dBFS RMS envelope via strided `os.pread`."""
    sr = samplerate or 48000
    ch = channels or 1
    step_frames = max(1, int(round(sr * step_sec)))
    n_bins = max(1, int(math.ceil(frames / step_frames)))
    rms = np.full(n_bins, 1e-7, dtype=np.float32)

    bps_map = {"PCM_24": 3, "PCM_16": 2, "PCM_32": 4, "FLOAT": 4}
    bps = bps_map.get(subtype)
    chunk_info = find_wav_data_chunk(path) if bps else None

    if bps and chunk_info is not None and hasattr(os, "pread"):
        data_off, data_sz = chunk_info
        frame_bytes = bps * ch
        max_valid_off = data_off + data_sz
        fd = os.open(path, os.O_RDONLY)
        try:
            for i in range(n_bins):
                f_start = i * step_frames
                avail_frames = min(win_frames, frames - f_start)
                if avail_frames <= 0:
                    break
                byte_off = data_off + f_start * frame_bytes
                nbytes = min(avail_frames * frame_bytes, max_valid_off - byte_off)
                if nbytes < frame_bytes:
                    break
                nbytes -= nbytes % frame_bytes
                raw = os.pread(fd, nbytes, byte_off)
                if len(raw) < frame_bytes:
                    break
                x = _decode_pcm_bytes(raw, bps, subtype)
                if len(x):
                    rms[i] = float(np.sqrt(np.mean(x * x)))
        finally:
            os.close(fd)
    else:
        with sf.SoundFile(path) as f:
            for i in range(n_bins):
                f_start = i * step_frames
                if f_start >= f.frames:
                    break
                f.seek(f_start)
                x = f.read(min(win_frames, f.frames - f_start), dtype="float32", always_2d=False)
                if len(x):
                    rms[i] = float(np.sqrt(np.mean(x * x)))

    return 20.0 * np.log10(np.maximum(rms, 1e-7))


def read_window_rms_envelope(
    path: str,
    samplerate: int,
    frames: int,
    t0_sec: float,
    t1_sec: float,
    hop_sec: float = 0.1,
) -> tuple[float, np.ndarray]:
    """Read a short window `[t0_sec, t1_sec]` and return fine-grained `0.1s` dBFS RMS bins."""
    sr = samplerate or 48000
    f0 = max(0, min(frames, int(round(t0_sec * sr))))
    f1 = max(f0, min(frames, int(round(t1_sec * sr))))
    if f1 <= f0:
        return (f0 / sr, np.array([-140.0], dtype=np.float32))
    with sf.SoundFile(path) as f:
        f.seek(f0)
        x = f.read(f1 - f0, dtype="float32", always_2d=True)
    if x.size == 0:
        return (f0 / sr, np.array([-140.0], dtype=np.float32))
    hop = max(1, int(round(hop_sec * sr)))
    n_bins = max(1, int(math.ceil(x.shape[0] / hop)))
    out = np.full(n_bins, -140.0, dtype=np.float32)
    for i in range(n_bins):
        seg = x[i * hop : min(x.shape[0], (i + 1) * hop)]
        if seg.size:
            r = float(np.sqrt(np.mean(seg * seg)))
            out[i] = 20.0 * math.log10(max(r, 1e-7))
    return (f0 / sr, out)


# ---------------------------------------------------------------------------
# Project graph inspection helpers
# ---------------------------------------------------------------------------

def resolve_sample_path(raw_fp: str, project_dir: pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(raw_fp)
    if p.is_absolute():
        return p
    cand = (project_dir / p).resolve()
    if cand.is_file():
        return cand
    cand_files = (project_dir / "files" / p.name).resolve()
    if cand_files.is_file():
        return cand_files
    return cand


def _infer_stem_group(label: str) -> str:
    """Infer stem group ('drums', 'vocals', or 'melodics') from label when no grp-* bus exists."""
    u = label.upper()
    if re.search(
        r"(?<![A-Z0-9])(?:KK|KICKS?|SNR|SNARES?|SN[\s_-]*(?:BTM|TOP)|TOMS?|OH|OVERHEADS?|HH|HIHATS?|RIMS?|DRUMS?|PERC)(?![A-Z])",
        u,
    ):
        return "drums"
    if re.search(r"(?<![A-Z0-9])(?:MIC|VOC|VOX)", u):
        return "vocals"
    return "melodics"


def extract_project_stems(graph: dict, project_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Extract ordered sample/channel/group records directly from a SIN canonical graph."""
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    conns = graph.get("connections", [])
    src_to_ch = {c["from"]: c["to"] for c in conns if c.get("type", "audio") == "audio"}
    downstream = {c["from"]: c["to"] for c in conns if c.get("type", "audio") == "audio"}

    def _resolve_group_bus(start_id: str | None) -> tuple[str, str]:
        cur = start_id
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            if cur in ("grp-drums", "grp-melodics", "grp-vocals"):
                return cur, cur.replace("grp-", "")
            cur = downstream.get(cur)
        return "", "melodics"

    stems: list[dict[str, Any]] = []
    for node in graph.get("nodes", []):
        if node.get("type") != "sample":
            continue
        props = node.get("properties") or {}
        src_id = node["id"]
        label = str(node.get("name") or props.get("node_name") or src_id)
        ch_id = src_to_ch.get(src_id)
        grp_id, grp_name = _resolve_group_bus(downstream.get(ch_id) if ch_id else None)
        if not grp_id:
            grp_name = _infer_stem_group(label)

        fp = resolve_sample_path(str(props.get("filepath") or ""), project_dir)
        info = sf.info(str(fp))

        # Check if channel is explicitly muted in Base (dead or duplicate-input)
        ch_node = nodes.get(ch_id) if ch_id else None
        base_muted = False
        if ch_node:
            for mod in (ch_node.get("properties") or {}).get("chain", []):
                if str(mod.get("id", "")).lower() == "mute" and bool(mod.get("enabled", False)):
                    base_muted = True

        stems.append({
            "src_id": src_id,
            "ch_id": ch_id,
            "grp_id": grp_id,
            "group": grp_name,
            "label": label,
            "asset_ref": props.get("asset_ref"),
            "path": str(fp),
            "frames": int(info.frames),
            "samplerate": int(info.samplerate),
            "channels": int(info.channels),
            "duration": float(info.duration),
            "subtype": str(info.subtype),
            "base_muted": base_muted,
        })
    return stems


# ---------------------------------------------------------------------------
# Conservative segmentation + 0.1s edge refinement
# ---------------------------------------------------------------------------

def detect_conservative_cuts(
    stems: list[dict[str, Any]],
    *,
    min_segment_sec: float = 30.0,
    min_stop_gap_sec: float = 15.0,
    pre_roll_sec: float = 3.0,
    tail_sec: float = 5.0,
    edge_search_sec: float = 4.0,
    edge_hop_sec: float = 0.1,
) -> dict[str, Any]:
    """Run conservative live-session song detection with 0.1s edge refinement."""
    if not stems:
        return {"max_duration": 0.0, "max_frames": 0, "samplerate": 48000, "stems": [], "cuts": []}

    def _analyze_stem(st: dict[str, Any]) -> dict[str, Any]:
        env = compute_fast_envelope(
            st["path"], st["frames"], st["samplerate"], st["channels"], st["subtype"],
            step_sec=1.0, win_frames=4096,
        )
        p10, p15, p50, p90, p99 = [round(float(x), 1) for x in np.percentile(env, [10, 15, 50, 90, 99])]
        max_rms = round(float(np.max(env)), 1)
        active_pct = round(float(np.mean(env > -52.0) * 100.0), 1)
        is_dead = bool(st.get("base_muted") or p99 < -64.0 or (max_rms < -55.0 and active_pct < 0.3))
        return {
            **st,
            "p10": p10,
            "p15": p15,
            "p50": p50,
            "p90": p90,
            "p99": p99,
            "max_rms": max_rms,
            "active_pct": active_pct,
            "is_dead": is_dead,
            "env": env,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        analyzed = list(pool.map(_analyze_stem, stems))

    max_dur = max(s["duration"] for s in analyzed)
    max_frames = max(s["frames"] for s in analyzed)
    sr = analyzed[0]["samplerate"]
    n_bins = max(len(s["env"]) for s in analyzed)

    # End-align all envelopes into n_bins
    for s in analyzed:
        env = s["env"]
        if len(env) >= n_bins:
            s["aligned_env"] = env[:n_bins]
        else:
            out = np.full(n_bins, -140.0, dtype=np.float32)
            out[n_bins - len(env):] = env
            s["aligned_env"] = out
        s["start_offset_sec"] = max(0.0, max_dur - s["duration"])

    drum_playing = np.zeros(n_bins, dtype=np.int32)
    mel_playing = np.zeros(n_bins, dtype=np.int32)
    voc_playing = np.zeros(n_bins, dtype=np.int32)
    strong_inst = np.zeros(n_bins, dtype=bool)
    non_dead_inst_count = 0

    for s in analyzed:
        if s["is_dead"]:
            continue
        env = s["aligned_env"]
        floor = float(np.percentile(env, 15))
        min_abs = -52.0 if s["group"] == "drums" else -54.0
        thr = max(min_abs, floor + 11.0)
        s["active_thr"] = thr
        sm = np.convolve(env, np.ones(3) / 3.0, mode="same")
        active = (sm >= thr).astype(np.int32)
        if s["group"] == "drums":
            drum_playing += active
            non_dead_inst_count += 1
            strong_inst |= (sm >= max(-46.0, floor + 14.0))
        elif s["group"] == "melodics":
            mel_playing += active
            non_dead_inst_count += 1
            strong_inst |= (sm >= max(-46.0, floor + 14.0))
        else:
            voc_playing += active

    if non_dead_inst_count > 0:
        music = ((drum_playing + mel_playing) >= 2) | strong_inst | ((mel_playing >= 1) & (voc_playing >= 1))
    else:
        # Vocal-only / ambient mic recording fallback
        live_envs = [s["aligned_env"] for s in analyzed if not s["is_dead"]]
        if live_envs:
            mx = np.max(np.stack(live_envs, axis=0), axis=0)
            sm = np.convolve(mx, np.ones(3) / 3.0, mode="same")
            music = sm >= -44.0
        else:
            music = np.ones(n_bins, dtype=bool)

    # Conservative morphological closing: ONLY split on gaps >= min_stop_gap_sec (default 15.0s)
    gap_bridge = int(math.floor(min_stop_gap_sec)) - 1  # gap of 15s stays split; <=14s bridged
    closed = music.copy()
    i = 0
    while i < n_bins:
        if not closed[i]:
            j = i
            while j < n_bins and not closed[j]:
                j += 1
            if i > 0 and j < n_bins and (j - i) <= gap_bridge:
                closed[i:j] = True
            i = j
        else:
            i += 1

    # Extract contiguous active segments >= min_segment_sec (default 30.0s)
    raw_segs: list[tuple[int, int]] = []
    i = 0
    while i < n_bins:
        if closed[i]:
            j = i
            while j < n_bins and closed[j]:
                j += 1
            if (j - i) >= min_segment_sec:
                raw_segs.append((i, j))
            i = j
        else:
            i += 1

    # Fallback if no segment >= min_segment_sec found
    if not raw_segs:
        live_envs = [s["aligned_env"] for s in analyzed if not s["is_dead"]]
        if live_envs:
            mx = np.max(np.stack(live_envs, axis=0), axis=0)
            nz = np.where(mx > -60.0)[0]
            raw_segs = [(int(nz[0]), int(nz[-1]) + 1)] if len(nz) else [(0, n_bins)]
        else:
            raw_segs = [(0, n_bins)]

    # 0.1s fine-edge refinement for each segment
    live_stems = [s for s in analyzed if not s["is_dead"]]
    inst_stems = [s for s in live_stems if s["group"] in ("drums", "melodics")] or live_stems

    def _refine_edge(coarse_t: float, is_start: bool) -> float:
        w0 = max(0.0, coarse_t - edge_search_sec)
        w1 = min(max_dur, coarse_t + edge_search_sec)
        if w1 - w0 < 0.3:
            return coarse_t
        active_counts = None
        base_t = w0
        for st in inst_stems:
            off = st["start_offset_sec"]
            lt0 = max(0.0, w0 - off)
            lt1 = min(st["duration"], w1 - off)
            if lt1 - lt0 < 0.2:
                continue
            _, fine = read_window_rms_envelope(st["path"], st["samplerate"], st["frames"], lt0, lt1, hop_sec=edge_hop_sec)
            thr = float(st.get("active_thr", -50.0))
            hit = (fine >= thr).astype(np.int32)
            if active_counts is None:
                active_counts = hit
                base_t = lt0 + off
            else:
                m = min(len(active_counts), len(hit))
                active_counts[:m] += hit[:m]
        if active_counts is None or len(active_counts) == 0:
            return coarse_t
        need = 2 if len(inst_stems) >= 3 else 1
        idx = np.where(active_counts >= need)[0]
        if len(idx) == 0:
            idx = np.where(active_counts >= 1)[0]
        if len(idx) == 0:
            return coarse_t
        chosen = int(idx[0]) if is_start else int(idx[-1]) + 1
        return round(min(max_dur, max(0.0, base_t + chosen * edge_hop_sec)), 2)

    refined_bounds: list[tuple[float, float, float, float]] = []
    for b0, b1 in raw_segs:
        raw_s0 = _refine_edge(float(b0), is_start=True)
        raw_s1 = _refine_edge(float(b1), is_start=False)
        if raw_s1 <= raw_s0 + 10.0:
            raw_s0, raw_s1 = float(b0), float(min(max_dur, b1))
        pad_s0 = max(0.0, round(raw_s0 - pre_roll_sec, 2))
        pad_s1 = min(round(max_dur, 2), round(raw_s1 + tail_sec, 2))
        refined_bounds.append((pad_s0, pad_s1, raw_s0, raw_s1))

    # Enforce strict zero overlap between consecutive cuts (split at exact midpoint if ever closer than pre+tail)
    for k in range(len(refined_bounds) - 1):
        s0_a, s1_a, r0_a, r1_a = refined_bounds[k]
        s0_b, s1_b, r0_b, r1_b = refined_bounds[k + 1]
        if s1_a > s0_b:
            mid = round(0.5 * (r1_a + r0_b), 2)
            refined_bounds[k] = (s0_a, mid, r0_a, r1_a)
            refined_bounds[k + 1] = (mid, s1_b, r0_b, r1_b)

    cuts: list[dict[str, Any]] = []
    for idx, (s0, s1, r0, r1) in enumerate(refined_bounds, 1):
        dur_sec = round(s1 - s0, 2)
        if dur_sec < 20.0:
            continue
        i0 = max(0, int(math.floor(r0)))
        i1 = min(n_bins, max(i0 + 1, int(math.ceil(r1))))

        active_drums = 0
        active_mels = 0
        active_vocs: list[str] = []
        stem_stats: dict[str, dict[str, Any]] = {}
        for s in analyzed:
            if s["is_dead"]:
                stem_stats[s["src_id"]] = {"p90": -120.0, "active": False, "muted": True, "late_armed": False}
                continue
            seg = s["aligned_env"][i0:i1]
            p90 = float(np.percentile(seg, 90)) if len(seg) else -120.0
            floor = s["p10"]
            is_act = p90 >= max(-50.0, floor + 12.0)
            late_armed = bool(s["start_offset_sec"] > s0 + 5.0)
            if not late_armed:
                if s["group"] == "drums" and is_act:
                    active_drums += 1
                elif s["group"] == "melodics" and is_act:
                    active_mels += 1
                elif s["group"] == "vocals" and p90 >= max(-38.0, floor + 16.0):
                    active_vocs.append(s["label"])
            stem_stats[s["src_id"]] = {
                "p90": round(p90, 1),
                "active": is_act and not late_armed,
                "muted": (p90 < -76.0) or late_armed,
                "late_armed": late_armed,
            }

        if active_drums >= 2 and active_mels >= 1 and active_vocs:
            desc = "Full Band + Vocals"
        elif active_drums >= 2 and active_mels >= 1:
            desc = "Instrumental Jam"
        elif active_drums >= 2:
            desc = "Drums"
        elif active_mels >= 1 and active_vocs:
            desc = "Acoustic + Vocals"
        elif active_mels >= 1:
            desc = "Melodic Jam"
        elif active_vocs:
            desc = "Vocals"
        else:
            desc = "Take Cut"

        cuts.append({
            "id": f"song-{idx:02d}",
            "label": f"Song {idx:02d} — {desc}",
            "start_sec": s0,
            "end_sec": s1,
            "music_start_sec": r0,
            "music_end_sec": r1,
            "duration_sec": dur_sec,
            "start_frame": int(round(s0 * sr)),
            "end_frame": min(max_frames, int(round(s1 * sr))),
            "active_vocals": active_vocs,
            "stem_stats": stem_stats,
        })

    clean_stems = [{k: v for k, v in s.items() if k not in ("env", "aligned_env")} for s in analyzed]
    return {
        "max_duration": round(max_dur, 3),
        "max_frames": max_frames,
        "samplerate": sr,
        "stems": clean_stems,
        "cuts": cuts,
    }


def build_crop_snapshots(graph: dict, crop_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Build validated `sin-snapshot` entries containing refined crop bounds and silent/late-armed mutes."""
    stems = crop_result["stems"]
    max_dur = float(crop_result["max_duration"])
    snapshots: list[dict[str, Any]] = []

    for cut in crop_result["cuts"]:
        s0 = float(cut["start_sec"])
        s1 = float(cut["end_sec"])
        overrides: dict[str, dict[str, Any]] = {}
        muted_notes: list[str] = []

        for st in stems:
            st_dur = float(st["duration"])
            off = float(st["start_offset_sec"])
            ls0 = max(0.0, min(st_dur, s0 - off))
            ls1 = max(ls0, min(st_dur, s1 - off))
            c0 = round(ls0 / st_dur, 6) if st_dur > 0 else 0.0
            c1 = round(ls1 / st_dur, 6) if st_dur > 0 else 1.0
            if c1 <= c0:
                c1 = min(1.0, round(c0 + 0.0001, 6))
            overrides[st["src_id"]] = {"crop_start": c0, "crop_end": c1}

            if not st["is_dead"] and st.get("ch_id"):
                cstat = cut["stem_stats"].get(st["src_id"]) or {}
                if cstat.get("late_armed"):
                    overrides[st["ch_id"]] = {"chain.mute.enabled": True}
                    muted_notes.append(f"{st['label']} (late-armed)")
                elif cstat.get("muted"):
                    overrides[st["ch_id"]] = {"chain.mute.enabled": True}
                    muted_notes.append(st["label"])

        notes = "Conservative crop (3s pre / 5s tail)"
        if muted_notes:
            notes = f"Muted: {', '.join(muted_notes[:4])}" + ("…" if len(muted_notes) > 4 else "")

        snap = {
            "format": "sin-snapshot",
            "version": 1,
            "id": cut["id"],
            "label": cut["label"],
            "root": graph.get("output") or "master",
            "meta": {
                "start_sec": round(s0, 2),
                "end_sec": round(s1, 2),
                "music_start_sec": round(float(cut["music_start_sec"]), 2),
                "music_end_sec": round(float(cut["music_end_sec"]), 2),
                "duration_sec": round(s1 - s0, 2),
                "start_frame": cut["start_frame"],
                "end_frame": cut["end_frame"],
                "active_vocals": list(cut["active_vocals"]),
                "notes": notes,
                "source_engine": "sin_timeline",
                "crop_rule": "conservative_v1",
            },
            "overrides": overrides,
        }
        ok, errs = validate_snapshot(graph, snap)
        if not ok:
            raise ValueError(f"Snapshot {snap['id']} failed validation: {errs}")
        applied = apply_snapshot(graph, snap)
        compiler.graph_to_workspace(applied)
        snapshots.append(snap)

    return snapshots


def process_project(
    db,
    project_id: int,
    *,
    apply_changes: bool = False,
    min_segment_sec: float = 30.0,
    min_stop_gap_sec: float = 15.0,
    pre_roll_sec: float = 3.0,
    tail_sec: float = 5.0,
) -> dict[str, Any]:
    t0 = time.monotonic()
    proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not proj:
        raise ValueError(f"Project id={project_id} not found")
    proj_dir = pathlib.Path(proj.absolute_path)
    sess = session_service.open_session(db, project_id)
    session_data = sess["session_data"]
    graph = session_data["graph"]

    stems = extract_project_stems(graph, proj_dir)
    result = detect_conservative_cuts(
        stems,
        min_segment_sec=min_segment_sec,
        min_stop_gap_sec=min_stop_gap_sec,
        pre_roll_sec=pre_roll_sec,
        tail_sec=tail_sec,
    )
    snapshots = build_crop_snapshots(graph, result)

    checkpoint_id = None
    if apply_changes:
        chk = checkpoints.create_checkpoint(db, project_id, label="Pre-crop baseline")
        checkpoint_id = chk["id"]
        session_service.save_project_session(
            db,
            project_id,
            "sin",
            {
                "graph": graph,
                "snapshots": snapshots,
                "active_snapshot_id": None,
                "workspace": None,
            },
        )
        project_service.sync_project_manifest(db, project_id)

    return {
        "project_id": project_id,
        "title": proj.title,
        "applied": apply_changes,
        "checkpoint_id": checkpoint_id,
        "duration_min": round(result["max_duration"] / 60.0, 2),
        "stem_count": len(result["stems"]),
        "dead_stems": sum(1 for s in result["stems"] if s["is_dead"]),
        "cuts": result["cuts"],
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def main():
    parser = argparse.ArgumentParser(description="Conservative live multitrack song cropper for GAIA/SIN projects.")
    parser.add_argument("--project-id", type=int, nargs="+", required=True, help="One or more GAIA project IDs")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Analyze and print cuts without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Checkpoint and save refined crop snapshots to GAIA")
    parser.add_argument("--min-seg", type=float, default=30.0, help="Min musical segment length in sec (default 30)")
    parser.add_argument("--min-gap", type=float, default=15.0, help="Min full-band stop gap to split in sec (default 15)")
    parser.add_argument("--pre-roll", type=float, default=3.0, help="Pre-roll padding in sec (default 3.0)")
    parser.add_argument("--tail", type=float, default=5.0, help="Post-song tail padding in sec (default 5.0)")
    parser.add_argument("--out", type=str, default=None, help="Optional path to write JSON report")
    args = parser.parse_args()

    reports = []
    with database.SessionLocal() as db:
        for pid in args.project_id:
            rep = process_project(
                db,
                pid,
                apply_changes=bool(args.apply),
                min_segment_sec=args.min_seg,
                min_stop_gap_sec=args.min_gap,
                pre_roll_sec=args.pre_roll,
                tail_sec=args.tail,
            )
            reports.append(rep)
            print(
                f"\n=== Project {rep['project_id']}: {rep['title']} "
                f"({rep['duration_min']:.2f}m, {rep['stem_count']} stems, {rep['dead_stems']} muted, "
                f"applied={rep['applied']}, checkpoint={rep['checkpoint_id']}, {rep['elapsed_sec']}s) ==="
            )
            for c in rep["cuts"]:
                m0, s0 = divmod(c["start_sec"], 60)
                m1, s1 = divmod(c["end_sec"], 60)
                print(
                    f"  {c['id']}: {c['label']:34s} | "
                    f"{int(m0):3d}:{s0:05.2f} -> {int(m1):3d}:{s1:05.2f} ({c['duration_sec']/60:4.2f}m) | "
                    f"music={c['music_start_sec']:.1f}..{c['music_end_sec']:.1f}s | vocals={c['active_vocals']}"
                )

    if args.out:
        pathlib.Path(args.out).write_text(json.dumps({"projects": reports}, indent=2))
        print(f"\nWrote crop report -> {args.out}")


if __name__ == "__main__":
    main()
