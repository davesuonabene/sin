#!/usr/bin/env python3
"""Closed-loop gain staging, peak compression, stereo width/presence, and limiting
calibration for Zoom H4essential multitrack and stereo recordings in GAIA Vault 3
('Field recordings').

Rules enforced:
- Non-destructive: NEVER alters raw .WAV files on disk and NEVER sets crop cuts
  (crop_start=0.0, crop_end=1.0, snapshots=[] preserved).
- Uses GAIA HTTP API (http://127.0.0.1:8001) to create projects for un-projectized
  zoom_h4 multitracks, create safety checkpoints before modifying existing projects,
  and save validated `sin-graph` sessions.
- Strict manifest.json bounds: all gain trims in [-36, +12] dB, comp makeup in
  [-12, +24] dB, comp threshold in [-60, 0] dB, limiter input in [0, +24] dB.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from scipy import signal

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.fx import (  # noqa: E402
    ClipperProcessor,
    CompressorProcessor,
    LimiterProcessor,
    ParamEqProcessor,
    UtilityProcessor,
    process_chain,
)
from core.shared_dsp import resolve_and_render_graph  # noqa: E402

GAIA_URL = "http://127.0.0.1:8001"
VAULT_ID = 3
GAIN_MIN_DB = -36.0
GAIN_MAX_DB = 12.0

_EQ = ParamEqProcessor()
_COMP = CompressorProcessor()
_CLIP = ClipperProcessor()
_LIM = LimiterProcessor()
_UTIL = UtilityProcessor()


def db_to_lin(db: float) -> float:
    return 0.0 if db <= -35.9 else round(float(10.0 ** (db / 20.0)), 6)


def lin_to_db(val: float) -> float:
    return -120.0 if val <= 1e-6 else float(20.0 * math.log10(val))


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def round_tenth(v: float) -> float:
    return round(float(v) * 10.0) / 10.0


def http_json(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    url = f"{GAIA_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {exc.code} {method} {path}: {body}") from exc


def make_gain_mod(mod_id: str, name: str, gain_db: float, *, fixed: bool = False) -> dict[str, Any]:
    g_db = round_tenth(clamp(gain_db, GAIN_MIN_DB, GAIN_MAX_DB))
    mod: dict[str, Any] = {
        "id": mod_id,
        "name": name,
        "type": "gain",
        "enabled": True,
        "params": {"gain": db_to_lin(g_db), "gain_db": g_db},
    }
    if fixed:
        mod["fixed"] = True
    return mod


def make_eq_mod(
    mod_id: str,
    *,
    b1: tuple[int, int, float, float, float] = (0, 0, 80.0, 0.0, 0.71),
    b2: tuple[int, int, float, float, float] = (0, 2, 320.0, 0.0, 0.90),
    b3: tuple[int, int, float, float, float] = (0, 2, 3600.0, 0.0, 0.80),
    b4: tuple[int, int, float, float, float] = (0, 4, 9000.0, 0.0, 0.71),
) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": "Param EQ",
        "type": "param_eq",
        "enabled": True,
        "params": {
            "b1_enabled": int(b1[0]), "b1_type": int(b1[1]), "b1_freq": round(float(b1[2])), "b1_gain": round_tenth(b1[3]), "b1_q": round(float(b1[4]), 2),
            "b2_enabled": int(b2[0]), "b2_type": int(b2[1]), "b2_freq": round(float(b2[2])), "b2_gain": round_tenth(b2[3]), "b2_q": round(float(b2[4]), 2),
            "b3_enabled": int(b3[0]), "b3_type": int(b3[1]), "b3_freq": round(float(b3[2])), "b3_gain": round_tenth(b3[3]), "b3_q": round(float(b3[4]), 2),
            "b4_enabled": int(b4[0]), "b4_type": int(b4[1]), "b4_freq": round(float(b4[2])), "b4_gain": round_tenth(b4[3]), "b4_q": round(float(b4[4]), 2),
        },
    }


def make_util_mod(
    mod_id: str,
    *,
    mode: int = 0,
    invert_l: int = 0,
    invert_r: int = 0,
    pan: float = 0.0,
) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": "Utility",
        "type": "utility",
        "enabled": True,
        "params": {
            "mode": int(mode),
            "invert_l": int(invert_l),
            "invert_r": int(invert_r),
            "pan": round(clamp(pan, -1.0, 1.0), 2),
        },
    }


def make_comp_mod(
    mod_id: str,
    *,
    threshold_db: float,
    ratio: float,
    attack_ms: float,
    release_ms: float,
    knee_db: float,
    makeup_db: float = 0.0,
    mix: float = 100.0,
) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": "Compressor",
        "type": "comp",
        "enabled": True,
        "params": {
            "threshold_db": round_tenth(clamp(threshold_db, -60.0, 0.0)),
            "ratio": round(clamp(ratio, 1.0, 20.0), 1),
            "attack_ms": round_tenth(clamp(attack_ms, 0.1, 200.0)),
            "release_ms": round(clamp(release_ms, 5.0, 1000.0)),
            "knee_db": round_tenth(clamp(knee_db, 0.0, 12.0)),
            "makeup_db": round_tenth(clamp(makeup_db, -12.0, 24.0)),
            "mix": round(clamp(mix, 0.0, 100.0)),
        },
    }


def make_clipper_mod(
    mod_id: str,
    *,
    mode: int = 1,
    drive_db: float = 0.0,
    ceiling_db: float = 0.0,
    softness: float = 0.22,
    output_db: float = 0.0,
) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": "Soft Clipper",
        "type": "clipper",
        "enabled": True,
        "params": {
            "mode": int(clamp(mode, 0, 2)),
            "drive_db": round_tenth(clamp(drive_db, 0.0, 24.0)),
            "ceiling_db": round_tenth(clamp(ceiling_db, -24.0, 0.0)),
            "softness": round(clamp(softness, 0.0, 1.0), 2),
            "output_db": round_tenth(clamp(output_db, -24.0, 12.0)),
        },
    }


def make_limiter_mod(
    mod_id: str,
    *,
    input_gain_db: float = 0.0,
    ceiling_db: float = -1.0,
    release_ms: float = 85.0,
    lookahead_ms: float = 3.0,
) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": "Limiter",
        "type": "limiter",
        "enabled": True,
        "params": {
            "input_gain_db": round_tenth(clamp(input_gain_db, 0.0, 24.0)),
            "ceiling_db": round_tenth(clamp(ceiling_db, -24.0, 0.0)),
            "release_ms": round(clamp(release_ms, 5.0, 500.0)),
            "lookahead_ms": round_tenth(clamp(lookahead_ms, 0.0, 10.0)),
        },
    }


def select_joint_probe_windows(
    sources: list[dict[str, Any]],
    *,
    max_sec: float = 36.0,
    win_sec: float = 2.0,
) -> list[tuple[int, int]]:
    """Select aligned (start, end) sample windows covering peaks, active events, and timeline spread."""
    if not sources:
        return []
    sr = int(sources[0]["sr"])
    lengths = [
        int(s["valid_frames"]) if s.get("valid_frames") is not None else int(s["raw_planar"].shape[-1])
        for s in sources
    ]
    n = min(lengths)
    max_frames = int(round(max_sec * sr))
    if n <= max_frames or n <= 0:
        return [(0, n)]

    win = max(256, int(round(win_sec * sr)))
    nbins = max(1, n // win)
    total_cnt = max(6, int(round(max_sec / win_sec)))
    if nbins <= total_cnt:
        return [(0, n)]

    # Compute normalized per-bin peak and RMS across active sources so brief spikes/events are never missed
    joint_rms = np.zeros(nbins, dtype=np.float64)
    joint_pk = np.zeros(nbins, dtype=np.float64)
    usable_len = nbins * win
    for s in sources:
        rs = s["raw_stats"]
        if rs.get("is_silent"):
            continue
        arr = s["raw_planar"][:, :usable_len].reshape(s["raw_planar"].shape[0], nbins, win)
        brms = np.sqrt(np.mean(arr * arr, axis=(0, 2)))
        bpk = np.max(np.abs(arr), axis=(0, 2))
        brms_norm = brms / (float(np.max(brms)) + 1e-12)
        bpk_norm = bpk / (float(np.max(bpk)) + 1e-12)
        joint_rms = np.maximum(joint_rms, brms_norm)
        joint_pk = np.maximum(joint_pk, bpk_norm)

    chosen: set[int] = set()
    # 1. Include only the single global peak bin so isolated pops (like mic plug thumps) are seen
    peak_idx = int(np.argmax(joint_pk))
    chosen.add(peak_idx)
    # 2. Fill remaining (total_cnt - 1) slots evenly across the full timeline to avoid active-RMS bias
    for k in range(total_cnt):
        idx = min(nbins - 1, int(round(k * (nbins - 1) / max(1, total_cnt - 1))))
        if idx not in chosen:
            chosen.add(idx)
        if len(chosen) >= total_cnt:
            break
    # If an extra slot remains, fill evenly
    step = max(1, nbins // total_cnt)
    idx = 0
    while len(chosen) < total_cnt and idx < nbins:
        chosen.add(idx)
        idx += step

    return [(b * win, min(n, (b + 1) * win)) for b in sorted(chosen)]


def extract_probe_from_windows(arr: np.ndarray, windows: list[tuple[int, int]], sr: int) -> np.ndarray:
    """Concatenate selected (start, end) windows with 4ms edge cross-fades."""
    if len(windows) == 1 and windows[0][0] == 0:
        return arr[:, : windows[0][1]]
    fade = min(192, sr // 100)
    rin = np.linspace(0.0, 1.0, fade, dtype=np.float32) if fade > 0 else None
    rout = np.linspace(1.0, 0.0, fade, dtype=np.float32) if fade > 0 else None
    chunks = []
    for s0, s1 in windows:
        seg = arr[:, s0:s1].copy()
        if fade > 0 and seg.shape[-1] >= fade * 2:
            seg[:, :fade] *= rin
            seg[:, -fade:] *= rout
        chunks.append(seg)
    return np.concatenate(chunks, axis=-1) if chunks else arr[:, : min(arr.shape[-1], sr)]


def make_strided_probe(arr: np.ndarray, sr: int, *, valid_frames: int | None = None, max_sec: float = 40.0, win_sec: float = 2.0) -> np.ndarray:
    """Return full array if <= max_sec, else evenly strided win_sec chunks with smooth 4ms fades."""
    work = arr[:, :valid_frames] if valid_frames is not None and valid_frames > 0 else arr
    n = work.shape[-1]
    max_frames = int(round(max_sec * sr))
    if n <= max_frames:
        return work
    win = max(256, int(round(win_sec * sr)))
    cnt = max(4, int(round(max_sec / win_sec)))
    fade = min(192, win // 8)
    rin = np.linspace(0.0, 1.0, fade, dtype=np.float32) if fade > 0 else None
    rout = np.linspace(1.0, 0.0, fade, dtype=np.float32) if fade > 0 else None
    chunks = []
    for k in range(cnt):
        pos = int(k * max(0, n - win) / max(1, cnt - 1))
        seg = work[:, pos : pos + win].copy()
        if fade > 0 and seg.shape[-1] >= fade * 2:
            seg[:, :fade] *= rin
            seg[:, -fade:] *= rout
        chunks.append(seg)
    return np.concatenate(chunks, axis=-1)


def sanitize_planar(arr: np.ndarray) -> tuple[np.ndarray, bool, float | None]:
    """Return finite planar float32 (2, N) array, has_nan_tail flag, valid_sec."""
    buf = np.asarray(arr, dtype=np.float32)
    if buf.ndim == 1:
        buf = np.vstack([buf, buf])
    elif buf.shape[0] == 1:
        buf = np.vstack([buf[0], buf[0]])
    elif buf.shape[0] > 2:
        buf = buf[:2]
    fin_mask = np.isfinite(buf).all(axis=0)
    if bool(np.all(fin_mask)):
        return buf, False, None
    # Keep finite prefix cleanly for analysis; zero non-finite samples so DSP never latches NaN
    first_bad = int(np.argmin(fin_mask))
    cleaned = np.where(np.isfinite(buf), buf, 0.0).astype(np.float32, copy=False)
    return cleaned, True, float(first_bad)


def measure_audio(arr: np.ndarray, sr: int, *, valid_frames: int | None = None) -> dict[str, Any]:
    """Measure active RMS, p99 10ms peak, peak, excursion, spectral bands, and stereo metrics."""
    work = arr[:, :valid_frames] if valid_frames is not None and valid_frames > 0 else arr
    n = work.shape[-1]
    if n == 0:
        return {
            "pk_db": -120.0, "p99_db": -120.0, "act_rms_db": -120.0,
            "p10_db": -120.0, "p95_db": -120.0, "excursion_db": 0.0, "crest_db": 0.0,
            "lr_diff_db": 0.0, "corr": 1.0, "ms_db": 120.0,
            "bands": {"sub": -120.0, "lo": -120.0, "mid": -120.0, "pres": -120.0, "air": -120.0},
            "is_silent": True,
        }
    max_abs = float(np.max(np.abs(work)))
    if max_abs < 1e-8:
        return {
            "pk_db": -120.0, "p99_db": -120.0, "act_rms_db": -120.0,
            "p10_db": -120.0, "p95_db": -120.0, "excursion_db": 0.0, "crest_db": 0.0,
            "lr_diff_db": 0.0, "corr": 1.0, "ms_db": 120.0,
            "bands": {"sub": -120.0, "lo": -120.0, "mid": -120.0, "pres": -120.0, "air": -120.0},
            "is_silent": True,
        }

    pk_db = lin_to_db(max_abs)
    blk = max(64, int(round(0.100 * sr)))
    nb = n // blk
    if nb >= 4:
        tr = work[:, : nb * blk].reshape(work.shape[0], nb, blk)
        brms = np.sqrt(np.mean(tr * tr, axis=(0, 2)))
        bdb = 20.0 * np.log10(np.maximum(1e-9, brms))
        p10 = float(np.percentile(bdb, 10))
        p95 = float(np.percentile(bdb, 95))
        gate = max(-110.0, p95 - 18.0)
        act = brms[bdb >= gate]
        act_rms_db = lin_to_db(float(np.sqrt(np.mean(act * act)))) if act.size >= 1 else lin_to_db(float(np.sqrt(np.mean(work * work))))
    else:
        act_rms_db = lin_to_db(float(np.sqrt(np.mean(work * work))))
        p10 = act_rms_db
        p95 = act_rms_db

    p10_blk = max(32, int(round(0.010 * sr)))
    np10 = n // p10_blk
    if np10 >= 10:
        p10_pk = np.max(np.abs(work[:, : np10 * p10_blk].reshape(work.shape[0], np10, p10_blk)), axis=(0, 2))
        p10_pk_db = 20.0 * np.log10(np.maximum(1e-9, p10_pk))
        act_p10 = p10_pk_db[p10_pk_db > max(-110.0, float(np.percentile(p10_pk_db, 95)) - 24.0)]
        p99_db = float(np.percentile(act_p10, 99.0)) if act_p10.size >= 5 else pk_db
    else:
        p99_db = pk_db

    # Spectral distribution (up to 16 x 0.5s strided windows)
    w = min(int(0.5 * sr), n)
    nwin = min(16, max(1, n // w))
    specs = []
    win = np.hanning(w).astype(np.float32)
    freqs = np.fft.rfftfreq(w, 1.0 / sr)
    for idx in range(nwin):
        pos = int(idx * max(0, n - w) / max(1, nwin - 1)) if nwin > 1 else 0
        seg = work[:, pos : pos + w].mean(axis=0)
        specs.append(np.abs(np.fft.rfft(seg * win)) ** 2)
    mean_spec = np.mean(specs, axis=0) + 1e-18
    tot_e = 10.0 * math.log10(float(np.sum(mean_spec)) + 1e-18)

    def rel_band(f0: float, f1: float) -> float:
        m = (freqs >= f0) & (freqs < f1)
        if not np.any(m):
            return -60.0
        return 10.0 * math.log10(float(np.sum(mean_spec[m])) + 1e-18) - tot_e

    bands = {
        "sub": round(rel_band(20.0, 80.0), 1),
        "lo": round(rel_band(80.0, 250.0), 1),
        "mid": round(rel_band(250.0, 2000.0), 1),
        "pres": round(rel_band(2000.0, 6000.0), 1),
        "air": round(rel_band(6000.0, 18000.0), 1),
    }

    L, R = work[0], work[1]
    l_rms = float(np.sqrt(np.mean(L * L)))
    r_rms = float(np.sqrt(np.mean(R * R)))
    lr_diff_db = lin_to_db(l_rms) - lin_to_db(r_rms)
    L_c = L - float(np.mean(L))
    R_c = R - float(np.mean(R))
    denom = math.sqrt(float(np.mean(L_c * L_c)) * float(np.mean(R_c * R_c))) + 1e-12
    corr = float(np.mean(L_c * R_c) / denom)
    mid = 0.5 * (L + R)
    side = 0.5 * (L - R)
    ms_db = lin_to_db(float(np.sqrt(np.mean(mid * mid)))) - lin_to_db(float(np.sqrt(np.mean(side * side))))

    return {
        "pk_db": round(pk_db, 2),
        "p99_db": round(p99_db, 2),
        "act_rms_db": round(act_rms_db, 2),
        "p10_db": round(p10, 2),
        "p95_db": round(p95, 2),
        "excursion_db": round(p95 - p10, 2),
        "crest_db": round(pk_db - act_rms_db, 2),
        "lr_diff_db": round(lr_diff_db, 2),
        "corr": round(corr, 3),
        "ms_db": round(ms_db, 2),
        "bands": bands,
        "is_silent": False,
    }


def check_tr1_vs_trmic_polarity(tr1: np.ndarray, trmic: np.ndarray, sr: int, valid_frames: int | None) -> tuple[bool, float, float]:
    """Return (should_invert_tr1, best_r, lag_ms) via >120Hz cross-correlation within +/-3ms."""
    n = min(tr1.shape[-1], trmic.shape[-1])
    if valid_frames is not None:
        n = min(n, valid_frames)
    if n < 2000:
        return False, 0.0, 0.0
    t1 = tr1[0, :n]
    tm = 0.5 * (trmic[0, :n] + trmic[1, :n])
    sos = signal.butter(2, 120.0, btype="highpass", fs=sr, output="sos")
    pk_idx = int(np.argmax(np.abs(t1)))
    s0 = max(0, pk_idx - sr)
    s1 = min(n, s0 + 4 * sr)
    if s1 - s0 < 1000:
        return False, 0.0, 0.0
    a = signal.sosfilt(sos, t1[s0:s1])
    b = signal.sosfilt(sos, tm[s0:s1])
    denom = float(np.sqrt(np.sum(a * a) * np.sum(b * b))) + 1e-12
    max_lag = int(round(0.003 * sr))
    nfft = 1 << int(np.ceil(math.log2(len(a) + len(b))))
    cc = np.fft.irfft(np.fft.rfft(a, nfft) * np.conj(np.fft.rfft(b, nfft)))
    pos_cc = np.concatenate([cc[-max_lag:], cc[: max_lag + 1]]) / denom
    min_i = int(np.argmin(pos_cc))
    max_i = int(np.argmax(pos_cc))
    min_r = float(pos_cc[min_i])
    max_r = float(pos_cc[max_i])
    lag_ms = (min_i - max_lag) * 1000.0 / sr
    if min_r <= -0.25 and abs(min_r) > 1.25 * max(0.0, max_r):
        return True, round(min_r, 3), round(lag_ms, 2)
    best_i = max_i if abs(max_r) >= abs(min_r) else min_i
    return False, round(float(pos_cc[best_i]), 3), round((best_i - max_lag) * 1000.0 / sr, 2)


def classify_stem_role(filename: str, role_attr: str | None) -> str:
    fn = filename.lower()
    if role_attr == "mixdown" or "_trlr" in fn:
        return "mixdown"
    if "_tr1." in fn:
        return "tr1"
    if "_tr2." in fn:
        return "tr2"
    if "_trmic." in fn:
        return "trmic"
    return "mixdown"


def split_two_gains(total_db: float, *, max_total: float = 24.0) -> tuple[float, float]:
    """Split gain into two [-36, +12] dB gain modules."""
    g = round_tenth(clamp(total_db, -72.0, max_total))
    if -36.0 <= g <= 12.0:
        return g, 0.0
    if g > 12.0:
        return 12.0, round_tenth(clamp(g - 12.0, 0.0, 12.0))
    return -36.0, round_tenth(clamp(g + 36.0, -36.0, 0.0))


def calibrate_multitrack(
    mt_row: dict[str, Any],
    children: list[dict[str, Any]],
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Analyze stems and synthesize a fully calibrated sin-graph + QA telemetry."""
    mt_id = int(mt_row["id"])
    mt_name = Path(mt_row["absolute_path"]).name

    audio_children = [c for c in children if c["type"] in ("audio", "track", "sample")]
    stems_info: list[dict[str, Any]] = []
    raw_audio_by_role: dict[str, tuple[np.ndarray, int, float | None]] = {}

    for c in sorted(audio_children, key=lambda x: Path(x["absolute_path"]).name.lower()):
        meta = json.loads(c["metadata_json"] or "{}")
        role = classify_stem_role(Path(c["absolute_path"]).name, meta.get("profile_role"))
        stems_info.append({"row": c, "role": role, "meta": meta})

    sources = [s for s in stems_info if s["role"] != "mixdown"]
    if not sources:
        # Fallback if a folder somehow only had mixdown
        sources = stems_info

    # Load and measure active source channels
    sos_hp120 = signal.butter(2, 120.0, btype="highpass", fs=48000, output="sos")
    sos_hp180 = signal.butter(2, 180.0, btype="highpass", fs=48000, output="sos")
    has_nan_tail = False
    nan_valid_sec: float | None = None

    for s in sources:
        fp = s["row"]["absolute_path"]
        raw, sr = sf.read(fp, dtype="float32", always_2d=True)
        planar, is_nan, first_bad_frame = sanitize_planar(raw.T)
        valid_frames = int(first_bad_frame) if is_nan and first_bad_frame is not None else None
        if is_nan:
            has_nan_tail = True
            nan_valid_sec = round(float(first_bad_frame) / float(sr), 2) if first_bad_frame else 0.0
        s["sr"] = sr
        s["raw_planar"] = planar
        s["valid_frames"] = valid_frames
        s["raw_stats"] = measure_audio(planar, sr, valid_frames=valid_frames)
        raw_audio_by_role[s["role"]] = (planar, sr, valid_frames)

    # Extract time-aligned peak/active/spread probes across all sources
    probe_windows = select_joint_probe_windows(sources, max_sec=36.0, win_sec=2.0)
    for s in sources:
        sr = int(s["sr"])
        s["probe_planar"] = extract_probe_from_windows(s["raw_planar"], probe_windows, sr)
        work = s["probe_planar"]
        if work.shape[-1] > 2000 and not s["raw_stats"]["is_silent"]:
            hp_tmp = signal.sosfilt(sos_hp120, work)
            s["hp120_stats"] = measure_audio(hp_tmp, sr)
            if s["role"] == "trmic" and s["hp120_stats"]["corr"] < 0.14:
                hp180_tmp = signal.sosfilt(sos_hp180, work)
                s["hp180_stats"] = measure_audio(hp180_tmp, sr)
            else:
                s["hp180_stats"] = s["hp120_stats"]
        else:
            s["hp120_stats"] = s["raw_stats"]
            s["hp180_stats"] = s["raw_stats"]

    # Determine HPF, EQ, Utility per source
    active_roles = {s["role"] for s in sources if not s["raw_stats"]["is_silent"]}
    has_tr1 = "tr1" in active_roles
    has_tr2 = "tr2" in active_roles
    has_trmic = "trmic" in active_roles

    invert_tr1 = False
    xcorr_r, xcorr_lag = 0.0, 0.0
    if has_tr1 and has_trmic:
        t1_arr, t1_sr, t1_vf = raw_audio_by_role["tr1"]
        tm_arr, tm_sr, tm_vf = raw_audio_by_role["trmic"]
        vf = min(x for x in (t1_vf, tm_vf) if x is not None) if (t1_vf or tm_vf) else None
        invert_tr1, xcorr_r, xcorr_lag = check_tr1_vs_trmic_polarity(t1_arr, tm_arr, t1_sr, vf)

    for s in sources:
        role = s["role"]
        rs = s["raw_stats"]
        hs = s["hp120_stats"]
        hs180 = s["hp180_stats"]
        sr = s["sr"]
        if rs["is_silent"]:
            s["eq_params"] = make_eq_mod(f"eq_{s['row']['id']}")
            s["util_params"] = None
            s["hp_stats"] = rs
            continue

        b_sub = rs["bands"]["sub"]
        # 1. Choose HPF (Low Cut)
        if role == "trmic":
            corr_r = rs["corr"]
            corr_h = hs["corr"]
            if hs["corr"] < 0.12 and hs180["corr"] > hs["corr"] + 0.04 and hs180["bands"]["mid"] > -12.0:
                hp_freq = 175.0
                hp_q = 1.15
            elif b_sub > -6.0 or corr_r < -0.15 or (corr_r < 0.12 and (corr_h - corr_r) > 0.15):
                hp_freq = 155.0 if corr_r < -0.35 else 135.0
                hp_q = 1.40  # ~24 dB/oct
            elif b_sub > -14.0:
                hp_freq = 100.0
                hp_q = 0.71
            else:
                hp_freq = 75.0
                hp_q = 0.71
        else:
            if b_sub > -8.0:
                hp_freq = 105.0
                hp_q = 1.15
            elif b_sub > -15.0:
                hp_freq = 85.0
                hp_q = 0.71
            else:
                hp_freq = 65.0
                hp_q = 0.71

        # Simulate HPF first to measure clean mid/high & stereo balance
        hp_only_mod = make_eq_mod("tmp", b1=(1, 0, hp_freq, 0.0, hp_q))
        hp_buf = _EQ.process(s["probe_planar"], hp_only_mod["params"], sample_rate=sr)
        hp_stats = measure_audio(hp_buf, sr)
        s["hp_stats"] = hp_stats

        # 2. Mud / Presence / Air EQ bands (subtle & transparent)
        hb = hp_stats["bands"]
        b2 = (0, 2, 320.0, 0.0, 0.90)
        if (hb["lo"] - hb["mid"]) > 4.0:
            cut = round_tenth(clamp(-(hb["lo"] - hb["mid"]) * 0.35, -2.5, -1.0))
            b2 = (1, 2, 320.0, cut, 0.90)

        b3 = (0, 2, 3600.0, 0.0, 0.80)
        if hb["pres"] < -17.0 and hp_stats["excursion_db"] >= 7.0:
            lift = round_tenth(clamp((-15.5 - hb["pres"]) * 0.25, 0.8, 2.0))
            b3 = (1, 2, 3600.0, lift, 0.80)

        b4 = (0, 4, 9000.0, 0.0, 0.71)
        if role == "trmic" and hb["air"] < -21.0 and hp_stats["excursion_db"] >= 12.0 and hp_stats["act_rms_db"] > -65.0:
            air_lift = round_tenth(clamp((-19.0 - hb["air"]) * 0.20, 0.8, 1.8))
            b4 = (1, 4, 9000.0, air_lift, 0.71)

        s["eq_mod"] = make_eq_mod(f"eq_{s['row']['id']}", b1=(1, 0, hp_freq, 0.0, hp_q), b2=b2, b3=b3, b4=b4)

        # 3. Utility (Polarity on Tr1 if needed; centered L/R balance pan on skewed TrMic)
        # Note: Utility pan > 0 attenuates L (pans right); pan < 0 attenuates R (pans left).
        # Thus if lr_diff_db = L_db - R_db < 0 (R too loud), pan_corr MUST be < 0!
        util_mod = None
        if role == "tr1" and invert_tr1:
            util_mod = make_util_mod(f"util_{s['row']['id']}", mode=0, invert_l=1, invert_r=1, pan=0.0)
        elif role == "trmic":
            lr_skew = hp_stats["lr_diff_db"] if abs(rs["lr_diff_db"] - hp_stats["lr_diff_db"]) <= 2.5 else 0.5 * (rs["lr_diff_db"] + hp_stats["lr_diff_db"])
            if abs(lr_skew) > 2.2 or abs(rs["lr_diff_db"]) > 3.0:
                eff_skew = lr_skew if abs(lr_skew) >= abs(rs["lr_diff_db"]) * 0.5 else rs["lr_diff_db"]
                pan_corr = round(clamp(eff_skew * 0.055, -0.35, 0.35), 2)
                util_mod = make_util_mod(f"util_{s['row']['id']}", mode=0, invert_l=0, invert_r=0, pan=pan_corr)
        s["util_mod"] = util_mod

    # Decide Shotgun vs Panoramics Presence & Target RMS per channel
    blend_mode = "single"
    if has_tr1 and has_trmic:
        s1 = next(s for s in sources if s["role"] == "tr1")
        sm = next(s for s in sources if s["role"] == "trmic")
        h1, hm = s1["hp_stats"], sm["hp_stats"]
        rm = sm["raw_stats"]

        score = 0.0
        if hm["corr"] >= 0.15:
            score += 2.0
        elif hm["corr"] < 0.05:
            score -= 2.5

        if rm["bands"]["sub"] <= -10.0 or hm["corr"] >= 0.25:
            score += 1.0
        elif rm["bands"]["sub"] > -4.0 and hm["corr"] < 0.18:
            score -= 1.0

        exc_diff = hm["excursion_db"] - h1["excursion_db"]
        if exc_diff >= -2.0:
            score += 1.5
        elif exc_diff < -4.0:
            score -= 1.5

        clarity_mic = hm["bands"]["mid"] + hm["bands"]["pres"]
        clarity_tr1 = h1["bands"]["mid"] + h1["bands"]["pres"]
        if clarity_mic > clarity_tr1 - 1.5:
            score += 1.5
        elif hm["bands"]["pres"] - h1["bands"]["pres"] < -6.0:
            score -= 2.0

        if h1["excursion_db"] < 8.0 and hm["excursion_db"] > 14.0:
            score += 2.0

        if score >= 2.5:
            blend_mode = "panoramics_forward"
            s1["target_ch_rms"] = -25.5
            sm["target_ch_rms"] = -21.5
        elif score >= 0.0:
            blend_mode = "balanced"
            s1["target_ch_rms"] = -22.5
            sm["target_ch_rms"] = -23.0
        else:
            blend_mode = "shotgun_forward"
            s1["target_ch_rms"] = -21.5
            sm["target_ch_rms"] = -27.5
    elif has_tr1 and has_tr2:
        blend_mode = "dual_mono"
        s1 = next(s for s in sources if s["role"] == "tr1")
        s2 = next(s for s in sources if s["role"] == "tr2")
        s1["target_ch_rms"] = -22.0
        s2["target_ch_rms"] = -24.5
    elif has_trmic:
        blend_mode = "stereo_only"
        sm = next(s for s in sources if s["role"] == "trmic")
        cr = sm["hp_stats"]["crest_db"]
        sm["target_ch_rms"] = -23.5 if cr > 34.0 else -21.5
    else:
        blend_mode = "mono_only"
        for s in sources:
            cr = s["hp_stats"]["crest_db"]
            s["target_ch_rms"] = -23.5 if cr > 34.0 else -21.5

    # Stage each source channel (src gain -> ch_pre -> EQ -> Utility -> Comp -> ch_post)
    ch_outputs: list[np.ndarray] = []
    nodes: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []
    grp_id = f"grp-{mt_id}"

    for s in stems_info:
        item = s["row"]
        sid = f"src-{item['id']}"
        chid = f"ch-{item['id']}"
        sfx = str(item["id"])
        fp_posix = Path(item["absolute_path"]).resolve().as_posix()
        title = Path(item["absolute_path"]).name

        if s["role"] == "mixdown" and s not in sources:
            nodes.append({
                "id": sid,
                "type": "sample",
                "properties": {
                    "asset_ref": int(item["id"]),
                    "crop_start": 0.0,
                    "crop_end": 1.0,
                    "filepath": fp_posix,
                    "node_name": title,
                    "original_bpm": 120.0,
                    "sample_type": "one_shot",
                    "stretch_factor": 1.0,
                    "stretch_mode": "off",
                    "target_bpm": 120.0,
                    "chain": [
                        make_gain_mod(f"pre_gain_src_{sfx}", "Pre-Gain", 0.0, fixed=True),
                        make_gain_mod(f"post_gain_src_{sfx}", "Post-Gain", 0.0, fixed=True),
                    ],
                },
            })
            nodes.append({
                "id": chid,
                "type": "track",
                "properties": {
                    "node_name": f"{title} Bus",
                    "total_bars": "auto",
                    "muted": True,
                    "chain": [
                        make_gain_mod(f"pre_gain_{sfx}", "Pre-Gain", 0.0, fixed=True),
                        make_gain_mod(f"post_gain_{sfx}", "Post-Gain", 0.0, fixed=True),
                        {"id": "mute", "name": "Mute", "type": "gain", "enabled": True, "params": {"gain": 0.0}},
                    ],
                },
            })
            connections.append({"from": sid, "to": chid, "type": "audio"})
            connections.append({"from": chid, "to": grp_id, "type": "audio"})
            continue

        sr = s["sr"]
        rs = s["raw_stats"]
        if rs["is_silent"]:
            nodes.append({
                "id": sid,
                "type": "sample",
                "properties": {
                    "asset_ref": int(item["id"]),
                    "crop_start": 0.0,
                    "crop_end": 1.0,
                    "filepath": fp_posix,
                    "node_name": title,
                    "original_bpm": 120.0,
                    "sample_type": "one_shot",
                    "stretch_factor": 1.0,
                    "stretch_mode": "off",
                    "target_bpm": 120.0,
                    "chain": [
                        make_gain_mod(f"pre_gain_src_{sfx}", "Pre-Gain", 0.0, fixed=True),
                        make_gain_mod(f"post_gain_src_{sfx}", "Post-Gain", 0.0, fixed=True),
                    ],
                },
            })
            nodes.append({
                "id": chid,
                "type": "track",
                "properties": {
                    "node_name": f"{title} Bus",
                    "total_bars": "auto",
                    "muted": True,
                    "chain": [
                        make_gain_mod(f"pre_gain_{sfx}", "Pre-Gain", 0.0, fixed=True),
                        make_gain_mod(f"post_gain_{sfx}", "Post-Gain", 0.0, fixed=True),
                        {"id": "mute", "name": "Mute", "type": "gain", "enabled": True, "params": {"gain": 0.0}},
                    ],
                },
            })
            connections.append({"from": sid, "to": chid, "type": "audio"})
            connections.append({"from": chid, "to": grp_id, "type": "audio"})
            continue

        hs = s["hp_stats"]
        target_ch_rms = float(s["target_ch_rms"])

        # Measure EQ+Utility delta on probe and anchor active RMS/p99 to FULL-file stats
        raw_probe_stats = measure_audio(s["probe_planar"], sr)
        pre_chain_tmp = [s["eq_mod"]] + ([s["util_mod"]] if s["util_mod"] else [])
        post_eq_buf = process_chain(s["probe_planar"], pre_chain_tmp, sample_rate=sr)
        post_eq_stats = measure_audio(post_eq_buf, sr)

        eq_rms_delta = clamp(post_eq_stats["act_rms_db"] - raw_probe_stats["act_rms_db"], -18.0, 6.0)
        eq_p99_delta = clamp(post_eq_stats["p99_db"] - raw_probe_stats["p99_db"], -18.0, 6.0)
        est_post_eq_rms = rs["act_rms_db"] + eq_rms_delta
        # If probe and full differ slightly, anchor pre-comp sizing on full-compensated estimate
        est_post_eq_p99 = rs["p99_db"] + eq_p99_delta

        # Estimate total gain needed; allocate up to +24dB on src-*, up to +12dB on ch_pre if still very quiet
        total_est_db = target_ch_rms - est_post_eq_rms
        # Prevent massive peak overload into comp: cap pre-comp gain so pre-comp p99 <= -3.5 dBFS
        max_pre_comp_gain_db = -3.5 - max(post_eq_stats["p99_db"], est_post_eq_p99 - 2.0)
        desired_pre_comp_db = clamp(min(total_est_db, max_pre_comp_gain_db), -36.0, 36.0)
        # Keep ch_pre = 0 unless needed (> +24 dB) so GAIA Timeline slider stays clean
        if desired_pre_comp_db <= 24.0:
            src_total_db = desired_pre_comp_db
            ch_pre_db = 0.0
        else:
            src_total_db = 24.0
            ch_pre_db = clamp(desired_pre_comp_db - 24.0, 0.0, 12.0)

        src_pre_db, src_post_db = split_two_gains(src_total_db, max_total=24.0)
        eff_pre_comp_db = src_pre_db + src_post_db + ch_pre_db

        pre_comp_buf = (post_eq_buf * (10.0 ** (eff_pre_comp_db / 20.0))).astype(np.float32, copy=False)
        pre_comp_stats = measure_audio(pre_comp_buf, sr)

        # Configure Peak Compressor (faster attack on spiky crackle/click/hit events)
        spike_crest = pre_comp_stats["pk_db"] - pre_comp_stats["p99_db"]
        is_spiky = spike_crest > 16.0 or pre_comp_stats["crest_db"] > 38.0
        is_impulsive = pre_comp_stats["crest_db"] > 29.0
        if s["role"] == "trmic":
            if is_spiky:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 3.5, 2.0, 65.0, 3.5, 7.5
            elif is_impulsive:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 2.8, 7.5, 95.0, 4.5, 6.5
            else:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 2.2, 16.0, 130.0, 5.5, 5.5
        else:
            if is_spiky:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 4.6, 1.2, 55.0, 3.0, 8.5
            elif is_impulsive:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 3.6, 4.0, 80.0, 3.5, 7.5
            else:
                ratio, attack_ms, release_ms, knee_db, thr_offset = 2.8, 12.0, 110.0, 4.5, 6.0

        est_pre_comp_p99 = est_post_eq_p99 + eff_pre_comp_db
        thr_db = round_tenth(clamp(min(pre_comp_stats["p99_db"], est_pre_comp_p99) - thr_offset, -58.0, -6.0))
        comp_test = make_comp_mod(
            f"comp_{sfx}",
            threshold_db=thr_db, ratio=ratio, attack_ms=attack_ms,
            release_ms=release_ms, knee_db=knee_db, makeup_db=0.0, mix=100.0,
        )
        post_comp0_buf = _COMP.process(pre_comp_buf, comp_test["params"], sample_rate=sr)
        post_comp0_stats = measure_audio(post_comp0_buf, sr)

        comp_rms_delta = clamp(post_comp0_stats["act_rms_db"] - pre_comp_stats["act_rms_db"], -18.0, 2.0)
        est_post_comp0_rms = est_post_eq_rms + eff_pre_comp_db + comp_rms_delta
        rem_gain_db = min(target_ch_rms - est_post_comp0_rms, -8.0 - post_comp0_stats["act_rms_db"])
        # Put up to +24dB into comp makeup, overflow into ch_post [-36, +12]
        if rem_gain_db >= 0.0:
            makeup_db = round_tenth(clamp(rem_gain_db, 0.0, 24.0))
            ch_post_db = round_tenth(clamp(rem_gain_db - makeup_db, -36.0, 12.0))
        else:
            makeup_db = 0.0
            ch_post_db = round_tenth(clamp(rem_gain_db, -36.0, 12.0))

        comp_mod = make_comp_mod(
            f"comp_{sfx}",
            threshold_db=thr_db, ratio=ratio, attack_ms=attack_ms,
            release_ms=release_ms, knee_db=knee_db, makeup_db=makeup_db, mix=100.0,
        )
        ch_out_buf = _COMP.process(pre_comp_buf, comp_mod["params"], sample_rate=sr) * (10.0 ** (ch_post_db / 20.0))
        ch_outputs.append(ch_out_buf.astype(np.float32, copy=False))
        s["ch_out_stats"] = measure_audio(ch_out_buf, sr)
        s["gain_summary"] = {
            "src_db": round_tenth(src_pre_db + src_post_db),
            "ch_pre_db": round_tenth(ch_pre_db),
            "comp_thr": thr_db,
            "comp_mk": makeup_db,
            "ch_post_db": ch_post_db,
        }

        ch_chain: list[dict[str, Any]] = [
            make_gain_mod(f"pre_gain_{sfx}", "Pre-Gain", ch_pre_db, fixed=True),
            s["eq_mod"],
        ]
        if s["util_mod"]:
            ch_chain.append(s["util_mod"])
        ch_chain.extend([
            comp_mod,
            make_gain_mod(f"post_gain_{sfx}", "Post-Gain", ch_post_db, fixed=True),
            {"id": "mute", "name": "Mute", "type": "gain", "enabled": False, "params": {"gain": 0.0}},
        ])

        nodes.append({
            "id": sid,
            "type": "sample",
            "properties": {
                "asset_ref": int(item["id"]),
                "crop_start": 0.0,
                "crop_end": 1.0,
                "filepath": fp_posix,
                "node_name": title,
                "original_bpm": 120.0,
                "sample_type": "one_shot",
                "stretch_factor": 1.0,
                "stretch_mode": "off",
                "target_bpm": 120.0,
                "chain": [
                    make_gain_mod(f"pre_gain_src_{sfx}", "Pre-Gain", src_pre_db, fixed=True),
                    make_gain_mod(f"post_gain_src_{sfx}", "Post-Gain", src_post_db, fixed=True),
                ],
            },
        })
        nodes.append({
            "id": chid,
            "type": "track",
            "properties": {
                "node_name": f"{title} Bus",
                "total_bars": "auto",
                "muted": False,
                "chain": ch_chain,
            },
        })
        connections.append({"from": sid, "to": chid, "type": "audio"})
        connections.append({"from": chid, "to": grp_id, "type": "audio"})

    # Sum channels into Group Bus
    if ch_outputs:
        max_len = max(b.shape[-1] for b in ch_outputs)
        sr_grp = int(sources[0]["sr"])
        vf_grp = min((s["valid_frames"] for s in sources if s.get("valid_frames") is not None), default=None)
        grp_sum = np.zeros((2, max_len), dtype=np.float32)
        for b in ch_outputs:
            grp_sum[:, : b.shape[-1]] += b
    else:
        sr_grp = 48000
        vf_grp = None
        grp_sum = np.zeros((2, 48000), dtype=np.float32)

    grp_in_stats = measure_audio(grp_sum, sr_grp)
    # Optional pre_gain on grp if ultra-quiet stems couldn't quite reach -24dB
    grp_pre_db = 0.0
    if not grp_in_stats["is_silent"] and grp_in_stats["act_rms_db"] < -24.0:
        grp_pre_db = round_tenth(clamp(-19.5 - grp_in_stats["act_rms_db"], 0.0, 12.0))

    grp_eq = make_eq_mod(f"eq_{grp_id}", b1=(1, 0, 32.0, 0.0, 0.71))
    grp_after_pre = _EQ.process((grp_sum * (10.0 ** (grp_pre_db / 20.0))).astype(np.float32, copy=False), grp_eq["params"], sample_rate=sr_grp)
    grp_pre_stats = measure_audio(grp_after_pre, sr_grp)

    grp_thr = round_tenth(clamp(grp_pre_stats["p99_db"] - 4.5, -52.0, -6.0)) if not grp_pre_stats["is_silent"] else -18.0
    grp_is_spiky = (grp_pre_stats["crest_db"] > 26.0) or ((grp_pre_stats["pk_db"] - grp_pre_stats["p99_db"]) > 12.0)
    grp_ratio = 2.5 if grp_is_spiky else 2.0
    grp_attack = 6.0 if grp_is_spiky else 20.0
    grp_release = 90.0 if grp_is_spiky else 145.0
    grp_knee = 4.5 if grp_is_spiky else 5.0
    grp_comp_0 = make_comp_mod(
        f"comp_{grp_id}", threshold_db=grp_thr, ratio=grp_ratio,
        attack_ms=grp_attack, release_ms=grp_release, knee_db=grp_knee, makeup_db=0.0, mix=100.0,
    )
    grp_after_comp0 = _COMP.process(grp_after_pre, grp_comp_0["params"], sample_rate=sr_grp)
    grp_c0_stats = measure_audio(grp_after_comp0, sr_grp)

    grp_target_rms = -18.0 if grp_c0_stats["crest_db"] > 28.0 else -16.8
    grp_mk = round_tenth(clamp(grp_target_rms - grp_c0_stats["act_rms_db"], -2.0, 12.0)) if not grp_c0_stats["is_silent"] else 0.0
    grp_comp = make_comp_mod(
        f"comp_{grp_id}", threshold_db=grp_thr, ratio=grp_ratio,
        attack_ms=grp_attack, release_ms=grp_release, knee_db=grp_knee, makeup_db=grp_mk, mix=100.0,
    )
    grp_out = _COMP.process(grp_after_pre, grp_comp["params"], sample_rate=sr_grp)
    grp_out_stats = measure_audio(grp_out, sr_grp)

    # Shave sub-millisecond needle spikes (> 0dBFS) transparently via Soft Clipper when present
    # so master lookahead Limiter doesn't pump surrounding ambience downward by -10..-15 dB.
    grp_chain: list[dict[str, Any]] = [
        make_gain_mod(f"pre_gain_{grp_id}", "Pre-Gain", grp_pre_db, fixed=True),
        grp_eq,
        grp_comp,
    ]
    if not grp_out_stats["is_silent"] and grp_out_stats["pk_db"] > 2.0 and (grp_out_stats["pk_db"] - grp_out_stats["p99_db"]) > 8.0:
        clip_mod = make_clipper_mod(f"clip_{grp_id}", mode=1, drive_db=0.0, ceiling_db=0.0, softness=0.22, output_db=0.0)
        grp_chain.append(clip_mod)
        grp_out = _CLIP.process(grp_out, clip_mod["params"], sample_rate=sr_grp)
        grp_out_stats = measure_audio(grp_out, sr_grp)

    grp_chain.append(make_gain_mod(f"post_gain_{grp_id}", "Post-Gain", 0.0, fixed=True))

    nodes.append({
        "id": grp_id,
        "type": "track",
        "properties": {
            "node_name": f"{mt_name} Group",
            "total_bars": "auto",
            "chain": grp_chain,
        },
    })
    connections.append({"from": grp_id, "to": "master", "type": "audio"})

    # Master Lookahead Safety Limiter (ceiling -1.0 dBFS)
    if not grp_out_stats["is_silent"]:
        cr = grp_out_stats["crest_db"]
        target_master_rms = -15.5 if cr <= 20.0 else (-16.8 if cr <= 26.0 else -18.0)
        desired_lim_drive = target_master_rms - grp_out_stats["act_rms_db"]
        # Cap limiter drive so p99 doesn't slam > +4.5 dB over ceiling (-1.0)
        max_lim_drive = 3.5 - grp_out_stats["p99_db"]
        lim_in_db = round_tenth(clamp(min(desired_lim_drive, max_lim_drive), 0.0, 12.0))
        lim_rel = 45.0 if cr > 20.0 else 80.0
    else:
        lim_in_db = 0.0
        lim_rel = 80.0

    lim_mod = make_limiter_mod(
        "lim_master", input_gain_db=lim_in_db, ceiling_db=-1.0, release_ms=lim_rel, lookahead_ms=3.0
    )
    master_sim = _LIM.process(grp_out, lim_mod["params"], sample_rate=sr_grp)
    master_stats = measure_audio(master_sim, sr_grp)

    nodes.append({
        "id": "master",
        "type": "track",
        "role": "master",
        "properties": {
            "node_name": "Master Output",
            "total_bars": "auto",
            "chain": [
                make_gain_mod("pre_gain_master", "Pre-Gain", 0.0, fixed=True),
                lim_mod,
                make_gain_mod("post_gain_master", "Post-Gain", 0.0, fixed=True),
            ],
        },
    })

    graph = {
        "format": "sin-graph",
        "version": 1,
        "settings": {
            "bpm": 120.0,
            "total_bars": "auto",
            "output": {
                "export_directory": "files/derived",
                "format": "wav",
                "normalize": False,
                "target_peak_db": -1.0,
            },
        },
        "output": "master",
        "nodes": nodes,
        "connections": connections,
    }

    return {
        "mt_id": mt_id,
        "mt_name": mt_name,
        "blend_mode": blend_mode,
        "invert_tr1": invert_tr1,
        "xcorr": (xcorr_r, xcorr_lag),
        "has_nan_tail": has_nan_tail,
        "nan_valid_sec": nan_valid_sec,
        "sources_diag": [
            {
                "id": s["row"]["id"],
                "role": s["role"],
                "raw": s["raw_stats"],
                "hp": s.get("hp_stats"),
                "gains": s.get("gain_summary"),
                "out": s.get("ch_out_stats"),
            }
            for s in sources
        ],
        "grp_out": grp_out_stats,
        "lim_in_db": lim_in_db,
        "master_sim": master_stats,
        "graph": graph,
    }


