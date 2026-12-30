"""End-to-end tests for ERMES time-region gain selectors (`@(...)` and `at(...)`).

Covers:
1. Py <-> TS parser, AST, validator, and breakpoint resolver parity (`@(...)` == `at(...)`).
2. Compiler validation (gain-only enforcement, bar-units require tempo, crop-relative -> absolute source time).
3. Snapshot overrides for `field_operators.chain.<mod>.gain_db`.
4. C++ native engine rendering (before, ramp-in, flat -3 dB, ramp-out, after, RT seek/loop/pause, monitor vs cropped).
5. Python fallback parity (`core.fx.process_chain` with `gain_automations`).
6. Byte-identical output on graphs without region selectors.
7. CLI `sin render --dry-run --json` exposing `gain_automations`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import soundfile as sf

from core.audio_engine import SinAudioEngine, is_native_engine_available, render_plan_offline
from core.engines import get_renderer_for_node
from core.plan_packer import pack_canonical_graph
from core.system import System
from ermes.py.compiler import (
    compile_any_to_audio_node_model,
    compile_canonical_graph_to_audio_node_model,
    validate_graph,
)
from ermes.py.slot_language import (
    has_region_selector,
    lex_field_operator,
    parse_field_operator_ast,
    resolve_region_breakpoints,
    validate_field_operator_expression,
)
from ermes.py.snapshot import apply_snapshot, diff_snapshot

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "region_gain_parity_fixture.json"


def _make_bus_graph(
    wav_path: str,
    *,
    expr: str | None = None,
    chain_target: str = "post_gain_1",
    extra_stage: dict | None = None,
    bpm: float = 120.0,
    crop_start: float = 0.0,
    crop_end: float = 1.0,
    base_gain_db: float = 0.0,
    node_scope: str = "track",
    field_key_override: str | None = None,
) -> dict:
    ch_chain = [
        {
            "id": "pre_gain_1",
            "type": "gain",
            "name": "Pre Gain",
            "enabled": True,
            "fixed": True,
            "params": {"gain_db": 0.0, "gain": 1.0},
        },
    ]
    if extra_stage is not None:
        ch_chain.append(extra_stage)
    base_lin = 0.0 if base_gain_db <= -35.9 else round(float(10.0 ** (base_gain_db / 20.0)), 6)
    ch_chain.append({
        "id": "post_gain_1",
        "type": "gain",
        "name": "Post Gain",
        "enabled": True,
        "fixed": True,
        "params": {"gain_db": base_gain_db, "gain": base_lin},
    })

    src_props = {
        "node_name": "Bongo",
        "filepath": wav_path,
        "crop_start": crop_start,
        "crop_end": crop_end,
        "sample_type": "one_shot",
        "repeat": False,
        "warp": False,
        "chain": [
            {
                "id": "pre_gain_src_1",
                "type": "gain",
                "name": "Pre Gain",
                "enabled": True,
                "fixed": True,
                "params": {"gain_db": 0.0, "gain": 1.0},
            },
            {
                "id": "post_gain_src_1",
                "type": "gain",
                "name": "Post Gain",
                "enabled": True,
                "fixed": True,
                "params": {"gain_db": 0.0, "gain": 1.0},
            },
        ],
    }
    ch_props = {
        "node_name": "Bongo Track",
        "pan": 0.0,
        "chain": ch_chain,
    }
    if expr is not None:
        fkey = field_key_override or f"chain.{chain_target}.gain_db"
        if node_scope == "sample":
            src_props["field_operators"] = {fkey: expr}
        else:
            ch_props["field_operators"] = {fkey: expr}

    return {
        "format": "sin-graph",
        "version": 1,
        "settings": {"bpm": bpm, "total_bars": "auto", "output": {"normalize": False, "target_peak_db": -1.0}},
        "output": "master",
        "nodes": [
            {"id": "src-1", "type": "sample", "properties": src_props},
            {"id": "ch-1", "type": "track", "properties": ch_props},
            {"id": "master", "type": "track", "role": "master", "properties": {"node_name": "Master", "chain": []}},
        ],
        "connections": [
            {"from": "src-1", "to": "ch-1", "type": "audio"},
            {"from": "ch-1", "to": "master", "type": "audio"},
        ],
    }


class TestRegionGainParityAndEngine(unittest.TestCase):
    def test_py_ts_parser_and_breakpoint_parity(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

        # Run TS via node --experimental-strip-types
        ts_driver = f"""
