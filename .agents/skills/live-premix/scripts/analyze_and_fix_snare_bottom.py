#!/usr/bin/env python3
"""Analyze Snare Bottom phase/level/brightness across Vault 12, apply DB fixes, and rank issued cuts."""

from __future__ import annotations

import argparse
import copy
import json
import math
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
from ermes.py import compiler
from ermes.py.snapshot import apply_snapshot, validate_snapshot
from gaia import database, models, portable_vaults, project_service
from gaia.editor import checkpoints, session_service
from promote_reference_mix import (
    _normalize_utility_params,
    _resolve_sample_path,
    _resolve_vault_context,
    _set_gain_module,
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
    buf = np.concatenate(chunks, axis=-1) if chunks else np.zeros((2, win), dtype=np.float32)
    if buf.shape[0] == 1:
        buf = np.repeat(buf, 2, axis=0)
    return sr, buf


def _is_after_2250(time_str: str) -> bool:
    ts = time_str or "00-00"
    hh = int(ts.split("-")[0]) if "-" in ts else 0
    return (ts >= "22-50") or (0 <= hh < 6)


def _apply_snare_bottom_fix_to_graph(
    graph: dict[str, Any],
    *,
    target_post_db: float = -19.0,
) -> list[str]:
    """Invert phase and attenuate Snare Bottom in Base graph. Returns list of change summaries."""
    target_lin = db_to_lin(target_post_db)
    changes: list[str] = []

    for node in graph.get("nodes") or []:
        nid = str(node.get("id") or "")
        if node.get("type") != "track" or not nid.startswith("ch-"):
            continue
        props = node.setdefault("properties", {})
        ch_name = str(props.get("node_name") or props.get("name") or nid)
        if infer_role_key(ch_name) != "snare_btm":
            continue

        sfx = nid.replace("ch-", "")
        chain = list(props.get("chain") or [])
        node_changes: list[str] = []

        util_mod = next((m for m in chain if isinstance(m, dict) and m.get("type") == "utility"), None)
        if util_mod is None:
            util_mod = {
                "id": f"utility_{sfx}",
                "type": "utility",
                "enabled": True,
                "params": _normalize_utility_params({}, mode=0, pan=0.0) | {"invert_l": 1, "invert_r": 1},
            }
            post_idx = next((i for i, m in enumerate(chain) if str(m.get("id", "")).startswith("post_gain_")), len(chain))
            chain.insert(post_idx, util_mod)
            node_changes.append("added phase-invert utility")
        else:
            up = dict(util_mod.get("params") or {})
            if not util_mod.get("enabled", True) or int(round(float(up.get("invert_l", 0)))) != 1 or int(round(float(up.get("invert_r", 0)))) != 1:
                util_mod["enabled"] = True
                norm_p = _normalize_utility_params(up, mode=0, pan=float(up.get("pan", 0.0)))
                norm_p["invert_l"] = 1
                norm_p["invert_r"] = 1
                util_mod["params"] = norm_p
                node_changes.append("enabled phase-invert utility")

        for mod in chain:
            if not isinstance(mod, dict):
                continue
            if mod.get("type") == "param_eq":
                ep = dict(mod.get("params") or {})
                eq_edited = False
                if float(ep.get("b3_gain", 0.0)) > 0.0:
                    ep["b3_gain"] = 0.0
                    eq_edited = True
                if float(ep.get("b4_gain", 0.0)) > -1.5:
                    ep["b4_gain"] = -1.5
                    eq_edited = True
                if eq_edited:
                    mod["params"] = ep
                    node_changes.append("tamed EQ HF")
            elif str(mod.get("id", "")).startswith("post_gain_"):
                gp = mod.get("params") or {}
                cur_db = float(gp.get("gain_db", 0.0))
                cur_lin = float(gp.get("gain", 1.0))
                if abs(cur_db - target_post_db) > 1e-3 or abs(cur_lin - target_lin) > 1e-5:
                    _set_gain_module(mod, target_post_db)
                    node_changes.append(f"post_gain {cur_db:+.1f}->{target_post_db:+.1f}dB")

        if node_changes:
            props["chain"] = chain
            changes.append(f"{nid}({ch_name}): {', '.join(node_changes)}")

    if changes:
        compiler.graph_to_workspace(graph)
    return changes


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
            chk = checkpoints.create_checkpoint(db, pid, label="Pre-snare-bottom-phase-invert-trim")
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
        description="Analyze Snare Bottom phase/level/brightness across Vault 12 and apply GAIA/SIN fixes."
    )
    parser.add_argument("--vault-id", type=int, default=12)
    parser.add_argument("--target-post-db", type=float, default=-19.0)
    parser.add_argument("--manifest-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\manifest.json"))
    parser.add_argument("--report-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\snare_bottom_report.json"))
    parser.add_argument("--scope", choices=("all", "after2250"), default="all", help="Which issued projects to update in DB")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Analyze and rank without modifying DB (default)")
    mode.add_argument("--apply", action="store_true", help="Create checkpoints and save Snare Bottom fixes to DB")
    args = parser.parse_args()

    export_lookup: dict[tuple[int, str], dict[str, Any]] = {}
    if args.manifest_path.is_file():
        mdata = json.loads(args.manifest_path.read_text(encoding="utf-8"))
        for tr in mdata.get("tracks") or []:
            export_lookup[(int(tr["project_id"]), str(tr["snapshot_id"]))] = tr

    issued_cuts: list[dict[str, Any]] = []
    projects_with_sb: list[dict[str, Any]] = []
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

            sb_nodes = [
                n for n in nodes
                if n.get("type") == "track"
                and str(n.get("id", "")).startswith("ch-")
                and infer_role_key(str((n.get("properties") or {}).get("node_name") or "")) == "snare_btm"
            ]
            if not sb_nodes:
                continue

            st_nodes = [
                n for n in nodes
                if n.get("type") == "track"
                and str(n.get("id", "")).startswith("ch-")
                and infer_role_key(str((n.get("properties") or {}).get("node_name") or "")) == "snare"
            ]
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
            for ch_n in sb_nodes + st_nodes:
                sid = ch_to_src.get(ch_n["id"])
                if sid and sid in nodes_by_id:
                    raw_fp = str((nodes_by_id[sid].get("properties") or {}).get("filepath") or "")
                    fp = _resolve_sample_path(pdir, raw_fp, vault_store=vstore, volume_label_hint=vol_label)
                    if fp and fp.is_file():
                        fp_cache[sid] = fp

            proj_issued_count = 0
            for snap in snaps:
                eff = apply_snapshot(graph, snap)
                eff_nodes = {n["id"]: n for n in eff["nodes"]}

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

                sb_y, sr = eval_ch(sb_nodes[0]["id"])
                if sb_y is None:
                    continue
                st_ys = [yy for yy, _ in (eval_ch(n["id"]) for n in st_nodes) if yy is not None]
                sb_lvl = measure_levels(sb_y, sr)
                mono_sb = sb_y.mean(axis=0)
                freqs = np.fft.rfftfreq(len(mono_sb), 1.0 / sr)
                spec = np.abs(np.fft.rfft(mono_sb)) ** 2
                hi_frac = float(np.sum(spec[freqs >= 3000.0])) / (float(np.sum(spec)) + 1e-18)
                sb_hi_db = sb_lvl["active_rms_db"] + 10.0 * math.log10(max(1e-9, hi_frac))

                if st_ys:
                    st_mix = np.sum(st_ys, axis=0)
                    st_rms = measure_levels(st_mix, sr)["active_rms_db"]
                    mono_st = st_mix.mean(axis=0)
                    nmin = min(len(mono_st), len(mono_sb))
                    denom = float(np.linalg.norm(mono_st[:nmin]) * np.linalg.norm(mono_sb[:nmin])) + 1e-12
                    corr = float(np.dot(mono_st[:nmin], mono_sb[:nmin]) / denom)
                else:
                    st_rms = -120.0
                    corr = 0.0

                sb_rel = sb_lvl["active_rms_db"] - st_rms
                is_issued = (sb_rel > -12.0) or (corr < -0.10) or (sb_hi_db > -44.0)
                if not is_issued:
                    continue

                proj_issued_count += 1
                severity = (
                    max(0.0, sb_rel + 12.0) * 1.5
                    + max(0.0, sb_hi_db + 44.0) * 1.0
                    + max(0.0, -corr) * 12.0
                )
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
                    "sb_rms_db": round(sb_lvl["active_rms_db"], 2),
                    "st_rms_db": round(st_rms, 2),
                    "sb_rel_db": round(sb_rel, 2),
                    "sb_hi_db": round(sb_hi_db, 2),
                    "corr": round(corr, 3),
                    "severity": round(severity, 2),
                })

            if proj_issued_count > 0:
                should_apply = args.scope == "all" or after_2250
                status = "pending"
                chk_id = None
                changes: list[str] = []
                if should_apply:
                    changes = _apply_snare_bottom_fix_to_graph(graph, target_post_db=args.target_post_db)
                    if not changes:
                        status = "already_fixed"
                    else:
                        for snap in snaps:
                            ok, errs = validate_snapshot(graph, snap)
                            if not ok:
                                raise ValueError(f"Snapshot validation failed P{pid} {snap.get('id')}: {errs}")
                        if args.apply:
                            chk = _commit_with_retry(db, pid, graph, snaps, sdata.get("active_snapshot_id"))
                            chk_id = chk["id"]
                            touched_vault = True
                            status = "saved"
                        else:
                            status = "would_update"
                else:
                    status = "skipped_scope"
                projects_with_sb.append({
                    "project_id": pid,
                    "project_index": pinfo["project_index"],
                    "title": pinfo["title"],
                    "after_2250": after_2250,
                    "issued_cuts": proj_issued_count,
                    "status": status,
                    "checkpoint_id": chk_id,
                    "changes": changes,
                })

        if args.apply and touched_vault:
            portable_vaults.sync_after_mutation(db, args.vault_id)
            print(f"[SYNC] Portable vault {args.vault_id} manifest synchronized.")

    issued_after = sorted([c for c in issued_cuts if c["after_2250"]], key=lambda x: -x["severity"])
    issued_before = sorted([c for c in issued_cuts if not c["after_2250"]], key=lambda x: -x["severity"])
    issued_all = sorted(issued_cuts, key=lambda x: -x["severity"])

    report = {
        "vault_id": int(args.vault_id),
        "target_post_db": float(args.target_post_db),
        "mode": "apply" if args.apply else "dry_run",
        "scope": args.scope,
        "total_issued_cuts": len(issued_all),
        "issued_after_2250_count": len(issued_after),
        "issued_before_2250_count": len(issued_before),
        "issued_projects": projects_with_sb,
        "ranked_after_2250": issued_after,
        "ranked_before_2250": issued_before,
        "ranked_all": issued_all,
    }
    args.report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_r = args.report_path.with_suffix(".json.tmp")
    tmp_r.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(str(tmp_r), str(args.report_path))

    print(f"\n=== SNARE BOTTOM ANALYSIS ({'APPLY' if args.apply else 'DRY-RUN'}, scope={args.scope}) ===")
    print(f"Total issued cuts: {len(issued_all)} (After 22:50: {len(issued_after)}, Before 22:50: {len(issued_before)})")
    print(f"Issued projects: {len(projects_with_sb)} (After 22:50: {sum(1 for p in projects_with_sb if p['after_2250'])}, Before 22:50: {sum(1 for p in projects_with_sb if not p['after_2250'])})")
    for p in projects_with_sb:
        tag = "AFTER_2250" if p["after_2250"] else "BEFORE_2250"
        print(f"  [{tag}] #{p['project_index']:02d} P{p['project_id']} {p['title']:32s} issued_cuts={p['issued_cuts']:2d} status={p['status']} chk={p['checkpoint_id']}")
    print("\nTop 20 WORST AFTER-22:50 cuts (ranked worst -> down):")
    for idx, c in enumerate(issued_after[:20], 1):
        print(f"  {idx:02d}. {c['filename']} | sev={c['severity']:5.1f} | sb_rel={c['sb_rel_db']:+5.1f}dB sb_hi={c['sb_hi_db']:6.1f}dB corr={c['corr']:+.3f}")
    print(f"\nReport saved -> {args.report_path}")


if __name__ == "__main__":
    main()
