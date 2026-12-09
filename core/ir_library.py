"""GAIA-owned Impulse Response (IR) library, deterministic factory pack, and read-only SIN resolver.

Storage layout:
  - Default IRs (system-seeded, read-only): `<irs_root>/defaults/<category>/<name>.wav`
  - User IRs (OS folder drop/manage):      `<irs_root>/user/[<category>/]<name>.<ext>`

SIN reads from this store strictly read-only via `list_ir_library()`, `resolve_ir_path()`,
`compute_ir_preview()`, and `load_ir_audio()`. Only GAIA startup (`ensure_default_irs()`)
or the explicit CLI tool (`tools/generate_default_irs.py`) creates directories or files.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
import numpy as np
from scipy import signal as scipy_signal
import soundfile as sf

MAX_IR_DURATION_SEC = 4.0
DEFAULT_IR_SAMPLE_RATE = 48000
SUPPORTED_IR_EXTS = frozenset({".wav", ".flac", ".aiff", ".aif", ".ogg"})

_CATEGORY_ORDER = {
    "reverb": 0,
    "slap": 1,
    "lofi_phone": 2,
    "reamp": 3,
}

_CATEGORY_LABELS = {
    "reverb": "Reverb",
    "slap": "Slap & Echo",
    "lofi_phone": "Lo-Fi & Phone",
    "reamp": "Re-Amp & Cabs",
    "general": "General",
}

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def irs_directory() -> Path:
    """Resolve the authoritative IR store root (`SIN_IR_DIR` -> `GAIA_HOME/irs` -> `.gaia/irs`)."""
    configured = (os.environ.get("SIN_IR_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    gaia_home = (os.environ.get("GAIA_HOME") or "").strip()
    if gaia_home:
        return (Path(gaia_home).expanduser().resolve() / "irs").resolve()
    return (_PROJECT_ROOT / ".gaia" / "irs").resolve()


def default_irs_directory() -> Path:
    return irs_directory() / "defaults"


def user_irs_directory() -> Path:
    return irs_directory() / "user"


def _humanize_name(stem: str) -> str:
    parts = [p for p in stem.replace("-", "_").split("_") if p]
    if not parts:
        return stem
    titled = []
    for p in parts:
        low = p.lower()
        if low in {"1x12", "4x12", "4x10", "1x10", "80ms", "125ms"}:
            titled.append(p)
        else:
            titled.append(p.capitalize())
    return " ".join(titled)


def _format_category_label(category: str) -> str:
    key = category.strip().lower()
    if key in _CATEGORY_LABELS:
        return _CATEGORY_LABELS[key]
    return _humanize_name(category)


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def resolve_ir_path(ir_id: Optional[str], project_root: Optional[Path] = None) -> Optional[Path]:
    """Resolve an `ir_id` (`default:<rel>`, `user:<rel>`, portable URI, or path) safely."""
    raw = str(ir_id or "").strip()
    if not raw:
        return None

    lower = raw.lower()
    if lower.startswith("default:") or lower.startswith("user:"):
        prefix, rel = raw.split(":", 1)
        rel_clean = rel.replace("\\", "/").lstrip("/")
        if not rel_clean or ".." in Path(rel_clean).parts:
            return None
        base = default_irs_directory() if prefix.lower() == "default" else user_irs_directory()
        cand = (base / rel_clean).resolve()
        if not _is_within(base, cand) or not cand.is_file():
            return None
        return cand

    # Portable URIs (`vault://`, `volume://`) or project-relative/absolute path
    from core.portable_paths import parse_portable_uri, resolve_portable_path

    kind, _, _ = parse_portable_uri(raw)
    if kind in {"volume", "vault", "legacy_mac_volume", "legacy_win_drive"}:
        resolved = resolve_portable_path(raw, project_root=project_root)
        if resolved is not None and resolved.is_file():
            return resolved

    p = Path(raw)
    if p.is_absolute() and p.is_file():
        return p.resolve()
    if project_root is not None:
        cand = (Path(project_root).resolve() / raw).resolve()
        if cand.is_file():
            return cand
    return None


def _scan_scope(root: Path, scope: str) -> List[Dict[str, Any]]:
    if not root.is_dir():
        return []
    entries: List[Dict[str, Any]] = []
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_IR_EXTS:
            continue
        try:
            rel = file_path.relative_to(root).as_posix()
        except ValueError:
            continue
        rel_parts = rel.split("/")
        category = rel_parts[0].lower() if len(rel_parts) > 1 else "general"
        try:
            info = sf.info(str(file_path))
            sr = int(info.samplerate or DEFAULT_IR_SAMPLE_RATE)
            frames = int(info.frames or 0)
            channels = int(info.channels or 1)
            dur = float(frames) / float(sr) if sr > 0 else 0.0
        except Exception:
            continue
        if frames <= 0 or sr <= 0:
            continue
        eff_dur = min(MAX_IR_DURATION_SEC, dur)
        entries.append({
            "id": f"{scope}:{rel}",
            "scope": scope,
            "category": category,
            "category_label": _format_category_label(category),
            "name": _humanize_name(file_path.stem),
            "filename": rel,
            "duration_sec": round(dur, 4),
            "effective_duration_sec": round(eff_dur, 4),
            "sample_rate": sr,
            "channels": min(2, max(1, channels)),
            "source_channels": channels,
            "truncated": dur > MAX_IR_DURATION_SEC + 1e-4,
        })

    if scope == "default":
        entries.sort(key=lambda e: (_CATEGORY_ORDER.get(e["category"], 99), e["category"], e["name"].lower()))
    else:
        entries.sort(key=lambda e: (e["category"], e["name"].lower()))
    return entries


def list_ir_library() -> Dict[str, Any]:
    """Strictly read-only inventory of default + user IRs."""
    def_dir = default_irs_directory()
    usr_dir = user_irs_directory()
    items = _scan_scope(def_dir, "default") + _scan_scope(usr_dir, "user")
    return {
        "defaults_dir": str(def_dir),
        "user_dir": str(usr_dir),
        "max_duration_sec": MAX_IR_DURATION_SEC,
        "items": items,
    }


def _apply_raised_cosine_fadeout(audio: np.ndarray, fade_frames: int) -> None:
    n = int(audio.shape[-1])
    fn = max(1, min(n, int(fade_frames)))
    t = np.linspace(0.0, math.pi, fn, dtype=np.float32)
    win = 0.5 * (1.0 + np.cos(t))
    audio[:, n - fn :] *= win[np.newaxis, :]


def load_ir_audio(
    ir_path: Path | str,
    target_sr: int = DEFAULT_IR_SAMPLE_RATE,
    max_duration_sec: float = MAX_IR_DURATION_SEC,
) -> Tuple[np.ndarray, float]:
    """Load an IR file as planar `(2, N)` float32 at `target_sr`, capped at `max_duration_sec`.

    Returns `(ir_planar, auto_gain_lin)` where `auto_gain_lin` normalizes perceived RMS energy
    so swapping between short cabinet IRs and long hall IRs stays at a consistent loudness.
    """
    sr_tgt = max(1000, int(target_sr or DEFAULT_IR_SAMPLE_RATE))
    p = Path(ir_path)
    with sf.SoundFile(str(p), mode="r") as f:
        file_sr = int(f.samplerate or sr_tgt)
        total_frames = int(len(f))
        max_src_frames = max(1, int(math.ceil(float(max_duration_sec) * file_sr)))
        frames_to_read = min(total_frames, max_src_frames)
        was_truncated = total_frames > max_src_frames
        raw = f.read(frames_to_read, dtype="float32", always_2d=True)

    if raw.size == 0:
        return np.zeros((2, 0), dtype=np.float32), 1.0

    planar = np.ascontiguousarray(raw.T, dtype=np.float32)
    if planar.shape[0] == 1:
        planar = np.repeat(planar, 2, axis=0)
    elif planar.shape[0] > 2:
        planar = np.ascontiguousarray(planar[:2], dtype=np.float32)

    if file_sr != sr_tgt and planar.shape[-1] > 0:
        g = math.gcd(sr_tgt, file_sr)
        up = sr_tgt // g
        down = file_sr // g
        planar = scipy_signal.resample_poly(planar, up, down, axis=-1).astype(np.float32, copy=False)

    max_out_frames = max(1, int(round(float(max_duration_sec) * sr_tgt)))
    if planar.shape[-1] > max_out_frames:
        planar = np.ascontiguousarray(planar[:, :max_out_frames], dtype=np.float32)
        was_truncated = True

    if was_truncated and planar.shape[-1] > 8:
        fade_n = min(planar.shape[-1], max(16, int(round(0.020 * sr_tgt))))
        _apply_raised_cosine_fadeout(planar, fade_n)

    e_l = float(np.sum(planar[0].astype(np.float64) ** 2))
    e_r = float(np.sum(planar[1].astype(np.float64) ** 2))
    avg_energy = max(1e-8, 0.5 * (e_l + e_r))
    auto_gain_lin = float(max(0.05, min(20.0, 1.0 / math.sqrt(avg_energy))))
    return np.ascontiguousarray(planar, dtype=np.float32), auto_gain_lin


def compute_ir_preview(
    ir_id: str,
    columns: int = 128,
    spec_bins: int = 64,
    project_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Compute normalized envelope peaks (`0..1`) and 64-bin log magnitude spectrum (`0..1`)."""
    resolved = resolve_ir_path(ir_id, project_root=project_root)
    if resolved is None:
        return None

    info = sf.info(str(resolved))
    file_sr = int(info.samplerate or DEFAULT_IR_SAMPLE_RATE)
    total_frames = int(info.frames or 0)
    raw_dur = float(total_frames) / float(file_sr) if file_sr > 0 else 0.0
    max_src_frames = max(1, int(math.ceil(MAX_IR_DURATION_SEC * file_sr)))
    read_frames = min(total_frames, max_src_frames)

    with sf.SoundFile(str(resolved), mode="r") as f:
        raw = f.read(read_frames, dtype="float32", always_2d=True)

    if raw.size == 0:
        return {
            "ir_id": ir_id,
            "duration_sec": 0.0,
            "effective_duration_sec": 0.0,
            "sample_rate": file_sr,
            "channels": int(info.channels or 1),
            "truncated": False,
            "peaks": [],
            "spectrum_db": [],
        }

    planar = np.ascontiguousarray(raw.T, dtype=np.float32)
    mono = planar.mean(axis=0, dtype=np.float32) if planar.shape[0] > 1 else planar[0]
    n = int(mono.shape[0])

    # Envelope peaks (`columns` buckets)
    cols = max(16, min(512, int(columns or 128)))
    peaks: List[float] = []
    edges = np.linspace(0, n, cols + 1, dtype=np.int64)
    for i in range(cols):
        a = int(edges[i])
        b = int(edges[i + 1])
        if b <= a:
            b = min(n, a + 1)
        val = float(np.max(np.abs(mono[a:b]))) if a < n else 0.0
        peaks.append(val)
    max_pk = max(peaks) if peaks else 1.0
    if max_pk > 1e-8:
        peaks = [round(v / max_pk, 4) for v in peaks]
    else:
        peaks = [0.0 for _ in peaks]

    # Log-frequency magnitude spectrum (`20 Hz .. 20 kHz` in `spec_bins` bins)
    bins = max(16, min(128, int(spec_bins or 64)))
    fft_n = 1
    target_n = min(max(2048, n), 16384)
    while fft_n < target_n:
        fft_n <<= 1
    seg = np.zeros(fft_n, dtype=np.float32)
    take = min(n, fft_n)
    seg[:take] = mono[:take]
    spec = np.abs(np.fft.rfft(seg))
    freqs = np.fft.rfftfreq(fft_n, d=1.0 / float(file_sr))

    log_edges = np.geomspace(20.0, min(20000.0, 0.48 * file_sr), bins + 1)
    mag_db: List[float] = []
    for i in range(bins):
        f0 = float(log_edges[i])
        f1 = float(log_edges[i + 1])
        mask = (freqs >= f0) & (freqs <= f1)
        if np.any(mask):
            m = float(np.max(spec[mask]))
        else:
            idx = int(np.argmin(np.abs(freqs - 0.5 * (f0 + f1))))
            m = float(spec[idx])
        db = 20.0 * math.log10(max(1e-6, m))
        mag_db.append(db)

    peak_db = max(mag_db) if mag_db else 0.0
    rel_norm = [round(max(0.0, min(1.0, (db - (peak_db - 60.0)) / 60.0)), 4) for db in mag_db]

    return {
        "ir_id": ir_id,
        "duration_sec": round(raw_dur, 4),
        "effective_duration_sec": round(min(MAX_IR_DURATION_SEC, raw_dur), 4),
        "sample_rate": file_sr,
        "channels": min(2, max(1, int(info.channels or 1))),
        "truncated": total_frames > max_src_frames,
        "peaks": peaks,
        "spectrum_db": rel_norm,
    }