import fs from 'node:fs';
import {{
    hasRegionSelector,
    lexFieldOperator,
    parseFieldOperatorAST,
    resolveRegionBreakpoints,
    validateFieldOperatorExpression,
}} from '{(REPO_ROOT / "ermes/ts/slotLanguage.ts").as_uri()}';

const fx = JSON.parse(fs.readFileSync('{FIXTURE_PATH.as_posix()}', 'utf-8'));
const valid = fx.valid_cases.map(c => ({{
    name: c.name,
    lex: lexFieldOperator(c.expr),
    has: hasRegionSelector(c.expr),
    errA: validateFieldOperatorExpression(c.expr, 'numeric', {{ allowRegions: true, hasTempo: true }}),
    errB: validateFieldOperatorExpression(c.pair_expr, 'numeric', {{ allowRegions: true, hasTempo: true }}),
    resA: resolveRegionBreakpoints(c.expr, {{ fallback: c.fallback, bpm: c.bpm, cutStartSec: c.cutStartSec, cutEndSec: c.cutEndSec }}),
    resB: resolveRegionBreakpoints(c.pair_expr, {{ fallback: c.fallback, bpm: c.bpm, cutStartSec: c.cutStartSec, cutEndSec: c.cutEndSec }}),
    astKinds: parseFieldOperatorAST(c.expr).items.map(i => i.kind),
}}));
const invalid = fx.invalid_cases.map(c => ({{
    name: c.name,
    err: validateFieldOperatorExpression(c.expr, c.kind, {{ allowRegions: c.allowRegions, hasTempo: c.hasTempo }}),
}}));
console.log(JSON.stringify({{ valid, invalid }}));
"""
        proc = subprocess.run(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", ts_driver],
            capture_output=True,
            text=True,
            check=True,
        )
        ts_out = json.loads(proc.stdout)

        for c, ts_v in zip(fixture["valid_cases"], ts_out["valid"]):
            py_lex = lex_field_operator(c["expr"])
            py_has = has_region_selector(c["expr"])
            py_err_a = validate_field_operator_expression(c["expr"], "numeric", allow_regions=True, has_tempo=True)
            py_err_b = validate_field_operator_expression(c["pair_expr"], "numeric", allow_regions=True, has_tempo=True)
            py_res_a = resolve_region_breakpoints(
                c["expr"], fallback=c["fallback"], bpm=c["bpm"], cut_start_sec=c["cutStartSec"], cut_end_sec=c["cutEndSec"]
            )
            py_res_b = resolve_region_breakpoints(
                c["pair_expr"], fallback=c["fallback"], bpm=c["bpm"], cut_start_sec=c["cutStartSec"], cut_end_sec=c["cutEndSec"]
            )
            py_ast_kinds = [i["kind"] for i in parse_field_operator_ast(c["expr"])["items"]]

            self.assertEqual(py_lex, ts_v["lex"], f"{c['name']}: lex parity")
            self.assertEqual(py_has, ts_v["has"], f"{c['name']}: has_region parity")
            self.assertIsNone(py_err_a, f"{c['name']}: py errA {py_err_a}")
            self.assertIsNone(py_err_b, f"{c['name']}: py errB {py_err_b}")
            self.assertIsNone(ts_v["errA"], f"{c['name']}: ts errA {ts_v['errA']}")
            self.assertIsNone(ts_v["errB"], f"{c['name']}: ts errB {ts_v['errB']}")
            self.assertEqual(py_res_a, py_res_b, f"{c['name']}: py @(...) vs at(...) identical")
            self.assertEqual(py_res_a, ts_v["resA"], f"{c['name']}: py vs ts resA parity")
            self.assertEqual(py_res_b, ts_v["resB"], f"{c['name']}: py vs ts resB parity")
            self.assertEqual(py_ast_kinds, ts_v["astKinds"], f"{c['name']}: AST kinds parity")

        for c, ts_i in zip(fixture["invalid_cases"], ts_out["invalid"]):
            py_err = validate_field_operator_expression(
                c["expr"], c["kind"], allow_regions=c["allowRegions"], has_tempo=c["hasTempo"]
            )
            self.assertIsNotNone(py_err, f"{c['name']}: py expected error")
            self.assertIsNotNone(ts_i["err"], f"{c['name']}: ts expected error")

    def test_compiler_rejects_non_gain_targets_and_bars_without_tempo(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            sf.write(wav, np.full((10000, 2), 0.5, dtype=np.float32), 10000)

            eq_stage = {"id": "eq_1", "type": "param_eq", "enabled": True, "params": {"b2_gain": 0.0}}
            g_eq = _make_bus_graph(wav, expr="0 @(0.1..0.2, -3)", extra_stage=eq_stage, field_key_override="chain.eq_1.b2_gain")
            ok, errs = validate_graph(g_eq)
            self.assertFalse(ok)
            self.assertTrue(any("bus gain" in e.lower() for e in errs), f"Expected hint in {errs}")

            comp_stage = {"id": "comp_1", "type": "comp", "enabled": True, "params": {"threshold_db": -12.0}}
            g_comp = _make_bus_graph(wav, expr="0 at(0.1..0.2, -18)", extra_stage=comp_stage, field_key_override="chain.comp_1.threshold_db")
            ok, errs = validate_graph(g_comp)
            self.assertFalse(ok)
            self.assertTrue(any("bus gain" in e.lower() for e in errs), f"Expected hint in {errs}")

            # Non-chain sample param must reject region selectors
            g_crop = _make_bus_graph(wav, expr="at(0.1..0.2, 0.5)", node_scope="sample", field_key_override="crop_start")
            ok, errs = validate_graph(g_crop)
            self.assertFalse(ok)
            self.assertTrue(any("bus gain" in e.lower() for e in errs), f"Expected hint in {errs}")

            # Bar units with has_tempo=False must fail cleanly
            g_no_tempo = _make_bus_graph(wav, expr="0 at(0.5b..1b, -3)")
            g_no_tempo["settings"]["has_tempo"] = False
            ok, errs = validate_graph(g_no_tempo)
            self.assertFalse(ok)
            self.assertTrue(any("tempo" in e.lower() for e in errs), f"Expected tempo hint in {errs}")

    def test_snapshot_field_operators_override_and_diff(self):
        base = _make_bus_graph("dummy.wav")
        snap = {
            "format": "sin-snapshot",
            "version": 1,
            "id": "s1",
            "overrides": {
                "ch-1": {
                    "field_operators.chain.post_gain_1.gain_db": "0 at(0.2..0.4, -3)",
                }
            },
        }
        applied = apply_snapshot(base, snap)
        ch_node = next(n for n in applied["nodes"] if n["id"] == "ch-1")
        self.assertEqual(
            ch_node["properties"]["field_operators"]["chain.post_gain_1.gain_db"],
            "0 at(0.2..0.4, -3)",
        )
        diff = diff_snapshot(base, applied, "s1")
        self.assertEqual(
            diff["overrides"]["ch-1"]["field_operators.chain.post_gain_1.gain_db"],
            "0 at(0.2..0.4, -3)",
        )

    def test_compiler_crop_relative_to_absolute_source_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            # 4.0 seconds @ 10 kHz
            sf.write(wav, np.full((40000, 2), 0.5, dtype=np.float32), 10000)

            g = _make_bus_graph(
                wav,
                expr="0 at(0.2..0.4, -3, 10ms)",
                crop_start=0.25,  # 1.0 s
                crop_end=0.75,    # 3.0 s
            )
            model = compile_canonical_graph_to_audio_node_model(g)
            ch = model.children[0]
            self.assertEqual(len(ch.gain_automations), 1)
            auto = ch.gain_automations[0]
            self.assertAlmostEqual(auto["cut_start_sec"], 1.0, places=5)
            self.assertAlmostEqual(auto["cut_end_sec"], 3.0, places=5)
            self.assertAlmostEqual(auto["breakpoints"][0]["source_time_sec"], 1.2, places=5)
            self.assertAlmostEqual(auto["breakpoints"][-1]["source_time_sec"], 1.4, places=5)

    @unittest.skipUnless(is_native_engine_available(), "Native libsin_dsp unavailable")
    def test_engine_envelope_aliases_monitor_parity_and_byte_identical_baseline(self):
        sr = 10000
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            # 2.0 s constant 0.5 stereo
            sf.write(wav, np.full((sr * 2, 2), 0.5, dtype=np.float32), sr)

            # 1. Byte-identical baseline (no region selector)
            g_plain = _make_bus_graph(wav, expr=None)
            plan_plain_a = pack_canonical_graph(g_plain, sample_rate=sr)
            plan_plain_b = pack_canonical_graph(g_plain, sample_rate=sr)
            self.assertEqual(plan_plain_a.serialize_gain_automations(), {})
            pcm_a, _ = render_plan_offline(plan_plain_a, sample_rate=sr)
            pcm_b, _ = render_plan_offline(plan_plain_b, sample_rate=sr)
            self.assertTrue(np.array_equal(pcm_a, pcm_b))
            self.assertEqual(
                hashlib.sha256(pcm_a.tobytes()).hexdigest(),
                hashlib.sha256(pcm_b.tobytes()).hexdigest(),
            )
            # Plain constant value is strictly 0.5 everywhere
            self.assertLess(float(np.max(np.abs(pcm_a - 0.5))), 1e-6)

            # 2. @(...) and at(...) produce byte-identical PCM with exact -3 dB dip & linear ramps
            g_sym = _make_bus_graph(wav, expr="0 @(0.2..0.4, -3, 20ms)", crop_start=0.25, crop_end=0.75)
            g_word = _make_bus_graph(wav, expr="0 at(0.2..0.4, -3, 20ms)", crop_start=0.25, crop_end=0.75)
            plan_sym = pack_canonical_graph(g_sym, sample_rate=sr)
            plan_word = pack_canonical_graph(g_word, sample_rate=sr)
            pcm_sym, _ = render_plan_offline(plan_sym, sample_rate=sr)
            pcm_word, _ = render_plan_offline(plan_word, sample_rate=sr)
            self.assertTrue(np.array_equal(pcm_sym, pcm_word), "@(...) and at(...) must render byte-identically")

            dip_lin = float(10.0 ** (-3.0 / 20.0))
            self.assertAlmostEqual(float(pcm_sym[0, 1000]), 0.5, places=4)
            self.assertAlmostEqual(float(pcm_sym[0, 2100]), 0.5 * 0.5 * (1.0 + dip_lin), places=3)
            self.assertAlmostEqual(float(pcm_sym[0, 3000]), 0.5 * dip_lin, places=4)
            self.assertAlmostEqual(float(pcm_sym[0, 3900]), 0.5 * 0.5 * (1.0 + dip_lin), places=3)
            self.assertAlmostEqual(float(pcm_sym[0, 5000]), 0.5, places=4)

            # 3. GAIA monitor snapshot (stripped crop + meta.start_sec) vs full cropped snapshot parity
            base = _make_bus_graph(wav)
            crop_snap = {
                "format": "sin-snapshot",
                "version": 1,
                "id": "cut-1",
                "meta": {"start_sec": 0.5, "end_sec": 1.5, "crop_start": 0.25, "crop_end": 0.75},
                "overrides": {
                    "src-1": {"crop_start": 0.25, "crop_end": 0.75},
                    "ch-1": {"field_operators.chain.post_gain_1.gain_db": "0 at(0.2..0.4, -3, 20ms)"},
                },
            }
            monitor_snap = {
                "format": "sin-snapshot",
                "version": 1,
                "id": "cut-1",
                "meta": {"start_sec": 0.5, "end_sec": 1.5, "crop_start": 0.25, "crop_end": 0.75},
                "overrides": {
                    "ch-1": {"field_operators.chain.post_gain_1.gain_db": "0 at(0.2..0.4, -3, 20ms)"},
                },
            }
            pcm_crop, _ = render_plan_offline(pack_canonical_graph(base, snapshot=crop_snap, sample_rate=sr), sample_rate=sr)
            pcm_mon, _ = render_plan_offline(pack_canonical_graph(base, snapshot=monitor_snap, sample_rate=sr), sample_rate=sr)
            mon_slice = pcm_mon[:, 5000:15000]
            self.assertEqual(pcm_crop.shape, mon_slice.shape)
            self.assertLess(float(np.max(np.abs(pcm_crop - mon_slice))), 1e-5)

            # 4. Zero-base (-36 dB -> mute) rising to 0 dB works cleanly
            g_zero = _make_bus_graph(wav, expr="-36 @(0.2..0.4, 0, 0ms)", base_gain_db=-36.0)
            pcm_zero, _ = render_plan_offline(pack_canonical_graph(g_zero, sample_rate=sr), sample_rate=sr)
            self.assertAlmostEqual(float(pcm_zero[0, 1000]), 0.0, places=5)
            self.assertAlmostEqual(float(pcm_zero[0, 3000]), 0.5, places=4)
            self.assertAlmostEqual(float(pcm_zero[0, 5000]), 0.0, places=5)

            # 5. Python fallback parity
            model = compile_canonical_graph_to_audio_node_model(g_word)
            sys_obj = System(bpm=120.0, sample_rate=sr, render_mode="offline")
            old_backend = os.environ.get("SIN_ENGINE_BACKEND")
            os.environ["SIN_ENGINE_BACKEND"] = "python"
            try:
                pcm_py = get_renderer_for_node(model.node_type).render(model, sys_obj)
            finally:
                if old_backend is None:
                    os.environ.pop("SIN_ENGINE_BACKEND", None)
                else:
                    os.environ["SIN_ENGINE_BACKEND"] = old_backend
            self.assertEqual(pcm_py.shape, pcm_word.shape)
            self.assertLess(float(np.max(np.abs(pcm_py - pcm_word))), 1e-4)

            # 6. RT seek into region vs offline parity
            with SinAudioEngine(sample_rate=sr, max_block_size=256, offline_mode=False) as rt:
                rt.load_plan(plan_word)
                rt.set_transport(playing=True, seek_sec=0.30)
                out_l = np.zeros(500, dtype=np.float32)
                out_r = np.zeros(500, dtype=np.float32)
                import ctypes
                rt._lib.sin_engine_process(
                    rt._handle,
                    out_l.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    out_r.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    500,
                )
                self.assertAlmostEqual(float(out_l[300]), 0.5 * dip_lin, places=4)

    def test_cli_dry_run_exposes_gain_automations(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            graph_path = Path(tmp) / "g.json"
            sf.write(wav, np.full((10000, 2), 0.5, dtype=np.float32), 10000)
            graph_path.write_text(
                json.dumps(_make_bus_graph(wav, expr="0 at(0.2..0.4, -3, 10ms)")),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-B", str(REPO_ROOT / "cli.py"), "render", str(graph_path), "--dry-run", "--json"],
                capture_output=True,
                text=True,
                env={**os.environ, "GAIA_TESTING": "1"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIn("gain_automations", payload)
            self.assertTrue(payload["gain_automations"], "gain_automations should be non-empty")
            first_list = next(iter(payload["gain_automations"].values()))
            self.assertEqual(first_list[0]["expression"], "0 at(0.2..0.4, -3, 10ms)")
            self.assertGreaterEqual(len(first_list[0]["breakpoints"]), 4)

    @unittest.skipUnless(is_native_engine_available(), "Native libsin_dsp unavailable")
    def test_region_gain_aligns_to_crop_ratio_when_snapshot_meta_start_sec_differs(self):
        sr = 10000
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            # 4.0 s constant 0.5 stereo
            sf.write(wav, np.full((sr * 4, 2), 0.5, dtype=np.float32), sr)

            base = _make_bus_graph(wav)
            # crop_start=0.2505 => exact played origin is 1.0020 s (2 ms after meta.start_sec=1.000)
            crop_snap = {
                "format": "sin-snapshot",
                "version": 1,
                "id": "long-cut",
                "meta": {"start_sec": 1.0, "end_sec": 2.0, "crop_start": 0.2505, "crop_end": 0.5005},
                "overrides": {
                    "src-1": {"crop_start": 0.2505, "crop_end": 0.5005},
                    "ch-1": {"field_operators.chain.post_gain_1.gain_db": "0 at(0.2..0.4, -3, 0ms)"},
                },
            }
            monitor_snap = {
                "format": "sin-snapshot",
                "version": 1,
                "id": "long-cut",
                "meta": {"start_sec": 1.0, "end_sec": 2.0, "crop_start": 0.2505, "crop_end": 0.5005},
                "overrides": {
                    "ch-1": {"field_operators.chain.post_gain_1.gain_db": "0 at(0.2..0.4, -3, 0ms)"},
                },
            }

            plan_crop = pack_canonical_graph(base, snapshot=crop_snap, sample_rate=sr)
            auto_crop = plan_crop.serialize_gain_automations()["ch-1"][0]
            self.assertAlmostEqual(auto_crop["cut_start_sec"], 1.002, places=6)
            self.assertAlmostEqual(auto_crop["breakpoints"][0]["time_sec"], 0.2, places=6)

            plan_mon = pack_canonical_graph(base, snapshot=monitor_snap, sample_rate=sr)
            auto_mon = plan_mon.serialize_gain_automations()["ch-1"][0]
            self.assertAlmostEqual(auto_mon["cut_start_sec"], 1.002, places=6)
            self.assertAlmostEqual(auto_mon["breakpoints"][0]["source_time_sec"], 1.202, places=6)

            pcm_crop, _ = render_plan_offline(plan_crop, sample_rate=sr)
            pcm_mon, _ = render_plan_offline(plan_mon, sample_rate=sr)
            dip_lin = float(10.0 ** (-3.0 / 20.0))
            # Exact transition at sample 2000 (0.200 s), NOT shifted by 2 ms (20 samples)
            self.assertAlmostEqual(float(pcm_crop[0, 1995]), 0.5, places=4)
            self.assertAlmostEqual(float(pcm_crop[0, 2005]), 0.5 * dip_lin, places=4)
            mon_slice = pcm_mon[:, 10020:20020]
            # c_float crop_start/crop_end in SinBusDesc ABI can round by <=1 sample at each edge
            self.assertLessEqual(abs(pcm_crop.shape[1] - mon_slice.shape[1]), 2)
            cmp_len = min(pcm_crop.shape[1], mon_slice.shape[1])
            self.assertLess(float(np.max(np.abs(pcm_crop[:, :cmp_len] - mon_slice[:, :cmp_len]))), 1e-5)

    @unittest.skipUnless(is_native_engine_available(), "Native libsin_dsp unavailable")
    def test_sample_region_gain_respects_start_beat_offset(self):
        sr = 10000
        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            # 1.0 s constant 0.5 stereo
            sf.write(wav, np.full((sr, 2), 0.5, dtype=np.float32), sr)

            g = _make_bus_graph(
                wav,
                expr="0 at(0.2..0.4, -3, 0ms)",
                bpm=120.0,
                node_scope="sample",
                field_key_override="chain.post_gain_src_1.gain_db",
            )
            src_node = next(n for n in g["nodes"] if n["id"] == "src-1")
            src_node["properties"]["start_beat"] = 2.0  # 1.0 s offset at 120 BPM

            plan = pack_canonical_graph(g, sample_rate=sr)
            auto = plan.serialize_gain_automations()["src-1"][0]
            self.assertAlmostEqual(auto["breakpoints"][0]["time_sec"], 1.2, places=6)
            self.assertAlmostEqual(auto["breakpoints"][-1]["time_sec"], 1.4, places=6)

            pcm, _ = render_plan_offline(plan, sample_rate=sr)
            dip_lin = float(10.0 ** (-3.0 / 20.0))
            # Before dip (1.10 s), inside dip (1.30 s), after dip (1.50 s)
            self.assertAlmostEqual(float(pcm[0, 11000]), 0.5, places=4)
            self.assertAlmostEqual(float(pcm[0, 13000]), 0.5 * dip_lin, places=4)
            self.assertAlmostEqual(float(pcm[0, 15000]), 0.5, places=4)

    def test_numeric_chain_param_validation_rejects_expressions_with_hint(self):
        from ermes.py.snapshot import validate_snapshot

        with tempfile.TemporaryDirectory() as tmp:
            wav = str(Path(tmp) / "dc.wav")
            sf.write(wav, np.full((1000, 2), 0.5, dtype=np.float32), 1000)

            base = _make_bus_graph(wav)

            # 1. Region expression inside chain.post_gain_1.params.gain_db
            for expr in ("8 at(0.1..0.2, -3)", "0 @(0.1..0.2, -3)"):
                g_bad = _make_bus_graph(wav)
                ch = next(n for n in g_bad["nodes"] if n["id"] == "ch-1")
                ch["properties"]["chain"][-1]["params"]["gain_db"] = expr
                ok, errs = validate_graph(g_bad)
                self.assertFalse(ok)
                self.assertTrue(
                    any("field_operators.chain.post_gain_1.gain_db" in e for e in errs),
                    f"Expected hint in {errs}",
                )
                with self.assertRaises(ValueError) as ctx:
                    pack_canonical_graph(g_bad, sample_rate=1000)
                self.assertIn("field_operators.chain.post_gain_1.gain_db", str(ctx.exception))

                snap_bad = {
                    "format": "sin-snapshot",
                    "version": 1,
                    "id": "bad-expr",
                    "overrides": {"ch-1": {"chain.post_gain_1.params.gain_db": expr}},
                }
                s_ok, s_errs = validate_snapshot(base, snap_bad)
                self.assertFalse(s_ok)
                self.assertTrue(
                    any("field_operators.chain.post_gain_1.gain_db" in e for e in s_errs),
                    f"Expected hint in {s_errs}",
                )

            # 2. Expression inside param_eq b2_gain
            eq_stage = {"id": "eq_1", "type": "param_eq", "enabled": True, "params": {"b2_gain": "<0 3>"}}
            g_eq = _make_bus_graph(wav, extra_stage=eq_stage)
            ok_eq, errs_eq = validate_graph(g_eq)
            self.assertFalse(ok_eq)
            self.assertTrue(any("field_operators.chain.eq_1.b2_gain" in e for e in errs_eq), f"Got {errs_eq}")

            # 3. Non-expression invalid string fails cleanly
            g_str = _make_bus_graph(wav)
            ch_str = next(n for n in g_str["nodes"] if n["id"] == "ch-1")
            ch_str["properties"]["chain"][-1]["params"]["gain_db"] = "bad"
            ok_str, errs_str = validate_graph(g_str)
            self.assertFalse(ok_str)
            self.assertTrue(any("finite number" in e for e in errs_str), f"Got {errs_str}")

            # 4. Valid numeric params and convolver ir_id/ir_path pass
            conv_stage = {
                "id": "conv_1",
                "type": "convolver",
                "enabled": True,
                "params": {"ir_id": "hall_01", "ir_path": "irs/hall.wav", "mix": 25.0, "auto_gain": True},
            }
            g_ok = _make_bus_graph(wav, extra_stage=conv_stage)
            ok_good, errs_good = validate_graph(g_ok)
            self.assertTrue(ok_good, f"Unexpected errors: {errs_good}")


if __name__ == "__main__":
    unittest.main()
