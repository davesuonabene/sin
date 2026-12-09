#!/usr/bin/env python3
"""Profile all 51 compacted Vault 3 projects via C++ libsin_dsp to inspect acoustic
content, transient patterns, steady textures, embedded hints, BPM/key, and anomalies."""

from __future__ import annotations

import copy
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import numpy as np
from scipy import signal

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.shared_dsp import resolve_and_render_graph  # noqa: E402

VAULT_ID = 3
KNOWN_MIXDOWN_HINTS = {
    "calm park", "busy park", "busy-park", "busy-park-with-kids-01",
    "busy-park-with-kids-02", "dog breathing",
}


def extract_mixdown_hint(stem_paths: list[str], proj_name: str) -> str | None:
    for fp in stem_paths:
        stem = Path(fp).stem
        # e.g. 260720_192600_dog breathing -> "dog breathing"
        m = re.match(r"^\d{6}_\d{6}_(.+)$", stem)
        if m:
            suffix = m.group(1).strip()
            if suffix.lower() not in {"tr1", "tr2", "tr3", "tr4", "trmic", "trlr"}:
                return suffix.replace("-", " ").replace("_", " ").strip()
    return None


def analyze_rendered_profile(audio: np.ndarray, sr: int) -> dict[str, Any]:
    """Compute 20ms frame acoustic features: RMS, spectral centroid, flatness, ZCR, onset, sub bumpiness, BPM."""
    if audio.size == 0 or sr <= 0:
        return {}
    mono = np.mean(audio, axis=0) if audio.ndim > 1 else audio
    n = mono.shape[0]
    dur = n / float(sr)

    hop = max(128, int(round(0.020 * sr)))  # 50 Hz frame rate (20ms)
    n_fr = n // hop
    if n_fr < 5:
        return {"dur": dur}

    frames = mono[: n_fr * hop].reshape(n_fr, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-18)
    rms_db = 20.0 * np.log10(np.maximum(1e-6, rms))

    # Spectral features via FFT on each 20ms Hann-windowed frame (vectorized)
    win = np.hanning(hop).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win[None, :], axis=1)) + 1e-12
    pwr = spec * spec
    freqs = np.fft.rfftfreq(hop, 1.0 / sr)

    sub_m = (freqs >= 20) & (freqs < 140)
    lo_m = (freqs >= 140) & (freqs < 400)
    mid_m = (freqs >= 400) & (freqs < 2200)
    hi_m = (freqs >= 2200) & (freqs < 14000)

    e_tot = np.sum(pwr, axis=1) + 1e-12
    e_sub = np.sum(pwr[:, sub_m], axis=1) + 1e-12
    e_lo = np.sum(pwr[:, lo_m], axis=1) + 1e-12
    e_mid = np.sum(pwr[:, mid_m], axis=1) + 1e-12
    e_hi = np.sum(pwr[:, hi_m], axis=1) + 1e-12

    centroid = np.sum(pwr * freqs[None, :], axis=1) / e_tot
    flatness = np.exp(np.mean(np.log(pwr[:, (freqs >= 150) & (freqs < 12000)]), axis=1)) / (
        np.mean(pwr[:, (freqs >= 150) & (freqs < 12000)], axis=1) + 1e-18
    )

    # High-band energy onset flux
    hi_db = 10.0 * np.log10(e_mid + e_hi)
    flux = np.maximum(0.0, np.diff(hi_db, prepend=hi_db[0]))

    p25, p50, p75, p95 = np.percentile(rms_db, [25, 50, 75, 95])
    act_mask = rms_db >= max(-45.0, float(p95) - 20.0)
    act_med_cent = float(np.median(centroid[act_mask])) if np.any(act_mask) else float(np.median(centroid))
    act_med_flat = float(np.median(flatness[act_mask])) if np.any(act_mask) else float(np.median(flatness))

    # Count isolated strong onset peaks (> +7 dB flux above rolling 1s baseline)
    flux_thr = max(4.5, float(np.percentile(flux, 85)) + 3.0)
    pk_idx, _ = signal.find_peaks(flux, height=flux_thr, distance=int(0.18 / 0.020))
    onset_rate = len(pk_idx) / max(1.0, dur)

    # Sub bump ratio (handling thumps where sub energy > mid+hi strongly)
    sub_ratio = 10.0 * np.log10(e_sub / (e_mid + e_hi))
    bump_frac = float(np.mean(sub_ratio[act_mask] > 3.0)) if np.any(act_mask) else 0.0

    # Duty cycle: fraction of time within 14dB of p95 vs transient spiky
    duty = float(np.mean(rms_db >= float(p95) - 14.0))

    # Tempo check via onset flux autocorrelation (70..165 BPM)
    fps = 1.0 / (hop / float(sr))
    bpm_est = None
    bpm_conf = 0.0
    if len(pk_idx) >= 6 and dur >= 6.0:
        f_c = flux - np.mean(flux)
        if np.std(f_c) > 1e-5:
            ac = np.correlate(f_c, f_c, mode="full")[len(f_c) - 1 :]
            ac /= (ac[0] + 1e-12)
            l_min = int(fps * 60.0 / 165.0)
            l_max = min(len(ac) - 1, int(fps * 60.0 / 70.0))
            if l_max > l_min + 2:
                best_lag = l_min + int(np.argmax(ac[l_min:l_max + 1]))
                bpm_conf = float(ac[best_lag])
                if bpm_conf >= 0.24:
                    bpm_est = round(60.0 * fps / best_lag, 1)

    return {
        "dur": round(dur, 1),
        "p25": round(float(p25), 1),
        "p50": round(float(p50), 1),
        "p95": round(float(p95), 1),
        "dyn_span": round(float(p95 - p25), 1),
        "duty": round(duty, 2),
        "onset_cnt": int(len(pk_idx)),
        "onset_rate": round(onset_rate, 2),
        "cent_hz": round(act_med_cent),
        "flat": round(act_med_flat, 3),
        "bump_frac": round(bump_frac, 2),
        "bpm": bpm_est,
        "bpm_conf": round(bpm_conf, 2),
        "sub_lo_mid_hi": [
            round(float(10.0 * np.log10(np.mean(e_sub) / np.mean(e_tot))), 1),
            round(float(10.0 * np.log10(np.mean(e_lo) / np.mean(e_tot))), 1),
            round(float(10.0 * np.log10(np.mean(e_mid) / np.mean(e_tot))), 1),
            round(float(10.0 * np.log10(np.mean(e_hi) / np.mean(e_tot))), 1),
        ],
    }


