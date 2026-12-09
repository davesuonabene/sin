"""High-precision 4096-point Hann FFT logarithmic spectrum analyzer for IRIDE.

Matches `packages/iride/src/utils/fft.ts` identically:
- 4096-point FFT (~11.7 Hz bin spacing @ 48 kHz; resolves sub-bass fundamentals cleanly)
- Coherent Hann window gain normalization (`2.0 / sum(window)` -> 0 dBFS for 1.0 peak sine)
- 128 logarithmic frequency bands spanning 20 Hz .. 20 kHz
- 3-point parabolic sub-bin interpolation in dB at band center frequency for narrow low bands
- True 0 dB/oct flat dBFS mapping across [-80 dB .. 0 dB]
- Sub-bin parabolic dominant peak frequency readout (Hz)
"""

from __future__ import annotations

import math
from typing import Dict, List, Tuple
import numpy as np

FFT_SIZE = 4096
HALF_FFT = FFT_SIZE // 2
SPECTRUM_MIN_FREQ = 20.0
SPECTRUM_MAX_FREQ = 20000.0
SPECTRUM_NUM_BANDS = 128
SPECTRUM_MIN_DB = -80.0
SPECTRUM_DB_SPAN = 80.0

_HANN_WINDOW = np.hanning(FFT_SIZE).astype(np.float32)
# Coherent amplitude normalization so a full-scale 0 dBFS sine measures 0.0 dB
_HANN_INV_SCALE = float(2.0 / np.sum(_HANN_WINDOW, dtype=np.float64))

_BAND_LUT_CACHE: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}


def _get_band_lut(sample_rate: int, num_bands: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    key = (int(sample_rate), int(num_bands))
    cached = _BAND_LUT_CACHE.get(key)
    if cached is not None:
        return cached

    sr = max(8000, int(sample_rate))
    min_f = SPECTRUM_MIN_FREQ
    max_f = min(SPECTRUM_MAX_FREQ, sr * 0.48)
    ratio = max_f / min_f
    bin_hz = sr / float(FFT_SIZE)

    t0 = np.arange(num_bands, dtype=np.float64) / float(num_bands)
    t1 = np.arange(1, num_bands + 1, dtype=np.float64) / float(num_bands)
    f0 = min_f * np.power(ratio, t0)
    f1 = min_f * np.power(ratio, t1)
    f_center = np.sqrt(f0 * f1)

    bin0 = np.clip(f0 / bin_hz, 1.0, float(HALF_FFT - 1))
    bin1 = np.clip(f1 / bin_hz, bin0, float(HALF_FFT - 1))
    center_bins = np.clip(f_center / bin_hz, 1.0, float(HALF_FFT - 1))

    _BAND_LUT_CACHE[key] = (bin0, bin1, center_bins, (bin1 - bin0) < 1.0)
    return _BAND_LUT_CACHE[key]


def _parabolic_db_at_bin(mag_db: np.ndarray, center_bin: float, max_idx: int) -> float:
    """Quadratic (3-point parabolic) interpolation in dB around `center_bin`."""
    k = int(round(center_bin))
    if k <= 1 or k >= max_idx:
        i0 = max(1, min(max_idx, int(math.floor(center_bin))))
        i1 = min(max_idx, i0 + 1)
        frac = center_bin - i0
        return float(mag_db[i0] + (mag_db[i1] - mag_db[i0]) * frac)
    y_m1 = float(mag_db[k - 1])
    y_0 = float(mag_db[k])
    y_p1 = float(mag_db[k + 1])
    d = center_bin - k
    # Lagrange 3-point interpolation on (-1, 0, +1)
    return 0.5 * d * (d - 1.0) * y_m1 + (1.0 - d * d) * y_0 + 0.5 * d * (d + 1.0) * y_p1


def compute_log_spectrum_4096(
    samples: OptionalArrayLike,
    sample_rate: int = 48000,
    num_bands: int = SPECTRUM_NUM_BANDS,
) -> Tuple[List[int], float]:
    """Compute quantized uint8 [0..255] log spectrum bands and dominant peak Hz.

    Returns `([], 0.0)` for silence so idle/quiet probes send negligible telemetry.
    """
    if samples is None:
        return [], 0.0
    arr = np.asarray(samples, dtype=np.float32)
    n = int(arr.shape[0])
    if n == 0 or num_bands <= 0:
        return [], 0.0

    # Fast silence check
    if n < FFT_SIZE:
        energy = float(np.dot(arr, arr))
        if energy < 1e-11:
            return [], 0.0
        buf = np.zeros(FFT_SIZE, dtype=np.float32)
        start = (FFT_SIZE - n) // 2
        buf[start : start + n] = arr * np.hanning(n).astype(np.float32)
        inv_scale = float(2.0 / np.sum(np.hanning(n), dtype=np.float64))
    else:
        tail = arr[-FFT_SIZE:]
        energy = float(np.dot(tail, tail))
        if energy < 1e-11:
            return [], 0.0
        buf = tail * _HANN_WINDOW
        inv_scale = _HANN_INV_SCALE

    spec = np.fft.rfft(buf)
    mag = np.abs(spec[:HALF_FFT]) * inv_scale
    mag[0] = 0.0  # suppress DC bin

    max_mag = float(np.max(mag[1:])) if HALF_FFT > 1 else 0.0
    if max_mag <= 1e-5:
        return [], 0.0

    mag_db = 20.0 * np.log10(np.maximum(mag, 1e-6))

    bin0, bin1, center_bins, is_narrow = _get_band_lut(sample_rate, num_bands)
    max_idx = HALF_FFT - 1
    out_db = np.empty(num_bands, dtype=np.float64)

    for b in range(num_bands):
        if is_narrow[b]:
            out_db[b] = _parabolic_db_at_bin(mag_db, float(center_bins[b]), max_idx)
        else:
            i0 = int(math.floor(float(bin0[b])))
            i1 = int(math.ceil(float(bin1[b])))
            i0 = max(1, min(max_idx, i0))
            i1 = max(i0, min(max_idx, i1))
            out_db[b] = float(np.max(mag_db[i0 : i1 + 1]))

    norm = np.clip((out_db - SPECTRUM_MIN_DB) / SPECTRUM_DB_SPAN, 0.0, 1.0)
    if float(np.max(norm)) <= 0.004:
        return [], 0.0

    quantized = np.rint(norm * 255.0).astype(np.uint8).tolist()

    # Dominant fundamental/peak frequency via 3-point parabolic sub-bin interpolation in dB
    sr = max(8000, int(sample_rate))
    bin_hz = sr / float(FFT_SIZE)
    k_min = max(1, int(math.floor(25.0 / bin_hz)))
    k_max = min(max_idx - 1, int(math.ceil(16000.0 / bin_hz)))
    peak_hz = 0.0
    if k_max > k_min:
        k_best = k_min + int(np.argmax(mag_db[k_min : k_max + 1]))
        if float(mag_db[k_best]) > -60.0:
            y_m1 = float(mag_db[k_best - 1])
            y_0 = float(mag_db[k_best])
            y_p1 = float(mag_db[k_best + 1])
            denom = y_m1 - 2.0 * y_0 + y_p1
            delta = 0.5 * (y_m1 - y_p1) / denom if abs(denom) > 1e-6 else 0.0
            delta = max(-0.5, min(0.5, delta))
            peak_hz = round((k_best + delta) * bin_hz, 1)

    return quantized, peak_hz


OptionalArrayLike = object
