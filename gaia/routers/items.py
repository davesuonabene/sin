from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import List
import os
import re
import sys
import subprocess
import time
from pathlib import Path, PurePosixPath
import uuid
import json
import datetime
from collections import Counter

from .. import (
    catalog,
    collection_importer,
    crud,
    deletion_service,
    history_service,
    link_kinds,
    link_service,
    mime_types,
    schemas,
    models,
    database,
    integrity,
    paths,
    text_analyzer,
    midi_parser,
    multitrack_analyzer,
    portable_vaults,
    project_service,
    reference_service,
    track_analyzer,
    type_analyzers,
    type_registry,
    vaults,
)
from ..import_jobs import ImportPreviewError, import_job_manager
import threading
from concurrent.futures import ThreadPoolExecutor

router = APIRouter(
    prefix="/items",
    tags=["items"],
)

class BatchAnalysisTaskManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._tasks = {}
        self._executor = ThreadPoolExecutor(max_workers=4)

    def create_task(self, targets: list, children_found: int = 0) -> str:
        task_id = uuid.uuid4().hex
        task_info = {
            "task_id": task_id,
            "total": len(targets),
            "children_found": children_found,
            "completed": 0,
            "failed": 0,
            "current_title": "",
            "status": "running",
            "updated_items": [],
            "errors": [],
            "cancelled": False,
        }
        with self._lock:
            self._tasks[task_id] = task_info

        self._executor.submit(self._run_batch, task_id, targets)
        return task_id

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            return {
                **task,
                "updated_items": list(task["updated_items"]),
                "errors": list(task.get("errors", [])),
            }

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if task:
                task["cancelled"] = True
                task["status"] = "cancelled"
                return True
        return False

    def _run_batch(self, task_id: str, targets: list):
        db = database.SessionLocal()
        analyzed_collection_ids = set()
        pending_collection_contents = {}
        try:
            for target in targets:
                with self._lock:
                    task = self._tasks.get(task_id)
                    if not task or task.get("cancelled"):
                        break

                kind = target.get("kind", "item")
                item_id = target.get("item_id")
                content_index = target.get("content_index")

                try:
                    db_item = crud.get_item(db, item_id=item_id)
                    if not db_item:
                        with self._lock:
                            task["failed"] += 1
                            task["completed"] += 1
                            task["errors"].append({"item_id": item_id, "error": "Item not found"})
                        continue

                    if kind == "content" and content_index is not None and isinstance(db_item, models.FolderItem):
                        content, _ = _get_collection_content(db_item, content_index)
                        title = content.get("title") or content.get("filename", "")
                        with self._lock:
                            task["current_title"] = title

                        analyzed = _analyze_collection_content(db_item, content)
                        _propagate_content_analysis(db, db_item, analyzed)
                        if db_item.id not in pending_collection_contents:
                            pending_collection_contents[db_item.id] = list(db_item.contents or [])
                        pending_collection_contents[db_item.id] = [
                            analyzed if entry.get("index") == content_index else entry
                            for entry in pending_collection_contents[db_item.id]
                        ]
                        analyzed_collection_ids.add(db_item.id)

                        with self._lock:
                            task["completed"] += 1
                            task["updated_items"].append({
                                "kind": "content",
                                "item_id": item_id,
                                "content_index": content_index,
                                "content": analyzed,
                            })
                    elif isinstance(db_item, models.FolderItem):
                        # This fallback keeps API callers safe when they send a
                        # container target without first expanding its children.
                        title = db_item.title or Path(db_item.absolute_path).name
                        with self._lock:
                            task["current_title"] = title
                        contents = _analyze_collection_contents(db, db_item)
                        _finalize_collection_analysis(db, db_item, contents)
                        with self._lock:
                            task["completed"] += 1
                    else:
                        title = Path(db_item.absolute_path).name
                        with self._lock:
                            task["current_title"] = title

                        updated_db_item = _analyze_and_update_item(db, db_item)

                        with self._lock:
                            task["completed"] += 1
                            task["updated_items"].append({
                                "kind": "item",
                                "item_id": item_id,
                                "item": crud.item_summary(updated_db_item),
                            })

                except Exception as exc:
                    with self._lock:
                        task["failed"] += 1
                        task["completed"] += 1
                        task["errors"].append({"item_id": item_id, "error": str(exc) or exc.__class__.__name__})

            with self._lock:
                task = self._tasks.get(task_id)
                cancelled = not task or task.get("cancelled")

            if not cancelled:
                # Content targets update their child rows incrementally. Once
                # all of a pack's children are done, refresh its derived type
                # and tags from those updated rows.
                for collection_id in analyzed_collection_ids:
                    collection = crud.get_item(db, collection_id)
                    if isinstance(collection, models.FolderItem):
                        final_contents = pending_collection_contents.get(collection_id)
                        _finalize_collection_analysis(db, collection, contents=final_contents)

            with self._lock:
                task = self._tasks.get(task_id)
                if task and task["status"] != "cancelled":
                    task["status"] = "failed" if task["total"] and task["failed"] >= task["total"] else "completed"
                    task["current_title"] = ""
        except Exception as exc:
            with self._lock:
                task = self._tasks.get(task_id)
                if task and task["status"] != "cancelled":
                    task["status"] = "failed"
                    task["current_title"] = ""
                    task["errors"].append({"error": str(exc) or exc.__class__.__name__})
        finally:
            db.close()

batch_task_manager = BatchAnalysisTaskManager()

def _vault_for_request(db: Session, vault_id: int | None):
    if vault_id is None:
        return vaults.ensure_default_vault(db)
    vault = vaults.get_vault(db, vault_id)
    if not vault:
        raise HTTPException(status_code=404, detail="Vault not found")
    return vault


SEQUENCE_CHANNEL_KEYS = ("on", "probability", "offset", "velocity", "subdivisions")


def _validated_sequence_document(req: schemas.SequenceSaveRequest) -> dict:
    name = req.name.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}", name):
        raise HTTPException(
            status_code=400,
            detail="Sequence names must be 1-64 letters, numbers, spaces, underscores, or hyphens.",
        )
    if req.format != "sin-sequence" or req.version != 1:
        raise HTTPException(status_code=400, detail="Unsupported sequence format or version")
    if not req.channels:
        raise HTTPException(status_code=400, detail="A sequence needs at least one channel")

    normalized_channels = []
    for channel in req.channels:
        if not isinstance(channel, dict):
            raise HTTPException(status_code=400, detail="Each sequence channel must be an object")
        normalized = {}
        step_count = None
        for key in SEQUENCE_CHANNEL_KEYS:
            values = channel.get(key)
            if not isinstance(values, list) or not values:
                raise HTTPException(status_code=400, detail=f"Sequence channel is missing {key} values")
            if len(values) > 256:
                raise HTTPException(status_code=400, detail="Sequences may contain at most 256 steps")
            if step_count is None:
                step_count = len(values)
            elif len(values) != step_count:
                raise HTTPException(status_code=400, detail="All parameter arrays in a channel must have equal length")
            if not all(isinstance(value, (int, float, bool)) for value in values):
                raise HTTPException(status_code=400, detail=f"Sequence {key} values must be numeric")
            normalized[key] = values
        normalized_channels.append(normalized)

    return {
        "format": "sin-sequence",
        "version": 1,
        "name": name,
        "channels": normalized_channels,
    }