def main() -> None:
    c = sqlite3.connect(f"file:{_ROOT / 'gaia.db'}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    projs = [dict(r) for r in c.execute("SELECT id, absolute_path FROM items WHERE vault_id=? AND type='project' ORDER BY id", (VAULT_ID,))]

    profiles = []
    for p in projs:
        pid = int(p["id"])
        p_path = Path(p["absolute_path"])
        pname = p_path.name
        mt = c.execute("SELECT id, absolute_path FROM items WHERE parent_id=? AND type='zoom_h4'", (pid,)).fetchone()
        stems = [r["absolute_path"] for r in c.execute("SELECT absolute_path FROM items WHERE parent_id=?", (mt["id"],))] if mt else []
        hint = extract_mixdown_hint(stems, pname)

        pj = json.loads((p_path / "project.json").read_text(encoding="utf-8"))
        graph = pj["session"]["data"]["graph"]
        has_nan = "260804_052647" in pname
        vgraph = copy.deepcopy(graph)
        if has_nan:
            for n in vgraph["nodes"]:
                if n.get("type") == "sample":
                    n["properties"]["crop_end"] = 0.35

        audio, sr, _ = resolve_and_render_graph(vgraph, sample_rate=48000)
        prof = analyze_rendered_profile(audio, sr)
        prof.update({"proj_id": pid, "proj_name": pname, "mt_id": int(mt["id"]) if mt else None, "hint": hint, "has_nan": has_nan})
        profiles.append(prof)
        print(
            f"P[{pid:5d}] {pname:34s} | dur={prof.get('dur',0):6.1f}s duty={prof.get('duty',0):.2f} span={prof.get('dyn_span',0):4.1f} "
            f"onsets={prof.get('onset_cnt',0):4d}({prof.get('onset_rate',0):.2f}/s) cent={prof.get('cent_hz',0):5d}Hz flat={prof.get('flat',0):.3f} "
            f"bump={prof.get('bump_frac',0):.2f} bpm={str(prof.get('bpm')):5s}({prof.get('bpm_conf',0):.2f}) hint={hint}",
            flush=True,
        )

    out = _ROOT / "scratch" / "vault3_acoustic_profiles.json"
    out.write_text(json.dumps(profiles, indent=2), encoding="utf-8")
    print(f"\nSaved {len(profiles)} profiles to {out}")


if __name__ == "__main__":
    main()
