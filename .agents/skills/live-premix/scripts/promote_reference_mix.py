#!/usr/bin/env python3
"""Promote a calibrated SIN reference cut (e.g. Dekap Track 11) to v4.1 Base and extend across projects/vaults."""

from __future__ import annotations

import argparse
import copy
import json
import math
import pathlib
import random
import time
from typing import Any

import numpy as np
import soundfile as sf
from sqlalchemy.exc import OperationalError

from core.fx import process_chain
from core.portable_paths import resolve_portable_path
from ermes.py import compiler
from ermes.py.snapshot import apply_snapshot, validate_snapshot
from gaia import database, models, project_service
from gaia.editor import checkpoints, session_service

GAIN_MIN_DB = -36.0
GAIN_MAX_DB = 12.0

ROLE_STAGING_TARGETS: dict[str, dict[str, Any]] = {
    "kick":       {"target_rms": -28.0, "p99_ceil": -4.5, "pk_ceil": -1.8, "max_gain_db": 12.0},
    "snare":      {"target_rms": -24.5, "p99_ceil": -4.5, "pk_ceil": -1.8, "max_gain_db": 10.0},
    "snare_btm":  {"target_rms": -27.5, "p99_ceil": -6.0, "pk_ceil": -2.0, "max_gain_db": 8.0},
    "hihat":      {"target_rms": -30.5, "p99_ceil": -6.0, "pk_ceil": -2.0, "max_gain_db": 8.0},
    "tom":        {"target_rms": -40.0, "p99_ceil": -6.0, "pk_ceil": -2.0, "max_gain_db": 8.0},
    "tom_low":    {"target_rms": -29.5, "p99_ceil": -6.0, "pk_ceil": -2.0, "max_gain_db": 8.0},
    "overhead_l": {"target_rms": -33.0, "p99_ceil": -6.5, "pk_ceil": -2.0, "max_gain_db": 10.0},
    "overhead_r": {"target_rms": -29.0, "p99_ceil": -6.5, "pk_ceil": -2.0, "max_gain_db": 10.0},
    "overhead_m": {"target_rms": -31.5, "p99_ceil": -6.5, "pk_ceil": -2.0, "max_gain_db": 10.0},
    "bass":       {"target_rms": -25.0, "p99_ceil": -6.0, "pk_ceil": -1.8, "max_gain_db": 8.0},
    "guitar":     {"target_rms": -26.5, "p99_ceil": -6.0, "pk_ceil": -1.8, "max_gain_db": 8.0},
    "keys":       {"target_rms": -27.0, "p99_ceil": -6.0, "pk_ceil": -1.8, "max_gain_db": 12.0},
    "vocal_main": {"target_rms": -19.5, "p99_ceil": -4.5, "pk_ceil": -1.8, "max_gain_db": 16.0},
    "vocal_sec":  {"target_rms": -20.5, "p99_ceil": -4.5, "pk_ceil": -1.8, "max_gain_db": 16.0},
    "perc":       {"target_rms": -28.0, "p99_ceil": -6.0, "pk_ceil": -2.0, "max_gain_db": 10.0},
    "melodic_aux":{"target_rms": -26.5, "p99_ceil": -6.0, "pk_ceil": -1.8, "max_gain_db": 10.0},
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


def split_sample_gain(total_db: float, max_gain_db: float) -> tuple[float, float, float]:
    clamped = round_half_db(clamp(total_db, GAIN_MIN_DB, max_gain_db))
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
    if ("snare" in low or "snr" in low or low.startswith("sn ") or " sn " in low or "sn_" in low or "sn-" in low) and ("bottom" in low or "btm" in low):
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
    if "bass" in low or "tubba" in low or "tuba" in low:
        return "bass"
    if "guitar" in low or "gtr" in low or "cht" in low:
        return "guitar"
    if any(k in low for k in ("mrcas", "marac", "perc", "prc", "spd", "conga", "bongo", "shaker")):
        return "perc"
    if any(k in low for k in ("key", "piano", "synth", "line")):
        return "keys"
    if any(k in low for k in ("moog", "sampler", "seq", "melodic", "viol", "extr", "organ", "rhodes", "cello")):
        return "melodic_aux"
    if "vocal main" in low or "mic main" in low or "lead" in low:
        return "vocal_main"
    if any(k in low for k in ("vocal", "mic", "vox", "horn", "flute", "brass", "sax", "trumpet", "trp")):
        return "vocal_sec"
    return "unknown"


def _resolve_vault_context(db: Any, proj: models.ProjectItem) -> tuple[pathlib.Path | None, str | None]:
    vault = db.query(models.Vault).filter(models.Vault.id == proj.vault_id).first() if proj.vault_id else None
    vstore = None
    vol_label = None
    if vault:
        vol_label = getattr(vault, "volume_label", None)
        custom_path = getattr(vault, "custom_path", None)
        if custom_path:
            vstore = pathlib.Path(str(custom_path))
    if vstore is None and proj.absolute_path:
        p = pathlib.Path(proj.absolute_path)
        if p.parent.parent.is_dir():
            vstore = p.parent.parent
    return vstore, vol_label


def _resolve_sample_path(
    proj_dir: pathlib.Path,
    raw_fp: str,
    *,
    vault_store: pathlib.Path | None = None,
    volume_label_hint: str | None = None,
) -> pathlib.Path | None:
    if not raw_fp:
        return None
    resolved = resolve_portable_path(
        raw_fp,
        project_root=proj_dir,
        vault_store=vault_store,
        volume_label_hint=volume_label_hint,
    )
    if resolved is not None and resolved.is_file():
        return resolved.resolve()
    p = pathlib.Path(raw_fp)
    if p.is_absolute() and p.is_file():
        return p.resolve()
    cand = (proj_dir / p).resolve()
    if cand.is_file():
        return cand
    cand_files = (proj_dir / "files" / p.name).resolve()
    if cand_files.is_file():
        return cand_files
    return resolved


def find_missing_sample_ids(
    proj_dir: pathlib.Path,
    graph: dict[str, Any],
    *,
    vault_store: pathlib.Path | None = None,
    volume_label_hint: str | None = None,
) -> set[str]:
    missing: set[str] = set()
    for node in graph.get("nodes", []):
        if node.get("type") != "sample":
            continue
        raw_fp = str((node.get("properties") or {}).get("filepath") or "")
        fp = _resolve_sample_path(proj_dir, raw_fp, vault_store=vault_store, volume_label_hint=volume_label_hint)
        if fp is None or not fp.is_file():
            missing.add(node["id"])
    return missing


def load_cut_windows(
    proj_dir: pathlib.Path,
    graph: dict[str, Any],
    crop_map: dict[str, tuple[float, float]],
    win_sec: float = 0.5,
    n_wins: int = 16,
    *,
    vault_store: pathlib.Path | None = None,
    volume_label_hint: str | None = None,
) -> tuple[int, dict[str, np.ndarray], set[str], int]:
    bufs: dict[str, np.ndarray] = {}
    missing_sids: set[str] = set()
    sr_out = 48000
    win_samples_out = max(256, int(round(win_sec * sr_out)))
    sample_nodes = [n for n in graph["nodes"] if n.get("type") == "sample"]

    for node in sample_nodes:
        sid = node["id"]
        fp = _resolve_sample_path(
            proj_dir,
            str(node["properties"].get("filepath") or ""),
            vault_store=vault_store,
            volume_label_hint=volume_label_hint,
        )
        if fp is None or not fp.is_file():
            missing_sids.add(sid)
            continue
        info = sf.info(str(fp))
        sr = int(info.samplerate)
        sr_out = sr
        cs, ce = crop_map[sid]
        f0 = max(0, min(info.frames, int(round(cs * info.frames))))
        f1 = max(f0 + 1, min(info.frames, int(round(ce * info.frames))))
        span = f1 - f0
        win = max(256, min(int(round(win_sec * sr)), span))
        win_samples_out = win
        cnt = n_wins if span >= win * n_wins else max(1, span // max(1, win))
        fade = min(64, win // 8)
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

    if sample_nodes and len(missing_sids) == len(sample_nodes):
        raise FileNotFoundError(f"All sample audio files are missing in {proj_dir}")

    placeholder_len = max(win_samples_out, min(win_samples_out * n_wins, sr_out * 8))
    for sid in missing_sids:
        bufs[sid] = np.zeros((1, placeholder_len), dtype=np.float32)

    return sr_out, bufs, missing_sids, win_samples_out


def analyze_vocal_mic(buf: np.ndarray, sr: int, win_samples: int) -> dict[str, Any]:
    mono = np.asarray(buf, dtype=np.float32)
    if mono.ndim > 1:
        mono = mono.mean(axis=0)
    n = mono.shape[0]
    wlen = max(256, min(int(round(0.35 * sr)), win_samples, n))
    step = max(256, min(win_samples, wlen))
    starts = list(range(0, max(1, n - wlen + 1), step))
    freqs = np.fft.rfftfreq(wlen, 1.0 / sr)
    v_mask = (freqs >= 300.0) & (freqs <= 3500.0)
    win = np.hanning(wlen).astype(np.float32)

    frame_rms_db: list[float] = []
    vband_db: list[float] = []
    for st in starts:
        x = mono[st : st + wlen]
        if x.shape[0] < wlen:
            continue
        frame_rms_db.append(20.0 * math.log10(float(np.sqrt(np.mean(x * x) + 1e-12))))
        spec = np.abs(np.fft.rfft(x * win)) ** 2 + 1e-18
        v_e = float(np.mean(spec[v_mask])) if np.any(v_mask) else float(np.mean(spec))
        vband_db.append(10.0 * math.log10(v_e))

    if not frame_rms_db:
        return {"is_active": False, "dV": 0.0, "p95_rms": -120.0, "phrase_rms": -120.0, "peak_db": -120.0}

    f_arr = np.array(frame_rms_db, dtype=np.float64)
    v_arr = np.array(vband_db, dtype=np.float64)
    dV = float(np.max(v_arr) - np.percentile(v_arr, 50))
    p95_rms = float(np.percentile(f_arr, 95))
    phrase_rms = float(np.percentile(f_arr, 90))
    peak_db = lin_to_db(float(np.max(np.abs(mono))))
    is_active = bool(
        (dV >= 14.5 and p95_rms >= -40.0 and peak_db >= -24.0)
        or (p95_rms >= -29.0 and peak_db >= -16.0)
    )
    return {
        "is_active": is_active,
        "dV": round(dV, 2),
        "p95_rms": round(p95_rms, 2),
        "phrase_rms": round(phrase_rms, 2),
        "peak_db": round(peak_db, 2),
    }


def detect_cut_anomalies(
    snap_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
    raw_bufs: dict[str, np.ndarray],
    raw_levels: dict[str, dict[str, float]],
    missing_sids: set[str],
    sr: int,
    win_samples: int,
) -> tuple[list[str], dict[str, float]]:
    anomalies: list[str] = []
    bass_hf_metrics: dict[str, float] = {}
    for sid, node in nodes_by_id.items():
        if node.get("type") != "sample":
            continue
        name = str((node.get("properties") or {}).get("node_name") or sid)
        rk = infer_role_key(name)
        if sid in missing_sids:
            anomalies.append(f"{snap_id}: missing_file ({name})")
            continue
        lvl = raw_levels.get(sid) or {}
        act_rms = float(lvl.get("active_rms_db", -120.0))
        pk = float(lvl.get("peak_db", -120.0))
        if act_rms < -62.0 and pk < -48.0:
            anomalies.append(f"{snap_id}: silent_stem ({name}, rms={act_rms:.1f})")
            continue
        if rk == "snare" and act_rms < -39.0:
            anomalies.append(f"{snap_id}: rimshot_or_low_body_snare ({name}, raw_rms={act_rms:.1f}, capped <= +10 dB)")
        if rk == "bass":
            mono = np.asarray(raw_bufs[sid], dtype=np.float32)
            if mono.ndim > 1:
                mono = mono.mean(axis=0)
            wlen = max(256, min(int(round(0.35 * sr)), win_samples, mono.shape[0]))
            step = max(256, min(win_samples, wlen))
            freqs = np.fft.rfftfreq(wlen, 1.0 / sr)
            lo_mask = (freqs >= 40.0) & (freqs <= 250.0)
            hi_mask = (freqs >= 1500.0) & (freqs <= 8000.0)
            win = np.hanning(wlen).astype(np.float32)
            ratios = []
            for st in range(0, max(1, mono.shape[0] - wlen + 1), step):
                x = mono[st : st + wlen]
                if x.shape[0] < wlen:
                    continue
                spec = np.abs(np.fft.rfft(x * win)) ** 2 + 1e-18
                lo_e = float(np.mean(spec[lo_mask])) if np.any(lo_mask) else 1e-18
                hi_e = float(np.mean(spec[hi_mask])) if np.any(hi_mask) else 1e-18
                ratios.append(10.0 * math.log10((hi_e + 1e-18) / (lo_e + 1e-18)))
            if ratios:
                bass_hf_metrics["name"] = name  # type: ignore[assignment]
                bass_hf_metrics["hf_med"] = float(np.median(ratios))
                bass_hf_metrics["hf_p90"] = float(np.percentile(ratios, 90))
    return anomalies, bass_hf_metrics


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
    bus_stats: dict[str, dict[str, Any]] = {}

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
        if ins:
            max_len = max(arr.shape[-1] for arr in ins)
            x = np.zeros((2, max_len), dtype=np.float32)
            for arr in ins:
                x[:, : arr.shape[-1]] += arr
        else:
            x = np.zeros((2, 48000), dtype=np.float32)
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
        elif nid in ("grp-drums", "grp-melodics", "grp-vocals", "grp-ohs", "n-38"):
            lvl = measure_levels(y, sr)
            bus_stats[nid] = {
                "name": props.get("node_name", nid),
                "out_rms_db": lvl["active_rms_db"],
                "out_pk_db": lvl["peak_db"],
            }
        return y

    master_out = eval_node("master")
    m_lvl = measure_levels(master_out, sr)
    return {"master": m_lvl, "channels": ch_stats, "buses": bus_stats}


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


def _set_gain_module(mod: dict[str, Any], gain_db: float) -> None:
    mod["enabled"] = True
    mod["params"] = {"gain": db_to_lin(gain_db), "gain_db": float(gain_db)}


def _ensure_sample_gain_chain(node: dict[str, Any], sfx: str, *, reset_to_zero: bool = False) -> None:
    props = node.setdefault("properties", {})
    chain = list(props.get("chain") or [])
    pre_id = f"pre_gain_src_{sfx}"
    post_id = f"post_gain_src_{sfx}"
    has_pre = any(m.get("id") == pre_id for m in chain)
    has_post = any(m.get("id") == post_id for m in chain)
    if not has_pre:
        chain.insert(0, {"id": pre_id, "type": "gain", "enabled": True, "params": {"gain": 1.0, "gain_db": 0.0}})
    if not has_post:
        chain.append({"id": post_id, "type": "gain", "enabled": True, "params": {"gain": 1.0, "gain_db": 0.0}})
    if reset_to_zero:
        for m in chain:
            if m.get("id") in (pre_id, post_id):
                _set_gain_module(m, 0.0)
    props["chain"] = chain


def apply_v41_base_refinements(
    graph: dict[str, Any],
    *,
    missing_sids: set[str] | None = None,
) -> None:
    """Enforce v4.1 Base topology invariants across stems, OHs, drums, melodics, vocals, and master."""
    missing_sids = missing_sids or set()
    nodes_by_id = {n["id"]: n for n in graph["nodes"]}
    src_to_ch = {
        c["from"]: c["to"]
        for c in graph.get("connections", [])
        if nodes_by_id.get(c["from"], {}).get("type") == "sample"
    }
    ch_to_src = {ch_id: sid for sid, ch_id in src_to_ch.items()}

    # Count active OH mics routing into OHs sub-bus
    oh_count = sum(
        1
        for n in graph["nodes"]
        if n.get("type") == "track"
        and n["id"].startswith("ch-")
        and infer_role_key(str((n.get("properties") or {}).get("node_name") or "")) in ("overhead_l", "overhead_r", "overhead_m")
    )

    for n in graph["nodes"]:
        nid = n["id"]
        props = n.setdefault("properties", {})
        if n.get("type") == "sample":
            props["crop_start"] = 0.0
            props["crop_end"] = 1.0
            sfx = (src_to_ch.get(nid) or nid.replace("src-", "ch-")).replace("ch-", "")
            _ensure_sample_gain_chain(n, sfx, reset_to_zero=False)
            continue

        if n.get("type") != "track":
            continue

        name = str(props.get("node_name") or "")
        rk = infer_role_key(name)
        chain = list(props.get("chain") or [])

        if nid.startswith("ch-"):
            sfx = nid.replace("ch-", "")
            # Upgrade any legacy 'pre' / 'fader' IDs cleanly
            for m in chain:
                if m.get("id") == "pre":
                    m["id"] = f"pre_gain_{sfx}"
                elif m.get("id") == "fader":
                    m["id"] = f"post_gain_{sfx}"

            # Stem safety: NEVER leave clippers/limiters on individual stems
            chain = [m for m in chain if m.get("type") not in ("clipper", "limiter")]

            src_id = ch_to_src.get(nid)
            is_missing = bool(src_id and src_id in missing_sids)
            if is_missing:
                props["muted"] = True
                for m in chain:
                    if m.get("id") == "mute":
                        m["enabled"] = True
            else:
                props["muted"] = False
                for m in chain:
                    if m.get("id") == "mute":
                        m["enabled"] = False

            if rk == "kick":
                for m in chain:
                    if m.get("id", "").startswith("body_"):
                        p = dict(m.get("params") or {})
                        p["b1_enabled"] = 1
                        p["b1_freq"] = 79
                        p["b1_gain"] = 8.5
                        p["b1_q"] = 0.45
                        m["params"] = p
                    elif m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, 0.5)
                has_comp = any(m.get("type") == "comp" for m in chain)
                if not has_comp:
                    peak_comp = {
                        "id": f"comp_peak_{sfx}" if sfx != "1972" else "comp_8hr18",
                        "type": "comp",
                        "enabled": True,
                        "params": {
                            "attack_ms": 2.8,
                            "knee_db": 3.0,
                            "makeup_db": 0.0,
                            "mix": 100.0,
                            "ratio": 4.0,
                            "release_ms": 80.0,
                            "threshold_db": -7.0,
                        },
                    }
                    post_idx = next((i for i, m in enumerate(chain) if m.get("id", "").startswith("post_gain_")), len(chain))
                    chain.insert(post_idx, peak_comp)
            elif rk in ("overhead_l", "overhead_r", "overhead_m"):
                props["pan"] = 0.0
                pan_val = -0.5 if rk == "overhead_l" else (0.5 if rk == "overhead_r" else 0.0)
                for m in chain:
                    if m.get("type") == "utility":
                        m["params"] = _normalize_utility_params(m.get("params", {}), mode=0, pan=pan_val)
                    elif m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, -3.0)
            elif rk == "bass":
                for m in chain:
                    if m.get("id", "").startswith("body_"):
                        p = dict(m.get("params") or {})
                        p["b1_gain"] = 1.2
                        m["params"] = p
                    elif m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, -1.0)
            elif rk == "guitar":
                props["pan"] = 0.0
                for m in chain:
                    if m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, -6.0)
            elif rk == "keys":
                props["pan"] = 0.0
                for m in chain:
                    if m.get("type") == "utility":
                        m["params"] = _normalize_utility_params(m.get("params", {}), mode=1, pan=0.0)
                    elif m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, -3.0)
            elif rk == "snare_btm":
                has_util = any(m.get("type") == "utility" for m in chain)
                if not has_util:
                    post_idx = next((i for i, m in enumerate(chain) if m.get("id", "").startswith("post_gain_")), len(chain))
                    chain.insert(post_idx, {
                        "id": f"utility_{sfx}",
                        "type": "utility",
                        "enabled": True,
                        "params": _normalize_utility_params({}, mode=0, pan=0.0) | {"invert_l": 1, "invert_r": 1},
                    })
                for m in chain:
                    if m.get("type") == "utility":
                        m["enabled"] = True
                        p = _normalize_utility_params(m.get("params", {}), mode=0, pan=0.0)
                        p["invert_l"] = 1
                        p["invert_r"] = 1
                        m["params"] = p
                    elif m.get("type") == "param_eq":
                        p = dict(m.get("params") or {})
                        if float(p.get("b3_gain", 0.0)) > 0.0:
                            p["b3_gain"] = 0.0
                        if float(p.get("b4_gain", 0.0)) > -1.5:
                            p["b4_gain"] = -1.5
                        m["params"] = p
                    elif m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, -19.0)
            elif rk in ("hihat", "perc", "melodic_aux"):
                aux_post = {"hihat": -10.0, "perc": -6.0, "melodic_aux": -4.0}[rk]
                for m in chain:
                    if m.get("id", "").startswith("post_gain_"):
                        _set_gain_module(m, aux_post)

            props["chain"] = chain

        elif name == "OHs" or nid in ("grp-ohs", "n-38"):
            oh_post = -8.5 if oh_count >= 3 else -7.0
            for m in chain:
                if m.get("id", "").startswith("pre_gain_"):
                    _set_gain_module(m, 1.5)
                elif m.get("type") == "comp":
                    m["enabled"] = True
                    m["params"] = {
                        "attack_ms": 10.0,
                        "knee_db": 3.0,
                        "makeup_db": 0.0,
                        "mix": 100.0,
                        "ratio": 4.0,
                        "release_ms": 100.0,
                        "threshold_db": -35.0,
                    }
                elif m.get("id", "").startswith("post_gain_"):
                    _set_gain_module(m, oh_post)
            props["chain"] = chain

        elif nid == "grp-drums":
            drum_clip = {
                "id": "clipper_en2ux",
                "type": "clipper",
                "enabled": True,
                "params": {"ceiling_db": -6.8, "drive_db": 0.0, "mode": 1, "output_db": 0.0, "softness": 0.9},
            }
            existing_clip = next((m for m in chain if m.get("type") == "clipper"), None)
            if existing_clip:
                existing_clip["enabled"] = True
                existing_clip["params"] = dict(drum_clip["params"])
            else:
                pre_idx = next((i for i, m in enumerate(chain) if m.get("id", "").startswith("pre_gain_")), -1)
                chain.insert(pre_idx + 1, drum_clip)
            for m in chain:
                if m.get("id") == "bus_eq_drums":
                    m["enabled"] = True
                    m["params"] = {
                        "b1_enabled": 1, "b1_freq": 32, "b1_gain": 0.0, "b1_q": 0.71, "b1_type": 0,
                        "b2_enabled": 1, "b2_freq": 115, "b2_gain": -1.5, "b2_q": 0.65, "b2_type": 1,
                        "b3_enabled": 1, "b3_freq": 165, "b3_gain": -2.5, "b3_q": 1.15, "b3_type": 2,
                        "b4_enabled": 0, "b4_freq": 8000, "b4_gain": 0.0, "b4_q": 0.71, "b4_type": 4,
                    }
                elif m.get("id") == "bus_comp_drums":
                    p = dict(m.get("params") or {})
                    p["makeup_db"] = 2.0
                    m["params"] = p
            props["chain"] = chain

        elif nid == "grp-melodics":
            for m in chain:
                if m.get("id") == "bus_eq_melodics":
                    m["enabled"] = True
                    m["params"] = {
                        "b1_enabled": 1, "b1_freq": 34, "b1_gain": 0.0, "b1_q": 0.71, "b1_type": 0,
                        "b2_enabled": 1, "b2_freq": 110, "b2_gain": -1.5, "b2_q": 0.65, "b2_type": 1,
                        "b3_enabled": 0, "b3_freq": 4300, "b3_gain": 0.0, "b3_q": 0.8, "b3_type": 2,
                        "b4_enabled": 0, "b4_freq": 8000, "b4_gain": 0.0, "b4_q": 0.71, "b4_type": 4,
                    }
                elif m.get("id") == "bus_comp_melodics":
                    p = dict(m.get("params") or {})
                    p["makeup_db"] = 1.0
                    m["params"] = p
            props["chain"] = chain

        elif nid == "master":
            for m in chain:
                if m.get("type") == "clipper":
                    m["enabled"] = True
                    m["params"] = {"ceiling_db": 0.0, "drive_db": 9.4, "mode": 1, "output_db": 0.0, "softness": 0.7}
                elif m.get("type") == "limiter":
                    m["enabled"] = True
                    m["params"] = {"ceiling_db": -1.0, "input_gain_db": 0.0, "lookahead_ms": 2.0, "release_ms": 80.0}
            props["chain"] = chain

    # Topological sanity invariant: zero clippers/limiters on ch-*, zero legacy faders
    for n in graph["nodes"]:
        if n.get("type") == "track":
            for m in (n.get("properties") or {}).get("chain", []):
                if m.get("id") == "fader":
                    raise AssertionError(f"Legacy 'fader' module still present on {n['id']}")
                if n["id"].startswith("ch-") and m.get("type") in ("clipper", "limiter"):
                    raise AssertionError(f"Wave-breaking FX '{m.get('type')}' forbidden on stem channel {n['id']}")

    compiler.graph_to_workspace(graph)