@router.post("/save-sequence", response_model=schemas.Item)
def save_sequence(req: schemas.SequenceSaveRequest, db: Session = Depends(database.get_db)):
    """Persist a SIN sequence in GAIA's default vault and register it as an asset."""
    document = _validated_sequence_document(req)
    vault = vaults.ensure_default_vault(db)
    sequence_dir = (vaults.vault_store(vault) / "sequences").resolve()
    sequence_dir.mkdir(parents=True, exist_ok=True)
    seq_folder = (
        db.query(models.FolderItem)
        .filter(
            models.FolderItem.vault_id == vault.id,
            models.FolderItem.absolute_path == str(sequence_dir),
        )
        .first()
    )
    if not seq_folder:
        seq_folder = models.FolderItem(
            absolute_path=str(sequence_dir),
            vault_id=vault.id,
            parent_id=None,
            title="sequences",
            source_kind="managed",
            source_path=str(sequence_dir),
            content_count=0,
            type="folder",
            storage_mode="managed",
            availability="ready",
            metadata_json=json.dumps({
                "is_folder": True,
                "profile_id": "folder",
                "profile_label": "Folder",
            }),
        )
        db.add(seq_folder)
        db.flush()

    target = sequence_dir / f"{document['name']}.seq"
    temporary = sequence_dir / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(json.dumps(document, indent=2), encoding="utf-8")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()

    absolute_path = str(target.resolve())
    file_hash = integrity.calculate_file_hash(absolute_path)
    size_bytes = target.stat().st_size
    existing = crud.get_item_by_path(db, absolute_path=absolute_path, vault_id=vault.id)
    if existing:
        existing.file_hash = file_hash
        existing.size_bytes = size_bytes
        existing.parent_id = seq_folder.id
        existing.mime_type = "application/x-sin-sequence+json"
        existing.updated_at = datetime.datetime.utcnow()
        db.commit()
        db.refresh(existing)
        vaults.log_import(db, vault.id, absolute_path, "updated", "sequence_saved", existing.id)
        return existing

    item = schemas.ItemCreate(
        absolute_path=absolute_path,
        vault_id=vault.id,
        parent_id=seq_folder.id,
        file_hash=file_hash,
        size_bytes=size_bytes,
        mime_type="application/x-sin-sequence+json",
        type="sequence",
    )
    result = crud.create_item(db, item)
    seq_folder.content_count = db.query(models.Item).filter(models.Item.parent_id == seq_folder.id).count()
    db.commit()
    vaults.log_import(db, vault.id, absolute_path, "imported", "sequence_saved", result.id)
    return result


def _collection_tags(contents: list[dict]) -> list[str]:
    media = [entry for entry in contents if entry.get("type") in {"audio", "sample", "midi"}]
    counts = Counter(tag for entry in media for tag in entry.get("tags", []))
    threshold = max(2, round(len(media) * 0.03))
    tags = [tag for tag, count in counts.most_common() if count >= threshold and tag not in {"Loop", "MIDI"}][:6]
    return tags


def _get_collection_content(db_item, content_index: int, db: Session | None = None):
    if not isinstance(db_item, models.FolderItem):
        raise HTTPException(status_code=400, detail="Item is not a collection")
    contents = getattr(db_item, "contents", []) or []
    content = next((entry for entry in contents if entry.get("index") == content_index), None)
    if not content and db is not None:
        child = db.query(models.Item).filter(models.Item.parent_id == db_item.id, models.Item.id == content_index).first()
        if not child:
            children = (
                db.query(models.Item)
                .filter(models.Item.parent_id == db_item.id)
                .order_by(models.Item.absolute_path, models.Item.id)
                .all()
            )
            if 0 <= content_index < len(children):
                child = children[content_index]
        if child:
            content = crud._child_content(db_item, child, fallback_index=content_index)
            candidate = os.path.abspath(child.absolute_path)
            if os.path.isfile(candidate):
                return content, candidate

    if not content:
        raise HTTPException(status_code=404, detail="Collection content not found")

    if db is not None and content.get("child_id"):
        child = db.query(models.Item).filter(models.Item.id == content["child_id"]).first()
        if child and child.absolute_path and os.path.isfile(child.absolute_path):
            return content, os.path.abspath(child.absolute_path)

    relative_path = content.get("relative_path", "")
    candidate = os.path.abspath(os.path.join(db_item.absolute_path, relative_path))
    collection_root = os.path.abspath(db_item.absolute_path)
    if not os.path.isfile(candidate):
        stripped_rel = re.sub(r'^extracted/[^/]+/', '', relative_path)
        alt_path = os.path.abspath(os.path.join(collection_root, stripped_rel))
        if os.path.isfile(alt_path):
            candidate = alt_path

    if os.path.commonpath([collection_root, candidate]) != collection_root or not os.path.isfile(candidate):
        raise HTTPException(status_code=404, detail="Collection content is missing on disk")
    return content, candidate


def _clean_tags(values: list[str] | None) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in (values or []) if value and value.strip()))[:24]


def _request_fields(req) -> set[str]:
    return set(req.model_fields_set) if hasattr(req, "model_fields_set") else set(req.__fields_set__)


def _analysis_attributes(db_item: models.Item, analysis: dict) -> dict:
    attributes = dict(getattr(db_item, "attributes", {}) or {})
    summary = {
        "is_loop": bool(analysis.get("is_loop")),
        "bpm": analysis.get("bpm"),
        "key": analysis.get("key"),
    }
    if analysis.get("duration_seconds") is not None:
        summary["duration_seconds"] = analysis.get("duration_seconds")
    attributes["analysis"] = summary
    embedded_metadata = dict(analysis.get("audio_metadata") or {})
    if embedded_metadata:
        existing_metadata = dict(attributes.get("audio_metadata") or {})
        if "title" not in existing_metadata and attributes.get("title"):
            existing_metadata["title"] = attributes["title"]
        merged_metadata = dict(embedded_metadata)
        for k, v in existing_metadata.items():
            if v is not None and (not isinstance(v, str) or v.strip() != ""):
                merged_metadata[k] = v
        attributes["audio_metadata"] = merged_metadata
    return attributes


def _analysis_update_request(db_item: models.Item, analysis: dict) -> schemas.ItemUpdate:
    existing_tags = [tag.name for tag in (getattr(db_item, "tags", []) or [])]
    seen_tags = {t.casefold() for t in existing_tags}
    merged_tags = list(existing_tags)
    for tag in analysis.get("tags", []):
        cleaned = tag.strip() if isinstance(tag, str) else ""
        if cleaned and cleaned.casefold() not in seen_tags:
            seen_tags.add(cleaned.casefold())
            merged_tags.append(cleaned)
    values = {"tags": merged_tags[:24]}

    if db_item.type == "sample":
        sample_updates = {
            "attributes": _analysis_attributes(db_item, analysis),
        }
        existing_bpm = getattr(db_item, "bpm", None)
        if existing_bpm is None and analysis.get("bpm") is not None:
            sample_updates["bpm"] = analysis.get("bpm")
        existing_key = (getattr(db_item, "key", None) or "").strip()
        if not existing_key and analysis.get("key"):
            sample_updates["key"] = analysis.get("key")
        sample_updates["is_loop"] = bool(getattr(db_item, "is_loop", False) or analysis.get("is_loop"))
        values.update(sample_updates)
    elif db_item.type in {"audio", "track"}:
        values["attributes"] = _analysis_attributes(db_item, analysis)
        if db_item.type == "audio" and analysis.get("type") == "track":
            values["type"] = "track"
        if db_item.type == "track" or values.get("type") == "track":
            for field in (*track_analyzer.TRACK_LOUDNESS_FIELDS, "loudness_file_hash"):
                if field in analysis:
                    values[field] = analysis[field]
    elif db_item.type == "video":
        attributes = dict(getattr(db_item, "attributes", {}) or {})
        if analysis.get("video_metadata"):
            attributes["video_metadata"] = analysis["video_metadata"]
        summary = dict(attributes.get("analysis") or {})
        if analysis.get("duration_seconds") is not None:
            summary["duration_seconds"] = analysis["duration_seconds"]
        if summary:
            attributes["analysis"] = summary
        values["attributes"] = attributes
    elif db_item.type == "midi":
        existing_bpm = getattr(db_item, "bpm", None)
        if existing_bpm is None and analysis.get("bpm") is not None:
            values["bpm"] = analysis.get("bpm")
        existing_key = (getattr(db_item, "key", None) or "").strip()
        if not existing_key and analysis.get("key"):
            values["key"] = analysis.get("key")
    return schemas.ItemUpdate(**values)


def _analyze_and_update_item(db: Session, db_item: models.Item, *, force: bool = True):
    """Run the one canonical type-dispatched file-analysis path used by single and batch requests."""
    path = Path(db_item.absolute_path)
    if not path.is_file():
        raise FileNotFoundError("Asset is missing on disk")

    analysis = type_analyzers.analyze_item_by_type(
        path,
        db_item.type,
        db_item=db_item,
        force=force,
    )
    return _apply_item_update(db_item, _analysis_update_request(db_item, analysis), db)


