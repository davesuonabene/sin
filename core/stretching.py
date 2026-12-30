"""Audio time-stretching engines used by the sample DSP pipeline.

This module is deliberately the only place that knows about Rubber Band's
Python wrapper and native executable.  The rest of the audio pipeline deals in
the project's channel-first ``(..., frames)`` NumPy layout.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from enum import Enum
from pathlib import Path
from typing import Any, Final

import numpy as np
import soundfile as sf


class StretchAlgorithm(str, Enum):
    """Algorithms available to independent pitch/time processing."""

    # General keeps a natural timbre during manual pitch changes.  The previous
    # implementation enabled formant preservation for every sample, which can
    # make non-vocal material sound artificial when pitched down.
    RUBBERBAND = "rubberband"
    RUBBERBAND_VOCAL = "rubberband_vocal"
    RUBBERBAND_PERCUSSIVE = "rubberband_percussive"
    LIBROSA = "librosa"


DEFAULT_STRETCH_ALGORITHM: Final = StretchAlgorithm.RUBBERBAND

# Keep every user-facing preset and its Rubber Band flags together.  R3 is the
# detailed offline engine; R2's crispness control is specifically useful for
# transient-heavy unpitched material such as drums.
RUBBERBAND_PRESET_OPTIONS: Final[dict[StretchAlgorithm, dict[str, str]]] = {
    StretchAlgorithm.RUBBERBAND: {"--fine": ""},
    StretchAlgorithm.RUBBERBAND_VOCAL: {"--fine": "", "--formant": ""},
    StretchAlgorithm.RUBBERBAND_PERCUSSIVE: {"--fast": "", "--crisp": "6"},
}


class RubberBandUnavailableError(RuntimeError):
    """Raised when the native Rubber Band executable cannot be located."""


def max_rubberband_workers() -> int:
    """Maximum concurrent Rubber Band subprocesses allowed for rendering."""
    raw = (os.environ.get("SIN_MAX_RENDER_WORKERS") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return max(1, min(32, int(raw)))
    return max(2, min(8, os.cpu_count() or 4))


_SEMAPHORE_LOCK = threading.Lock()
_SEMAPHORE_LIMIT: int = max_rubberband_workers()
_RUBBERBAND_SEMAPHORE = threading.Semaphore(_SEMAPHORE_LIMIT)


def _get_rubberband_semaphore() -> threading.Semaphore:
    global _SEMAPHORE_LIMIT, _RUBBERBAND_SEMAPHORE
    limit = max_rubberband_workers()
    if limit != _SEMAPHORE_LIMIT:
        with _SEMAPHORE_LOCK:
            if limit != _SEMAPHORE_LIMIT:
                _SEMAPHORE_LIMIT = limit
                _RUBBERBAND_SEMAPHORE = threading.Semaphore(limit)
    return _RUBBERBAND_SEMAPHORE


def _run_rubberband_cli(
    executable: Path,
    input_audio: np.ndarray,
    sample_rate: int,
    options: dict[str, str | float],
) -> np.ndarray:
    """Thread-safe direct CLI invocation matching pyrubberband.pyrb.__rubberband output bit-for-bit."""
    fd_in, infile = tempfile.mkstemp(suffix=".wav")
    os.close(fd_in)
    fd_out, outfile = tempfile.mkstemp(suffix=".wav")
    os.close(fd_out)
    try:
        sf.write(infile, input_audio, int(sample_rate))
        arguments = [str(executable), "-q"]
        for key, value in options.items():
            arguments.append(str(key))
            val_str = str(value)
            if val_str.strip():
                arguments.append(val_str)
        arguments.extend([infile, outfile])
        with _get_rubberband_semaphore():
            subprocess.check_call(
                arguments,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        y_out, _ = sf.read(outfile, always_2d=True, dtype=input_audio.dtype)
        if input_audio.ndim == 1:
            y_out = np.squeeze(y_out)
        return y_out
    finally:
        for tmp_path in (infile, outfile):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def get_stretch_backend_info() -> dict[str, Any]:
    """Report the active time-stretch backend and executable location."""
    executable = _find_rubberband_executable()
    return {
        "active": "rubberband" if executable is not None else "librosa_fallback",
        "rubberband_available": executable is not None,
        "rubberband_executable": str(executable) if executable is not None else None,
        "default_algorithm": DEFAULT_STRETCH_ALGORITHM.value,
    }


def normalize_stretch_algorithm(value: str | StretchAlgorithm | None) -> StretchAlgorithm:
    """Return a supported algorithm, keeping older saved nodes compatible."""

    if isinstance(value, StretchAlgorithm):
        return value
    try:
        return StretchAlgorithm(str(value or DEFAULT_STRETCH_ALGORITHM.value).lower())
    except ValueError:
        return DEFAULT_STRETCH_ALGORITHM


def stretch_with_rubberband(
    audio_data: np.ndarray,
    sample_rate: int,
    *,
    algorithm: StretchAlgorithm,
    tempo_rate: float,
    semitones: float,
    fast_engine: bool = False,
) -> np.ndarray:
    """Process audio once with the configured Rubber Band offline preset.

    ``tempo_rate`` matches the rest of SIN: values above one play faster and
    therefore shorten the output.  Rubber Band receives both the tempo and
    pitch settings in one invocation, avoiding a second lossy transform.
    """

    executable = _find_rubberband_executable()
    if executable is None:
        raise RubberBandUnavailableError(
            "Rubber Band is not installed. Run tools/install-rubberband.ps1 "
            "after installing requirements.txt, or set SIN_RUBBERBAND_EXECUTABLE."
        )

    input_audio, was_multichannel = _to_channel_last(audio_data)
    engine_options = rubberband_options_for(algorithm)
    if fast_engine:
        # Interactive previews need low latency. Preserve material-specific
        # flags (for example vocal formants), but use Rubber Band's R2 engine;
        # the offline render path retains the higher-CPU R3 preset.
        engine_options.pop("--fine", None)
        engine_options["--fast"] = ""
    options: dict[str, str | float] = {
        **engine_options,
        "--tempo": float(tempo_rate),
        "--pitch": float(semitones),
    }
    if was_multichannel and input_audio.shape[1] == 2:
        options["--centre-focus"] = ""

    try:
        transformed = _run_rubberband_cli(executable, input_audio, int(sample_rate), options)
    except Exception as exc:
        raise RuntimeError(f"Rubber Band processing failed: {exc}") from exc

    return _from_channel_last(transformed, was_multichannel)


def rubberband_options_for(algorithm: StretchAlgorithm) -> dict[str, str]:
    """Return a copy of the Rubber Band flags for a selectable preset."""

    try:
        return dict(RUBBERBAND_PRESET_OPTIONS[algorithm])
    except KeyError as exc:
        raise ValueError(f"{algorithm.value} is not a Rubber Band preset.") from exc


def _to_channel_last(audio_data: np.ndarray) -> tuple[np.ndarray, bool]:
    """Convert SIN's channel-first array into Rubber Band's documented layout."""

    audio = np.asarray(audio_data, dtype=np.float32)
    if audio.ndim == 1:
        return np.ascontiguousarray(audio), False
    if audio.ndim == 2:
        return np.ascontiguousarray(np.moveaxis(audio, 0, -1)), True
    raise ValueError("Rubber Band accepts mono or channel-first 2D audio only.")


def _from_channel_last(audio_data: np.ndarray, was_multichannel: bool) -> np.ndarray:
    audio = np.asarray(audio_data, dtype=np.float32)
    if was_multichannel:
        return np.ascontiguousarray(np.moveaxis(audio, -1, 0))
    return np.ascontiguousarray(audio)


@functools.lru_cache(maxsize=8)
def _resolve_rubberband_executable(configured: str | None, path_env: str | None) -> Path | None:
    candidates = [
        Path(configured) if configured else None,
        Path(sys.executable).resolve().parent.parent / "tools" / "rubberband" / _executable_name(),
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate

    discovered = shutil.which("rubberband", path=path_env)
    return Path(discovered) if discovered else None


def _find_rubberband_executable() -> Path | None:
    """Locate the managed executable first, then allow explicit/system installs."""
    return _resolve_rubberband_executable(os.environ.get("SIN_RUBBERBAND_EXECUTABLE"), os.environ.get("PATH"))


def _executable_name() -> str:
    return "rubberband.exe" if os.name == "nt" else "rubberband"
