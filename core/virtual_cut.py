"""Pure core primitive for non-destructive Virtual Cuts (`.gcut`).

A `.gcut` file is a tiny JSON recipe stored 1-1 inside a GAIA vault that
describes a single-track or multi-layer cut referencing original source audio
via portable URIs (`vault://` / `volume://`). Playback, waveforms, and SIN
sampling decode ONLY `[start_frame, end_frame)` into a bounded RAM LRU cache—
zero rendered WAVs and zero continuous streaming of multi-hour stems.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import io
import json
import math
import os
from pathlib import Path
import threading
from typing import Any, Callable, Optional

import numpy as np
import soundfile as sf

from core import portable_paths

VIRTUAL_CUT_EXT = ".gcut"
VIRTUAL_CUT_MIME = "application/vnd.gaia.cut+json"
VIRTUAL_CUT_KIND = "gaia_cut"

_DOC_CACHE_LOCK = threading.RLock()
_DOC_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
_MAX_DOC_CACHE = 512

_PCM_CACHE_LOCK = threading.RLock()
_PCM_CACHE: OrderedDict[tuple[Any, ...], tuple[np.ndarray, int, int, int]] = OrderedDict()
_PCM_CACHE_BYTES = 0
_MAX_PCM_CACHE_BYTES = 64 * 1024 * 1024  # 64 MB bounded slice cache


def is_virtual_cut_path(path: str | Path | None) -> bool:
    if not path:
        return False
    return str(path).lower().endswith(VIRTUAL_CUT_EXT)


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (0, 0)


def read_cut_file(path: str | Path) -> dict[str, Any]:
    """Read and mtime-cache a `.gcut` JSON document."""
    p = Path(path).resolve()
    mtime_ns, size = _file_sig(p)
    key = (str(p), mtime_ns, size)
    with _DOC_CACHE_LOCK:
        cached = _DOC_CACHE.get(key)
        if cached is not None:
            _DOC_CACHE.move_to_end(key)
            return dict(cached)
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Invalid virtual cut file: {p.name}")
    with _DOC_CACHE_LOCK:
        _DOC_CACHE[key] = doc
        while len(_DOC_CACHE) > _MAX_DOC_CACHE:
            _DOC_CACHE.popitem(last=False)
    return dict(doc)


def write_cut_file(path: str | Path, doc: dict[str, Any]) -> Path:
    """Atomically write a `.gcut` JSON document and invalidate any stale cache."""
    p = Path(path).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(doc)
    payload.setdefault("schema", 1)
    payload["kind"] = VIRTUAL_CUT_KIND
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    invalidate_cut_cache(p)
    return p


def invalidate_cut_cache(path: str | Path) -> None:
    p_str = str(Path(path).resolve())
    with _DOC_CACHE_LOCK:
        stale = [k for k in _DOC_CACHE if k[0] == p_str]
        for k in stale:
            _DOC_CACHE.pop(k, None)
    global _PCM_CACHE_BYTES
    with _PCM_CACHE_LOCK:
        stale_pcm = [k for k in _PCM_CACHE if k[0] == p_str]
        for k in stale_pcm:
            entry = _PCM_CACHE.pop(k, None)
            if entry is not None:
                _PCM_CACHE_BYTES = max(0, _PCM_CACHE_BYTES - entry[3])


def _content_hash_u64(payload: str) -> int:
    digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little") & 0xFFFFFFFFFFFFFFFF


_DEFAULT_VAULT_STORE_RESOLVER: Callable[[str], Optional[Path]] | None = None


def register_vault_store_resolver(resolver: Callable[[str], Optional[Path]] | None) -> None:
    """Register a process-wide `vault_uid -> vault_store Path` resolver for cross-vault `.gcut` files."""
    global _DEFAULT_VAULT_STORE_RESOLVER
    _DEFAULT_VAULT_STORE_RESOLVER = resolver


def resolve_cut_source_path(
    uri: str | None,
    *,
    vault_store: Path | None = None,
    fallback_path: str | Path | None = None,
    vault_store_for_uid: Callable[[str], Optional[Path]] | None = None,
    vault_uid: str | None = None,
) -> Path | None:
    """Resolve a portable URI (`vault://` / `volume://`) from a `.gcut` recipe to a local file."""
    target_store = vault_store
    resolver = vault_store_for_uid or _DEFAULT_VAULT_STORE_RESOLVER
    if vault_uid and resolver is not None:
        resolved_store = resolver(vault_uid)
        if resolved_store is not None:
            target_store = resolved_store
    if uri:
        try:
            cand = portable_paths.resolve_portable_path(uri, vault_store=target_store)
            if cand is not None and cand.is_file():
                return cand.resolve()
        except Exception:
            pass
    if fallback_path:
        try:
            fb = Path(fallback_path).resolve()
            if fb.is_file():
                return fb
        except Exception:
            pass
    return None


def _resolve_doc_and_sig(
    cut_path_or_doc: str | Path | dict[str, Any],
    *,
    vault_store: Path | None = None,
) -> tuple[dict[str, Any], str, tuple[int, int], Path | None]:
    if isinstance(cut_path_or_doc, dict):
        doc = cut_path_or_doc
        raw = json.dumps(doc, sort_keys=True, default=str)
        sig = (0, len(raw))
        return doc, f"doc:{_content_hash_u64(raw)}", sig, vault_store
    p = Path(cut_path_or_doc).resolve()
    doc = read_cut_file(p)
    sig = _file_sig(p)
    inferred_store = vault_store if vault_store is not None else portable_paths.infer_vault_store(p)
    return doc, str(p), sig, inferred_store


def _read_slice_2d(path: Path, start_frame: int, end_frame: int, target_sr: int | None = None) -> tuple[np.ndarray, int]:
    """Read `[start_frame, end_frame)` as shape `(frames, channels)` float32, optionally resampled."""
    with sf.SoundFile(str(path), "r") as reader:
        src_sr = int(reader.samplerate)
        src_ch = int(reader.channels)
        total = int(len(reader))
        s = max(0, min(total, int(start_frame)))
        e = max(s, min(total, int(end_frame)))
        count = max(0, e - s)
        if count <= 0:
            return np.zeros((0, src_ch), dtype=np.float32), int(target_sr or src_sr)
        reader.seek(s)
        data = reader.read(count, dtype="float32", always_2d=True)
    if target_sr is not None and int(target_sr) != src_sr and len(data) > 0:
        out_sr = int(target_sr)
        out_frames = max(1, int(round(len(data) * (float(out_sr) / float(src_sr)))))
        try:
            import librosa
            planar = np.moveaxis(data, -1, 0)
            res = librosa.resample(y=planar, orig_sr=float(src_sr), target_sr=float(out_sr), axis=-1).astype(np.float32)
            return np.moveaxis(res, 0, -1), out_sr
        except Exception:
            x_old = np.linspace(0.0, 1.0, num=len(data), dtype=np.float64)
            x_new = np.linspace(0.0, 1.0, num=out_frames, dtype=np.float64)
            out = np.empty((out_frames, src_ch), dtype=np.float32)
            for ch_i in range(src_ch):
                out[:, ch_i] = np.interp(x_new, x_old, data[:, ch_i]).astype(np.float32)
            return out, out_sr
    return data, src_sr


def _to_stereo_2d(data: np.ndarray) -> np.ndarray:
    if data.ndim == 1:
        return np.column_stack((data, data)).astype(np.float32)
    if data.shape[1] == 1:
        return np.repeat(data, 2, axis=1).astype(np.float32)
    if data.shape[1] == 2:
        return data.astype(np.float32)
    return data[:, :2].astype(np.float32)


def measure_cut_norm_gain_db(
    layer_specs: list[dict[str, Any]],
    start_frame: int,
    end_frame: int,
    *,
    normalize: bool,
    target_peak_db: float,
    export_mode: str = "mix",
    pre_gain_db: float = 0.0,
    volume: float = 1.0,
    vault_store: Path | None = None,
    vault_store_for_uid: Callable[[str], Optional[Path]] | None = None,
) -> tuple[float, int, int]:
    """Read `[start_frame, end_frame)` once to compute exact uniform normalization gain offset in dB.

    Returns `(norm_gain_db, sample_rate, channels)`.
    """
    if not layer_specs:
        raise ValueError("No source layers provided for virtual cut")
    global_vol = max(0.0, min(1.0, float(volume)))
    global_gain = (10.0 ** (float(pre_gain_db) / 20.0)) * global_vol

    any_solo = any(bool(l.get("solo", False)) for l in layer_specs)
    active = [
        l for l in layer_specs
        if (bool(l.get("solo", False)) if any_solo else not bool(l.get("muted", False)))
    ]
    if not active:
        raise ValueError("Unmute or solo at least one track before creating a virtual cut")

    if export_mode == "multitrack" and len(layer_specs) >= 2:
        max_peak = 0.0
        out_sr = 48000
        out_ch = 1
        for ls in active:
            src_path = resolve_cut_source_path(
                ls.get("portable_uri"),
                vault_store=vault_store,
                fallback_path=ls.get("filepath"),
                vault_store_for_uid=vault_store_for_uid,
                vault_uid=ls.get("vault_uid"),
            )
            if src_path is None:
                raise ValueError(f"Source file unavailable for layer '{ls.get('label') or ''}'")
            data, out_sr = _read_slice_2d(src_path, start_frame, end_frame)
            out_ch = max(out_ch, int(data.shape[1]) if data.ndim == 2 else 1)
            l_gain = (10.0 ** (float(ls.get("pre_gain_db", 0.0)) / 20.0)) * max(0.0, min(1.0, float(ls.get("volume", 1.0)))) * global_gain
            if data.size:
                max_peak = max(max_peak, float(np.max(np.abs(data * l_gain))))
        norm_db = 0.0
        if normalize and max_peak > 0.0:
            norm_db = float(target_peak_db) - 20.0 * math.log10(max_peak)
        return round(norm_db, 4), out_sr, out_ch

    if len(active) == 1 and len(layer_specs) == 1:
        ls = active[0]
        src_path = resolve_cut_source_path(
            ls.get("portable_uri"),
            vault_store=vault_store,
            fallback_path=ls.get("filepath"),
            vault_store_for_uid=vault_store_for_uid,
            vault_uid=ls.get("vault_uid"),
        )
        if src_path is None:
            raise ValueError("Source audio file is unavailable")
        data, out_sr = _read_slice_2d(src_path, start_frame, end_frame)
        out_ch = int(data.shape[1]) if data.ndim == 2 else 1
        pk = float(np.max(np.abs(data * global_gain))) if data.size else 0.0
        norm_db = 0.0
        if normalize and pk > 0.0:
            norm_db = float(target_peak_db) - 20.0 * math.log10(pk)
        return round(norm_db, 4), out_sr, out_ch

    # Multi-layer flattened mix
    frame_count = max(1, int(end_frame) - int(start_frame))
    mix: np.ndarray | None = None
    out_sr = 48000
    for ls in active:
        src_path = resolve_cut_source_path(
            ls.get("portable_uri"),
            vault_store=vault_store,
            fallback_path=ls.get("filepath"),
            vault_store_for_uid=vault_store_for_uid,
            vault_uid=ls.get("vault_uid"),
        )
        if src_path is None:
            raise ValueError(f"Source file unavailable for layer '{ls.get('label') or ''}'")
        data, l_sr = _read_slice_2d(src_path, start_frame, end_frame)
        out_sr = l_sr
        stereo = _to_stereo_2d(data)
        if mix is None:
            mix = np.zeros((frame_count, 2), dtype=np.float32)
        n = min(frame_count, len(stereo))
        if n > 0:
            l_gain = (10.0 ** (float(ls.get("pre_gain_db", 0.0)) / 20.0)) * max(0.0, min(1.0, float(ls.get("volume", 1.0))))
            mix[:n] += stereo[:n] * l_gain
    if mix is None:
        return 0.0, out_sr, 2
    pk = float(np.max(np.abs(mix * global_gain))) if mix.size else 0.0
    norm_db = 0.0
    if normalize and pk > 0.0:
        norm_db = float(target_peak_db) - 20.0 * math.log10(pk)
    return round(norm_db, 4), out_sr, 2


def cut_metadata(path: str | Path) -> dict[str, Any]:
    """Header-only metadata read from `.gcut` JSON (zero source audio I/O)."""
    doc = read_cut_file(path)
    sr = max(1, int(doc.get("sample_rate") or 48000))
    start_f = int(doc.get("start_frame") or 0)
    end_f = max(start_f, int(doc.get("end_frame") or start_f))
    frames = max(0, end_f - start_f)
    layers = doc.get("layers") or []
    export_mode = str(doc.get("export_mode") or ("multitrack" if len(layers) >= 2 else "mix"))
    is_mt = export_mode == "multitrack" and len(layers) >= 2
    dur = float(doc.get("duration_seconds") or (frames / float(sr) if sr else 0.0))
    channels = int(doc.get("channels") or (1 if is_mt else 2))
    return {
        "duration_seconds": dur,
        "sample_rate": sr,
        "frames": frames,
        "channels": channels,
        "is_multitrack": is_mt,
        "layer_count": len(layers) if is_mt else 0,
        "export_mode": export_mode,
        "virtual_cut": True,
    }


def _pcm_cache_put(key: tuple[Any, ...], pcm: np.ndarray, sr: int, chash: int) -> None:
    global _PCM_CACHE_BYTES
    nbytes = int(pcm.nbytes)
    if nbytes > _MAX_PCM_CACHE_BYTES // 2:
        return
    with _PCM_CACHE_LOCK:
        old = _PCM_CACHE.pop(key, None)
        if old is not None:
            _PCM_CACHE_BYTES = max(0, _PCM_CACHE_BYTES - old[3])
        _PCM_CACHE[key] = (pcm, sr, chash, nbytes)
        _PCM_CACHE_BYTES += nbytes
        while _PCM_CACHE_BYTES > _MAX_PCM_CACHE_BYTES and _PCM_CACHE:
            _, evicted = _PCM_CACHE.popitem(last=False)
            _PCM_CACHE_BYTES = max(0, _PCM_CACHE_BYTES - evicted[3])


def load_cut_layer_pcm(
    cut_path_or_doc: str | Path | dict[str, Any],
    *,
    layer_index: int | None = None,
    target_sr: int | None = None,
    vault_store: Path | None = None,
    vault_store_for_uid: Callable[[str], Optional[Path]] | None = None,
    apply_layer_gains: bool = True,
) -> tuple[np.ndarray, int, int]:
    """Load ONLY `[start_frame, end_frame)` from source audio into a cached planar float32 array.

    Returns `(pcm, sample_rate, content_hash_u64)` where `pcm` has shape `(frames,)` for mono
    or `(channels, frames)` for multi-channel.
    """
    doc, doc_key, sig, eff_store = _resolve_doc_and_sig(cut_path_or_doc, vault_store=vault_store)
    cache_key = (doc_key, sig[0], sig[1], layer_index, int(target_sr) if target_sr else 0, bool(apply_layer_gains))
    with _PCM_CACHE_LOCK:
        cached = _PCM_CACHE.get(cache_key)
        if cached is not None:
            _PCM_CACHE.move_to_end(cache_key)
            return cached[0], cached[1], cached[2]

    start_f = int(doc.get("start_frame") or 0)
    end_f = int(doc.get("end_frame") or start_f)
    frame_count = max(1, end_f - start_f)
    base_sr = max(1, int(doc.get("sample_rate") or 48000))
    norm_db = float(doc.get("norm_gain_db") or 0.0)
    norm_lin = 10.0 ** (norm_db / 20.0)
    global_gain = (10.0 ** (float(doc.get("pre_gain_db") or 0.0) / 20.0)) * max(
        0.0, min(1.0, float(1.0 if doc.get("volume") is None else doc["volume"]))
    )
    layers = doc.get("layers") or []

    if layer_index is not None:
        if layer_index < 0 or layer_index >= len(layers):
            raise ValueError(f"Virtual cut layer index {layer_index} out of range")
        layer = layers[layer_index]
        src_path = resolve_cut_source_path(
            layer.get("portable_uri"),
            vault_store=eff_store,
            vault_store_for_uid=vault_store_for_uid,
            vault_uid=layer.get("vault_uid"),
        )
        if src_path is None:
            raise FileNotFoundError(
                f"Source file for layer '{layer.get('label') or layer_index}' is missing or its vault is offline"
            )
        data, out_sr = _read_slice_2d(src_path, start_f, end_f, target_sr=target_sr)
        if apply_layer_gains:
            l_gain = (10.0 ** (float(layer.get("pre_gain_db") or 0.0) / 20.0)) * max(
                0.0, min(1.0, float(1.0 if layer.get("volume") is None else layer["volume"]))
            )
            scale = l_gain * global_gain * norm_lin
        else:
            # Mixer bus (`ch-*`) owns live layer pre-gain/volume/mute; apply only static uniform norm offset
            scale = norm_lin
        scaled = np.clip(data * scale, -1.0, 1.0).astype(np.float32)
        pcm = scaled[:, 0].copy() if scaled.shape[1] == 1 else np.ascontiguousarray(np.moveaxis(scaled, -1, 0))
    elif not layers:
        src_path = resolve_cut_source_path(
            doc.get("source_portable_uri"),
            vault_store=eff_store,
            vault_store_for_uid=vault_store_for_uid,
            vault_uid=doc.get("source_vault_uid"),
        )
        if src_path is None:
            raise FileNotFoundError(
                f"Source audio in vault '{doc.get('source_vault_name') or ''}' is missing or offline"
            )
        data, out_sr = _read_slice_2d(src_path, start_f, end_f, target_sr=target_sr)
        scale = (global_gain * norm_lin) if apply_layer_gains else norm_lin
        scaled = np.clip(data * scale, -1.0, 1.0).astype(np.float32)
        pcm = scaled[:, 0].copy() if scaled.shape[1] == 1 else np.ascontiguousarray(np.moveaxis(scaled, -1, 0))
    else:
        any_solo = any(bool(l.get("solo", False)) for l in layers)
        active = [
            l for l in layers
            if (bool(l.get("solo", False)) if any_solo else not bool(l.get("muted", False)))
        ]
        out_sr = int(target_sr or base_sr)
        expected_frames = max(1, int(round(frame_count * (float(out_sr) / float(base_sr))))) if out_sr != base_sr else frame_count
        mix = np.zeros((expected_frames, 2), dtype=np.float32)
        for layer in active:
            src_path = resolve_cut_source_path(
                layer.get("portable_uri"),
                vault_store=eff_store,
                vault_store_for_uid=vault_store_for_uid,
                vault_uid=layer.get("vault_uid"),
            )
            if src_path is None:
                raise FileNotFoundError(
                    f"Source file for layer '{layer.get('label') or ''}' is missing or its vault is offline"
                )
            data, actual_sr = _read_slice_2d(src_path, start_f, end_f, target_sr=out_sr)
            out_sr = actual_sr
            stereo = _to_stereo_2d(data)
            n = min(expected_frames, len(stereo))
            if n > 0:
                l_gain = (10.0 ** (float(layer.get("pre_gain_db") or 0.0) / 20.0)) * max(
                    0.0, min(1.0, float(1.0 if layer.get("volume") is None else layer["volume"]))
                )
                mix[:n] += stereo[:n] * l_gain
        scale = global_gain * norm_lin
        scaled = np.clip(mix * scale, -1.0, 1.0).astype(np.float32)
        pcm = np.ascontiguousarray(np.moveaxis(scaled, -1, 0))

    chash = _content_hash_u64(
        f"{doc_key}|{sig[0]}|{sig[1]}|{layer_index}|{out_sr}|{apply_layer_gains}|{start_f}|{end_f}|{norm_db:.4f}"
    )
    _pcm_cache_put(cache_key, pcm, out_sr, chash)
    return pcm, out_sr, chash


def _pcm_to_2d(pcm: np.ndarray) -> np.ndarray:
    return pcm.reshape(-1, 1) if pcm.ndim == 1 else np.moveaxis(pcm, 0, -1)


def cut_peaks(
    path: str | Path,
    *,
    columns: int = 1024,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    layer_index: int | None = None,
    vault_store: Path | None = None,
) -> tuple[list[float], float]:
    """Return interleaved `[min0, max0, ...]` peaks and duration in seconds."""
    pcm, sr, _ = load_cut_layer_pcm(path, layer_index=layer_index, vault_store=vault_store, apply_layer_gains=True)
    data = _pcm_to_2d(pcm)
    total = int(len(data))
    dur = float(total) / float(sr) if sr else 0.0
    if total == 0:
        return [], dur
    s = max(0, min(total - 1, int(round(max(0.0, float(start_sec)) * sr))))
    e = total if float(end_sec or 0.0) <= float(start_sec or 0.0) else max(s + 1, min(total, int(round(float(end_sec) * sr))))
    sl = data[s:e]
    cols = max(1, min(int(columns), len(sl)))
    bucket = max(1, math.ceil(len(sl) / cols))
    flat: list[float] = []
    for i in range(0, len(sl), bucket):
        chunk = sl[i : i + bucket]
        flat.append(float(np.min(chunk)))
        flat.append(float(np.max(chunk)))
    return flat, dur


def cut_waveform_pairs(
    path: str | Path,
    *,
    resolution: int = 1200,
    start_frame: int | None = None,
    end_frame: int | None = None,
    layer_index: int | None = None,
    vault_store: Path | None = None,
) -> dict[str, Any]:
    """Return waveform payload matching `gaia.media_editor.waveform_for_path`."""
    pcm, sr, _ = load_cut_layer_pcm(path, layer_index=layer_index, vault_store=vault_store, apply_layer_gains=True)
    data = _pcm_to_2d(pcm)
    frames = int(len(data))
    channels = int(data.shape[1]) if data.ndim == 2 else 1
    dur = float(frames) / float(sr) if sr else 0.0
    r_start = max(0, min(frames, int(start_frame or 0)))
    r_end = max(0, min(frames, int(end_frame if end_frame is not None else frames)))
    if r_end <= r_start and frames:
        raise ValueError("Waveform range end must be greater than its start")
    sl = data[r_start:r_end]
    res = max(64, min(10_000, int(resolution or 1200)))
    bucket = max(1, math.ceil(max(1, len(sl)) / res))
    peaks = []
    for i in range(0, len(sl), bucket):
        chunk = sl[i : i + bucket]
        if len(chunk):
            peaks.append([float(np.min(chunk)), float(np.max(chunk))])
    return {
        "frames": frames,
        "start_frame": r_start,
        "end_frame": r_end,
        "bucket_size": bucket,
        "sample_rate": sr,
        "channels": channels,
        "duration_seconds": dur,
        "peaks": peaks,
    }


def render_cut_wav_bytes(
    path: str | Path,
    *,
    layer_index: int | None = None,
    subtype: str = "PCM_16",
    vault_store: Path | None = None,
) -> tuple[bytes, int]:
    """Render a virtual `.gcut` slice into in-memory WAV bytes (zero disk writes)."""
    pcm, sr, _ = load_cut_layer_pcm(path, layer_index=layer_index, vault_store=vault_store, apply_layer_gains=True)
    data = _pcm_to_2d(pcm)
    buf = io.BytesIO()
    sf.write(buf, data, sr, format="WAV", subtype=subtype)
    return buf.getvalue(), sr
