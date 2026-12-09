#!/usr/bin/env python3
"""Analyze all 51 compacted Vault 3 field recording projects using native C++ DSP renders,
curate hybrid non-destructive SIN snapshots (tight one-shots, dynamic phrases, and clean beds),
assign acoustic tags/BPM/key, and enrich generic timestamped project titles."""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from scipy import signal

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.shared_dsp import resolve_and_render_graph  # noqa: E402
from ermes.py.snapshot import SNAPSHOT_FORMAT, SNAPSHOT_VERSION, validate_snapshot  # noqa: E402
from gaia import crud, database, models, portable_vaults, project_manifest, project_service  # noqa: E402
from gaia.editor import checkpoints, session_service  # noqa: E402

VAULT_ID = 3
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MAJOR_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])

# Curated semantic title enrichments ONLY for generic 'YYMMDD_HHMMSS edits' projects
# derived strictly from verified mixdown stem names, session context, and C++ DSP profiles.
TITLE_ENRICHMENTS: dict[int, tuple[str, list[str]]] = {
    16756: ("260720_192600 dog breathing", ["Field Recording", "Animal", "Foley", "Breath", "Voice"]),
    16757: ("260720_194554 park-kids-01", ["Field Recording", "Ambience", "Urban", "Voice"]),
    16758: ("260721_194513 sparse-events", ["Field Recording", "Ambience", "Foley"]),
    16759: ("260727_004951 tonal-phrases", ["Field Recording", "Acoustic", "Tonal", "Melodic"]),
    16760: ("260728_220329 sparse-calls", ["Field Recording", "Nature", "Ambience", "Tonal"]),
    16761: ("260730_195618 mixed-ambience", ["Field Recording", "Nature", "Ambience"]),
    16762: ("260730_195949 sparse-ambience", ["Field Recording", "Nature", "Ambience"]),
    16763: ("260731_113111 nature-bed", ["Field Recording", "Nature", "Ambience", "Loop"]),
    16764: ("260731_114054 warm-events", ["Field Recording", "Nature", "Foley"]),
    16765: ("260804_052528 sparse-tonal", ["Field Recording", "Nature", "Tonal", "One-Shot"]),
    16766: ("260804_052647 dawn-ambience", ["Field Recording", "Nature", "Ambience"]),
    16767: ("260816_152717 foley-bursts", ["Field Recording", "Foley", "Percussion", "Noise Texture"]),
    16769: ("260816_160234 rain-texture", ["Field Recording", "Nature", "Rain", "Ambience", "Loop"]),
    16770: ("260816_165645 field-events", ["Field Recording", "Nature", "Foley"]),
    16771: ("260816_170420 crisp-foley", ["Field Recording", "Foley", "One-Shot", "Percussion"]),
    16775: ("260816_172017 crisp-texture", ["Field Recording", "Nature", "Noise Texture", "Loop"]),
    16776: ("260816_173351 sparse-field", ["Field Recording", "Nature", "Ambience"]),
    16777: ("260816_174237 airy-ambience", ["Field Recording", "Nature", "Ambience", "Loop"]),
    16778: ("260817_150229 crisp-hits", ["Field Recording", "Foley", "Percussion", "One-Shot"]),
    16779: ("260817_150404 foley-hits", ["Field Recording", "Foley", "Percussion", "One-Shot"]),
    16780: ("260817_225116 fire-crackle", ["Field Recording", "Nature", "Fire", "Ambience", "Loop"]),
    16781: ("260817_225352 fire-bed", ["Field Recording", "Nature", "Fire", "Ambience", "Loop"]),
    16782: ("260817_225447 fire-warm", ["Field Recording", "Nature", "Fire", "Ambience"]),
    16783: ("260817_225524 fire-embers", ["Field Recording", "Nature", "Fire", "Ambience", "Loop"]),
    16784: ("260817_225609 fire-taps", ["Field Recording", "Fire", "Percussion", "One-Shot"]),
    16785: ("260817_225830 warm-rumble", ["Field Recording", "Fire", "Ambience", "Texture"]),
    16786: ("260817_225857 low-perc-hits", ["Field Recording", "Fire", "Percussion", "One-Shot"]),
}


def tags_for_named_project(pname: str, prof: dict[str, Any]) -> list[str]:
    low = pname.lower()
    tags = ["Field Recording"]
    if any(k in low for k in ("cicada", "bird", "forest", "rain", "tree", "fire", "rocks")):
        tags.append("Nature")
    if "cicada" in low:
        tags.extend(["Insects", "Ambience", "Loop"])
    if "bird" in low:
        tags.extend(["Birds", "Ambience"])
    if "rain" in low:
        tags.extend(["Rain", "Ambience", "Loop"])
    if "fire" in low:
        tags.extend(["Fire", "Ambience"])
    if "park" in low or "road" in low or "truck" in low:
        tags.extend(["Urban", "Ambience"])
    if "kid" in low:
        tags.append("Voice")
    if "truck" in low:
        tags.append("Vehicle")
    if "trumpet" in low or "massi" in low:
        tags.extend(["Acoustic", "Tonal", "Melodic"])
    if "trumpet" in low:
        tags.append("Brass")
    if any(k in low for k in ("footstep", "leaf", "hit", "perc", "snare", "rock")):
        tags.extend(["Foley", "Percussion", "One-Shot"])
    if "snare" in low:
        tags.append("Snare")
    if prof.get("duty", 0) >= 0.75 and "Ambience" not in tags:
        tags.append("Ambience")
    if prof.get("bpm"):
        tags.append("Rhythmic")
    return list(dict.fromkeys(tags))


