#!/usr/bin/env python3
"""Promote a calibrated SIN reference cut (e.g. Dekap Track 11) to Base and extend across projects/vaults."""

from __future__ import annotations

import argparse
import copy
import math
import pathlib
from typing import Any

import numpy as np
import soundfile as sf

from core.fx import process_chain
from ermes.py import compiler
from ermes.py.snapshot import apply_snapshot, validate_snapshot
from gaia import database, models, project_service
from gaia.editor import checkpoints, session_service

GAIN_MIN_DB = -36.0
GAIN_MAX_DB = 12.0

ROLE_STAGING_TARGETS: dict[str, dict[str, Any]] = {
    "kick":       {"target_rms": -28.0, "p99_ceil": -4.0, "pk_ceil": -1.5, "bleed_mic": False},
    "snare":      {"target_rms": -23.7, "p99_ceil": -4.0, "pk_ceil": -1.5, "bleed_mic": False},
    "snare_btm":  {"target_rms": -26.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "hihat":      {"target_rms": -30.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "tom":        {"target_rms": -40.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "tom_low":    {"target_rms": -28.5, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "overhead_l": {"target_rms": -33.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "overhead_r": {"target_rms": -27.5, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "overhead_m": {"target_rms": -30.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": True},
    "bass":       {"target_rms": -23.6, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": False},
    "guitar":     {"target_rms": -25.0, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": False},
    "keys":       {"target_rms": -28.2, "p99_ceil": -6.0, "pk_ceil": -1.5, "bleed_mic": False},
    "vocal_main": {"target_rms": -20.5, "p99_ceil": -4.5, "pk_ceil": -2.0, "bleed_mic": False},
    "vocal_sec":  {"target_rms": -22.5, "p99_ceil": -4.5, "pk_ceil": -2.0, "bleed_mic": False},
}


def db_to_lin(db: float) -> float:
    return 0.0 if db <= -35.9 else round(float(10.0 ** (db / 20.0)), 6)


def lin_to_db(val: float) -> float:
    return -120.0 if val <= 1e-6 else float(20.0 * math.log10(val))


def round_half_db(db: float) -> float:
    return round(float(db) * 2.0) / 2.0


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def pan_gains(pan: float) -> tuple[float, float]:
    p = clamp(pan, -1.0, 1.0)
    if abs(p) < 1e-6:
        return (1.0, 1.0)
    angle = (p * 0.5 + 0.5) * (math.pi * 0.5)
    s2 = math.sqrt(2.0)
    return (min(1.0, math.cos(angle) * s2), min(1.0, math.sin(angle) * s2))


def to_stereo(x: np.ndarray) -> np.ndarray:
    arr = np.asarray(x, dtype=np.float32)
    if arr.ndim == 1:
        return np.vstack([arr, arr])
    if arr.shape[0] == 1:
        return np.vstack([arr[0], arr[0]])
    return arr[:2]


def split_sample_gain(total_db: float, bleed_mic: bool) -> tuple[float, float, float]:
    max_total = GAIN_MAX_DB if bleed_mic else (GAIN_MAX_DB * 2.0)
    clamped = round_half_db(clamp(total_db, GAIN_MIN_DB, max_total))
    if clamped <= GAIN_MAX_DB:
        return (0.0, clamped, clamped)
    s_post = GAIN_MAX_DB
    s_pre = round_half_db(clamp(clamped - GAIN_MAX_DB, 0.0, GAIN_MAX_DB))
    return (s_pre, s_post, round_half_db(s_pre + s_post))


def measure_levels(x: np.ndarray, sr: int = 48000) -> dict[str, float]:
    arr = np.asarray(x, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[np.newaxis, :]
    n = arr.shape[-1]
    if n == 0:
        return {"active_rms_db": -120.0, "peak_db": -120.0, "peak_p99_db": -120.0}
    peak_db = lin_to_db(float(np.max(np.abs(arr))))

    p10_blk = max(32, int(round(sr * 0.010)))
    n_p10 = n // p10_blk
    if n_p10 >= 10:
        p10_peaks = np.max(np.abs(arr[:, : n_p10 * p10_blk].reshape(arr.shape[0], n_p10, p10_blk)), axis=(0, 2))
        p10_db = 20.0 * np.log10(np.maximum(p10_peaks, 1e-6))
        act_p10 = p10_db[p10_db > max(-60.0, float(np.percentile(p10_db, 95)) - 24.0)]
        peak_p99_db = float(np.percentile(act_p10, 99.0)) if act_p10.size >= 5 else peak_db
    else:
        peak_p99_db = peak_db

    blk = max(64, int(round(sr * 0.100)))
    n_blk = n // blk
    if n_blk >= 4:
        tr = arr[:, : n_blk * blk].reshape(arr.shape[0], n_blk, blk)
        blk_rms = np.sqrt(np.mean(tr * tr, axis=(0, 2)))
        blk_db = 20.0 * np.log10(np.maximum(blk_rms, 1e-6))
        p95 = float(np.percentile(blk_db, 95))
        gate = max(-60.0, p95 - 18.0)
        act = blk_rms[blk_db >= gate]
        active_rms_db = lin_to_db(float(np.sqrt(np.mean(act * act)))) if act.size >= 2 else lin_to_db(float(np.sqrt(np.mean(arr * arr))))
    else:
        active_rms_db = lin_to_db(float(np.sqrt(np.mean(arr * arr))))

    return {"active_rms_db": round(active_rms_db, 2), "peak_db": round(peak_db, 2), "peak_p99_db": round(peak_p99_db, 2)}


def infer_role_key(name: str) -> str:
    low = name.lower()
    if "kick" in low or "kk" in low:
        return "kick"
    if "snare" in low and ("bottom" in low or "btm" in low):
        return "snare_btm"
    if "snare" in low or "snr" in low:
        return "snare"
    if "hi-hat" in low or "hihat" in low or "hh" in low:
        return "hihat"
    if "tom 1" in low or "tom1" in low:
        return "tom"
    if "tom" in low:
        return "tom_low"
    if "overhead l" in low or "oh l" in low:
        return "overhead_l"
    if "overhead r" in low or "oh r" in low:
        return "overhead_r"
    if "overhead" in low or "oh" in low:
        return "overhead_m"
    if "bass" in low:
        return "bass"
    if "guitar" in low or "gtr" in low or "cht" in low:
        return "guitar"
    if any(k in low for k in ("key", "piano", "synth", "line")):
        return "keys"
    if "vocal main" in low or "mic main" in low or "lead" in low:
        return "vocal_main"
    if any(k in low for k in ("vocal", "mic", "vox", "horn", "flute", "brass", "sax", "trumpet")):
        return "vocal_sec"
    return "unknown"


def _resolve_sample_path(proj_dir: pathlib.Path, raw_fp: str) -> pathlib.Path:
    p = pathlib.Path(raw_fp)
    if p.is_absolute() and p.is_file():
        return p
    cand = (proj_dir / p).resolve()
    if cand.is_file():
        return cand
    cand_files = (proj_dir / "files" / p.name).resolve()
    return cand_files if cand_files.is_file() else cand


def _resolve_group_bus(nid: str, downstream: dict[str, str]) -> str | None:
    cur = downstream.get(nid)
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        if cur in ("grp-drums", "grp-melodics", "grp-vocals"):
            return cur
        cur = downstream.get(cur)
    return None


def load_cut_windows(
    proj_dir: pathlib.Path,
    graph: dict[str, Any],
    crop_map: dict[str, tuple[float, float]],
    win_sec: float = 3.0,
    n_wins: int = 6,
) -> tuple[int, dict[str, np.ndarray]]:
    bufs: dict[str, np.ndarray] = {}
    sr_out = 48000
    for node in graph["nodes"]:
        if node.get("type") != "sample":
            continue
        sid = node["id"]
        fp = _resolve_sample_path(proj_dir, str(node["properties"].get("filepath") or ""))
        if not fp.is_file():
            raise FileNotFoundError(f"Missing audio file for {sid}: {fp}")
        info = sf.info(str(fp))
        sr = int(info.samplerate)
        sr_out = sr
        cs, ce = crop_map[sid]
        f0 = max(0, min(info.frames, int(round(cs * info.frames))))
        f1 = max(f0 + 1, min(info.frames, int(round(ce * info.frames))))
        span = f1 - f0
        win = min(int(round(win_sec * sr)), span)
        cnt = n_wins if span >= win * n_wins else max(1, span // max(1, win))
        fade = min(128, win // 8)
        rin = np.linspace(0.0, 1.0, fade, dtype=np.float32) if fade > 0 else None
        rout = np.linspace(1.0, 0.0, fade, dtype=np.float32) if fade > 0 else None
        chunks = []
        with sf.SoundFile(str(fp)) as f:
            for k in range(cnt):
                pos = f0 + int((k + 0.5) / cnt * max(0, span - win)) if cnt > 1 else f0
                f.seek(pos)
                blk = f.read(win, dtype="float32", always_2d=True)
                pl = blk.T.copy()
                if fade > 0 and pl.shape[-1] >= fade * 2:
                    pl[:, :fade] *= rin
                    pl[:, -fade:] *= rout
                chunks.append(pl)
        bufs[sid] = np.concatenate(chunks, axis=-1) if chunks else np.zeros((info.channels, win), dtype=np.float32)
    return sr_out, bufs


def simulate_effective_graph(
    eff_graph: dict[str, Any],
    raw_bufs: dict[str, np.ndarray],
    sr: int,
) -> dict[str, Any]:
    nodes = {n["id"]: n for n in eff_graph["nodes"]}
    incoming: dict[str, list[str]] = {}
    for c in eff_graph["connections"]:
        incoming.setdefault(c["to"], []).append(c["from"])

    memo: dict[str, np.ndarray] = {}
    ch_stats: dict[str, dict[str, Any]] = {}

    def eval_node(nid: str) -> np.ndarray:
        if nid in memo:
            return memo[nid]
        node = nodes[nid]
        props = node.get("properties") or {}
        if node["type"] == "sample":
            y = process_chain(to_stereo(raw_bufs[nid]), props.get("chain") or [], sample_rate=sr)
            memo[nid] = y
            return y

        ins = [eval_node(src) for src in incoming.get(nid, [])]
        x = sum(ins) if ins else np.zeros((2, 48000), dtype=np.float32)
        if props.get("muted"):
            y = np.zeros_like(x)
        else:
            y = process_chain(x, props.get("chain") or [], sample_rate=sr)
            pl, pr = pan_gains(float(props.get("pan") or 0.0))
            if abs(pl - 1.0) > 1e-6 or abs(pr - 1.0) > 1e-6:
                y = y.copy()
                y[0] *= pl
                y[1] *= pr
        memo[nid] = y
        if nid.startswith("ch-"):
            lvl = measure_levels(y, sr)
            ch_stats[nid] = {
                "name": props.get("node_name", nid),
                "muted": bool(props.get("muted")),
                "out_rms_db": lvl["active_rms_db"],
                "out_pk_db": lvl["peak_db"],
                "l_rms_db": round(lin_to_db(float(np.sqrt(np.mean(y[0] ** 2)))), 1),
                "r_rms_db": round(lin_to_db(float(np.sqrt(np.mean(y[1] ** 2)))), 1),
            }
        return y

    master_out = eval_node("master")
    m_lvl = measure_levels(master_out, sr)
    return {"master": m_lvl, "channels": ch_stats}


def _prune_orphan_asset_filters(graph: dict[str, Any]) -> None:
    used_ids = {c["from"] for c in graph.get("connections", [])} | {c["to"] for c in graph.get("connections", [])}
    for a in graph.get("attachments") or []:
        if a.get("owner"):
            used_ids.add(a["owner"])
        if a.get("modifier"):
            used_ids.add(a["modifier"])
    graph["nodes"] = [n for n in graph["nodes"] if n.get("type") != "asset_filter" or n["id"] in used_ids]


def _normalize_utility_params(params: dict[str, Any], *, mode: int, pan: float) -> dict[str, Any]:
    return {
        "mode": int(mode),
        "invert_l": int(round(float(params.get("invert_l", 0)))),
        "invert_r": int(round(float(params.get("invert_r", 0)))),
        "pan": float(pan),
    }


def extract_reference_base(orig_data: dict[str, Any], ref_snapshot_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge the reference snapshot into a clean generalized Base graph (unmuting Guitar in Base)."""
    snaps = {s["id"]: s for s in orig_data.get("snapshots") or []}
    if ref_snapshot_id not in snaps:
        raise ValueError(f"Reference snapshot '{ref_snapshot_id}' not found (available: {list(snaps.keys())})")
    ref_snap = snaps[ref_snapshot_id]
    eff = apply_snapshot(orig_data["graph"], ref_snap)
    _prune_orphan_asset_filters(eff)

    preserved_ref_mutes: dict[str, dict[str, Any]] = {}
    for n in eff["nodes"]:
        nid = n["id"]
        props = n.get("properties") or {}
        rk = infer_role_key(str(props.get("node_name") or ""))
        if n["type"] == "sample":
            props["crop_start"] = 0.0
            props["crop_end"] = 1.0
            continue
        if n["type"] != "track":
            continue

        if rk == "overhead_l":
            props["pan"] = 0.0
            for m in props.get("chain", []):
                if m.get("type") == "utility":
                    m["params"] = _normalize_utility_params(m.get("params", {}), mode=0, pan=-0.5)
        elif rk == "overhead_r":
            props["pan"] = 0.0
            for m in props.get("chain", []):
                if m.get("type") == "utility":
                    m["params"] = _normalize_utility_params(m.get("params", {}), mode=0, pan=0.5)
        elif rk == "keys":
            props["pan"] = 0.0
            for m in props.get("chain", []):
                if m.get("type") == "utility":
                    m["params"] = _normalize_utility_params(m.get("params", {}), mode=1, pan=0.0)
        elif rk == "guitar":
            # Record any human mute on the reference cut, but keep Guitar unmuted in Base!
            if props.get("muted"):
                post_mod = next((m for m in props.get("chain", []) if m.get("id", "").startswith("post_gain_")), None)
                mute_entry: dict[str, Any] = {"muted": True, "chain.mute.enabled": True}
                if post_mod:
                    mute_entry[f"chain.{post_mod['id']}.params.gain"] = float(post_mod["params"].get("gain", 0.0))
                    mute_entry[f"chain.{post_mod['id']}.params.gain_db"] = float(post_mod["params"].get("gain_db", -36.0))
                preserved_ref_mutes[nid] = mute_entry
            props["muted"] = False
            for m in props.get("chain", []):
                if m.get("id") == "mute":
                    m["enabled"] = False
                elif m.get("id", "").startswith("post_gain_"):
                    m["params"] = {"gain": db_to_lin(-5.0), "gain_db": -5.0}

    compiler.graph_to_workspace(eff)
    return eff, preserved_ref_mutes


def _clone_chain_with_suffix(ref_chain: list[dict[str, Any]], old_sfx: str, new_sfx: str) -> list[dict[str, Any]]:
    out = []
    for m in ref_chain:
        mc = copy.deepcopy(m)
        if old_sfx and mc.get("id", "").endswith(f"_{old_sfx}"):
            mc["id"] = mc["id"][: -len(old_sfx)] + new_sfx
        out.append(mc)
    return out


def transfer_reference_base(target_graph: dict[str, Any], ref_base: dict[str, Any]) -> dict[str, Any]:
    """Apply ref_base topology (OHs sub-bus, Utility pan, Keys Mono+Comp, Bus/Master chains) onto target_graph."""
    g = copy.deepcopy(target_graph)
    _prune_orphan_asset_filters(g)

    ref_by_role: dict[str, tuple[str, dict[str, Any]]] = {}
    ref_ohs_node = None
    for n in ref_base["nodes"]:
        if n.get("type") != "track":
            continue
        name = str((n.get("properties") or {}).get("node_name") or "")
        if name == "OHs":
            ref_ohs_node = n
            continue
        if n["id"].startswith("ch-"):
            rk = infer_role_key(name)
            ref_by_role.setdefault(rk, (n["id"].replace("ch-", ""), n))

    # Map sample -> ch -> group
    downstream = {c["from"]: c["to"] for c in g.get("connections", [])}
    ch_role_map: dict[str, str] = {}
    has_oh = False
    for n in g["nodes"]:
        if n.get("type") == "track" and n["id"].startswith("ch-"):
            rk = infer_role_key(str((n.get("properties") or {}).get("node_name") or ""))
            ch_role_map[n["id"]] = rk
            if rk in ("overhead_l", "overhead_r", "overhead_m"):
                has_oh = True

    # Ensure OHs sub-bus exists when project has overheads and reference has OHs bus
    ohs_node_id = None
    existing_ohs = next((n for n in g["nodes"] if (n.get("properties") or {}).get("node_name") == "OHs"), None)
    if existing_ohs:
        ohs_node_id = existing_ohs["id"]
        if ref_ohs_node:
            existing_ohs["properties"]["chain"] = copy.deepcopy(ref_ohs_node["properties"]["chain"])
    elif has_oh and ref_ohs_node:
        ohs_node_id = "grp-ohs"
        ohs_copy = copy.deepcopy(ref_ohs_node)
        ohs_copy["id"] = ohs_node_id
        g["nodes"].append(ohs_copy)

    # Update sample defaults, channel chains, group buses, and master
    for n in g["nodes"]:
        nid = n["id"]
        props = n.get("properties") or {}
        rk = infer_role_key(str(props.get("node_name") or ""))
        if n["type"] == "sample":
            props["crop_start"] = 0.0
            props["crop_end"] = 1.0
            continue
        if n["type"] != "track":
            continue

        if nid.startswith("ch-"):
            sfx = nid.replace("ch-", "")
            props["muted"] = False
            if rk in ("kick", "snare", "overhead_l", "overhead_r", "bass", "keys", "vocal_main", "vocal_sec") and rk in ref_by_role:
                ref_sfx, ref_node = ref_by_role[rk]
                props["pan"] = 0.0
                props["chain"] = _clone_chain_with_suffix(ref_node["properties"]["chain"], ref_sfx, sfx)
            elif rk == "overhead_m" and "overhead_l" in ref_by_role:
                ref_sfx, ref_node = ref_by_role["overhead_l"]
                props["pan"] = 0.0
                props["chain"] = _clone_chain_with_suffix(ref_node["properties"]["chain"], ref_sfx, sfx)
                for m in props["chain"]:
                    if m.get("type") == "utility":
                        m["params"] = _normalize_utility_params(m.get("params", {}), mode=0, pan=0.0)
            elif rk in ("tom", "tom_low"):
                for m in props.get("chain", []):
                    if m["id"].startswith("post_gain_"):
                        m["params"] = {"gain": db_to_lin(-19.0), "gain_db": -19.0}
                    elif m["id"] == "mute":
                        m["enabled"] = False
            elif rk == "guitar":
                props["pan"] = 0.0
                for m in props.get("chain", []):
                    if m["id"].startswith("post_gain_"):
                        m["params"] = {"gain": db_to_lin(-5.0), "gain_db": -5.0}
                    elif m["id"] == "mute":
                        m["enabled"] = False
            else:
                for m in props.get("chain", []):
                    if m.get("id") == "mute":
                        m["enabled"] = False
        elif nid in ("grp-drums", "grp-melodics", "grp-vocals", "master"):
            ref_n = next((rn for rn in ref_base["nodes"] if rn["id"] == nid), None)
            if ref_n:
                props["chain"] = copy.deepcopy(ref_n["properties"]["chain"])

    # Wire OHs -> ohs_node_id -> grp-drums if ohs_node_id is active
    if ohs_node_id:
        new_conns = []
        for c in g.get("connections", []):
            fr = c["from"]
            if fr in ch_role_map and ch_role_map[fr] in ("overhead_l", "overhead_r", "overhead_m"):
                new_conns.append({"from": fr, "to": ohs_node_id, "type": "audio"})
            else:
                new_conns.append(c)
        if not any(c["from"] == ohs_node_id and c["to"] == "grp-drums" for c in new_conns):
            new_conns.append({"from": ohs_node_id, "to": "grp-drums", "type": "audio"})
        g["connections"] = new_conns

    # Keep unmapped channels cleanly routed; validate group wiring exists
    _ = downstream
    compiler.graph_to_workspace(g)
    return g


def recalibrate_project_snapshots(
    proj_dir: pathlib.Path,
    base_graph: dict[str, Any],
    orig_snapshots: list[dict[str, Any]],
    *,
    preserve_ref_snap_id: str | None = None,
    preserved_ref_mutes: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    nodes_by_id = {n["id"]: n for n in base_graph["nodes"]}
    src_to_ch = {c["from"]: c["to"] for c in base_graph["connections"] if nodes_by_id.get(c["from"], {}).get("type") == "sample"}

    base_sgains: dict[str, tuple[float, float]] = {}
    for n in base_graph["nodes"]:
        if n["type"] == "sample":
            pre_db = 0.0
            post_db = 0.0
            for m in n["properties"].get("chain", []):
                if m["id"].startswith("pre_gain_src_"):
                    pre_db = float(m["params"].get("gain_db", 0.0))
                elif m["id"].startswith("post_gain_src_"):
                    post_db = float(m["params"].get("gain_db", 0.0))
            base_sgains[n["id"]] = (pre_db, post_db)

    new_snapshots: list[dict[str, Any]] = []
    qa_rows: list[dict[str, Any]] = []

    for snap in orig_snapshots:
        sid_snap = snap["id"]
        orig_ov = snap.get("overrides") or {}
        meta = copy.deepcopy(snap.get("meta") or {})
        active_vocals = set(meta.get("active_vocals") or [])

        crop_map: dict[str, tuple[float, float]] = {}
        for nid, node in nodes_by_id.items():
            if node["type"] != "sample":
                continue
            nov = orig_ov.get(nid) or {}
            cs = float(nov.get("crop_start", node["properties"].get("crop_start", 0.0)))
            ce = float(nov.get("crop_end", node["properties"].get("crop_end", 1.0)))
            crop_map[nid] = (cs, ce)

        sr, raw_bufs = load_cut_windows(proj_dir, base_graph, crop_map, win_sec=3.0, n_wins=6)
        overrides: dict[str, dict[str, Any]] = {}

        if preserve_ref_snap_id and sid_snap == preserve_ref_snap_id:
            for nid, (cs, ce) in crop_map.items():
                overrides[nid] = {"crop_start": cs, "crop_end": ce}
            for ch_id, ch_ov in (preserved_ref_mutes or {}).items():
                overrides[ch_id] = copy.deepcopy(ch_ov)
            meta["premix_version"] = "live_premix_v4"
            meta["notes"] = "Reference cut (human mutes preserved, OH Utility pan -0.5/+0.5)"
        else:
            adapted = []
            for nid, (cs, ce) in crop_map.items():
                src_ov: dict[str, Any] = {"crop_start": cs, "crop_end": ce}
                name = nodes_by_id[nid]["properties"].get("node_name", nid)
                rk = infer_role_key(name)
                spec = ROLE_STAGING_TARGETS.get(rk)
                if spec and nid in src_to_ch:
                    raw_lvl = measure_levels(raw_bufs[nid], sr)
                    base_pre, base_post = base_sgains[nid]
                    base_tot = base_pre + base_post
                    sfx = src_to_ch[nid].replace("ch-", "")

                    is_voc = rk in ("vocal_main", "vocal_sec")
                    is_idle_voc = is_voc and (name not in active_vocals) and (raw_lvl["active_rms_db"] < -36.0) and (raw_lvl["peak_db"] < -16.0)
                    if is_idle_voc:
                        use_pre, use_post, use_tot = split_sample_gain(min(0.0, base_tot, -3.0), bleed_mic=True)
                    else:
                        want_tot = min(
                            spec["target_rms"] - raw_lvl["active_rms_db"],
                            spec["p99_ceil"] - raw_lvl["peak_p99_db"],
                            spec["pk_ceil"] - raw_lvl["peak_db"],
                        )
                        use_pre, use_post, use_tot = split_sample_gain(want_tot, bool(spec["bleed_mic"]))

                    if abs(use_pre - base_pre) >= 0.25:
                        src_ov[f"chain.pre_gain_src_{sfx}.params.gain_db"] = float(use_pre)
                        src_ov[f"chain.pre_gain_src_{sfx}.params.gain"] = db_to_lin(use_pre)
                    if abs(use_post - base_post) >= 0.25:
                        src_ov[f"chain.post_gain_src_{sfx}.params.gain_db"] = float(use_post)
                        src_ov[f"chain.post_gain_src_{sfx}.params.gain"] = db_to_lin(use_post)
                    if abs(use_tot - base_tot) >= 0.5:
                        adapted.append(f"{name}({use_tot - base_tot:+.1f})")
                overrides[nid] = src_ov

            meta["premix_version"] = "live_premix_v4"
            meta["notes"] = ("SampleGain: " + ", ".join(adapted[:5])) if adapted else "Pre-mix v4 reference schema cut"

        new_snap = {
            "format": "sin-snapshot",
            "version": 1,
            "id": sid_snap,
            "label": snap.get("label") or sid_snap,
            "root": "master",
            "meta": meta,
            "overrides": overrides,
        }
        ok, errs = validate_snapshot(base_graph, new_snap)
        if not ok:
            raise ValueError(f"Snapshot {sid_snap} validation failed: {errs}")
        eff = apply_snapshot(base_graph, new_snap)
        compiler.graph_to_workspace(eff)

        sim = simulate_effective_graph(eff, raw_bufs, sr)
        n_src_ov = sum(1 for k, v in overrides.items() if k.startswith("src-") and any(p.startswith("chain.") for p in v))
        n_ch_ov = sum(1 for k in overrides if k.startswith("ch-"))
        n_bus_ov = sum(1 for k in overrides if k.startswith("grp-") or k == "master")

        oh_l = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) == "overhead_l"), None)
        oh_r = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) == "overhead_r"), None)
        gtr = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) == "guitar"), None)
        vocs = [v for v in sim["channels"].values() if infer_role_key(v["name"]) in ("vocal_main", "vocal_sec")]

        qa_rows.append({
            "id": sid_snap,
            "master_rms": sim["master"]["active_rms_db"],
            "master_pk": sim["master"]["peak_db"],
            "oh_l_lr": (oh_l["l_rms_db"], oh_l["r_rms_db"]) if oh_l else None,
            "oh_r_lr": (oh_r["l_rms_db"], oh_r["r_rms_db"]) if oh_r else None,
            "gtr_muted": gtr["muted"] if gtr else None,
            "gtr_rms": gtr["out_rms_db"] if gtr else None,
            "vocs": [(v["name"], v["out_rms_db"]) for v in vocs],
            "ov_counts": (n_src_ov, n_ch_ov, n_bus_ov),
        })
        new_snapshots.append(new_snap)

    return new_snapshots, qa_rows


def print_qa(pid: int, title: str, qa_rows: list[dict[str, Any]]) -> None:
    print(f"\n================ QA Project {pid}: {title} ({len(qa_rows)} cuts) ================")
    for r in qa_rows:
        s_ov, c_ov, b_ov = r["ov_counts"]
        ohl = f"L:{r['oh_l_lr'][0]:+.1f}/R:{r['oh_l_lr'][1]:+.1f}" if r["oh_l_lr"] else "-"
        ohr = f"L:{r['oh_r_lr'][0]:+.1f}/R:{r['oh_r_lr'][1]:+.1f}" if r["oh_r_lr"] else "-"
        voc_s = " ".join(f"{n.replace('Vocal ', 'V')}:{v:.1f}" for n, v in r["vocs"])
        gtr_s = "MUTED" if r["gtr_muted"] else (f"{r['gtr_rms']:.1f}" if r["gtr_rms"] is not None else "-")
        print(
            f"  {r['id']:8s} | M_RMS={r['master_rms']:5.1f} M_PK={r['master_pk']:5.1f} | "
            f"OHL({ohl}) OHR({ohr}) | GTR={gtr_s:>6s} | {voc_s} | ov(src={s_ov:2d},ch={c_ov},bus={b_ov})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Promote a calibrated SIN reference cut to Base and extend across projects/vaults.")
    parser.add_argument("--ref-project", type=int, default=15706, help="Reference GAIA project ID (default: 15706)")
    parser.add_argument("--ref-snapshot", type=str, default="song-11", help="Reference snapshot ID (default: song-11)")
    parser.add_argument("--target-project", type=int, nargs="*", default=None, help="Target GAIA project IDs")
    parser.add_argument("--vault-id", type=int, default=None, help="Apply to all projects in this GAIA vault ID")
    parser.add_argument("--exclude-project", type=int, nargs="*", default=[], help="Project IDs to skip when using --vault-id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simulate and print QA without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Create GAIA checkpoints and write updated projects")
    parser.add_argument("--no-preserve-ref-mutes", action="store_true", help="Do not preserve human mutes on --ref-snapshot")
    args = parser.parse_args()

    preserve_ref_mutes = not bool(args.no_preserve_ref_mutes)

    with database.SessionLocal() as db:
        ref_proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == args.ref_project).first()
        if not ref_proj:
            raise ValueError(f"Reference project {args.ref_project} not found")
        ref_sess = session_service.open_session(db, args.ref_project)
        ref_base, preserved_mutes = extract_reference_base(ref_sess["session_data"], args.ref_snapshot)

        target_ids: list[int] = list(args.target_project or [])
        if args.vault_id is not None:
            rows = (
                db.query(models.ProjectItem)
                .filter(models.ProjectItem.vault_id == args.vault_id)
                .order_by(models.ProjectItem.id.asc())
                .all()
            )
            excl = set(args.exclude_project or [])
            for r in rows:
                if r.id not in excl and r.id not in target_ids:
                    target_ids.append(r.id)
        if not target_ids:
            target_ids = [args.ref_project]

        for pid in target_ids:
            proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == pid).first()
            if not proj:
                print(f"[SKIP] Project {pid} not found")
                continue
            sess = session_service.open_session(db, pid)
            sdata = sess["session_data"]
            orig_snaps = sdata.get("snapshots") or []
            if not orig_snaps:
                print(f"[SKIP] Project {pid} ({proj.title}): no snapshots found")
                continue

            is_ref = (pid == args.ref_project)
            target_base = copy.deepcopy(ref_base) if is_ref else transfer_reference_base(sdata["graph"], ref_base)
            try:
                new_snaps, qa_rows = recalibrate_project_snapshots(
                    pathlib.Path(proj.absolute_path),
                    target_base,
                    orig_snaps,
                    preserve_ref_snap_id=(args.ref_snapshot if (is_ref and preserve_ref_mutes) else None),
                    preserved_ref_mutes=(preserved_mutes if (is_ref and preserve_ref_mutes) else None),
                )
            except FileNotFoundError as exc:
                print(f"[SKIP] Project {pid} ({proj.title}): {exc}")
                continue

            print_qa(pid, proj.title, qa_rows)
            if args.apply:
                chk = checkpoints.create_checkpoint(db, pid, label=f"Pre-v4-ref-{args.ref_project}-{args.ref_snapshot} baseline")
                session_service.save_project_session(
                    db,
                    pid,
                    "sin",
                    {
                        "graph": target_base,
                        "snapshots": new_snaps,
                        "active_snapshot_id": sdata.get("active_snapshot_id"),
                        "workspace": None,
                    },
                )
                project_service.sync_project_manifest(db, pid)
                print(f"[SAVED] Project {pid} (checkpoint={chk['id']})")
            else:
                print(f"[DRY-RUN] Project {pid} validated ({len(new_snaps)} cuts)")


if __name__ == "__main__":
    main()