# ---------------------------------------------------------------------------
# Deterministic Default IR Synthesizer (16 curated presets across 4 categories)
# ---------------------------------------------------------------------------

def _biquad_sos_band(
    btype: str,
    freq: float,
    order: int = 2,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    nyq = 0.5 * float(sr)
    if isinstance(freq, (tuple, list)):
        wn = [max(1e-4, min(0.98, float(f) / nyq)) for f in freq]
    else:
        wn = max(1e-4, min(0.98, float(freq) / nyq))
    return scipy_signal.butter(order, wn, btype=btype, output="sos")


def _peaking_biquad(
    audio: np.ndarray,
    freq: float,
    gain_db: float,
    q: float,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    w0 = 2.0 * math.pi * max(20.0, min(0.45 * sr, freq)) / float(sr)
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * max(0.1, q))
    A = 10.0 ** (gain_db / 40.0)
    b0 = 1.0 + alpha * A
    b1 = -2.0 * cos_w0
    b2 = 1.0 - alpha * A
    a0 = 1.0 + alpha / A
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha / A
    b = np.array([b0 / a0, b1 / a0, b2 / a0], dtype=np.float64)
    a = np.array([1.0, a1 / a0, a2 / a0], dtype=np.float64)
    return scipy_signal.lfilter(b, a, audio, axis=-1).astype(np.float32)


def _finalize_ir(audio: np.ndarray, sr: int = DEFAULT_IR_SAMPLE_RATE, peak_target: float = 0.85) -> np.ndarray:
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[np.newaxis, :]
    # Remove DC and apply smooth 10 ms tail fade-out
    arr = arr - np.mean(arr, axis=-1, keepdims=True)
    fade_n = min(arr.shape[-1], max(16, int(round(0.010 * sr))))
    _apply_raised_cosine_fadeout(arr, fade_n)
    pk = float(np.max(np.abs(arr)))
    if pk > 1e-8:
        arr = arr * (peak_target / pk)
    return np.ascontiguousarray(arr, dtype=np.float32)


def _synth_room_ir(
    seed: int,
    dur_sec: float,
    rt60_low: float,
    rt60_high: float,
    early_ms: float,
    num_early: int,
    lpf_hz: float,
    hpf_hz: float,
    stereo_width: float = 0.85,
    pre_gap_ms: float = 0.0,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)

    noise_l = rng.standard_normal(n).astype(np.float64)
    noise_r = rng.standard_normal(n).astype(np.float64)
    mid = 0.5 * (noise_l + noise_r)
    side = 0.5 * (noise_l - noise_r)
    l_raw = mid + stereo_width * side
    r_raw = mid - stereo_width * side

    # Two-band exponential decay (darkening tail)
    k_low = 6.907755 / max(0.05, rt60_low)
    k_high = 6.907755 / max(0.05, rt60_high)
    env_low = np.exp(-k_low * t)
    env_high = np.exp(-k_high * t)

    sos_split_lo = _biquad_sos_band("lowpass", 1800.0, order=2, sr=sr)
    sos_split_hi = _biquad_sos_band("highpass", 1800.0, order=2, sr=sr)

    out = np.zeros((2, n), dtype=np.float64)
    for ch_idx, raw in enumerate((l_raw, r_raw)):
        lo_band = scipy_signal.sosfilt(sos_split_lo, raw) * env_low
        hi_band = scipy_signal.sosfilt(sos_split_hi, raw) * env_high
        tail = lo_band + 0.85 * hi_band
        # Smooth tail ramp-in across early reflection window
        ramp_n = max(1, int(round((early_ms * 0.001) * sr)))
        ramp = np.ones(n, dtype=np.float64)
        ramp[: min(n, ramp_n)] = np.linspace(0.0, 1.0, min(n, ramp_n)) ** 1.5
        tail *= ramp
        out[ch_idx] = tail * 0.35

    # Sparse early reflections
    early_end = max(8, int(round((early_ms * 0.001) * sr)))
    gap_n = int(round((pre_gap_ms * 0.001) * sr))
    if gap_n < n:
        out[0, gap_n] += 0.55
        out[1, gap_n] += 0.55
    for i in range(num_early):
        pos = gap_n + int(rng.integers(max(4, gap_n + 4), max(gap_n + 8, early_end)))
        if pos >= n:
            continue
        amp = (0.45 / math.sqrt(i + 1.0)) * float(rng.uniform(0.65, 1.0))
        sign = 1.0 if rng.random() > 0.35 else -1.0
        pan = float(rng.uniform(-0.6, 0.6)) * stereo_width
        out[0, pos] += sign * amp * (1.0 - 0.5 * pan)
        out[1, pos] += sign * amp * (1.0 + 0.5 * pan)

    # Global band shaping
    sos_hp = _biquad_sos_band("highpass", hpf_hz, order=2, sr=sr)
    sos_lp = _biquad_sos_band("lowpass", lpf_hz, order=2, sr=sr)
    out = scipy_signal.sosfilt(sos_hp, out, axis=-1)
    out = scipy_signal.sosfilt(sos_lp, out, axis=-1)
    return _finalize_ir(out, sr=sr)


def _synth_spring_ir(seed: int, dur_sec: float = 1.10, sr: int = DEFAULT_IR_SAMPLE_RATE) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)
    # Dispersive metallic chirp + spring flutter echoes + damped tail
    out = np.zeros((2, n), dtype=np.float64)
    for ch in range(2):
        sig = np.zeros(n, dtype=np.float64)
        # Chirpy metallic bounce impulses every ~28..45 ms
        pos = 12 + ch * 7
        amp = 0.85
        for k in range(18):
            if pos >= n:
                break
            burst_len = min(n - pos, int(0.018 * sr))
            bt = np.arange(burst_len, dtype=np.float64) / float(sr)
            f0 = 1650.0 - 45.0 * k + (ch * 35.0)
            chirp = np.sin(2.0 * math.pi * (f0 * bt - 180.0 * (bt ** 2))) * np.exp(-bt / 0.0055)
            sig[pos : pos + burst_len] += amp * chirp * (1.0 if k % 2 == 0 else -0.85)
            pos += int(round((0.026 + 0.0025 * k + float(rng.uniform(-0.002, 0.003))) * sr))
            amp *= 0.82
        tail = rng.standard_normal(n) * np.exp(-t * 5.2) * 0.22
        sig += tail
        out[ch] = sig
    sos_bp = _biquad_sos_band("bandpass", (220.0, 4800.0), order=2, sr=sr)
    out = scipy_signal.sosfilt(sos_bp, out, axis=-1)
    out = _peaking_biquad(out, 2100.0, 5.5, 2.2, sr=sr)
    return _finalize_ir(out, sr=sr)