def _apply_item_update(db_item, req: schemas.ItemUpdate, db: Session, *, commit: bool = True):
    portable_vaults.ensure_vault_online(db, db_item.vault_id)
    fields = _request_fields(req)
    if "title" in fields and isinstance(db_item, models.ProjectItem):
        if fields != {"title"}:
            raise HTTPException(status_code=400, detail="Rename a project separately from other metadata changes")
        try:
            return project_service.rename_project(db, db_item.id, req.title or "")
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    requested_type = req.type if "type" in fields else None
    current_effective_type = crud.effective_item_type(db_item)
    reclassified_to_track = False
    if requested_type and (requested_type != db_item.type or requested_type != current_effective_type):
        if db_item.type in {"audio", "sample", "track"} and requested_type in {"audio", "sample", "track"}:
            prev_type = db_item.type
            db_item = crud.reclassify_audio(db, db_item.id, requested_type)
            reclassified_to_track = prev_type != "track" and requested_type == "track"
        elif db_item.type in crud.CONTAINER_RECLASSIFY_TYPES and requested_type in crud.CONTAINER_TARGET_TYPES:
            try:
                db_item = crud.reclassify_container(db, db_item.id, requested_type)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=400, detail="This asset cannot be changed to the selected type")

    if "title" in fields:
        display_title = (req.title or "").strip() or Path(db_item.absolute_path).name
        if isinstance(db_item, models.FolderItem):
            db_item.title = display_title
        else:
            attributes = dict(db_item.attributes or {})
            if db_item.type in {"audio", "track", "sample"}:
                audio_metadata = dict(attributes.get("audio_metadata") or {})
                audio_metadata["title"] = display_title
                attributes["audio_metadata"] = audio_metadata
            else:
                attributes["title"] = display_title
            db_item.attributes = attributes
            db_item.title = display_title
    if "bpm" in fields:
        if req.bpm is not None and not 20 <= req.bpm <= 400:
            raise HTTPException(status_code=400, detail="BPM must be between 20 and 400")
        if db_item.type == "audio":
            attributes = dict(db_item.attributes or {})
            analysis = dict(attributes.get("analysis") or {})
            analysis["bpm"] = req.bpm
            attributes["analysis"] = analysis
            db_item.attributes = attributes
        elif hasattr(db_item, "bpm"):
            db_item.bpm = req.bpm
        else:
            raise HTTPException(status_code=400, detail="This asset type does not store BPM")
    if "key" in fields:
        key = (req.key or "").strip() or None
        if db_item.type == "audio":
            attributes = dict(db_item.attributes or {})
            analysis = dict(attributes.get("analysis") or {})
            analysis["key"] = key
            attributes["analysis"] = analysis
            db_item.attributes = attributes
        elif hasattr(db_item, "key"):
            db_item.key = key
        else:
            raise HTTPException(status_code=400, detail="This asset type does not store a musical key")

    if "is_loop" in fields:
        if db_item.type != "sample":
            raise HTTPException(status_code=400, detail="Only samples store loop metadata")
        db_item.is_loop = bool(req.is_loop)

    if "rating" in fields:
        if not crud.supports_rating(db_item):
            raise HTTPException(status_code=400, detail="Folders do not store a rating")
        try:
            db_item.rating = crud.normalize_rating(req.rating)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "color" in fields:
        try:
            db_item.color = crud.normalize_color(req.color)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "attributes" in fields:
        attributes = dict(req.attributes or {})
        existing_attributes = dict(db_item.attributes or {})
        existing_import = dict(existing_attributes.get("import") or {})
        incoming_import = dict(attributes.get("import") or {})
        original_source = existing_import.get("source_path")
        if original_source:
            requested_source = incoming_import.get("source_path", original_source)
            if requested_source != original_source:
                raise HTTPException(status_code=400, detail="An imported asset's source is immutable")
            attributes["import"] = {**existing_import, **incoming_import, "source_path": original_source}
        db_item.attributes = attributes

    metadata_fields = set(crud.TRACK_METADATA_FIELDS) - {"title"}
    if fields.intersection(metadata_fields):
        # Embedded tags can be present on any audio-family item.  Tracks are
        # the usual case, but analysis also preserves metadata on generic
        # audio and sample items when their type is intentionally retained.
        if db_item.type not in {"audio", "track", "sample"}:
            raise HTTPException(status_code=400, detail="Only audio assets store embedded audio metadata")
        attributes = dict(db_item.attributes or {})
        metadata = dict(attributes.get("audio_metadata") or {})
        for field in fields.intersection(metadata_fields):
            value = getattr(req, field)
            if isinstance(value, str):
                value = value.strip() or None
            metadata[field] = value
        attributes["audio_metadata"] = {key: value for key, value in metadata.items() if value is not None}
        db_item.attributes = attributes

    loudness_fields = set(track_analyzer.TRACK_LOUDNESS_FIELDS) | {"loudness_file_hash"}
    loudness_updated = False
    if fields.intersection(loudness_fields):
        if db_item.type != "track":
            raise HTTPException(status_code=400, detail="Only tracks store loudness metrics")
        for field in fields.intersection(loudness_fields):
            setattr(db_item, field, getattr(req, field))
        loudness_updated = True
    elif reclassified_to_track and not track_analyzer.has_track_loudness(db_item):
        loudness = type_analyzers.analyze_reclassified_track(Path(db_item.absolute_path), db_item)
        if loudness:
            for field, val in loudness.items():
                if hasattr(db_item, field):
                    setattr(db_item, field, val)
            loudness_updated = True

    if loudness_updated or fields.intersection({"title", "bpm", "key", "is_loop", "rating", "color", "attributes"} | metadata_fields):
        if commit:
            db.commit()
            db.refresh(db_item)
        else:
            db.flush()
    if "tags" in fields:
        db_item = crud.set_item_tags(db, db_item.id, _clean_tags(req.tags), commit=commit)
    if commit:
        portable_vaults.sync_after_mutation(db, db_item.vault_id)
    return crud.get_item(db, db_item.id)


def _analyze_collection_content(db_item, content: dict) -> dict:
    relative_path = str(content.get("relative_path", ""))
    root = Path(db_item.absolute_path)
    candidate = root / Path(relative_path)
    # Older manifests created from archives may retain an ``extracted/<name>``
    # prefix even though the managed files were flattened under the collection
    # root. Resolve that legacy path the same way streaming does.
    if not candidate.is_file():
        stripped_rel = re.sub(r"^extracted/[^/]+/", "", relative_path)
        candidate = root / Path(stripped_rel)
    try:
        if os.path.commonpath([str(root.resolve()), str(candidate.resolve())]) != str(root.resolve()):
            return content
    except ValueError:
        return content
    if not candidate.is_file():
        return content
    analysis_entry = dict(content)
    analysis_entry["relative_path"] = os.path.relpath(candidate, root).replace(os.sep, "/")
    analyzed = collection_importer.analyze_manifest_entry(root, analysis_entry)
    effective_type = content.get("type") or analyzed.get("type")
    if effective_type == "track":
        type_analyzers.attach_track_loudness(analyzed, candidate, force=True)
    # Keep the manifest's public path stable; only the filesystem lookup used
    # for analysis should change.
    analyzed["relative_path"] = relative_path
    return analyzed


def _relative_content_path(root: str, path: str) -> str:
    """Return a normalized relative path for matching a manifest entry to a child row."""
    try:
        return os.path.normcase(os.path.normpath(os.path.relpath(path, root)))
    except ValueError:
        return os.path.normcase(os.path.normpath(path))


def _propagate_content_analysis(db: Session, db_item: models.FolderItem, analyzed: dict) -> None:
    """Copy freshly analyzed manifest metadata to its indexed child item."""
    children = crud._collect_subtree_children(db_item)
    child_by_id = {child.id: child for child in children}
    child_by_path = {
        _relative_content_path(db_item.absolute_path, child.absolute_path): child
        for child in children
    }

    child = child_by_id.get(analyzed.get("child_id"))
    if child is None:
        relative_path = analyzed.get("relative_path")
        if relative_path:
            child = child_by_path.get(
                os.path.normcase(os.path.normpath(relative_path))
            )
    if child is None:
        return

    _apply_item_update(child, _analysis_update_request(child, analyzed), db)


def _analyze_collection_contents(db: Session, db_item: models.FolderItem) -> list[dict]:
    """Analyze every collection entry and keep indexed child rows in sync."""
    analyzed_contents = []
    for entry in (db_item.contents or []):
        analyzed = _analyze_collection_content(db_item, entry)
        _propagate_content_analysis(db, db_item, analyzed)
        analyzed_contents.append(analyzed)
    return analyzed_contents


def _finalize_collection_analysis(db: Session, db_item: models.FolderItem, contents: list[dict] | None = None):
    """Persist collection analysis without changing its user-selected classification."""
    contents = list(contents if contents is not None else (db_item.contents or []))
    db_item = crud.save_collection_contents(db, db_item, contents)
    existing_tags = [t.name for t in (getattr(db_item, "tags", []) or [])]
    seen_tags = {t.casefold() for t in existing_tags}
    merged_tags = list(existing_tags)
    for tag in _collection_tags(contents):
        cleaned = tag.strip() if isinstance(tag, str) else ""
        if cleaned and cleaned.casefold() not in seen_tags:
            seen_tags.add(cleaned.casefold())
            merged_tags.append(cleaned)
    return crud.set_item_tags(db, db_item.id, _clean_tags(merged_tags))