def estimate_tempo_and_key(audio: np.ndarray, sr: int, valid_frames: np.ndarray | None = None) -> tuple[float | None, str | None]:
    """Estimate smoothed tempo BPM (if periodic rhythm exists) and Krumhansl key (if genuinely harmonic)."""
    mono = np.mean(audio, axis=0) if audio.ndim > 1 else audio
    n = mono.shape[0]
    if n < sr * 3:
        return None, None

    # 1. 9-tap smoothed onset envelope at 100 Hz (10ms) for robust humanized tempo autocorrelation
    hop = max(128, int(round(0.010 * sr)))
    nf = n // hop
    frames = mono[: nf * hop].reshape(nf, hop)
    spec = np.abs(np.fft.rfft(frames * np.hanning(hop)[None, :], axis=1))
    hi = np.sum(spec[:, 2:], axis=1) + 1e-9
    onset = np.maximum(0.0, np.diff(np.log1p(hi * 100.0), prepend=0.0))
    kern = np.array([0.1, 0.25, 0.5, 0.85, 1.0, 0.85, 0.5, 0.25, 0.1])
    onset_s = np.convolve(onset, kern / np.sum(kern), mode="same")

    bpm: float | None = None
    if nf >= 800:
        oc = onset_s - np.mean(onset_s)
        std = float(np.std(oc))
        if std > 1e-5:
            ac = np.correlate(oc, oc, mode="full")[nf - 1 :]
            ac /= (ac[0] + 1e-12)
            fps = sr / float(hop)
            l_min = int(round(fps * 60.0 / 165.0))
            l_max = min(nf - 1, int(round(fps * 60.0 / 70.0)))
            if l_max > l_min + 5:
                seg = ac[l_min : l_max + 1]
                best = int(np.argmax(seg))
                peak_r = float(seg[best])
                raw_lag = l_min + best
                half_lag = max(1, raw_lag // 2)
                dbl_lag = min(nf - 4, raw_lag * 2)
                half_max = float(np.max(ac[max(1, half_lag - 3) : min(nf, half_lag + 4)]))
                dbl_max = float(np.max(ac[max(1, dbl_lag - 4) : min(nf, dbl_lag + 5)])) if dbl_lag < nf - 1 else 0.0
                harm_support = max(half_max, dbl_max)
                if peak_r >= 0.20 and harm_support >= 0.16:
                    cand_bpm = 60.0 * fps / raw_lag
                    if cand_bpm < 78.0:
                        cand_bpm *= 2.0
                    elif cand_bpm > 158.0:
                        cand_bpm *= 0.5
                    bpm = round(cand_bpm, 1)

    # 2. Tonal key detection ONLY when recording shows true harmonic narrowband partials (150..2600 Hz)
    key_str: str | None = None
    win = 4096
    step = 4096
    nw = max(1, (n - win) // step)
    if nw >= 1:
        sample_w = min(nw, 64)
        idxs = np.linspace(0, nw - 1, sample_w, dtype=int)
        hann = np.hanning(win).astype(np.float32)
        freqs = np.fft.rfftfreq(win, 1.0 / sr)
        band = (freqs >= 150.0) & (freqs <= 2600.0)
        f_b = freqs[band]
        midi_bins = np.round(69.0 + 12.0 * np.log2(f_b / 440.0)).astype(int) % 12

        chroma = np.zeros(12, dtype=np.float64)
        pk_med_ratios = []
        rms_all = np.array([float(np.sqrt(np.mean(mono[i * step : i * step + win] ** 2))) for i in idxs])
        rms_thr = max(1e-4, float(np.percentile(rms_all, 65)))
        for idx_pos, i in enumerate(idxs):
            if rms_all[idx_pos] < rms_thr:
                continue
            seg = mono[i * step : i * step + win]
            pwr = (np.abs(np.fft.rfft(seg * hann))[band]) ** 2
            pk_med = float(np.max(pwr) / (np.median(pwr) + 1e-12))
            pk_med_ratios.append(pk_med)
            if pk_med >= 500.0:
                for pc in range(12):
                    chroma[pc] += float(np.sum(pwr[midi_bins == pc]))

        if pk_med_ratios and float(np.percentile(pk_med_ratios, 75)) >= 10000.0 and np.sum(chroma) > 0:
            chroma_n = chroma / (np.linalg.norm(chroma) + 1e-12)
            if float(np.max(chroma_n) / (np.min(chroma_n) + 1e-9)) >= 2.8:
                best_corr = -1.0
                best_key = None
                for shift in range(12):
                    maj_r = float(np.corrcoef(chroma_n, np.roll(MAJOR_PROFILE, shift))[0, 1])
                    min_r = float(np.corrcoef(chroma_n, np.roll(MINOR_PROFILE, shift))[0, 1])
                    if maj_r > best_corr:
                        best_corr = maj_r
                        best_key = f"{NOTE_NAMES[shift]} Major"
                    if min_r > best_corr:
                        best_corr = min_r
                        best_key = f"{NOTE_NAMES[shift]} Minor"
                if best_corr >= 0.62:
                    key_str = best_key

    return bpm, key_str


def spectral_tag_descriptor(cent_hz: float, flat: float, lo_mid_ratio: float) -> str:
    if flat >= 0.25:
        if cent_hz >= 3800:
            return "Crisp Brittle"
        if cent_hz >= 1800:
            return "Textured Air"
        return "Warm Wash"
    if flat < 0.035:
        if cent_hz < 550:
            return "Deep Tonal"
        if cent_hz < 1600:
            return "Mid Tonal"
        return "Bright Tonal"
    if lo_mid_ratio > 3.5 or cent_hz < 650:
        return "Deep Punchy"
    if cent_hz >= 2800:
        return "Crisp High"
    return "Balanced Mid"


def snap_zero_crossing(mono: np.ndarray, idx: int, search_samples: int = 240) -> int:
    n = mono.shape[0]
    lo = max(1, idx - search_samples)
    hi = min(n - 1, idx + search_samples)
    if hi <= lo:
        return max(0, min(n, idx))
    seg = mono[lo:hi]
    zc = np.where((seg[:-1] <= 0) & (seg[1:] > 0) | (seg[:-1] >= 0) & (seg[1:] < 0))[0]
    if zc.size > 0:
        cands = lo + zc
        best = int(cands[np.argmin(np.abs(cands - idx))])
        return best
    # Fallback: minimum absolute amplitude
    return int(lo + np.argmin(np.abs(seg)))


def segment_content_cuts(
    audio: np.ndarray,
    sr: int,
    proj_name: str,
    hint: str | None,
    *,
    is_nan_tail: bool = False,
    valid_sec_limit: float | None = None,
) -> dict[str, Any]:
    """Analyze calibrated audio (10ms resolution) and extract curated hybrid cuts:
    - Tight onset-aligned one-shots/hits (0.25-3.2s)
    - Cohesive phrases / dynamic events (1.8-16.0s)
    - Clean continuous ambient beds / textures (8.0-36.0s)
    """
    mono = np.mean(audio, axis=0) if audio.ndim > 1 else audio
    n = mono.shape[0]
    dur = n / float(sr)
    if valid_sec_limit is not None:
        dur = min(dur, float(valid_sec_limit))
        n = int(round(dur * sr))
        mono = mono[:n]

    hop = max(128, int(round(0.010 * sr)))  # 10 ms (100 Hz)
    nf = max(10, n // hop)
    frames = mono[: nf * hop].reshape(nf, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-18)
    rms_db = 20.0 * np.log10(np.maximum(1e-6, rms))

    win = np.hanning(hop).astype(np.float32)
    pwr = (np.abs(np.fft.rfft(frames * win[None, :], axis=1)) + 1e-12) ** 2
    freqs = np.fft.rfftfreq(hop, 1.0 / sr)
    f_sub = (freqs >= 20) & (freqs < 85)
    f_lo = (freqs >= 85) & (freqs < 350)
    f_mid = (freqs >= 350) & (freqs < 2200)
    f_hi = (freqs >= 2200) & (freqs < 14000)

    e_tot = np.sum(pwr, axis=1) + 1e-12
    e_sub = np.sum(pwr[:, f_sub], axis=1) + 1e-12
    e_lo = np.sum(pwr[:, f_lo], axis=1) + 1e-12
    e_mid = np.sum(pwr[:, f_mid], axis=1) + 1e-12
    e_hi = np.sum(pwr[:, f_hi], axis=1) + 1e-12

    cent = np.sum(pwr * freqs[None, :], axis=1) / e_tot
    flat_band = (freqs >= 150) & (freqs < 12000)
    flat = np.exp(np.mean(np.log(pwr[:, flat_band] + 1e-18), axis=1)) / (np.mean(pwr[:, flat_band], axis=1) + 1e-18)

    # Handling bump / DC pop detector: ultra-heavy sub (<85Hz) relative to >350Hz, or <30ms DC click pop
    sub_excess_db = 10.0 * np.log10(e_sub / (e_mid + e_hi))
    is_bump = (sub_excess_db > 10.5) & (cent < 140.0)

    p15, p50, p80, p95 = np.percentile(rms_db, [15, 50, 80, 95])
    noise_floor = float(p15)
    dyn_span = float(p95 - float(np.percentile(rms_db, 25)))
    duty = float(np.mean(rms_db >= float(p95) - 14.0))

    # High-band log energy flux for crisp onset picking (>150Hz)
    e_150p = e_lo + e_mid + e_hi
    log_e = 10.0 * np.log10(e_150p + 1e-12)
    # Local 0.8s background median baseline (exclude brief transients)
    k_med = min(nf | 1, 81)
    if k_med >= 5:
        # fast sliding percentile approx via rolling mean on clipped
        pad = k_med // 2
        med_base = signal.medfilt(log_e.astype(np.float64), kernel_size=k_med)
    else:
        med_base = np.full_like(log_e, np.median(log_e))
    prom_db = log_e - med_base
    flux = np.maximum(0.0, np.diff(log_e, prepend=log_e[0]))

    candidates: list[dict[str, Any]] = []

    # ---------------------------------------------------------
    # TIER 1: Isolated One-Shots / Short Transients (0.25-3.2s)
    # ---------------------------------------------------------
    # On steady continuous beds (duty >= 0.85), only pick strongly protruding standout hits;
    # on short single passing sweeps (dur <= 12s & <5 onsets), skip redundant sub-shots.
    pk_height = max(9.0 if duty >= 0.85 else 5.5, float(np.percentile(prom_db, 85)))
    min_dist = int(0.35 / 0.010)
    pk_frames, _ = signal.find_peaks(prom_db, height=pk_height, distance=min_dist, prominence=3.8)

    shot_cands: list[dict[str, Any]] = []
    if dur <= 12.0 and len(pk_frames) <= 3:
        pk_frames = np.array([], dtype=int)
    for pf in pk_frames:
        if pf < 2 or pf > nf - 5:
            continue
        pk_level = float(rms_db[pf])
        if pk_level < max(-36.0, float(p95) - 22.0) or pk_level < noise_floor + 6.5:
            continue
        # Reject isolated DC/mic-plug thumps or pure sub-85Hz handling bumps
        win_lo = max(0, pf - 2)
        win_hi = min(nf, pf + 8)
        if float(np.mean(is_bump[win_lo:win_hi])) > 0.5:
            continue
        # Also reject single <30ms DC spikes whose neighbors are both -18dB dead silent (e.g. switch pop)
        neigh_max = max(float(np.max(rms_db[max(0, pf - 6) : max(1, pf - 2)])), float(np.max(rms_db[min(nf - 1, pf + 3) : min(nf, pf + 8)])))
        if (pk_level - neigh_max) > 22.0 and float(sub_excess_db[pf]) > 6.0 and dur > 20.0:
            continue

        # Refine start: walk left up to 0.25s where level drops before attack
        s_fr = pf
        target_start_lvl = max(noise_floor + 4.0, pk_level - 18.0)
        for k in range(pf, max(0, pf - 25), -1):
            if float(rms_db[k]) <= target_start_lvl:
                s_fr = k
                break
            s_fr = k
        # Step back 20ms pre-attack cushion
        s_fr = max(0, s_fr - 2)

        # Refine end: follow decay up to 3.2s until level falls -20dB below peak or hits next strong onset
        decay_lvl = max(noise_floor + 3.5, pk_level - 20.0)
        e_fr = min(nf - 1, pf + 35)  # minimum 0.35s tail unless strong onset hits earlier
        next_onset = next((int(p2) for p2 in pk_frames if p2 > pf + 15), nf - 1)
        max_e = min(nf - 1, s_fr + 320, max(s_fr + 28, next_onset - 3))
        consec_quiet = 0
        for k in range(pf + 4, max_e + 1):
            if float(rms_db[k]) <= decay_lvl:
                consec_quiet += 1
                if consec_quiet >= 6:
                    e_fr = k
                    break
            else:
                consec_quiet = 0
                e_fr = k
        e_fr = max(s_fr + 25, min(max_e, e_fr + 3))

        s_samp = snap_zero_crossing(mono, s_fr * hop)
        e_samp = snap_zero_crossing(mono, e_fr * hop)
        t0 = s_samp / float(sr)
        t1 = e_samp / float(sr)
        if t1 - t0 < 0.24:
            continue

        seg_cent = float(np.median(cent[pf : min(nf, pf + 8)]))
        seg_flat = float(np.median(flat[pf : min(nf, pf + 8)]))
        seg_lm = float(np.mean(10.0 * np.log10(e_lo[pf : pf + 4] / (e_mid[pf : pf + 4] + 1e-12))))
        sharpness = float(prom_db[pf])
        snr_score = pk_level - max(noise_floor, float(med_base[pf]) - 20.0)
        score = sharpness * 1.4 + (pk_level - float(p95)) * 0.8 + snr_score * 0.5
        if duty > 0.85:
            score *= 0.6  # Continuous beds prefer fewer/stronger standout one-shots

        shot_cands.append({
            "kind": "shot",
            "t0": round(t0, 3),
            "t1": round(t1, 3),
            "dur": round(t1 - t0, 2),
            "score": round(score, 2),
            "cent_hz": seg_cent,
            "flat": seg_flat,
            "lo_mid": seg_lm,
            "peak_db": pk_level,
        })

    # Diversify selected one-shots across timeline and brightness
    shot_cands.sort(key=lambda x: -x["score"])
    selected_shots: list[dict[str, Any]] = []
    min_sep = max(1.0, dur / 24.0)
    for sc in shot_cands:
        if any(abs(sc["t0"] - ex["t0"]) < min_sep or (sc["t0"] < ex["t1"] and sc["t1"] > ex["t0"]) for ex in selected_shots):
            continue
        selected_shots.append(sc)
        max_shots = 5 if duty < 0.55 else (3 if dur >= 30.0 else 2)
        if len(selected_shots) >= max_shots:
            break
    candidates.extend(selected_shots)

    # ---------------------------------------------------------
    # TIER 2: Contiguous Phrases / Dynamic Events (1.8-16.0s)
    # ---------------------------------------------------------
    if duty < 0.78 or dyn_span >= 14.0:
        smooth_rms = signal.savgol_filter(rms_db.astype(np.float64), window_length=min(nf | 1, 21), polyorder=2) if nf >= 25 else rms_db
        act_on = max(noise_floor + 8.0, float(p95) - 13.0)
        act_off = max(noise_floor + 4.5, act_on - 5.0)
        active = np.zeros(nf, dtype=bool)
        state_on = False
        for k in range(nf):
            if not state_on and smooth_rms[k] >= act_on and not is_bump[k]:
                state_on = True
            elif state_on and smooth_rms[k] < act_off:
                state_on = False
            active[k] = state_on

        # Bridge pauses < 0.75s (75 frames)
        gap_close = 75
        raw_regions: list[tuple[int, int]] = []
        i = 0
        while i < nf:
            if active[i]:
                j = i
                while j < nf:
                    if active[j]:
                        j += 1
                    else:
                        look = min(nf, j + gap_close)
                        if np.any(active[j:look]):
                            nxt = j + int(np.argmax(active[j:look]))
                            j = nxt + 1
                        else:
                            break
                raw_regions.append((i, j))
                i = j + 1
            else:
                i += 1

        phrase_cands: list[dict[str, Any]] = []
        for r0, r1 in raw_regions:
            t0 = max(0.0, r0 * 0.010 - 0.15)
            t1 = min(dur, r1 * 0.010 + 0.35)
            pdur = t1 - t0
            if pdur < 1.8:
                continue
            # Split extra-long continuous regions (>18s) cleanly into peak-centered 14s window
            if pdur > 18.0:
                sub_win = 1400  # 14s
                best_k = r0
                best_e = -999.0
                for k in range(r0, max(r0 + 1, r1 - sub_win + 1), 100):
                    e = float(np.mean(rms_db[k : k + sub_win]) - 3.0 * np.mean(is_bump[k : k + sub_win]))
                    if e > best_e:
                        best_e = e
                        best_k = k
                t0 = max(0.0, best_k * 0.010 - 0.10)
                t1 = min(dur, (best_k + sub_win) * 0.010 + 0.20)
                pdur = t1 - t0
            seg_slice = slice(max(0, int(t0 * 100)), min(nf, int(t1 * 100)))
            bump_frac = float(np.mean(is_bump[seg_slice]))
            if bump_frac > 0.35:
                continue
            s_samp = snap_zero_crossing(mono, int(round(t0 * sr)))
            e_samp = snap_zero_crossing(mono, int(round(t1 * sr)))
            t0 = s_samp / float(sr)
            t1 = e_samp / float(sr)
            mean_e = float(np.mean(rms_db[seg_slice]))
            score = mean_e - 8.0 * bump_frac + min(8.0, (t1 - t0) * 0.4)
            phrase_cands.append({
                "kind": "phrase",
                "t0": round(t0, 3),
                "t1": round(t1, 3),
                "dur": round(t1 - t0, 2),
                "score": round(score, 2),
                "cent_hz": float(np.median(cent[seg_slice])),
                "flat": float(np.median(flat[seg_slice])),
                "lo_mid": float(np.mean(10.0 * np.log10(e_lo[seg_slice] / (e_mid[seg_slice] + 1e-12)))),
                "mean_db": mean_e,
            })

        phrase_cands.sort(key=lambda x: -x["score"])
        sel_phrases: list[dict[str, Any]] = []
        for pc in phrase_cands:
            if any(min(pc["t1"], ex["t1"]) - max(pc["t0"], ex["t0"]) > 0.35 * min(pc["dur"], ex["dur"]) for ex in sel_phrases):
                continue
            sel_phrases.append(pc)
            if len(sel_phrases) >= 3:
                break
        candidates.extend(sel_phrases)

    # ---------------------------------------------------------
    # TIER 3: Clean Continuous Beds / Ambient Loops (6.0-36.0s)
    # ---------------------------------------------------------
    if dur >= 7.5 and (duty >= 0.42 or len(candidates) < 2):
        bed_len_s = 16.0 if dur >= 45.0 else (10.0 if dur >= 16.0 else max(6.0, dur * 0.72))
        w_fr = min(nf - 2, int(round(bed_len_s * 100)))
        step_fr = max(50, w_fr // 6)
        bed_cands: list[dict[str, Any]] = []
        for s_fr in range(0, max(1, nf - w_fr + 1), step_fr):
            sl = slice(s_fr, s_fr + w_fr)
            seg_rms = rms_db[sl]
            b_mean = float(np.mean(seg_rms))
            b_std = float(np.std(seg_rms))
            b_bump = float(np.mean(is_bump[sl]))
            if b_mean < float(p95) - 18.0 or b_bump > 0.25:
                continue
            s_samp = snap_zero_crossing(mono, s_fr * hop)
            e_samp = snap_zero_crossing(mono, (s_fr + w_fr) * hop)
            t0 = s_samp / float(sr)
            t1 = e_samp / float(sr)
            bed_cands.append({
                "kind": "bed",
                "t0": round(t0, 3),
                "t1": round(t1, 3),
                "dur": round(t1 - t0, 2),
                "mean_db": b_mean,
                "std_db": b_std,
                "bump": b_bump,
                "smooth_score": round(b_mean - 1.2 * b_std - 18.0 * b_bump, 2),
                "active_score": round(b_mean + float(np.mean(flux[sl])) * 2.5 - 15.0 * b_bump, 2),
                "cent_hz": float(np.median(cent[sl])),
                "flat": float(np.median(flat[sl])),
                "lo_mid": float(np.mean(10.0 * np.log10(e_lo[sl] / (e_mid[sl] + 1e-12)))),
            })

                    # Prefer beds that don't duplicate already selected long phrases (>= 75% overlap)
        non_phrase_beds = [
            b for b in bed_cands
            if not any(min(b["t1"], ph["t1"]) - max(b["t0"], ph["t0"]) >= 0.70 * min(b["dur"], ph["dur"]) for ph in candidates if ph["kind"] == "phrase")
        ]
        pool_beds = non_phrase_beds if non_phrase_beds else bed_cands

        sel_beds: list[dict[str, Any]] = []
        if pool_beds:
            # Best steady/calm loop candidate
            steady_best = max(pool_beds, key=lambda b: b["smooth_score"])
            steady_best_copy = dict(steady_best, subkind="steady")
            sel_beds.append(steady_best_copy)
            # Best active/dense contrast bed non-overlapping
            if dur >= bed_len_s * 1.9:
                non_ov = [b for b in pool_beds if min(b["t1"], steady_best["t1"]) - max(b["t0"], steady_best["t0"]) < 0.25 * b["dur"]]
                if non_ov:
                    active_best = max(non_ov, key=lambda b: b["active_score"])
                    sel_beds.append(dict(active_best, subkind="active"))
                    # Also pick mid/late timeline contrast bed on very long takes >= 90s
                    if dur >= 90.0:
                        rem = [
                            b for b in non_ov
                            if min(b["t1"], active_best["t1"]) - max(b["t0"], active_best["t0"]) < 0.25 * b["dur"]
                            and min(b["t1"], steady_best["t1"]) - max(b["t0"], steady_best["t0"]) < 0.25 * b["dur"]
                        ]
                        if rem:
                            late_best = max(rem, key=lambda b: b["smooth_score"])
                            sel_beds.append(dict(late_best, subkind="alt"))
        candidates.extend(sel_beds)

    # Guarantee at least 1 clean main-body snapshot if ultra-short or fallback
    if not candidates:
        t0 = round(min(0.25, dur * 0.05), 3)
        t1 = round(max(t0 + 0.5, dur - min(0.25, dur * 0.05)), 3)
        candidates.append({
            "kind": "bed",
            "subkind": "clean",
            "t0": t0,
            "t1": t1,
            "dur": round(t1 - t0, 2),
            "cent_hz": float(np.median(cent)),
            "flat": float(np.median(flat)),
            "lo_mid": 0.0,
        })

    # Final ordering & cap (max 8 snapshots per project)
    shots = sorted([c for c in candidates if c["kind"] == "shot"], key=lambda x: x["t0"])
    phrases = sorted([c for c in candidates if c["kind"] == "phrase"], key=lambda x: x["t0"])
    beds = sorted([c for c in candidates if c["kind"] == "bed"], key=lambda x: x["t0"])

    curated: list[dict[str, Any]] = []
    # Keep balanced curated mix <= 8
    curated.extend(beds[:3])
    for ph in phrases:
        if len(curated) < 8:
            curated.append(ph)
    for sh in shots:
        if len(curated) < 8:
            curated.append(sh)
    curated.sort(key=lambda c: (c["t0"], c["t1"]))

    return {
        "dur_valid": round(dur, 2),
        "duty": round(duty, 2),
        "dyn_span": round(dyn_span, 1),
        "cuts": curated,
    }


def make_snapshot_label(idx: int, cut: dict[str, Any], topic: str) -> str:
    desc = spectral_tag_descriptor(cut["cent_hz"], cut["flat"], cut.get("lo_mid", 0.0))
    dur_s = f"{cut['dur']:.1f}s"
    kind = cut["kind"]
    if kind == "shot":
        noun = "Hit" if cut.get("cent_hz", 1000) < 2800 else "Snap/Click"
        return f"Shot {idx}: {desc} {noun} ({dur_s})"
    if kind == "phrase":
        # Avoid word stutter like "Mid Tonal Tonal Phrases"
        clean_topic = " ".join(w for w in topic.split() if w.lower() not in desc.lower().split()) or topic
        return f"Phrase {idx}: {desc} {clean_topic} ({dur_s})"
    sub = cut.get("subkind", "steady")
    tag = "Active Bed" if sub == "active" else ("Alt Texture" if sub == "alt" else "Steady Bed")
    return f"Bed {idx}: {desc} {tag} ({dur_s})"


def build_topic_hint(pname: str, enriched_name: str | None) -> str:
    ref = enriched_name or pname
    # Drop leading YYMMDD_HHMMSS timestamp and trailing ' edits'
    s = re.sub(r"^\d{6}_\d{6}\s*", "", ref).strip()
    s = re.sub(r"\s+edits$", "", s, flags=re.I).strip()
    s = re.sub(r"\s*[-_]\s*di\s*[-_]\s*carlo$", "", s, flags=re.I).strip()
    s = re.sub(r"[_ ]+0$", "", s).strip()
    if not s:
        return "Event"
    low = s.lower()
    if "hits and leafs" in low:
        return "Hits & Leafs"
    if "rhythm and rocks" in low:
        return "Rock Rhythm"
    words = [w for w in re.split(r"[-_\s]+", s) if w]
    return " ".join(w.capitalize() for w in words[:3])


def cuts_to_sin_snapshots(
    graph: dict[str, Any],
    sample_durations: dict[str, float],
    cuts: list[dict[str, Any]],
    pname: str,
    enriched_name: str | None,
    *,
    is_nan_tail: bool,
) -> list[dict[str, Any]]:
    topic = build_topic_hint(pname, enriched_name)
    snapshots: list[dict[str, Any]] = []
    max_crop = 0.40 if is_nan_tail else 1.0  # Keep 260804_052647 strictly < 159.06s valid boundary

    sample_nodes = [n for n in graph.get("nodes", []) if n.get("type") == "sample"]
    shot_i = phrase_i = bed_i = 0

    for seq, cut in enumerate(cuts, start=1):
        if cut["kind"] == "shot":
            shot_i += 1
            lbl = make_snapshot_label(shot_i, cut, topic)
        elif cut["kind"] == "phrase":
            phrase_i += 1
            lbl = make_snapshot_label(phrase_i, cut, topic)
        else:
            bed_i += 1
            lbl = make_snapshot_label(bed_i, cut, topic)

        overrides: dict[str, dict[str, Any]] = {}
        for sn in sample_nodes:
            nid = sn["id"]
            raw_dur = sample_durations.get(nid) or max(cut["t1"], 1.0)
            c0 = round(max(0.0, min(max_crop - 0.0005, cut["t0"] / raw_dur)), 6)
            c1 = round(max(c0 + 0.0005, min(max_crop, cut["t1"] / raw_dur)), 6)
            overrides[nid] = {"crop_start": c0, "crop_end": c1}

        snap = {
            "format": SNAPSHOT_FORMAT,
            "version": SNAPSHOT_VERSION,
            "id": f"cut-{seq:02d}-{cut['kind']}",
            "label": lbl,
            "root": graph.get("output", "master"),
            "overrides": overrides,
            "meta": {
                "kind": cut["kind"],
                "start_sec": cut["t0"],
                "end_sec": cut["t1"],
                "duration_sec": cut["dur"],
                "cent_hz": round(cut["cent_hz"]),
                "flatness": round(cut["flat"], 3),
                "analyzer": "vault3-content-v1",
            },
        }
        ok, errs = validate_snapshot(graph, snap)
        if not ok:
            raise ValueError(f"Invalid snapshot for {pname}: {errs}")
        snapshots.append(snap)
    return snapshots


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--proj-ids", type=int, nargs="*", default=None)
    args = parser.parse_args()
    if not args.dry_run and not args.apply:
        args.dry_run = True

    profs_by_pid = {
        int(d["proj_id"]): d
        for d in json.loads((_ROOT / "scratch" / "vault3_acoustic_profiles.json").read_text(encoding="utf-8"))
    }

    db = database.SessionLocal()
    try:
        portable_vaults.ensure_vault_online(db, VAULT_ID)
        q = (
            db.query(models.ProjectItem)
            .filter(models.ProjectItem.vault_id == VAULT_ID, models.ProjectItem.type == "project")
            .order_by(models.ProjectItem.id)
        )
        projs = q.all()
        if args.proj_ids:
            pset = set(args.proj_ids)
            projs = [p for p in projs if p.id in pset]

        report: list[dict[str, Any]] = []
        print(f"Analyzing & cutting {len(projs)} projects (apply={args.apply})...", flush=True)

        for p in projs:
            pid = int(p.id)
            p_path = Path(p.absolute_path)
            pname = p_path.name
            is_nan = "260804_052647" in pname
            mt = (
                db.query(models.FolderItem)
                .filter(models.FolderItem.parent_id == pid, models.FolderItem.type == "zoom_h4")
                .first()
            )
            pj = json.loads((p_path / "project.json").read_text(encoding="utf-8"))
            sdata = copy.deepcopy(pj["session"]["data"])
            graph = sdata["graph"]

            # Measure true raw duration of every sample node from disk
            sample_durs: dict[str, float] = {}
            for sn in graph.get("nodes", []):
                if sn.get("type") == "sample":
                    fp = sn["properties"]["filepath"]
                    info = sf.info(fp)
                    sample_durs[sn["id"]] = float(info.frames) / float(info.samplerate)

            # Render calibrated master via native C++ libsin_dsp
            vgraph = copy.deepcopy(graph)
            if is_nan:
                for sn in vgraph.get("nodes", []):
                    if sn.get("type") == "sample":
                        sn["properties"]["crop_end"] = 0.40  # 156.0s finite valid prefix
            audio, sr, _ = resolve_and_render_graph(vgraph, sample_rate=48000)

            prof = profs_by_pid.get(pid, {})
            bpm, key_str = estimate_tempo_and_key(audio, sr)
            seg = segment_content_cuts(
                audio,
                sr,
                pname,
                prof.get("hint"),
                is_nan_tail=is_nan,
                valid_sec_limit=(156.0 if is_nan else None),
            )

            enriched_title, enriched_tags = TITLE_ENRICHMENTS.get(pid, (None, None))
            tags = list(enriched_tags) if enriched_tags else tags_for_named_project(pname, {**prof, "bpm": bpm})
            if bpm and "Rhythmic" not in tags:
                tags.append("Rhythmic")
            if key_str and "Tonal" not in tags:
                tags.append("Tonal")
            if any(c["kind"] == "shot" for c in seg["cuts"]) and "One-Shot" not in tags:
                tags.append("One-Shot")
            if any(c["kind"] == "bed" for c in seg["cuts"]) and "Loop" not in tags and prof.get("duty", 0) >= 0.70:
                tags.append("Loop")
            tags = list(dict.fromkeys(tags))

            snapshots = cuts_to_sin_snapshots(
                graph,
                sample_durs,
                seg["cuts"],
                pname,
                enriched_title,
                is_nan_tail=is_nan,
            )

            existing_proj_tags = [t.name for t in (getattr(p, "tags", None) or [])]
            merged_proj_tags = list(dict.fromkeys([*existing_proj_tags, *tags]))

            item_summary = {
                "proj_id": pid,
                "mt_id": int(mt.id) if mt else None,
                "old_title": pname,
                "new_title": enriched_title or pname,
                "bpm": bpm,
                "key": key_str,
                "tags": merged_proj_tags,
                "snapshot_count": len(snapshots),
                "snapshots": [{"id": s["id"], "label": s["label"], "meta": s["meta"]} for s in snapshots],
            }
            report.append(item_summary)

            title_disp = f"{pname} -> {enriched_title}" if enriched_title else pname
            print(
                f"P[{pid:5d}] {title_disp:52s} | cuts={len(snapshots)} bpm={str(bpm):5s} key={str(key_str):8s} tags={merged_proj_tags[:5]}",
                flush=True,
            )
            for snp in item_summary["snapshots"]:
                print(f"    - {snp['label']} [{snp['meta']['start_sec']:.2f}s..{snp['meta']['end_sec']:.2f}s]", flush=True)

            if args.apply:
                # 1. Checkpoint before updating project.json snapshots
                checkpoints.create_checkpoint(db, pid, label="Pre-cuts snapshot checkpoint")
                sdata["snapshots"] = snapshots
                sdata["active_snapshot_id"] = None
                session_service.save_project_session(db, pid, "sin", sdata)

                # 2. Apply clean acoustic tags to Project AND its nested ZoomH4Item (preserving existing tags)
                crud.set_item_tags(db, pid, merged_proj_tags, commit=True)
                if mt:
                    existing_mt_tags = [t.name for t in (getattr(mt, "tags", None) or [])]
                    crud.set_item_tags(db, mt.id, list(dict.fromkeys([*existing_mt_tags, *tags])), commit=False)
                    if bpm is not None:
                        mt.bpm = int(round(bpm))
                    if key_str is not None:
                        mt.key = key_str
                    db.commit()

                # 3. Enrich generic 'YYMMDD_HHMMSS edits' project titles via rename_project (refused if external refs exist)
                if enriched_title and enriched_title != pname:
                    ext_ref = (
                        db.query(models.ItemReference)
                        .filter(
                            models.ItemReference.to_item_id == pid,
                            models.ItemReference.context_id != pid,
                        )
                        .first()
                    )
                    if not ext_ref:
                        project_service.rename_project(db, pid, enriched_title)
                        # Sync sample filepaths in project.json after folder rename
                        p_refreshed = db.query(models.ProjectItem).filter(models.ProjectItem.id == pid).first()
                        env_after = project_manifest.read_project_session(p_refreshed)
                        sd_after = copy.deepcopy(env_after["data"])
                        for node in sd_after["graph"].get("nodes", []):
                            if node.get("type") == "sample":
                                ir = crud.get_item(db, int(node["properties"]["asset_ref"]))
                                if ir:
                                    node["properties"]["filepath"] = Path(ir.absolute_path).resolve().as_posix()
                        session_service.save_project_session(db, pid, "sin", sd_after)

        if args.apply:
            portable_vaults.sync_after_mutation(db, VAULT_ID)

        out_path = _ROOT / "scratch" / "vault3_cuts_plan.json"
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nPlan written to {out_path} ({len(report)} projects, total cuts={sum(r['snapshot_count'] for r in report)})")
    finally:
        db.close()


if __name__ == "__main__":
    main()