def _synth_slap_ir(
    seed: int,
    dur_sec: float,
    taps_ms_gain: List[Tuple[float, float, float]],
    lpf_hz: float,
    hpf_hz: float,
    flutter: float = 0.12,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round(dur_sec * sr))
    out = np.zeros((2, n), dtype=np.float64)
    # Direct subtle smear at start so 100% wet keeps crisp transient
    out[:, 0] = 0.08
    for idx, (ms, gain, pan) in enumerate(taps_ms_gain):
        center = int(round((ms * 0.001) * sr))
        if center <= 0 or center >= n - 64:
            continue
        # Soft diffused tap (tape head smear ~1.5 ms)
        smear_n = max(4, int(round(0.0015 * sr)))
        kernel = rng.standard_normal(smear_n) * flutter + np.hanning(smear_n + 2)[1:-1]
        kernel /= max(1e-6, float(np.sum(np.abs(kernel))))
        g_l = gain * (1.0 - max(0.0, pan) * 0.45)
        g_r = gain * (1.0 + min(0.0, pan) * 0.45)
        end = min(n, center + smear_n)
        out[0, center:end] += kernel[: end - center] * g_l
        out[1, center:end] += kernel[: end - center] * g_r
    sos_hp = _biquad_sos_band("highpass", hpf_hz, order=2, sr=sr)
    sos_lp = _biquad_sos_band("lowpass", lpf_hz, order=2, sr=sr)
    out = scipy_signal.sosfilt(sos_hp, out, axis=-1)
    out = scipy_signal.sosfilt(sos_lp, out, axis=-1)
    return _finalize_ir(out, sr=sr)


