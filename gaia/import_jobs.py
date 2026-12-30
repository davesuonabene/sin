"""Fast, read-only import inspection and safe background materialisation."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from sqlalchemy.orm import Session

try:
    import soundfile as sf
except ImportError:
    sf = None

from . import (
    collection_importer,
    crud,
    mime_types,
    database,
    integrity,
    models,
    multitrack_analyzer,
    paths,
    type_analyzers,
    profiles,
    schemas,
    vaults,
)


PREVIEW_TTL_SECONDS = 60 * 60
JOB_RETENTION_SECONDS = 24 * 60 * 60
TERMINAL_STATUSES = {"completed", "failed", "cancelled", "stale"}
COPY_PROGRESS_CHUNK_BYTES = 8 * 1024 * 1024
FOLDER_TYPE_ASSIGNMENTS = {
    "action:contain": ("folder", None),
    "type:folder": ("folder", None),
    "type:collection": ("folder", None),
    "type:multitrack": ("multitrack", None),
    "type:zoom_h4": ("zoom_h4", "zoom_h4"),
}
FILE_FAMILY_TYPES = {
    "audio": ("audio", "track", "sample"),
    "video": ("video",),
    "midi": ("midi",),
    "sequence": ("sequence",),
    "file": ("item",),
}
ARTIFACT_SUFFIXES = {".asd", ".bak", ".peak", ".pkf", ".reapeaks", ".tmp"}
ARTIFACT_FILENAMES = {".ds_store", "desktop.ini", "thumbs.db"}


class ImportPreviewError(ValueError):
    pass


class ImportCancelled(Exception):
    pass


def _vault_for_request(db: Session, vault_id: int | None) -> models.Vault:
    if vault_id is None:
        return vaults.ensure_default_vault(db)
    vault = vaults.get_vault(db, vault_id)
    if not vault:
        raise ImportPreviewError("Vault not found")
    return vault


def _safe_name(value: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(". ") or "Imported"


def _unique_directory(parent: Path, title: str) -> Path:
    candidate = parent / _safe_name(title)
    return candidate if not candidate.exists() else parent / f"{_safe_name(title)}_{uuid.uuid4().hex[:8]}"


def _unique_file_destination(parent: Path, filename: str, reserved: set[str] | None = None) -> Path:
    """Return a collision-free path without wrapping a loose file in another folder."""
    reserved = reserved if reserved is not None else set()
    candidate = parent / Path(filename).name
    candidate_key = str(candidate).casefold()
    if not candidate.exists() and candidate_key not in reserved:
        reserved.add(candidate_key)
        return candidate
    stem = Path(filename).stem or "asset"
    suffix = Path(filename).suffix
    counter = 2
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        candidate_key = str(candidate).casefold()
        if not candidate.exists() and candidate_key not in reserved:
            reserved.add(candidate_key)
            return candidate
        counter += 1


def _remove_managed_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _source_kind(source: Path) -> str:
    if source.is_dir():
        return "folder"
    if source.is_file() and zipfile.is_zipfile(source):
        return "zip"
    if source.is_file():
        return "file"
    raise ImportPreviewError("Source path does not exist")


def _file_family(path: str) -> tuple[str, str]:
    if PurePosixPath(path).name.startswith("._"):
        return "file", "item"
    extension = Path(path).suffix.casefold()
    if extension in collection_importer.AUDIO_EXTENSIONS:
        return "audio", "audio"
    if extension in collection_importer.VIDEO_EXTENSIONS:
        return "video", "video"
    if extension in collection_importer.MIDI_EXTENSIONS:
        return "midi", "midi"
    if extension == ".seq":
        return "sequence", "sequence"
    return "file", "item"


def _artifact_reason(relative_path: str) -> str | None:
    relative = PurePosixPath(relative_path)
    filename = relative.name.casefold()
    if filename.startswith("._"):
        return "macOS AppleDouble sidecar"
    if "__macosx" in {part.casefold() for part in relative.parts}:
        return "macOS archive metadata"
    if filename in ARTIFACT_FILENAMES:
        return "operating-system metadata"
    if Path(filename).suffix in ARTIFACT_SUFFIXES:
        return f"{Path(filename).suffix} application sidecar"
    return None


def _file_entry(relative_path: str, size: int, modified_ns: int, index: int, signature: str | None = None) -> dict[str, Any]:
    relative = PurePosixPath(relative_path).as_posix()
    family, item_type = _file_family(relative)
    extension = Path(relative).suffix.casefold()
    artifact_reason = _artifact_reason(relative)
    return {
        "index": index,
        "node_id": f"file:{index}",
        "kind": "file",
        "filename": PurePosixPath(relative).name,
        "relative_path": relative,
        "extension": extension,
        "parent_path": PurePosixPath(relative).parent.as_posix() if PurePosixPath(relative).parent.as_posix() != "." else ".",
        "depth": len(PurePosixPath(relative).parts),
        "family": family,
        "type": item_type,
        "allowed_types": list(FILE_FAMILY_TYPES[family]),
        "mime_type": mime_types.guess_mime_type(relative),
        "size_bytes": int(size),
        "modified_ns": int(modified_ns),
        "signature": signature,
        "artifact": artifact_reason is not None,
        "artifact_reason": artifact_reason,
        "profile_role": None,
        "profile_role_reason": None,
        "already_in_db": False,
        "existing_item_id": None,
    }


def _folder_node(relative_path: str, name: str, depth: int, *, scan_complete: bool = True) -> dict[str, Any]:
    return {
        "node_id": f"folder:{relative_path}",
        "kind": "folder",
        "relative_path": relative_path,
        "parent_path": None if relative_path == "." else (PurePosixPath(relative_path).parent.as_posix() or "."),
        "name": name,
        "depth": depth,
        "scan_complete": scan_complete,
        "detected_assignment": None,
        "suggested_assignment": None,
        "detection_label": None,
        "detection_reason": None,
        "warning_count": 0,
        "warning_messages": [],
        "already_in_db": False,
        "existing_item_id": None,
    }


def _scan_folder(source: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    nodes = [_folder_node(".", source.name, 0)]
    for current_root, dirs, files in os.walk(source, topdown=True, followlinks=False):
        current = Path(current_root)
        dirs[:] = sorted(name for name in dirs if not (current / name).is_symlink())
        relative_root = current.relative_to(source)
        for directory in dirs:
            relative = (relative_root / directory).as_posix()
            nodes.append(_folder_node(relative, directory, len(PurePosixPath(relative).parts)))
        for filename in sorted(files):
            path = current / filename
            if path.is_symlink():
                continue
            stat = path.stat()
            relative = (relative_root / filename).as_posix()
            entry = _file_entry(relative, stat.st_size, stat.st_mtime_ns, len(entries))
            entries.append(entry)
            nodes.append(entry)
    return entries, nodes


def _scan_zip(source: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    nodes = [_folder_node(".", source.stem, 0)]
    folders: set[str] = set()
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        files = [member for member in members if not member.is_dir()]
        if len(files) > collection_importer.MAX_ARCHIVE_FILES:
            raise ImportPreviewError(f"Archive contains more than {collection_importer.MAX_ARCHIVE_FILES} files")
        if sum(max(0, member.file_size) for member in files) > collection_importer.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise ImportPreviewError("Archive is larger than GAIA's configured extraction limit")
        for member in members:
            relative = PurePosixPath(member.filename)
            if relative.is_absolute() or ".." in relative.parts:
                raise ImportPreviewError("Archive contains an unsafe path")
            for index in range(1, len(relative.parts)):
                folders.add(PurePosixPath(*relative.parts[:index]).as_posix())
            if member.is_dir():
                folders.add(PurePosixPath(*relative.parts).as_posix())
                continue
            signature = f"{member.CRC}:{member.compress_size}:{member.file_size}"
            entry = _file_entry(relative.as_posix(), member.file_size, 0, len(entries), signature)
            entries.append(entry)
    for relative in sorted(folders, key=lambda value: (len(PurePosixPath(value).parts), value.casefold())):
        nodes.append(_folder_node(relative, PurePosixPath(relative).name, len(PurePosixPath(relative).parts)))
    nodes.extend(entries)
    return entries, nodes


def _scan_source(source: Path, source_kind: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if source_kind == "folder":
        return _scan_folder(source)
    if source_kind == "zip":
        return _scan_zip(source)
    stat = source.stat()
    entry = _file_entry(source.name, stat.st_size, stat.st_mtime_ns, 0)
    entry["depth"] = 0
    return [entry], [entry]


def _stat_fingerprint(source: Path, source_kind: str, entries: list[dict[str, Any]]) -> str:
    """Cheap path/stat fingerprint; content hashing is deferred to the background job."""
    digest = hashlib.sha256()
    digest.update(source_kind.encode())
    digest.update(str(source.resolve()).encode())
    if source.exists():
        source_stat = source.stat()
        digest.update(f"{source_stat.st_size}:{source_stat.st_mtime_ns}".encode())
    for entry in entries:
        digest.update(entry["relative_path"].encode())
        digest.update(f"{entry['size_bytes']}:{entry['modified_ns']}:{entry.get('signature') or ''}".encode())
    return digest.hexdigest()


def _h4_role(entry: dict[str, Any]) -> str | None:
    if entry["family"] != "audio":
        return None
    stem = Path(entry["filename"]).stem.casefold()
    match = re.search(r"(?:^|[_\s-])tr(?P<role>lr|mic|\d{1,2})(?=$|[_\s.-])", stem)
    return match.group("role") if match else None


def _h4_roles(entries: list[dict[str, Any]]) -> set[str]:
    roles: set[str] = set()
    for entry in entries:
        role = _h4_role(entry)
        if role:
            roles.add(role)
    return roles


def _annotate_h4_roles(entries: list[dict[str, Any]]) -> None:
    role_entries = [(entry, _h4_role(entry)) for entry in entries]
    for entry, role in role_entries:
        if role == "lr":
            entry.update(profile_role="mixdown", profile_role_reason="Zoom TrLR mixdown")
        elif role:
            entry.update(profile_role="source_channel", profile_role_reason=f"Zoom Tr{role} source channel")
    if any(role == "lr" for _, role in role_entries):
        return
    audio_entries = [entry for entry, _ in role_entries if entry["family"] == "audio"]
    renamed = [entry for entry, role in role_entries if entry["family"] == "audio" and role is None]
    if len(audio_entries) > 1 and len(renamed) == 1:
        renamed[0].update(
            profile_role="mixdown",
            profile_role_reason="Only renamed audio file; inferred Zoom mixdown because TrLR is absent",
        )


def _looks_like_multitrack(entries: list[dict[str, Any]], source: Path | None = None) -> bool:
    audio_entries = [entry for entry in entries if entry.get("family") == "audio"]
    if len(audio_entries) < 2 or len(audio_entries) > 64:
        return False

    # Check for loop/sample/one-shot keywords: multitrack stems are synchronized song parts,
    # not sample-library loops or one-shots.
    sample_loop_pattern = re.compile(
        r"(?:^|[_\s.-])(loops?|samples?|one[-_]?shots?|hits?|fills?|riffs?|stabs?|chops?|s?fx)(?=$|[_\s.-])",
        re.I,
    )
    if any(sample_loop_pattern.search(Path(entry["filename"]).stem) for entry in audio_entries):
        return False

    # Check stem roles first (pure in-memory check before any disk I/O):
    # each file in a multitrack represents a distinct instrument role
    role_pattern = re.compile(
        r"(?:^|[_\s-])(drums?|bass|vocals?|guitars?|keys?|synth|percussion|stems?)(?=$|[_\s.-])",
        re.I,
    )
    roles = set()
    matching_count = 0
    for entry in audio_entries:
        match = role_pattern.search(Path(entry["filename"]).stem)
        if match:
            roles.add(match.group(1).casefold())
            matching_count += 1

    # Multitrack detection requires at least 2 distinct roles and >= 75% of files to be stems
    if len(roles) < 2 or matching_count < max(2, int(len(audio_entries) * 0.75)):
        return False

    # Check duration variance if files exist on disk
    durations: list[float] = []
    if source and source.is_dir() and sf is not None:
        for entry in audio_entries:
            dur = entry.get("duration_seconds")
            if dur is None:
                file_path = source / entry["relative_path"]
                if file_path.is_file():
                    try:
                        info = sf.info(str(file_path))
                        dur = round(float(info.duration), 4)
                        entry["duration_seconds"] = dur
                    except Exception:
                        pass
            if dur is not None and dur > 0:
                durations.append(dur)

    if len(durations) >= 2:
        max_dur = max(durations)
        min_dur = min(durations)
        variance = max_dur - min_dur
        # Multitrack stems must share equal playback duration (within 0.5s tolerance or 10%)
        if variance > 0.5 or (min_dur > 0 and (max_dur / min_dur) > 1.10):
            return False
    elif not durations:
        # Fallback to file sizes if all files share the same extension (e.g. uncompressed WAV)
        exts = {entry.get("extension") for entry in audio_entries}
        sizes = [entry.get("size_bytes") for entry in audio_entries if entry.get("size_bytes")]
        if len(exts) == 1 and len(sizes) >= 2:
            min_size = min(sizes)
            max_size = max(sizes)
            if min_size > 0 and (max_size / min_size) > 1.35:
                return False

    return True


def _available_profiles() -> list[dict[str, Any]]:
    discovered: dict[str, profiles.Profile] = {}
    for profile in profiles.discover_profiles():
        discovered[profile.id] = profile
    if profiles.TEMPLATE_DIRECTORY.is_dir():
        for template in sorted(profiles.TEMPLATE_DIRECTORY.glob("*.json")):
            for profile in profiles.load_profile_bundle(template).profiles:
                discovered.setdefault(profile.id, profile)
    return [
        {
            "id": profile.id,
            "bundle_id": profile.bundle_id,
            "label": profile.label,
            "description": profile.description,
            "container_type": profile.container_type,
        }
        for profile in sorted(discovered.values(), key=lambda value: value.label.casefold())
    ]


PACK_TITLE_PATTERN = re.compile(
    r"(?:^|[_\s.\-\(\)\[\]])"
    r"(pack|kit|drumkit|soundbank|bundle|vol\.?\s*\d*|volume|edition|collection|library|samples?|loops?|oneshots?|one[-_]?shots?|drum|sound|vengeance|cymatics|kshmr|splice|capsun|loopmasters?)"
    r"(?=$|[_\s.\-\(\)\[\]])",
    re.I,
)

SUBFOLDER_PACK_PATTERN = re.compile(
    r"(?:^|[_\s.\-\(\)\[\]])"
    r"(pack|kit|drumkit|soundbank|bundle|vol\.?\s*\d+|volume\s*\d+|edition|collection|library|sample\s*pack|drum\s*kit|loop\s*pack|sound\s*pack|vengeance|cymatics|kshmr|splice|capsun|loopmasters?)"
    r"(?=$|[_\s.\-\(\)\[\]])",
    re.I,
)

CATEGORY_FOLDER_PATTERN = re.compile(
    r"(?:^|[_\s.\-\(\)\[\]])"
    r"(drums?|kicks?|snares?|hats?|hi[-_]?hats?|claps?|perc|percussion|cymbals?|rides?|crashes?|toms?|808s?|bass|subs?|synths?|leads?|pads?|plucks?|keys?|piano|guitars?|strings?|brass|vocals?|vox|chants?|s?fx|efx|risers?|impacts?|sweeps?|foley|loops?|melod(?:y|ies|ic)|oneshots?|one[-_]?shots?|shots?|hits?|stabs?|chops?|fills?|riffs?|arps?|midi|audio|wavs?|stems?|bonus|presets?)"
    r"(?=$|[_\s.\-\(\)\[\]])",
    re.I,
)


def _classify_folders(nodes: list[dict[str, Any]], entries: list[dict[str, Any]], source: Path | None = None) -> None:
    folders = [node for node in nodes if node["kind"] == "folder"]
    if not folders:
        return

    folders_asc = sorted(folders, key=lambda n: (n.get("depth", 0), n.get("relative_path", "")))
    folders_desc = list(reversed(folders_asc))
    folder_by_path = {f["relative_path"]: f for f in folders}

    direct_by_folder: dict[str, list[dict[str, Any]]] = {f["relative_path"]: [] for f in folders}
    for entry in entries:
        parent = entry.get("parent_path", ".")
        if parent in direct_by_folder:
            direct_by_folder[parent].append(entry)

    child_folders_by_parent: dict[str, list[dict[str, Any]]] = {f["relative_path"]: [] for f in folders}
    for folder in folders_asc:
        parent = folder.get("parent_path")
        if parent and parent in child_folders_by_parent:
            child_folders_by_parent[parent].append(folder)

    # Bottom-up O(F + N) aggregation of descendant counts and warnings
    total_count_by_folder: dict[str, int] = {}
    media_count_by_folder: dict[str, int] = {}
    warnings_by_folder: dict[str, set[str]] = {}
    warning_count_by_folder: dict[str, int] = {}

    for folder in folders_desc:
        fpath = folder["relative_path"]
        direct = direct_by_folder.get(fpath, [])
        t_count = len(direct)
        m_count = sum(1 for e in direct if e.get("family") in {"audio", "midi"})
        w_count = sum(1 for e in direct if e.get("artifact"))
        w_msgs = {e["artifact_reason"] for e in direct if e.get("artifact") and e.get("artifact_reason")}

        for child in child_folders_by_parent.get(fpath, []):
            cpath = child["relative_path"]
            t_count += total_count_by_folder.get(cpath, 0)
            m_count += media_count_by_folder.get(cpath, 0)
            w_count += warning_count_by_folder.get(cpath, 0)
            w_msgs |= warnings_by_folder.get(cpath, set())

        total_count_by_folder[fpath] = t_count
        media_count_by_folder[fpath] = m_count
        warning_count_by_folder[fpath] = w_count
        warnings_by_folder[fpath] = w_msgs

        folder["warning_count"] = w_count
        folder["warning_messages"] = sorted(w_msgs)

        # Reset classification before re-evaluating completed folders
        folder["detected_assignment"] = None
        folder["suggested_assignment"] = None
        folder["detection_label"] = None
        folder["detection_reason"] = None

    # Pass 1: Evaluate Zoom H4 and Multitrack on completed folders
    for folder in folders_asc:
        if not folder.get("scan_complete", True):
            continue
        fpath = folder["relative_path"]
        direct = direct_by_folder.get(fpath, [])
        if not direct:
            continue
        h4_roles = _h4_roles(direct)
        if len(h4_roles) >= 2 and ({"mic", "lr"} & h4_roles):
            _annotate_h4_roles(direct)
            folder.update(
                detected_assignment="profile:zoom_h4",
                detection_label="Zoom H4",
                detection_reason=f"Timestamped Zoom tracks detected ({', '.join(sorted(h4_roles))}).",
            )
        elif _looks_like_multitrack(direct, source=source):
            folder.update(
                detected_assignment="type:multitrack",
                detection_label="Multitrack",
                detection_reason="Distinct stem-role filenames were detected.",
            )

    # Pass 2: Evaluate Sample Pack candidates on completed folders
    root_folder = folder_by_path.get(".")
    root_name = root_folder.get("name", "") if root_folder else ""
    root_has_pack_name = bool(PACK_TITLE_PATTERN.search(root_name))
    root_direct_media = sum(1 for e in direct_by_folder.get(".", []) if e.get("family") in {"audio", "midi"})

    # Check which subfolders (depth >= 1) look like standalone sample packs once their scan is complete
    subfolder_pack_candidates: set[str] = set()
    for folder in folders_asc:
        fpath = folder["relative_path"]
        if fpath == "." or not folder.get("scan_complete", True) or folder.get("detected_assignment"):
            continue
        t_count = total_count_by_folder.get(fpath, 0)
        m_count = media_count_by_folder.get(fpath, 0)
        if m_count < 1 or m_count < max(1, t_count) * 0.5:
            continue

        fname = folder.get("name", "")
        has_explicit_pack_name = bool(SUBFOLDER_PACK_PATTERN.search(fname))
        child_folders = child_folders_by_parent.get(fpath, [])
        media_child_folders = [c for c in child_folders if media_count_by_folder.get(c["relative_path"], 0) > 0]
        category_children = [c for c in media_child_folders if CATEGORY_FOLDER_PATTERN.search(c.get("name", ""))]

        # A subfolder is a standalone sample pack candidate if:
        # 1) It has an explicit pack/kit/vol/bundle title (and root itself isn't a single pack wrapping it), or
        # 2) It has its own category subfolder structure (>= 2 media subfolders, at least 1 category folder) and root isn't named as a pack, or
        # 3) Root is an umbrella folder (not named as a pack, no direct media files) and this top-level subfolder has pack/sample/loop keywords.
        if has_explicit_pack_name and not root_has_pack_name:
            subfolder_pack_candidates.add(fpath)
        elif len(media_child_folders) >= 2 and len(category_children) >= 1 and not root_has_pack_name and root_direct_media == 0:
            subfolder_pack_candidates.add(fpath)
        elif folder.get("depth") == 1 and not root_has_pack_name and root_direct_media == 0 and bool(PACK_TITLE_PATTERN.search(fname)):
            # Only treat a depth-1 category-named folder (like "Loops" or "Drums") as a standalone pack
            # if it has its own subfolders or if it has explicit pack keywords; if root only has simple
            # category folders (like source/Loops), root itself will be the sample pack once root finishes.
            if has_explicit_pack_name or len(media_child_folders) >= 1:
                subfolder_pack_candidates.add(fpath)

    sample_pack_roots: set[str] = set()

    # Evaluate root '.' ONLY when root '.' is completely scanned
    if root_folder and root_folder.get("scan_complete", True) and not root_folder.get("detected_assignment"):
        t_count = total_count_by_folder.get(".", 0)
        m_count = media_count_by_folder.get(".", 0)
        has_detected_sub_containers = any(
            f.get("detected_assignment") for f in folders_asc if f["relative_path"] != "."
        )
        if m_count >= 1 and m_count >= max(1, t_count) * 0.5:
            # Root is the overarching sample pack if:
            # - Root is explicitly named like a pack, OR
            # - Neither standalone subfolder sample packs nor multitrack/H4 subfolders were found under root.
            if root_has_pack_name or (not subfolder_pack_candidates and not has_detected_sub_containers):
                root_folder.update(
                    suggested_assignment="profile:sample_pack",
                    detection_label="Possible sample pack",
                    detection_reason="Media collection detected; subfolders will be organized as containers.",
                )
                sample_pack_roots.add(".")

    # Now assign standalone subfolder sample packs (that are not inside an ancestor sample pack)
    for folder in folders_asc:
        fpath = folder["relative_path"]
        if fpath == "." or not folder.get("scan_complete", True) or folder.get("detected_assignment"):
            continue
        is_under_sample_pack = any(
            (root == "." and fpath != ".") or (root != "." and fpath.startswith(f"{root}/"))
            for root in sample_pack_roots
        )
        if is_under_sample_pack:
            continue
        if fpath in subfolder_pack_candidates:
            folder.update(
                suggested_assignment="profile:sample_pack",
                detection_label="Possible sample pack",
                detection_reason="Media collection detected; subfolders will be organized as containers.",
            )
            sample_pack_roots.add(fpath)


def _norm_key(path_str: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(path_str))
    except Exception:
        return os.path.normcase(str(path_str))


def _strip_hash_suffix(name: str) -> str:
    return re.sub(r"_[0-9a-f]{6,8}$", "", name, flags=re.I)


def _build_vault_lookup_index(db: Session, vault: models.Vault) -> dict[str, Any]:
    by_source_path: dict[str, tuple[int, int | None]] = {}
    by_rel_and_size: dict[tuple[str, int], int] = {}
    by_name_and_size: dict[tuple[str, int], int] = {}
    known_container_names: set[str] = set()
    collection_manifests: dict[str, dict[str, Any]] = {}

    collections = (
        db.query(
            models.FolderItem.id,
            models.FolderItem.title,
            models.FolderItem.source_path,
            models.FolderItem.manifest_json,
            models.FolderItem.absolute_path,
        )
        .filter(models.FolderItem.vault_id == vault.id)
        .all()
    )
    container_info_by_id: dict[int, tuple[str | None, set[str]]] = {}
    for col in collections:
        col_names: set[str] = set()
        if col.title:
            t_cf = col.title.strip().casefold()
            if t_cf:
                col_names.add(t_cf)
                col_names.add(_strip_hash_suffix(t_cf))
        if col.absolute_path:
            a_cf = Path(col.absolute_path).name.strip().casefold()
            if a_cf:
                col_names.add(a_cf)
                col_names.add(_strip_hash_suffix(a_cf))
        if col.source_path:
            raw_src = col.source_path.split("::")[-1] if "::" in col.source_path else col.source_path
            s_cf = Path(raw_src).name.strip().casefold()
            if s_cf:
                col_names.add(s_cf)
                col_names.add(_strip_hash_suffix(s_cf))
        col_names.discard("")
        known_container_names.update(col_names)
        container_info_by_id[col.id] = (col.absolute_path, col_names)

    items = (
        db.query(
            models.Item.id,
            models.Item.parent_id,
            models.Item.absolute_path,
            models.Item.size_bytes,
            models.Item.metadata_json,
            models.Item.type,
        )
        .filter(models.Item.vault_id == vault.id)
        .all()
    )
    existing_ids = {row.id for row in items}
    for row in items:
        if row.type in {"collection", "multitrack", "project", "folder"} and row.absolute_path:
            c_cf = Path(row.absolute_path).name.strip().casefold()
            if c_cf:
                known_container_names.add(c_cf)
                known_container_names.add(_strip_hash_suffix(c_cf))
        if row.absolute_path:
            by_source_path[_norm_key(row.absolute_path)] = (row.id, row.size_bytes)
            if row.size_bytes is not None and row.type not in {"collection", "multitrack", "project", "folder"}:
                size_int = int(row.size_bytes)
                fname_cf = Path(row.absolute_path).name.casefold()
                by_name_and_size[(fname_cf, size_int)] = row.id
                if row.parent_id and row.parent_id in container_info_by_id:
                    parent_abs, parent_names = container_info_by_id[row.parent_id]
                    if parent_abs:
                        try:
                            rel_to_parent = Path(row.absolute_path).relative_to(Path(parent_abs)).as_posix().casefold()
                            if rel_to_parent and size_int > 0:
                                by_rel_and_size[(rel_to_parent, size_int)] = row.id
                                for pname in parent_names:
                                    by_rel_and_size[(f"{pname}/{rel_to_parent}", size_int)] = row.id
                        except Exception:
                            pass
        if row.metadata_json:
            try:
                meta = json.loads(row.metadata_json)
                imp_src = (meta.get("import") or {}).get("source_path")
                if imp_src:
                    by_source_path[_norm_key(imp_src)] = (row.id, row.size_bytes)
            except Exception:
                pass

    for col in collections:
        _, col_names = container_info_by_id.get(col.id, (None, set()))
        col_key = _norm_key(col.source_path) if col.source_path else None
        if col_key:
            by_source_path[col_key] = (col.id, None)
        files_map: dict[str, tuple[int, int | None]] = {}
        try:
            manifest = json.loads(col.manifest_json or "[]")
            for entry in manifest:
                rel = PurePosixPath(entry.get("relative_path", "")).as_posix()
                size = int(entry.get("size_bytes") or 0)
                child_id = entry.get("child_id")
                if child_id and child_id not in existing_ids:
                    continue
                target_id = child_id or col.id
                rel_cf = rel.casefold()
                files_map[rel_cf] = (size, target_id)
                if rel_cf and size > 0:
                    by_rel_and_size[(rel_cf, size)] = target_id
                    for pname in col_names:
                        by_rel_and_size[(f"{pname}/{rel_cf}", size)] = target_id
                    fname_cf = PurePosixPath(rel).name.casefold()
                    if (fname_cf, size) not in by_name_and_size:
                        by_name_and_size[(fname_cf, size)] = target_id
                entry_src = entry.get("source_path")
                if entry_src:
                    by_source_path[_norm_key(entry_src)] = (target_id, size)
                if col.source_path and "::" not in col.source_path and rel:
                    file_abs = str(Path(col.source_path) / Path(rel))
                    by_source_path[_norm_key(file_abs)] = (target_id, size)
        except Exception:
            pass
        if col_key:
            collection_manifests[col_key] = {"item_id": col.id, "files": files_map}

    logs = (
        db.query(models.VaultImportLog.source_path, models.VaultImportLog.item_id)
        .filter(
            models.VaultImportLog.vault_id == vault.id,
            models.VaultImportLog.item_id.isnot(None),
        )
        .all()
    )
    for log in logs:
        if log.source_path and log.item_id in existing_ids:
            key = _norm_key(log.source_path)
            if key not in by_source_path:
                by_source_path[key] = (log.item_id, None)

    return {
        "by_source_path": by_source_path,
        "by_rel_and_size": by_rel_and_size,
        "by_name_and_size": by_name_and_size,
        "known_container_names": known_container_names,
        "collection_manifests": collection_manifests,
    }


def _annotate_entries_db_matches(
    entries: list[dict[str, Any]],
    source: Path,
    source_kind: str,
    lookup_index: dict[str, Any],
) -> None:
    if not lookup_index or not entries:
        return

    by_source_path = lookup_index.get("by_source_path", {})
    by_rel_and_size = lookup_index.get("by_rel_and_size", {})
    by_name_and_size = lookup_index.get("by_name_and_size", {})
    known_container_names = lookup_index.get("known_container_names", set())
    collection_manifests = lookup_index.get("collection_manifests", {})

    source_norm = _norm_key(str(source))
    matched_col_data = collection_manifests.get(source_norm)
    source_name_cf = (source.stem if source_kind == "zip" else source.name).strip().casefold()

    for entry in entries:
        rel = PurePosixPath(entry["relative_path"]).as_posix()
        size_bytes = int(entry.get("size_bytes") or 0)
        if source_kind == "file":
            orig_path = str(source)
        elif source_kind == "zip":
            orig_path = f"{source}::{rel}"
        else:
            orig_path = str(source / Path(rel))
        orig_key = _norm_key(orig_path)

        match_id = None
        if orig_key in by_source_path:
            cand_id, cand_size = by_source_path[orig_key]
            if cand_size is None or cand_size == size_bytes:
                match_id = cand_id

        if match_id is None and matched_col_data:
            files_map = matched_col_data["files"]
            if rel.casefold() in files_map:
                cand_size, cand_id = files_map[rel.casefold()]
                if cand_size == size_bytes:
                    match_id = cand_id

        if match_id is None and size_bytes > 0 and by_rel_and_size:
            full_rel_cf = f"{source_name_cf}/{rel.casefold()}" if source_name_cf else rel.casefold()
            parts = [p for p in full_rel_cf.split("/") if p and p != "."]
            # Check multi-segment relative path suffixes (e.g. "<pack>/<subpath>/<file>" or "<subpath>/<file>")
            for i in range(len(parts) - 1):
                suffix = "/".join(parts[i:])
                cand_id = by_rel_and_size.get((suffix, size_bytes))
                if cand_id is not None:
                    match_id = cand_id
                    break

        if match_id is None and size_bytes > 0:
            if source_kind == "file":
                match_id = by_name_and_size.get((entry["filename"].casefold(), size_bytes))
            elif known_container_names:
                rel_parts = [source_name_cf] + [p.casefold() for p in PurePosixPath(rel).parts[:-1]]
                if any(
                    part in known_container_names or _strip_hash_suffix(part) in known_container_names
                    for part in rel_parts
                    if part
                ):
                    match_id = by_name_and_size.get((entry["filename"].casefold(), size_bytes))

        if match_id is not None:
            entry["already_in_db"] = True
            entry["existing_item_id"] = match_id


def _is_wrapper_or_auxiliary_file(entry: dict[str, Any]) -> bool:
    if entry.get("artifact"):
        return True
    if entry.get("family") in {"audio", "midi", "sequence"}:
        return False
    fname = str(entry.get("filename") or "").casefold()
    if fname.startswith(".") or fname.endswith("_torrent.txt"):
        return True
    ext = str(entry.get("extension") or "").casefold()
    return ext in {".md", ".txt", ".pdf", ".rtf", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".zip", ".rar", ".7z", ".nfo", ".url"}


def _annotate_folder_db_matches(
    nodes: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> None:
    folders = [node for node in nodes if node.get("kind") == "folder"]
    if not folders:
        return
    folders_desc = sorted(folders, key=lambda n: (n.get("depth", 0), n.get("relative_path", "")), reverse=True)
    child_folders_by_parent: dict[str, list[dict[str, Any]]] = {f["relative_path"]: [] for f in folders}
    for folder in folders:
        parent = folder.get("parent_path")
        if parent and parent in child_folders_by_parent:
            child_folders_by_parent[parent].append(folder)

    direct_by_folder: dict[str, list[dict[str, Any]]] = {f["relative_path"]: [] for f in folders}
    for entry in entries:
        parent = entry.get("parent_path", ".")
        if parent in direct_by_folder:
            direct_by_folder[parent].append(entry)

    total_files_by_folder: dict[str, int] = {}
    media_files_by_folder: dict[str, int] = {}
    matched_media_by_folder: dict[str, int] = {}
    primary_files_by_folder: dict[str, int] = {}
    matched_primary_by_folder: dict[str, int] = {}
    matched_all_by_folder: dict[str, int] = {}
    first_id_by_folder: dict[str, int | None] = {}

    for folder in folders_desc:
        fpath = folder["relative_path"]
        direct = direct_by_folder.get(fpath, [])
        t_files = len(direct)
        m_files = sum(1 for e in direct if e.get("family") in {"audio", "midi", "sequence"})
        m_matched = sum(1 for e in direct if e.get("family") in {"audio", "midi", "sequence"} and e.get("already_in_db"))
        p_files = sum(1 for e in direct if not _is_wrapper_or_auxiliary_file(e))
        p_matched = sum(1 for e in direct if not _is_wrapper_or_auxiliary_file(e) and e.get("already_in_db"))
        a_matched = sum(1 for e in direct if e.get("already_in_db"))
        first_id = next((e.get("existing_item_id") for e in direct if e.get("existing_item_id")), None)

        for child in child_folders_by_parent.get(fpath, []):
            cpath = child["relative_path"]
            t_files += total_files_by_folder.get(cpath, 0)
            m_files += media_files_by_folder.get(cpath, 0)
            m_matched += matched_media_by_folder.get(cpath, 0)
            p_files += primary_files_by_folder.get(cpath, 0)
            p_matched += matched_primary_by_folder.get(cpath, 0)
            a_matched += matched_all_by_folder.get(cpath, 0)
            if first_id is None:
                first_id = first_id_by_folder.get(cpath)

        total_files_by_folder[fpath] = t_files
        media_files_by_folder[fpath] = m_files
        matched_media_by_folder[fpath] = m_matched
        primary_files_by_folder[fpath] = p_files
        matched_primary_by_folder[fpath] = p_matched
        matched_all_by_folder[fpath] = a_matched
        first_id_by_folder[fpath] = first_id

        if m_files > 0:
            is_match = m_matched == m_files
        elif p_files > 0:
            is_match = p_matched == p_files
        else:
            is_match = t_files > 0 and a_matched == t_files

        if folder.get("scan_complete", True) and t_files > 0 and is_match:
            folder["already_in_db"] = True
            folder["existing_item_id"] = first_id
        else:
            folder["already_in_db"] = False
            folder["existing_item_id"] = None

    # Mark wrapper/auxiliary files inside completed already_in_db folders so they default to skipped
    in_db_folder_ids = {
        f["relative_path"]: f.get("existing_item_id")
        for f in folders
        if f.get("already_in_db") and f.get("scan_complete", True)
    }
    if in_db_folder_ids:
        for entry in entries:
            if entry.get("already_in_db"):
                continue
            parent = entry.get("parent_path", ".")
            if parent in in_db_folder_ids:
                entry["already_in_db"] = True
                entry["existing_item_id"] = in_db_folder_ids[parent]
                continue
            if "." in in_db_folder_ids:
                entry["already_in_db"] = True
                entry["existing_item_id"] = in_db_folder_ids["."]
                continue
            parts = PurePosixPath(parent).parts
            cur = ""
            for part in parts:
                cur = part if not cur else f"{cur}/{part}"
                if cur in in_db_folder_ids:
                    entry["already_in_db"] = True
                    entry["existing_item_id"] = in_db_folder_ids[cur]
                    break


def _annotate_db_matches(
    nodes: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    source: Path,
    source_kind: str,
    lookup_index: dict[str, Any],
) -> None:
    if not lookup_index:
        return
    _annotate_entries_db_matches(entries, source, source_kind, lookup_index)
    _annotate_folder_db_matches(nodes, entries)


def _compute_filter_options(entries: list[dict[str, Any]]) -> dict[str, Any]:
    type_counts: dict[str, int] = {}
    extension_counts: dict[str, int] = {}
    for entry in entries:
        family = entry.get("family", "file")
        type_counts[family] = type_counts.get(family, 0) + 1
        extension = entry.get("extension", "")
        extension_counts[extension] = extension_counts.get(extension, 0) + 1
    type_labels = {"audio": "Audio", "midi": "MIDI", "sequence": "Sequence", "file": "Other files"}
    return {
        "types": [
            {"value": value, "label": type_labels.get(value, value.title()), "count": count}
            for value, count in sorted(type_counts.items(), key=lambda pair: pair[0])
        ],
        "extensions": [
            {"value": value, "label": value or "(no extension)", "count": count}
            for value, count in sorted(extension_counts.items(), key=lambda pair: (pair[0] == "", pair[0]))
        ],
    }


def _recompute_preview_stats(
    preview: dict[str, Any],
    source: Path,
    source_kind: str,
    *,
    compute_fingerprint: bool = True,
) -> None:
    entries = preview["entries"]
    nodes = preview["nodes"]
    preview["file_count"] = len(entries)
    preview["folder_count"] = sum(node["kind"] == "folder" for node in nodes)
    preview["size_bytes"] = sum(entry["size_bytes"] for entry in entries)
    if compute_fingerprint:
        preview["source_fingerprint"] = _stat_fingerprint(source, source_kind, entries)
    preview["filter_options"] = _compute_filter_options(entries)


def _find_conflicts(db: Session, vault: models.Vault, source: Path, source_kind: str) -> list[dict[str, Any]]:
    if source_kind not in {"folder", "zip"}:
        return []
    existing = crud.get_collection_by_source(db, str(source), vault.id)
    logged = db.query(models.VaultImportLog).filter(
        models.VaultImportLog.vault_id == vault.id,
        models.VaultImportLog.source_path == str(source),
        models.VaultImportLog.item_id.isnot(None),
    ).first()
    if not existing and not logged:
        return []
    return [{
        "kind": "source_already_imported",
        "message": "This source path is already represented in the destination vault.",
        "item_id": existing.id if existing else logged.item_id,
    }]


def create_preview(
    source_path: str,
    vault_id: int | None,
    db: Session,
    progressive: bool = False,
) -> dict[str, Any]:
    started = time.perf_counter()
    source = Path(collection_importer.canonical_source_path(source_path)).resolve()
    source_kind = _source_kind(source)
    vault = _vault_for_request(db, vault_id)
    from . import portable_vaults
    portable_vaults.ensure_vault_online(db, vault)
    store = vaults.vault_store(vault).resolve()
    if source == store or store in source.parents or source in store.parents:
        raise ImportPreviewError("Choose a source outside the destination vault's managed asset store")
    lookup_index = _build_vault_lookup_index(db, vault)
    profile_options = _available_profiles()

    if progressive and source_kind == "folder":
        entries: list[dict[str, Any]] = []
        scan_queue: deque[tuple[Path, str, int]] = deque()
        try:
            with os.scandir(source) as it:
                items = list(it)
            dirs = sorted([d for d in items if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")], key=lambda d: d.name.casefold())
            files = sorted([f for f in items if f.is_file() and not f.is_symlink()], key=lambda f: f.name.casefold())
            root_complete = len(dirs) == 0
            nodes: list[dict[str, Any]] = [_folder_node(".", source.name, 0, scan_complete=root_complete)]
            for d in dirs:
                nodes.append(_folder_node(d.name, d.name, 1, scan_complete=False))
                scan_queue.append((Path(d.path), d.name, 1))
            for f in files:
                stat = f.stat()
                entry = _file_entry(f.name, stat.st_size, stat.st_mtime_ns, len(entries))
                entries.append(entry)
                nodes.append(entry)
        except OSError as exc:
            raise ImportPreviewError(f"Cannot read source directory: {exc}") from exc

        _annotate_entries_db_matches(entries, source, source_kind, lookup_index)
        folder_nodes = [n for n in nodes if n.get("kind") == "folder"]
        if not scan_queue:
            _classify_folders(folder_nodes, entries, source=source)
            _annotate_folder_db_matches(folder_nodes, entries)
        preview_id = uuid.uuid4().hex
        scan_status = "completed" if not scan_queue else "scanning"
        discovered_dirs_count = 1 + len(scan_queue)
        scan_progress_pct = 100 if not scan_queue else max(1, min(99, round((1 / max(1, discovered_dirs_count)) * 100)))
        preview = {
            "preview_id": preview_id,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source_path": str(source),
            "source_kind": source_kind,
            "vault_id": vault.id,
            "source_fingerprint": _stat_fingerprint(source, source_kind, entries) if not scan_queue else "",
            "title": source.name,
            "entries": entries,
            "nodes": nodes,
            "file_count": len(entries),
            "folder_count": len(folder_nodes),
            "size_bytes": sum(entry["size_bytes"] for entry in entries),
            "inspection_ms": round((time.perf_counter() - started) * 1000),
            "profiles": profile_options,
            "folder_type_options": [
                {"value": "type:folder", "label": "Folder"},
                {"value": "action:contain", "label": "Folder"},
                {"value": "action:ignore", "label": "Ignore"},
            ],
            "filter_options": _compute_filter_options(entries),
            "conflicts": _find_conflicts(db, vault, source, source_kind),
            "warnings": [],
            "scan_status": scan_status,
            "scan_progress_pct": scan_progress_pct,
            "scanned_folders": 1,
            "total_discovered_folders": discovered_dirs_count,
            "_folder_nodes": folder_nodes,
            "_top_folders_total": max(1, len(dirs)),
            "_scanned_dirs_count": 1,
            "_discovered_dirs_count": discovered_dirs_count,
            "_last_classify_time": time.perf_counter(),
            "_scan_queue": scan_queue,
            "_lookup_index": lookup_index,
            "_user_deselected_folders": set(),
            "_started_time": started,
            "created_epoch": time.time(),
        }
        return preview

    entries, nodes = _scan_source(source, source_kind)
    _classify_folders(nodes, entries, source=source if source_kind == "folder" else None)
    _annotate_db_matches(nodes, entries, source, source_kind, lookup_index)
    folder_count = sum(node["kind"] == "folder" for node in nodes)
    return {
        "preview_id": uuid.uuid4().hex,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source_path": str(source),
        "source_kind": source_kind,
        "vault_id": vault.id,
        "source_fingerprint": _stat_fingerprint(source, source_kind, entries),
        "title": source.stem if source_kind in {"file", "zip"} else source.name,
        "entries": entries,
        "nodes": nodes,
        "file_count": len(entries),
        "folder_count": folder_count,
        "size_bytes": sum(entry["size_bytes"] for entry in entries),
        "inspection_ms": round((time.perf_counter() - started) * 1000),
        "profiles": profile_options,
        "folder_type_options": [
            {"value": "type:folder", "label": "Folder"},
            {"value": "action:contain", "label": "Folder"},
            {"value": "action:ignore", "label": "Ignore"},
        ],
        "filter_options": _compute_filter_options(entries),
        "conflicts": _find_conflicts(db, vault, source, source_kind),
        "warnings": [],
        "scan_status": "completed",
        "scan_progress_pct": 100,
        "scanned_folders": max(1, folder_count),
        "total_discovered_folders": max(1, folder_count),
        "created_epoch": time.time(),
    }


def _relative_is_within(relative_path: str, folder_path: str) -> bool:
    return folder_path == "." or relative_path == folder_path or relative_path.startswith(folder_path + "/")


def _is_intervening_ignored(path: str, parent: str, assignments: dict[str, str]) -> bool:
    path_pp = PurePosixPath(path)
    if parent == ".":
        parts = path_pp.parts
        current = PurePosixPath()
        for part in parts[:-1]:
            current = current / part
            if assignments.get(current.as_posix()) == "action:ignore":
                return True
        return False
    else:
        parent_pp = PurePosixPath(parent)
        try:
            rel = path_pp.relative_to(parent_pp)
        except ValueError:
            return False
        current = parent_pp
        for part in rel.parts[:-1]:
            current = current / part
            if assignments.get(current.as_posix()) == "action:ignore":
                return True
        return False


def _topmost_folder_targets(assignments: dict[str, str]) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for path, assignment in sorted(
        assignments.items(),
        key=lambda pair: (0 if pair[0] == "." else len(PurePosixPath(pair[0]).parts), pair[0]),
    ):
        if not assignment or assignment == "action:ignore":
            continue
        contained = False
        for parent, _parent_assignment in targets:
            if _relative_is_within(path, parent):
                contained = True
                break
        if not contained:
            targets.append((path, assignment))
    return targets


def _dissolved_relative_path(
    entry_rel: str,
    target_rel: str,
    folder_assignments: dict[str, str],
    reserved: set[str] | None = None,
) -> str:
    relative = PurePosixPath(entry_rel)
    prefix = PurePosixPath() if target_rel == "." else PurePosixPath(target_rel)
    rebased = relative if target_rel == "." else relative.relative_to(prefix)
    if len(rebased.parts) > 1 and folder_assignments:
        kept_parts: list[str] = []
        curr = prefix
        for part in rebased.parts[:-1]:
            curr = curr / part if str(curr) not in ("", ".") else PurePosixPath(part)
            if folder_assignments.get(curr.as_posix()) == "action:ignore":
                continue
            kept_parts.append(part)
        kept_parts.append(rebased.name)
        rebased = PurePosixPath(*kept_parts)
    candidate = rebased.as_posix()
    if reserved is None:
        return candidate
    if candidate.casefold() not in reserved:
        reserved.add(candidate.casefold())
        return candidate
    parent = rebased.parent
    stem = Path(rebased.name).stem or "asset"
    suffix = Path(rebased.name).suffix
    counter = 2
    while True:
        alt_name = f"{stem}_{counter}{suffix}"
        alt = (parent / alt_name).as_posix() if str(parent) not in ("", ".") else alt_name
        if alt.casefold() not in reserved:
            reserved.add(alt.casefold())
            return alt
        counter += 1


def _find_target_for_entry(entry_rel: str, targets: list[dict[str, Any]]) -> dict[str, Any] | None:
    matching = [t for t in targets if _relative_is_within(entry_rel, t["relative_path"])]
    if not matching:
        return None
    return max(matching, key=lambda t: (0 if t["relative_path"] == "." else len(PurePosixPath(t["relative_path"]).parts)))


def _is_contained_by(relative_path: str, target_path: str, assignments: dict[str, str] | None = None) -> bool:
    """Check if relative_path is contained within target_path."""
    return _relative_is_within(relative_path, target_path)


def _resolve_folder_assignment(assignment: str, available_profiles: list[dict[str, Any]]) -> tuple[str, str | None]:
    if assignment in {"action:contain", "type:folder", "type:collection"}:
        return "folder", None
    if assignment in {"profile:zoom_h4", "type:zoom_h4"}:
        return "zoom_h4", "zoom_h4"
    if assignment in FOLDER_TYPE_ASSIGNMENTS:
        return FOLDER_TYPE_ASSIGNMENTS[assignment]
    if assignment.startswith("profile:"):
        profile_id = assignment.split(":", 1)[1]
        profile = next((value for value in available_profiles if value["id"] == profile_id), None)
        if not profile or profile["container_type"] not in {"collection", "folder", "multitrack", "zoom_h4"}:
            raise ImportPreviewError(f"Unknown folder profile: {profile_id}")
        if profile["container_type"] in {"collection", "folder"}:
            return "folder", profile_id
        return profile["container_type"], profile_id
    raise ImportPreviewError(f"Unsupported folder classification: {assignment}")


@contextmanager
def _materialized_root(preview: dict[str, Any]):
    source = Path(preview["source_path"])
    if preview["source_kind"] == "folder":
        yield source
    elif preview["source_kind"] == "file":
        yield source.parent
    else:
        with tempfile.TemporaryDirectory(prefix="gaia-import-extract-") as temporary:
            root = Path(temporary)
            collection_importer._extract_zip(source, root)
            yield root


def _copy_entries(
    root: Path,
    destination: Path,
    entries: Iterable[dict[str, Any]],
    prefix: str,
    cancelled: Callable[[], bool],
    progress: Callable[[str, int, bool], None],
) -> None:
    prefix_path = PurePosixPath() if prefix == "." else PurePosixPath(prefix)
    for entry in entries:
        if cancelled():
            raise ImportCancelled()
        relative = PurePosixPath(entry["relative_path"])
        rebased = relative if prefix == "." else relative.relative_to(prefix_path)
        source_file = root.joinpath(*relative.parts)
        target_file = destination.joinpath(*rebased.parts)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        _copy_file_to_staging(source_file, target_file, lambda copied: progress(entry["filename"], copied, False))
        progress(entry["filename"], 0, True)


def _copy_file_to_staging(source: Path, destination: Path, progress: Callable[[int], None]) -> str:
    """Copy one file with byte progress while calculating its content hash."""
    digest = hashlib.sha256()
    with source.open("rb") as source_handle, destination.open("wb") as destination_handle:
        while True:
            chunk = source_handle.read(COPY_PROGRESS_CHUNK_BYTES)
            if not chunk:
                break
            destination_handle.write(chunk)
            digest.update(chunk)
            progress(len(chunk))
    shutil.copystat(source, destination)
    return digest.hexdigest()


def _original_source_path(preview: dict[str, Any], relative_path: str) -> str:
    if preview["source_kind"] == "file":
        return preview["source_path"]
    if preview["source_kind"] == "zip":
        return f"{preview['source_path']}::{relative_path}"
    relative = PurePosixPath(relative_path)
    return str(Path(preview["source_path"]).joinpath(*relative.parts))


def _manifest_seed(preview: dict[str, Any], entry: dict[str, Any], relative_path: str, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "filename": entry["filename"],
        "relative_path": relative_path,
        "source_path": _original_source_path(preview, entry["relative_path"]),
        "type": entry.get("type", "item"),
        "mime_type": entry.get("mime_type"),
        "size_bytes": entry.get("size_bytes"),
        "duration_seconds": None,
        "bpm": None,
        "key": None,
        "is_loop": False,
        "tags": [],
        "streamable": False,
    }


def _process_staged_entries(
    staging_root: Path,
    entries: list[dict[str, Any]],
    destinations: list[Path],
    cancelled: Callable[[], bool],
    progress: Callable[[str], None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Legacy helper retained for compatibility with older callers and tests."""
    if not entries:
        return [], []
    if len(entries) != len(destinations):
        raise ValueError("Every staged import entry requires one managed destination")

    def analyze(entry: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        source_path = staging_root / Path(entry["relative_path"])
        entry_warnings: list[str] = []
        try:
            analyzed = collection_importer.analyze_manifest_entry(staging_root, dict(entry))
        except Exception as exc:
            analyzed = {
                **entry,
                "title": Path(entry["filename"]).stem,
                "streamable": entry.get("type") in {"audio", "track", "sample"},
            }
            entry_warnings.append(
                f"Automatic analysis failed for {entry['source_path']}: {exc}. "
                "The file was imported with basic metadata and can be analyzed later."
            )
        try:
            analyzed["file_hash"] = integrity.calculate_file_hash(str(source_path))
        except Exception as exc:
            analyzed["file_hash"] = ""
            entry_warnings.append(f"Could not hash {entry['source_path']}: {exc}.")
        return analyzed, entry_warnings

    results: list[dict[str, Any] | None] = [None] * len(entries)
    warnings: list[str] = []
    for index, entry in enumerate(entries):
        if cancelled():
            raise ImportCancelled()
        analyzed, entry_warnings = analyze(entry)
        destination = destinations[index]
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging_root / Path(entry["relative_path"]), destination)
        results[index] = analyzed
        warnings.extend(entry_warnings)
        progress(entry["filename"])
    return [entry for entry in results if entry is not None], warnings