def _expand_collection_analysis_targets(db: Session, targets: list[dict]) -> tuple[list[dict], int]:
    """Expand selected pack targets into their individual child analyses."""
    expanded = []
    seen = set()
    children_found = 0

    def add_target(target: dict) -> bool:
        key = (target.get("kind", "item"), target.get("item_id"), target.get("content_index"))
        if key in seen:
            return False
        seen.add(key)
        expanded.append(target)
        return True

    for target in targets:
        if target.get("kind", "item") != "item":
            add_target(target)
            continue
        db_item = crud.get_item(db, target.get("item_id"))
        if not isinstance(db_item, models.FolderItem):
            add_target(target)
            continue

        contents = db_item.contents or []
        if not contents:
            # Retain an empty collection as one target so it can still refresh
            # its metadata and report completion.
            add_target(target)
            continue
        for content in contents:
            child_target = {
                "kind": "content",
                "item_id": db_item.id,
                "content_index": content.get("index"),
            }
            if add_target(child_target):
                children_found += 1

    return expanded, children_found


@router.get("/types")
def read_type_definitions():
    """The fixed, read-only taxonomy used by the manager and its clients."""
    return type_registry.type_definitions()


@router.get("/summaries", response_model=List[schemas.ItemSummary])
def read_item_summaries(
    skip: int = 0,
    limit: int = 10000,
    vault_id: int | None = None,
    vault_preview: str | None = None,
    query: str | None = None,
    db: Session = Depends(database.get_db),
):
    """Return compact root rows for the library manager.

    Unlike the legacy list endpoint, this does not serialize collection
    contents for collapsed rows.
    """
    if vault_preview is not None and vault_preview not in {"quick", "lazy", "hidden"}:
        raise HTTPException(status_code=400, detail="Vault preview must be quick, lazy, or hidden")
    return crud.get_item_summaries(
        db,
        skip=skip,
        limit=limit,
        vault_id=vault_id,
        vault_preview=vault_preview,
        query_text=query,
    )


@router.post("/import/preview")
def preview_import(req: schemas.ImportPreviewRequest, db: Session = Depends(database.get_db)):
    """Inspect a source without copying it or creating any GAIA asset rows."""
    try:
        return import_job_manager.create_preview(
            req.source_path,
            req.vault_id,
            db,
            progressive=req.progressive,
        )
    except portable_vaults.VaultOfflineError:
        raise
    except (ImportPreviewError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/import/preview/{preview_id}")
def read_import_preview(preview_id: str, since_index: int | None = None):
    """Poll an active progressive source inspection."""
    try:
        return import_job_manager.get_preview(preview_id, since_index=since_index)
    except ImportPreviewError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/import/preview/{preview_id}/skip-folder")
def skip_import_preview_folder(preview_id: str, req: schemas.ImportPreviewSkipFolderRequest):
    """Notify an active progressive inspection that the user deselected or re-selected a folder."""
    try:
        return import_job_manager.skip_preview_folder(preview_id, req.folder_path, req.skip)
    except ImportPreviewError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/import/jobs")
def create_import_job(req: schemas.ImportJobCreateRequest):
    """Queue a confirmed, revalidated background import job."""
    try:
        return import_job_manager.create_job(req)
    except ImportPreviewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/import/jobs/{job_id}")
def read_import_job(job_id: str):
    task = import_job_manager.get_job(job_id)
    if not task:
        raise HTTPException(status_code=404, detail="Import job not found")
    return task


@router.post("/import/jobs/{job_id}/cancel")
def cancel_import_job(job_id: str):
    task = import_job_manager.cancel_job(job_id)
    if not task:
        raise HTTPException(status_code=404, detail="Import job not found")
    return task


@router.post("/import/drop-file")
async def drop_import_file(
    request: Request,
    session_id: str,
    filename: str,
    relative_path: str = "",
):
    """Receive streamed bytes of a dropped file and save it in a temporary staging session."""
    clean_session = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id).strip("_")
    if not clean_session:
        raise HTTPException(status_code=400, detail="Invalid session_id")
    clean_filename = Path(filename).name
    if not clean_filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    staging_dir = paths.gaia_home() / "staging" / "drops" / clean_session
    if relative_path:
        rel = PurePosixPath(relative_path.replace("\\", "/"))
        safe_parts = [p for p in rel.parts if p not in ("..", ".", "", "/")]
        target_path = staging_dir.joinpath(*safe_parts) if safe_parts else staging_dir / clean_filename
    else:
        target_path = staging_dir / clean_filename

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to stage dropped file: {exc}") from exc

    return {
        "staged_path": str(target_path.resolve()),
        "staged_root": str(staging_dir.resolve()),
        "filename": clean_filename,
    }


@router.delete("/import/drop-session/{session_id}")
def delete_drop_session(session_id: str):
    """Clean up a temporary staging session once an import job is queued or cancelled."""
    clean_session = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id).strip("_")
    if clean_session:
        session_dir = paths.gaia_home() / "staging" / "drops" / clean_session
        if session_dir.is_dir():
            paths.safe_rmtree(session_dir)
    return {"status": "ok"}



_SOURCE_LOCATIONS_CACHE: tuple[float, list[dict]] | None = None
_SOURCE_LOCATIONS_TTL_SEC = 15.0


def _macos_volume_locations(volumes_dir: Path = Path("/Volumes")) -> list[tuple[str, Path, str]]:
    """Return mounted secondary volumes under /Volumes on macOS."""
    entries: list[tuple[str, Path, str]] = []
    try:
        with os.scandir(volumes_dir) as it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False) or not os.path.ismount(entry.path):
                        continue
                except OSError:
                    continue
                entries.append((name, Path(entry.path), "drive"))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0].casefold())
    return entries


def _source_browser_locations() -> list[dict]:
    """Return useful local shortcuts without invoking an operating-system picker."""
    global _SOURCE_LOCATIONS_CACHE
    now = time.monotonic()
    if _SOURCE_LOCATIONS_CACHE is not None and (now - _SOURCE_LOCATIONS_CACHE[0]) < _SOURCE_LOCATIONS_TTL_SEC:
        return list(_SOURCE_LOCATIONS_CACHE[1])

    home = Path.home().resolve()
    candidates = [
        ("Home", home, "home"),
        ("Desktop", home / "Desktop", "desktop"),
        ("Downloads", home / "Downloads", "downloads"),
        ("Music", home / "Music", "music"),
    ]
    if os.name == "nt":
        try:
            import ctypes

            drive_mask = ctypes.windll.kernel32.GetLogicalDrives()
            candidates.extend(
                (f"{letter} drive", Path(f"{letter}:\\"), "drive")
                for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
                if drive_mask & (1 << index)
            )
        except (AttributeError, OSError):
            candidates.append((f"{home.drive} drive", Path(home.anchor), "drive"))
    else:
        candidates.append(("Computer", Path("/"), "drive"))
        if sys.platform == "darwin":
            candidates.extend(_macos_volume_locations())

    locations = []
    seen = set()
    for label, path, kind in candidates:
        try:
            resolved = path.resolve()
            key = os.path.normcase(str(resolved))
            if key in seen or not resolved.is_dir():
                continue
        except OSError:
            continue
        seen.add(key)
        locations.append({"label": label, "path": str(resolved), "kind": kind})
    _SOURCE_LOCATIONS_CACHE = (now, locations)
    return list(locations)


