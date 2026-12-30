"""Cross-language parity test: Python engine values vs TS `fieldOperatorTimeline.ts`.

Proves "drawn == heard" across all field-operator families:
- chain.<mod>.<param> (compiler mode & editor_live mode)
- sample numeric operators (standalone + Sequence-driven, with <>, [], nested, probability, subdivisions)
- sequence numeric operators (step_length, release, fade_ms, including dynamic step_length)
- sequence sample_slot
- invalid expression validator parity
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import unittest

from ermes.py.slot_language import (
    evaluate_numeric_field_operator,
    hash_seed,
    is_random_token,
    mulberry32,
    normalize_numeric_seed,
    resolve_cycle_seeds,
    resolve_field_operator_leaf,
    resolve_step_slots,
    validate_field_operator_expression,
    wrap_slot_index,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "field_operator_parity_fixture.json"

ENGINE_SPECS = {
    "crop_start": {"salt": 11, "min": 0.0, "max": 1.0, "step": 0.01, "is_integer": False},
    "crop_end": {"salt": 13, "min": 0.0, "max": 1.0, "step": 0.01, "is_integer": False},
    "transpose": {"salt": 17, "min": -24, "max": 24, "step": 1, "is_integer": True},
    "cents": {"salt": 19, "min": -100, "max": 100, "step": 1, "is_integer": True},
    "stretch_factor": {"salt": 23, "min": 0.25, "max": 4.0, "step": 0.05, "is_integer": False},
    "step_length": {"salt": 31, "min": 0.0625, "max": 4.0, "step": 0.0625, "is_integer": False},
    "release": {"salt": 37, "min": 0.0, "max": 1.0, "step": 0.01, "is_integer": False},
    "fade_ms": {"salt": 41, "min": 0.0, "max": 5.0, "step": 0.1, "is_integer": False},
}


def _norm_step_param(step_params, idx):
    raw = step_params[idx] if (step_params and idx < len(step_params) and isinstance(step_params[idx], dict)) else {}
    prob = float(raw.get("probability", 1.0))
    if prob > 1.0:
        prob /= 100.0
    prob = max(0.0, min(1.0, prob))
    sub = max(1, int(raw.get("subdivisions", 1)))
    offset = float(raw.get("offset", 0.0))
    return prob, sub, offset


def _eval_case_python(case: dict) -> dict:
    fk = case["fieldKey"]
    expr = case["expression"]
    bpm = float(case.get("bpm", 120.0))
    sec_per_beat = 60.0 / bpm
    total_dur = float(case.get("totalDurationSec", 4.0))
    seed = case.get("seed", 42)
    fallback = float(case.get("fallback", 0.0))

    if fk.startswith("chain."):
        salt = normalize_numeric_seed(fk, 0xF1E1)
        if case.get("chainEvalMode") == "compiler":
            val = evaluate_numeric_field_operator(expr, trigger_count=0, seed=seed, salt=salt, fallback=fallback)
        else:
            val = evaluate_numeric_field_operator(
                expr,
                trigger_count=0,
                seed=seed,
                salt=salt,
                min_val=case.get("min"),
                max_val=case.get("max"),
                step=case.get("step"),
                fallback=fallback,
            )
        return {"constantValue": float(val), "points": [{"timeSec": 0.0, "endTimeSec": total_dur, "value": float(val)}]}

    driver = case.get("sequenceDriver")
    if fk in ("step_length", "release", "fade_ms"):
        seq = driver["sequence"]
        base_step = float(driver.get("stepLength", 0.25))
        total_bars = float(driver["totalBars"])
        pattern_beats = len(seq) * base_step
        total_beats = total_bars * 4.0
        has_step_op = fk == "step_length"
        num_cycles = max(1, int(math.ceil(total_beats / pattern_beats)))
        num_repeats = max(1, num_cycles * 2) if has_step_op else num_cycles
        active_seed = driver.get("seed", seed)
        cycle_seeds = resolve_cycle_seeds(active_seed, num_repeats, int(driver.get("nodeId", 1)) + int(driver.get("activeSlot", 0)))
        moving = driver.get("seedMode", "moving") == "moving" and not isinstance(active_seed, str)
        spec = ENGINE_SPECS[fk]
        beat_off = 0.0
        pts = []
        for rep in range(num_repeats):
            if beat_off >= total_beats - 1e-9:
                break
            c_w_prog = min(0.999999, rep / max(1, num_cycles)) if num_cycles > 1 else None
            base_rs = cycle_seeds[rep % len(cycle_seeds)]
            rep_seed = hash_seed(base_rs, rep, rep + 1) if moving else base_rs
            val = float(evaluate_numeric_field_operator(
                expr,
                min_val=spec["min"],
                max_val=spec["max"],
                step=spec["step"],
                is_integer=spec["is_integer"],
                fallback=base_step if fk == "step_length" else fallback,
                seed=rep_seed,
                trigger_count=rep,
                salt=spec["salt"],
                wrapper_idx=0,
                wrapper_progress=c_w_prog,
                global_idx=0,
                global_progress=c_w_prog,
                cycle_idx=rep,
                cycle_progress=0.0,
                event_idx=rep,
            ))
            rep_step = val if fk == "step_length" else base_step
            dur_beats = len(seq) * rep_step
            s_sec = beat_off * sec_per_beat
            e_sec = min(total_beats, beat_off + dur_beats) * sec_per_beat
            pts.append({"timeSec": s_sec, "endTimeSec": e_sec, "value": val})
            beat_off += dur_beats
        return {"points": pts}

    if fk == "sample_slot":
        seq = driver["sequence"]
        base_step = float(driver.get("stepLength", 0.25))
        total_bars = float(driver["totalBars"])
        pattern_beats = len(seq) * base_step
        total_beats = total_bars * 4.0
        num_cycles = max(1, int(math.ceil(total_beats / pattern_beats)))
        active_seed = driver.get("seed", seed)
        cycle_seeds = resolve_cycle_seeds(active_seed, num_cycles, int(driver.get("nodeId", 1)) + int(driver.get("activeSlot", 0)))
        has_bracket = bool(re.search(r"[\[\]<>]", expr))
        slot_count = int(driver.get("upstreamSlotCount", 1))
        active_slot = int(driver.get("upstreamActiveSlot", 0))
        cont_evt = 0
        pts = []
        beat_off = 0.0
        for rep in range(num_cycles):
            slot_seed = active_seed if has_bracket else cycle_seeds[0]
            step_slots = resolve_step_slots(
                expr,
                len(seq),
                slot_count,
                slot_seed,
                active_slot,
                wrapper_idx=0,
                cycle_idx=rep,
                num_cycles=num_cycles,
                active_sequence=seq,
                start_event_idx=cont_evt,
            )
            cont_evt += sum(1 for v in seq if v == 1)
            for i in range(len(seq)):
                s_sec = (beat_off + i * base_step) * sec_per_beat
                e_sec = (beat_off + (i + 1) * base_step) * sec_per_beat
                pts.append({"timeSec": s_sec, "endTimeSec": e_sec, "value": float(wrap_slot_index(step_slots[i], slot_count))})
            beat_off += pattern_beats
        return {"points": pts}

    # Sample numeric operator
    spec = ENGINE_SPECS[fk]
    if not driver:
        val = float(evaluate_numeric_field_operator(
            expr,
            min_val=spec["min"],
            max_val=spec["max"],
            step=spec["step"],
            is_integer=spec["is_integer"],
            fallback=fallback,
            seed=seed,
            trigger_count=0,
            salt=spec["salt"],
            wrapper_idx=0,
            cycle_idx=0,
            event_idx=0,
        ))
        cs = float(case.get("clipStartSec", 0.0))
        cd = float(case.get("clipDurationSec", total_dur))
        return {"constantValue": val, "points": [{"timeSec": cs, "endTimeSec": cs + cd, "value": val}]}

    seq = driver["sequence"]
    step_params = driver.get("stepParameters")
    base_step = float(driver.get("stepLength", 0.25))
    total_bars = float(driver["totalBars"])
    pattern_beats = len(seq) * base_step
    total_beats = total_bars * 4.0
    num_cycles = max(1, int(math.ceil(total_beats / pattern_beats)))
    active_seed = driver.get("seed", seed)
    cycle_seeds = resolve_cycle_seeds(active_seed, num_cycles, int(driver.get("nodeId", 1)) + int(driver.get("activeSlot", 0)))
    moving = driver.get("seedMode", "moving") == "moving" and not isinstance(active_seed, str)
    use_timeline = bool(re.search(r"[\[\]<>]", expr)) or num_cycles > 1 or is_random_token(expr)

    trig = 0
    beat_off = 0.0
    last_slice = None
    last_win_idx = -1
    pts = []
    for rep in range(num_cycles):
        base_rs = cycle_seeds[rep % len(cycle_seeds)]
        rep_seed = hash_seed(base_rs, rep, rep + 1) if moving else base_rs
        rng = mulberry32(hash_seed(rep_seed, rep, 0x1357))
        for step_idx, v in enumerate(seq):
            if v != 1:
                continue
            prob, subs, offset = _norm_step_param(step_params, step_idx)
            if rng() >= prob:
                continue
            base_beat = beat_off + (step_idx + offset) * base_step
            c_prog = step_idx / max(1, len(seq))
            w_prog = min(0.999999, (rep + c_prog) / max(1, num_cycles)) if num_cycles > 1 else c_prog
            for sub_idx in range(subs):
                t_start = (base_beat + base_step * sub_idx / subs) * sec_per_beat
                t_end = (base_beat + base_step * (sub_idx + 1) / subs) * sec_per_beat
                wp = w_prog if use_timeline else None
                cp = c_prog if use_timeline else None
                probe = resolve_field_operator_leaf(
                    expr,
                    wrapper_idx=0,
                    wrapper_progress=wp,
                    cycle_idx=rep,
                    cycle_progress=cp,
                    event_idx=trig,
                    window_event_idx=0,
                    trigger_count=trig,
                )
                if probe and probe.get("isSubdividedWindow"):
                    skey = (0, rep if probe.get("scope") == "cycle" else 0, probe.get("scope"), probe.get("sliceIndex"))
                    win_idx = (last_win_idx + 1) if skey == last_slice else 0
                    last_slice = skey
                    last_win_idx = win_idx
                else:
                    win_idx = trig
                val = float(evaluate_numeric_field_operator(
                    expr,
                    min_val=spec["min"],
                    max_val=spec["max"],
                    step=spec["step"],
                    is_integer=spec["is_integer"],
                    fallback=fallback,
                    seed=seed,
                    trigger_count=trig,
                    salt=spec["salt"],
                    wrapper_idx=0,
                    wrapper_progress=wp,
                    cycle_idx=rep,
                    cycle_progress=cp,
                    event_idx=trig,
                    window_event_idx=win_idx,
                ))
                pts.append({"timeSec": t_start, "endTimeSec": t_end, "value": val})
                trig += 1
        beat_off += pattern_beats
    return {"points": pts}


def _eval_fixture_ts() -> dict:
    script = r"""
