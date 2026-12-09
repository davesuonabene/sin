#!/usr/bin/env python3
"""Verify every calibrated Vault 3 Zoom H4 project.json using structural checks and C++ libsin_dsp renders."""

from __future__ import annotations

import copy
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
from scratch.calibrate_field_recordings import VAULT_ID, measure_audio  # noqa: E402


def load_manifest_bounds() -> dict[str, dict[str, tuple[float, float]]]:
    mf = json.loads((_ROOT / "dsp_modules" / "manifest.json").read_text(encoding="utf-8"))
    out: dict[str, dict[str, tuple[float, float]]] = {}
    for proc in mf.get("processors", []):
        pid = proc.get("id") or proc.get("type") or proc.get("typeId")
        if not pid:
            continue
        bounds: dict[str, tuple[float, float]] = {}
        for p in proc.get("params", []):
            key = p.get("key")
            if key and "min" in p and "max" in p:
                bounds[key] = (float(p["min"]), float(p["max"]))
        out[pid] = bounds
    return out


def main() -> None:
    bounds = load_manifest_bounds()
    conn = sqlite3.connect(f"file:{_ROOT / 'gaia.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    mts = [dict(r) for r in conn.execute("SELECT * FROM items WHERE vault_id = ? AND type = 'zoom_h4' ORDER BY id", (VAULT_ID,))]
    refs = [dict(r) for r in conn.execute(
        "SELECT r.from_item_id AS proj_id, r.to_item_id AS mt_id, p.absolute_path AS proj_path "
        "FROM item_references r JOIN items p ON p.id = r.from_item_id "
        "WHERE p.vault_id = ? AND p.type = 'project' AND r.relation_kind = 'use'",
        (VAULT_ID,),
    )]
    mt_to_projs: dict[int, list[dict[str, Any]]] = {}
    for r in refs:
        r["proj_name"] = Path(r["proj_path"]).name
        mt_to_projs.setdefault(int(r["mt_id"]), []).append(r)

    report = json.loads((_ROOT / "scratch" / "full_calibration_report.json").read_text(encoding="utf-8"))
    cal_by_mt = {int(d["mt_id"]): d for d in report}

    results: list[dict[str, Any]] = []
    failures: list[str] = []

    print(f"Verifying {len(mts)} Vault 3 zoom_h4 multitracks...", flush=True)

    for mt in mts:
        mt_id = int(mt["id"])
        mt_name = Path(mt["absolute_path"]).name
        projs = mt_to_projs.get(mt_id, [])
        if not projs:
            failures.append(f"[{mt_id}] {mt_name}: NO linked project found")
            continue

        for p in projs:
            pid = int(p["proj_id"])
            pj_path = Path(p["proj_path"]) / "project.json"
            if not pj_path.exists():
                failures.append(f"[{mt_id}] {mt_name} proj={pid}: missing {pj_path}")
                continue

            pdata = json.loads(pj_path.read_text(encoding="utf-8"))
            graph = pdata.get("graph") or {}
            snaps = pdata.get("snapshots") or []

            # 1. Verify no cuts & no snapshots added
            crop_ok = True
            for node in graph.get("nodes", []):
                if node.get("type") == "sample":
                    props = node.get("properties", {})
                    if abs(float(props.get("crop_start", 0.0))) > 1e-6 or abs(float(props.get("crop_end", 1.0)) - 1.0) > 1e-6:
                        crop_ok = False
                        failures.append(f"[{mt_id}] proj={pid} node={node.get('id')}: non-unit crop ({props.get('crop_start')}, {props.get('crop_end')})")

            snap_ok = len(snaps) == 0

            # 2. Verify all DSP param bounds match manifest.json
            bounds_ok = True
            for node in graph.get("nodes", []):
                for mod in node.get("properties", {}).get("chain", []):
                    mtype = mod.get("type")
                    if mtype in bounds:
                        for pk, (lo, hi) in bounds[mtype].items():
                            if pk in mod.get("params", {}):
                                val = float(mod["params"][pk])
                                if val < lo - 1e-5 or val > hi + 1e-5:
                                    bounds_ok = False
                                    failures.append(f"[{mt_id}] proj={pid} mod={mod.get('id')} {pk}={val} outside [{lo}, {hi}]")

            # 3. Render saved graph using C++ libsin_dsp
            has_nan = bool(cal_by_mt.get(mt_id, {}).get("has_nan_tail", False))
            render_graph = copy.deepcopy(graph)
            if has_nan:
                # Render only the finite valid prefix [0 .. 0.35] (< 136.5s) on corrupt-tail take [4316]
                for node in render_graph.get("nodes", []):
                    if node.get("type") == "sample":
                        node["properties"]["crop_end"] = 0.35

            audio_cpp, sr_cpp, qa_cpp = resolve_and_render_graph(render_graph, sample_rate=48000)
            st = measure_audio(audio_cpp, sr_cpp)

            pk = float(qa_cpp["peak_db"])
            clip = int(qa_cpp["clipping_samples"])
            is_sil = bool(qa_cpp["is_silent"])
            if clip > 0 or pk > -0.95 or is_sil:
                failures.append(f"[{mt_id}] proj={pid} ({mt_name}): C++ QA alert pk={pk:.2f}, clip={clip}, silent={is_sil}")

            row = {
                "mt_id": mt_id,
                "mt_name": mt_name,
                "proj_id": pid,
                "proj_name": p["proj_name"],
                "project_json": str(pj_path),
                "blend_mode": cal_by_mt.get(mt_id, {}).get("blend_mode"),
                "invert_tr1": bool(cal_by_mt.get(mt_id, {}).get("invert_tr1", False)),
                "has_nan_tail": has_nan,
                "nan_valid_sec": cal_by_mt.get(mt_id, {}).get("nan_valid_sec"),
                "crop_ok": crop_ok,
                "snap_ok": snap_ok,
                "bounds_ok": bounds_ok,
                "duration_sec": round(float(qa_cpp["duration_seconds"]), 2),
                "peak_db": round(pk, 2),
                "clipping_samples": clip,
                "act_rms_db": st["act_rms_db"],
                "p99_db": st["p99_db"],
                "crest_db": st["crest_db"],
                "corr": st["corr"],
                "lr_diff_db": st["lr_diff_db"],
                "ms_db": st["ms_db"],
                "bands": st["bands"],
            }
            results.append(row)
            print(
                f"[{mt_id}] {mt_name:24s} proj={pid:5d} | {str(row['blend_mode']):18s} | "
                f"pk={row['peak_db']:6.2f} clip={clip} act={row['act_rms_db']:6.2f} cr={row['crest_db']:5.2f} "
                f"corr={row['corr']:+.3f} L-R={row['lr_diff_db']:+.2f} dur={row['duration_sec']:6.1f}s"
                f"{' [NAN_PREFIX_ONLY]' if has_nan else ''}",
                flush=True,
            )

    out_data = {
        "total_projects_verified": len(results),
        "failures": failures,
        "results": results,
    }
    out_path = _ROOT / "scratch" / "cpp_verification_report.json"
    out_path.write_text(json.dumps(out_data, indent=2), encoding="utf-8")
    print(f"\nVerified {len(results)} projects. Failures: {len(failures)}. Report: {out_path}")
    if failures:
        for f in failures:
            print("FAIL:", f)


if __name__ == "__main__":
    main()
