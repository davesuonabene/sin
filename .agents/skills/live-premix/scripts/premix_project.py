#!/usr/bin/env python3
"""Closed-loop live multitrack Pre-Mix calibration engine (v3) for GAIA/SIN projects.

Implements the `live-premix` v3 skill rules:
  - Safety GAIA checkpoint before any edit
  - Native SIN Pre/Post Gain staging (ZERO `fader` modules):
      * Sample node (`src-*`) Pre/Post Gain stages raw stem input to `-18.0 dBFS` nominal (peak-guarded)
      * Track node (`ch-*`) Pre Gain stays clean (`0.0 dB`), FX runs in series, Post Gain fits track to mix
  - Module 1 (`eq_*`): Strictly subtractive, 1/3-octave smoothed Welch Clean-up EQ (max -4.5 dB, 0 boosts)
      * Steep 24 dB/oct cascaded Low Cut on Overheads (300-420 Hz), Toms (85-135 Hz), Snare Bottom (210-260 Hz)
      * Tight pre-fundamental HPFs on Snare Top (110-145 Hz), Guitar (125-165 Hz), Keys, Vocals
      * Wide low-mid mud search (115-480 Hz on Kick, 130-420 Hz on Bass)
  - Module 2 (`body_*`): Tight clean analog Body Restore EQ on Kick (52-72 Hz Q1.05), Bass (75-90 Hz LowShelf),
      and Snare Top (fundamental chest Q1.10) — NEVER on open bleed Tom mics
  - Exact SIN RBJ biquad simulation (`core.fx.ParamEqProcessor`) measuring combined EQ loudness impact
  - Aggressive transient-preserving channel `comp` on Kick/Snare/Bass/Vocals/Horns; smooth/bleed channels uncompressed
  - Bleed-aware level guard on sparse drum mics (Toms, Snare Bottom, quiet Overheads)
  - Constant-power stereo panning matching `engine/src/smoother.hpp`
  - Punchy Drum Bus glue (3.2 dB GR) with clean 30 Hz HPF + auto LoMid mud trim (zero muddy bus boost)
    + light Melodics/Vocals glue + safety-only Master (-1.0 dB limiter)
  - Closed-loop 7-band spectral calibration (Sub+Bass weight + LoMid mud guard) against direct `--reference`
    or learned Ribes Studio-Live target curve
  - Adaptive per-song snapshot overrides + full numeric QA telemetry (optional `--inspect-song` detail)
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

import numpy as np
import soundfile as sf
from scipy import ndimage, signal

_SKILLS_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SKILLS_ROOT / "live-session-cropper" / "scripts"))
import crop_session  # noqa: E402

from core.fx import LimiterProcessor, ParamEqProcessor  # noqa: E402
from ermes.py import compiler  # noqa: E402
from ermes.py.snapshot import apply_snapshot, validate_snapshot  # noqa: E402
from gaia import database, models, project_service  # noqa: E402
from gaia.editor import checkpoints, session_service  # noqa: E402

# ---------------------------------------------------------------------------
# Constants, 7-Band Spectral Targets & Engineering Guardrails
# ---------------------------------------------------------------------------

TARGET_SAMPLE_IN_RMS_DB = -18.0
TARGET_POST_EQ_PEAK_CEIL_DB = -6.0
TARGET_DRUM_POST_EQ_PEAK_CEIL_DB = -4.0  # allow high-crest live drums hotter into fast transient-preserving comp
TARGET_MASTER_PEAK_DB = -6.0
GAIN_MIN_DB = -36.0
GAIN_MAX_DB = 12.0
MAX_SUBTRACTIVE_CUT_DB = -4.5
MAX_BODY_BOOST_DB = 6.0

SPECTRAL_BANDS = [
    ("Sub 30-60", 30.0, 60.0),
    ("Bass 60-120", 60.0, 120.0),
    ("LoMid 120-250", 120.0, 250.0),
    ("Mid 250-800", 250.0, 800.0),
    ("HiMid 800-2.5k", 800.0, 2500.0),
    ("Pres 2.5-6k", 2500.0, 6000.0),
    ("Air 6-16k", 6000.0, 16000.0),
]

# Learned Ribes Studio-Live Reference Curve (exact mean of user's 1 Oct & 8 Oct mixed exports)
DEFAULT_REF_PROFILE: dict[str, Any] = {
    "source": "inferred_ribes_studio_live (1 Oct + 8 Oct mean)",
    "crest_db": 15.3,
    "low_punch_db": 12.2,
    "bands": {
        "Sub 30-60": -9.0,
        "Bass 60-120": -3.9,
        "LoMid 120-250": -6.0,
        "Mid 250-800": -9.7,
        "HiMid 800-2.5k": -13.6,
        "Pres 2.5-6k": -19.2,
        "Air 6-16k": -24.1,
    },
}

COLORS = {
    "drums": "#ef4444",
    "melodics": "#0284c7",
    "vocals": "#a855f7",
    "master": "#4f46e5",
}

ROLE_SPECS: dict[str, dict[str, Any]] = {
    "kick": {
        "hpf_range": (30.0, 35.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": 8500.0,
        "search_zones": [(115.0, 480.0), (800.0, 3200.0)],  # catches 120-160 Hz live kick mud too!
        "peak_tame": True,
        "is_drum_punch": True,
        # Fast 0.5ms peak-controlling attack tames spiky live beater peaks while keeping dense, fat 60-80 Hz sub body
        "comp_cfg": dict(ratio=7.5, attack_ms=0.5, release_ms=65.0, knee_db=2.0, target_gr_db=7.5),
        "mix_offset_db": 4.0,
    },
    "snare": {
        "hpf_range": (110.0, 145.0, 0.71),  # tight right before snare fundamental (~170-200 Hz)
        "steep_hpf": False,
        "fund_track": (145.0, 240.0, 0.72),
        "lpf_hz": None,
        "search_zones": [(260.0, 850.0), (1400.0, 3400.0), (4000.0, 8500.0)],
        "peak_tame": True,
        "is_drum_punch": True,
        # Slow 30ms attack lets sharp stick peaks pop slightly ABOVE Kick while clamping ring/body so overall RMS sits ~1.8 dB BELOW Kick!
        "comp_cfg": dict(ratio=5.0, attack_ms=30.0, release_ms=55.0, knee_db=2.0, target_gr_db=5.5),
        "mix_offset_db": 2.2,
    },
    "snare_bottom": {
        "hpf_range": (210.0, 260.0, 0.71),  # steep 24 dB/oct above fundamental — zero kick/low-tom mud!
        "steep_hpf": True,
        "lpf_hz": None,
        "search_zones": [(320.0, 950.0), (3000.0, 7500.0)],
        "peak_tame": True,
        "is_drum_punch": True,
        "bleed_mic": True,
        "comp_cfg": dict(ratio=3.5, attack_ms=12.0, release_ms=75.0, knee_db=3.5, target_gr_db=3.2),
        "mix_offset_db": -5.5,
    },
    "tom": {
        "hpf_range": (105.0, 135.0, 0.71),  # steep 24 dB/oct before rack tom fundamental
        "steep_hpf": True,
        "lpf_hz": 6500.0,
        "search_zones": [(220.0, 650.0)],
        "peak_tame": False,
        "bleed_mic": True,
        "mix_offset_db": -6.0,
    },
    "tom_low": {
        "hpf_range": (85.0, 108.0, 0.71),  # steep 24 dB/oct before floor tom fundamental
        "steep_hpf": True,
        "lpf_hz": 6500.0,
        "search_zones": [(200.0, 600.0)],
        "peak_tame": False,
        "bleed_mic": True,
        "mix_offset_db": -6.0,
    },
    "hihat": {
        "hpf_range": (340.0, 440.0, 0.71),  # steep 24 dB/oct — clean cymbals/hats only
        "steep_hpf": True,
        "lpf_hz": None,
        "search_zones": [(600.0, 2000.0), (5000.0, 11000.0)],
        "peak_tame": False,
        "bleed_mic": True,
        "mix_offset_db": -6.5,
    },
    "overhead": {
        "hpf_range": (300.0, 420.0, 0.71),  # steep 24 dB/oct kills live PA/room boom (<300-420 Hz)
        "steep_hpf": True,
        "lpf_hz": None,
        "search_zones": [(380.0, 1200.0), (3500.0, 9500.0)],
        "peak_tame": False,
        "bleed_mic": True,
        "mix_offset_db": -4.5,
    },
    "overhead_mono": {
        "hpf_range": (320.0, 420.0, 0.71),
        "steep_hpf": True,
        "lpf_hz": None,
        "search_zones": [(380.0, 1200.0), (3500.0, 9500.0)],
        "peak_tame": False,
        "bleed_mic": True,
        "mix_offset_db": -5.5,
    },
    "perc": {
        "hpf_range": (140.0, 200.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": None,
        "search_zones": [(260.0, 850.0), (2000.0, 6000.0)],
        "peak_tame": False,
        "mix_offset_db": -3.5,
    },
    "bass": {
        "hpf_range": (30.0, 35.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": 5500.0,
        "search_zones": [(130.0, 420.0), (700.0, 2500.0)],
        "peak_tame": True,
        "comp_cfg": dict(ratio=4.2, attack_ms=14.0, release_ms=95.0, knee_db=3.5, target_gr_db=4.2),
        "mix_offset_db": 3.8,
    },
    "guitar": {
        "hpf_range": (125.0, 165.0, 0.71),  # clears stage bass/kick bleed from live amp mic
        "steep_hpf": False,
        "lpf_hz": 9500.0,
        "search_zones": [(170.0, 520.0), (1800.0, 5500.0)],
        "peak_tame": False,
        "mix_offset_db": 3.2,  # present, musical melodics right in the core of the mix!
    },
    "keys": {
        "hpf_range": (95.0, 135.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": None,
        "search_zones": [(170.0, 520.0), (1200.0, 3400.0), (3500.0, 8000.0)],
        "peak_tame": False,
        "mix_offset_db": 3.2,  # present, warm melodics matching Guitar!
    },
    "horn": {
        "hpf_range": (130.0, 180.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": None,
        "search_zones": [(300.0, 900.0), (1800.0, 5500.0)],
        "peak_tame": True,
        "comp_cfg": dict(ratio=3.2, attack_ms=12.0, release_ms=100.0, knee_db=4.0, target_gr_db=3.2),
        "mix_offset_db": 3.0,
    },
    "vocal_main": {
        "hpf_range": (125.0, 155.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": None,
        "search_zones": [(170.0, 480.0), (900.0, 2500.0), (2800.0, 7500.0)],
        "peak_tame": True,
        "comp_cfg": dict(ratio=3.5, attack_ms=8.0, release_ms=95.0, knee_db=5.0, target_gr_db=3.8),
        "mix_offset_db": 3.2,  # ALL active vocals share the exact same target level!
    },
    "vocal": {
        "hpf_range": (130.0, 160.0, 0.71),
        "steep_hpf": False,
        "lpf_hz": None,
        "search_zones": [(170.0, 480.0), (900.0, 2500.0), (2800.0, 7500.0)],
        "peak_tame": True,
        "comp_cfg": dict(ratio=3.5, attack_ms=8.0, release_ms=95.0, knee_db=5.0, target_gr_db=3.8),
        "mix_offset_db": 3.2,  # ALL active vocals share the exact same target level!
    },
}

GROUP_BUS_SPECS = {
    "drums": {
        "label": "Drums",
        "hpf_hz": 30.0,
        "hpf_q": 0.71,
        # Punchy SSL-style drum bus glue: 20 ms attack lets kick/snare snap punch through cleanly
        "comp": dict(ratio=3.5, attack_ms=20.0, release_ms=75.0, knee_db=3.0, target_gr_db=3.2),
    },
    "melodics": {
        "label": "Melodics",
        "hpf_hz": 32.0,
        "hpf_q": 0.71,
        "comp": dict(ratio=2.0, attack_ms=25.0, release_ms=135.0, knee_db=4.0, target_gr_db=1.6),
    },
    "vocals": {
        "label": "Vocals",
        "hpf_hz": 100.0,
        "hpf_q": 0.71,
        "comp": dict(ratio=2.2, attack_ms=12.0, release_ms=110.0, knee_db=4.5, target_gr_db=1.8),
    },
}

_EQ_PROC = ParamEqProcessor()
_LIM_PROC = LimiterProcessor()


# ---------------------------------------------------------------------------
# Numeric, Spectral & DSP Helpers
# ---------------------------------------------------------------------------

def db_to_lin(db: float) -> float:
    return 0.0 if db <= -120.0 else round(float(10.0 ** (db / 20.0)), 6)


def lin_to_db(val: float) -> float:
    return -120.0 if val <= 1e-6 else float(20.0 * math.log10(val))


def round_half_db(db: float) -> float:
    return round(float(db) * 2.0) / 2.0


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def pan_gains(pan: float) -> tuple[float, float]:
    """Exact match to `sin_dsp::pan_gains` in `engine/src/smoother.hpp`."""
    p = clamp(pan, -1.0, 1.0)
    if abs(p) < 1e-6:
        return (1.0, 1.0)
    angle = (p * 0.5 + 0.5) * (math.pi * 0.5)
    s2 = math.sqrt(2.0)
    return (min(1.0, math.cos(angle) * s2), min(1.0, math.sin(angle) * s2))


def to_stereo_planar(x: np.ndarray) -> np.ndarray:
    arr = np.asarray(x, dtype=np.float32)
    if arr.ndim == 1:
        return np.vstack([arr, arr])
    if arr.shape[0] == 1:
        return np.vstack([arr[0], arr[0]])
    return arr[:2]


def measure_7band_spectrum(audio_planar: np.ndarray, sr: int = 48000) -> dict[str, Any]:
    """Compute 7-band relative power (dB vs total 30Hz-16kHz power) and low-end punch."""
    arr = np.asarray(audio_planar, dtype=np.float32)
    mono = np.mean(arr, axis=0) if arr.ndim > 1 else arr
    if mono.size < 4096:
        mono = np.pad(mono, (0, 4096 - mono.size))
    nperseg = min(8192, len(mono))
    freqs, psd = signal.welch(mono, fs=sr, nperseg=nperseg, noverlap=nperseg // 2, window="hann")
    df = freqs[1] - freqs[0]
    tot_pow = float(np.sum(psd[(freqs >= 30.0) & (freqs <= 16000.0)]) * df)
    bands: dict[str, float] = {}
    for name, lo, hi in SPECTRAL_BANDS:
        m = (freqs >= lo) & (freqs < hi)
        bp = float(np.sum(psd[m]) * df)
        bands[name] = round(10.0 * math.log10(max(bp, 1e-14) / max(tot_pow, 1e-14)), 2)

    # Low-end punch: p95 - p50 on 50ms 30-120 Hz bandpass RMS
    sos_low = signal.butter(4, [30.0, 120.0], btype="bandpass", fs=sr, output="sos")
    low_sig = signal.sosfilt(sos_low, mono)
    blk = max(32, int(sr * 0.05))
    nb = len(low_sig) // blk
    if nb >= 10:
        brms = np.sqrt(np.mean(low_sig[: nb * blk].reshape(nb, blk) ** 2, axis=1))
        b_db = 20.0 * np.log10(np.maximum(brms, 1e-7))
        low_punch = round(float(np.percentile(b_db, 95) - np.percentile(b_db, 50)), 2)
    else:
        low_punch = 0.0

    # Combined Sub+Bass (30-120 Hz) relative level
    sb_pow = float(np.sum(psd[(freqs >= 30.0) & (freqs < 120.0)]) * df)
    sub_bass_rel = round(10.0 * math.log10(max(sb_pow, 1e-14) / max(tot_pow, 1e-14)), 2)
    return {"bands": bands, "sub_bass_rel": sub_bass_rel, "low_punch_db": low_punch}


def load_reference_profile(ref_specs: list[str] | None) -> dict[str, Any]:
    """Load one or more reference audio files/globs and compute their mean 7-band spectral target."""
    if not ref_specs:
        # Compute sub_bass_rel for default profile cleanly
        b = DEFAULT_REF_PROFILE["bands"]
        sb = round(10.0 * math.log10(10.0 ** (b["Sub 30-60"] / 10.0) + 10.0 ** (b["Bass 60-120"] / 10.0)), 2)
        return {**DEFAULT_REF_PROFILE, "sub_bass_rel": sb, "is_direct_ref": False}

    paths: list[pathlib.Path] = []
    for sp in ref_specs:
        matches = sorted(glob.glob(sp))
        if matches:
            paths.extend(pathlib.Path(m) for m in matches if pathlib.Path(m).is_file())
        else:
            p = pathlib.Path(sp)
            if p.is_dir():
                paths.extend(sorted(x for x in p.iterdir() if x.suffix.lower() in (".wav", ".mp3", ".flac", ".aif", ".aiff")))
            elif p.is_file():
                paths.append(p)
    if not paths:
        raise ValueError(f"No reference audio files matched: {ref_specs}")

    profiles = []
    for p in paths:
        try:
            x, sr = sf.read(str(p), dtype="float32", always_2d=True)
        except Exception:
            with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(p), "-ar", "48000", tmp.name], check=True)
                x, sr = sf.read(tmp.name, dtype="float32", always_2d=True)
        s0 = min(x.shape[0] // 4, sr * 10)
        s1 = max(s0 + sr * 10, x.shape[0] - sr * 10)
        mono = np.mean(x[s0:s1], axis=1)
        prof = measure_7band_spectrum(mono, sr)
        profiles.append(prof)

    mean_bands = {
        name: round(float(np.mean([pr["bands"][name] for pr in profiles])), 2)
        for name, _, _ in SPECTRAL_BANDS
    }
    mean_sb = round(float(np.mean([pr["sub_bass_rel"] for pr in profiles])), 2)
    mean_lp = round(float(np.mean([pr["low_punch_db"] for pr in profiles])), 2)
    return {
        "source": f"direct_ref ({len(paths)} files: {paths[0].name}..{paths[-1].name})",
        "bands": mean_bands,
        "sub_bass_rel": mean_sb,
        "low_punch_db": mean_lp,
        "is_direct_ref": True,
    }


def measure_k_weighted_rms_db(planar: np.ndarray, sr: int = 48000) -> float:
    arr = to_stereo_planar(planar)
    w0 = 2.0 * math.pi * (38.0 / sr)
    cos_w = math.cos(w0)
    alpha = math.sin(w0) / math.sqrt(2.0)
    b_hp = [(1.0 + cos_w) * 0.5 / (1.0 + alpha), -(1.0 + cos_w) / (1.0 + alpha), (1.0 + cos_w) * 0.5 / (1.0 + alpha)]
    a_hp = [1.0, -2.0 * cos_w / (1.0 + alpha), (1.0 - alpha) / (1.0 + alpha)]
    y = signal.lfilter(b_hp, a_hp, arr, axis=-1)
    blk = max(64, int(round(sr * 0.4)))
    n_blk = y.shape[-1] // blk
    if n_blk < 2:
        p = float(np.mean(y[0] ** 2) + np.mean(y[1] ** 2))
        return -120.0 if p <= 1e-12 else (-0.691 + 10.0 * math.log10(p))
    tr = y[:, : n_blk * blk].reshape(2, n_blk, blk)
    z = np.mean(tr[0] ** 2, axis=1) + np.mean(tr[1] ** 2, axis=1)
    l_blk = -0.691 + 10.0 * np.log10(np.maximum(z, 1e-12))
    abs_pass = z[l_blk > -70.0]
    if abs_pass.size == 0:
        return -120.0
    rel_thr = (-0.691 + 10.0 * math.log10(float(np.mean(abs_pass)))) - 10.0
    rel_pass = z[l_blk > max(-70.0, rel_thr)]
    if rel_pass.size == 0:
        rel_pass = abs_pass
    return float(-0.691 + 10.0 * math.log10(float(np.mean(rel_pass))))


def measure_active_levels(x: np.ndarray, sr: int = 48000, block_ms: float = 100.0) -> dict[str, float]:
    arr = np.asarray(x, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[np.newaxis, :]
    n = arr.shape[-1]
    if n == 0:
        return {"active_rms_db": -120.0, "rms_db": -120.0, "peak_db": -120.0, "peak_p99_db": -120.0, "crest_db": 0.0, "lufs_active": -120.0}

    peak_lin = float(np.max(np.abs(arr)))
    peak_db = lin_to_db(peak_lin)
    broad_rms_db = lin_to_db(float(np.sqrt(np.mean(arr * arr))))

    p10_blk = max(32, int(round(sr * 0.010)))
    n_p10 = n // p10_blk
    if n_p10 >= 10:
        p10_peaks = np.max(np.abs(arr[:, : n_p10 * p10_blk].reshape(arr.shape[0], n_p10, p10_blk)), axis=(0, 2))
        p10_db = 20.0 * np.log10(np.maximum(p10_peaks, 1e-6))
        act_p10 = p10_db[p10_db > max(-60.0, float(np.percentile(p10_db, 95)) - 24.0)]
        peak_p99_db = float(np.percentile(act_p10, 99.0)) if act_p10.size >= 5 else peak_db
    else:
        peak_p99_db = peak_db

    blk = max(64, int(round(sr * (block_ms * 0.001))))
    n_blk = n // blk
    if n_blk >= 4:
        trimmed = arr[:, : n_blk * blk].reshape(arr.shape[0], n_blk, blk)
        blk_rms = np.sqrt(np.mean(trimmed * trimmed, axis=(0, 2)))
        blk_db = 20.0 * np.log10(np.maximum(blk_rms, 1e-6))
        p95 = float(np.percentile(blk_db, 95))
        gate = max(-60.0, p95 - 18.0)
        act = blk_rms[blk_db >= gate]
        active_rms_db = lin_to_db(float(np.sqrt(np.mean(act * act)))) if act.size >= 2 else broad_rms_db
    else:
        active_rms_db = broad_rms_db

    lufs_proxy = measure_k_weighted_rms_db(arr, sr)
    return {
        "active_rms_db": round(active_rms_db, 2),
        "rms_db": round(broad_rms_db, 2),
        "peak_db": round(peak_db, 2),
        "peak_p99_db": round(peak_p99_db, 2),
        "crest_db": round(peak_db - active_rms_db, 2),
        "lufs_active": round(lufs_proxy, 2),
    }


def fast_comp_envelope_gr(
    buf_planar: np.ndarray,
    sr: int,
    threshold_db: float,
    ratio: float,
    attack_ms: float,
    release_ms: float,
    knee_db: float,
) -> tuple[np.ndarray, float, float]:
    blk_sec = 0.00025 if attack_ms < 2.0 else 0.001
    blk = max(1, int(round(sr * blk_sec)))
    n_blk = buf_planar.shape[-1] // blk
    if n_blk == 0:
        return (np.ones(1, dtype=np.float32), 0.0, 0.0)
    tr = buf_planar[:, : n_blk * blk].reshape(buf_planar.shape[0], n_blk, blk)
    det_lin = np.max(np.abs(tr), axis=(0, 2))
    det_db = np.where(det_lin > 1e-6, 20.0 * np.log10(np.maximum(1e-6, det_lin)), -120.0)

    sr_blk = sr / float(blk)
    att_c = math.exp(-1.0 / max(1.0, (attack_ms * 0.001) * sr_blk))
    rel_c = math.exp(-1.0 / max(1.0, (release_ms * 0.001) * sr_blk))
    slope = 1.0 - (1.0 / max(1.0, ratio))
    half_knee = 0.5 * max(0.0, knee_db)

    env = np.empty(n_blk, dtype=np.float32)
    e = -120.0
    for i in range(n_blk):
        d = float(det_db[i])
        e = att_c * e + (1.0 - att_c) * d if d > e else rel_c * e + (1.0 - rel_c) * d
        env[i] = e

    over = env - threshold_db
    if knee_db > 1e-4:
        gr_neg = np.where(
            over <= -half_knee,
            0.0,
            np.where(
                over >= half_knee,
                -slope * over,
                -slope * ((over + half_knee) ** 2) / (2.0 * knee_db),
            ),
        )
    else:
        gr_neg = np.where(over > 0.0, -slope * over, 0.0)

    gr_pos = -gr_neg
    act_mask = det_db > max(-55.0, float(np.percentile(det_db, 95)) - 22.0)
    act_gr = gr_pos[act_mask] if np.any(act_mask) else gr_pos
    p995_gr = max(0.0, float(np.percentile(act_gr, 99.5))) if act_gr.size else 0.0
    max_gr = max(0.0, float(np.max(act_gr))) if act_gr.size else 0.0
    gain_lin = (10.0 ** (gr_neg / 20.0)).astype(np.float32)
    return gain_lin, p995_gr, max_gr


def apply_fast_comp(buf_planar: np.ndarray, sr: int, params: dict[str, Any]) -> tuple[np.ndarray, float, float]:
    attack_ms = float(params["attack_ms"])
    blk_sec = 0.00025 if attack_ms < 2.0 else 0.001
    blk = max(1, int(round(sr * blk_sec)))
    gain_blk, p995_gr, max_gr = fast_comp_envelope_gr(
        buf_planar, sr, float(params["threshold_db"]), float(params["ratio"]),
        attack_ms, float(params["release_ms"]), float(params["knee_db"]),
    )
    makeup_lin = db_to_lin(float(params.get("makeup_db", 0.0)))
    mix = clamp(float(params.get("mix", 100.0)) * 0.01, 0.0, 1.0)
    eff_blk = (1.0 - mix) + mix * (gain_blk * makeup_lin)
    n = buf_planar.shape[-1]
    x_blk = np.arange(len(eff_blk), dtype=np.float32) * blk
    x_samp = np.arange(n, dtype=np.float32)
    eff_samp = np.interp(x_samp, x_blk, eff_blk).astype(np.float32)
    out = (buf_planar * eff_samp[np.newaxis, :]).astype(np.float32, copy=False)
    return out, round(p995_gr, 2), round(max_gr, 2)


def solve_comp_closed_loop(
    buf_planar: np.ndarray,
    sr: int,
    cfg: dict[str, float],
    *,
    punch_makeup_bias: float = 0.0,
) -> tuple[dict[str, Any], np.ndarray, dict[str, float]]:
    """Binary-search `threshold_db` for exact target GR at p99.5, then solve clean makeup gain."""
    pre_lvl = measure_active_levels(buf_planar, sr)
    target_gr = float(cfg["target_gr_db"])
    lo, hi = -44.0, -2.0
    best_thr = -18.0
    for _ in range(14):
        mid = 0.5 * (lo + hi)
        _, p995_gr, _ = fast_comp_envelope_gr(
            buf_planar, sr, mid, cfg["ratio"], cfg["attack_ms"], cfg["release_ms"], cfg["knee_db"],
        )
        best_thr = mid
        if p995_gr < target_gr:
            hi = mid
        else:
            lo = mid

    thr = round_half_db(clamp(best_thr, -42.0, -3.0))
    params_0 = {
        "threshold_db": thr,
        "ratio": float(cfg["ratio"]),
        "attack_ms": float(cfg["attack_ms"]),
        "release_ms": float(cfg["release_ms"]),
        "knee_db": float(cfg["knee_db"]),
        "makeup_db": 0.0,
        "mix": 100.0,
    }
    out_0, p995_gr, max_gr = apply_fast_comp(buf_planar, sr, params_0)
    post_0 = measure_active_levels(out_0, sr)
    raw_makeup = (pre_lvl["active_rms_db"] - post_0["active_rms_db"]) + punch_makeup_bias
    peak_cap = (-2.0) - post_0["peak_db"]
    makeup = round_half_db(clamp(min(raw_makeup, max(0.0, peak_cap)), 0.0, 5.5))
    params = {**params_0, "makeup_db": makeup}
    out, p995_gr, max_gr = apply_fast_comp(buf_planar, sr, params)
    post = measure_active_levels(out, sr)
    return params, out, {
        "threshold_db": thr,
        "makeup_db": makeup,
        "gr_p995_db": p995_gr,
        "gr_max_db": max_gr,
        "pre_rms_db": pre_lvl["active_rms_db"],
        "post_rms_db": post["active_rms_db"],
        "post_peak_db": post["peak_db"],
    }


def measure_limiter_gr(buf_planar: np.ndarray, sr: int, ceiling_db: float = -1.0) -> tuple[float, float]:
    peak_in = lin_to_db(float(np.max(np.abs(buf_planar))))
    if peak_in <= ceiling_db + 0.01:
        return (0.0, round(peak_in, 2))
    out = _LIM_PROC.process(
        buf_planar,
        {"ceiling_db": ceiling_db, "input_gain_db": 0.0, "lookahead_ms": 2.0, "release_ms": 80.0},
        sample_rate=sr,
    )
    peak_out = lin_to_db(float(np.max(np.abs(out))))
    return (round(max(0.0, peak_in - peak_out), 2), round(peak_out, 2))


# ---------------------------------------------------------------------------
# Role Identification & Basic Stereo Panning
# ---------------------------------------------------------------------------

def infer_role(label: str, group: str) -> str:
    low = label.lower()
    if group == "drums":
        if "kick" in low:
            return "kick"
        if "snare" in low and ("bottom" in low or "btm" in low):
            return "snare_bottom"
        if "snare" in low:
            return "snare"
        if "hi-hat" in low or "hihat" in low:
            return "hihat"
        if "tom" in low:
            if any(k in low for k in ("floor", "low", "tom 2", "tom2", "tom 3", "tom3")):
                return "tom_low"
            return "tom"
        if "overhead" in low:
            return "overhead" if re.search(r"\b[lr]\b", low) else "overhead_mono"
        return "perc"
    if group == "vocals":
        return "vocal_main" if ("main" in low or "lead" in low) else "vocal"
    if "bass" in low:
        return "bass"
    if any(k in low for k in ("guitar", "gtr", "cht")):
        return "guitar"
    if any(k in low for k in ("key", "piano", "synth", "seq", "mpc", "sampler", "line")):
        return "keys"
    if any(k in low for k in ("trumpet", "sax", "horn", "flute", "violin", "cello")):
        return "horn"
    return "guitar"


def assign_session_panning(stems: list[dict[str, Any]]) -> None:
    live_guitars = [s for s in stems if not s["is_dead"] and s["role"] == "guitar" and s["channels"] == 1]
    live_toms = [s for s in stems if not s["is_dead"] and s["role"] in ("tom", "tom_low")]
    live_mono_keys = [s for s in stems if not s["is_dead"] and s["role"] == "keys" and s["channels"] == 1]
    live_sec_vocs = [s for s in stems if not s["is_dead"] and s["role"] == "vocal"]

    for s in stems:
        s["pan"] = 0.0
        if s["is_dead"] or s["channels"] >= 2:
            continue
        low = s["label"].lower()
        role = s["role"]
        if role == "overhead":
            if re.search(r"\bl\b", low):
                s["pan"] = -0.62
            elif re.search(r"\br\b", low):
                s["pan"] = 0.62
        elif role == "hihat":
            s["pan"] = -0.32
        elif role == "horn":
            s["pan"] = 0.20

    if len(live_guitars) == 1 and live_mono_keys:
        live_guitars[0]["pan"] = 0.22
        for idx, k in enumerate(live_mono_keys):
            k["pan"] = -0.22 if idx == 0 else (0.25 if idx == 1 else 0.0)
    elif len(live_guitars) >= 2:
        for g, p in zip(live_guitars, np.linspace(-0.35, 0.35, len(live_guitars))):
            g["pan"] = round(float(p), 2)

    if len(live_toms) >= 2:
        for t, p in zip(live_toms, np.linspace(-0.30, 0.30, len(live_toms))):
            t["pan"] = round(float(p), 2)

    if len(live_sec_vocs) >= 2:
        for v, p in zip(live_sec_vocs, np.linspace(-0.18, 0.18, len(live_sec_vocs))):
            v["pan"] = round(float(p), 2)


# ---------------------------------------------------------------------------
# Module 1: Strictly Subtractive Clean-up EQ + Module 2: Clean Body Restore EQ
# ---------------------------------------------------------------------------

def design_subtractive_cleanup_eq(x_planar: np.ndarray, sr: int, role: str) -> tuple[dict[str, Any], list[str]]:
    """Module 1 (`eq_*`): 1/3-octave smoothed Welch PSD strictly subtractive cleanup (max -4.5 dB, 0 boosts).

    Uses true 24 dB/oct cascaded Low Cut (`b1` + `b2`) on bleed-heavy drum roles (`overhead`, `tom`, `tom_low`,
    `snare_bottom`, `hihat`) and pre-fundamental tracking on `snare` so low-end mud never pollutes the drum bus.
    """
    spec = ROLE_SPECS.get(role, ROLE_SPECS["guitar"])
    mono = np.mean(x_planar, axis=0) if x_planar.ndim > 1 else x_planar
    if mono.size < 4096:
        mono = np.pad(mono, (0, 4096 - mono.size))

    nperseg = min(8192, len(mono))
    freqs, psd = signal.welch(mono, fs=sr, nperseg=nperseg, noverlap=nperseg // 2, window="hann")
    psd_db = 10.0 * np.log10(np.maximum(psd, 1e-14))

    n_oct = math.log2(18000.0 / 25.0)
    n_grid = int(round(n_oct * 24))
    log_f = np.geomspace(25.0, 18000.0, n_grid)
    log_p = np.interp(log_f, freqs, psd_db)

    smooth_third_oct = ndimage.uniform_filter1d(log_p, size=9, mode="nearest")
    trend = ndimage.uniform_filter1d(smooth_third_oct, size=49, mode="nearest")
    excess = smooth_third_oct - trend
    narrow_excess = ndimage.uniform_filter1d(log_p, size=3, mode="nearest") - smooth_third_oct

    hpf_lo, hpf_hi, hpf_q = spec["hpf_range"]
    steep_hpf = bool(spec.get("steep_hpf", False))

    if spec.get("fund_track") is not None:
        ft_lo, ft_hi, ft_ratio = spec["fund_track"]
        fm = (freqs >= ft_lo) & (freqs <= ft_hi)
        if np.any(fm):
            fund_hz = float(freqs[fm][int(np.argmax(psd[fm]))])
            hpf_hz = round(clamp(fund_hz * ft_ratio, hpf_lo, hpf_hi), 0)
        else:
            hpf_hz = round(0.5 * (hpf_lo + hpf_hi), 0)
    else:
        sub_mask = (freqs >= 20.0) & (freqs < hpf_hi)
        body_mask = (freqs >= hpf_hi) & (freqs <= min(6000.0, hpf_hi * 4.5))
        sub_db = float(np.mean(psd_db[sub_mask])) if np.any(sub_mask) else -120.0
        body_db = float(np.mean(psd_db[body_mask])) if np.any(body_mask) else -60.0
        rumble_ratio = clamp((sub_db - (body_db - 12.0)) / 10.0, 0.0, 1.0)
        hpf_hz = round(hpf_lo + rumble_ratio * (hpf_hi - hpf_lo), 0)

    params: dict[str, Any] = {
        "b1_enabled": 1, "b1_type": 0, "b1_freq": float(hpf_hz), "b1_gain": 0.0, "b1_q": float(hpf_q),
        "b2_enabled": 0, "b2_type": 2, "b2_freq": 350.0, "b2_gain": 0.0, "b2_q": 2.0,
        "b3_enabled": 0, "b3_type": 2, "b3_freq": 2500.0, "b3_gain": 0.0, "b3_q": 2.5,
        "b4_enabled": 0, "b4_type": 2, "b4_freq": 6000.0, "b4_gain": 0.0, "b4_q": 2.5,
    }
    if steep_hpf:
        # True 24 dB/oct Linkwitz-Riley-style cascaded Low Cut using b1 + b2
        params.update({
            "b2_enabled": 1, "b2_type": 0, "b2_freq": float(hpf_hz), "b2_gain": 0.0, "b2_q": float(hpf_q),
        })
        notes = [f"HPF24 {int(hpf_hz)}Hz"]
    else:
        notes = [f"HPF {int(hpf_hz)}Hz"]

    used_log_freqs: list[float] = []

    def _find_peak_cut(lo_hz: float, hi_hz: float) -> tuple[float, float, float] | None:
        eff_lo = max(lo_hz, hpf_hz * 1.15)
        if eff_lo >= hi_hz:
            return None
        mask = (log_f >= eff_lo) & (log_f <= hi_hz)
        idxs = np.where(mask)[0]
        if idxs.size < 3:
            return None
        best_i = None
        best_val = 0.0
        is_narrow_ring = False
        for k in range(1, len(idxs) - 1):
            gi = int(idxs[k])
            nv = float(narrow_excess[gi])
            if nv >= 7.5 and nv > best_val and narrow_excess[gi] >= narrow_excess[gi - 1] and narrow_excess[gi] >= narrow_excess[gi + 1]:
                lf = math.log2(float(log_f[gi]))
                if not any(abs(lf - prev) < 0.5 for prev in used_log_freqs):
                    best_val = nv
                    best_i = gi
                    is_narrow_ring = True

        if best_i is None:
            best_val = 2.0
            for k in range(1, len(idxs) - 1):
                gi = int(idxs[k])
                val = float(excess[gi])
                if val < best_val:
                    continue
                if excess[gi] >= excess[gi - 1] and excess[gi] >= excess[gi + 1]:
                    lf = math.log2(float(log_f[gi]))
                    if any(abs(lf - prev) < 0.55 for prev in used_log_freqs):
                        continue
                    best_val = val
                    best_i = gi
        if best_i is None:
            return None

        f_pk = float(log_f[best_i])
        used_log_freqs.append(math.log2(f_pk))
        if is_narrow_ring:
            q_est = 4.2
            cut_db = -round_half_db(clamp((best_val - 4.0) * 0.55, 1.5, abs(MAX_SUBTRACTIVE_CUT_DB)))
        else:
            half_lvl = best_val * 0.5
            left = best_i
            while left > 0 and excess[left] > half_lvl and (best_i - left) < 28:
                left -= 1
            right = best_i
            while right < n_grid - 1 and excess[right] > half_lvl and (right - best_i) < 28:
                right += 1
            bw_oct = max(0.35, (right - left) / 24.0)
            q_est = clamp(1.41 / bw_oct, 1.2, 3.0)
            cut_db = -round_half_db(clamp((best_val - 0.8) * 0.65, 1.0, abs(MAX_SUBTRACTIVE_CUT_DB)))
        return (round(f_pk, 0), cut_db, round(q_est, 2))

    zones = list(spec.get("search_zones") or [])
    lpf_hz = spec.get("lpf_hz")
    if steep_hpf:
        bell_slots = ["b3"] if lpf_hz is not None else ["b3", "b4"]
    else:
        bell_slots = ["b2", "b3"] if lpf_hz is not None else ["b2", "b3", "b4"]
    for slot, (zlo, zhi) in zip(bell_slots, zones):
        found = _find_peak_cut(zlo, zhi)
        if found is not None:
            f_pk, cut_db, q_val = found
            params[f"{slot}_enabled"] = 1
            params[f"{slot}_type"] = 2
            params[f"{slot}_freq"] = float(f_pk)
            params[f"{slot}_gain"] = float(cut_db)
            params[f"{slot}_q"] = float(q_val)
            notes.append(f"{int(f_pk)}Hz {cut_db:+.1f}dB (Q{q_val:.1f})")

    if lpf_hz is not None:
        params["b4_enabled"] = 1
        params["b4_type"] = 5
        params["b4_freq"] = float(lpf_hz)
        params["b4_gain"] = 0.0
        params["b4_q"] = 0.55
        notes.append(f"LPF {int(lpf_hz)}Hz")

    return params, notes


def design_body_restore_eq(
    x_post_clean: np.ndarray,
    sr: int,
    role: str,
    ref_profile: dict[str, Any],
    extra_low_bias_db: float = 0.0,
    extra_mud_cut_db: float = 0.0,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Module 2 (`body_*`): Tight clean analog low-end weight & chest restore on Kick, Bass, and Snare Top ONLY.

    NEVER applied to open bleed mics (Toms, Overheads, Snare Bottom). Uses tighter Q and lower shelf corners so
    deep studio weight returns without muddying 120-250 Hz.
    """
    if role not in ("kick", "bass", "snare"):
        return (None, [])

    sp = measure_7band_spectrum(x_post_clean, sr)
    b = sp["bands"]
    ref_sub = float(ref_profile["bands"]["Sub 30-60"])
    ref_bass = float(ref_profile["bands"]["Bass 60-120"])

    params: dict[str, Any] = {
        "b1_enabled": 0, "b1_type": 2, "b1_freq": 60.0, "b1_gain": 0.0, "b1_q": 1.05,
        "b2_enabled": 0, "b2_type": 2, "b2_freq": 240.0, "b2_gain": 0.0, "b2_q": 1.25,
        "b3_enabled": 0, "b3_type": 2, "b3_freq": 3600.0, "b3_gain": 0.0, "b3_q": 1.15,
        "b4_enabled": 0, "b4_type": 4, "b4_freq": 8000.0, "b4_gain": 0.0, "b4_q": 0.71,
    }
    notes: list[str] = []

    if role == "kick":
        # Find kick's true sub/punch fundamental in [56..74 Hz] (tight chest punch in both Sub & Bass, avoiding <55 Hz sub rumble)
        mono = np.mean(x_post_clean, axis=0) if x_post_clean.ndim > 1 else x_post_clean
        freqs, psd = signal.welch(mono, fs=sr, nperseg=min(8192, len(mono)))
        k_mask = (freqs >= 56.0) & (freqs <= 74.0)
        k_fund = float(freqs[k_mask][int(np.argmax(psd[k_mask]))]) if np.any(k_mask) else 62.0
        sub_deficit = max(0.0, (-4.5) - b["Sub 30-60"])
        ref_sub_bonus = clamp((ref_sub - (-10.5)) * 0.25, 0.0, 1.5)
        low_boost = round_half_db(clamp(2.5 + sub_deficit * 0.40 + ref_sub_bonus + extra_low_bias_db, 2.0, MAX_BODY_BOOST_DB))
        params.update({"b1_enabled": 1, "b1_type": 2, "b1_freq": round(k_fund, 0), "b1_gain": low_boost, "b1_q": 1.00})
        notes.append(f"SubPunch {int(k_fund)}Hz {low_boost:+.1f}dB (Q1.0)")

        # Cardboard/boxiness carve strictly in [210..360 Hz] so it NEVER double-cuts Clean-up EQ's 115-160 Hz mud notch
        if b["LoMid 120-250"] > -8.0 or extra_mud_cut_db > 0.25:
            m_mask = (freqs >= 210.0) & (freqs <= 360.0)
            box_hz = float(freqs[m_mask][int(np.argmax(psd[m_mask]))]) if np.any(m_mask) else 260.0
            base_scoop = max(0.0, (b["LoMid 120-250"] - (-8.5)) * 0.55)
            scoop = -round_half_db(clamp(base_scoop + extra_mud_cut_db * 0.75, 1.5, 3.5))
            params.update({"b2_enabled": 1, "b2_type": 2, "b2_freq": round(box_hz, 0), "b2_gain": scoop, "b2_q": 1.25})
            notes.append(f"Box {int(box_hz)}Hz {scoop:+.1f}dB")

        # Clean beater-click attack definition if Kick presence (2.5-6k) is buried (< -24 dB)
        if b["Pres 2.5-6k"] < -24.0:
            click = round_half_db(clamp((-22.0 - b["Pres 2.5-6k"]) * 0.20, 1.5, 3.0))
            params.update({"b3_enabled": 1, "b3_type": 2, "b3_freq": 3600.0, "b3_gain": click, "b3_q": 1.15})
            notes.append(f"Click 3.6k {click:+.1f}dB")

    elif role == "bass":
        # Lower-corner clean analog LowShelf (75-90 Hz) restores deep studio sub/low weight WITHOUT 120-220 Hz mud!
        thin_gap = max(0.0, b["LoMid 120-250"] - b["Bass 60-120"])
        sub_thin = max(0.0, (-7.5) - b["Sub 30-60"])
        ref_bass_bonus = clamp((ref_bass - (-4.5)) * 0.45, 0.0, 1.0)
        shelf_db = round_half_db(clamp(2.0 + thin_gap * 0.45 + sub_thin * 0.22 + ref_bass_bonus + extra_low_bias_db, 1.5, 5.5))
        shelf_hz = 75.0 if b["Bass 60-120"] > -3.0 else 88.0
        params.update({"b1_enabled": 1, "b1_type": 1, "b1_freq": shelf_hz, "b1_gain": shelf_db, "b1_q": 0.71})
        notes.append(f"LowShelf {int(shelf_hz)}Hz {shelf_db:+.1f}dB")

        # Kick-pocket / low-mid congestion relief if LoMid dominates (> -6.0 dB) or extra mud trim requested
        if b["LoMid 120-250"] > -6.0 or extra_mud_cut_db > 0.25:
            dip = -round_half_db(clamp(max(0.0, (b["LoMid 120-250"] - (-6.5)) * 0.65) + extra_mud_cut_db * 0.75, 1.5, 4.0))
            params.update({"b2_enabled": 1, "b2_type": 2, "b2_freq": 200.0, "b2_gain": dip, "b2_q": 1.35})
            notes.append(f"Pocket 200Hz {dip:+.1f}dB")

        # Subtle finger/note articulation if bass Mid is super dark (< -20 dB)
        if b["Mid 250-800"] < -20.0:
            art = round_half_db(clamp((-18.0 - b["Mid 250-800"]) * 0.22, 1.0, 2.0))
            params.update({"b3_enabled": 1, "b3_type": 2, "b3_freq": 800.0, "b3_gain": art, "b3_q": 1.20})
            notes.append(f"Def 800Hz {art:+.1f}dB")

    elif role == "snare":
        # Tight clean chest body right at snare's actual fundamental (175-210 Hz, Q1.10 avoids <140 Hz mud!)
        mono = np.mean(x_post_clean, axis=0) if x_post_clean.ndim > 1 else x_post_clean
        freqs, psd = signal.welch(mono, fs=sr, nperseg=min(8192, len(mono)))
        sm = (freqs >= 165.0) & (freqs <= 220.0)
        s_fund = float(freqs[sm][int(np.argmax(psd[sm]))]) if np.any(sm) else 190.0
        chest_db = round_half_db(clamp(2.5 + max(0.0, (-3.5) - b["LoMid 120-250"]) * 0.35, 2.0, 3.5))
        params.update({"b1_enabled": 1, "b1_type": 2, "b1_freq": round(s_fund, 0), "b1_gain": chest_db, "b1_q": 1.10})
        notes.append(f"Chest {int(s_fund)}Hz {chest_db:+.1f}dB")
        if b["Pres 2.5-6k"] < -19.0:
            crack = round_half_db(clamp((-17.5 - b["Pres 2.5-6k"]) * 0.28, 1.0, 2.5))
            params.update({"b3_enabled": 1, "b3_type": 2, "b3_freq": 3400.0, "b3_gain": crack, "b3_q": 1.15})
            notes.append(f"Crack 3.4k {crack:+.1f}dB")

    return params, notes


