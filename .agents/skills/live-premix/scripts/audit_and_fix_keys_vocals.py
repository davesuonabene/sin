#!/usr/bin/env python3
"""Audit active Keys vs Vocals balance per cut and apply per-snapshot overrides in GAIA/SIN."""

from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import random
import sys
import time
from typing import Any

import numpy as np
import soundfile as sf
from sqlalchemy.exc import OperationalError

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[3]
for _p in (str(_THIS_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from apply_keys_trim import list_vault_projects_chronological
from core.fx import process_chain
from ermes.py.snapshot import apply_snapshot, validate_snapshot
from gaia import database, models, portable_vaults, project_service
from gaia.editor import checkpoints, session_service
from promote_reference_mix import (
    _resolve_sample_path,
    _resolve_vault_context,
    db_to_lin,
    infer_role_key,
    measure_levels,
)


def _read_windows_one(fp: pathlib.Path, cs: float, ce: float, win_sec: float = 0.5, n_wins: int = 8) -> tuple[int, np.ndarray]:
    info = sf.info(str(fp))
    sr = int(info.samplerate)
    f0 = max(0, min(info.frames, int(round(cs * info.frames))))
    f1 = max(f0 + 1, min(info.frames, int(round(ce * info.frames))))
    span = f1 - f0
    win = max(256, min(int(round(win_sec * sr)), span))
    cnt = n_wins if span >= win * n_wins else max(1, span // max(1, win))
    chunks = []
    with sf.SoundFile(str(fp)) as f:
        for k in range(cnt):
            pos = f0 + int((k + 0.5) / cnt * max(0, span - win)) if cnt > 1 else f0
            f.seek(pos)
            blk = f.read(win, dtype="float32", always_2d=True)
            chunks.append(blk.T.copy())
    buf = np.concatenate(chunks, axis=-1) if chunks else np.zeros((2, win), dtype="float32")
    if buf.shape[0] == 1:
        buf = np.repeat(buf, 2, axis=0)
    return sr, buf


def _is_after_2250(time_str: str) -> bool:
    ts = time_str or "00-00"
    hh = int(ts.split("-")[0]) if "-" in ts else 0
    return (ts >= "22-50") or (0 <= hh < 6)


def _tier_deltas(k_minus_v: float) -> tuple[str, float, float]:
    """Return (tier_name, keys_delta_db, vocal_delta_db) based on Keys excess over Vocals."""
    if k_minus_v >= 6.0:
        return "severe", -7.5, +3.5
    if k_minus_v >= 3.0:
        return "serious", -6.0, +3.0
    return "moderate", -4.5, +2.0


def _commit_with_retry(
    db: Any,
    pid: int,
    graph: dict[str, Any],
    snapshots: list[dict[str, Any]],
    active_snapshot_id: Any,
    *,
    max_attempts: int = 6,
) -> dict[str, Any]:
    for attempt in range(max_attempts):
        try:
            chk = checkpoints.create_checkpoint(db, pid, label="Pre-keys-vs-vocals-balance")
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit Keys vs Vocals per cut and apply per-snapshot gain overrides."
    )
    parser.add_argument("--vault-id", type=int, default=12)
    parser.add_argument("--threshold-db", type=float, default=0.0, help="Audit cuts with keys_rms - voc_rms >= threshold_db")
    parser.add_argument("--manifest-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\manifest.json"))
    parser.add_argument("--report-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\keys_vocals_report.json"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Audit without modifying DB (default)")
    mode.add_argument("--apply", action="store_true", help="Create checkpoints and save per-cut overrides to DB")
    args = parser.parse_args()

    export_lookup: dict[tuple[int, str], dict[str, Any]] = {}
    if args.manifest_path.is_file():
        mdata = json.loads(args.manifest_path.read_text(encoding="utf-8"))
        for tr in mdata.get("tracks") or []:
            export_lookup[(int(tr["project_id"]), str(tr["snapshot_id"]))] = tr

    issued_cuts: list[dict[str, Any]] = []
    updated_projects: list[dict[str, Any]] = []
    touched_vault = False

    with database.SessionLocal() as db:
        ordered = list_vault_projects_chronological(db, args.vault_id)
        for pinfo in ordered:
            pid = pinfo["project_id"]
            proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == pid).first()
            sdata = copy.deepcopy((session_service.open_session(db, pid) or {}).get("session_data") or {})
            graph = sdata.get("graph") or {}
            snaps = sdata.get("snapshots") or []
            nodes = graph.get("nodes") or []

            keys_nodes = [
                n for n in nodes
                if n.get("type") == "track"
                and str(n.get("id", "")).startswith("ch-")
                and infer_role_key(str((n.get("properties") or {}).get("node_name") or "")) == "keys"
            ]
            voc_nodes = [
                n for n in nodes
                if n.get("type") == "track"
                and str(n.get("id", "")).startswith("ch-")
                and infer_role_key(str((n.get("properties") or {}).get("node_name") or "")) in ("vocal_main", "vocal_sec")
            ]
            if not keys_nodes or not voc_nodes:
                continue

            after_2250 = _is_after_2250(pinfo["time_str"])
            vstore, vol_label = _resolve_vault_context(db, proj)
            pdir = pathlib.Path(proj.absolute_path)

            nodes_by_id = {n["id"]: n for n in nodes}
            src_to_ch = {
                c["from"]: c["to"]
                for c in graph.get("connections", [])
                if nodes_by_id.get(c["from"], {}).get("type") == "sample"
            }
            ch_to_src = {v: k for k, v in src_to_ch.items()}

            fp_cache: dict[str, pathlib.Path] = {}
            for ch_n in keys_nodes + voc_nodes:
                sid = ch_to_src.get(ch_n["id"])
                if sid and sid in nodes_by_id:
                    raw_fp = str((nodes_by_id[sid].get("properties") or {}).get("filepath") or "")
                    fp = _resolve_sample_path(pdir, raw_fp, vault_store=vstore, volume_label_hint=vol_label)
                    if fp and fp.is_file():
                        fp_cache[sid] = fp

            # Base post_gain values for idempotency
            base_keys_post: dict[str, tuple[str, float]] = {}
            for kn in keys_nodes:
                kid = kn["id"]
                pg_mod = next((m for m in (kn.get("properties") or {}).get("chain", []) if str(m.get("id", "")).startswith("post_gain_")), None)
                if pg_mod:
                    base_keys_post[kid] = (str(pg_mod["id"]), float((pg_mod.get("params") or {}).get("gain_db", -3.0)))

            gv_base = nodes_by_id.get("grp-vocals")
            gv_pg_mod = next((m for m in (gv_base.get("properties") or {}).get("chain", []) if str(m.get("id", "")).startswith("post_gain_")), None) if gv_base else None
            gv_pg_id = str(gv_pg_mod["id"]) if gv_pg_mod else "post_gain_vocals"
            gv_base_db = float((gv_pg_mod.get("params") or {}).get("gain_db", 0.0)) if gv_pg_mod else 0.0

            proj_modified = False
            proj_cut_count = 0
            for snap in snaps:
                eff = apply_snapshot(graph, snap)
                eff_nodes = {n["id"]: n for n in eff["nodes"]}
                gv = eff_nodes.get("grp-vocals")
                if gv:
                    gv_pg = next(
                        (float((m.get("params") or {}).get("gain_db", 0.0)) for m in (gv.get("properties") or {}).get("chain", []) if str(m.get("id", "")).startswith("post_gain_")),
                        0.0,
                    )
                    if gv_pg <= -30.0 or (gv.get("properties") or {}).get("muted"):
                        continue

                def eval_ch(ch_id: str) -> tuple[np.ndarray | None, int]:
                    sid = ch_to_src.get(ch_id)
                    if not sid or sid not in fp_cache:
                        return None, 48000
                    s_props = eff_nodes[sid]["properties"]
                    c_props = eff_nodes[ch_id]["properties"]
                    if c_props.get("muted"):
                        return None, 48000
                    sr, arr = _read_windows_one(
                        fp_cache[sid],
                        float(s_props.get("crop_start", 0.0)),
                        float(s_props.get("crop_end", 1.0)),
                    )
                    y = process_chain(arr, s_props.get("chain") or [], sample_rate=sr)
                    y = process_chain(y, c_props.get("chain") or [], sample_rate=sr)
                    return y, sr

                k_ys = [yy for yy, _ in (eval_ch(n["id"]) for n in keys_nodes) if yy is not None]
                v_ys = [yy for yy, _ in (eval_ch(n["id"]) for n in voc_nodes) if yy is not None]
                if not k_ys or not v_ys:
                    continue

                k_lvl = measure_levels(np.sum(k_ys, axis=0), 48000)
                v_lvl = measure_levels(np.sum(v_ys, axis=0), 48000)
                if k_lvl["active_rms_db"] < -55.0 or v_lvl["active_rms_db"] < -55.0:
                    continue

                k_minus_v = k_lvl["active_rms_db"] - v_lvl["active_rms_db"]
                if k_minus_v < float(args.threshold_db):
                    continue

                tier, k_delta_db, v_delta_db = _tier_deltas(k_minus_v)
                proj_cut_count += 1

                ov = snap.setdefault("overrides", {})
                cut_changed = False
                for kid, (pg_id, base_db) in base_keys_post.items():
                    target_k_db = round(max(-36.0, base_db + k_delta_db), 2)
                    k_ov = ov.setdefault(kid, {})
                    if abs(float(k_ov.get(f"chain.{pg_id}.params.gain_db", base_db)) - target_k_db) > 1e-3:
                        k_ov[f"chain.{pg_id}.params.gain_db"] = target_k_db
                        k_ov[f"chain.{pg_id}.params.gain"] = db_to_lin(target_k_db)
                        cut_changed = True

                if gv_base is not None:
                    target_v_db = round(min(12.0, gv_base_db + v_delta_db), 2)
                    v_ov = ov.setdefault("grp-vocals", {})
                    if abs(float(v_ov.get(f"chain.{gv_pg_id}.params.gain_db", gv_base_db)) - target_v_db) > 1e-3:
                        v_ov[f"chain.{gv_pg_id}.params.gain_db"] = target_v_db
                        v_ov[f"chain.{gv_pg_id}.params.gain"] = db_to_lin(target_v_db)
                        cut_changed = True

                if cut_changed:
                    ok, errs = validate_snapshot(graph, snap)
                    if not ok:
                        raise ValueError(f"Snapshot validation failed P{pid} {snap.get('id')}: {errs}")
                    proj_modified = True

                exp_entry = export_lookup.get((pid, str(snap["id"]))) or {}
                issued_cuts.append({
                    "track_index": exp_entry.get("track_index"),
                    "filename": exp_entry.get("filename"),
                    "project_index": pinfo["project_index"],
                    "project_id": pid,
                    "project_title": pinfo["title"],
                    "session_folder": pinfo["parent_title"],
                    "snapshot_id": str(snap["id"]),
                    "snapshot_label": str(snap.get("label") or snap["id"]),
                    "after_2250": after_2250,
                    "keys_rms_db": k_lvl["active_rms_db"],
                    "voc_rms_db": v_lvl["active_rms_db"],
                    "keys_minus_voc_db": round(k_minus_v, 2),
                    "tier": tier,
                    "keys_delta_db": k_delta_db,
                    "voc_delta_db": v_delta_db,
                })

            if proj_cut_count > 0:
                chk_id = None
                if not proj_modified:
                    status = "already_fixed"
                elif args.apply:
                    chk = _commit_with_retry(db, pid, graph, snaps, sdata.get("active_snapshot_id"))
                    chk_id = chk["id"]
                    touched_vault = True
                    status = "saved"
                else:
                    status = "would_update"
                updated_projects.append({
                    "project_id": pid,
                    "project_index": pinfo["project_index"],
                    "title": pinfo["title"],
                    "after_2250": after_2250,
                    "issued_cuts": proj_cut_count,
                    "status": status,
                    "checkpoint_id": chk_id,
                })

        if args.apply and touched_vault:
            portable_vaults.sync_after_mutation(db, args.vault_id)
            print(f"[SYNC] Portable vault {args.vault_id} manifest synchronized.")

    ranked_all = sorted(issued_cuts, key=lambda x: -x["keys_minus_voc_db"])
    ranked_after = [c for c in ranked_all if c["after_2250"]]
    ranked_before = [c for c in ranked_all if not c["after_2250"]]

    report = {
        "vault_id": int(args.vault_id),
        "threshold_db": float(args.threshold_db),
        "mode": "apply" if args.apply else "dry_run",
        "total_issued_cuts": len(ranked_all),
        "issued_after_2250_count": len(ranked_after),
        "issued_before_2250_count": len(ranked_before),
        "issued_projects": updated_projects,
        "ranked_after_2250": ranked_after,
        "ranked_before_2250": ranked_before,
        "ranked_all": ranked_all,
    }
    args.report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_r = args.report_path.with_suffix(".json.tmp")
    tmp_r.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(str(tmp_r), str(args.report_path))

    print(f"\n=== KEYS VS VOCALS AUDIT ({'APPLY' if args.apply else 'DRY-RUN'}, threshold >= {args.threshold_db:+.1f} dB) ===")
    print(f"Total issued cuts: {len(ranked_all)} (After 22:50: {len(ranked_after)}, Before 22:50: {len(ranked_before)})")
    print(f"Issued projects: {len(updated_projects)}")
    for tier_name in ("severe", "serious", "moderate"):
        cnt = sum(1 for c in ranked_all if c["tier"] == tier_name)
        print(f"  tier={tier_name:8s}: {cnt} cuts")
    for p in updated_projects:
        tag = "AFTER_2250" if p["after_2250"] else "BEFORE_2250"
        print(f"  [{tag}] #{p['project_index']:02d} P{p['project_id']} {p['title']:32s} cuts={p['issued_cuts']:2d} status={p['status']} chk={p['checkpoint_id']}")
    print("\nTop 20 WORST (loudest Keys relative to Vocals):")
    for idx, c in enumerate(ranked_all[:20], 1):
        tag = "AFTER" if c["after_2250"] else "BEFORE"
        print(f"  {idx:02d}. [{tag:6s}] {c['filename']} | k-v={c['keys_minus_voc_db']:+5.2f}dB | {c['tier']:8s} (keys{c['keys_delta_db']:+.1f}, voc{c['voc_delta_db']:+.1f})")
    print(f"\nReport saved -> {args.report_path}")


if __name__ == "__main__":
    main()