def _collection_tags(contents: list[dict[str, Any]]) -> list[str]:
    counts: dict[str, int] = {}
    media = [entry for entry in contents if entry.get("type") in {"audio", "midi", "sample"}]
    for entry in media:
        for tag in entry.get("tags", []):
            counts[tag] = counts.get(tag, 0) + 1
    threshold = max(2, round(len(media) * 0.03))
    return [tag for tag, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])) if count >= threshold][:6]


def _forced_item_type(original_path: str, entry: dict[str, Any], job: dict[str, Any]) -> str:
    preview_entry = _preview_entry(original_path, job)
    if not preview_entry:
        return entry.get("type", "item")
    return job["item_types"].get(str(preview_entry["index"]), preview_entry["type"])


def _preview_entry(original_path: str, job: dict[str, Any]) -> dict[str, Any] | None:
    return next((value for value in job["preview"]["entries"] if value["relative_path"] == original_path), None)


def _item_schema_for_manifest(
    entry: dict[str, Any],
    absolute_path: Path,
    vault_id: int,
    parent_id: int | None,
    forced_type: str,
    *,
    storage_mode: str = "managed",
    availability: str = "ready",
):
    common = {
        "absolute_path": str(absolute_path.resolve()),
        "vault_id": vault_id,
        "parent_id": parent_id,
        "storage_mode": storage_mode,
        "availability": availability,
        "file_hash": entry.get("file_hash"),
        "size_bytes": entry.get("size_bytes"),
        "mime_type": entry.get("mime_type"),
    }
    audio_metadata = dict(entry.get("audio_metadata") or {})
    if not audio_metadata:
        audio_metadata = {
            field: entry.get(field)
            for field in collection_importer.AUDIO_METADATA_FIELDS
            if entry.get(field) is not None
        }
    if forced_type == "sample":
        return schemas.SampleItemCreate(
            **common,
            bpm=entry.get("bpm"),
            key=entry.get("key"),
            is_loop=bool(entry.get("is_loop")),
            attributes={"audio_metadata": audio_metadata} if audio_metadata else {},
        )
    if forced_type == "track":
        return schemas.TrackItemCreate(
            **common,
            title=audio_metadata.get("title"),
            author=entry.get("author"),
            album=entry.get("album"),
            album_artist=entry.get("album_artist"),
            release_year=entry.get("release_year"),
            genre=entry.get("genre"),
            track_number=entry.get("track_number"),
            disc_number=entry.get("disc_number"),
            comment=entry.get("comment"),
            attributes={"audio_metadata": audio_metadata} if audio_metadata else {},
        )
    if forced_type == "audio":
        attributes = {
            "analysis": {"is_loop": bool(entry.get("is_loop")), "bpm": entry.get("bpm"), "key": entry.get("key")}
        }
        if audio_metadata:
            attributes["audio_metadata"] = audio_metadata
        return schemas.AudioItemCreate(**common, attributes=attributes)
    if forced_type == "video":
        attributes = {}
        if entry.get("video_metadata"):
            attributes["video_metadata"] = entry["video_metadata"]
        if entry.get("duration_seconds") is not None:
            attributes["analysis"] = {"duration_seconds": entry.get("duration_seconds")}
        return schemas.VideoItemCreate(**common, attributes=attributes)
    if forced_type == "midi":
        return schemas.MidiItemCreate(**common, bpm=entry.get("bpm"), key=entry.get("key"))
    return schemas.ItemCreate(**common, type=forced_type if forced_type in {"sequence", "item"} else "item")