# ---------------------------------------------------------------------------
# Synchronized Active Excerpt Loader
# ---------------------------------------------------------------------------

def pick_synchronized_windows(
    crop_result: dict[str, Any],
    interval: tuple[float, float] | None = None,
    *,
    win_sec: float = 4.0,
    max_windows: int = 10,
) -> list[float]:
    stems = [s for s in crop_result["stems"] if not s["is_dead"]]
    max_dur = float(crop_result["max_duration"])
    if not stems or max_dur <= win_sec:
        return [0.0]

    if interval is not None:
        intervals = [(max(0.0, interval[0]), min(max_dur, interval[1]))]
    else:
        intervals = [
            (float(c["music_start_sec"]), float(c["music_end_sec"]))
            for c in crop_result["cuts"]
            if (float(c["music_end_sec"]) - float(c["music_start_sec"])) >= win_sec + 1.0
        ]
        if not intervals:
            intervals = [(0.0, max_dur)]

    total_span = sum(max(0.0, b - a) for a, b in intervals)
    if total_span <= win_sec:
        return [intervals[0][0]]

    chosen: list[float] = []
    for a, b in intervals:
        span = b - a
        n_w = max(1, int(round(max_windows * (span / total_span))))
        usable_start = a + min(2.0, span * 0.1)
        usable_end = max(usable_start, b - win_sec - min(2.0, span * 0.1))
        if n_w == 1 or usable_end <= usable_start + 0.5:
            chosen.append(round(0.5 * (usable_start + usable_end), 2))
        else:
            for t in np.linspace(usable_start, usable_end, n_w):
                chosen.append(round(float(t), 2))

    chosen = sorted(set(chosen))
    if len(chosen) > max_windows:
        idxs = np.linspace(0, len(chosen) - 1, max_windows).round().astype(int)
        chosen = [chosen[i] for i in idxs]
    return chosen


