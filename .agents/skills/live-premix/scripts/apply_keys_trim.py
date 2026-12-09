#!/usr/bin/env python3
"""Deterministic chronological Keys post-gain trim for GAIA SIN vaults."""

from __future__ import annotations

import argparse
import copy
import pathlib
import random
import re
import sys
import time
from typing import Any

from sqlalchemy.exc import OperationalError

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[3]
for _p in (str(_THIS_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ermes.py import compiler
from ermes.py.snapshot import validate_snapshot
from gaia import database, models, portable_vaults, project_service
from gaia.editor import checkpoints, session_service
from promote_reference_mix import _set_gain_module, db_to_lin, infer_role_key


def list_vault_projects_chronological(db: Any, vault_id: int) -> list[dict[str, Any]]:
    """Return all projects in `vault_id` ordered deterministically oldest-first."""
    folders = {
        f.id: f
        for f in db.query(models.FolderItem).filter(models.FolderItem.vault_id == vault_id).all()
    }
    projects = db.query(models.ProjectItem).filter(models.ProjectItem.vault_id == vault_id).all()
    rows: list[tuple[tuple[str, str], str, int, dict[str, Any]]] = []
    for proj in projects:
        parent = folders.get(proj.parent_id)
        parent_title = str(getattr(parent, "title", "") or "")
        proj_title = str(proj.title or f"project-{proj.id}")
        match = re.search(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}-\d{2}))?", proj_title)
        if not match:
            match = re.search(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}-\d{2}))?", parent_title)
        date_str = match.group(1) if match else "9999-99-99"
        time_str = (match.group(2) or "00-00") if match else "99-99"
        date_key = (date_str, time_str)
        info = {
            "project_id": int(proj.id),
            "title": proj_title,
            "parent_title": parent_title,
            "absolute_path": str(proj.absolute_path),
            "date_str": date_str if date_str != "9999-99-99" else "",
            "time_str": time_str if time_str != "99-99" else "",
            "date_key": date_key,
        }
        rows.append((date_key, proj_title, int(proj.id), info))

    rows.sort(key=lambda item: (item[0], item[1], item[2]))
    ordered: list[dict[str, Any]] = []
    for idx, (_dk, _pt, _pid, info) in enumerate(rows, 1):
        info["project_index"] = idx
        ordered.append(info)
    return ordered


def _commit_project_with_retry(
    db: Any,
    pid: int,
    target_post_db: float,
    graph: dict[str, Any],
    snapshots: list[dict[str, Any]],
    active_snapshot_id: Any,
    *,
    max_attempts: int = 6,
) -> dict[str, Any]:
    """Create GAIA safety checkpoint and persist updated SIN session with SQLite lock retry."""
    for attempt in range(max_attempts):
        try:
            chk = checkpoints.create_checkpoint(
                db, pid, label=f"Pre-keys-{target_post_db:+.1f}dB baseline"
            )
            session_service.save_project_session(
                db,
                pid,
                "sin",
                {
                    "graph": graph,
                    "snapshots": snapshots,
                    "active_snapshot_id": active_snapshot_id,
                    "workspace": None,
                },
            )
            project_service.sync_project_manifest(db, pid)
            return chk
        except OperationalError as exc:
            msg = str(exc).lower()
            db.rollback()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < max_attempts:
                time.sleep(random.uniform(0.4, 1.8))
                continue
            raise
    raise RuntimeError(f"SQLite commit exhausted {max_attempts} retries for project {pid}")