def _index_children(db: Session, snapshot: dict[str, Any], vault_id: int, parent_id: int, job: dict[str, Any], prefix: str) -> None:
    root = Path(snapshot["absolute_path"])
    subfolder_ids_by_rel: dict[str, int] = {}
    if snapshot.get("type") in {"folder", "collection"}:
        rel_folders: set[str] = set()
        for entry in snapshot["contents"]:
            rel_parts = PurePosixPath(entry["relative_path"]).parts[:-1]
            for depth_idx in range(1, len(rel_parts) + 1):
                rel_folders.add(PurePosixPath(*rel_parts[:depth_idx]).as_posix())
        for folder_rel in sorted(rel_folders, key=lambda p: (len(PurePosixPath(p).parts), p.casefold())):
            f_parts = PurePosixPath(folder_rel).parts
            parent_rel = PurePosixPath(*f_parts[:-1]).as_posix() if len(f_parts) > 1 else ""
            f_parent_id = subfolder_ids_by_rel.get(parent_rel, parent_id) if parent_rel else parent_id
            f_abs = (root / Path(folder_rel)).resolve()
            existing_sub = (
                db.query(models.FolderItem)
                .filter(
                    models.FolderItem.vault_id == vault_id,
                    models.FolderItem.absolute_path == str(f_abs),
                )
                .first()
            )
            if existing_sub:
                subfolder_ids_by_rel[folder_rel] = existing_sub.id
            else:
                f_src = (
                    f"{snapshot['source_path']}::{folder_rel}"
                    if snapshot.get("source_kind") == "zip"
                    else str(Path(snapshot["source_path"]) / Path(folder_rel))
                    if snapshot.get("source_path")
                    else str(f_abs)
                )
                sub_schema = schemas.FolderItemCreate(
                    absolute_path=str(f_abs),
                    vault_id=vault_id,
                    parent_id=f_parent_id,
                    storage_mode=snapshot.get("storage_mode", "managed"),
                    availability=snapshot.get("availability", "ready"),
                    size_bytes=0,
                    mime_type="inode/directory",
                    title=f_parts[-1],
                    source_kind=snapshot.get("source_kind", "folder"),
                    source_path=f_src,
                    contents=[],
                    warnings=[],
                    attributes={
                        "is_folder": True,
                        "profile_id": "folder",
                        "profile_label": "Folder",
                        "import": {
                            "job_id": job["job_id"],
                            "mode": job["transfer_mode"],
                            "source_path": f_src,
                        },
                    },
                )
                created_sub = crud.create_item(db, sub_schema, commit=False, flush=True)
                subfolder_ids_by_rel[folder_rel] = created_sub.id

    pending: list[tuple[models.Item, dict[str, Any], dict[str, Any] | None]] = []
    for entry in snapshot["contents"]:
        original = entry.get("preview_relative_path") or (
            entry["relative_path"] if prefix == "." else (PurePosixPath(prefix) / entry["relative_path"]).as_posix()
        )
        entry.pop("preview_relative_path", None)
        forced_type = _forced_item_type(original, entry, job)
        preview_entry = _preview_entry(original, job)
        rel_parent = PurePosixPath(entry["relative_path"]).parent.as_posix()
        item_parent_id = (
            subfolder_ids_by_rel.get(rel_parent, parent_id)
            if rel_parent not in ("", ".") and snapshot.get("type") in {"folder", "collection"}
            else parent_id
        )
        item_schema = _item_schema_for_manifest(
            entry,
            root / Path(entry["relative_path"]),
            vault_id,
            item_parent_id,
            forced_type,
            storage_mode=snapshot.get("storage_mode", "managed"),
            availability=snapshot.get("availability", "ready"),
        )
        if preview_entry and preview_entry.get("profile_role"):
            attributes = dict(item_schema.attributes or {})
            attributes.update(
                profile_role=preview_entry["profile_role"],
                profile_role_reason=preview_entry.get("profile_role_reason"),
            )
            item_schema.attributes = attributes
        attributes = dict(item_schema.attributes or {})
        attributes["import"] = {
            "job_id": job["job_id"],
            "mode": job["transfer_mode"],
            "source_path": entry["source_path"],
            "state": "ready" if snapshot.get("availability") == "ready" else "registered",
            "registered_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        item_schema.attributes = attributes
        child = crud.create_item(
            db,
            item_schema,
            commit=False,
            flush=False,
        )
        entry["type"] = forced_type
        entry["storage_mode"] = snapshot.get("storage_mode", "managed")
        entry["availability"] = snapshot.get("availability", "ready")
        if preview_entry and preview_entry.get("profile_role"):
            entry["profile_role"] = preview_entry["profile_role"]
        pending.append((child, entry, preview_entry))
    crud.set_items_tags(db, [(child, entry.get("tags", [])) for child, entry, _ in pending])
    for child, entry, _ in pending:
        entry["child_id"] = child.id


def _container_snapshot(
    preview: dict[str, Any],
    destination: Path,
    target: dict[str, Any],
    contents: list[dict[str, Any]],
    import_warnings: list[str],
    *,
    analyze: bool = True,
    storage_mode: str = "managed",
    availability: str = "ready",
) -> dict[str, Any]:
    analysis: dict[str, Any] = {}
    warnings = list(import_warnings)
    if analyze and target["container_type"] in {"multitrack", "zoom_h4"}:
        try:
            analysis = multitrack_analyzer.analyze_multitrack_folder(str(destination), recursive=False)
        except Exception as exc:
            warnings.append(
                f"Automatic multitrack analysis failed for {target['title']}: {exc}. "
                "The files were imported and can be analyzed later."
            )
        stems = analysis.get("stems", []) or []
        if stems and not analysis.get("is_valid_length"):
            warnings.append(f"Stem lengths differ by {float(analysis.get('length_variance') or 0):.4f} seconds.")
    else:
        stems = []
    for stem in stems:
        stem["absolute_path"] = str(destination / Path(stem.get("relative_path", "")))
    if target["relative_path"] == ".":
        source_path = preview["source_path"]
    elif preview["source_kind"] == "zip":
        source_path = f"{preview['source_path']}::{target['relative_path']}"
    else:
        source_path = str(Path(preview["source_path"]) / Path(target["relative_path"]))
    return {
        "absolute_path": str(destination),
        "source_path": source_path,
        "source_kind": preview["source_kind"],
        "title": target["title"],
        "contents": contents,
        "type": target["container_type"],
        "mime_type": "application/zip" if preview["source_kind"] == "zip" else "inode/directory",
        "size_bytes": sum(int(entry.get("size_bytes") or 0) for entry in contents),
        "stems": stems,
        "key": analysis.get("key"),
        "bpm": analysis.get("bpm"),
        "is_valid_length": analysis.get("is_valid_length", False),
        "length_variance": analysis.get("length_variance", 0.0),
        "warnings": warnings,
        "storage_mode": storage_mode,
        "availability": availability,
    }


def _create_container(db: Session, snapshot: dict[str, Any], vault: models.Vault, job: dict[str, Any], target: dict[str, Any]) -> models.Item:
    profile = next((value for value in job["preview"]["profiles"] if value["id"] == target.get("profile_id")), None)
    attributes = {
        "import": {
            "job_id": job["job_id"],
            "source_fingerprint": job["preview"]["source_fingerprint"],
            "source_kind": snapshot["source_kind"],
            "imported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "immutable": target.get("profile_id") == "sample_pack",
        }
    }
    if profile:
        attributes.update(profile_id=profile["id"], profile_bundle_id=profile["bundle_id"], profile_label=profile["label"])
    common = {
        "absolute_path": snapshot["absolute_path"], "vault_id": vault.id,
        "storage_mode": snapshot.get("storage_mode", "managed"),
        "availability": snapshot.get("availability", "ready"),
        "size_bytes": snapshot["size_bytes"], "mime_type": snapshot["mime_type"],
        "title": snapshot["title"], "source_kind": snapshot["source_kind"],
        "source_path": snapshot["source_path"], "contents": snapshot["contents"],
        "warnings": snapshot["warnings"], "attributes": attributes,
    }
    if snapshot["type"] == "zoom_h4":
        schema = schemas.ZoomH4ItemCreate(
            **common, stems=snapshot["stems"], key=snapshot["key"], bpm=snapshot["bpm"],
            is_valid_length=snapshot["is_valid_length"], length_variance=snapshot["length_variance"],
        )
    elif snapshot["type"] == "multitrack":
        schema = schemas.MultitrackItemCreate(
            **common, stems=snapshot["stems"], key=snapshot["key"], bpm=snapshot["bpm"],
            is_valid_length=snapshot["is_valid_length"], length_variance=snapshot["length_variance"],
        )
    else:
        schema = schemas.FolderItemCreate(**common)
    result = crud.create_item(db, schema, commit=False)
    _index_children(db, snapshot, vault.id, result.id, job, target["relative_path"])
    crud.save_collection_contents(db, result, snapshot["contents"], commit=False, flush=False)
    tags = _collection_tags(snapshot["contents"])
    if tags:
        crud.set_items_tags(db, [(result, tags)])
    return result


def _item_payload(item: models.Item) -> dict[str, Any]:
    audio_metadata = dict((getattr(item, "attributes", {}) or {}).get("audio_metadata") or {})
    return {
        "id": item.id,
        "type": item.type,
        "display_type": item.attributes.get("profile_label") or item.type,
        "title": getattr(item, "title", None) or Path(item.absolute_path).name,
        "absolute_path": item.absolute_path,
        "source_path": crud._source_path(item),
        "storage_mode": item.storage_mode,
        "availability": item.availability,
        "size_bytes": item.size_bytes,
        "author": audio_metadata.get("author"),
        "release_year": audio_metadata.get("release_year"),
        "album": audio_metadata.get("album"),
        "album_artist": audio_metadata.get("album_artist"),
        "genre": audio_metadata.get("genre"),
        "track_number": audio_metadata.get("track_number"),
        "disc_number": audio_metadata.get("disc_number"),
        "comment": audio_metadata.get("comment"),
        "audio_metadata": audio_metadata,
    }


class ImportJobManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gaia-import")

    def _prune(self) -> None:
        now = time.time()
        self._previews = {key: value for key, value in self._previews.items() if now - value["created_epoch"] < PREVIEW_TTL_SECONDS}
        self._jobs = {key: value for key, value in self._jobs.items() if value["status"] not in TERMINAL_STATUSES or now - value["created_epoch"] < JOB_RETENTION_SECONDS}

    def create_preview(
        self,
        source_path: str,
        vault_id: int | None,
        db: Session,
        progressive: bool = False,
    ) -> dict[str, Any]:
        preview = create_preview(source_path, vault_id, db, progressive=progressive)
        with self._lock:
            self._prune()
            self._previews[preview["preview_id"]] = preview
            if preview.get("scan_status") == "scanning":
                source = Path(preview["source_path"])
                self._executor.submit(self._run_progressive_scan, preview["preview_id"], source, preview["vault_id"])
        return self._public_preview(preview)

    def _public_preview(self, preview: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in preview.items() if not k.startswith("_")}

    def get_preview(self, preview_id: str, since_index: int | None = None) -> dict[str, Any]:
        with self._lock:
            self._prune()
            preview = self._previews.get(preview_id)
            if not preview:
                raise ImportPreviewError("Preview expired or was not found. Inspect the source again.")
            if since_index is not None:
                idx = max(0, int(since_index))
                folder_nodes = preview.get("_folder_nodes")
                if folder_nodes is None:
                    folder_nodes = [n for n in preview["nodes"] if n.get("kind") == "folder"]
                # Cap per-poll entry chunk so a single 100k-file burst doesn't stall JSON serialization
                max_chunk = 8000
                entries_list = preview["entries"]
                new_entries = entries_list[idx : idx + max_chunk]
                delta = {
                    "preview_id": preview["preview_id"],
                    "scan_status": "scanning" if (idx + len(new_entries) < len(entries_list)) else preview["scan_status"],
                    "scan_progress_pct": preview.get("scan_progress_pct", 100 if preview["scan_status"] == "completed" else 0),
                    "scanned_folders": preview.get("scanned_folders", preview.get("folder_count", 1)),
                    "total_discovered_folders": preview.get("total_discovered_folders", preview.get("folder_count", 1)),
                    "file_count": preview["file_count"],
                    "folder_count": preview["folder_count"],
                    "size_bytes": preview["size_bytes"],
                    "inspection_ms": preview["inspection_ms"],
                    "filter_options": preview["filter_options"],
                    "conflicts": preview["conflicts"],
                    "warnings": preview["warnings"],
                    "folder_nodes": list(folder_nodes),
                    "new_entries": list(new_entries),
                    "since_index": idx,
                    "next_index": idx + len(new_entries),
                    "total_entries": len(entries_list),
                }
                return json.loads(json.dumps(delta))
            safe = self._public_preview(preview)
            return json.loads(json.dumps(safe))

    def skip_preview_folder(self, preview_id: str, folder_path: str, skip: bool = True) -> dict[str, Any]:
        with self._lock:
            self._prune()
            preview = self._previews.get(preview_id)
            if not preview:
                raise ImportPreviewError("Preview not found")
            deselected = preview.setdefault("_user_deselected_folders", set())
            if skip:
                deselected.add(folder_path)
            else:
                deselected.discard(folder_path)
            return {"status": "ok", "folder_path": folder_path, "skip": skip}

    def _run_progressive_scan(self, preview_id: str, source: Path, vault_id: int) -> None:
        try:
            while True:
                batch_targets: list[tuple[Path, str, int]] = []
                with self._lock:
                    preview = self._previews.get(preview_id)
                    if not preview or preview.get("scan_status") != "scanning":
                        return
                    scan_queue = preview.get("_scan_queue")
                    deselected = set(preview.get("_user_deselected_folders") or set())
                    lookup_idx = preview.get("_lookup_index") or {}
                    while scan_queue and len(batch_targets) < 16:
                        cand_dir, cand_rel, cand_depth = scan_queue.popleft()
                        if any(cand_rel == p or cand_rel.startswith(f"{p}/") for p in deselected):
                            continue
                        batch_targets.append((cand_dir, cand_rel, cand_depth))

                    if not batch_targets and not scan_queue:
                        folder_nodes = preview.get("_folder_nodes") or [n for n in preview["nodes"] if n.get("kind") == "folder"]
                        for node in folder_nodes:
                            node["scan_complete"] = True
                        _classify_folders(folder_nodes, preview["entries"], source=source)
                        _annotate_folder_db_matches(folder_nodes, preview["entries"])
                        _recompute_preview_stats(preview, source, "folder", compute_fingerprint=True)
                        preview["scan_progress_pct"] = 100
                        preview["scanned_folders"] = len(folder_nodes)
                        preview["total_discovered_folders"] = len(folder_nodes)
                        preview["scan_status"] = "completed"
                        preview["inspection_ms"] = round((time.perf_counter() - preview.get("_started_time", time.perf_counter())) * 1000)
                        return

                batch_folders: list[dict[str, Any]] = []
                batch_nodes: list[dict[str, Any]] = []
                batch_entries: list[dict[str, Any]] = []
                discovered_dirs: list[tuple[Path, str, int]] = []
                batch_bytes = 0

                for current_dir, current_rel, current_depth in batch_targets:
                    try:
                        with os.scandir(current_dir) as it:
                            items = list(it)
                        dirs = sorted([d for d in items if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")], key=lambda d: d.name.casefold())
                        files = sorted([f for f in items if f.is_file() and not f.is_symlink()], key=lambda f: f.name.casefold())

                        for d in dirs:
                            child_rel = f"{current_rel}/{d.name}"
                            fnode = _folder_node(child_rel, d.name, current_depth + 1, scan_complete=False)
                            batch_folders.append(fnode)
                            batch_nodes.append(fnode)
                            discovered_dirs.append((Path(d.path), child_rel, current_depth + 1))

                        for f in files:
                            child_rel = f"{current_rel}/{f.name}"
                            stat = f.stat()
                            entry = _file_entry(child_rel, stat.st_size, stat.st_mtime_ns, 0)
                            batch_entries.append(entry)
                            batch_nodes.append(entry)
                            batch_bytes += int(stat.st_size)
                    except OSError:
                        continue

                if batch_entries and lookup_idx:
                    _annotate_entries_db_matches(batch_entries, source, "folder", lookup_idx)

                with self._lock:
                    preview = self._previews.get(preview_id)
                    if not preview:
                        return
                    scan_queue = preview.get("_scan_queue")
                    deselected = set(preview.get("_user_deselected_folders") or set())
                    added_dirs = 0
                    for d_item in discovered_dirs:
                        if not any(d_item[1] == p or d_item[1].startswith(f"{p}/") for p in deselected):
                            scan_queue.append(d_item)
                            added_dirs += 1

                    folder_nodes = preview.setdefault("_folder_nodes", [n for n in preview["nodes"] if n.get("kind") == "folder"])
                    folder_nodes.extend(batch_folders)

                    start_idx = len(preview["entries"])
                    for i, e in enumerate(batch_entries):
                        e["index"] = start_idx + i
                        e["node_id"] = f"file:{e['index']}"
                    preview["entries"].extend(batch_entries)
                    preview["nodes"].extend(batch_nodes)

                    preview["file_count"] = len(preview["entries"])
                    preview["folder_count"] = len(folder_nodes)
                    preview["size_bytes"] = int(preview.get("size_bytes", 0)) + batch_bytes

                    scanned_dirs = int(preview.get("_scanned_dirs_count", 1)) + len(batch_targets)
                    discovered_total = max(scanned_dirs, scanned_dirs + len(scan_queue))
                    preview["_scanned_dirs_count"] = scanned_dirs
                    preview["_discovered_dirs_count"] = discovered_total
                    preview["scanned_folders"] = scanned_dirs
                    preview["total_discovered_folders"] = discovered_total

                    pending_paths = {q_rel for _, q_rel, _ in scan_queue}
                    newly_completed = False
                    newly_completed_top = False
                    top_completed_count = 0
                    top_total = max(1, int(preview.get("_top_folders_total", 1)))

                    for node in folder_nodes:
                        fpath = node["relative_path"]
                        was_complete = bool(node.get("scan_complete", False))
                        now_complete = (
                            (len(pending_paths) == 0)
                            if fpath == "."
                            else not any(p == fpath or p.startswith(f"{fpath}/") for p in pending_paths)
                        )
                        node["scan_complete"] = now_complete
                        if node.get("depth") == 1 and now_complete:
                            top_completed_count += 1
                        if now_complete and not was_complete:
                            newly_completed = True
                            if node.get("depth", 0) <= 2:
                                newly_completed_top = True

                    is_finished = len(scan_queue) == 0
                    now_perf = time.perf_counter()
                    last_classify = float(preview.get("_last_classify_time", 0.0))
                    should_reclassify = is_finished or newly_completed_top or (newly_completed and (now_perf - last_classify) >= 0.25)

                    if should_reclassify:
                        _classify_folders(folder_nodes, preview["entries"], source=source)
                        _annotate_folder_db_matches(folder_nodes, preview["entries"])
                        preview["filter_options"] = _compute_filter_options(preview["entries"])
                        preview["_last_classify_time"] = time.perf_counter()

                    if is_finished:
                        _recompute_preview_stats(preview, source, "folder", compute_fingerprint=True)
                        preview["scan_progress_pct"] = 100
                        preview["scan_status"] = "completed"
                        preview["inspection_ms"] = round((time.perf_counter() - preview.get("_started_time", time.perf_counter())) * 1000)
                        return

                    dir_ratio = scanned_dirs / max(1, discovered_total)
                    top_ratio = top_completed_count / top_total
                    blended_pct = round((0.55 * top_ratio + 0.45 * dir_ratio) * 100)
                    prev_pct = int(preview.get("scan_progress_pct", 1))
                    preview["scan_progress_pct"] = max(prev_pct, min(99, max(1, blended_pct)))
                    preview["inspection_ms"] = round((time.perf_counter() - preview.get("_started_time", time.perf_counter())) * 1000)
        except Exception:
            with self._lock:
                preview = self._previews.get(preview_id)
                if preview:
                    folder_nodes = preview.get("_folder_nodes") or [n for n in preview.get("nodes", []) if n.get("kind") == "folder"]
                    for node in folder_nodes:
                        node["scan_complete"] = True
                    _classify_folders(folder_nodes, preview.get("entries", []), source=source)
                    _annotate_folder_db_matches(folder_nodes, preview.get("entries", []))
                    _recompute_preview_stats(preview, source, "folder", compute_fingerprint=True)
                    preview["scan_progress_pct"] = 100
                    preview["scan_status"] = "completed"

    def _preview(self, preview_id: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            preview = self._previews.get(preview_id)
            if not preview:
                raise ImportPreviewError("Preview expired or was not found. Inspect the source again.")
            safe = self._public_preview(preview)
            return json.loads(json.dumps(safe))

    def _log_path(self, job_id: str) -> Path:
        now = dt.datetime.now(dt.timezone.utc)
        directory = paths.import_logs_directory() / now.strftime("%Y-%m-%d")
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{now.strftime('%Y-%m-%dT%H-%M-%S-%fZ')}_{job_id}.log"

    def _append_log(self, task: dict[str, Any], event: str, **details: Any) -> None:
        type_counts: dict[str, int] = {}
        for value in task["item_types"].values():
            type_counts[value] = type_counts.get(value, 0) + 1
        record = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(), "event": event,
            "job_id": task["job_id"], "preview_id": task["preview"]["preview_id"],
            "source_path": task["preview"]["source_path"], "vault_id": task["preview"]["vault_id"],
            "source_fingerprint": task["preview"]["source_fingerprint"],
            "folder_assignments": task["folder_assignments"],
            "item_type_counts": type_counts,
            "transfer_mode": task["transfer_mode"],
            "conflict_action": task["conflict_action"],
            **details,
        }
        with open(task["log_path"], "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()

    def _public_task(self, task: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in task.items() if key not in {"preview", "cancel_requested", "created_epoch", "targets", "item_types", "folder_assignments"}}

    def create_job(self, request: schemas.ImportJobCreateRequest) -> dict[str, Any]:
        preview = self._preview(request.preview_id)
        if request.transfer_mode == "move" and not request.move_confirmed:
            raise ImportPreviewError("Moving requires confirmation that the original files will be removed")
        if request.transfer_mode == "keep" and preview["source_kind"] == "zip":
            raise ImportPreviewError("ZIP contents cannot be kept as external references")
        valid_folders = {node["relative_path"] for node in preview["nodes"] if node["kind"] == "folder"}
        folder_assignments = {path: value for path, value in request.folder_assignments.items() if value}
        if not set(folder_assignments).issubset(valid_folders):
            raise ImportPreviewError("A folder classification no longer belongs to this preview")
        targets = []
        for relative_path, assignment in _topmost_folder_targets(folder_assignments):
            if assignment == "action:ignore":
                continue
            container_type, profile_id = _resolve_folder_assignment(assignment, preview["profiles"])
            targets.append({
                "relative_path": relative_path, "assignment": assignment,
                "container_type": container_type, "profile_id": profile_id,
                "title": preview["title"] if relative_path == "." else PurePosixPath(relative_path).name,
            })
        valid_indexes = {entry["index"] for entry in preview["entries"]}
        excluded_indexes = set(request.excluded_indexes)
        if not excluded_indexes.issubset(valid_indexes):
            raise ImportPreviewError("An excluded file no longer belongs to this preview")
        valid_filter_types = {entry.get("family") for entry in preview["entries"]}
        requested_types = {str(value).casefold() for value in request.excluded_types}
        if not requested_types.issubset(valid_filter_types):
            raise ImportPreviewError("An excluded file type no longer belongs to this preview")
        valid_extensions = {entry.get("extension", "") for entry in preview["entries"]}
        requested_extensions = {str(value).casefold() for value in request.excluded_extensions}
        if not requested_extensions.issubset(valid_extensions):
            raise ImportPreviewError("An excluded file extension no longer belongs to this preview")
        excluded_indexes.update(
            entry["index"]
            for entry in preview["entries"]
            if entry.get("family") in requested_types or entry.get("extension", "") in requested_extensions
        )
        item_types = {str(index): value for index, value in request.item_types.items()}
        for entry in preview["entries"]:
            default_type = entry["type"]
            selected = item_types.get(str(entry["index"]), default_type)
            if selected not in entry["allowed_types"]:
                raise ImportPreviewError(f"{entry['relative_path']} cannot be assigned type {selected}")
            item_types[str(entry["index"])] = selected
        included_entries = [entry for entry in preview["entries"] if entry["index"] not in excluded_indexes]
        if not included_entries:
            raise ImportPreviewError("Keep at least one file in the import")
        targets = [
            target for target in targets
            if any(_find_target_for_entry(entry["relative_path"], targets) == target for entry in included_entries)
        ]
        conflict_action = request.conflict_action
        if preview["conflicts"] and conflict_action is None:
            if all(entry["index"] in excluded_indexes for entry in preview["entries"] if entry.get("already_in_db")):
                conflict_action = "skip"
            else:
                raise ImportPreviewError("Choose how to handle the conflict shown in the preview")
        covered = {entry["index"] for entry in included_entries if _find_target_for_entry(entry["relative_path"], targets) is not None}
        loose = [entry["index"] for entry in included_entries if entry["index"] not in covered]
        job_id = uuid.uuid4().hex
        task = {
            "job_id": job_id, "status": "queued", "phase": "queued", "current_title": "",
            "total": len(included_entries), "completed": 0, "imported": 0, "skipped": 0,
            "registration_total": len(included_entries), "registration_completed": 0,
            "staging_total": len(included_entries), "staging_completed": 0,
            "staging_bytes_total": sum(int(entry.get("size_bytes") or 0) for entry in included_entries),
            "staging_bytes_completed": 0,
            "processing_total": len(included_entries), "processing_completed": 0,
            "excluded": len(excluded_indexes), "failed": 0, "warnings": [], "error": None, "result_items": [],
            "log_path": str(self._log_path(job_id)), "created_epoch": time.time(), "cancel_requested": False,
            "preview": preview, "targets": targets, "loose_indexes": loose,
            "folder_assignments": folder_assignments, "item_types": item_types,
            "transfer_mode": request.transfer_mode,
            "skip_track_analysis": request.skip_track_analysis,
            "excluded_indexes": sorted(excluded_indexes),
            "conflict_action": conflict_action,
        }
        try:
            self._append_log(task, "queued", target_count=len(targets), loose_file_count=len(loose), excluded_count=len(excluded_indexes))
        except OSError as exc:
            raise ImportPreviewError(f"Could not create the required import log: {exc}") from exc
        with self._lock:
            self._prune()
            self._jobs[job_id] = task
        self._executor.submit(self._run, job_id)
        return self._public_task(task)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._prune()
            task = self._jobs.get(job_id)
            return self._public_task(task) if task else None

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._jobs.get(job_id)
            if not task:
                return None
            if task["status"] in TERMINAL_STATUSES:
                return self._public_task(task)
            task.update(cancel_requested=True, status="cancelling", phase="cancelling")
        self._append_log(task, "cancellation_requested")
        return self._public_task(task)

    def _cancelled(self, task: dict[str, Any]) -> bool:
        with self._lock:
            return bool(task.get("cancel_requested"))

    def _update(self, task: dict[str, Any], **values: Any) -> None:
        with self._lock:
            task.update(values)

    def _verify_preview(self, task: dict[str, Any]) -> bool:
        preview = task["preview"]
        source = Path(preview["source_path"])
        try:
            kind = _source_kind(source)
            entries, _ = _scan_source(source, kind)
            return kind == preview["source_kind"] and _stat_fingerprint(source, kind, entries) == preview["source_fingerprint"]
        except Exception:
            return False

    def _run(self, job_id: str) -> None:
        task = self._jobs[job_id]
        preview = task["preview"]
        db = database.SessionLocal()
        db.expire_on_commit = False
        partial_paths: list[Path] = []
        results: list[models.Item] = []
        registered_entries: list[dict[str, Any]] = []
        registration_committed = False
        try:
            self._update(task, status="running", phase="revalidating")
            self._append_log(task, "started")
            if not self._verify_preview(task):
                self._update(task, status="stale", phase="stale", error="Source changed, moved, or disappeared after preview.")
                self._append_log(task, "preview_invalidated", error=task["error"])
                return
            if preview["conflicts"] and task["conflict_action"] == "skip":
                already_in_db_indexes = {e["index"] for e in preview["entries"] if e.get("already_in_db")}
                active_entries = [e for e in preview["entries"] if e["index"] not in task["excluded_indexes"] and e["index"] not in already_in_db_indexes]
                if not active_entries:
                    self._update(
                        task,
                        status="completed",
                        phase="completed",
                        completed=task["total"],
                        registration_completed=task["registration_total"],
                        staging_completed=task["staging_total"],
                        staging_bytes_completed=task["staging_bytes_total"],
                        processing_completed=task["processing_total"],
                        skipped=task["total"],
                    )
                    self._append_log(task, "completed", reason="source_conflict_skipped")
                    return
                task["skipped"] += (task["total"] - len(active_entries))
            vault = _vault_for_request(db, preview["vault_id"])
            store = vaults.vault_store(vault).resolve()
            transfer_mode = task["transfer_mode"]

            def copied(title: str, copied_bytes: int, file_completed: bool = False) -> None:
                if self._cancelled(task):
                    raise ImportCancelled()
                with self._lock:
                    task["staging_bytes_completed"] += copied_bytes
                    if file_completed:
                        task["staging_completed"] += 1
                    task["completed"] = task["staging_completed"]
                    task["current_title"] = title

            def analyzed(title: str) -> None:
                if self._cancelled(task):
                    raise ImportCancelled()
                with self._lock:
                    task["processing_completed"] += 1
                    task["completed"] = task["processing_completed"]
                    task["current_title"] = title

            with _materialized_root(preview) as root:
                included_entries = [
                    entry for entry in preview["entries"]
                    if entry["index"] not in task["excluded_indexes"]
                ]
                if preview["conflicts"] and task["conflict_action"] == "skip":
                    already_in_db_indexes = {e["index"] for e in preview["entries"] if e.get("already_in_db")}
                    included_entries = [e for e in included_entries if e["index"] not in already_in_db_indexes]

                # Stage 1: create all library rows from preview metadata before
                # reading file contents or changing any source path.
                self._update(task, phase="registering", completed=0, current_title="")
                storage_mode = "external_reference" if transfer_mode == "keep" else "managed"
                initial_availability = "ready" if transfer_mode == "keep" else "pending"
                reserved_directories: set[str] = set()
                for target in task["targets"]:
                    entries = [
                        entry for entry in included_entries
                        if _find_target_for_entry(entry["relative_path"], task["targets"]) == target
                    ]
                    if not entries:
                        continue
                    prefix = PurePosixPath() if target["relative_path"] == "." else PurePosixPath(target["relative_path"])
                    existing_col = None
                    if task.get("conflict_action") != "new_snapshot":
                        if target["relative_path"] == ".":
                            target_src = preview["source_path"]
                        elif preview["source_kind"] == "zip":
                            target_src = f"{preview['source_path']}::{target['relative_path']}"
                        else:
                            target_src = str(Path(preview["source_path"]) / Path(target["relative_path"]))
                        existing_col = crud.get_collection_by_source(db, target_src, vault.id)

                    if existing_col and transfer_mode != "keep":
                        destination = Path(existing_col.absolute_path)
                    elif transfer_mode == "keep":
                        destination = root if target["relative_path"] == "." else root.joinpath(*prefix.parts)
                    else:
                        base_name = _safe_name(target["title"])
                        destination = store / base_name
                        while str(destination).casefold() in reserved_directories or destination.exists():
                            destination = store / f"{base_name}_{uuid.uuid4().hex[:8]}"
                        reserved_directories.add(str(destination).casefold())

                    if existing_col and task.get("conflict_action") != "new_snapshot":
                        existing_contents = json.loads(existing_col.manifest_json or "[]")
                        start_idx = max((c.get("index", -1) for c in existing_contents), default=-1) + 1
                        reserved_rel = {str(c.get("relative_path", "")).casefold() for c in existing_contents if c.get("relative_path")}
                        seeds = []
                        for idx_offset, entry in enumerate(entries):
                            rebased_posix = _dissolved_relative_path(
                                entry["relative_path"],
                                target["relative_path"],
                                task["folder_assignments"],
                                reserved_rel,
                            )
                            seed = _manifest_seed(preview, entry, rebased_posix, start_idx + idx_offset)
                            seed["preview_relative_path"] = entry["relative_path"]
                            seeds.append(seed)
                        snapshot = _container_snapshot(
                            preview,
                            destination,
                            target,
                            seeds,
                            [],
                            analyze=False,
                            storage_mode=storage_mode,
                            availability=initial_availability,
                        )
                        _index_children(db, snapshot, vault.id, existing_col.id, task, target["relative_path"])
                        crud.save_collection_contents(db, existing_col, existing_contents + snapshot["contents"], commit=False, flush=False)
                        tags = _collection_tags(snapshot["contents"])
                        if tags:
                            crud.set_items_tags(db, [(existing_col, tags)])
                        results.append(existing_col)
                        for entry, seed in zip(entries, snapshot["contents"]):
                            registered_entries.append({
                                "item_id": seed["child_id"],
                                "parent_id": existing_col.id,
                                "content_index": seed["index"],
                                "manifest_relative_path": seed["relative_path"],
                                "source": root.joinpath(*PurePosixPath(entry["relative_path"]).parts),
                                "destination": destination.joinpath(*PurePosixPath(seed["relative_path"]).parts),
                                "entry": entry,
                            })
                    else:
                        reserved_rel: set[str] = set()
                        seeds = []
                        for index, entry in enumerate(entries):
                            rebased_posix = _dissolved_relative_path(
                                entry["relative_path"],
                                target["relative_path"],
                                task["folder_assignments"],
                                reserved_rel,
                            )
                            seed = _manifest_seed(preview, entry, rebased_posix, index)
                            seed["preview_relative_path"] = entry["relative_path"]
                            seeds.append(seed)
                        snapshot = _container_snapshot(
                            preview,
                            destination,
                            target,
                            seeds,
                            [],
                            analyze=False,
                            storage_mode=storage_mode,
                            availability=initial_availability,
                        )
                        container = _create_container(db, snapshot, vault, task, target)
                        results.append(container)
                        for entry, seed in zip(entries, snapshot["contents"]):
                            registered_entries.append({
                                "item_id": seed["child_id"],
                                "parent_id": container.id,
                                "content_index": seed["index"],
                                "manifest_relative_path": seed["relative_path"],
                                "source": root.joinpath(*PurePosixPath(entry["relative_path"]).parts),
                                "destination": destination.joinpath(*PurePosixPath(seed["relative_path"]).parts),
                                "entry": entry,
                            })

                loose = [entry for entry in included_entries if entry["index"] in task["loose_indexes"]]
                if loose:
                    files_root = store
                    reserved: set[str] = set()
                    for index, entry in enumerate(loose):
                        source = root.joinpath(*PurePosixPath(entry["relative_path"]).parts)
                        target_path = source if transfer_mode == "keep" else _unique_file_destination(files_root, entry["filename"], reserved)
                        seed = _manifest_seed(preview, entry, entry["relative_path"], index)
                        forced_type = task["item_types"][str(entry["index"])]
                        item = _item_schema_for_manifest(
                            seed,
                            target_path,
                            vault.id,
                            None,
                            forced_type,
                            storage_mode=storage_mode,
                            availability=initial_availability,
                        )
                        attributes = dict(item.attributes or {})
                        attributes["import"] = {
                            "job_id": job_id,
                            "mode": transfer_mode,
                            "source_path": seed["source_path"],
                            "state": "ready" if initial_availability == "ready" else "registered",
                            "registered_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                        }
                        item.attributes = attributes
                        created = crud.create_item(db, item, commit=False)
                        results.append(created)
                        registered_entries.append({
                            "item_id": created.id,
                            "parent_id": None,
                            "content_index": None,
                            "manifest_relative_path": None,
                            "source": source,
                            "destination": target_path,
                            "entry": entry,
                        })

                db.commit()
                registration_committed = True
                self._update(
                    task,
                    registration_completed=task["registration_total"],
                    completed=task["registration_total"],
                    result_items=[_item_payload(item) for item in results],
                )
                self._append_log(task, "registered", imported=len(results), mode=transfer_mode)

                # Stage 2: publish each file independently. Copy hashes bytes in
                # flight; move uses a same-volume atomic rename when possible.
                self._update(task, phase="transferring", completed=0, current_title="")
                if transfer_mode == "keep":
                    self._update(
                        task,
                        staging_completed=task["staging_total"],
                        staging_bytes_completed=task["staging_bytes_total"],
                    )
                else:
                    for record in registered_entries:
                        if self._cancelled(task):
                            raise ImportCancelled()
                        source = Path(record["source"])
                        destination = Path(record["destination"])
                        if not source.is_file():
                            raise FileNotFoundError(f"Source file disappeared: {source}")
                        source_stat = source.stat()
                        expected_modified_ns = int(record["entry"].get("modified_ns") or 0)
                        if (
                            source_stat.st_size != int(record["entry"].get("size_bytes") or 0)
                            or (expected_modified_ns and source_stat.st_mtime_ns != expected_modified_ns)
                        ):
                            raise ImportPreviewError(f"Source file changed before transfer: {source}")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        item = crud.get_item(db, record["item_id"])
                        item.availability = "transferring"
                        item.storage_mode = "managed"
                        atomic_move = False
                        partial = destination.with_name(f".{destination.name}.gaia-part-{job_id}")
                        try:
                            if destination.exists():
                                raise FileExistsError(f"Managed destination appeared after registration: {destination}")
                            same_volume = source.stat().st_dev == destination.parent.stat().st_dev
                            member_move = transfer_mode == "move" and preview["source_kind"] != "zip"
                            if member_move and same_volume:
                                os.replace(source, destination)
                                atomic_move = True
                                file_hash = None
                                copied(record["entry"]["filename"], int(record["entry"].get("size_bytes") or 0))
                            else:
                                partial_paths.append(partial)
                                file_hash = _copy_file_to_staging(
                                    source,
                                    partial,
                                    lambda count, title=record["entry"]["filename"]: copied(title, count),
                                )
                                after_copy_stat = source.stat()
                                if (
                                    partial.stat().st_size != source_stat.st_size
                                    or after_copy_stat.st_size != source_stat.st_size
                                    or after_copy_stat.st_mtime_ns != source_stat.st_mtime_ns
                                ):
                                    raise OSError(f"Transferred size does not match source: {source}")
                                os.replace(partial, destination)
                                partial_paths.remove(partial)
                            item = crud.get_item(db, record["item_id"])
                            item.absolute_path = str(destination.resolve())
                            item.storage_mode = "managed"
                            item.availability = "ready"
                            if file_hash:
                                item.file_hash = file_hash
                            attributes = dict(item.attributes or {})
                            import_attributes = dict(attributes.get("import") or {})
                            import_attributes.update(
                                state="ready",
                                ready_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                            )
                            attributes["import"] = import_attributes
                            item.attributes = attributes
                            db.commit()
                            if member_move and not atomic_move:
                                try:
                                    source.unlink()
                                except OSError as exc:
                                    with self._lock:
                                        task["warnings"].append(
                                            f"Vault copy is ready but the original could not be removed: {source}: {exc}"
                                        )
                            copied(record["entry"]["filename"], 0, True)
                        except Exception:
                            db.rollback()
                            if atomic_move and destination.exists() and not source.exists():
                                source.parent.mkdir(parents=True, exist_ok=True)
                                os.replace(destination, source)
                            raise

                    for result in results:
                        if isinstance(result, models.FolderItem):
                            refreshed = crud.get_item(db, result.id)
                            refreshed.availability = "ready"
                            for sub in crud._collect_subtree_children(refreshed):
                                if isinstance(sub, models.FolderItem):
                                    sub.availability = "ready"
                                    sub.content_count = len([
                                        c for c in crud._collect_subtree_children(sub)
                                        if getattr(c, "type", None) not in {"folder", "collection"}
                                    ])
                    db.commit()
                    if transfer_mode == "move" and preview["source_kind"] == "zip":
                        Path(preview["source_path"]).unlink()

                # Stage 2 complete: all files are verified and ready in the vault.
                self._update(
                    task,
                    staging_completed=task["staging_total"],
                    staging_bytes_completed=task["staging_bytes_total"],
                    files_ready=True,
                )

                # Stage 3: analyze one ready file at a time. A failed analysis
                # never invalidates a successfully published or referenced file.
                self._update(task, phase="analyzing", completed=0, current_title="")
                from .routers.items import _analysis_update_request, _apply_item_update

                collection_updates: dict[int, list[dict[str, Any]]] = {}

                for record in registered_entries:
                    if self._cancelled(task):
                        raise ImportCancelled()
                    item = crud.get_item(db, record["item_id"])
                    path = Path(item.absolute_path)
                    try:
                        if not path.is_file():
                            item.availability = "missing"
                            db.commit()
                            raise FileNotFoundError(f"File is unavailable: {path}")
                        skip_analysis = task.get("skip_track_analysis", False) and item.type == "track"
                        if skip_analysis:
                            # The import preview has already inspected the path
                            # and established the selected type. Do not open or
                            # hash the media when the user explicitly opted out
                            # of track analysis.
                            analyzed_entry = _manifest_seed(preview, record["entry"], path.name, 0)
                            analyzed_entry.update(
                                title=Path(path.name).stem,
                                type="track",
                                streamable=True,
                            )
                        else:
                            if not item.file_hash:
                                item.file_hash = integrity.calculate_file_hash(str(path))
                            analysis_seed = _manifest_seed(preview, record["entry"], path.name, 0)
                            analyzed_entry = collection_importer.analyze_manifest_entry(path.parent, analysis_seed)
                            # The type selected in the inspect table is authoritative.
                            analyzed_entry["type"] = item.type
                            if item.type == "track":
                                type_analyzers.attach_track_loudness(
                                    analyzed_entry,
                                    path,
                                    db_item=item,
                                    force=False,
                                    file_hash=item.file_hash,
                                )
                        item.availability = "ready"
                        attributes = dict(item.attributes or {})
                        import_attributes = dict(attributes.get("import") or {})
                        import_attributes.update(
                            state="analysis_skipped" if skip_analysis else "complete",
                        )
                        if not skip_analysis:
                            import_attributes["analyzed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                        attributes["import"] = import_attributes
                        item.attributes = attributes
                        if skip_analysis:
                            updated = item
                        else:
                            # Import-time analysis historically stored only the
                            # compact loop/BPM/key summary on the child. Keep the
                            # richer duration in the manifest while retaining that
                            # stable item-attribute shape for existing libraries.
                            item_analysis = dict(analyzed_entry)
                            item_analysis.pop("duration_seconds", None)
                            updated = _apply_item_update(item, _analysis_update_request(item, item_analysis), db)

                        if record["parent_id"] is not None:
                            parent_id = record["parent_id"]
                            if parent_id not in collection_updates:
                                collection_updates[parent_id] = []
                            collection_updates[parent_id].append({
                                **analyzed_entry,
                                "index": record["content_index"],
                                "relative_path": record["manifest_relative_path"],
                                "child_id": record["item_id"],
                                "storage_mode": updated.storage_mode,
                                "availability": updated.availability,
                            })
                    except Exception as exc:
                        db.rollback()
                        item = crud.get_item(db, record["item_id"])
                        if item and item.availability != "missing":
                            item.availability = "ready"
                            attributes = dict(item.attributes or {})
                            import_attributes = dict(attributes.get("import") or {})
                            import_attributes["state"] = "analysis_failed"
                            attributes["import"] = import_attributes
                            item.attributes = attributes
                            db.commit()
                        with self._lock:
                            task["warnings"].append(
                                f"Automatic analysis failed for {record['entry']['filename']}: {exc}. The file is ready and can be analyzed later."
                            )
                    analyzed(record["entry"]["filename"])

                # Batch persist parent collection manifests once instead of after every child file
                for parent_id, replacements in collection_updates.items():
                    try:
                        parent = crud.get_item(db, parent_id)
                        if parent and parent.contents:
                            replacement_by_id = {c["child_id"]: c for c in replacements}
                            new_contents = [
                                {**content, **replacement_by_id[content["child_id"]]}
                                if content.get("child_id") in replacement_by_id
                                else content
                                for content in parent.contents
                            ]
                            crud.save_collection_contents(db, parent, new_contents)
                            db.commit()
                    except Exception as exc:
                        with self._lock:
                            task["warnings"].append(
                                f"Failed to batch update manifest for collection {parent_id}: {exc}"
                            )

                # Multitrack metadata describes the container as a whole and
                # must be computed after every stem is available.  Keep this
                # separate from per-file analysis so a failed stem analysis
                # cannot prevent the container from being imported.
                for result in results:
                    if not isinstance(result, models.MultitrackItem):
                        continue
                    try:
                        multitrack = multitrack_analyzer.analyze_multitrack_folder(
                            result.absolute_path,
                            recursive=False,
                        )
                        stems = multitrack.get("stems", []) or []
                        for stem in stems:
                            stem["absolute_path"] = str(
                                Path(result.absolute_path) / Path(stem.get("relative_path", ""))
                            )
                        result.stems = stems
                        # Multitrack stems are persisted as JSON (the public
                        # ``stems`` attribute is hydrated by CRUD on read).
                        result.stems_json = json.dumps(stems)
                        result.key = multitrack.get("key")
                        result.bpm = multitrack.get("bpm")
                        result.is_valid_length = bool(multitrack.get("is_valid_length", False))
                        result.length_variance = float(multitrack.get("length_variance") or 0.0)
                        if stems and not result.is_valid_length:
                            result.warnings = list(result.warnings or []) + [
                                f"Stem lengths differ by {result.length_variance:.4f} seconds."
                            ]
                            result.warnings_json = json.dumps(result.warnings)
                        db.commit()
                    except Exception as exc:
                        with self._lock:
                            task["warnings"].append(
                                f"Automatic multitrack analysis failed for {result.title}: {exc}. "
                                "The files were imported and can be analyzed later."
                            )

            if self._cancelled(task):
                raise ImportCancelled()
            self._update(task, phase="finalizing", current_title="")
            for item in results:
                vaults.log_import(
                    db,
                    vault.id,
                    preview["source_path"],
                    "imported",
                    f"background_import_{task['transfer_mode']}",
                    item.id,
                    detail=job_id,
                    commit=False,
                    flush=False,
                )
            db.commit()
            from . import portable_vaults
            portable_vaults.sync_after_mutation(db, vault.id)
            self._update(
                task,
                status="completed",
                phase="completed",
                completed=task["total"],
                registration_completed=task["registration_total"],
                staging_completed=task["staging_total"],
                staging_bytes_completed=task["staging_bytes_total"],
                processing_completed=task["processing_total"],
                imported=len(results),
                result_items=[_item_payload(crud.get_item(db, item.id)) for item in results],
            )
            self._append_log(task, "completed", imported=len(results), skipped=task["skipped"])
        except ImportCancelled:
            db.rollback()
            _remove_abandoned_rows(db, job_id)
            self._update(task, status="cancelled", phase="cancelled", current_title="")
            self._append_log(task, "cancelled")
        except Exception as exc:
            db.rollback()
            if not registration_committed:
                for result in reversed(results):
                    try:
                        crud.cleanup_item_dependents(db, [result.id], clear_references=True)
                        db.delete(result)
                    except Exception:
                        pass
            self._update(task, status="failed", phase="failed", error=str(exc), failed=1, current_title="")
            self._append_log(task, "failed", error=str(exc))
        finally:
            for partial in partial_paths:
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
            db.close()


def cleanup_stale_staging() -> None:
    root = paths.vaults_directory()
    if not root.is_dir():
        return
    for candidate in root.rglob(".gaia-import-*.staging"):
        if candidate.is_dir():
            paths.safe_rmtree(candidate)
    # A process interruption can leave an unpublished transfer beside its
    # destination. These names are generated exclusively by the importer and
    # are safe to remove on the next startup.
    for candidate in root.rglob(".*.gaia-part-*"):
        if candidate.is_dir():
            paths.safe_rmtree(candidate)
        else:
            paths.safe_unlink(candidate)
    drops_root = paths.gaia_home() / "staging" / "drops"
    if drops_root.is_dir():
        for candidate in drops_root.iterdir():
            if candidate.is_dir():
                paths.safe_rmtree(candidate)
            else:
                paths.safe_unlink(candidate)



def _remove_abandoned_rows(db: Session, job_id: str | None = None) -> int:
    candidates = (
        db.query(models.Item)
        .filter(models.Item.availability.in_(("pending", "transferring")))
        .all()
    )
    candidates.sort(key=lambda item: (item.parent_id is None, -len(Path(item.absolute_path).parts)))
    removed = 0
    for item in candidates:
        import_state = (item.attributes or {}).get("import") or {}
        if not import_state.get("job_id") or (job_id and import_state.get("job_id") != job_id):
            continue
        if Path(item.absolute_path).exists():
            continue
        crud.cleanup_item_dependents(db, [item.id], clear_references=True)
        db.delete(item)
        removed += 1
    if removed:
        db.commit()
    return removed


def cleanup_abandoned_import_rows() -> int:
    """Remove database-only placeholders left by an interrupted transfer.

    Registration is intentionally committed before file transfer. If the
    process is stopped afterwards, those rows are safe to discard only when
    their importer-owned destination is still absent. Ready rows and rows
    without an import job marker are never touched.
    """
    db = database.SessionLocal()
    removed = 0
    try:
        removed = _remove_abandoned_rows(db)
        return removed
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


import_job_manager = ImportJobManager()
