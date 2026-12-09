#!/usr/bin/env python3
"""Verify compacted Vault 3 structure, project.json paths, metadata/tags,
external FIELD LOOPS [6085] reference, and C++ libsin_dsp render QA on EVERY snapshot."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import numpy as np

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.shared_dsp import resolve_and_render_graph  # noqa: E402
from ermes.py.snapshot import validate_snapshot  # noqa: E402

VAULT_ID = 3


def main() -> None:
    conn = sqlite3.connect(f"file:{_ROOT / 'gaia.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 1. Vault 3 structural compaction checks
    root_items = [dict(r) for r in conn.execute("SELECT id, type, absolute_path FROM items WHERE vault_id=? AND parent_id IS NULL ORDER BY id", (VAULT_ID,))]
    spare_root = [r for r in root_items if r["type"] != "project"]
    projs = [r for r in root_items if r["type"] == "project"]
    mts_nested = conn.execute("SELECT COUNT(*) FROM items m JOIN items p ON m.parent_id=p.id WHERE m.vault_id=? AND m.type='zoom_h4' AND p.type='project'", (VAULT_ID,)).fetchone()[0]
    mts_total = conn.execute("SELECT COUNT(*) FROM items WHERE vault_id=? AND type='zoom_h4'", (VAULT_ID,)).fetchone()[0]

    # Check FIELD LOOPS [6085] derived reference [6129]
    it6129 = dict(conn.execute("SELECT id, parent_id, absolute_path FROM items WHERE id=6129").fetchone())
    it6129_exists = Path(it6129["absolute_path"]).is_file()

    failures: list[str] = []
    if spare_root:
        failures.append(f"Spare root items still exist: {spare_root}")
    if len(projs) != 51 or mts_nested != 51 or mts_total != 51:
        failures.append(f"Counts mismatch: projs={len(projs)}, mts_nested={mts_nested}, mts_total={mts_total}")
    if not it6129_exists or it6129["parent_id"] != 6076:
        failures.append(f"Migrated item 6129 invalid: {it6129} exists={it6129_exists}")

    proj_results: list[dict[str, Any]] = []
    total_snaps_checked = 0
    total_clipping = 0
    total_nans = 0

    print(f"Vault 3 root={len(projs)} projects, spare_root={len(spare_root)}, nested_zoom_h4={mts_nested}/{mts_total}", flush=True)
    print(f"Checking C++ libsin_dsp renders for ALL snapshots across {len(projs)} projects...", flush=True)

    for pr in projs:
        pid = int(pr["id"])
        p_path = Path(pr["absolute_path"])
        pname = p_path.name
        pj_path = p_path / "project.json"
        if not pj_path.exists():
            failures.append(f"P[{pid}] missing project.json")
            continue

        doc = json.loads(pj_path.read_text(encoding="utf-8"))
        sdata = (doc.get("session") or {}).get("data") or {}
        graph = sdata.get("graph") or {}
        snaps = sdata.get("snapshots") or []
        active_id = sdata.get("active_snapshot_id")

        if active_id is not None:
            failures.append(f"P[{pid}] {pname}: active_snapshot_id={active_id} expected None")
        if not snaps:
            failures.append(f"P[{pid}] {pname}: 0 snapshots found")

        # Verify base sample paths exist & crop_start==0.0, crop_end==1.0
        for node in graph.get("nodes", []):
            if node.get("type") == "sample":
                props = node.get("properties") or {}
                fp = Path(props.get("filepath", ""))
                if not fp.is_file():
                    failures.append(f"P[{pid}] {pname} node={node.get('id')}: missing filepath {fp}")
                if abs(float(props.get("crop_start", 0.0))) > 1e-6 or abs(float(props.get("crop_end", 1.0)) - 1.0) > 1e-6:
                    failures.append(f"P[{pid}] {pname} node={node.get('id')}: mutated base crop ({props.get('crop_start')}, {props.get('crop_end')})")

        tags = [r[0] for r in conn.execute("SELECT t.name FROM item_tags it JOIN tags t ON t.id=it.tag_id WHERE it.item_id=? ORDER BY t.name", (pid,))]
        mt_row = conn.execute(
            'SELECT m.id, mi.bpm, mi."key" FROM items m JOIN multitrack_items mi ON mi.id = m.id WHERE m.parent_id = ? AND m.type = \'zoom_h4\'',
            (pid,),
        ).fetchone()

        snap_checks = []
        for s in snaps:
            ok, errs = validate_snapshot(graph, s)
            if not ok:
                failures.append(f"P[{pid}] snap={s.get('id')} invalid: {errs}")
                continue
            if "260804_052647" in pname:
                for nid, ov in (s.get("overrides") or {}).items():
                    if float(ov.get("crop_end", 1.0)) > 0.405:
                        failures.append(f"P[{pid}] snap={s.get('id')} exceeds safe finite NaN bound: crop_end={ov.get('crop_end')}")

            audio_cpp, sr_cpp, qa = resolve_and_render_graph(graph, snapshot=s, sample_rate=48000)
            total_snaps_checked += 1
            fin_ok = bool(np.all(np.isfinite(audio_cpp)))
            clip = int(qa["clipping_samples"])
            pk = float(qa["peak_db"])
            rms = float(qa["rms_db"])
            dur = float(qa["duration_seconds"])
            is_sil = bool(qa["is_silent"])
            if not fin_ok:
                total_nans += 1
                failures.append(f"P[{pid}] snap={s.get('id')}: non-finite samples rendered")
            if clip > 0 or pk > -0.90 or is_sil:
                total_clipping += clip
                failures.append(f"P[{pid}] {pname} snap={s.get('id')}: QA alert pk={pk:.2f}, clip={clip}, silent={is_sil}")

            snap_checks.append({
                "id": s["id"],
                "label": s["label"],
                "dur": round(dur, 2),
                "pk_db": round(pk, 2),
                "rms_db": round(rms, 2),
                "clip": clip,
                "finite": fin_ok,
            })

        proj_results.append({
            "proj_id": pid,
            "proj_name": pname,
            "mt_id": int(mt_row["id"]) if mt_row else None,
            "bpm": mt_row["bpm"] if mt_row else None,
            "key": mt_row["key"] if mt_row else None,
            "tags": tags,
            "snapshot_count": len(snap_checks),
            "snapshots": snap_checks,
        })
        print(
            f"  [OK] P[{pid:5d}] {pname:36s} | snaps={len(snap_checks)}/{len(snaps)} "
            f"max_pk={max(c['pk_db'] for c in snap_checks) if snap_checks else -99:6.2f} "
            f"tags={len(tags)} bpm={mt_row['bpm'] if mt_row else None} key={mt_row['key'] if mt_row else None}",
            flush=True,
        )

    summary = {
        "vault_root_projects": len(projs),
        "spare_root_non_projects": len(spare_root),
        "nested_multitracks": mts_nested,
        "total_snapshots_rendered": total_snaps_checked,
        "total_clipping_samples": total_clipping,
        "total_non_finite": total_nans,
        "migrated_6129_exists": it6129_exists,
        "failures": failures,
        "projects": proj_results,
    }
    out_path = _ROOT / "scratch" / "vault3_final_cuts_verification.json"
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nVerification done: {len(proj_results)} projects, {total_snaps_checked} snapshots rendered in C++ libsin_dsp. Failures: {len(failures)}. Report: {out_path}")
    for f in failures:
        print("FAIL:", f)


if __name__ == "__main__":
    main()
