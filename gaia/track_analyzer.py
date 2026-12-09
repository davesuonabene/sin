"""EBU R128 / ITU-R BS.1770 loudness and true-peak analysis for GAIA Track items."""

from __future__ import annotations

import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from typing import Any

TRACK_LOUDNESS_FIELDS: tuple[str, ...] = (
    "lufs_integrated",
    "lufs_short_term_max",
    "lufs_momentary_max",
    "lufs_median",
    "true_peak_dbtp",
)

_LOUDNESS_GATE_FLOOR = -70.0

_FRAME_RE = re.compile(
    r"\bM:\s*([+-]?\d+(?:\.\d+)?)\s+S:\s*([+-]?\d+(?:\.\d+)?)"
)
_INTEGRATED_RE = re.compile(
    r"Integrated loudness:\s*I:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS",
    re.IGNORECASE | re.DOTALL,
)
_TRUE_PEAK_RE = re.compile(
    r"True peak:\s*Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS",
    re.IGNORECASE | re.DOTALL,
)


def parse_ebur128_output(stderr: str) -> dict[str, float | None]:
    """Parse FFmpeg ``ebur128=peak=true`` stderr output into loudness metrics."""
    momentary_vals: list[float] = []
    short_term_vals: list[float] = []

    for match in _FRAME_RE.finditer(stderr or ""):
        try:
            momentary = float(match.group(1))
            short_term = float(match.group(2))
        except ValueError:
            continue
        if math.isfinite(momentary) and momentary > _LOUDNESS_GATE_FLOOR:
            momentary_vals.append(momentary)
        if math.isfinite(short_term) and short_term > _LOUDNESS_GATE_FLOOR:
            short_term_vals.append(short_term)

    summary_idx = (stderr or "").rfind("Summary:")
    summary = (stderr or "")[summary_idx:] if summary_idx >= 0 else (stderr or "")

    lufs_integrated: float | None = None
    int_match = _INTEGRATED_RE.search(summary)
    if int_match:
        val = float(int_match.group(1))
        if math.isfinite(val) and val > _LOUDNESS_GATE_FLOOR:
            lufs_integrated = round(val, 2)

    true_peak_dbtp: float | None = None
    tp_match = _TRUE_PEAK_RE.search(summary)
    if tp_match:
        val = float(tp_match.group(1))
        if math.isfinite(val):
            true_peak_dbtp = round(val, 2)

    return {
        "lufs_integrated": lufs_integrated,
        "lufs_short_term_max": round(max(short_term_vals), 2) if short_term_vals else None,
        "lufs_momentary_max": round(max(momentary_vals), 2) if momentary_vals else None,
        "lufs_median": round(statistics.median(short_term_vals), 2) if short_term_vals else None,
        "true_peak_dbtp": true_peak_dbtp,
    }


def analyze_track_loudness(file_path: str | Path) -> dict[str, float | None]:
    """Measure integrated, short-term max, momentary max, median LUFS, and true peak (dBTP)."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Track file not found: {file_path}")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for track loudness analysis")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-i",
        str(path),
        "-vn",
        "-filter_complex",
        "ebur128=peak=true",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError(f"FFmpeg ebur128 analysis failed: {' | '.join(tail)}")

    return parse_ebur128_output(result.stderr or "")


def extract_track_loudness(source: Any) -> dict[str, float | None]:
    """Extract track loudness fields from an ORM object or dictionary."""
    if source is None:
        return {field: None for field in TRACK_LOUDNESS_FIELDS}
    if isinstance(source, dict):
        return {field: source.get(field) for field in TRACK_LOUDNESS_FIELDS}
    return {field: getattr(source, field, None) for field in TRACK_LOUDNESS_FIELDS}


def has_track_loudness(item_or_dict: Any) -> bool:
    """Return True if any track loudness metric is already populated."""
    metrics = extract_track_loudness(item_or_dict)
    return any(value is not None for value in metrics.values())