@router.get("/import/browse-source")
def browse_import_source(path: str | None = None):
    """List one local directory for GAIA's in-app source picker using single-pass os.scandir."""
    if path and len(path) == 2 and path[1] == ":" and path[0].isalpha():
        path = f"{path}\\"
    requested = Path(path).expanduser() if path else Path.home()
    try:
        requested = requested.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail="That location does not exist or cannot be opened") from exc

    selected_path = str(requested) if requested.is_file() else None
    directory = requested.parent if requested.is_file() else requested
    if not directory.is_dir():
        raise HTTPException(status_code=400, detail="That location is not a file or folder")

    entries = []
    dir_str = str(directory)
    try:
        with os.scandir(dir_str) as it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    lstat = entry.stat(follow_symlinks=False)
                    if getattr(lstat, "st_file_attributes", 0) & 0x06:
                        continue
                    is_dir = entry.is_dir(follow_symlinks=True)
                    is_file = False if is_dir else entry.is_file(follow_symlinks=True)
                    if not is_dir and not is_file:
                        continue
                    stat = entry.stat(follow_symlinks=True) if entry.is_symlink() else lstat
                    entry_path = os.path.realpath(entry.path) if entry.is_symlink() else os.path.normpath(entry.path)
                except OSError:
                    continue
                kind = "folder" if is_dir else "file"
                entries.append({
                    "name": name,
                    "path": entry_path,
                    "kind": kind,
                    "size_bytes": None if is_dir else stat.st_size,
                    "modified_at": datetime.datetime.fromtimestamp(
                        stat.st_mtime, datetime.timezone.utc
                    ).isoformat(),
                    "is_archive": is_file and name.casefold().endswith(".zip"),
                })
        entries.sort(key=lambda entry: (entry["kind"] != "folder", entry["name"].casefold()))
    except (OSError, PermissionError) as exc:
        raise HTTPException(status_code=403, detail="GAIA cannot read that location") from exc

    parent = directory.parent
    return {
        "path": dir_str,
        "parent": None if parent == directory else str(parent),
        "selected_path": selected_path,
        "entries": entries,
        "locations": _source_browser_locations(),
    }

@router.post("/", response_model=schemas.Item)
def create_item(item: schemas.ItemCreate, db: Session = Depends(database.get_db)):
    vault = _vault_for_request(db, item.vault_id)
    portable_vaults.ensure_vault_online(db, vault)
    item.vault_id = vault.id
    db_item = crud.get_item_by_path(db, absolute_path=item.absolute_path, vault_id=vault.id)
    if db_item:
        raise HTTPException(status_code=400, detail="Item already registered")
    
    if not item.file_hash:
        item.file_hash = integrity.calculate_file_hash(item.absolute_path)
    
    if not item.size_bytes:
        meta = integrity.get_file_metadata(item.absolute_path)
        if meta:
            item.size_bytes = meta.get("size_bytes")
            
    result = crud.create_item(db=db, item=item)
    vaults.log_import(db, vault.id, item.absolute_path, "imported", "registered_asset", result.id)
    portable_vaults.sync_after_mutation(db, vault.id)
    return result

@router.get("/", response_model=List[schemas.Item])
def read_items(skip: int = 0, limit: int = 10000, vault_id: int | None = None, include_children: bool = False, db: Session = Depends(database.get_db)):
    items = crud.get_items(db, skip=skip, limit=limit, vault_id=vault_id, include_children=include_children)
    return items

