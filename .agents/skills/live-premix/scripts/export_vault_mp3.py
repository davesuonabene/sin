#!/usr/bin/env python3
"""Vault-wide chronological offline MP3 128 kbps exporter using libsin_dsp + ffmpeg."""

from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
from datetime import datetime, timezone
import json
import math
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import time
from typing import Any

import numpy as np
from sqlalchemy.exc import OperationalError

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[3]
for _p in (str(_THIS_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from apply_keys_trim import list_vault_projects_chronological, select_target_projects
from core.audio_engine import SinAudioEngine
from core.plan_packer import pack_canonical_graph
from gaia import crud, database, mirrors, models, portable_vaults, reconciler, schemas, vaults
from gaia.editor import session_service


def _lin_to_db(val: float) -> float:
    return -120.0 if val <= 1e-6 else round(float(20.0 * math.log10(val)), 2)


def _session_slug(title: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9\-]+", "_", title.strip()).strip("_")
    return slug or "session"


def _cut_number(snap_id: str, fallback_idx: int) -> int:
    match = re.search(r"(\d+)$", str(snap_id or ""))
    return int(match.group(1)) if match else int(fallback_idx)


def build_vault_track_plan(db: Any, vault_id: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute sequential vault-wide track indices across all chronologically ordered projects."""
    ordered_projects = list_vault_projects_chronological(db, vault_id)
    raw_entries: list[dict[str, Any]] = []

    for proj_info in ordered_projects:
        pid = proj_info["project_id"]
        sdata = (session_service.open_session(db, pid) or {}).get("session_data") or {}
        snaps = sdata.get("snapshots") or []
        for snap_pos, snap in enumerate(snaps, 1):
            raw_entries.append({
                "project_index": proj_info["project_index"],
                "project_id": pid,
                "project_title": proj_info["title"],
                "session_folder": proj_info["parent_title"],
                "project_path": proj_info["absolute_path"],
                "date_str": proj_info["date_str"],
                "time_str": proj_info["time_str"],
                "snapshot_id": str(snap.get("id") or f"song-{snap_pos:02d}"),
                "snapshot_label": str(snap.get("label") or snap.get("id") or f"Cut {snap_pos}"),
                "cut_number": _cut_number(str(snap.get("id") or ""), snap_pos),
            })

    total_tracks = len(raw_entries)
    pad = max(3, len(str(total_tracks)))
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_entries, 1):
        slug = _session_slug(entry["project_title"])
        fname = f"{idx:0{pad}d}_{slug}_cut{entry['cut_number']:02d}.mp3"
        if fname in seen_names:
            raise RuntimeError(f"Duplicate export filename generated: {fname}")
        seen_names.add(fname)
        entry["track_index"] = idx
        entry["total_tracks"] = total_tracks
        entry["filename"] = fname

    return ordered_projects, raw_entries


def export_snapshot_to_mp3(
    ffmpeg_bin: str,
    graph: dict[str, Any],
    snapshot: dict[str, Any],
    project_root: pathlib.Path,
    out_path: pathlib.Path,
    track_meta: dict[str, Any],
    *,
    sample_rate: int = 48000,
    bitrate: str = "128k",
    block_size: int = 4096,
) -> dict[str, Any]:
    """Stream native libsin_dsp offline render directly into ffmpeg libmp3lame."""
    t0 = time.perf_counter()
    plan = pack_canonical_graph(
        graph,
        snapshot=snapshot,
        project_root=project_root,
        sample_rate=sample_rate,
    )
    if not plan.sources or not plan.clips:
        raise RuntimeError(f"Render plan has no sources/clips for {track_meta['filename']}")

    tmp_path = out_path.with_suffix(".mp3.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    with SinAudioEngine(sample_rate=sample_rate, max_block_size=block_size, offline_mode=True) as eng:
        if not eng.load_plan(plan):
            raise RuntimeError(f"SinAudioEngine.load_plan failed for {track_meta['filename']}")
        tel = eng.read_telemetry(include_scope=False)
        dur_sec = float(tel.get("duration_sec") or 0.0)
        if plan.explicit_duration_sec > 0.0:
            dur_sec = float(plan.explicit_duration_sec)
        total_frames = max(0, int(round(dur_sec * sample_rate)))
        if total_frames <= 0:
            raise RuntimeError(f"Zero rendered frames for {track_meta['filename']}")
        eng.reset()

        t_idx = int(track_meta["track_index"])
        t_tot = int(track_meta["total_tracks"])
        pad = max(3, len(str(t_tot)))
        id3_title = f"{t_idx:0{pad}d} {track_meta['project_title']} - {track_meta['snapshot_label']}"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-i",
            "pipe:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            str(bitrate),
            "-metadata",
            f"title={id3_title}",
            "-metadata",
            f"album={track_meta['session_folder'] or track_meta['project_title']}",
            "-metadata",
            f"track={t_idx}/{t_tot}",
        ]
        if track_meta.get("date_str"):
            cmd.extend(["-metadata", f"date={track_meta['date_str']}"])
        cmd.extend([
            "-metadata",
            f"comment=GAIA project={track_meta['project_id']} snapshot={track_meta['snapshot_id']}",
            "-f",
            "mp3",
            str(tmp_path),
        ])

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None

        out_l = np.zeros(block_size, dtype=np.float32)
        out_r = np.zeros(block_size, dtype=np.float32)
        interleaved = np.empty(block_size * 2, dtype=np.float32)
        c_f_p = ctypes.POINTER(ctypes.c_float)

        off = 0
        sum_sq = 0.0
        peak_lin = 0.0
        broken_pipe = False
        try:
            while off < total_frames:
                n = min(block_size, total_frames - off)
                eng._lib.sin_engine_process(
                    eng._handle,
                    out_l.ctypes.data_as(c_f_p),
                    out_r.ctypes.data_as(c_f_p),
                    n,
                )
                seg_l = out_l[:n]
                seg_r = out_r[:n]
                if not (np.isfinite(seg_l).all() and np.isfinite(seg_r).all()):
                    raise RuntimeError(f"Non-finite audio sample at frame {off} in {track_meta['filename']}")

                sum_sq += float(np.dot(seg_l.astype(np.float64), seg_l.astype(np.float64)))
                sum_sq += float(np.dot(seg_r.astype(np.float64), seg_r.astype(np.float64)))
                blk_pk = max(float(np.max(np.abs(seg_l))), float(np.max(np.abs(seg_r))))
                if blk_pk > peak_lin:
                    peak_lin = blk_pk

                interleaved[0 : 2 * n : 2] = seg_l
                interleaved[1 : 2 * n : 2] = seg_r
                try:
                    proc.stdin.write(memoryview(interleaved[: 2 * n]).tobytes())
                except BrokenPipeError:
                    broken_pipe = True
                    break
                off += n
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            rc = proc.wait()

        if broken_pipe or rc != 0:
            if tmp_path.exists():
                tmp_path.unlink()
            err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg failed (rc={rc}) for {track_meta['filename']}: {err_msg}")

    if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        raise RuntimeError(f"Empty MP3 output generated for {track_meta['filename']}")

    os.replace(str(tmp_path), str(out_path))
    rms_lin = math.sqrt(sum_sq / max(1, 2 * total_frames))
    return {
        **track_meta,
        "duration_sec": round(float(total_frames) / float(sample_rate), 3),
        "rms_db": _lin_to_db(rms_lin),
        "peak_db": _lin_to_db(peak_lin),
        "size_bytes": int(out_path.stat().st_size),
        "bitrate": str(bitrate),
        "sample_rate": int(sample_rate),
        "render_elapsed_s": round(time.perf_counter() - t0, 2),
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _load_manifest_by_idx(out_dir: pathlib.Path) -> dict[int, dict[str, Any]]:
    manifest_path = out_dir / "manifest.json"
    existing_by_idx: dict[int, dict[str, Any]] = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in old.get("tracks") or []:
                if isinstance(item, dict) and item.get("track_index") is not None:
                    existing_by_idx[int(item["track_index"])] = item
        except Exception:
            pass
    return existing_by_idx


def _save_manifest(out_dir: pathlib.Path, vault_id: int, total_projects: int, total_tracks: int, records: list[dict[str, Any]]) -> pathlib.Path:
    manifest_path = out_dir / "manifest.json"
    existing_by_idx = _load_manifest_by_idx(out_dir)

    for rec in records:
        existing_by_idx[int(rec["track_index"])] = rec

    merged_tracks = [existing_by_idx[k] for k in sorted(existing_by_idx)]
    payload = {
        "vault_id": int(vault_id),
        "total_projects": int(total_projects),
        "total_tracks_in_vault": int(total_tracks),
        "exported_count": len(merged_tracks),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tracks": merged_tracks,
    }
    tmp_manifest = out_dir / "manifest.json.tmp"
    tmp_manifest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(str(tmp_manifest), str(manifest_path))
    return manifest_path


def _sync_exports_to_gaia(
    db: Any,
    vault_id: int,
    out_dir: pathlib.Path,
    records: list[dict[str, Any]],
    *,
    max_attempts: int = 6,
) -> dict[str, int]:
    """Register exported MP3s + container folders in gaia.db and sync portable `.gaia/vault.json`."""
    vault = vaults.get_vault(db, vault_id)
    if not vault:
        raise ValueError(f"Vault {vault_id} not found")
    store = vaults.vault_store(vault).resolve()
    resolved_out = out_dir.resolve()
    if not reconciler._is_relative_to(resolved_out, store):
        return {"skipped_outside_vault": len(records), "registered": 0, "updated": 0}

    for attempt in range(max_attempts):
        registered = 0
        updated = 0
        try:
            for rec in records:
                mp3_path = (resolved_out / rec["filename"]).resolve()
                if not mp3_path.is_file() or mp3_path.stat().st_size == 0:
                    continue
                parent_item, _owning = reconciler._resolve_container_and_project(
                    db,
                    vault_id,
                    mp3_path,
                    store,
                    create_missing_folders=True,
                )
                parent_id = parent_item.id if parent_item else None
                attrs: dict[str, Any] = {
                    "title": mp3_path.stem,
                    "channels": 2,
                    "bitrate": str(rec.get("bitrate") or "128k"),
                    "sample_rate": int(rec.get("sample_rate") or 48000),
                    "source_project_id": int(rec["project_id"]),
                    "source_snapshot_id": str(rec["snapshot_id"]),
                    "track_index": int(rec["track_index"]),
                }
                if rec.get("duration_sec") is not None:
                    attrs["duration"] = float(rec["duration_sec"])

                size_bytes = int(mp3_path.stat().st_size)
                existing = (
                    db.query(models.Item)
                    .filter(
                        models.Item.vault_id == vault_id,
                        models.Item.absolute_path == str(mp3_path),
                    )
                    .first()
                )
                if existing is None:
                    crud.create_item(
                        db,
                        schemas.ItemCreate(
                            absolute_path=str(mp3_path),
                            vault_id=vault_id,
                            parent_id=parent_id,
                            type="track",
                            size_bytes=size_bytes,
                            storage_mode="managed",
                            availability="ready",
                            mime_type="audio/mpeg",
                            attributes=attrs,
                        ),
                        commit=False,
                    )
                    registered += 1
                else:
                    existing.size_bytes = size_bytes
                    existing.availability = "ready"
                    existing.parent_id = parent_id
                    merged = dict(existing.attributes or {})
                    merged.update(attrs)
                    existing.attributes = merged
                    updated += 1

            mirrors._refresh_folder_counts(db, vault_id)
            db.commit()
            portable_vaults.sync_after_mutation(db, vault_id)
            return {"registered": registered, "updated": updated}
        except OperationalError as exc:
            msg = str(exc).lower()
            db.rollback()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < max_attempts:
                time.sleep(random.uniform(0.4, 1.8))
                continue
            raise
    raise RuntimeError(f"SQLite GAIA sync exhausted {max_attempts} retries for vault {vault_id}")


def _export_track_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable worker that renders one snapshot to MP3."""
    return export_snapshot_to_mp3(
        str(task["ffmpeg_bin"]),
        task["graph"],
        task["snapshot"],
        pathlib.Path(task["project_root"]),
        pathlib.Path(task["out_path"]),
        task["track_meta"],
        sample_rate=int(task["sample_rate"]),
        bitrate=str(task["bitrate"]),
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export chronologically indexed vault tracks to MP3 128 kbps in one folder."
    )
    parser.add_argument("--vault-id", type=int, default=12, help="GAIA vault ID (default: 12)")
    parser.add_argument(
        "--out-dir",
        type=pathlib.Path,
        default=pathlib.Path(r"H:\live-recordings\Exports"),
        help="Destination folder for all exported MP3 tracks",
    )
    parser.add_argument("--start-project", type=int, default=1, help="1-based chronological project start index")
    parser.add_argument("--max-projects", type=int, default=0, help="Max projects to export (0 = all remaining)")
    parser.add_argument("--bitrate", type=str, default="128k", help="MP3 CBR bitrate (default: 128k)")
    parser.add_argument("--sample-rate", type=int, default=48000, help="Render sample rate (default: 48000)")
    parser.add_argument("--skip-existing", action="store_true", help="Skip already exported non-empty MP3 files")
    parser.add_argument("--workers", type=int, default=4, help="Parallel export worker processes (default: 4)")
    parser.add_argument("--sync-every", type=int, default=50, help="Sync GAIA DB + portable manifest every N tracks")
    parser.add_argument(
        "--tracks-json",
        type=pathlib.Path,
        default=None,
        help="Optional JSON (e.g. snare_bottom_report.json) restricting export to listed (project_id, snapshot_id) tracks",
    )
    args = parser.parse_args()

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise FileNotFoundError("ffmpeg executable not found on PATH")

    workers = max(1, int(args.workers))
    sync_every = max(1, int(args.sync_every))
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with database.SessionLocal() as db:
        ordered_projects, all_tracks = build_vault_track_plan(db, args.vault_id)
        selected_projects = select_target_projects(
            ordered_projects,
            start_project=args.start_project,
            max_projects=args.max_projects,
            project_ids=None,
        )
        selected_pids = {p["project_id"] for p in selected_projects}
        allowed_keys: set[tuple[int, str]] | None = None
        if args.tracks_json is not None:
            tj = json.loads(args.tracks_json.read_text(encoding="utf-8"))
            raw_list = tj.get("ranked_all") or tj.get("tracks") or (tj if isinstance(tj, list) else [])
            allowed_keys = {(int(item["project_id"]), str(item["snapshot_id"])) for item in raw_list}
            selected_pids = selected_pids & {pid for pid, _sid in allowed_keys}
            selected_projects = [p for p in selected_projects if p["project_id"] in selected_pids]

        tracks_by_pid: dict[int, list[dict[str, Any]]] = {}
        for tr in all_tracks:
            if tr["project_id"] in selected_pids:
                if allowed_keys is not None and (int(tr["project_id"]), str(tr["snapshot_id"])) not in allowed_keys:
                    continue
                tracks_by_pid.setdefault(tr["project_id"], []).append(tr)

        existing_manifest = _load_manifest_by_idx(out_dir)
        tasks: list[dict[str, Any]] = []
        skipped_records: list[dict[str, Any]] = []

        for pinfo in selected_projects:
            pid = pinfo["project_id"]
            sdata = (session_service.open_session(db, pid) or {}).get("session_data") or {}
            graph = sdata.get("graph")
            snaps_by_id = {str(s.get("id")): s for s in (sdata.get("snapshots") or [])}
            pdir = pathlib.Path(pinfo["absolute_path"])
            for tmeta in tracks_by_pid.get(pid, []):
                snap = snaps_by_id.get(tmeta["snapshot_id"])
                if not isinstance(graph, dict) or snap is None:
                    raise RuntimeError(f"Missing graph/snapshot for P{pid} {tmeta['snapshot_id']}")
                out_path = out_dir / tmeta["filename"]
                if args.skip_existing and out_path.is_file() and out_path.stat().st_size > 0:
                    print(f"[SKIP-EXISTING] {tmeta['filename']}", flush=True)
                    existing_rec = existing_manifest.get(int(tmeta["track_index"]))
                    skipped_records.append(existing_rec if existing_rec else tmeta)
                    continue
                tasks.append({
                    "ffmpeg_bin": ffmpeg_bin,
                    "graph": graph,
                    "snapshot": snap,
                    "project_root": str(pdir),
                    "out_path": str(out_path),
                    "track_meta": tmeta,
                    "sample_rate": args.sample_rate,
                    "bitrate": args.bitrate,
                })

        total_tasks = len(tasks)
        print(
            f"Vault {args.vault_id}: {total_tasks} tracks to export ({len(skipped_records)} skipped existing) "
            f"across {len(selected_projects)} projects -> {out_dir} (@ {args.bitrate}, workers={workers})",
            flush=True,
        )

        pending_manifest_recs: list[dict[str, Any]] = []
        pending_sync_recs: list[dict[str, Any]] = list(skipped_records)
        errors: list[tuple[str, str]] = []
        done_count = 0

        def _handle_completed(fname: str, rec: dict[str, Any] | None, exc: BaseException | None) -> None:
            nonlocal done_count, pending_manifest_recs, pending_sync_recs
            done_count += 1
            if exc is not None or rec is None:
                err_txt = str(exc) if exc is not None else "unknown error"
                errors.append((fname, err_txt))
                print(f"[{done_count}/{total_tasks}] [ERROR] {fname}: {err_txt}", flush=True)
                return
            pending_manifest_recs.append(rec)
            pending_sync_recs.append(rec)
            print(
                f"[{done_count}/{total_tasks}] [EXPORTED] {rec['filename']} | dur={rec['duration_sec']:.2f}s | "
                f"rms={rec['rms_db']:+.2f}dB pk={rec['peak_db']:+.2f}dB | "
                f"size={rec['size_bytes'] / (1024 * 1024):.2f}MB | {rec['render_elapsed_s']:.2f}s",
                flush=True,
            )
            if len(pending_manifest_recs) >= 20:
                _save_manifest(out_dir, args.vault_id, len(ordered_projects), len(all_tracks), pending_manifest_recs)
                pending_manifest_recs = []
            if len(pending_sync_recs) >= sync_every:
                _sync_exports_to_gaia(db, args.vault_id, out_dir, pending_sync_recs)
                print(f"[GAIA-SYNC] Periodic sync completed ({done_count}/{total_tasks} tracks processed).", flush=True)
                pending_sync_recs = []

        if workers <= 1:
            for task in tasks:
                fname = task["track_meta"]["filename"]
                try:
                    _handle_completed(fname, _export_track_worker(task), None)
                except Exception as exc:
                    _handle_completed(fname, None, exc)
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(_export_track_worker, task): task["track_meta"]["filename"]
                    for task in tasks
                }
                for fut in concurrent.futures.as_completed(future_map):
                    fname = future_map[fut]
                    try:
                        _handle_completed(fname, fut.result(), None)
                    except Exception as exc:
                        _handle_completed(fname, None, exc)

        manifest_path = _save_manifest(
            out_dir,
            args.vault_id,
            len(ordered_projects),
            len(all_tracks),
            pending_manifest_recs,
        )
        print(f"[MANIFEST] Saved -> {manifest_path}", flush=True)
        if pending_sync_recs:
            sync_stats = _sync_exports_to_gaia(db, args.vault_id, out_dir, pending_sync_recs)
            if sync_stats.get("skipped_outside_vault"):
                print("[GAIA-SYNC] Export directory is outside vault store; skipped GAIA registration.", flush=True)
            else:
                print(
                    f"[GAIA-SYNC] registered={sync_stats['registered']} updated={sync_stats['updated']} portable_manifest=synced",
                    flush=True,
                )

        if errors:
            print(f"[FAILED] {len(errors)} track(s) failed:", flush=True)
            for fname, msg in errors:
                print(f"  - {fname}: {msg}", flush=True)
            sys.exit(1)


if __name__ == "__main__":
    main()