def _synth_phone_ir(
    seed: int,
    dur_sec: float,
    hp_hz: float,
    lp_hz: float,
    peaks: List[Tuple[float, float, float]],
    box_echo_ms: float = 0.0,
    box_echo_gain: float = 0.0,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = max(128, int(round(dur_sec * sr)))
    sig = np.zeros((1, n), dtype=np.float64)
    sig[0, 0] = 1.0
    if box_echo_ms > 0.0 and box_echo_gain > 0.0:
        tap = int(round((box_echo_ms * 0.001) * sr))
        if 1 < tap < n - 8:
            sig[0, tap] += box_echo_gain
        tap2 = int(round((box_echo_ms * 1.65 * 0.001) * sr))
        if 1 < tap2 < n - 8:
            sig[0, tap2] -= box_echo_gain * 0.45
    # Subtle micro-diffusion noise in early 8 ms for realistic acoustic transducer feel
    diff_n = min(n, int(round(0.008 * sr)))
    sig[0, 1:diff_n] += rng.standard_normal(diff_n - 1) * np.exp(-np.arange(diff_n - 1) / (0.0018 * sr)) * 0.06

    sos_hp = _biquad_sos_band("highpass", hp_hz, order=3, sr=sr)
    sos_lp = _biquad_sos_band("lowpass", lp_hz, order=4, sr=sr)
    out = scipy_signal.sosfilt(sos_hp, sig, axis=-1)
    out = scipy_signal.sosfilt(sos_lp, out, axis=-1)
    for freq, gain_db, q in peaks:
        out = _peaking_biquad(out, freq, gain_db, q, sr=sr)
    return _finalize_ir(out, sr=sr)


def _synth_cab_ir(
    seed: int,
    dur_sec: float,
    hp_hz: float,
    lp_hz: float,
    peaks: List[Tuple[float, float, float]],
    comb_ms: float = 1.4,
    room_tail: float = 0.04,
    sr: int = DEFAULT_IR_SAMPLE_RATE,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = max(256, int(round(dur_sec * sr)))
    sig = np.zeros((1, n), dtype=np.float64)
    sig[0, 0] = 1.0
    # Cone breakup / baffle bounce comb taps + short mic room air
    d1 = max(2, int(round((comb_ms * 0.001) * sr)))
    d2 = max(4, int(round((comb_ms * 2.3 * 0.001) * sr)))
    if d1 < n:
        sig[0, d1] -= 0.24
    if d2 < n:
        sig[0, d2] += 0.14
    t = np.arange(n, dtype=np.float64) / float(sr)
    sig[0] += rng.standard_normal(n) * np.exp(-t / 0.009) * room_tail

    sos_hp = _biquad_sos_band("highpass", hp_hz, order=2, sr=sr)
    sos_lp = _biquad_sos_band("lowpass", lp_hz, order=4, sr=sr)
    out = scipy_signal.sosfilt(sos_hp, sig, axis=-1)
    out = scipy_signal.sosfilt(sos_lp, out, axis=-1)
    for freq, gain_db, q in peaks:
        out = _peaking_biquad(out, freq, gain_db, q, sr=sr)
    return _finalize_ir(out, sr=sr)


_DEFAULT_IR_RECIPES: List[Tuple[str, Callable[[], np.ndarray]]] = [
    # Reverb (5)
    ("reverb/tight_booth.wav", lambda: _synth_room_ir(101, 0.35, 0.32, 0.22, 18.0, 10, 8500.0, 110.0, 0.55)),
    ("reverb/small_room.wav", lambda: _synth_room_ir(102, 0.75, 0.72, 0.45, 34.0, 16, 7800.0, 95.0, 0.78)),
    ("reverb/studio_plate.wav", lambda: _synth_room_ir(103, 1.40, 1.35, 0.95, 22.0, 20, 11500.0, 130.0, 0.92)),
    ("reverb/warm_hall.wav", lambda: _synth_room_ir(104, 2.40, 2.35, 1.25, 58.0, 24, 6200.0, 80.0, 0.96, pre_gap_ms=12.0)),
    ("reverb/spring_tank.wav", lambda: _synth_spring_ir(105, 1.10)),
    # Slap & Echo (3)
    ("slap/tape_slap_80ms.wav", lambda: _synth_slap_ir(201, 0.22, [(80.0, 0.90, -0.15), (160.0, 0.28, 0.20)], 4800.0, 140.0)),
    ("slap/dub_slap_125ms.wav", lambda: _synth_slap_ir(202, 0.32, [(125.0, 0.85, -0.35), (250.0, 0.38, 0.35)], 3400.0, 160.0, flutter=0.22)),
    ("slap/alley_echo.wav", lambda: _synth_slap_ir(203, 0.55, [(65.0, 0.75, 0.25), (155.0, 0.62, -0.30), (295.0, 0.35, 0.35), (430.0, 0.18, -0.25)], 5200.0, 180.0, flutter=0.35)),
    # Lo-Fi & Phone (4)
    ("lofi_phone/telephone_handset.wav", lambda: _synth_phone_ir(301, 0.045, 340.0, 3200.0, [(1150.0, 7.5, 2.2), (2350.0, 4.0, 3.0)])),
    ("lofi_phone/walkie_talkie.wav", lambda: _synth_phone_ir(302, 0.055, 480.0, 2700.0, [(1500.0, 9.5, 2.8), (900.0, -4.0, 1.8)], box_echo_ms=3.2, box_echo_gain=0.18)),
    ("lofi_phone/megaphone.wav", lambda: _synth_phone_ir(303, 0.090, 420.0, 3800.0, [(1380.0, 10.5, 2.4), (2750.0, 5.0, 2.5)], box_echo_ms=11.0, box_echo_gain=0.28)),
    ("lofi_phone/vintage_radio.wav", lambda: _synth_phone_ir(304, 0.060, 220.0, 4200.0, [(580.0, 4.5, 1.4), (1950.0, 3.5, 1.8)], box_echo_ms=4.5, box_echo_gain=0.15)),
    # Re-Amp & Cabs (4)
    ("reamp/clean_combo_1x12.wav", lambda: _synth_cab_ir(401, 0.050, 90.0, 5400.0, [(145.0, 4.0, 1.4), (1250.0, -3.5, 1.5), (3100.0, 4.5, 1.8)], comb_ms=1.1, room_tail=0.05)),
    ("reamp/british_stack_4x12.wav", lambda: _synth_cab_ir(402, 0.050, 105.0, 4600.0, [(130.0, 5.0, 1.6), (420.0, -4.5, 1.3), (2250.0, 6.5, 2.0), (4100.0, -5.0, 1.8)], comb_ms=1.7, room_tail=0.035)),
    ("reamp/bass_cab_4x10.wav", lambda: _synth_cab_ir(403, 0.060, 45.0, 3200.0, [(82.0, 5.5, 1.3), (650.0, -3.0, 1.2), (1600.0, 3.5, 1.6)], comb_ms=2.2, room_tail=0.04)),
    ("reamp/small_tweed_amp.wav", lambda: _synth_cab_ir(404, 0.055, 125.0, 4400.0, [(240.0, 4.5, 1.5), (980.0, 5.0, 1.8), (2800.0, 2.5, 1.6)], comb_ms=1.4, room_tail=0.055)),
]


def ensure_default_irs(force: bool = False) -> Dict[str, Any]:
    """GAIA-only helper: ensure `.gaia/irs/defaults/` and `.gaia/irs/user/` exist and seed missing defaults."""
    def_dir = default_irs_directory()
    usr_dir = user_irs_directory()
    def_dir.mkdir(parents=True, exist_ok=True)
    usr_dir.mkdir(parents=True, exist_ok=True)

    created: List[str] = []
    skipped: List[str] = []
    for rel_path, builder in _DEFAULT_IR_RECIPES:
        target = def_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not force:
            skipped.append(rel_path)
            continue
        audio = builder()
        # soundfile expects (frames, channels)
        sf.write(str(target), audio.T, DEFAULT_IR_SAMPLE_RATE, subtype="PCM_16")
        created.append(rel_path)

    return {
        "defaults_dir": str(def_dir),
        "user_dir": str(usr_dir),
        "created": created,
        "skipped": skipped,
        "total_defaults": len(_DEFAULT_IR_RECIPES),
    }