@router.post("/move-to-vault", response_model=List[schemas.Item])
def move_items_to_vault(
    req: schemas.MoveItemsRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    vault = _vault_for_request(db, req.vault_id)
    if req.mode == "move" and req.move_confirmed is not True:
        # This endpoint can remove external originals, so the confirmation is
        # deliberately required by the API as well as by the UI.
        selected = db.query(models.Item).filter(models.Item.id.in_(req.item_ids)).all()
        if any(getattr(item, "storage_mode", "managed") == "external_reference" for item in selected):
            raise HTTPException(status_code=400, detail="Moving requires confirmation that the original files will be removed")
    try:
        moved = vaults.move_items_to_vault(db, req.item_ids, vault.id, mode=req.mode)
        history_service.record_op(
            db,
            op=req.mode,
            summary=f"{req.mode.title()}d {len(moved)} item(s) to vault '{vault.name}'",
            vault_id=vault.id,
            actor=history_service.actor_from_request(request),
            after={"item_ids": [it.id for it in moved], "vault_id": vault.id},
        )
        return moved
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/folders/create", response_model=schemas.Item)
def create_folder(
    req: schemas.FolderCreateRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        folder = project_service.create_folder(
            db,
            name=req.name,
            vault_id=req.vault_id,
            parent_id=req.parent_id,
            item_ids=req.item_ids,
            reference_ids=req.reference_ids,
        )
        history_service.record_op(
            db,
            op="mkdir",
            summary=f"Created folder '{folder.title}'",
            vault_id=folder.vault_id,
            actor=history_service.actor_from_request(request),
            after={"folder_id": folder.id, "title": folder.title, "parent_id": folder.parent_id},
        )
        return crud.get_item(db, folder.id)
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/folders/{folder_id}/rename", response_model=schemas.Item)
def rename_folder_endpoint(
    folder_id: int,
    req: schemas.FolderRenameRequest,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    existing = crud.get_item(db, folder_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Folder not found")
    prev_title = getattr(existing, "title", None) or Path(existing.absolute_path).name
    try:
        renamed = project_service.rename_folder(
            db,
            folder_id,
            req.name,
            title_only=req.title_only,
        )
        history_service.record_op(
            db,
            op="rename",
            summary=f"Renamed '{prev_title}' -> '{renamed.title}'",
            vault_id=renamed.vault_id,
            actor=actor,
            before={"item_id": folder_id, "title": prev_title},
            after={"item_id": folder_id, "title": renamed.title, "title_only": req.title_only},
        )
        return renamed
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/folders/{folder_id}/dissolve", response_model=schemas.FolderDissolveResponse)
def dissolve_folder_endpoint(
    folder_id: int,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    existing = db.query(models.FolderItem).filter(models.FolderItem.id == folder_id).first()
    try:
        res = project_service.dissolve_folder(db, folder_id)
        if existing:
            history_service.record_op(
                db,
                op="dissolve",
                summary=f"Dissolved folder '{existing.title}' ({res.get('moved_count', 0)} item(s))",
                vault_id=existing.vault_id,
                actor=history_service.actor_from_request(request),
                after=res,
            )
        return res
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _expand_bulk_target_ids(
    db: Session,
    item_ids: list[int],
    *,
    recursive: bool,
    type_filter: list[str] | None = None,
) -> list[int]:
    unique_ids = list(dict.fromkeys(int(i) for i in item_ids))
    if not unique_ids:
        return []
    if not recursive and not type_filter:
        return unique_ids

    rows = db.query(models.Item.id, models.Item.type).filter(models.Item.id.in_(unique_ids)).all()
    type_by_id = {int(r[0]): r[1] for r in rows}
    if not recursive:
        allowed = {t.strip().lower() for t in (type_filter or []) if t.strip()}
        return [iid for iid in unique_ids if (type_by_id.get(iid) or "").lower() in allowed]

    folder_types = {"folder", "collection", "multitrack", "zoom_h4", "project"}
    resolved: list[int] = []
    seen: set[int] = set()
    for iid in unique_ids:
        itype = type_by_id.get(iid)
        if itype in folder_types:
            frontier = [iid]
            visited = {iid}
            leaves: list[int] = []
            while frontier:
                children = (
                    db.query(models.Item.id, models.Item.type)
                    .filter(models.Item.parent_id.in_(frontier))
                    .all()
                )
                alias_children = (
                    db.query(models.Item.id, models.Item.type)
                    .join(models.ItemReference, models.ItemReference.to_item_id == models.Item.id)
                    .filter(
                        models.ItemReference.context_id.in_(frontier),
                        *link_kinds.visible_membership_orm_clauses(models.ItemReference),
                    )
                    .all()
                )
                next_frontier: list[int] = []
                for cid, ctype in children:
                    if cid in visited:
                        continue
                    visited.add(cid)
                    if ctype in folder_types:
                        next_frontier.append(cid)
                    else:
                        leaves.append(cid)
                for cid, ctype in alias_children:
                    if cid in visited:
                        continue
                    visited.add(cid)
                    if ctype not in folder_types:
                        leaves.append(cid)
                frontier = next_frontier
            targets_for_root = leaves if leaves else [iid]
            for tid in targets_for_root:
                if tid not in seen:
                    seen.add(tid)
                    resolved.append(tid)
        else:
            if iid not in seen:
                seen.add(iid)
                resolved.append(iid)

    if type_filter:
        allowed = {t.strip().lower() for t in type_filter if t.strip()}
        filtered_rows = db.query(models.Item.id, models.Item.type).filter(models.Item.id.in_(resolved)).all()
        allowed_ids = {int(r[0]) for r in filtered_rows if (r[1] or "").lower() in allowed}
        resolved = [iid for iid in resolved if iid in allowed_ids]
    return resolved


def apply_bulk_tags(
    db: Session,
    *,
    item_ids: list[int],
    add: list[str] | None = None,
    remove: list[str] | None = None,
    set_tags: list[str] | None = None,
    recursive: bool = False,
    actor: str = "ui",
    record_history: bool = True,
) -> dict:
    from sqlalchemy.orm import selectinload

    target_ids = _expand_bulk_target_ids(db, item_ids, recursive=recursive)
    if not target_ids:
        raise ValueError("No matching items found")
    items = (
        db.query(models.Item)
        .options(selectinload(models.Item.tags))
        .filter(models.Item.id.in_(target_ids))
        .all()
    )
    by_id = {it.id: it for it in items}
    vault_ids = {it.vault_id for it in items}
    for vid in vault_ids:
        portable_vaults.ensure_vault_online(db, vid)

    add_clean = _clean_tags(add or [])
    remove_keys = {t.strip().casefold() for t in (remove or []) if t and t.strip()}
    set_clean = _clean_tags(set_tags) if set_tags is not None else None

    before_records: list[dict] = []
    assignments: list[tuple[models.Item, list[str]]] = []
    for iid in target_ids:
        it = by_id.get(iid)
        if not it:
            continue
        prev_names = [t.name for t in (it.tags or [])]
        before_records.append({"id": it.id, "tags": prev_names})
        if set_clean is not None:
            next_names = list(set_clean)
        else:
            next_names = [n for n in prev_names if n.casefold() not in remove_keys]
            seen_low = {n.casefold() for n in next_names}
            for a in add_clean:
                if a.casefold() not in seen_low:
                    seen_low.add(a.casefold())
                    next_names.append(a)
        assignments.append((it, next_names))

    crud.set_items_tags(db, assignments, flush=True)
    db.commit()
    for vid in vault_ids:
        portable_vaults.sync_after_mutation(db, vid)

    primary_vid = next(iter(vault_ids)) if len(vault_ids) == 1 else None
    hist_id = None
    if record_history:
        op_desc = (
            f"Set tags on {len(assignments)} item(s)"
            if set_clean is not None
            else f"Updated tags on {len(assignments)} item(s)"
        )
        hist = history_service.record_op(
            db,
            op="tag",
            summary=op_desc,
            vault_id=primary_vid,
            actor=actor,
            before={"items": before_records},
            after={"updated_ids": [it.id for it, _ in assignments]},
        )
        hist_id = hist.id

    return {
        "ok": True,
        "updated_count": len(assignments),
        "updated_ids": [it.id for it, _ in assignments],
        "vault_ids": sorted(vault_ids),
        "before": before_records,
        "history_op_id": hist_id,
    }


def apply_bulk_patch(
    db: Session,
    *,
    item_ids: list[int],
    fields: dict,
    recursive: bool = False,
    type_filter: list[str] | None = None,
    actor: str = "ui",
    record_history: bool = True,
) -> dict:
    target_ids = _expand_bulk_target_ids(db, item_ids, recursive=recursive, type_filter=type_filter)
    if not target_ids:
        raise ValueError("No matching items found")
    req_model = schemas.ItemUpdate(**fields)
    patch_keys = _request_fields(req_model)
    if not patch_keys:
        raise ValueError("No metadata fields provided")

    before_records: list[dict] = []
    updated_ids: list[int] = []
    vault_ids: set[int] = set()
    for iid in target_ids:
        db_item = crud.get_item(db, iid)
        if not db_item:
            continue
        prev_fields: dict = {}
        attrs = dict(db_item.attributes or {})
        audio_meta = dict(attrs.get("audio_metadata") or {})
        for k in patch_keys:
            if k == "tags":
                prev_fields["tags"] = [t.name for t in (db_item.tags or [])]
            elif k in crud.TRACK_METADATA_FIELDS and k != "title":
                prev_fields[k] = audio_meta.get(k)
            elif hasattr(db_item, k):
                prev_fields[k] = getattr(db_item, k)
            elif k in ("bpm", "key"):
                prev_fields[k] = (attrs.get("analysis") or {}).get(k)
        before_records.append({"id": iid, "fields": prev_fields})
        updated = _apply_item_update(db_item, req_model, db)
        updated_ids.append(updated.id)
        vault_ids.add(updated.vault_id)

    primary_vid = next(iter(vault_ids)) if len(vault_ids) == 1 else None
    hist_id = None
    if record_history:
        hist = history_service.record_op(
            db,
            op="patch",
            summary=f"Updated {', '.join(sorted(patch_keys))} on {len(updated_ids)} item(s)",
            vault_id=primary_vid,
            actor=actor,
            before={"items": before_records},
            after={"updated_ids": updated_ids, "fields": sorted(patch_keys)},
        )
        hist_id = hist.id

    return {
        "ok": True,
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "vault_ids": sorted(vault_ids),
        "before": before_records,
        "history_op_id": hist_id,
    }


@router.post("/bulk-tags")
def bulk_update_tags(
    req: schemas.BulkTagRequest,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    try:
        res = apply_bulk_tags(
            db,
            item_ids=req.item_ids,
            add=req.add,
            remove=req.remove,
            set_tags=req.set,
            recursive=req.recursive,
            actor=actor,
        )
        return {k: v for k, v in res.items() if k != "before"}
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/bulk-patch")
def bulk_patch_items(
    req: schemas.BulkPatchRequest,
    request: Request,
    db: Session = Depends(database.get_db),
):
    actor = history_service.actor_from_request(request)
    fields = req.fields.model_dump(exclude_unset=True) if hasattr(req.fields, "model_dump") else req.fields.dict(exclude_unset=True)
    try:
        res = apply_bulk_patch(
            db,
            item_ids=req.item_ids,
            fields=fields,
            recursive=req.recursive,
            type_filter=req.type_filter,
            actor=actor,
        )
        return {k: v for k, v in res.items() if k != "before"}
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/collect", response_model=List[schemas.Item])
def collect_items_into_vault_endpoint(
    req: schemas.CollectItemsRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    try:
        collected = vaults.collect_items_into_vault(db, req.item_ids)
        if collected:
            vids = {it.vault_id for it in collected}
            history_service.record_op(
                db,
                op="collect",
                summary=f"Collected {len(collected)} external item(s) into vault",
                vault_id=next(iter(vids)) if len(vids) == 1 else None,
                actor=history_service.actor_from_request(request),
                after={"item_ids": [it.id for it in collected]},
            )
        return collected
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{folder_id}/place-items")
def place_items_in_folder(
    folder_id: int,
    req: schemas.FolderPlacementRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    before_items = [
        {"id": it.id, "parent_id": it.parent_id, "vault_id": it.vault_id}
        for it in db.query(models.Item).filter(models.Item.id.in_(req.item_ids or [])).all()
    ]
    try:
        res = project_service.place_items(
            db,
            folder_id,
            req.item_ids,
            req.mode,
            folder=req.folder,
            source_context_ids=req.source_context_ids,
        )
        target_row = db.query(models.Item).filter(models.Item.id == folder_id).first()
        before_payload: dict = {"items": before_items} if req.mode == "move" else {}
        after_payload: dict = {"target_folder_id": folder_id, "item_ids": res.get("item_ids", req.item_ids)}
        if req.mode == "reference":
            after_payload["created_reference_ids"] = list(res.get("created_reference_ids") or [])
            after_payload["updated_reference_ids"] = list(res.get("updated_reference_ids") or [])
            after_payload["reference_ids"] = list(res.get("reference_ids") or [])
            if res.get("updated_references_before"):
                before_payload = {"updated": list(res.get("updated_references_before") or [])}
        history_service.record_op(
            db,
            op=req.mode,
            summary=f"{req.mode.title()}d {len(req.item_ids)} item(s) into folder #{folder_id}",
            vault_id=target_row.vault_id if target_row else None,
            actor=history_service.actor_from_request(request),
            before=before_payload,
            after=after_payload,
        )
        return res
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Conflict placing items: {exc.orig}") from exc
    except (ValueError, OSError, reference_service.ReferenceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{folder_id}/references")
def list_folder_references(
    folder_id: int,
    db: Session = Depends(database.get_db),
):
    try:
        return project_service.list_folder_aliases(db, folder_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{folder_id}/unreference")
def unreference_items_from_folder(
    folder_id: int,
    req: schemas.FolderUnreferenceRequest,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    target_row = db.query(models.Item).filter(models.Item.id == folder_id).first()
    try:
        res = project_service.unreference_items(db, folder_id, req.item_ids, kinds=req.kinds)
        if res.get("removed_reference_ids"):
            history_service.record_op(
                db,
                op="unreference",
                summary=f"Unreferenced {len(res['removed_item_ids'])} item(s) from folder #{folder_id}",
                vault_id=target_row.vault_id if target_row else None,
                actor=history_service.actor_from_request(request),
                before={
                    "target_folder_id": folder_id,
                    "removed_item_ids": res["removed_item_ids"],
                    "references": res.get("removed_references", []),
                },
                after={"target_folder_id": folder_id, "removed_reference_ids": res["removed_reference_ids"]},
            )
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{folder_id}/references/{reference_id}")
def delete_folder_reference(
    folder_id: int,
    reference_id: int,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    ref = (
        db.query(models.ItemReference)
        .filter(
            models.ItemReference.id == reference_id,
            models.ItemReference.context_id == folder_id,
        )
        .first()
    )
    if not ref:
        raise HTTPException(status_code=404, detail="Folder reference not found")
    actor = history_service.actor_from_request(request)
    res = link_service.delete_links(db, [reference_id], actor=actor)
    return {
        "target_id": folder_id,
        "removed_reference_ids": res["removed_reference_ids"],
        "removed_item_ids": [int(ref.to_item_id)] if res["removed_count"] else [],
        "removed_count": res["removed_count"],
    }

@router.get("/{item_id}", response_model=schemas.Item)
def read_item(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if db_item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return db_item


@router.get("/{item_id}/locate", response_model=schemas.ItemLocation)
def locate_item_location(item_id: int, db: Session = Depends(database.get_db)):
    location = crud.locate_item(db, item_id=item_id)
    if not location:
        raise HTTPException(status_code=404, detail="Item not found")
    return location


def _open_file_in_os_file_manager(target_path: str):
    abs_path = os.path.abspath(target_path)
    if not os.path.exists(abs_path):
        parent = os.path.dirname(abs_path)
        if os.path.exists(parent):
            abs_path = parent
        else:
            raise HTTPException(status_code=404, detail=f"Path not found on disk: {target_path}")

    norm_path = os.path.normpath(abs_path)
    if sys.platform == "win32":
        if os.path.isfile(norm_path):
            subprocess.Popen(f'explorer /select,"{norm_path}"')
        else:
            subprocess.Popen(f'explorer "{norm_path}"')
    elif sys.platform == "darwin":
        if os.path.isfile(norm_path):
            subprocess.Popen(["open", "-R", norm_path])
        else:
            subprocess.Popen(["open", norm_path])
    else:
        target = norm_path if os.path.isdir(norm_path) else os.path.dirname(norm_path)
        subprocess.Popen(["xdg-open", target])


@router.post("/open-location")
def open_item_location(
    req: schemas.OpenLocationRequest,
    db: Session = Depends(database.get_db),
):
    target_path = req.path
    if req.item_id:
        db_item = crud.get_item(db, item_id=req.item_id)
        if db_item and db_item.absolute_path:
            target_path = db_item.absolute_path

    if not target_path:
        raise HTTPException(status_code=400, detail="Item or path must be provided")

    try:
        _open_file_in_os_file_manager(target_path)
        return {"status": "opened", "path": target_path}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not open file location: {exc}") from exc


@router.get("/{item_id}/preview", response_model=schemas.Item)
def read_item_preview(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    preview = reference_service.resolve_item_preview(db, item_id)
    if not preview:
        raise HTTPException(status_code=404, detail="This item has no playable preview master")
    return crud.get_item(db, preview.id)

@router.get("/{item_id}/verify")
def verify_item(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if db_item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    
    is_intact = integrity.verify_file_integrity(db_item.absolute_path, db_item.file_hash)
    return {"id": item_id, "intact": is_intact}

@router.post("/{item_id}/tags", response_model=schemas.Item)
def add_tag_to_item(item_id: int, req: schemas.ItemTagRequest, db: Session = Depends(database.get_db)):
    target = crud.get_item(db, item_id=item_id)
    if target:
        portable_vaults.ensure_vault_online(db, target.vault_id)
    db_item = crud.add_tag_to_item(db, item_id=item_id, tag_id=req.tag_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item or Tag not found")
    portable_vaults.sync_after_mutation(db, db_item.vault_id)
    return db_item

def _delete_entries(
    locators,
    db: Session,
    background_tasks: BackgroundTasks | None = None,
):
    try:
        return deletion_service.delete_entries(
            db,
            list(locators),
            background_tasks=background_tasks,
        )
    except portable_vaults.VaultOfflineError:
        raise
    except crud.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"Database constraint conflict: {exc.orig}") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/entries/delete")
def delete_library_entries(
    req: schemas.LibraryEntriesDeleteRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(database.get_db),
):
    """Delete any heterogeneous entry selection through one atomic command."""
    return _delete_entries(req.entries, db, background_tasks)


def delete_item(
    item_id: int,
    db: Session,
    background_tasks: BackgroundTasks | None = None,
):
    """Compatibility wrapper around the polymorphic deletion command."""
    result = _delete_entries(
        [schemas.ItemDeleteLocator(item_id=item_id)],
        db,
        background_tasks,
    )
    return {"status": result["status"], "id": item_id, "deleted": result["deleted"]}


@router.delete("/{item_id}")
def delete_item_route(
    item_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(database.get_db),
):
    return delete_item(item_id, db, background_tasks)

@router.patch("/{item_id}", response_model=schemas.Item)
def update_item(
    item_id: int,
    req: schemas.ItemUpdate,
    db: Session = Depends(database.get_db),
    request: Request = None,
):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    patch_keys = _request_fields(req)
    prev_fields: dict = {}
    attrs = dict(db_item.attributes or {})
    audio_meta = dict(attrs.get("audio_metadata") or {})
    for k in patch_keys:
        if k == "tags":
            prev_fields["tags"] = [t.name for t in (db_item.tags or [])]
        elif k in crud.TRACK_METADATA_FIELDS and k != "title":
            prev_fields[k] = audio_meta.get(k)
        elif hasattr(db_item, k):
            prev_fields[k] = getattr(db_item, k)
        elif k in ("bpm", "key"):
            prev_fields[k] = (attrs.get("analysis") or {}).get(k)
    updated = _apply_item_update(db_item, req, db)
    if patch_keys:
        history_service.record_op(
            db,
            op="patch",
            summary=f"Updated {', '.join(sorted(patch_keys))} on item #{item_id}",
            vault_id=updated.vault_id,
            actor=history_service.actor_from_request(request),
            before={"items": [{"id": item_id, "fields": prev_fields}]},
            after={"updated_ids": [item_id], "fields": sorted(patch_keys)},
        )
    return updated


@router.post("/{item_id}/analyze", response_model=schemas.Item)
def analyze_item(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    portable_vaults.ensure_vault_online(db, db_item.vault_id)

    if isinstance(db_item, models.FolderItem):
        contents = _analyze_collection_contents(db, db_item)
        res = _finalize_collection_analysis(db, db_item, contents)
        portable_vaults.sync_after_mutation(db, db_item.vault_id)
        return res

    try:
        res = _analyze_and_update_item(db, db_item)
        portable_vaults.sync_after_mutation(db, db_item.vault_id)
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/analyze-batch")
def start_batch_analysis(req: schemas.BatchAnalysisRequest, db: Session = Depends(database.get_db)):
    targets = []
    if req.targets:
        targets = [t.model_dump() if hasattr(t, "model_dump") else t.dict() for t in req.targets]
    elif req.item_ids:
        targets = [{"kind": "item", "item_id": item_id} for item_id in req.item_ids]

    if not targets:
        raise HTTPException(status_code=400, detail="No items or targets specified for batch analysis")

    if not isinstance(db, Session):
        expansion_db = database.SessionLocal()
        try:
            targets, children_found = _expand_collection_analysis_targets(expansion_db, targets)
        finally:
            expansion_db.close()
    else:
        targets, children_found = _expand_collection_analysis_targets(db, targets)
    task_id = batch_task_manager.create_task(targets, children_found=children_found)
    return {"task_id": task_id, "total": len(targets), "children_found": children_found}


@router.get("/analyze-batch/{task_id}")
def get_batch_analysis_status(task_id: str):
    status = batch_task_manager.get_task(task_id)
    if not status:
        raise HTTPException(status_code=404, detail="Batch analysis task not found")
    return status


@router.post("/analyze-batch/{task_id}/cancel")
def cancel_batch_analysis(task_id: str):
    success = batch_task_manager.cancel_task(task_id)
    if not success:
        raise HTTPException(status_code=404, detail="Batch analysis task not found")
    return {"status": "cancelled", "task_id": task_id}


@router.get("/{item_id}/children")
def get_item_direct_children(item_id: int, db: Session = Depends(database.get_db)):
    """Return 1-level direct children of a folder/collection via a single zero-ORM SQL query."""
    return catalog.get_direct_children_rows(db, item_id)


@router.get("/{item_id}/contents", response_model=List[schemas.CollectionContent])
def get_collection_contents(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    if not isinstance(db_item, models.FolderItem):
        raise HTTPException(status_code=400, detail="Item is not a collection")
    return getattr(db_item, "contents", []) or []


@router.get("/{item_id}/contents-page", response_model=schemas.CollectionContentPage)
def get_collection_contents_page(
    item_id: int,
    offset: int = 0,
    limit: int = 250,
    query: str | None = None,
    db: Session = Depends(database.get_db),
):
    db_item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    if not isinstance(db_item, models.FolderItem):
        raise HTTPException(status_code=400, detail="Item is not a collection")
    result = crud.get_collection_contents_page(db, item_id, offset=offset, limit=limit, query=query)
    if result is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return result


@router.patch("/{item_id}/contents/{content_index}", response_model=schemas.CollectionContent)
def update_collection_content(item_id: int, content_index: int, req: schemas.CollectionContentUpdate, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    portable_vaults.ensure_vault_online(db, db_item.vault_id)
    content, _ = _get_collection_content(db_item, content_index, db=db)
    fields = _request_fields(req)
    extension = Path(content.get("filename", "")).suffix.lower()
    allowed_types = (
        {"midi"}
        if extension in collection_importer.MIDI_EXTENSIONS
        else {"video"}
        if extension in collection_importer.VIDEO_EXTENSIONS
        else {"audio", "sample", "track"}
        if extension in collection_importer.AUDIO_EXTENSIONS
        else {"file"}
    )
    if "type" in fields and req.type not in allowed_types:
        raise HTTPException(status_code=400, detail="The selected type is not valid for this file")
    if "bpm" in fields and req.bpm is not None and not 20 <= req.bpm <= 400:
        raise HTTPException(status_code=400, detail="BPM must be between 20 and 400")
    normalized_rating = None
    if "rating" in fields:
        content_type = req.type if "type" in fields else content.get("type")
        is_sample_pack = (content.get("attributes") or {}).get("profile_id") == "sample_pack"
        if not crud.supports_rating(content_type) and not is_sample_pack:
            raise HTTPException(status_code=400, detail="Folders do not store a rating")
        try:
            normalized_rating = crud.normalize_rating(req.rating)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    normalized_color = None
    if "color" in fields:
        try:
            normalized_color = crud.normalize_color(req.color)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    child_id = content.get("child_id")
    if child_id:
        child_item = crud.get_item(db, child_id)
        if child_item:
            update_kwargs = {}
            if "type" in fields:
                update_kwargs["type"] = req.type
            if "bpm" in fields:
                update_kwargs["bpm"] = req.bpm
            if "key" in fields:
                update_kwargs["key"] = req.key
            if "is_loop" in fields:
                update_kwargs["is_loop"] = req.is_loop
            if "rating" in fields:
                update_kwargs["rating"] = normalized_rating
            if "color" in fields:
                update_kwargs["color"] = normalized_color
            for field in fields.intersection(set(crud.TRACK_METADATA_FIELDS)):
                update_kwargs[field] = getattr(req, field)
            if "tags" in fields:
                update_kwargs["tags"] = req.tags
            if update_kwargs:
                _apply_item_update(child_item, schemas.ItemUpdate(**update_kwargs), db)
            db.refresh(db_item)
            crud._populate_item_fields(db_item)
            content, _ = _get_collection_content(db_item, content_index, db=db)
            if getattr(db_item, "contents", None):
                if "title" in fields:
                    content["title"] = (req.title or "").strip() or text_analyzer.clean_title(content["filename"])
                crud.save_collection_contents(db, db_item, db_item.contents)
            return content

    for field in fields:
        if field == "tags":
            content[field] = _clean_tags(req.tags)
        elif field == "title":
            content[field] = (req.title or "").strip() or text_analyzer.clean_title(content["filename"])
        elif field == "rating":
            content[field] = normalized_rating
        elif field == "color":
            content[field] = normalized_color
        elif field in {"type", "bpm", "key", "is_loop", *crud.TRACK_METADATA_FIELDS}:
            value = getattr(req, field)
            content[field] = value.strip() or None if isinstance(value, str) else value
    if getattr(db_item, "contents", None):
        crud.save_collection_contents(db, db_item, db_item.contents)
    return content


@router.delete("/{item_id}/contents/{content_index}")
def delete_collection_content(
    item_id: int,
    content_index: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(database.get_db),
):
    """Compatibility wrapper for clients using the former content route."""
    result = _delete_entries(
        [
            schemas.CollectionContentDeleteLocator(
                collection_id=item_id,
                content_index=content_index,
            )
        ],
        db,
        background_tasks,
    )
    return {
        "status": result["status"],
        "collection_id": item_id,
        "content_index": content_index,
        "deleted": result["deleted"],
    }


@router.post("/{item_id}/contents/{content_index}/analyze", response_model=schemas.CollectionContent)
def analyze_collection_content(item_id: int, content_index: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    content, _ = _get_collection_content(db_item, content_index, db=db)
    analyzed = _analyze_collection_content(db_item, content)
    _propagate_content_analysis(db, db_item, analyzed)
    contents = [analyzed if entry.get("index") == content_index else entry for entry in (db_item.contents or [])]
    if getattr(db_item, "contents", None):
        crud.save_collection_contents(db, db_item, contents)
    return analyzed

@router.get("/{item_id}/contents/{content_index}/stream")
def stream_collection_content(item_id: int, content_index: int, db: Session = Depends(database.get_db)):
    target = catalog.resolve_collection_content_stream_target(db, item_id, content_index)
    if not target:
        raise HTTPException(status_code=404, detail="Collection content not found")
    if target.get("availability", "ready") != "ready":
        raise HTTPException(status_code=409, detail="Asset transfer is not ready")
    content_path = target["path"]
    mime = mime_types.normalize_mime_type(target.get("mime_type")) or mime_types.guess_mime_type(content_path) or "application/octet-stream"
    return FileResponse(
        path=content_path,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=3600"},
    )

@router.get("/{item_id}/stems")
def get_item_stems(item_id: int, db: Session = Depends(database.get_db)):
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    if db_item.type not in {"multitrack", "zoom_h4"}:
        raise HTTPException(status_code=400, detail="Item is not a multitrack item")
    return {
        "id": item_id,
        "is_valid_length": getattr(db_item, "is_valid_length", True),
        "length_variance": getattr(db_item, "length_variance", 0.0),
        "stems": getattr(db_item, "stems", [])
    }

@router.get("/{item_id}/stems/{stem_index}/stream")
def stream_stem_item(item_id: int, stem_index: int, db: Session = Depends(database.get_db)):
    from core import virtual_cut
    from fastapi import Response
    db_item = crud.get_item(db, item_id=item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    if virtual_cut.is_virtual_cut_path(db_item.absolute_path):
        try:
            wav_bytes, _ = virtual_cut.render_cut_wav_bytes(db_item.absolute_path, layer_index=stem_index)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Virtual stem unavailable: {exc}") from exc
        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={"Cache-Control": "no-cache"},
        )
    stems = getattr(db_item, "stems", []) or []
    if stem_index < 0 or stem_index >= len(stems):
        raise HTTPException(status_code=404, detail="Stem index out of range")
    
    stem_path = stems[stem_index].get("absolute_path")
    if not stem_path or not os.path.exists(stem_path):
        raise HTTPException(status_code=404, detail="Stem file missing on disk")
        
    return FileResponse(
        path=stem_path,
        media_type="audio/wav",
        headers={"Cache-Control": "private, max-age=3600"},
    )

@router.get("/{item_id}/stream")
def stream_item(item_id: int, db: Session = Depends(database.get_db)):
    target = catalog.resolve_stream_target(db, item_id)
    if not target:
        raise HTTPException(status_code=404, detail="Item not found")
    if target["availability"] != "ready":
        raise HTTPException(status_code=409, detail="Asset transfer is not ready")

    target_path = target["absolute_path"]
    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail="File physically missing on disk")

    from core import virtual_cut
    if virtual_cut.is_virtual_cut_path(target_path):
        from fastapi import Response
        try:
            wav_bytes, _ = virtual_cut.render_cut_wav_bytes(target_path)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Virtual cut unavailable: {exc}") from exc
        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={"Cache-Control": "no-cache"},
        )

    item_type = target["type"]
    mime = (
        mime_types.normalize_mime_type(target["mime_type"])
        or mime_types.guess_mime_type(target_path)
        or (
            "audio/midi"
            if item_type == "midi"
            else "video/mp4"
            if item_type == "video"
            else "audio/wav"
        )
    )
    return FileResponse(
        path=target_path,
        media_type=mime,
        headers={"Cache-Control": "no-cache"},
    )