def select_target_projects(
    ordered: list[dict[str, Any]],
    *,
    start_project: int,
    max_projects: int,
    project_ids: list[int] | None,
) -> list[dict[str, Any]]:
    """Slice chronologically ordered projects by 1-based range or explicit IDs."""
    if project_ids:
        wanted = set(int(pid) for pid in project_ids)
        return [p for p in ordered if p["project_id"] in wanted]
    start_idx = max(1, int(start_project))
    sliced = [p for p in ordered if p["project_index"] >= start_idx]
    if max_projects > 0:
        sliced = sliced[: int(max_projects)]
    return sliced


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Set Keys channel post_gain_* to a target dB in chronological order across a GAIA vault."
    )
    parser.add_argument("--vault-id", type=int, default=12, help="GAIA vault ID (default: 12)")
    parser.add_argument("--target-post-db", type=float, default=-3.0, help="Target Keys post_gain dB (default: -3.0)")
    parser.add_argument("--start-project", type=int, default=1, help="1-based chronological project start index")
    parser.add_argument("--max-projects", type=int, default=0, help="Max projects to process (0 = all remaining)")
    parser.add_argument("--project-ids", type=int, nargs="*", default=None, help="Optional explicit project IDs")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and validate without saving (default)")
    mode.add_argument("--apply", action="store_true", help="Create checkpoints and save updated project sessions")
    args = parser.parse_args()

    target_db = float(args.target_post_db)
    target_lin = db_to_lin(target_db)
    touched_vault = False

    with database.SessionLocal() as db:
        ordered = list_vault_projects_chronological(db, args.vault_id)
        targets = select_target_projects(
            ordered,
            start_project=args.start_project,
            max_projects=args.max_projects,
            project_ids=args.project_ids,
        )
        print(
            f"Vault {args.vault_id}: {len(ordered)} total projects | "
            f"selected {len(targets)} | target_post_db={target_db:+.2f} dB | mode={'APPLY' if args.apply else 'DRY-RUN'}"
        )

        for info in targets:
            pid = info["project_id"]
            pidx = info["project_index"]
            title = info["title"]
            sdata = copy.deepcopy((session_service.open_session(db, pid) or {}).get("session_data") or {})
            graph = sdata.get("graph")
            snaps = sdata.get("snapshots") or []
            if not isinstance(graph, dict):
                print(f"[{pidx:02d}] P{pid} ({title}): [SKIP] no SIN graph")
                continue

            changes: list[str] = []
            already_ok: list[str] = []
            for node in graph.get("nodes") or []:
                nid = str(node.get("id") or "")
                if node.get("type") != "track" or not nid.startswith("ch-"):
                    continue
                props = node.get("properties") or {}
                ch_name = str(props.get("node_name") or props.get("name") or nid)
                if infer_role_key(ch_name) != "keys":
                    continue
                chain = props.get("chain") or []
                for mod in chain:
                    if not isinstance(mod, dict):
                        continue
                    mid = str(mod.get("id") or "")
                    if not mid.startswith("post_gain_"):
                        continue
                    params = mod.get("params") or {}
                    cur_db = float(params.get("gain_db", 0.0))
                    cur_lin = float(params.get("gain", 1.0))
                    if abs(cur_db - target_db) <= 1e-3 and abs(cur_lin - target_lin) <= 1e-5:
                        already_ok.append(f"{nid}({ch_name})={cur_db:+.2f}dB")
                        continue
                    _set_gain_module(mod, target_db)
                    changes.append(f"{nid}({ch_name}): {cur_db:+.2f} -> {target_db:+.2f} dB")

            if not changes:
                detail = ", ".join(already_ok) if already_ok else "no keys channels"
                print(f"[{pidx:02d}] P{pid} ({title}): [UNCHANGED] {detail}")
                continue

            compiler.graph_to_workspace(graph)
            for snap in snaps:
                ok, errs = validate_snapshot(graph, snap)
                if not ok:
                    raise ValueError(f"Snapshot validation failed for P{pid} {snap.get('id')}: {errs}")

            if args.apply:
                chk = _commit_project_with_retry(
                    db, pid, target_db, graph, snaps, sdata.get("active_snapshot_id")
                )
                touched_vault = True
                print(f"[{pidx:02d}] P{pid} ({title}): [SAVED chk={chk['id']}] {'; '.join(changes)}")
            else:
                print(f"[{pidx:02d}] P{pid} ({title}): [WOULD UPDATE] {'; '.join(changes)}")

        if args.apply and touched_vault:
            portable_vaults.sync_after_mutation(db, args.vault_id)
            print(f"[SYNC] Portable vault {args.vault_id} manifest synchronized.")


if __name__ == "__main__":
    main()
