"""Type-dispatched metadata and signal analysis registry for GAIA assets."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from . import collection_importer, integrity, midi_parser, text_analyzer, track_analyzer

logger = logging.getLogger(__name__)


def attach_track_loudness(
    analysis: dict[str, Any],
    path: Path,
    *,
    db_item: Any = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    """Compute or reuse EBU R128 loudness metrics and attach them to ``analysis``."""
    try:
        current_hash = file_hash or integrity.calculate_file_hash(str(path))
    except Exception:
        current_hash = file_hash

    if not force and db_item is not None and track_analyzer.has_track_loudness(db_item):
        existing_hash = getattr(db_item, "loudness_file_hash", None) or getattr(db_item, "file_hash", None)
        if existing_hash and current_hash and existing_hash == current_hash:
            analysis.update(track_analyzer.extract_track_loudness(db_item))
            analysis["loudness_file_hash"] = existing_hash
            return analysis

    try:
        metrics = track_analyzer.analyze_track_loudness(path)
        analysis.update(metrics)
        if current_hash:
            analysis["loudness_file_hash"] = current_hash
    except Exception as exc:
        logger.warning("Track loudness analysis skipped for %s: %s", path, exc)
    return analysis


def analyze_reclassified_track(path: Path, db_item: Any) -> dict[str, Any] | None:
    """Analyze a newly reclassified track if its file exists and metrics are empty."""
    if not path.is_file() or track_analyzer.has_track_loudness(db_item):
        return None
    try:
        metrics = track_analyzer.analyze_track_loudness(path)
        result: dict[str, Any] = dict(metrics)
        try:
            result["loudness_file_hash"] = integrity.calculate_file_hash(str(path))
        except Exception:
            pass
        return result
    except Exception as exc:
        logger.warning("Reclassified track loudness analysis failed for %s: %s", path, exc)
        return None


def _analyze_sample(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    return collection_importer.analyze_audio_file(path, duration_seconds=duration_seconds)


def _analyze_audio(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    analysis = collection_importer.analyze_audio_file(path, duration_seconds=duration_seconds)
    if analysis.get("type") == "track":
        attach_track_loudness(analysis, path, db_item=db_item, force=force, file_hash=file_hash)
    return analysis


def _analyze_track(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    analysis = collection_importer.analyze_audio_file(path, duration_seconds=duration_seconds)
    analysis["type"] = "track"
    attach_track_loudness(analysis, path, db_item=db_item, force=force, file_hash=file_hash)
    return analysis


def _analyze_video(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    return collection_importer.analyze_video_file(path, duration_seconds=duration_seconds)


def _analyze_midi(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    analysis = text_analyzer.analyze_path(str(path), duration_seconds=duration_seconds)
    midi_values = midi_parser.parse_midi_file(str(path))
    analysis["bpm"] = midi_values.get("bpm") or analysis.get("bpm")
    role = text_analyzer.key_role(str(path), False, analysis.get("tags", []))
    analysis["key"] = text_analyzer.normalize_key_for_role(
        midi_values.get("key") or analysis.get("key"), role
    )
    analysis["type"] = "midi"
    return analysis


def _analyze_default(
    path: Path,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    suffix = path.suffix.casefold()
    if suffix in collection_importer.AUDIO_EXTENSIONS:
        return _analyze_audio(
            path,
            db_item=db_item,
            duration_seconds=duration_seconds,
            force=force,
            file_hash=file_hash,
        )
    if suffix in collection_importer.VIDEO_EXTENSIONS:
        return _analyze_video(
            path,
            db_item=db_item,
            duration_seconds=duration_seconds,
            force=force,
            file_hash=file_hash,
        )
    return text_analyzer.analyze_path(str(path), duration_seconds=duration_seconds)


TYPE_ANALYZERS: dict[str, Callable[..., dict[str, Any]]] = {
    "sample": _analyze_sample,
    "audio": _analyze_audio,
    "track": _analyze_track,
    "video": _analyze_video,
    "midi": _analyze_midi,
}


def analyze_item_by_type(
    path: Path,
    item_type: str | None,
    *,
    db_item: Any = None,
    duration_seconds: float | None = None,
    force: bool = True,
    file_hash: str | None = None,
) -> dict[str, Any]:
    """Dispatch file analysis to the registered analyzer for ``item_type``."""
    analyzer = TYPE_ANALYZERS.get((item_type or "").casefold(), _analyze_default)
    return analyzer(
        path,
        db_item=db_item,
        duration_seconds=duration_seconds,
        force=force,
        file_hash=file_hash,
    )