def extract_reference_base(orig_data: dict[str, Any], ref_snapshot_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge the reference snapshot into a generalized v4.1 Base graph (unmuting Guitar in Base)."""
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
        if n["type"] == "track" and rk == "guitar":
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

    apply_v41_base_refinements(eff)
    return eff, preserved_ref_mutes


def _clone_chain_with_suffix(ref_chain: list[dict[str, Any]], old_sfx: str, new_sfx: str) -> list[dict[str, Any]]:
    out = []
    for m in ref_chain:
        mc = copy.deepcopy(m)
        if old_sfx and mc.get("id", "").endswith(f"_{old_sfx}"):
            mc["id"] = mc["id"][: -len(old_sfx)] + new_sfx
        out.append(mc)
    return out


def transfer_reference_base(
    target_graph: dict[str, Any],
    ref_base: dict[str, Any],
    *,
    missing_sids: set[str] | None = None,
) -> dict[str, Any]:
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

    ch_role_map: dict[str, str] = {}
    has_oh = False
    for n in g["nodes"]:
        if n.get("type") == "track" and n["id"].startswith("ch-"):
            rk = infer_role_key(str((n.get("properties") or {}).get("node_name") or ""))
            ch_role_map[n["id"]] = rk
            if rk in ("overhead_l", "overhead_r", "overhead_m"):
                has_oh = True

    has_grp_drums = any(n.get("id") == "grp-drums" for n in g["nodes"])
    ohs_node_id = None
    existing_ohs = next((n for n in g["nodes"] if (n.get("properties") or {}).get("node_name") == "OHs"), None)
    if existing_ohs:
        ohs_node_id = existing_ohs["id"]
        if ref_ohs_node:
            existing_ohs["properties"]["chain"] = copy.deepcopy(ref_ohs_node["properties"]["chain"])
    elif has_oh and ref_ohs_node and has_grp_drums:
        ohs_node_id = "grp-ohs"
        ohs_copy = copy.deepcopy(ref_ohs_node)
        ohs_copy["id"] = ohs_node_id
        g["nodes"].append(ohs_copy)

    nodes_by_id = {n["id"]: n for n in g["nodes"]}
    src_to_ch = {
        c["from"]: c["to"]
        for c in g.get("connections", [])
        if nodes_by_id.get(c["from"], {}).get("type") == "sample"
    }

    for n in g["nodes"]:
        nid = n["id"]
        props = n.get("properties") or {}
        rk = infer_role_key(str(props.get("node_name") or ""))
        if n["type"] == "sample":
            props["crop_start"] = 0.0
            props["crop_end"] = 1.0
            sfx = (src_to_ch.get(nid) or nid.replace("src-", "ch-")).replace("ch-", "")
            _ensure_sample_gain_chain(n, sfx, reset_to_zero=True)
            continue
        if n["type"] != "track":
            continue

        if nid.startswith("ch-"):
            sfx = nid.replace("ch-", "")
            props["muted"] = False
            if rk in ("kick", "snare", "overhead_l", "overhead_r", "bass", "guitar", "keys", "vocal_main", "vocal_sec") and rk in ref_by_role:
                ref_sfx, ref_node = ref_by_role[rk]
                props["pan"] = 0.0
                props["chain"] = _clone_chain_with_suffix(ref_node["properties"]["chain"], ref_sfx, sfx)
            elif rk == "overhead_m" and "overhead_l" in ref_by_role:
                ref_sfx, ref_node = ref_by_role["overhead_l"]
                props["pan"] = 0.0
                props["chain"] = _clone_chain_with_suffix(ref_node["properties"]["chain"], ref_sfx, sfx)
            elif rk in ("tom", "tom_low"):
                if rk in ref_by_role:
                    ref_sfx, ref_node = ref_by_role[rk]
                    props["chain"] = _clone_chain_with_suffix(ref_node["properties"]["chain"], ref_sfx, sfx)
                else:
                    for m in props.get("chain", []):
                        if m["id"] in ("fader", f"post_gain_{sfx}"):
                            m["id"] = f"post_gain_{sfx}"
                            _set_gain_module(m, -19.0)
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

    apply_v41_base_refinements(g, missing_sids=missing_sids)
    return g


def _filter_valid_override(node: dict[str, Any], raw_ov: dict[str, Any]) -> dict[str, Any]:
    props = node.get("properties") or {}
    chain_by_id = {m.get("id"): m for m in props.get("chain", []) if isinstance(m, dict) and m.get("id")}
    clean: dict[str, Any] = {}
    for k, v in raw_ov.items():
        if k.startswith("chain."):
            parts = k.split(".", 2)
            if len(parts) < 2 or parts[1] not in chain_by_id:
                continue
        clean[k] = copy.deepcopy(v)
    return clean


def recalibrate_project_snapshots(
    proj_dir: pathlib.Path,
    base_graph: dict[str, Any],
    orig_snapshots: list[dict[str, Any]],
    *,
    vault_store: pathlib.Path | None = None,
    volume_label_hint: str | None = None,
    preserve_ref_snap_id: str | None = None,
    preserved_ref_mutes: dict[str, dict[str, Any]] | None = None,
    preserved_human_nodes: dict[str, set[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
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
    all_anomalies: list[str] = []
    bass_hf_by_snap: list[tuple[str, dict[str, float]]] = []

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

        sr, raw_bufs, missing_sids, win_samples = load_cut_windows(
            proj_dir,
            base_graph,
            crop_map,
            win_sec=0.5,
            n_wins=16,
            vault_store=vault_store,
            volume_label_hint=volume_label_hint,
        )

        raw_levels: dict[str, dict[str, float]] = {}
        voc_analysis: dict[str, dict[str, Any]] = {}
        voc_sids: list[str] = []
        for nid in crop_map:
            raw_levels[nid] = measure_levels(raw_bufs[nid], sr)
            rk = infer_role_key(nodes_by_id[nid]["properties"].get("node_name", nid))
            if rk in ("vocal_main", "vocal_sec") and nid not in missing_sids:
                voc_sids.append(nid)
                voc_analysis[nid] = analyze_vocal_mic(raw_bufs[nid], sr, win_samples)

        cut_anomalies, bass_hf = detect_cut_anomalies(sid_snap, nodes_by_id, raw_bufs, raw_levels, missing_sids, sr, win_samples)
        all_anomalies.extend(cut_anomalies)
        if bass_hf:
            bass_hf_by_snap.append((sid_snap, bass_hf))

        overrides: dict[str, dict[str, Any]] = {}
        voc_bus_auto_muted = False

        if preserve_ref_snap_id and sid_snap == preserve_ref_snap_id:
            for nid, (cs, ce) in crop_map.items():
                overrides[nid] = {"crop_start": cs, "crop_end": ce}
            for ch_id, ch_ov in (preserved_ref_mutes or {}).items():
                overrides[ch_id] = copy.deepcopy(ch_ov)
            meta["premix_version"] = "live_premix_v4_1"
            meta["notes"] = "Reference cut (v4.1 Base + preserved human Guitar mute)"
        else:
            any_voc_active = any(voc_analysis[v]["is_active"] for v in voc_sids) if voc_sids else False
            if voc_sids and not any_voc_active:
                voc_bus_auto_muted = True

            adapted: list[str] = []
            for nid, (cs, ce) in crop_map.items():
                src_ov: dict[str, Any] = {"crop_start": cs, "crop_end": ce}
                name = nodes_by_id[nid]["properties"].get("node_name", nid)
                rk = infer_role_key(name)
                spec = ROLE_STAGING_TARGETS.get(rk)
                if nid in missing_sids:
                    overrides[nid] = src_ov
                    continue

                if spec and nid in src_to_ch:
                    raw_lvl = raw_levels[nid]
                    base_pre, base_post = base_sgains[nid]
                    base_tot = base_pre + base_post
                    sfx = src_to_ch[nid].replace("ch-", "")
                    is_silent = raw_lvl["active_rms_db"] < -62.0 and raw_lvl["peak_db"] < -48.0

                    if is_silent:
                        use_pre, use_post, use_tot = (0.0, 0.0, 0.0)
                    elif rk in ("vocal_main", "vocal_sec"):
                        va = voc_analysis.get(nid, {"is_active": False, "phrase_rms": raw_lvl["active_rms_db"]})
                        if voc_bus_auto_muted:
                            use_pre, use_post, use_tot = (0.0, 0.0, 0.0)
                        elif va["is_active"] or (name in active_vocals and raw_lvl["active_rms_db"] >= -38.0):
                            eff_rms = max(raw_lvl["active_rms_db"], float(va["phrase_rms"]))
                            want_tot = min(
                                spec["target_rms"] - eff_rms,
                                spec["p99_ceil"] - raw_lvl["peak_p99_db"],
                                spec["pk_ceil"] - raw_lvl["peak_db"],
                            )
                            use_pre, use_post, use_tot = split_sample_gain(want_tot, float(spec["max_gain_db"]))
                        else:
                            use_pre, use_post, use_tot = split_sample_gain(min(0.0, base_tot, -3.0), max_gain_db=10.0)
                    else:
                        want_tot = min(
                            spec["target_rms"] - raw_lvl["active_rms_db"],
                            spec["p99_ceil"] - raw_lvl["peak_p99_db"],
                            spec["pk_ceil"] - raw_lvl["peak_db"],
                        )
                        use_pre, use_post, use_tot = split_sample_gain(want_tot, float(spec["max_gain_db"]))

                    if abs(use_pre - base_pre) >= 0.25:
                        src_ov[f"chain.pre_gain_src_{sfx}.params.gain_db"] = float(use_pre)
                        src_ov[f"chain.pre_gain_src_{sfx}.params.gain"] = db_to_lin(use_pre)
                    if abs(use_post - base_post) >= 0.25:
                        src_ov[f"chain.post_gain_src_{sfx}.params.gain_db"] = float(use_post)
                        src_ov[f"chain.post_gain_src_{sfx}.params.gain"] = db_to_lin(use_post)
                    if abs(use_tot - base_tot) >= 0.5:
                        adapted.append(f"{name}({use_tot - base_tot:+.1f})")
                overrides[nid] = src_ov

            if voc_bus_auto_muted and "grp-vocals" in nodes_by_id:
                post_voc = next(
                    (m["id"] for m in nodes_by_id["grp-vocals"]["properties"].get("chain", []) if m["id"].startswith("post_gain_")),
                    "post_gain_vocals",
                )
                overrides["grp-vocals"] = {
                    f"chain.{post_voc}.params.gain_db": -36.0,
                    f"chain.{post_voc}.params.gain": 0.0,
                }

            meta["premix_version"] = "live_premix_v4_1"
            note_bits = []
            if voc_bus_auto_muted:
                note_bits.append("VocBus auto-muted (no vocals)")
            if adapted:
                note_bits.append("SampleGain: " + ", ".join(adapted[:5]))
            meta["notes"] = "; ".join(note_bits) if note_bits else "Pre-mix v4.1 generalized cut"

        # Restore explicitly preserved human overrides (e.g. song-01:grp-vocals, song-06:ch-1982)
        for node_id in sorted((preserved_human_nodes or {}).get(sid_snap, set())):
            if node_id in orig_ov and node_id in nodes_by_id:
                filtered = _filter_valid_override(nodes_by_id[node_id], orig_ov[node_id])
                if filtered:
                    overrides[node_id] = filtered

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

        qa_step = max(1, (len(next(iter(raw_bufs.values()))[0]) // max(1, win_samples)) // 4) if raw_bufs else 1
        qa_chunks = {}
        for k, v in raw_bufs.items():
            slices = [v[:, i * win_samples : (i + 1) * win_samples] for i in range(0, v.shape[1] // max(1, win_samples), qa_step)][:4]
            qa_chunks[k] = np.concatenate(slices, axis=-1) if slices else v[:, : min(v.shape[1], int(round(2.0 * sr)))]
        sim = simulate_effective_graph(eff, qa_chunks, sr)
        n_src_ov = sum(1 for k, v in overrides.items() if k.startswith("src-") and any(p.startswith("chain.") for p in v))
        n_ch_ov = sum(1 for k in overrides if k.startswith("ch-"))
        n_bus_ov = sum(1 for k in overrides if k.startswith("grp-") or k == "master")

        oh_l = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) == "overhead_l"), None)
        oh_r = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) == "overhead_r"), None)
        gtr = next((v for v in sim["channels"].values() if infer_role_key(v["name"]) in ("guitar",)), None)
        vocs = [v for v in sim["channels"].values() if infer_role_key(v["name"]) in ("vocal_main", "vocal_sec") and not v["muted"]]
        gv_gain = overrides.get("grp-vocals", {}).get("chain.post_gain_vocals.params.gain_db", 0.0)
        voc_bus_state = "AUTO-MUTED" if voc_bus_auto_muted else ("MUTED(H)" if float(gv_gain) <= -35.0 else "OPEN")

        qa_rows.append({
            "id": sid_snap,
            "master_rms": sim["master"]["active_rms_db"],
            "master_pk": sim["master"]["peak_db"],
            "drums_pk": sim["buses"].get("grp-drums", {}).get("out_pk_db", -120.0),
            "oh_l_lr": (oh_l["l_rms_db"], oh_l["r_rms_db"]) if oh_l else None,
            "oh_r_lr": (oh_r["l_rms_db"], oh_r["r_rms_db"]) if oh_r else None,
            "gtr_muted": gtr["muted"] if gtr else None,
            "gtr_rms": gtr["out_rms_db"] if gtr else None,
            "voc_bus": voc_bus_state,
            "vocs": [(v["name"], v["out_rms_db"]) for v in vocs],
            "ov_counts": (n_src_ov, n_ch_ov, n_bus_ov),
        })
        new_snapshots.append(new_snap)

    if bass_hf_by_snap:
        sess_med_hf = float(np.median([m["hf_med"] for _, m in bass_hf_by_snap]))
        for s_id, m in bass_hf_by_snap:
            is_outlier = m["hf_med"] >= sess_med_hf + 9.0 and m["hf_med"] > -52.0
            is_severe = m["hf_med"] > -48.0 and m["hf_p90"] > -22.0
            if is_outlier or is_severe:
                all_anomalies.append(
                    f"{s_id}: bass_harsh_highs ({m['name']}, hf_med={m['hf_med']:.1f} vs sess={sess_med_hf:.1f} dB, hf_p90={m['hf_p90']:.1f} dB)"
                )

    return new_snapshots, qa_rows, all_anomalies


def print_qa(pid: int, title: str, qa_rows: list[dict[str, Any]], anomalies: list[str], elapsed_s: float) -> None:
    print(f"\n================ QA Project {pid}: {title} ({len(qa_rows)} cuts, {elapsed_s:.2f}s) ================")
    for r in qa_rows:
        s_ov, c_ov, b_ov = r["ov_counts"]
        ohl = f"L:{r['oh_l_lr'][0]:+.1f}/R:{r['oh_l_lr'][1]:+.1f}" if r["oh_l_lr"] else "-"
        ohr = f"L:{r['oh_r_lr'][0]:+.1f}/R:{r['oh_r_lr'][1]:+.1f}" if r["oh_r_lr"] else "-"
        voc_s = " ".join(f"{n.replace('Vocal ', 'V')}:{v:.1f}" for n, v in r["vocs"])
        gtr_s = "MUTED" if r["gtr_muted"] else (f"{r['gtr_rms']:.1f}" if r["gtr_rms"] is not None else "-")
        print(
            f"  {r['id']:8s} | M_RMS={r['master_rms']:5.1f} M_PK={r['master_pk']:5.1f} D_PK={r['drums_pk']:5.1f} | "
            f"OHL({ohl}) OHR({ohr}) | GTR={gtr_s:>6s} | VocBus={r['voc_bus']:10s} [{voc_s}] | ov(src={s_ov:2d},ch={c_ov},bus={b_ov})"
        )
    if anomalies:
        print(f"  Anomalies ({len(anomalies)}):")
        for a in anomalies:
            print(f"    - {a}")


def _parse_preserve_specs(items: list[str], default_ref_pid: int) -> dict[int, dict[str, set[str]]]:
    parsed: dict[int, dict[str, set[str]]] = {}
    for raw in items:
        parts = [p.strip() for p in raw.split(":") if p.strip()]
        if len(parts) == 3 and parts[0].isdigit():
            pid, snap_id, node_id = int(parts[0]), parts[1], parts[2]
        elif len(parts) == 2:
            pid, snap_id, node_id = default_ref_pid, parts[0], parts[1]
        else:
            raise ValueError(f"Invalid --preserve-human-override '{raw}' (expected [project_id:]snapshot_id:node_id)")
        parsed.setdefault(pid, {}).setdefault(snap_id, set()).add(node_id)
    return parsed


def _commit_with_retry(
    db: Any,
    pid: int,
    ref_proj_id: int,
    ref_snap_id: str,
    target_base: dict[str, Any],
    new_snaps: list[dict[str, Any]],
    active_snapshot_id: Any,
    *,
    max_attempts: int = 6,
) -> dict[str, Any]:
    for attempt in range(max_attempts):
        try:
            chk = checkpoints.create_checkpoint(db, pid, label=f"Pre-v4.1-ref-{ref_proj_id}-{ref_snap_id} baseline")
            session_service.save_project_session(
                db,
                pid,
                "sin",
                {
                    "graph": target_base,
                    "snapshots": new_snaps,
                    "active_snapshot_id": active_snapshot_id,
                    "workspace": None,
                },
            )
            project_service.sync_project_manifest(db, pid)
            return chk
        except OperationalError as exc:
            msg = str(exc).lower()
            db.rollback()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < max_attempts:
                time.sleep(random.uniform(0.4, 1.8))
                continue
            raise
    raise RuntimeError(f"SQLite commit exhausted {max_attempts} retries for project {pid}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Promote a calibrated SIN reference cut to v4.1 Base and extend across projects/vaults.")
    parser.add_argument("--ref-project", type=int, default=15706, help="Reference GAIA project ID (default: 15706)")
    parser.add_argument("--ref-snapshot", type=str, default="song-11", help="Reference snapshot ID (default: song-11)")
    parser.add_argument("--target-project", type=int, nargs="*", default=None, help="Target GAIA project IDs")
    parser.add_argument("--vault-id", type=int, default=None, help="Apply to all projects in this GAIA vault ID")
    parser.add_argument("--exclude-project", type=int, nargs="*", default=[], help="Project IDs to skip when using --vault-id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simulate and print QA without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Create GAIA checkpoints and write updated projects")
    parser.add_argument("--no-preserve-ref-mutes", action="store_true", help="Do not preserve human mutes on --ref-snapshot")
    parser.add_argument(
        "--preserve-human-override",
        action="append",
        default=[],
        help="Preserve specific human override across upgrades as '[project_id:]snapshot_id:node_id'",
    )
    parser.add_argument("--quiet-cuts", action="store_true", help="Print one summary line per project instead of per-cut tables")
    parser.add_argument("--summary-json", type=str, default=None, help="Write compact run summary JSON to this path")
    args = parser.parse_args()

    preserve_ref_mutes = not bool(args.no_preserve_ref_mutes)
    human_preserve_map = _parse_preserve_specs(args.preserve_human_override, args.ref_project)
    summary_projects: list[dict[str, Any]] = []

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
            t0 = time.perf_counter()
            proj_title = f"project-{pid}"
            try:
                proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == pid).first()
                if not proj:
                    print(f"[SKIP] Project {pid} not found")
                    summary_projects.append({"project_id": pid, "title": proj_title, "status": "skipped", "error": "not found"})
                    continue
                proj_title = str(proj.title or proj_title)
                sess = session_service.open_session(db, pid)
                sdata = sess["session_data"]
                orig_snaps = sdata.get("snapshots") or []
                if not orig_snaps:
                    print(f"[SKIP] Project {pid} ({proj_title}): no snapshots found")
                    summary_projects.append({"project_id": pid, "title": proj_title, "status": "skipped", "error": "no snapshots"})
                    continue

                vstore, vol_label = _resolve_vault_context(db, proj)
                pdir = pathlib.Path(proj.absolute_path)
                is_ref = pid == args.ref_project
                missing_sids = find_missing_sample_ids(pdir, sdata["graph"], vault_store=vstore, volume_label_hint=vol_label)
                if is_ref:
                    target_base = copy.deepcopy(ref_base)
                    apply_v41_base_refinements(target_base, missing_sids=missing_sids)
                else:
                    target_base = transfer_reference_base(sdata["graph"], ref_base, missing_sids=missing_sids)

                new_snaps, qa_rows, anomalies = recalibrate_project_snapshots(
                    pdir,
                    target_base,
                    orig_snaps,
                    vault_store=vstore,
                    volume_label_hint=vol_label,
                    preserve_ref_snap_id=(args.ref_snapshot if (is_ref and preserve_ref_mutes) else None),
                    preserved_ref_mutes=(preserved_mutes if (is_ref and preserve_ref_mutes) else None),
                    preserved_human_nodes=human_preserve_map.get(pid),
                )

                elapsed_s = round(time.perf_counter() - t0, 2)
                min_rms = round(min(r["master_rms"] for r in qa_rows), 2)
                max_rms = round(max(r["master_rms"] for r in qa_rows), 2)
                max_pk = round(max(r["master_pk"] for r in qa_rows), 2)
                voc_muted_cnt = sum(1 for r in qa_rows if r["voc_bus"] == "AUTO-MUTED")

                if args.quiet_cuts:
                    print(
                        f"[OK] P{pid} ({proj_title}): cuts={len(new_snaps)} {elapsed_s:.2f}s | "
                        f"RMS=[{min_rms:.1f},{max_rms:.1f}] maxPK={max_pk:.1f} VocMuted={voc_muted_cnt} anom={len(anomalies)}"
                    )
                else:
                    print_qa(pid, proj_title, qa_rows, anomalies, elapsed_s)

                chk_id = None
                if args.apply:
                    chk = _commit_with_retry(
                        db,
                        pid,
                        args.ref_project,
                        args.ref_snapshot,
                        target_base,
                        new_snaps,
                        sdata.get("active_snapshot_id"),
                    )
                    chk_id = chk["id"]
                    print(f"[SAVED] Project {pid} (checkpoint={chk_id})")
                    status = "saved"
                else:
                    print(f"[DRY-RUN] Project {pid} validated ({len(new_snaps)} cuts)")
                    status = "dry_run"

                summary_projects.append({
                    "project_id": pid,
                    "title": proj_title,
                    "status": status,
                    "cuts": len(new_snaps),
                    "runtime_s": elapsed_s,
                    "checkpoint_id": chk_id,
                    "min_rms": min_rms,
                    "max_rms": max_rms,
                    "max_pk": max_pk,
                    "voc_auto_muted_cuts": voc_muted_cnt,
                    "anomalies": anomalies,
                    "error": None,
                })
            except FileNotFoundError as exc:
                db.rollback()
                print(f"[SKIP] Project {pid} ({proj_title}): {exc}")
                summary_projects.append({"project_id": pid, "title": proj_title, "status": "skipped", "error": str(exc)})
            except Exception as exc:
                db.rollback()
                print(f"[ERROR] Project {pid} ({proj_title}): {exc}")
                summary_projects.append({"project_id": pid, "title": proj_title, "status": "error", "error": str(exc)})

    if args.summary_json:
        out_path = pathlib.Path(args.summary_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        totals = {
            "saved": sum(1 for p in summary_projects if p["status"] == "saved"),
            "dry_run": sum(1 for p in summary_projects if p["status"] == "dry_run"),
            "skipped": sum(1 for p in summary_projects if p["status"] == "skipped"),
            "error": sum(1 for p in summary_projects if p["status"] == "error"),
            "cuts": sum(int(p.get("cuts", 0)) for p in summary_projects),
            "voc_auto_muted_cuts": sum(int(p.get("voc_auto_muted_cuts", 0)) for p in summary_projects),
            "anomalies": sum(len(p.get("anomalies", [])) for p in summary_projects),
        }
        out_path.write_text(json.dumps({"projects": summary_projects, "totals": totals}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