import fs from 'node:fs';
import { resolveFieldOperatorTimeline } from './ermes/ts/fieldOperatorTimeline.ts';
import { validateFieldOperatorExpression } from './ermes/ts/slotLanguage.ts';

const fixture = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
const results = {};
for (const c of fixture.cases) {
    const r = resolveFieldOperatorTimeline({
        ...c,
        windowStartSec: 0,
        windowEndSec: c.totalDurationSec,
        windowMarginSec: 0,
    });
    results[c.id] = {
        valid: r.valid,
        error: r.error,
        semantics: r.semantics,
        constantValue: r.constantValue,
        points: r.points.map(p => ({ timeSec: p.timeSec, endTimeSec: p.endTimeSec, value: p.value })),
    };
}
const invalid = {};
for (const inv of fixture.invalidCases) {
    invalid[inv.id] = validateFieldOperatorExpression(inv.expression, inv.kind);
}
process.stdout.write(JSON.stringify({ results, invalid }));
"""
    proc = subprocess.run(
        ["node", "--experimental-strip-types", "-e", script, str(FIXTURE_PATH)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class TestFieldOperatorOverlayParity(unittest.TestCase):
    def test_py_ts_parity_on_shared_fixture(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        ts_payload = _eval_fixture_ts()

        for case in fixture["cases"]:
            cid = case["id"]
            with self.subTest(case=cid):
                py_res = _eval_case_python(case)
                ts_res = ts_payload["results"][cid]
                self.assertTrue(ts_res["valid"], f"TS rejected valid case {cid}: {ts_res['error']}")
                self.assertEqual(ts_res["semantics"], case["expectedSemantics"])

                if "constantValue" in py_res:
                    self.assertAlmostEqual(
                        ts_res["constantValue"],
                        py_res["constantValue"],
                        delta=1e-6,
                        msg=f"constantValue mismatch on {cid}",
                    )

                self.assertEqual(
                    len(ts_res["points"]),
                    len(py_res["points"]),
                    f"point count mismatch on {cid}: ts={len(ts_res['points'])} py={len(py_res['points'])}",
                )
                for idx, (tp, pp) in enumerate(zip(ts_res["points"], py_res["points"])):
                    self.assertAlmostEqual(tp["timeSec"], pp["timeSec"], delta=1e-6, msg=f"{cid}[{idx}] timeSec")
                    self.assertAlmostEqual(tp["endTimeSec"], pp["endTimeSec"], delta=1e-6, msg=f"{cid}[{idx}] endTimeSec")
                    self.assertAlmostEqual(tp["value"], pp["value"], delta=1e-6, msg=f"{cid}[{idx}] value")

        for inv in fixture["invalidCases"]:
            with self.subTest(invalid=inv["id"]):
                py_err = validate_field_operator_expression(inv["expression"], inv["kind"])
                ts_err = ts_payload["invalid"][inv["id"]]
                self.assertIsNotNone(py_err)
                self.assertEqual(ts_err, py_err)

    def test_compiler_chain_operator_matches_real_compile_canonical_graph(self):
        from ermes.py.compiler import compile_canonical_graph_to_audio_node_model

        doc = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120, "total_bars": 4, "key": "C", "field_seed": 42},
            "output": "master",
            "nodes": [
                {
                    "id": "master",
                    "type": "track",
                    "role": "master",
                    "name": "Master",
                    "properties": {
                        "chain": [
                            {"id": "pre_gain_1", "type": "gain", "name": "Pre Gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                        ],
                        "field_operators": {"chain.pre_gain_1.gain_db": "-6..3"},
                    },
                }
            ],
            "connections": [],
        }
        model = compile_canonical_graph_to_audio_node_model(doc)
        compiled_val = model.chain[0].params["gain_db"]
        ts_payload = _eval_fixture_ts()
        ts_val = ts_payload["results"]["chain_gain_db_compiler_range"]["constantValue"]
        # Match same op_key salt
        py_direct = evaluate_numeric_field_operator(
            "-6..3",
            trigger_count=0,
            seed=42,
            salt=normalize_numeric_seed("chain.pre_gain_1.gain_db", 0xF1E1),
            fallback=0.0,
        )
        self.assertAlmostEqual(compiled_val, py_direct, delta=1e-6)
        self.assertIsInstance(ts_val, (int, float))


if __name__ == "__main__":
    unittest.main()