def load_vault3_inventory() -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
    conn = sqlite3.connect(f"file:{_ROOT / 'gaia.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM items WHERE vault_id = ? ORDER BY id", (VAULT_ID,))]
    by_id = {r["id"]: r for r in rows}
    by_parent: dict[int | None, list[dict[str, Any]]] = {}
    for r in rows:
        by_parent.setdefault(r["parent_id"], []).append(r)

    refs = [dict(r) for r in conn.execute(
        "SELECT * FROM item_references WHERE context_id IN (SELECT id FROM items WHERE vault_id=? AND type='project')",
        (VAULT_ID,),
    )]
    mt_to_projects: dict[int, list[dict[str, Any]]] = {}
    for ref in refs:
        if ref["relation_kind"] == "use" and ref["to_item_id"] in by_id and by_id[ref["to_item_id"]]["type"] == "zoom_h4":
            mt_to_projects.setdefault(ref["to_item_id"], []).append(by_id[ref["from_item_id"]])

    mts = [r for r in rows if r["type"] == "zoom_h4"]
    return mts, by_parent, mt_to_projects


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--pilot", action="store_true", help="Run only 6 representative multitracks")
    parser.add_argument("--verify-cpp", action="store_true", help="Render via C++ libsin_dsp and check QA")
    parser.add_argument("--mt-ids", type=int, nargs="*", default=None)
    args = parser.parse_args()

    if not args.dry_run and not args.apply:
        args.dry_run = True

    mts, by_parent, mt_to_projects = load_vault3_inventory()
    if args.mt_ids:
        target_set = set(args.mt_ids)
        mts = [m for m in mts if m["id"] in target_set]
    elif args.pilot:
        pilot_ids = {4247, 4259, 4275, 4278, 4293, 4472}
        mts = [m for m in mts if m["id"] in pilot_ids]

    print(f"Processing {len(mts)} zoom_h4 multitracks (apply={args.apply}, verify_cpp={args.verify_cpp})...")

    summary = []
    for mt in mts:
        mt_id = int(mt["id"])
        children = by_parent.get(mt_id, [])
        res = calibrate_multitrack(mt, children)
        existing_projs = mt_to_projects.get(mt_id, [])

        ms = res["master_sim"]
        flag_str = ""
        if res["has_nan_tail"]:
            flag_str += f" [NAN_TAIL@{res['nan_valid_sec']}s]"
        if res["invert_tr1"]:
            flag_str += f" [INV_TR1 r={res['xcorr'][0]}@{res['xcorr'][1]}ms]"

        print(
            f"[{mt_id}] {res['mt_name']:24s} | mode={res['blend_mode']:18s} | "
            f"sim_master(pk={ms['pk_db']:5.1f}, act={ms['act_rms_db']:5.1f}, cr={ms['crest_db']:4.1f}, corr={ms['corr']:+.2f}, L-R={ms['lr_diff_db']:+.1f}) "
            f"projs={[p['id'] for p in existing_projs]}{flag_str}",
            flush=True,
        )
        for sd in res["sources_diag"]:
            r_s = sd["raw"]
            g_s = sd["gains"]
            o_s = sd["out"]
            print(
                f"   - {sd['role']:5s} raw(act={r_s['act_rms_db']:6.1f}, pk={r_s['pk_db']:6.1f}, corr={r_s['corr']:+.2f}) "
                f"-> gains={g_s} -> out(act={o_s['act_rms_db'] if o_s else -120:6.1f}, pk={o_s['pk_db'] if o_s else -120:6.1f})",
                flush=True,
            )

        if args.verify_cpp:
            # Render using C++ libsin_dsp (avoiding NaN tail on 260804_052647)
            vgraph = copy.deepcopy(res["graph"])
            if res["has_nan_tail"]:
                for n in vgraph["nodes"]:
                    if n.get("type") == "sample":
                        n["properties"]["crop_end"] = 0.35
            audio_cpp, sr_cpp, qa_cpp = resolve_and_render_graph(vgraph, sample_rate=48000)
            cpp_stats = measure_audio(audio_cpp, sr_cpp)
            print(
                f"   => C++ libsin_dsp QA: pk={qa_cpp['peak_db']:.2f}dB, clip={qa_cpp['clipping_samples']}, "
                f"act_rms={cpp_stats['act_rms_db']:.2f}dB, corr={cpp_stats['corr']:+.3f}, L-R={cpp_stats['lr_diff_db']:+.2f}dB",
                flush=True,
            )
            res["cpp_qa"] = {"peak_db": qa_cpp["peak_db"], "clip": qa_cpp["clipping_samples"], **cpp_stats}

        if args.apply:
            target_proj_ids = [int(p["id"]) for p in existing_projs]
            if not target_proj_ids:
                proj_name = f"{res['mt_name']} edits"
                created = http_json("POST", "/projects/from-items", {
                    "item_ids": [mt_id],
                    "mode": "single",
                    "name": proj_name,
                    "project_type": "project",
                    "vault_id": VAULT_ID,
                    "move_files": False,
                    "project_kind": "audio",
                    "editor_engine": "sin",
                })
                for cp in (created if isinstance(created, list) else [created]):
                    target_proj_ids.append(int(cp["id"]))
                print(f"   -> Created project(s) {target_proj_ids} ('{proj_name}')")
            else:
                for pid in target_proj_ids:
                    chk = http_json("POST", f"/projects/{pid}/checkpoints", {"label": "Pre-calibration checkpoint"})
                    print(f"   -> Created checkpoint {chk.get('checkpoint', {}).get('id')} on project {pid}")

            for pid in target_proj_ids:
                # Preserve any existing snapshots cleanly without touching them
                sess = http_json("GET", f"/editor/sessions/{pid}")
                sdata = sess.get("session_data") or {}
                existing_snaps = sdata.get("snapshots") or []
                active_snap = sdata.get("active_snapshot_id")
                save_payload = {
                    "engine": "sin",
                    "data": {
                        "graph": res["graph"],
                        "workspace": None,
                        "snapshots": existing_snaps,
                        "active_snapshot_id": active_snap,
                    },
                }
                http_json("PUT", f"/projects/{pid}/editor-session", save_payload)
                print(f"   -> Saved calibrated sin-graph to project {pid}")
            res["saved_project_ids"] = target_proj_ids

        summary.append({k: v for k, v in res.items() if k != "graph"})

    out_path = _ROOT / "scratch" / ("pilot_calibration_report.json" if args.pilot else "full_calibration_report.json")
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nReport written to {out_path}")


if __name__ == "__main__":
    main()
