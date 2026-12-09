#!/usr/bin/env python3
"""Surgical all-rounder audit & per-cut fix for Bass brightness, OH peaks, Snare presence/peaks, and Kick/Bass balance."""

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


def _read_windows_one(fp: pathlib.Path, cs: float, ce: float, win_sec: float = 0.5, n_wins: int = 6) -> tuple[int, np.ndarray]:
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
            chk = checkpoints.create_checkpoint(db, pid, label="Pre-allrounder-polish")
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
    parser = argparse.ArgumentParser(description="Audit & apply surgical all-rounder per-cut fixes in GAIA DB.")
    parser.add_argument("--vault-id", type=int, default=12)
    parser.add_argument("--manifest-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\manifest.json"))
    parser.add_argument("--report-path", type=pathlib.Path, default=pathlib.Path(r"H:\live-recordings\Exports\allrounder_report.json"))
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
    issue_counts = {"bright_bass": 0, "loud_ohs": 0, "snare_polish": 0, "kick_vs_bass": 0}
    touched_vault = False

    with database.SessionLocal() as db:
        for pinfo in list_vault_projects_chronological(db, args.vault_id):
            pid = pinfo["project_id"]
            proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == pid).first()
            sdata = copy.deepcopy((session_service.open_session(db, pid) or {}).get("session_data") or {})
            graph = sdata.get("graph") or {}
            snaps = sdata.get("snapshots") or []
            nodes = graph.get("nodes") or []

            by_role: dict[str, list[dict[str, Any]]] = {"kick": [], "snare": [], "oh": [], "bass": []}
            for n in nodes:
                nid = str(n.get("id") or "")
                if n.get("type") != "track" or not nid.startswith("ch-"):
                    continue
                rk = infer_role_key(str((n.get("properties") or {}).get("node_name") or ""))
                if rk == "kick":
                    by_role["kick"].append(n)
                elif rk == "snare":
                    by_role["snare"].append(n)
                elif rk in ("overhead_l", "overhead_r", "overhead_m"):
                    by_role["oh"].append(n)
                elif rk == "bass":
                    by_role["bass"].append(n)

            after_2250 = _is_after_2250(pinfo["time_str"])
            vstore, vol_label = _resolve_vault_context(db, proj)
            pdir = pathlib.Path(proj.absolute_path)
            nodes_by_id = {n["id"]: n for n in nodes}
            ch_to_src = {
                c["to"]: c["from"]
                for c in graph.get("connections", [])
                if nodes_by_id.get(c["from"], {}).get("type") == "sample"
            }

            fp_cache: dict[str, pathlib.Path] = {}
            for lst in by_role.values():
                for ch_n in lst:
                    sid = ch_to_src.get(ch_n["id"])
                    if sid and sid in nodes_by_id:
                        raw_fp = str((nodes_by_id[sid].get("properties") or {}).get("filepath") or "")
                        fp = _resolve_sample_path(pdir, raw_fp, vault_store=vstore, volume_label_hint=vol_label)
                        if fp and fp.is_file():
                            fp_cache[sid] = fp

            oh_bus_base = nodes_by_id.get("grp-ohs") or nodes_by_id.get("n-38")

            proj_modified = False
            proj_cut_count = 0
            for snap in snaps:
                eff = apply_snapshot(graph, snap)
                eff_nodes = {n["id"]: n for n in eff["nodes"]}

                def eval_ch(ch_id: str) -> np.ndarray | None:
                    sid = ch_to_src.get(ch_id)
                    if not sid or sid not in fp_cache:
                        return None
                    s_props = eff_nodes[sid]["properties"]
                    c_props = eff_nodes[ch_id]["properties"]
                    if c_props.get("muted"):
                        return None
                    sr, arr = _read_windows_one(
                        fp_cache[sid],
                        float(s_props.get("crop_start", 0.0)),
                        float(s_props.get("crop_end", 1.0)),
                    )
                    return process_chain(
                        process_chain(arr, s_props.get("chain") or [], sample_rate=sr),
                        c_props.get("chain") or [],
                        sample_rate=sr,
                    )

                b_ys = [y for y in (eval_ch(n["id"]) for n in by_role["bass"]) if y is not None]
                b_rms, b_mid = -120.0, -60.0
                if b_ys:
                    bm = np.sum(b_ys, axis=0)
                    b_rms = measure_levels(bm, 48000)["active_rms_db"]
                    mono = bm.mean(axis=0)
                    freqs = np.fft.rfftfreq(len(mono), 1.0 / 48000)
                    spec = np.abs(np.fft.rfft(mono)) ** 2 + 1e-18
                    b_mid = 10.0 * math.log10(
                        float(np.mean(spec[(freqs >= 700) & (freqs <= 3500)]))
                        / float(np.mean(spec[(freqs >= 40) & (freqs <= 200)]))
                    )

                oh_ys = [y for y in (eval_ch(n["id"]) for n in by_role["oh"]) if y is not None]
                oh_rms, oh_pk = -120.0, -120.0
                if oh_ys:
                    ohm = np.sum(oh_ys, axis=0)
                    oh_bus = eff_nodes.get("grp-ohs") or eff_nodes.get("n-38")
                    if oh_bus:
                        ohm = process_chain(ohm, (oh_bus.get("properties") or {}).get("chain") or [], sample_rate=48000)
                    ol = measure_levels(ohm, 48000)
                    oh_rms, oh_pk = ol["active_rms_db"], ol["peak_db"]

                st_ys = [y for y in (eval_ch(n["id"]) for n in by_role["snare"]) if y is not None]
                st_rms, st_pk = -120.0, -120.0
                if st_ys:
                    sl = measure_levels(np.sum(st_ys, axis=0), 48000)
                    st_rms, st_pk = sl["active_rms_db"], sl["peak_db"]

                k_ys = [y for y in (eval_ch(n["id"]) for n in by_role["kick"]) if y is not None]
                k_rms = measure_levels(np.sum(k_ys, axis=0), 48000)["active_rms_db"] if k_ys else -120.0

                issues: list[str] = []
                severity = 0.0
                if b_rms > -55.0 and b_mid >= -22.0:
                    issues.append("bright_bass")
                    severity += (b_mid + 22.0) * 1.2 + 4.0
                if oh_rms > -55.0 and (oh_rms >= -45.0 or oh_pk >= -18.0):
                    issues.append("loud_ohs")
                    severity += max(0.0, oh_rms + 45.0) * 2.0 + max(0.0, oh_pk + 18.0) * 1.0 + 3.0
                if st_rms > -55.0 and ((st_pk >= -5.5 and (st_pk - st_rms) >= 22.0) or st_rms <= -35.5):
                    issues.append("snare_polish")
                    severity += max(0.0, st_pk + 5.5) * 1.5 + max(0.0, -35.5 - st_rms) * 1.5 + 3.0
                if b_rms > -55.0 and k_rms > -55.0 and (b_rms - k_rms) >= 2.0:
                    issues.append("kick_vs_bass")
                    severity += (b_rms - k_rms - 2.0) * 1.2 + 3.0

                if not issues:
                    continue

                for iss in issues:
                    issue_counts[iss] += 1
                proj_cut_count += 1
                ov = snap.setdefault("overrides", {})
                cut_changed = False

                def set_ov(nid: str, key: str, val: Any) -> None:
                    nonlocal cut_changed
                    d = ov.setdefault(nid, {})
                    if d.get(key) != val:
                        d[key] = val
                        cut_changed = True

                # 1. Bass fixes (bright_bass and/or kick_vs_bass)
                if "bright_bass" in issues or "kick_vs_bass" in issues:
                    for bn in by_role["bass"]:
                        bid = bn["id"]
                        bchain = (bn.get("properties") or {}).get("chain") or []
                        body_m = next((m for m in bchain if str(m.get("id", "")).startswith("body_")), None)
                        pg_m = next((m for m in bchain if str(m.get("id", "")).startswith("post_gain_")), None)
                        if "bright_bass" in issues and body_m:
                            mid_b = body_m["id"]
                            set_ov(bid, f"chain.{mid_b}.params.b3_gain", -3.5)
                            set_ov(bid, f"chain.{mid_b}.params.b4_enabled", 1)
                            set_ov(bid, f"chain.{mid_b}.params.b4_freq", 2200)
                            set_ov(bid, f"chain.{mid_b}.params.b4_gain", 0.0)
                            set_ov(bid, f"chain.{mid_b}.params.b4_q", 0.65)
                            set_ov(bid, f"chain.{mid_b}.params.b4_type", 5)
                        if pg_m:
                            base_b = float((pg_m.get("params") or {}).get("gain_db", -1.0))
                            trim = (-2.0 if "bright_bass" in issues else 0.0) + (-1.5 if "kick_vs_bass" in issues else 0.0)
                            tgt_b = round(max(-36.0, base_b + trim), 2)
                            set_ov(bid, f"chain.{pg_m['id']}.params.gain_db", tgt_b)
                            set_ov(bid, f"chain.{pg_m['id']}.params.gain", db_to_lin(tgt_b))

                # 2. Kick body boost when Bass overpowers Kick
                if "kick_vs_bass" in issues:
                    for kn in by_role["kick"]:
                        kid = kn["id"]
                        kchain = (kn.get("properties") or {}).get("chain") or []
                        body_k = next((m for m in kchain if str(m.get("id", "")).startswith("body_")), None)
                        pg_k = next((m for m in kchain if str(m.get("id", "")).startswith("post_gain_")), None)
                        if body_k:
                            set_ov(kid, f"chain.{body_k['id']}.params.b1_gain", 10.0)
                        if pg_k:
                            base_k = float((pg_k.get("params") or {}).get("gain_db", 0.5))
                            tgt_k = round(min(12.0, base_k + 1.0), 2)
                            set_ov(kid, f"chain.{pg_k['id']}.params.gain_db", tgt_k)
                            set_ov(kid, f"chain.{pg_k['id']}.params.gain", db_to_lin(tgt_k))

                # 3. Overheads peak control + level trim
                if "loud_ohs" in issues and oh_bus_base is not None:
                    oid = oh_bus_base["id"]
                    ochain = (oh_bus_base.get("properties") or {}).get("chain") or []
                    comp_o = next((m for m in ochain if m.get("type") == "comp"), None)
                    pg_o = next((m for m in ochain if str(m.get("id", "")).startswith("post_gain_")), None)
                    if comp_o:
                        cid = comp_o["id"]
                        set_ov(oid, f"chain.{cid}.params.attack_ms", 2.5)
                        set_ov(oid, f"chain.{cid}.params.ratio", 5.5)
                        set_ov(oid, f"chain.{cid}.params.threshold_db", -38.0)
                        set_ov(oid, f"chain.{cid}.params.release_ms", 85.0)
                    if pg_o:
                        base_o = float((pg_o.get("params") or {}).get("gain_db", -7.0))
                        tgt_o = round(max(-36.0, base_o - 2.0), 2)
                        set_ov(oid, f"chain.{pg_o['id']}.params.gain_db", tgt_o)
                        set_ov(oid, f"chain.{pg_o['id']}.params.gain", db_to_lin(tgt_o))

                # 4. Snare Top presence + peak control
                if "snare_polish" in issues:
                    for sn in by_role["snare"]:
                        sid_n = sn["id"]
                        schain = (sn.get("properties") or {}).get("chain") or []
                        comp_s = next((m for m in schain if m.get("type") == "comp"), None)
                        pg_s = next((m for m in schain if str(m.get("id", "")).startswith("post_gain_")), None)
                        if comp_s:
                            cid = comp_s["id"]
                            set_ov(sid_n, f"chain.{cid}.params.attack_ms", 5.5)
                            set_ov(sid_n, f"chain.{cid}.params.ratio", 6.0)
                            set_ov(sid_n, f"chain.{cid}.params.threshold_db", -24.0)
                            set_ov(sid_n, f"chain.{cid}.params.makeup_db", 3.0)
                            set_ov(sid_n, f"chain.{cid}.params.release_ms", 65.0)
                        if pg_s:
                            base_s = float((pg_s.get("params") or {}).get("gain_db", -5.0))
                            tgt_s = round(min(12.0, base_s + 1.5), 2)
                            set_ov(sid_n, f"chain.{pg_s['id']}.params.gain_db", tgt_s)
                            set_ov(sid_n, f"chain.{pg_s['id']}.params.gain", db_to_lin(tgt_s))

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
                    "snapshot_id": str(snap["id"]),
                    "after_2250": after_2250,
                    "issues": issues,
                    "b_mid_ratio": round(b_mid, 2),
                    "oh_rms": round(oh_rms, 2),
                    "oh_pk": round(oh_pk, 2),
                    "st_rms": round(st_rms, 2),
                    "st_pk": round(st_pk, 2),
                    "b_minus_k": round(b_rms - k_rms, 2) if (b_rms > -55.0 and k_rms > -55.0) else None,
                    "severity": round(severity, 2),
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

    ranked_all = sorted(issued_cuts, key=lambda x: -x["severity"])
    ranked_after = [c for c in ranked_all if c["after_2250"]]
    ranked_before = [c for c in ranked_all if not c["after_2250"]]

    report = {
        "vault_id": int(args.vault_id),
        "mode": "apply" if args.apply else "dry_run",
        "total_issued_cuts": len(ranked_all),
        "issued_after_2250_count": len(ranked_after),
        "issued_before_2250_count": len(ranked_before),
        "issue_breakdown": issue_counts,
        "issued_projects": updated_projects,
        "ranked_after_2250": ranked_after,
        "ranked_before_2250": ranked_before,
        "ranked_all": ranked_all,
    }
    args.report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_r = args.report_path.with_suffix(".json.tmp")
    tmp_r.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(str(tmp_r), str(args.report_path))

    print(f"\n=== ALL-ROUNDER POLISH ({'APPLY' if args.apply else 'DRY-RUN'}) ===")
    print(f"Total detected cuts: {len(ranked_all)} (After 22:50: {len(ranked_after)}, Before 22:50: {len(ranked_before)}) across {len(updated_projects)} projects")
    print(f"Issue breakdown: {issue_counts}")
    print("\nTop 15 WORST cuts:")
    for idx, c in enumerate(ranked_all[:15], 1):
        tag = "AFTER" if c["after_2250"] else "BEFORE"
        print(f"  {idx:02d}. [{tag:6s}] {c['filename']} | sev={c['severity']:5.1f} | issues={','.join(c['issues'])}")
    print(f"\nReport saved -> {args.report_path}")


if __name__ == "__main__":
    main()