def load_synchronized_excerpts(
    stems: list[dict[str, Any]],
    window_starts: list[float],
    *,
    win_sec: float = 4.0,
) -> dict[str, np.ndarray]:
    if not stems:
        return {}
    sr = stems[0]["samplerate"]
    win_frames = int(round(win_sec * sr))
    fade = min(256, win_frames // 8)
    ramp_in = np.linspace(0.0, 1.0, fade, dtype=np.float32)
    ramp_out = np.linspace(1.0, 0.0, fade, dtype=np.float32)

    buffers: dict[str, np.ndarray] = {}
    for st in stems:
        if st["is_dead"]:
            continue
        off = float(st.get("start_offset_sec", 0.0))
        chunks = []
        with sf.SoundFile(st["path"]) as f:
            for t0 in window_starts:
                lt0 = t0 - off
                if lt0 < 0.0 or lt0 + win_sec > st["duration"]:
                    chunks.append(np.zeros((st["channels"], win_frames), dtype=np.float32))
                    continue
                f.seek(int(round(lt0 * st["samplerate"])))
                raw = f.read(win_frames, dtype="float32", always_2d=True)
                if raw.shape[0] < win_frames:
                    raw = np.pad(raw, ((0, win_frames - raw.shape[0]), (0, 0)))
                pl = raw.T.copy()
                pl[:, :fade] *= ramp_in
                pl[:, -fade:] *= ramp_out
                chunks.append(pl)
        buffers[st["src_id"]] = np.concatenate(chunks, axis=-1) if chunks else np.zeros((st["channels"], win_frames), dtype=np.float32)
    return buffers


# ---------------------------------------------------------------------------
# Full Pre-Mix v2 Calibration & Graph Synthesis
# ---------------------------------------------------------------------------

def _apply_channel_eqs(x: np.ndarray, eq_params: dict | None, body_params: dict | None, sr: int) -> np.ndarray:
    y = x
    if eq_params is not None:
        y = _EQ_PROC.process(y, eq_params, sample_rate=sr)
        if y.ndim == 1:
            y = y[np.newaxis, :]
    if body_params is not None:
        y = _EQ_PROC.process(y, body_params, sample_rate=sr)
        if y.ndim == 1:
            y = y[np.newaxis, :]
    return y


def calibrate_project_premix(
    db,
    project_id: int,
    *,
    recrop: bool = False,
    apply_changes: bool = False,
    ref_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    if ref_profile is None:
        ref_profile = load_reference_profile(None)

    proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == project_id).first()
    if not proj:
        raise ValueError(f"Project id={project_id} not found")
    proj_dir = pathlib.Path(proj.absolute_path)

    sess = session_service.open_session(db, project_id)
    orig_graph = sess["session_data"]["graph"]
    orig_snaps = sess["session_data"].get("snapshots") or []

    # 1. Extract stems & crop structure
    raw_stems = crop_session.extract_project_stems(orig_graph, proj_dir)
    crop_result = crop_session.detect_conservative_cuts(raw_stems)
    if not recrop and orig_snaps:
        sr_c = crop_result["samplerate"]
        max_fr = crop_result["max_frames"]
        preserved = []
        for sn in orig_snaps:
            m = sn.get("meta") or {}
            s0 = float(m.get("start_sec", 0.0))
            s1 = float(m.get("end_sec", crop_result["max_duration"]))
            preserved.append({
                "id": sn["id"],
                "label": sn.get("label") or sn["id"],
                "start_sec": s0,
                "end_sec": s1,
                "music_start_sec": float(m.get("music_start_sec", s0)),
                "music_end_sec": float(m.get("music_end_sec", s1)),
                "duration_sec": round(s1 - s0, 2),
                "start_frame": int(m.get("start_frame", round(s0 * sr_c))),
                "end_frame": min(max_fr, int(m.get("end_frame", round(s1 * sr_c)))),
                "active_vocals": list(m.get("active_vocals") or []),
                "stem_stats": {},
            })
        crop_result["cuts"] = preserved

    stems = crop_result["stems"]
    sr = crop_result["samplerate"]
    max_dur = float(crop_result["max_duration"])
    for st in stems:
        st["role"] = infer_role(st["label"], st["group"])
    assign_session_panning(stems)

    has_full_band = any(not s["is_dead"] and s["group"] == "drums" for s in stems) and any(
        not s["is_dead"] and s["role"] == "bass" for s in stems
    )

    # 2. Load synchronized active excerpts across the session
    base_windows = pick_synchronized_windows(crop_result, None, win_sec=4.0, max_windows=10)
    base_bufs = load_synchronized_excerpts(stems, base_windows, win_sec=4.0)

    # 2b. Automatic Duplicate-Input Detection (e.g., mono patch mirroring a stereo track channel, corr >= 0.995)
    # Prefer keeping stereo tracks over mono duplicates, or earlier tracks over later duplicates.
    dup_reasons: dict[str, str] = {}
    live_stems_ordered = sorted(
        [s for s in stems if not s["is_dead"]],
        key=lambda s: (-int(s["channels"]), stems.index(s)),
    )
    kept_ch_vectors: list[tuple[str, str, np.ndarray, float]] = []  # (src_id, label, norm_vec, rms)
    for st in live_stems_ordered:
        sid = st["src_id"]
        x = base_bufs[sid]
        ch_vecs = [x[c] for c in range(x.shape[0])]
        # Check if ALL channels of this stem are exact duplicates (|corr| >= 0.995) of already-kept channels
        matched_label: str | None = None
        if len(ch_vecs) == 1:
            v = ch_vecs[0] - float(np.mean(ch_vecs[0]))
            vn = float(np.linalg.norm(v))
            if vn > 1e-4:
                for k_sid, k_lbl, kv, kvn in kept_ch_vectors:
                    if k_sid == sid or kv.shape != v.shape:
                        continue
                    corr = abs(float(np.dot(v, kv)) / (vn * kvn))
                    if corr >= 0.995:
                        matched_label = k_lbl
                        break
        if matched_label is not None:
            st["is_dead"] = True
            dup_reasons[sid] = f"Muted (dup of {matched_label})"
        else:
            for cv in ch_vecs:
                v = cv - float(np.mean(cv))
                vn = float(np.linalg.norm(v))
                if vn > 1e-4:
                    kept_ch_vectors.append((sid, st["label"], v, vn))

    # Re-assign panning after duplicate muting so remaining melodic/vocal tracks pan cleanly
    assign_session_panning(stems)

    # Count active tracks per role/group for multi-mic summing balance
    # Vocals: shared symmetric trim applied EQUALLY to ALL vocals (including Vocal Main) so all vocals stay at identical level!
    n_live_vocals = sum(1 for s in stems if not s["is_dead"] and s["group"] == "vocals")
    n_live_melodic_non_bass = sum(
        1 for s in stems if not s["is_dead"] and s["group"] == "melodics" and s["role"] != "bass"
    )
    multi_vocal_trim_db = -round_half_db(clamp((n_live_vocals - 1) * 0.5, 0.0, 1.5)) if n_live_vocals >= 2 else 0.0
    multi_melodic_trim_db = -round_half_db(clamp((n_live_melodic_non_bass - 1) * 0.4, 0.0, 1.0)) if n_live_melodic_non_bass >= 2 else 0.0

    # Helper: split desired sample input gain across Sample node's native Post Gain (+ Pre Gain if > +12 dB)
    def _split_sample_gain(total_db: float, bleed_mic: bool) -> tuple[float, float, float, bool]:
        max_total = GAIN_MAX_DB if bleed_mic else (GAIN_MAX_DB * 2.0)
        clamped = round_half_db(clamp(total_db, GAIN_MIN_DB, max_total))
        capped = total_db > max_total + 0.25
        if clamped <= GAIN_MAX_DB:
            return (0.0, clamped, clamped, capped)
        s_post = GAIN_MAX_DB
        s_pre = round_half_db(clamp(clamped - GAIN_MAX_DB, 0.0, GAIN_MAX_DB))
        return (s_pre, s_post, round_half_db(s_pre + s_post), capped)

    # 3. Stage 1 (Sample node -> -18 dBFS nominal) + Clean-up EQ precomputation
    used_groups = sorted({st["group"] for st in stems}, key=lambda g: ("drums", "melodics", "vocals").index(g))
    sample_stage_cache: dict[str, dict[str, Any]] = {}
    for st in stems:
        if st["is_dead"]:
            continue
        sid = st["src_id"]
        role = st["role"]
        rspec = ROLE_SPECS.get(role, ROLE_SPECS["guitar"])
        raw_x = base_bufs[sid]
        raw_lvl = measure_active_levels(raw_x, sr)
        p99_ceil = TARGET_DRUM_POST_EQ_PEAK_CEIL_DB if rspec.get("is_drum_punch") else TARGET_POST_EQ_PEAK_CEIL_DB
        want_s_gain = min(
            TARGET_SAMPLE_IN_RMS_DB - raw_lvl["active_rms_db"],
            p99_ceil - raw_lvl["peak_p99_db"],
            (-1.5) - raw_lvl["peak_db"],
        )
        s_pre_db, s_post_db, s_tot_db, s_capped = _split_sample_gain(want_s_gain, bool(rspec.get("bleed_mic", False)))
        x_staged = (raw_x * db_to_lin(s_tot_db)).astype(np.float32)
        staged_lvl = measure_active_levels(x_staged, sr)

        eq_p, eq_n = design_subtractive_cleanup_eq(x_staged, sr, role)
        x_cl = _EQ_PROC.process(x_staged, eq_p, sample_rate=sr)
        if x_cl.ndim == 1:
            x_cl = x_cl[np.newaxis, :]
        sample_stage_cache[sid] = {
            "raw_lvl": raw_lvl,
            "s_pre_db": s_pre_db,
            "s_post_db": s_post_db,
            "s_tot_db": s_tot_db,
            "s_capped": s_capped,
            "staged_lvl": staged_lvl,
            "eq_params": eq_p,
            "eq_notes": eq_n,
            "x_clean": x_cl,
        }

    def _run_base_calibration(
        extra_low_bias: float,
        drum_bass_post_bias: float,
        extra_mud_cut: float,
        drum_bus_mud_cut: float,
    ):
        post_comp_bufs: dict[str, np.ndarray] = {}
        ch_state: dict[str, dict[str, Any]] = {}

        for st in stems:
            sid = st["src_id"]
            role = st["role"]
            rspec = ROLE_SPECS.get(role, ROLE_SPECS["guitar"])
            if st["is_dead"]:
                reason = dup_reasons.get(sid, "Muted in Base")
                ch_state[sid] = {
                    "dead": True, "eq_params": None, "eq_notes": [reason],
                    "body_params": None, "body_notes": [],
                    "s_pre_db": 0.0, "s_post_db": 0.0, "s_tot_db": 0.0, "s_capped": False,
                    "ch_pre_db": 0.0, "comp_params": None, "post_gain_db": 0.0, "pan": 0.0,
                }
                continue

            sc = sample_stage_cache[sid]
            raw_lvl = sc["raw_lvl"]
            staged_lvl = sc["staged_lvl"]
            eq_params, eq_notes, x_clean = sc["eq_params"], sc["eq_notes"], sc["x_clean"]

            body_params, body_notes = design_body_restore_eq(
                x_clean, sr, role, ref_profile,
                extra_low_bias_db=(extra_low_bias if role in ("kick", "bass") else 0.0),
                extra_mud_cut_db=(extra_mud_cut if role in ("kick", "bass") else 0.0),
            )
            post_eq_x = _apply_channel_eqs(x_clean, None, body_params, sr) if body_params else x_clean
            post_eq_lvl = measure_active_levels(post_eq_x, sr)
            eq_delta_db = round(post_eq_lvl["active_rms_db"] - staged_lvl["active_rms_db"], 2)

            # Channel Track Pre Gain stays clean at 0.0 dB (Sample node already staged raw audio to -18 dBFS!)
            ch_pre_db = 0.0
            x_into_comp = post_eq_x

            # Peak-taming / Punchy Drum Comp ONLY on dynamic anchor roles
            if bool(rspec.get("peak_tame", False)):
                punch_bias = 1.5 if role == "kick" else (0.5 if role == "snare" else 0.0)
                comp_params, x_post_comp, comp_qa = solve_comp_closed_loop(
                    x_into_comp, sr, rspec["comp_cfg"], punch_makeup_bias=punch_bias,
                )
            else:
                comp_params = None
                x_post_comp = x_into_comp
                comp_qa = {"gr_p995_db": 0.0, "gr_max_db": 0.0, "makeup_db": 0.0, "threshold_db": None}

            post_comp_lvl = measure_active_levels(x_post_comp, sr)
            post_comp_bufs[sid] = x_post_comp

            role_offset = float(rspec.get("mix_offset_db", -2.0))
            if role in ("kick", "bass"):
                role_offset += drum_bass_post_bias
            elif role == "snare":
                # Keep snare overall body ~2.5 dB below kick even when Pass B lifts Kick/Bass
                role_offset += drum_bass_post_bias * 0.4
            elif st["group"] == "vocals":
                # Apply identical shared headroom to ALL vocals (Main + Backing) -> equal vocal levels!
                role_offset += multi_vocal_trim_db
            elif st["group"] == "melodics" and role != "bass":
                role_offset += multi_melodic_trim_db

            # Stage 2: Channel Post Gain fits post-FX signal into the mix!
            # Bleed-aware guard: NEVER boost quiet open bleed drum mics (Toms / Snare Bottom / quiet OH) up to main kit!
            residual_to_role = (TARGET_SAMPLE_IN_RMS_DB + role_offset) - post_comp_lvl["active_rms_db"]
            if role in ("tom", "tom_low"):
                # Align sparse toms gently by their hit peaks (-10 dB below main kit) rather than lifting constant bleed RMS
                peak_fit = ((-10.0) - post_comp_lvl["peak_p99_db"])
                balanced_post_db = round_half_db(clamp(min(residual_to_role, peak_fit, 2.0), -18.0, 2.0))
            elif role in ("snare_bottom", "hihat"):
                balanced_post_db = round_half_db(clamp(residual_to_role, -18.0, 4.0))
            elif role in ("overhead", "overhead_mono"):
                # After steep 24 dB/oct HPF, overheads are pure cymbals/air; cap lift so room floor stays clean
                peak_fit = ((-8.0) - post_comp_lvl["peak_p99_db"])
                balanced_post_db = round_half_db(clamp(min(residual_to_role, peak_fit, 10.0), -18.0, 10.0))
            else:
                max_rel_lift = 18.0 if role in ("kick", "snare", "bass", "guitar", "keys", "vocal_main", "vocal") else 12.0
                balanced_post_db = round_half_db(clamp(residual_to_role, -24.0, max_rel_lift))

            ch_state[sid] = {
                "dead": False,
                "eq_params": eq_params,
                "eq_notes": eq_notes,
                "body_params": body_params,
                "body_notes": body_notes,
                "eq_delta_db": eq_delta_db,
                "raw_rms_db": raw_lvl["active_rms_db"],
                "raw_peak_db": raw_lvl["peak_db"],
                "s_pre_db": sc["s_pre_db"],
                "s_post_db": sc["s_post_db"],
                "s_tot_db": sc["s_tot_db"],
                "s_capped": sc["s_capped"],
                "staged_rms_db": staged_lvl["active_rms_db"],
                "post_eq_rms_db": post_eq_lvl["active_rms_db"],
                "post_eq_peak_db": post_eq_lvl["peak_db"],
                "ch_pre_db": ch_pre_db,
                "post_comp_rms_db": post_comp_lvl["active_rms_db"],
                "post_comp_peak_db": post_comp_lvl["peak_db"],
                "post_comp_p99_db": post_comp_lvl["peak_p99_db"],
                "comp_params": comp_params,
                "comp_qa": comp_qa,
                "role_post_db": balanced_post_db,
                "post_gain_db": balanced_post_db,
                "pan": float(st["pan"]),
            }

        # Explicit Snare-vs-Kick Rule: Snare overall RMS sits ~1.8 dB BELOW Kick, while Snare peaks sit slightly ABOVE Kick!
        kick_st = next((s for s in stems if not s["is_dead"] and s["role"] == "kick"), None)
        snare_st = next((s for s in stems if not s["is_dead"] and s["role"] == "snare"), None)
        if kick_st and snare_st:
            ks, ss = ch_state[kick_st["src_id"]], ch_state[snare_st["src_id"]]
            k_out_rms = ks["post_comp_rms_db"] + ks["role_post_db"]
            want_s_rms = k_out_rms - 1.8
            ss["role_post_db"] = round_half_db(clamp(want_s_rms - ss["post_comp_rms_db"], -24.0, 18.0))

        # Explicit Equal-Vocals Rule: ALL live vocal mics share the EXACT same post-FX active RMS!
        live_voc_stems = [s for s in stems if not s["is_dead"] and s["group"] == "vocals"]
        if len(live_voc_stems) >= 2:
            voc_target_rms = TARGET_SAMPLE_IN_RMS_DB + float(ROLE_SPECS["vocal_main"]["mix_offset_db"]) + multi_vocal_trim_db
            for vs in live_voc_stems:
                vcs = ch_state[vs["src_id"]]
                vcs["role_post_db"] = round_half_db(clamp(voc_target_rms - vcs["post_comp_rms_db"], -24.0, 18.0))

        # Stereo Pair L/R Balance (Overhead L/R, Keys L/R) — lift quiet side first, cap loud-side pull-down at 6 dB
        for prefix in ("overhead", "keys"):
            l_st = next((s for s in stems if not s["is_dead"] and s["label"].lower() == f"{prefix} l"), None)
            r_st = next((s for s in stems if not s["is_dead"] and s["label"].lower() == f"{prefix} r"), None)
            if not l_st or not r_st:
                continue
            ls, rs = ch_state[l_st["src_id"]], ch_state[r_st["src_id"]]
            diff = (ls["post_comp_rms_db"] + ls["role_post_db"]) - (rs["post_comp_rms_db"] + rs["role_post_db"])
            if abs(diff) > 0.5:
                if diff > 0:
                    r_lift = max(0.0, round_half_db(min(diff, 14.0 - rs["role_post_db"], (-6.0) - (rs["post_eq_peak_db"] + rs["role_post_db"]))))
                    rs["role_post_db"] = round_half_db(rs["role_post_db"] + r_lift)
                    rem = min(6.0, diff - r_lift)
                    if rem > 0.5:
                        ls["role_post_db"] = round_half_db(max(-24.0, ls["role_post_db"] - rem))
                else:
                    dp = -diff
                    l_lift = max(0.0, round_half_db(min(dp, 14.0 - ls["role_post_db"], (-6.0) - (ls["post_eq_peak_db"] + ls["role_post_db"]))))
                    ls["role_post_db"] = round_half_db(ls["role_post_db"] + l_lift)
                    rem = min(6.0, dp - l_lift)
                    if rem > 0.5:
                        rs["role_post_db"] = round_half_db(max(-24.0, rs["role_post_db"] - rem))

        def _bus_eq_for(g: str) -> dict[str, Any]:
            gspec = GROUP_BUS_SPECS[g]
            p = {
                "b1_enabled": 1, "b1_type": 0, "b1_freq": gspec["hpf_hz"], "b1_gain": 0.0, "b1_q": gspec["hpf_q"],
                "b2_enabled": 0, "b2_type": 2, "b2_freq": 190.0, "b2_gain": 0.0, "b2_q": 1.15,
                "b3_enabled": 0, "b3_type": 2, "b3_freq": 4300.0, "b3_gain": 0.0, "b3_q": 0.80,
                "b4_enabled": 0, "b4_type": 4, "b4_freq": 8000.0, "b4_gain": 0.0, "b4_q": 0.71,
            }
            # Clean Drum Bus low-mid mud trim ONLY (ZERO muddy 90 Hz bus boosts!)
            if g == "drums" and drum_bus_mud_cut > 0.25:
                p.update({
                    "b2_enabled": 1, "b2_type": 2, "b2_freq": 190.0,
                    "b2_gain": -round_half_db(clamp(drum_bus_mud_cut, 0.5, 3.5)), "b2_q": 1.15,
                })
            return p

        def _sim_buses_master(
            cbufs: dict[str, np.ndarray],
            pmap: dict[str, float],
            mset: set[str],
            bus_comps_in: dict[str, dict[str, Any]] | None = None,
        ):
            n_samp = next(iter(cbufs.values())).shape[-1] if cbufs else 48000
            bus_sums = {g: np.zeros((2, n_samp), dtype=np.float32) for g in used_groups}
            for st in stems:
                sid = st["src_id"]
                if st["is_dead"] or sid in mset or sid not in cbufs:
                    continue
                stereo = to_stereo_planar(cbufs[sid])
                gl = db_to_lin(pmap[sid])
                pl, pr = pan_gains(float(st["pan"]))
                bus_sums[st["group"]][0] += stereo[0] * (gl * pl)
                bus_sums[st["group"]][1] += stereo[1] * (gl * pr)

            res_comps: dict[str, dict[str, Any]] = {}
            b_qa: dict[str, dict[str, Any]] = {}
            master_sum = np.zeros((2, n_samp), dtype=np.float32)
            for g in used_groups:
                gspec = GROUP_BUS_SPECS[g]
                bx = _EQ_PROC.process(bus_sums[g], _bus_eq_for(g), sample_rate=sr)
                if float(np.max(np.abs(bx))) < 1e-5:
                    cp = {
                        "threshold_db": -18.0, "ratio": gspec["comp"]["ratio"],
                        "attack_ms": gspec["comp"]["attack_ms"], "release_ms": gspec["comp"]["release_ms"],
                        "knee_db": gspec["comp"]["knee_db"], "makeup_db": 0.0, "mix": 100.0,
                    }
                    res_comps[g] = cp
                    b_qa[g] = {"peak_db": -120.0, "active_rms_db": -120.0, "gr_p995_db": 0.0, "threshold_db": -18.0, "makeup_db": 0.0}
                    continue
                if bus_comps_in is None:
                    cp, bx_out, cqa = solve_comp_closed_loop(bx, sr, gspec["comp"], punch_makeup_bias=(1.0 if g == "drums" else 0.0))
                else:
                    cp = bus_comps_in[g]
                    bx_out, p995_gr, _ = apply_fast_comp(bx, sr, cp)
                    cqa = {"gr_p995_db": p995_gr}
                res_comps[g] = cp
                blvl = measure_active_levels(bx_out, sr)
                b_qa[g] = {
                    "peak_db": blvl["peak_db"],
                    "active_rms_db": blvl["active_rms_db"],
                    "lufs_active": blvl["lufs_active"],
                    "gr_p995_db": max(0.0, float(cqa["gr_p995_db"])),
                    "threshold_db": cp["threshold_db"],
                    "makeup_db": cp["makeup_db"],
                }
                master_sum += bx_out

            m_lvl = measure_active_levels(master_sum, sr)
            m_spec = measure_7band_spectrum(master_sum, sr)
            lim_gr, lim_peak = measure_limiter_gr(master_sum, sr, ceiling_db=-1.0)
            m_qa = {
                **m_lvl,
                "safety_limiter_gr_db": lim_gr,
                "post_limiter_peak_db": lim_peak,
                "spectral": m_spec,
            }
            return res_comps, b_qa, m_qa, _bus_eq_for

        init_posts = {st["src_id"]: ch_state[st["src_id"]]["role_post_db"] for st in stems if not st["is_dead"]}
        _, _, m1, _ = _sim_buses_master(post_comp_bufs, init_posts, set(), None)
        trim = round_half_db(clamp(TARGET_MASTER_PEAK_DB - m1["peak_db"], -28.0, 6.0))
        fin_posts = {sid: round_half_db(clamp(v + trim, GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0)) for sid, v in init_posts.items()}
        for sid, pdb in fin_posts.items():
            ch_state[sid]["post_gain_db"] = pdb
        b_comps, b_qa, m_qa, bus_eq_fn = _sim_buses_master(post_comp_bufs, fin_posts, set(), None)
        if abs(m_qa["peak_db"] - TARGET_MASTER_PEAK_DB) > 0.6:
            nudge = round_half_db(clamp(TARGET_MASTER_PEAK_DB - m_qa["peak_db"], -4.0, 4.0))
            fin_posts = {sid: round_half_db(clamp(v + nudge, GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0)) for sid, v in fin_posts.items()}
            for sid, pdb in fin_posts.items():
                ch_state[sid]["post_gain_db"] = pdb
            b_comps, b_qa, m_qa, bus_eq_fn = _sim_buses_master(post_comp_bufs, fin_posts, set(), None)

        return post_comp_bufs, ch_state, b_comps, b_qa, m_qa, _sim_buses_master, bus_eq_fn

    # Pass A: initial calibration with steep drum cleanup & tight Body Restore (zero muddy bus boost)
    base_post_comp_bufs, base_ch_state, base_bus_comps, base_bus_qa, base_master_qa, sim_fn, bus_eq_fn = _run_base_calibration(
        extra_low_bias=0.0, drum_bass_post_bias=0.0, extra_mud_cut=0.0, drum_bus_mud_cut=0.0,
    )

    # Pass B: Closed-Loop Reference Spectral Match (Sub+Bass weight + LoMid mud guard!)
    ref_sb = float(ref_profile["sub_bass_rel"])
    ref_lm = float(ref_profile["bands"]["LoMid 120-250"])
    cur_sb = float(base_master_qa["spectral"]["sub_bass_rel"])
    cur_lm = float(base_master_qa["spectral"]["bands"]["LoMid 120-250"])
    sb_deficit = ref_sb - cur_sb
    lm_excess = cur_lm - ref_lm
    ref_feedback_note = (
        f"Sub+Bass: {cur_sb:+.1f} vs ref {ref_sb:+.1f} ({cur_sb - ref_sb:+.1f} dB) | "
        f"LoMid: {cur_lm:+.1f} vs ref {ref_lm:+.1f} ({lm_excess:+.1f} dB)"
    )
    if has_full_band and (sb_deficit > 0.8 or lm_excess > 1.0):
        extra_eq = round_half_db(clamp(sb_deficit * 0.65, 0.0, 2.5)) if sb_deficit > 0.8 else 0.0
        extra_post = round_half_db(clamp(sb_deficit * 0.45, 0.0, 1.5)) if sb_deficit > 0.8 else 0.0
        extra_mud = round_half_db(clamp(lm_excess * 0.65, 0.0, 2.5)) if lm_excess > 1.0 else 0.0
        bus_mud = round_half_db(clamp(lm_excess * 0.75, 0.0, 3.0)) if lm_excess > 1.0 else 0.0
        base_post_comp_bufs, base_ch_state, base_bus_comps, base_bus_qa, base_master_qa, sim_fn, bus_eq_fn = _run_base_calibration(
            extra_low_bias=extra_eq, drum_bass_post_bias=extra_post, extra_mud_cut=extra_mud, drum_bus_mud_cut=bus_mud,
        )
        new_sb = float(base_master_qa["spectral"]["sub_bass_rel"])
        new_lm = float(base_master_qa["spectral"]["bands"]["LoMid 120-250"])
        ref_feedback_note = (
            f"Ref-tuned (sub_eq+{extra_eq:.1f}, post+{extra_post:.1f}, mud-{extra_mud:.1f}, drumBusMud-{bus_mud:.1f}): "
            f"Sub+Bass {cur_sb:+.1f}->{new_sb:+.1f} (ref {ref_sb:+.1f}) | LoMid {cur_lm:+.1f}->{new_lm:+.1f} (ref {ref_lm:+.1f})"
        )

    # Record Base per-channel QA rows
    ch_qa: list[dict[str, Any]] = []
    for st in stems:
        sid = st["src_id"]
        cs = base_ch_state[sid]
        if st["is_dead"]:
            ch_qa.append({
                "ch_id": st["ch_id"], "src_id": sid, "label": st["label"], "group": st["group"], "role": st["role"],
                "status": "MUTED", "pan": 0.0,
                "eq_summary": dup_reasons.get(sid, "Muted in Base"),
                "body_summary": "-",
            })
            continue
        ch_qa.append({
            "ch_id": st["ch_id"],
            "src_id": sid,
            "label": st["label"],
            "group": st["group"],
            "role": st["role"],
            "status": "LIVE",
            "pan": cs["pan"],
            "raw_rms_db": cs["raw_rms_db"],
            "raw_peak_db": cs["raw_peak_db"],
            "sample_pre_db": cs["s_pre_db"],
            "sample_post_db": cs["s_post_db"],
            "sample_gain_db": cs["s_tot_db"],
            "sample_capped": cs["s_capped"],
            "staged_in_rms_db": cs["staged_rms_db"],
            "eq_delta_db": cs["eq_delta_db"],
            "eq_summary": ", ".join(cs["eq_notes"]),
            "body_summary": ", ".join(cs["body_notes"]) if cs["body_notes"] else "-",
            "ch_pre_db": cs["ch_pre_db"],
            "post_eq_rms_db": cs["post_eq_rms_db"],
            "comp_enabled": cs["comp_params"] is not None,
            "comp_thr_db": cs["comp_qa"]["threshold_db"],
            "comp_gr_db": cs["comp_qa"]["gr_p995_db"],
            "comp_makeup_db": cs["comp_qa"]["makeup_db"],
            "post_gain_db": cs["post_gain_db"],
            "out_rms_db": round(cs["post_comp_rms_db"] + cs["post_gain_db"], 1),
            "out_peak_db": round(cs["post_comp_peak_db"] + cs["post_gain_db"], 1),
        })

    # 5. Build Canonical SIN Base Graph (Native Sample Pre/Post Gain + Track Pre/FX/Post Gain — ZERO `fader`!)
    orig_nodes = {n["id"]: n for n in orig_graph.get("nodes", [])}
    nodes: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []

    for st in stems:
        sid = st["src_id"]
        cid = st["ch_id"]
        grp = st["group"]
        grp_id = f"grp-{grp}"
        col = COLORS[grp]
        cs = base_ch_state[sid]
        iid_suffix = cid.replace("ch-", "")

        # Sample node (`src-*`): native Pre Gain + Post Gain stage raw audio to -18.0 dBFS nominal
        orig_src = orig_nodes.get(sid) or {}
        src_props = dict(orig_src.get("properties") or {})
        src_props.pop("gain", None)
        src_chain = [
            {
                "enabled": True, "fixed": True, "id": f"pre_gain_src_{iid_suffix}", "name": "Pre Gain",
                "params": {"gain": db_to_lin(cs["s_pre_db"]), "gain_db": float(cs["s_pre_db"])}, "type": "gain",
            },
            {
                "enabled": True, "fixed": True, "id": f"post_gain_src_{iid_suffix}", "name": "Post Gain",
                "params": {"gain": db_to_lin(cs["s_post_db"]), "gain_db": float(cs["s_post_db"])}, "type": "gain",
            },
        ]
        src_props.update({
            "chain": src_chain,
            "color": col,
            "color_is_custom": True,
            "node_name": st["label"],
        })
        nodes.append({"id": sid, "name": st["label"], "type": "sample", "properties": src_props})

        # Channel Track node (`ch-*`): Pre Gain (0.0 dB) -> Clean-up EQ -> Body Restore -> Peak Tamer -> Post Gain (mix-fit)
        chain: list[dict[str, Any]] = [
            {
                "enabled": True, "fixed": True, "id": f"pre_gain_{iid_suffix}", "name": "Pre Gain",
                "params": {"gain": db_to_lin(cs["ch_pre_db"]), "gain_db": float(cs["ch_pre_db"])}, "type": "gain",
            }
        ]
        if cs["eq_params"] is not None:
            chain.append({
                "enabled": True, "id": f"eq_{iid_suffix}", "name": "Clean-up EQ",
                "params": cs["eq_params"], "type": "param_eq",
            })
        if cs.get("body_params") is not None:
            chain.append({
                "enabled": True, "id": f"body_{iid_suffix}", "name": "Body Restore",
                "params": cs["body_params"], "type": "param_eq",
            })
        if cs["comp_params"] is not None:
            chain.append({
                "enabled": True, "id": f"comp_{iid_suffix}", "name": "Peak Tamer",
                "params": cs["comp_params"], "type": "comp",
            })
        chain.append({
            "enabled": True, "fixed": True, "id": f"post_gain_{iid_suffix}", "name": "Post Gain",
            "params": {"gain": db_to_lin(cs["post_gain_db"]), "gain_db": float(cs["post_gain_db"])}, "type": "gain",
        })
        chain.append({
            "enabled": bool(cs["dead"]), "id": "mute", "name": "Mute",
            "params": {"gain": 0.0}, "type": "gain",
        })

        nodes.append({
            "id": cid,
            "name": st["label"],
            "type": "track",
            "properties": {
                "chain": chain,
                "color": col,
                "color_is_custom": True,
                "muted": bool(cs["dead"]),
                "node_name": st["label"],
                "pan": float(cs["pan"]),
                "total_bars": "auto",
            },
        })
        connections.append({"from": sid, "to": cid, "type": "audio"})
        connections.append({"from": cid, "to": grp_id, "type": "audio"})

    for g in used_groups:
        gspec = GROUP_BUS_SPECS[g]
        grp_id = f"grp-{g}"
        beq = bus_eq_fn(g)
        beq_name = "Bus HPF / Mud" if (g == "drums" and beq.get("b2_enabled")) else "Bus HPF"
        nodes.append({
            "id": grp_id,
            "name": gspec["label"],
            "type": "track",
            "properties": {
                "chain": [
                    {
                        "enabled": True, "fixed": True, "id": f"pre_gain_{g}", "name": "Pre Gain",
                        "params": {"gain": 1.0, "gain_db": 0.0}, "type": "gain",
                    },
                    {
                        "enabled": True, "id": f"bus_eq_{g}", "name": beq_name,
                        "params": beq, "type": "param_eq",
                    },
                    {
                        "enabled": True, "id": f"bus_comp_{g}", "name": "Bus Glue",
                        "params": base_bus_comps[g], "type": "comp",
                    },
                    {
                        "enabled": True, "fixed": True, "id": f"post_gain_{g}", "name": "Post Gain",
                        "params": {"gain": 1.0, "gain_db": 0.0}, "type": "gain",
                    },
                ],
                "color": COLORS[g],
                "color_is_custom": True,
                "node_name": gspec["label"],
                "pan": 0.0,
                "total_bars": "auto",
            },
        })
        connections.append({"from": grp_id, "to": "master", "type": "audio"})

    nodes.append({
        "id": "master",
        "name": "Master Output",
        "role": "master",
        "type": "track",
        "properties": {
            "chain": [
                {
                    "enabled": True, "fixed": True, "id": "pre_gain_master", "name": "Pre Gain",
                    "params": {"gain": 1.0, "gain_db": 0.0}, "type": "gain",
                },
                {
                    "enabled": True, "id": "master_safety_limiter", "name": "Safety Limiter",
                    "params": {"ceiling_db": -1.0, "input_gain_db": 0.0, "lookahead_ms": 2.0, "release_ms": 80.0},
                    "type": "limiter",
                },
                {
                    "enabled": True, "fixed": True, "id": "post_gain_master", "name": "Post Gain",
                    "params": {"gain": 1.0, "gain_db": 0.0}, "type": "gain",
                },
            ],
            "color": COLORS["master"],
            "color_is_custom": True,
            "node_name": "Master Output",
            "pan": 0.0,
            "total_bars": "auto",
        },
    })

    graph = {
        "format": "sin-graph",
        "version": 1,
        "output": "master",
        "settings": orig_graph.get("settings") or {
            "bpm": 120.0, "total_bars": "auto",
            "output": {"export_directory": "files/derived", "format": "wav", "normalize": False, "target_peak_db": -1.0},
        },
        "nodes": nodes,
        "connections": connections,
    }
    compiler.graph_to_workspace(graph)

    # 6. Adaptive Per-Song Snapshots (Native Sample Pre/Post Gain + Track Post Gain + Comp + Bus Glue Guard)
    snapshots: list[dict[str, Any]] = []
    songs_qa: list[dict[str, Any]] = []

    for cut in crop_result["cuts"]:
        s0 = float(cut["start_sec"])
        s1 = float(cut["end_sec"])
        r0 = float(cut.get("music_start_sec", s0))
        r1 = float(cut.get("music_end_sec", s1))
        active_vocals = set(cut.get("active_vocals") or [])

        song_windows = pick_synchronized_windows(crop_result, (r0, r1), win_sec=4.0, max_windows=6)
        song_bufs = load_synchronized_excerpts(stems, song_windows, win_sec=4.0)

        overrides: dict[str, dict[str, Any]] = {}
        song_post_comp_bufs: dict[str, np.ndarray] = {}
        song_posts: dict[str, float] = {}
        song_muted: set[str] = set()
        muted_labels: list[str] = []
        adapted_labels: list[str] = []
        song_ch_detail: list[dict[str, Any]] = []

        for st in stems:
            sid = st["src_id"]
            cid = st["ch_id"]
            iid_suffix = cid.replace("ch-", "")
            st_dur = float(st["duration"])
            off = float(st["start_offset_sec"])
            ls0 = clamp(s0 - off, 0.0, st_dur)
            ls1 = clamp(s1 - off, ls0, st_dur)
            c0 = round(ls0 / st_dur, 6) if st_dur > 0 else 0.0
            c1 = round(ls1 / st_dur, 6) if st_dur > 0 else 1.0
            if c1 <= c0:
                c1 = min(1.0, round(c0 + 0.0001, 6))
            src_ov: dict[str, Any] = {"crop_start": c0, "crop_end": c1}
            overrides[sid] = src_ov

            if st["is_dead"]:
                song_ch_detail.append({"label": st["label"], "group": st["group"], "status": "MUTED", "note": "Base muted"})
                continue

            cs = base_ch_state[sid]
            rspec = ROLE_SPECS.get(st["role"], ROLE_SPECS["guitar"])
            ch_ov: dict[str, Any] = {}

            if off > s0 + 5.0:
                ch_ov["muted"] = True
                ch_ov["chain.mute.enabled"] = True
                song_muted.add(sid)
                muted_labels.append(f"{st['label']} (late)")
                overrides[cid] = ch_ov
                song_ch_detail.append({"label": st["label"], "group": st["group"], "status": "MUTED", "note": "Late start"})
                continue

            raw_sx = song_bufs[sid]
            raw_sx_lvl = measure_active_levels(raw_sx, sr)
            if raw_sx_lvl["peak_db"] < -62.0 or raw_sx_lvl["active_rms_db"] < -72.0:
                ch_ov["muted"] = True
                ch_ov["chain.mute.enabled"] = True
                song_muted.add(sid)
                muted_labels.append(st["label"])
                overrides[cid] = ch_ov
                song_ch_detail.append({"label": st["label"], "group": st["group"], "status": "MUTED", "note": "Silent in cut"})
                continue

            # Stage 1 (per-song): check Sample node gain (-18 dBFS nominal into Track FX)
            base_s_tot = cs["s_tot_db"]
            eff_in_rms = raw_sx_lvl["active_rms_db"] + base_s_tot
            eff_in_p99 = raw_sx_lvl["peak_p99_db"] + base_s_tot
            eff_in_pk = raw_sx_lvl["peak_db"] + base_s_tot
            p99_ceil = TARGET_DRUM_POST_EQ_PEAK_CEIL_DB if rspec.get("is_drum_punch") else TARGET_POST_EQ_PEAK_CEIL_DB
            use_s_pre, use_s_post, use_s_tot = cs["s_pre_db"], cs["s_post_db"], base_s_tot
            if abs(eff_in_rms - cs["staged_rms_db"]) >= 2.5 or eff_in_p99 > (p99_ceil + 2.0) or eff_in_pk > -1.0:
                want_s = min(
                    TARGET_SAMPLE_IN_RMS_DB - raw_sx_lvl["active_rms_db"],
                    p99_ceil - raw_sx_lvl["peak_p99_db"],
                    (-1.5) - raw_sx_lvl["peak_db"],
                )
                cand_pre, cand_post, cand_tot, _ = _split_sample_gain(want_s, bool(rspec.get("bleed_mic", False)))
                if abs(cand_tot - base_s_tot) >= 1.5:
                    use_s_pre, use_s_post, use_s_tot = cand_pre, cand_post, cand_tot
                    if abs(use_s_pre - cs["s_pre_db"]) >= 0.25:
                        src_ov[f"chain.pre_gain_src_{iid_suffix}.params.gain_db"] = float(use_s_pre)
                        src_ov[f"chain.pre_gain_src_{iid_suffix}.params.gain"] = db_to_lin(use_s_pre)
                    if abs(use_s_post - cs["s_post_db"]) >= 0.25:
                        src_ov[f"chain.post_gain_src_{iid_suffix}.params.gain_db"] = float(use_s_post)
                        src_ov[f"chain.post_gain_src_{iid_suffix}.params.gain"] = db_to_lin(use_s_post)
                    adapted_labels.append(f"{st['label']}({use_s_tot - base_s_tot:+.1f}dB)")

            sx_staged = (raw_sx * db_to_lin(use_s_tot)).astype(np.float32)
            sx_staged_lvl = measure_active_levels(sx_staged, sr)
            sx_post_eq = _apply_channel_eqs(sx_staged, cs["eq_params"], cs.get("body_params"), sr)
            sx_eq_lvl = measure_active_levels(sx_post_eq, sr)

            song_gr_val = 0.0
            if cs["comp_params"] is not None:
                sx_comp, song_gr_val, _ = apply_fast_comp(sx_post_eq, sr, cs["comp_params"])
                target_gr = float(rspec["comp_cfg"]["target_gr_db"])
                if abs(song_gr_val - target_gr) >= 1.5:
                    punch_bias = 1.5 if st["role"] == "kick" else (0.5 if st["role"] == "snare" else 0.0)
                    new_cp, sx_comp, new_cqa = solve_comp_closed_loop(sx_post_eq, sr, rspec["comp_cfg"], punch_makeup_bias=punch_bias)
                    song_gr_val = float(new_cqa["gr_p995_db"])
                    if abs(new_cp["threshold_db"] - cs["comp_params"]["threshold_db"]) >= 1.5:
                        ch_ov[f"chain.comp_{iid_suffix}.params.threshold_db"] = float(new_cp["threshold_db"])
                    if abs(new_cp["makeup_db"] - cs["comp_params"]["makeup_db"]) >= 0.5:
                        ch_ov[f"chain.comp_{iid_suffix}.params.makeup_db"] = float(new_cp["makeup_db"])
            else:
                sx_comp = sx_post_eq

            sx_comp_lvl = measure_active_levels(sx_comp, sr)
            song_post_comp_bufs[sid] = sx_comp

            # Stage 2 (per-song): Preserve Base target balance via Track Post Gain when a song's post-FX RMS shifts!
            use_post = cs["post_gain_db"]
            is_idle_vocal = (st["group"] == "vocals" and st["label"] not in active_vocals and raw_sx_lvl["active_rms_db"] < -42.0)
            if is_idle_vocal:
                use_post = round_half_db(max(GAIN_MIN_DB + 2.0, cs["post_gain_db"] - 9.0))
                ch_ov[f"chain.post_gain_{iid_suffix}.params.gain_db"] = float(use_post)
                ch_ov[f"chain.post_gain_{iid_suffix}.params.gain"] = db_to_lin(use_post)
            elif not bool(rspec.get("bleed_mic", False)) and raw_sx_lvl["active_rms_db"] > -45.0:
                base_out_rms = cs["post_comp_rms_db"] + cs["post_gain_db"]
                cur_out_rms = sx_comp_lvl["active_rms_db"] + use_post
                delta_rms = base_out_rms - cur_out_rms
                if abs(delta_rms) >= 1.5:
                    # Keep Guitar/Keys/Bass/Kick/Snare/Vocals locked to their intended mix balance inside every song!
                    max_delta = 10.0 if st["group"] == "vocals" else 6.0
                    adj_post = round_half_db(clamp(use_post + clamp(delta_rms, -max_delta, max_delta), GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0))
                    if abs(adj_post - cs["post_gain_db"]) >= 0.5:
                        use_post = adj_post
                        ch_ov[f"chain.post_gain_{iid_suffix}.params.gain_db"] = float(use_post)
                        ch_ov[f"chain.post_gain_{iid_suffix}.params.gain"] = db_to_lin(use_post)

            song_posts[sid] = use_post
            if ch_ov:
                overrides[cid] = ch_ov
            song_ch_detail.append({
                "src_id": sid,
                "ch_id": cid,
                "role": st["role"],
                "label": st["label"],
                "group": st["group"],
                "pan": cs["pan"],
                "status": "LIVE",
                "idle_vocal": is_idle_vocal,
                "raw_rms_db": raw_sx_lvl["active_rms_db"],
                "sample_gain_db": use_s_tot,
                "staged_in_rms_db": sx_staged_lvl["active_rms_db"],
                "eq_delta_db": round(sx_eq_lvl["active_rms_db"] - sx_staged_lvl["active_rms_db"], 2),
                "post_comp_rms_db": sx_comp_lvl["active_rms_db"],
                "post_comp_peak_db": sx_comp_lvl["peak_db"],
                "comp_gr_db": round(song_gr_val, 1) if cs["comp_params"] is not None else None,
                "post_gain_db": use_post,
                "out_rms_db": round(sx_comp_lvl["active_rms_db"] + use_post, 1),
                "out_peak_db": round(sx_comp_lvl["peak_db"] + use_post, 1),
            })

        # Per-song Snare-vs-Kick & Equal-Vocals enforcement BEFORE final master headroom check
        live_rows = [r for r in song_ch_detail if r.get("status") == "LIVE"]
        k_row = next((r for r in live_rows if r.get("role") == "kick"), None)
        s_row = next((r for r in live_rows if r.get("role") == "snare"), None)
        if k_row and s_row:
            k_out = k_row["post_comp_rms_db"] + song_posts[k_row["src_id"]]
            want_s_post = round_half_db(clamp((k_out - 1.8) - s_row["post_comp_rms_db"], GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0))
            if abs(want_s_post - song_posts[s_row["src_id"]]) >= 0.5:
                song_posts[s_row["src_id"]] = want_s_post
                s_row["post_gain_db"] = want_s_post
                sid_s, cid_s = s_row["src_id"], s_row["ch_id"]
                iid_s = cid_s.replace("ch-", "")
                ov_s = overrides.setdefault(cid_s, {})
                if abs(want_s_post - base_ch_state[sid_s]["post_gain_db"]) >= 0.5:
                    ov_s[f"chain.post_gain_{iid_s}.params.gain_db"] = float(want_s_post)
                    ov_s[f"chain.post_gain_{iid_s}.params.gain"] = db_to_lin(want_s_post)
                else:
                    ov_s.pop(f"chain.post_gain_{iid_s}.params.gain_db", None)
                    ov_s.pop(f"chain.post_gain_{iid_s}.params.gain", None)

        active_voc_rows = [r for r in live_rows if r.get("group") == "vocals" and not r.get("idle_vocal") and r["raw_rms_db"] > -45.0]
        if len(active_voc_rows) >= 2:
            # Lock ALL active vocals in this song to their shared target RMS (identical level one to the other!)
            v_outs = [r["post_comp_rms_db"] + song_posts[r["src_id"]] for r in active_voc_rows]
            v_target = float(np.median(v_outs))
            for vr in active_voc_rows:
                sid_v, cid_v = vr["src_id"], vr["ch_id"]
                iid_v = cid_v.replace("ch-", "")
                want_v_post = round_half_db(clamp(v_target - vr["post_comp_rms_db"], GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0))
                if abs(want_v_post - song_posts[sid_v]) >= 0.5:
                    song_posts[sid_v] = want_v_post
                    vr["post_gain_db"] = want_v_post
                    ov_v = overrides.setdefault(cid_v, {})
                    if abs(want_v_post - base_ch_state[sid_v]["post_gain_db"]) >= 0.5:
                        ov_v[f"chain.post_gain_{iid_v}.params.gain_db"] = float(want_v_post)
                        ov_v[f"chain.post_gain_{iid_v}.params.gain"] = db_to_lin(want_v_post)
                    else:
                        ov_v.pop(f"chain.post_gain_{iid_v}.params.gain_db", None)
                        ov_v.pop(f"chain.post_gain_{iid_v}.params.gain", None)

        _, song_bus_qa, song_master_qa, _ = sim_fn(song_post_comp_bufs, song_posts, song_muted, base_bus_comps)
        if song_master_qa["peak_db"] > -5.0 or (song_master_qa["peak_db"] > -35.0 and song_master_qa["peak_db"] < -9.0):
            song_trim = round_half_db(clamp(TARGET_MASTER_PEAK_DB - song_master_qa["peak_db"], -10.0, 6.0))
            if abs(song_trim) >= 1.0:
                for st in stems:
                    sid, cid = st["src_id"], st["ch_id"]
                    if st["is_dead"] or sid in song_muted or sid not in song_posts:
                        continue
                    iid_suffix = cid.replace("ch-", "")
                    new_p = round_half_db(clamp(song_posts[sid] + song_trim, GAIN_MIN_DB + 2.0, GAIN_MAX_DB - 2.0))
                    song_posts[sid] = new_p
                    ov = overrides.setdefault(cid, {})
                    if abs(new_p - base_ch_state[sid]["post_gain_db"]) >= 0.5:
                        ov[f"chain.post_gain_{iid_suffix}.params.gain_db"] = float(new_p)
                        ov[f"chain.post_gain_{iid_suffix}.params.gain"] = db_to_lin(new_p)
                    else:
                        ov.pop(f"chain.post_gain_{iid_suffix}.params.gain_db", None)
                        ov.pop(f"chain.post_gain_{iid_suffix}.params.gain", None)
                _, song_bus_qa, song_master_qa, _ = sim_fn(song_post_comp_bufs, song_posts, song_muted, base_bus_comps)

        # Sync final per-channel output RMS/Peak & prune any empty override buckets
        for row in song_ch_detail:
            if row.get("status") == "LIVE" and row.get("src_id") in song_posts:
                p_fin = song_posts[row["src_id"]]
                row["post_gain_db"] = p_fin
                row["out_rms_db"] = round(row["post_comp_rms_db"] + p_fin, 1)
                row["out_peak_db"] = round(row["post_comp_peak_db"] + p_fin, 1)
        for empty_k in [k for k, v in list(overrides.items()) if not v]:
            overrides.pop(empty_k, None)

        # Per-song Bus Glue Guard: keep individual song Bus GR in musical target band (never pumping >4.2 dB)
        song_bus_comps = {g: dict(base_bus_comps[g]) for g in used_groups}
        bus_adapted = False
        for g in used_groups:
            max_bgr = 4.2 if g == "drums" else 3.0
            cur_bgr = float(song_bus_qa[g]["gr_p995_db"])
            if song_bus_qa[g]["peak_db"] > -45.0 and (cur_bgr > max_bgr or (g == "drums" and cur_bgr < 1.0)):
                re_comps, _, _, _ = sim_fn(song_post_comp_bufs, song_posts, song_muted, None)
                new_thr = float(re_comps[g]["threshold_db"])
                if abs(new_thr - base_bus_comps[g]["threshold_db"]) >= 1.5:
                    song_bus_comps[g]["threshold_db"] = new_thr
                    grp_id = f"grp-{g}"
                    overrides.setdefault(grp_id, {})[f"chain.bus_comp_{g}.params.threshold_db"] = new_thr
                    bus_adapted = True
        if bus_adapted:
            _, song_bus_qa, song_master_qa, _ = sim_fn(song_post_comp_bufs, song_posts, song_muted, song_bus_comps)

        note_parts = []
        if muted_labels:
            note_parts.append("Muted: " + ", ".join(muted_labels[:4]))
        if adapted_labels:
            note_parts.append("SampleGain: " + ", ".join(adapted_labels[:4]))
        notes = " | ".join(note_parts) if note_parts else "Pre-mix v3 calibrated cut"

        snap = {
            "format": "sin-snapshot",
            "version": 1,
            "id": cut["id"],
            "label": cut["label"],
            "root": "master",
            "meta": {
                "start_sec": round(s0, 2),
                "end_sec": round(s1, 2),
                "music_start_sec": round(r0, 2),
                "music_end_sec": round(r1, 2),
                "duration_sec": round(s1 - s0, 2),
                "start_frame": cut["start_frame"],
                "end_frame": cut["end_frame"],
                "active_vocals": list(cut.get("active_vocals") or []),
                "notes": notes,
                "source_engine": "sin_timeline",
                "premix_version": "live_premix_v3",
                "reference_mode": "direct" if ref_profile.get("is_direct_ref") else "inferred",
            },
            "overrides": overrides,
        }
        ok, errs = validate_snapshot(graph, snap)
        if not ok:
            raise ValueError(f"Snapshot {snap['id']} failed validation: {errs}")
        applied = apply_snapshot(graph, snap)
        compiler.graph_to_workspace(applied)
        snapshots.append(snap)

        songs_qa.append({
            "id": cut["id"],
            "label": cut["label"],
            "start_sec": round(s0, 2),
            "end_sec": round(s1, 2),
            "duration_min": round((s1 - s0) / 60.0, 2),
            "ch_overrides": sum(1 for k in overrides if k.startswith("ch-")),
            "master_peak_db": song_master_qa["peak_db"],
            "master_lufs": song_master_qa["lufs_active"],
            "master_crest_db": song_master_qa["crest_db"],
            "safety_limiter_gr_db": song_master_qa["safety_limiter_gr_db"],
            "sub_bass_rel": song_master_qa["spectral"]["sub_bass_rel"],
            "low_punch_db": song_master_qa["spectral"]["low_punch_db"],
            "bands": song_master_qa["spectral"]["bands"],
            "bus_gr_db": {g: max(0.0, float(song_bus_qa[g]["gr_p995_db"])) for g in used_groups},
            "group_buses": {
                g: {
                    "active_rms_db": round(float(song_bus_qa[g]["active_rms_db"]), 1),
                    "peak_db": round(float(song_bus_qa[g]["peak_db"]), 1),
                    "gr_p995_db": round(max(0.0, float(song_bus_qa[g]["gr_p995_db"])), 2),
                }
                for g in used_groups
            },
            "channels_detail": song_ch_detail,
            "notes": notes,
        })

    checkpoint_id = None
    if apply_changes:
        chk = checkpoints.create_checkpoint(db, project_id, label="Pre-premix v3.1 baseline")
        checkpoint_id = chk["id"]
        session_service.save_project_session(
            db,
            project_id,
            "sin",
            {"graph": graph, "snapshots": snapshots, "active_snapshot_id": None, "workspace": None},
        )
        project_service.sync_project_manifest(db, project_id)

    return {
        "project_id": project_id,
        "title": proj.title,
        "applied": apply_changes,
        "recropped": recrop,
        "checkpoint_id": checkpoint_id,
        "reference_profile": ref_profile,
        "reference_feedback": ref_feedback_note,
        "duration_min": round(max_dur / 60.0, 2),
        "channels": ch_qa,
        "group_buses": base_bus_qa,
        "drum_bus_eq": bus_eq_fn("drums") if "drums" in used_groups else None,
        "base_master": base_master_qa,
        "songs": songs_qa,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def print_qa_report(rep: dict[str, Any], inspect_song: str | None = None) -> None:
    print(
        f"\n=========================================================================================================\n"
        f"PRE-MIX v3 QA — Project {rep['project_id']}: {rep['title']} "
        f"({rep['duration_min']:.2f}m | applied={rep['applied']} | chk={rep['checkpoint_id']} | {rep['elapsed_sec']}s)\n"
        f"Reference: {rep['reference_profile']['source']}\n"
        f"Match    : {rep['reference_feedback']}\n"
        f"========================================================================================================="
    )
    print(f"{'Track':18s} {'Grp':4s} {'Pan':>5s} {'RawRMS':>6s} {'SmpGn':>6s} {'InRMS':>6s} {'EQ_dB':>6s} {'CmpGR':>6s} {'PostG':>6s} {'OutRMS':>6s} {'OutPk':>6s}  Clean-up EQ  ||  Body Restore")
    print("-" * 150)
    for c in rep["channels"]:
        if c["status"] == "MUTED":
            print(f"{c['label']:18s} {c['group'][:4]:4s}  0.00  MUTED      -      -      -      -      -      -      -  {c['eq_summary']}")
            continue
        cap = "*" if c["sample_capped"] else " "
        gr_s = f"{c['comp_gr_db']:5.1f} " if c["comp_enabled"] else "  OFF "
        print(
            f"{c['label']:18s} {c['group'][:4]:4s} {c['pan']:+5.2f} "
            f"{c['raw_rms_db']:6.1f} {c['sample_gain_db']:+5.1f}{cap}"
            f"{c['staged_in_rms_db']:6.1f} {c['eq_delta_db']:+6.2f} {gr_s}{c['post_gain_db']:+6.1f} "
            f"{c['out_rms_db']:6.1f} {c['out_peak_db']:6.1f}  "
            f"{c['eq_summary']}  ||  {c['body_summary']}"
        )

    live_base = [c for c in rep["channels"] if c["status"] == "LIVE"]
    kb = next((c for c in live_base if c.get("role") == "kick"), None)
    sb = next((c for c in live_base if c.get("role") == "snare"), None)
    vb = [c for c in live_base if c.get("group") == "vocals"]
    bal_notes: list[str] = []
    if kb and sb:
        bal_notes.append(
            f"Snare vs Kick: RMS {sb['out_rms_db']-kb['out_rms_db']:+.1f} dB "
            f"(Snare {sb['out_rms_db']:.1f} vs Kick {kb['out_rms_db']:.1f}), "
            f"Peak {sb['out_peak_db']-kb['out_peak_db']:+.1f} dB "
            f"(Snare {sb['out_peak_db']:.1f} vs Kick {kb['out_peak_db']:.1f})"
        )
    if len(vb) >= 2:
        v_rms = [c["out_rms_db"] for c in vb]
        bal_notes.append(f"Vocals ({len(vb)}): spread {max(v_rms)-min(v_rms):.1f} dB (" + ", ".join(f"{c['label']}={c['out_rms_db']:.1f}" for c in vb) + ")")
    if bal_notes:
        print("\nBalance Checks (Base): " + " | ".join(bal_notes))

    print("\nGroup Buses (Base):")
    for g, bq in rep["group_buses"].items():
        extra = ""
        if g == "drums" and rep.get("drum_bus_eq") and rep["drum_bus_eq"].get("b2_enabled"):
            deq = rep["drum_bus_eq"]
            extra = f" | BusMud {int(deq['b2_freq'])}Hz {deq['b2_gain']:+.1f}dB"
        print(
            f"  grp-{g:9s} | peak={bq['peak_db']:6.1f} dBFS | rms={bq['active_rms_db']:6.1f} | "
            f"thr={bq['threshold_db']:5.1f} | GR={bq['gr_p995_db']:4.2f} dB | makeup={bq['makeup_db']:+4.1f} dB{extra}"
        )
    bm = rep["base_master"]
    bs = bm["spectral"]["bands"]
    rb = rep["reference_profile"]["bands"]
    print(
        f"  MASTER (Base) | peak={bm['peak_db']:6.1f} dBFS | LUFS={bm['lufs_active']:6.1f} | "
        f"crest={bm['crest_db']:5.1f} | LimGR={bm['safety_limiter_gr_db']:4.2f} dB | LowPunch={bm['spectral']['low_punch_db']:.1f} dB"
    )
    print("  7-Band Match  | " + "  ".join(f"{k.split()[0]}:{bs[k]:+5.1f}({bs[k]-rb[k]:+4.1f})" for k, _, _ in SPECTRAL_BANDS))

    print(f"\nAdaptive Song Snapshots ({len(rep['songs'])} cuts):")
    for s in rep["songs"]:
        m0, sc0 = divmod(s["start_sec"], 60)
        m1, sc1 = divmod(s["end_sec"], 60)
        bgr = ", ".join(f"{k[0].upper()}:{v:.1f}" for k, v in s["bus_gr_db"].items())
        lm_s = s["bands"]["LoMid 120-250"]
        print(
            f"  {s['id']}: {s['label']:30s} | {int(m0):3d}:{sc0:05.2f}->{int(m1):3d}:{sc1:05.2f} | "
            f"Pk={s['master_peak_db']:5.1f} LUFS={s['master_lufs']:5.1f} SB={s['sub_bass_rel']:+5.1f} LM={lm_s:+5.1f} LimGR={s['safety_limiter_gr_db']:3.1f} | "
            f"BusGR({bgr}) | ov={s['ch_overrides']:2d}"
        )
        if inspect_song and inspect_song.lower() in (s["label"] + " " + s["id"]).lower():
            sb_m = s["bands"]
            print(f"\n  >>> INSPECTED SONG: {s['id']} — {s['label']} <<<")
            print("      7-Band Match | " + "  ".join(f"{k.split()[0]}:{sb_m[k]:+5.1f}({sb_m[k]-rb[k]:+4.1f})" for k, _, _ in SPECTRAL_BANDS))
            if s.get("group_buses"):
                print("      Group Buses  | " + "  |  ".join(
                    f"grp-{g}: rms={bq['active_rms_db']:.1f} pk={bq['peak_db']:.1f} GR={bq['gr_p995_db']:.2f}"
                    for g, bq in s["group_buses"].items()
                ))
            print(f"      {'Track':16s} {'Grp':4s} {'Pan':>5s} {'RawRMS':>6s} {'SmpGn':>6s} {'InRMS':>6s} {'EQ_dB':>6s} {'CmpGR':>6s} {'PostG':>6s} {'OutRMS':>6s} {'OutPk':>6s}")
            print("      " + "-" * 88)
            for cd in s.get("channels_detail") or []:
                if cd.get("status") != "LIVE":
                    print(f"      {cd['label']:16s} {cd['group'][:4]:4s}  MUTED ({cd.get('note','')})")
                    continue
                gr_s = f"{cd['comp_gr_db']:5.1f} " if cd["comp_gr_db"] is not None else "  OFF "
                print(
                    f"      {cd['label']:16s} {cd['group'][:4]:4s} {cd['pan']:+5.2f} "
                    f"{cd['raw_rms_db']:6.1f} {cd['sample_gain_db']:+6.1f} {cd['staged_in_rms_db']:6.1f} "
                    f"{cd['eq_delta_db']:+6.2f} {gr_s}{cd['post_gain_db']:+6.1f} "
                    f"{cd['out_rms_db']:6.1f} {cd['out_peak_db']:6.1f}"
                )
            live_cd = [cd for cd in (s.get("channels_detail") or []) if cd.get("status") == "LIVE"]
            ks_c = next((cd for cd in live_cd if cd.get("role") == "kick"), None)
            ss_c = next((cd for cd in live_cd if cd.get("role") == "snare"), None)
            vs_c = [cd for cd in live_cd if cd.get("group") == "vocals" and not cd.get("idle_vocal")]
            s_notes: list[str] = []
            if ks_c and ss_c:
                s_notes.append(
                    f"Snare vs Kick: RMS {ss_c['out_rms_db']-ks_c['out_rms_db']:+.1f} dB, "
                    f"Peak {ss_c['out_peak_db']-ks_c['out_peak_db']:+.1f} dB"
                )
            if len(vs_c) >= 2:
                v_rms_s = [cd["out_rms_db"] for cd in vs_c]
                s_notes.append(f"Active Vocals ({len(vs_c)}): spread {max(v_rms_s)-min(v_rms_s):.1f} dB (" + ", ".join(f"{cd['label']}={cd['out_rms_db']:.1f}" for cd in vs_c) + ")")
            if s_notes:
                print("      Balance      | " + " | ".join(s_notes))
            print("")


def main():
    parser = argparse.ArgumentParser(description="Closed-loop Pre-Mix v3 calibration for GAIA/SIN projects.")
    parser.add_argument("--project-id", type=int, nargs="+", required=True, help="One or more GAIA project IDs")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Analyze and print QA report without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Create GAIA checkpoint and write calibrated Pre-Mix")
    parser.add_argument("--recrop", action="store_true", help="Re-run conservative live-session-cropper boundaries first")
    parser.add_argument("--reference", type=str, nargs="*", default=None, help="Optional reference mix file(s) or glob(s)")
    parser.add_argument("--inspect-song", type=str, default=None, help="Print full per-track & 7-band breakdown for matching song")
    parser.add_argument("--qa-out", type=str, default=None, help="Optional JSON path to save numeric QA report")
    args = parser.parse_args()

    ref_profile = load_reference_profile(args.reference)
    reports = []
    with database.SessionLocal() as db:
        for pid in args.project_id:
            rep = calibrate_project_premix(
                db, pid, recrop=bool(args.recrop), apply_changes=bool(args.apply), ref_profile=ref_profile,
            )
            reports.append(rep)
            print_qa_report(rep, inspect_song=args.inspect_song)

    if args.qa_out:
        out_p = pathlib.Path(args.qa_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps({"projects": reports}, indent=2))
        print(f"\nSaved full QA JSON -> {out_p}")


if __name__ == "__main__":
    main()
