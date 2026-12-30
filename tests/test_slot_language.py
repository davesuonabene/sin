"""Unit tests for the TouchDesigner-style multi-slot pseudo-language, PRNG, and multi-slot DSP."""

from __future__ import annotations

import os
import tempfile
import unittest
import numpy as np
import soundfile as sf

from ermes.py.slot_language import (
    hash_seed,
    mulberry32,
    wrap_slot_index,
    resolve_step_slots,
    resolve_cycle_seeds,
    resolve_modifier_slot_seeds,
    roll_seed_expression,
    get_pool_permutation_order,
    permute_pool_items,
    evaluate_numeric_field_operator,
    resolve_pool_item_by_query,
    resolve_section_slot,
)
from ermes.py.compiler import compile_canonical_graph_to_audio_node_model
from core.audio_object import (
    AudioObject,
    SampleObject,
    SequenceObject,
    ArrangementObject,
)
from core.system import System
from core.dag_cache import DagNodeCache


class TestSlotLanguageAndMultiSlotDsp(unittest.TestCase):
    def test_prng_determinism(self):
        seed_a = hash_seed(42, 0, 1)
        seed_b = hash_seed(42, 0, 1)
        self.assertEqual(seed_a, seed_b)

        gen_a = mulberry32(seed_a)
        gen_b = mulberry32(seed_b)
        seq_a = [gen_a() for _ in range(10)]
        seq_b = [gen_b() for _ in range(10)]
        self.assertEqual(seq_a, seq_b)
        for val in seq_a:
            self.assertGreaterEqual(val, 0.0)
            self.assertLess(val, 1.0)

    def test_wrap_slot_index(self):
        self.assertEqual(wrap_slot_index(0, 1), 0)
        self.assertEqual(wrap_slot_index(5, 1), 0)
        self.assertEqual(wrap_slot_index(0, 2), 0)
        self.assertEqual(wrap_slot_index(1, 2), 1)
        self.assertEqual(wrap_slot_index(2, 2), 0)
        self.assertEqual(wrap_slot_index(3, 2), 1)

    def test_resolve_step_slots_patterns_and_modulo(self):
        # Single slot repeats across all 16 steps
        slots_single = resolve_step_slots("1", 16, 2, 42)
        self.assertEqual(slots_single, [1] * 16)

        # Overflow wraps modulo upstream slot count (1 % 1 == 0)
        slots_overflow = resolve_step_slots("1", 8, 1, 42)
        self.assertEqual(slots_overflow, [0] * 8)

        # Whitespace-separated sequence loops across 8 steps
        slots_loop = resolve_step_slots("0 1", 8, 2, 42)
        self.assertEqual(slots_loop, [0, 1, 0, 1, 0, 1, 0, 1])

        # Multi-token pattern with modulo wrap
        slots_pattern = resolve_step_slots("0 0 1 2", 8, 2, 42)
        self.assertEqual(slots_pattern, [0, 0, 1, 0, 0, 0, 1, 0])

        # 'rand' produces deterministic slots for a given seed
        rand_a = resolve_step_slots("rand", 16, 3, 42)
        rand_b = resolve_step_slots("rand", 16, 3, 42)
        self.assertEqual(rand_a, rand_b)
        self.assertTrue(all(0 <= idx < 3 for idx in rand_a))

    def test_resolve_cycle_and_modifier_seeds(self):
        # Single seed repeats across cycles, derives distinct per-slot modifier seeds
        cycles_fixed = resolve_cycle_seeds("42", 4, 1)
        self.assertEqual(cycles_fixed, [42, 42, 42, 42])

        mod_slots = resolve_modifier_slot_seeds("42", 3, 1)
        self.assertEqual(len(mod_slots), 3)
        self.assertEqual(mod_slots[0], 42)
        self.assertNotEqual(mod_slots[0], mod_slots[1])

        # Multi-seed sequence cycles deterministically
        cycles_seq = resolve_cycle_seeds("42 108", 4, 1)
        self.assertEqual(cycles_seq, [42, 108, 42, 108])

        mod_seq = resolve_modifier_slot_seeds("42 108", 4, 1)
        self.assertEqual(mod_seq, [42, 108, 42, 108])

        # 'rand' produces distinct deterministic seeds per cycle
        cycles_rand = resolve_cycle_seeds("rand", 4, 1)
        self.assertEqual(len(set(cycles_rand)), 4)

    def test_roll_seed_expression(self):
        self.assertEqual(roll_seed_expression("rand"), "rand")
        rolled_single = roll_seed_expression("42")
        self.assertTrue(rolled_single.isdigit())
        self.assertNotEqual(rolled_single, "42")

        rolled_pair = roll_seed_expression("42 108")
        parts = rolled_pair.split(" ")
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(p.isdigit() for p in parts))

    def test_dag_cache_slot_isolation(self):
        cache = DagNodeCache()
        audio_0 = np.ones((1, 100), dtype=np.float32) * 0.25
        audio_1 = np.ones((1, 100), dtype=np.float32) * 0.75
        cache.store(10, "sig_a", audio_0, slot=0)
        cache.store(10, "sig_a", audio_1, slot=1)

        got_0 = cache.get(10, "sig_a", slot=0)
        got_1 = cache.get(10, "sig_a", slot=1)
        self.assertIsNotNone(got_0)
        self.assertIsNotNone(got_1)
        self.assertAlmostEqual(float(got_0[0, 0]), 0.25)
        self.assertAlmostEqual(float(got_1[0, 0]), 0.75)

        cache.invalidate_downstream(10)
        self.assertIsNone(cache.get(10, "sig_a", slot=0))
        self.assertIsNone(cache.get(10, "sig_a", slot=1))

    def test_multi_slot_sample_sequence_and_arrangement_dsp(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")

        with tempfile.TemporaryDirectory() as tmpdir:
            path_a = os.path.join(tmpdir, "slot_a.wav")
            path_b = os.path.join(tmpdir, "slot_b.wav")
            # Slot 0 has amplitude +0.2, Slot 1 has amplitude +0.8
            sf.write(path_a, np.full((sr, 1), 0.2, dtype=np.float32), sr)
            sf.write(path_b, np.full((sr, 1), 0.8, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=path_a,
                sample_type="one_shot",
                slots=[
                    {"index": 0, "filepath": path_a, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": path_b, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=1,
            )

            buf_0 = sample_obj.render_slot(0, system)
            buf_1 = sample_obj.render_slot(1, system)
            self.assertGreater(float(np.max(np.abs(buf_1))), float(np.max(np.abs(buf_0))) * 2.0)

            # Sequence with 2 slots:
            # Sequence Slot 0 triggers Sample Slot 0 on beat 0
            # Sequence Slot 1 triggers Sample Slot 1 on beat 0
            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=1.0,
                sample_slot="0",
                slots=[
                    {"index": 0, "sequence": [1, 0, 0, 0], "sample_slot": "0", "step_length": 1.0},
                    {"index": 1, "sequence": [1, 0, 0, 0], "sample_slot": "1", "step_length": 1.0},
                ],
                node_id=2,
            )
            seq_obj.add_child(sample_obj, 0.0)

            # Arrangement with 2 sections across 2 bars:
            # Section 0 (bar 0..1) selects Sequence Slot 0
            # Section 1 (bar 1..2) selects Sequence Slot 1
            arr_obj = ArrangementObject(
                total_bars=2.0,
                section_points=[1.0],
                section_slots=[0, 1],
                node_id=3,
            )
            arr_obj.add_child(seq_obj, 0.0)

            rendered = arr_obj.render(system)
            flat_rendered = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            bar_samples = int(4 * (60.0 / 120.0) * sr)
            peak_bar_0 = float(np.max(np.abs(flat_rendered[:bar_samples // 4])))
            peak_bar_1 = float(np.max(np.abs(flat_rendered[bar_samples:bar_samples + bar_samples // 4])))
            self.assertGreater(peak_bar_1, peak_bar_0 * 2.0)

    def test_compiler_resolves_slots_and_random_modulations(self):
        doc = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 4.0, "key": "C"},
            "output": "seq1",
            "nodes": [
                {
                    "id": "kick",
                    "type": "sample",
                    "name": "Kick",
                    "properties": {
                        "filepath": "kick0.wav",
                        "slots": [
                            {"index": 0, "filepath": "kick0.wav"},
                            {"index": 1, "filepath": "kick1.wav"},
                        ],
                    },
                },
                {
                    "id": "seq1",
                    "type": "sequence",
                    "name": "Seq",
                    "properties": {
                        "sample_slot": "0 1",
                        "seed": "42 108",
                        "sequence": [1, 0, 1, 0],
                        "slots": [
                            {"index": 0, "sequence": [1, 0, 1, 0]},
                            {"index": 1, "sequence": [1, 1, 1, 1]},
                        ],
                    },
                },
                {
                    "id": "rnd1",
                    "type": "random",
                    "name": "Rnd",
                    "properties": {
                        "seed": "42 108",
                        "destinations": [
                            {
                                "id": "d1",
                                "paramKey": "velocity",
                                "paramLabel": "Velocity",
                                "minPercent": -50,
                                "maxPercent": 0,
                                "baseValue": 1.0,
                                "enabled": True,
                            }
                        ],
                    },
                },
            ],
            "connections": [
                {"from": "kick", "to": "seq1", "type": "audio"},
            ],
            "attachments": [
                {"owner": "seq1", "modifier": "rnd1", "type": "random"},
            ],
        }
        compiled = compile_canonical_graph_to_audio_node_model(doc)
        self.assertEqual(compiled.step_slots[:4], [0, 1, 0, 1])
        self.assertEqual(compiled.cycle_seeds[:2], [42, 108])
        # Slot 0 and Slot 1 of Sequence should have distinct modulated velocities from seeds 42 and 108
        vel_slot_0 = [s["velocity"] for s in compiled.slots[0]["step_parameters"]]
        vel_slot_1 = [s["velocity"] for s in compiled.slots[1]["step_parameters"]]
        self.assertNotEqual(vel_slot_0, vel_slot_1)

    def test_item_pool_handles_string_and_rand_seeds_and_sample_manifest_preserves_slot_0(self):
        from core.audio_object import ItemPoolObject

        pool = ItemPoolObject(
            selected_items=[
                {"id": 1, "filepath": "a.wav"},
                {"id": 2, "filepath": "b.wav"},
                {"id": 3, "filepath": "c.wav"},
            ],
            playback_mode="Sequential",
            seed="rand",
        )
        first_pick = pool.getNextSample(advance=True)
        second_pick = pool.getNextSample(advance=True)
        self.assertIn(first_pick, {"a.wav", "b.wav", "c.wav"})
        self.assertIn(second_pick, {"a.wav", "b.wav", "c.wav"})
        self.assertNotEqual(first_pick, second_pick)

        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            path_a = os.path.join(tmpdir, "slot_a.wav")
            path_b = os.path.join(tmpdir, "slot_b.wav")
            sf.write(path_a, np.full((sr // 10, 1), 0.25, dtype=np.float32), sr)
            sf.write(path_b, np.full((sr // 10, 1), 0.75, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=path_a,
                sample_type="one_shot",
                slots=[
                    {"slot": 0, "filepath": path_a, "crop_start": 0.0, "crop_end": 1.0},
                    {"slot": 1, "filepath": path_b, "crop_start": 0.0, "crop_end": 1.0},
                ],
                node_id=99,
            )
            sample_obj.render_slot(1, system)
            manifest_entry = system.manifest.get("nodes", {}).get("99", {})
            self.assertEqual(manifest_entry.get("filepath"), path_a)
            self.assertTrue(manifest_entry.get("is_dynamic_pool"))

    def test_default_output_mode_and_wildcard_star_listener(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            path_a = os.path.join(tmpdir, "slot_a.wav")
            path_b = os.path.join(tmpdir, "slot_b.wav")
            sf.write(path_a, np.full((sr // 4, 1), 0.2, dtype=np.float32), sr)
            sf.write(path_b, np.full((sr // 4, 1), 0.8, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=path_a,
                sample_type="one_shot",
                active_slot=1,
                slots=[
                    {"index": 0, "filepath": path_a, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": path_b, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=101,
            )
            # Default render() on SampleObject outputs active_slot (1 -> 0.8 amplitude)
            direct_sample = sample_obj.render(system)
            self.assertGreater(float(np.max(np.abs(direct_sample))), 0.5)

            # SequenceObject with default sample_slot="*" listens to sample_obj.active_slot (1)
            # and its own active_slot=1 outputs slot 1 when rendered directly or under a Track/Master
            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=1.0,
                active_slot=1,
                sample_slot="*",
                slots=[
                    {"index": 0, "sequence": [0, 0, 0, 0], "sample_slot": "*", "step_length": 1.0},
                    {"index": 1, "sequence": [1, 0, 0, 0], "sample_slot": "*", "step_length": 1.0},
                ],
                node_id=102,
            )
            seq_obj.add_child(sample_obj, 0.0)
            direct_seq = seq_obj.render(system)
            self.assertGreater(float(np.max(np.abs(direct_seq))), 0.5)

            # ArrangementObject with default section_slots=["*"] listens to seq_obj.active_slot (1)
            arr_obj = ArrangementObject(
                total_bars=1.0,
                section_points=[],
                section_slots=["*"],
                node_id=103,
            )
            arr_obj.add_child(seq_obj, 0.0)
            arr_rendered = arr_obj.render(system)
            self.assertGreater(float(np.max(np.abs(arr_rendered))), 0.5)

    def test_sample_list_operator_cycles_per_sequence_step_trigger(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            path_0 = os.path.join(tmpdir, "sample_0.wav")
            path_1 = os.path.join(tmpdir, "sample_1.wav")
            sf.write(path_0, np.full((sr // 10, 1), 0.2, dtype=np.float32), sr)
            sf.write(path_1, np.full((sr // 10, 1), 0.8, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=path_0,
                sample_type="one_shot",
                pool_query="0 0 1",
                selected_items=[
                    {"id": 1, "name": "sample_0.wav", "filepath": path_0},
                    {"id": 2, "name": "sample_1.wav", "filepath": path_1},
                ],
                slots=[
                    {"index": 0, "filepath": path_0, "pool_query": "0 0 1"},
                ],
                node_id=201,
            )

            # 4 active step hits at beats 0, 1, 2, 3 -> iteration = 0, 1, 2, 3
            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0],
                step_length=0.25,
                total_bars=1.0,
                sample_slot="*",
                node_id=202,
            )
            seq_obj.add_child(sample_obj, 0.0)

            rendered = seq_obj.render(system)
            flat = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            beat_samples = int((60.0 / 120.0) * sr)

            peak_hit_0 = float(np.max(np.abs(flat[0:beat_samples // 2])))
            peak_hit_1 = float(np.max(np.abs(flat[beat_samples:beat_samples + beat_samples // 2])))
            peak_hit_2 = float(np.max(np.abs(flat[2 * beat_samples:2 * beat_samples + beat_samples // 2])))
            peak_hit_3 = float(np.max(np.abs(flat[3 * beat_samples:3 * beat_samples + beat_samples // 2])))

            # "0 0 1" across 4 triggers -> [0, 0, 1, 0] -> [0.2, 0.2, 0.8, 0.2]
            self.assertAlmostEqual(peak_hit_0, 0.2, places=2)
            self.assertAlmostEqual(peak_hit_1, 0.2, places=2)
            self.assertAlmostEqual(peak_hit_2, 0.8, places=2)
            self.assertAlmostEqual(peak_hit_3, 0.2, places=2)

            sample_events = system.manifest.get("nodes", {}).get("201", {}).get("events", [])
            self.assertEqual([e.get("iteration") for e in sample_events], [0, 1, 2, 3])
            self.assertEqual([e.get("filepath") for e in sample_events], [path_0, path_0, path_1, path_0])

    def test_sequence_list_operator_cycles_per_sequence_cycle(self):
        import json
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            path_0 = os.path.join(tmpdir, "slot_0.wav")
            path_1 = os.path.join(tmpdir, "slot_1.wav")
            sf.write(path_0, np.full((sr // 10, 1), 0.2, dtype=np.float32), sr)
            sf.write(path_1, np.full((sr // 10, 1), 0.8, dtype=np.float32), sr)

            seq_file_0 = os.path.join(tmpdir, "seq_0.seq")
            seq_file_1 = os.path.join(tmpdir, "seq_1.seq")
            with open(seq_file_0, "w", encoding="utf-8") as f:
                json.dump({"sequence": [1, 0, 0, 0]}, f)
            with open(seq_file_1, "w", encoding="utf-8") as f:
                json.dump({"sequence": [1, 0, 1, 0]}, f)

            sample_obj = SampleObject(
                filepath=path_0,
                sample_type="one_shot",
                slots=[
                    {"index": 0, "filepath": path_0, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": path_1, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=301,
            )

            # 4 sequence cycles (1 bar each across total_bars=4.0)
            # Both pool_query ("0 0 0 1") and sample_slot ("0 0 0 1") cycle per sequence cycle!
            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=4.0,
                sample_slot="0 0 0 1",
                pool_query="0 0 0 1",
                selected_items=[
                    {"id": 10, "name": "seq_0.seq", "filepath": seq_file_0},
                    {"id": 20, "name": "seq_1.seq", "filepath": seq_file_1},
                ],
                field_operators={"sample_slot": "0 0 0 1"},
                slots=[
                    {
                        "index": 0,
                        "sequence": [1, 0, 0, 0],
                        "sample_slot": "0 0 0 1",
                        "step_length": 1.0,
                        "pool_query": "0 0 0 1",
                        "field_operators": {"sample_slot": "0 0 0 1"},
                    }
                ],
                node_id=302,
            )
            seq_obj.add_child(sample_obj, 0.0)

            rendered = seq_obj.render(system)
            flat = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            bar_samples = int(4 * (60.0 / 120.0) * sr)

            peak_bar_0 = float(np.max(np.abs(flat[0:bar_samples // 4])))
            peak_bar_1 = float(np.max(np.abs(flat[bar_samples:bar_samples + bar_samples // 4])))
            peak_bar_2 = float(np.max(np.abs(flat[2 * bar_samples:2 * bar_samples + bar_samples // 4])))
            peak_bar_3 = float(np.max(np.abs(flat[3 * bar_samples:3 * bar_samples + bar_samples // 4])))

            # Bars 0, 1, 2 use sample slot 0 (0.2); Bar 3 uses sample slot 1 (0.8)
            self.assertAlmostEqual(peak_bar_0, 0.2, places=2)
            self.assertAlmostEqual(peak_bar_1, 0.2, places=2)
            self.assertAlmostEqual(peak_bar_2, 0.2, places=2)
            self.assertAlmostEqual(peak_bar_3, 0.8, places=2)

            # Bar 3 also loaded seq_1.seq ([1, 0, 1, 0]), so beat 2 of Bar 3 has a hit while beat 2 of Bar 0 is silent
            peak_bar_0_beat_2 = float(np.max(np.abs(flat[bar_samples // 2:bar_samples // 2 + bar_samples // 4])))
            peak_bar_3_beat_2 = float(np.max(np.abs(flat[3 * bar_samples + bar_samples // 2:3 * bar_samples + bar_samples // 2 + bar_samples // 4])))
            self.assertAlmostEqual(peak_bar_0_beat_2, 0.0, places=2)
            self.assertAlmostEqual(peak_bar_3_beat_2, 0.8, places=2)

            seq_events = system.manifest.get("nodes", {}).get("302", {}).get("events", [])
            self.assertEqual([e.get("iteration") for e in seq_events], [0, 1, 2, 3])
            self.assertEqual([e.get("sample_slot_resolved") for e in seq_events], [0, 0, 0, 1])

    def test_pool_permutation_and_bracketed_field_operators(self):
        items = [
            {"id": 1, "name": "kick_0.wav", "filepath": "kick_0.wav"},
            {"id": 2, "name": "kick_1.wav", "filepath": "kick_1.wav"},
            {"id": 3, "name": "kick_2.wav", "filepath": "kick_2.wav"},
            {"id": 4, "name": "kick_3.wav", "filepath": "kick_3.wav"},
        ]

        # Seed 0 -> identity permutation [0, 1, 2, 3]
        self.assertEqual(get_pool_permutation_order(4, 0, 10), [0, 1, 2, 3])
        self.assertEqual([i["id"] for i in permute_pool_items(items, 0, 10)], [1, 2, 3, 4])

        # Seed > 0 -> deterministic permutation
        perm_seed_1 = get_pool_permutation_order(4, 1, 10)
        self.assertEqual(sorted(perm_seed_1), [0, 1, 2, 3])
        self.assertEqual(get_pool_permutation_order(4, 1, 10), perm_seed_1)

        # resolve_pool_item_by_query with pool_seed=1 resolves index 0 to the first item of the permuted pool
        resolved_0 = resolve_pool_item_by_query(items, "0", slot_index=0, slot_seed=42, pool_seed=1, node_id=10)
        self.assertEqual(resolved_0["id"], items[perm_seed_1[0]]["id"])

        # Bracketed numeric field operators:
        # 1. "[0 10]" subdivides cycle_progress
        self.assertEqual(
            evaluate_numeric_field_operator("[0 10]", 0.0, 10.0, 1.0, False, 42, 1, 0, cycle_progress=0.25),
            0.0,
        )
        self.assertEqual(
            evaluate_numeric_field_operator("[0 10]", 0.0, 10.0, 1.0, False, 42, 1, 0, cycle_progress=0.75),
            10.0,
        )

        # 2. "<0 1..10>" alternates fixed 0 and random in 1..10 on sequential event_idx
        self.assertEqual(
            evaluate_numeric_field_operator("<0 1..10>", 0.0, 10.0, 1.0, False, 42, 1, 0, event_idx=0),
            0.0,
        )
        rnd_evt_1 = evaluate_numeric_field_operator("<0 1..10>", 0.0, 10.0, 1.0, False, 42, 1, 0, event_idx=1)
        self.assertGreaterEqual(rnd_evt_1, 1.0)
        self.assertEqual(
            evaluate_numeric_field_operator("<0 1..10>", 0.0, 10.0, 1.0, False, 42, 1, 0, event_idx=2),
            0.0,
        )

    def test_multi_master_hierarchical_trigger_compilation(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            path_0 = os.path.join(tmpdir, "slot_0.wav")
            path_1 = os.path.join(tmpdir, "slot_1.wav")
            sf.write(path_0, np.full((sr // 10, 1), 0.2, dtype=np.float32), sr)
            sf.write(path_1, np.full((sr // 10, 1), 0.8, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=path_0,
                sample_type="one_shot",
                slots=[
                    {"index": 0, "filepath": path_0, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": path_1, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=701,
            )

            # Sequence (1 bar) with "[0 1]" sample_slot:
            # First half of each 1-bar cycle (beats 0, 1) -> slot 0 (0.2)
            # Second half of each 1-bar cycle (beats 2, 3) -> slot 1 (0.8)
            seq_obj = SequenceObject(
                sequence=[1, 1, 1, 1],
                step_length=1.0,
                total_bars=1.0,
                global_bars=2.0,
                sample_slot="[0 1]",
                field_operators={"sample_slot": "[0 1]"},
                slots=[
                    {
                        "index": 0,
                        "sequence": [1, 1, 1, 1],
                        "sample_slot": "[0 1]",
                        "step_length": 1.0,
                        "field_operators": {"sample_slot": "[0 1]"},
                    }
                ],
                node_id=702,
            )
            seq_obj.add_child(sample_obj, 0.0)

            # Sub-Master Track (2 bars)
            sub_master = AudioObject(
                node_id=703,
                node_name="SubMaster",
                total_bars=2.0,
                global_bars=4.0,
            )
            sub_master.add_child(seq_obj, 0.0)

            # Main Master Track (4 bars) -> renders sub_master (2 bars) across 2 Global Triggers (global_idx = 0, 1)
            main_master = AudioObject(
                node_id=704,
                node_name="MainMaster",
                total_bars=4.0,
                global_bars=4.0,
            )
            main_master.add_child(sub_master, 0.0)

            rendered = main_master.render(system)
            flat = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            beat_samples = int((60.0 / 120.0) * sr)
            bar_samples = 4 * beat_samples

            # Total length is 4 bars
            self.assertEqual(flat.shape[0], 4 * bar_samples)

            # In every bar (bars 0, 1, 2, 3), beat 0 uses slot 0 (0.2) and beat 2 uses slot 1 (0.8)
            for b in range(4):
                bar_start = b * bar_samples
                peak_beat_0 = float(np.max(np.abs(flat[bar_start : bar_start + beat_samples // 2])))
                peak_beat_2 = float(np.max(np.abs(flat[bar_start + 2 * beat_samples : bar_start + 2 * beat_samples + beat_samples // 2])))
                self.assertAlmostEqual(peak_beat_0, 0.2, places=2)
                self.assertAlmostEqual(peak_beat_2, 0.8, places=2)

    def test_sample_windowed_event_reset_and_section_slot_parity(self):
        # 1. Verify resolve_section_slot uses salt 0x5107 (matching TS resolveSectionSlot)
        expected_slots = [resolve_section_slot("rand", 4, 0, section_seed=42, section_index=i) for i in range(4)]
        self.assertEqual(expected_slots, [1, 1, 2, 1])

        # 2. Verify SampleObject.render_slot resets window_event_idx when transitioning into a subdivided window "[0 <1 2>]"
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            p0 = os.path.join(tmpdir, "s0.wav")
            p1 = os.path.join(tmpdir, "s1.wav")
            p2 = os.path.join(tmpdir, "s2.wav")
            sf.write(p0, np.full((sr // 10, 1), 0.1, dtype=np.float32), sr)
            sf.write(p1, np.full((sr // 10, 1), 0.5, dtype=np.float32), sr)
            sf.write(p2, np.full((sr // 10, 1), 0.9, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                pool_query="[0 <1 2>]",
                selected_items=[
                    {"id": 1, "name": "s0.wav", "filepath": p0},
                    {"id": 2, "name": "s1.wav", "filepath": p1},
                    {"id": 3, "name": "s2.wav", "filepath": p2},
                ],
                slots=[{"index": 0, "filepath": p0, "pool_query": "[0 <1 2>]"}],
                node_id=801,
            )
            # First half of cycle (cycle_progress 0.0, 0.2, 0.4 -> 3 events in slice 0 -> all pick index 0 = p0)
            sample_obj.render_slot(0, system, iteration=0, cycle_idx=0, cycle_progress=0.0, event_idx=0)
            self.assertEqual(sample_obj._last_rendered_filepath, p0)
            sample_obj.render_slot(0, system, iteration=1, cycle_idx=0, cycle_progress=0.2, event_idx=1)
            self.assertEqual(sample_obj._last_rendered_filepath, p0)
            sample_obj.render_slot(0, system, iteration=2, cycle_idx=0, cycle_progress=0.4, event_idx=2)
            self.assertEqual(sample_obj._last_rendered_filepath, p0)
            # Second half of cycle (cycle_progress 0.6 -> first event in slice 1 -> window_event_idx resets to 0 -> picks <1 2>[0] = 1 = p1!)
            sample_obj.render_slot(0, system, iteration=3, cycle_idx=0, cycle_progress=0.6, event_idx=3)
            self.assertEqual(sample_obj._last_rendered_filepath, p1)
            sample_obj.render_slot(0, system, iteration=4, cycle_idx=0, cycle_progress=0.8, event_idx=4)
            self.assertEqual(sample_obj._last_rendered_filepath, p2)

    def test_three_level_nested_hierarchy_continuous_events_and_manifest_offsets(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            p0 = os.path.join(tmpdir, "s0.wav")
            p1 = os.path.join(tmpdir, "s1.wav")
            p2 = os.path.join(tmpdir, "s2.wav")
            sf.write(p0, np.full((sr // 10, 1), 0.1, dtype=np.float32), sr)
            sf.write(p1, np.full((sr // 10, 1), 0.5, dtype=np.float32), sr)
            sf.write(p2, np.full((sr // 10, 1), 0.9, dtype=np.float32), sr)

            # 3-slot Sample -> 1 hit/bar Sequence ("<0 1 2>") -> SubTrack A (2 bars) -> SubTrack B (4 bars) -> Master (8 bars)
            sample_obj = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                slots=[
                    {"index": 0, "filepath": p0, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": p1, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 2, "filepath": p2, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=901,
            )

            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=2.0,
                wrapper_bars=2.0,
                sample_slot="<0 1 2>",
                field_operators={"sample_slot": "<0 1 2>"},
                slots=[
                    {
                        "index": 0,
                        "sequence": [1, 0, 0, 0],
                        "sample_slot": "<0 1 2>",
                        "step_length": 1.0,
                        "field_operators": {"sample_slot": "<0 1 2>"},
                    }
                ],
                node_id=902,
            )
            seq_obj.add_child(sample_obj, 0.0)

            sub_track_a = AudioObject(
                node_id=903,
                node_name="SubTrackA",
                total_bars=2.0,
                wrapper_bars=4.0,
            )
            sub_track_a.add_child(seq_obj, 0.0)

            sub_track_b = AudioObject(
                node_id=904,
                node_name="SubTrackB",
                total_bars=4.0,
                wrapper_bars=8.0,
            )
            sub_track_b.add_child(sub_track_a, 0.0)

            master_track = AudioObject(
                node_id=905,
                node_name="MasterTrack",
                total_bars=8.0,
                wrapper_bars=8.0,
            )
            master_track.add_child(sub_track_b, 0.0)

            rendered = master_track.render(system)
            flat = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            bar_samples = int(4 * (60.0 / 120.0) * sr)
            self.assertEqual(flat.shape[0], 8 * bar_samples)

            # Across 8 bars (1 hit per bar), "<0 1 2>" must advance continuously:
            # Bar 0..7 slots -> [0, 1, 2, 0, 1, 2, 0, 1] -> peaks [0.1, 0.5, 0.9, 0.1, 0.5, 0.9, 0.1, 0.5]
            expected_peaks = [0.1, 0.5, 0.9, 0.1, 0.5, 0.9, 0.1, 0.5]
            for b, exp_peak in enumerate(expected_peaks):
                bar_start = b * bar_samples
                peak = float(np.max(np.abs(flat[bar_start : bar_start + bar_samples // 4])))
                self.assertAlmostEqual(peak, exp_peak, places=2)

            # Verify manifest events are recorded with time-shifted timestamps across all 8 bars (16.0s at 120 BPM)
            seq_events = system.manifest.get("nodes", {}).get("902", {}).get("events", [])
            self.assertEqual(len(seq_events), 8)
            self.assertEqual([e.get("iteration") for e in seq_events], [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual([e.get("sample_slot_resolved") for e in seq_events], [0, 1, 2, 0, 1, 2, 0, 1])
            self.assertEqual([e.get("time") for e in seq_events], [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0])

            sub_a_events = system.manifest.get("nodes", {}).get("903", {}).get("events", [])
            self.assertEqual([e.get("time") for e in sub_a_events], [0.0, 4.0, 8.0, 12.0])
            self.assertEqual([e.get("iteration") for e in sub_a_events], [0, 1, 2, 3])

            sub_b_events = system.manifest.get("nodes", {}).get("904", {}).get("events", [])
            self.assertEqual([e.get("time") for e in sub_b_events], [0.0, 8.0])
            self.assertEqual([e.get("iteration") for e in sub_b_events], [0, 1])

    def test_arrangement_wrapper_progress_and_continuous_sequence_events(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            p0 = os.path.join(tmpdir, "s0.wav")
            p1 = os.path.join(tmpdir, "s1.wav")
            sf.write(p0, np.full((sr // 10, 1), 0.2, dtype=np.float32), sr)
            sf.write(p1, np.full((sr // 10, 1), 0.8, dtype=np.float32), sr)

            sample_obj = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                slots=[
                    {"index": 0, "filepath": p0, "sample_start": 0.0, "sample_end": 1.0},
                    {"index": 1, "filepath": p1, "sample_start": 0.0, "sample_end": 1.0},
                ],
                node_id=951,
            )

            # 1-bar Sequence with unbracketed "0 1" (wrapper-scoped) inside a 4-bar Arrangement:
            # First half of Arrangement (bars 0, 1) -> slot 0 (0.2)
            # Second half of Arrangement (bars 2, 3) -> slot 1 (0.8)
            seq_obj = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=1.0,
                sample_slot="0 1",
                field_operators={"sample_slot": "0 1"},
                slots=[
                    {
                        "index": 0,
                        "sequence": [1, 0, 0, 0],
                        "sample_slot": "0 1",
                        "step_length": 1.0,
                        "field_operators": {"sample_slot": "0 1"},
                    }
                ],
                node_id=952,
            )
            seq_obj.add_child(sample_obj, 0.0)

            arr_obj = ArrangementObject(
                total_bars=4.0,
                section_points=[],
                section_slots=["*"],
                node_id=953,
            )
            arr_obj.add_child(seq_obj, 0.0)

            rendered = arr_obj.render(system)
            flat = rendered.reshape(-1) if rendered.ndim == 1 else np.max(np.abs(rendered), axis=0)
            bar_samples = int(4 * (60.0 / 120.0) * sr)
            peaks = [
                float(np.max(np.abs(flat[b * bar_samples : b * bar_samples + bar_samples // 4])))
                for b in range(4)
            ]
            self.assertAlmostEqual(peaks[0], 0.2, places=2)
            self.assertAlmostEqual(peaks[1], 0.2, places=2)
            self.assertAlmostEqual(peaks[2], 0.8, places=2)
            self.assertAlmostEqual(peaks[3], 0.8, places=2)

    def test_is_calculated_pool_query_and_pool_node_id_parity_and_inline_sequence(self):
        from ermes.py.slot_language import (
            is_calculated_pool_query,
            is_field_operator_expression,
        )
        from core.plan_packer import _resolve_sample_leaf_filepath

        pool_items = [
            {"id": 1, "name": "Kick 01.wav", "filepath": "/vault/Kick 01.wav"},
            {"id": 2, "name": "Snare 02.wav", "filepath": "/vault/Snare 02.wav"},
            {"id": 3, "name": "Hat 03.wav", "filepath": "/vault/Hat 03.wav"},
        ]

        # Direct string names (with spaces or quotes) are fixed, NOT calculated
        self.assertFalse(is_calculated_pool_query("Kick 01.wav", pool_items))
        self.assertFalse(is_field_operator_expression("Kick 01.wav", pool_items))
        self.assertFalse(is_calculated_pool_query('"Kick 01.wav"', pool_items))
        self.assertFalse(is_field_operator_expression('"Kick 01.wav"', pool_items))

        # Integer indices are calculated (blue in UI), NOT dynamic multi-event operators
        self.assertTrue(is_calculated_pool_query("0", pool_items))
        self.assertTrue(is_calculated_pool_query("1", pool_items))
        self.assertTrue(is_calculated_pool_query("-1", pool_items))
        self.assertFalse(is_field_operator_expression("0", pool_items))

        # Dynamic operators are both calculated and field operators
        for expr in ("rand", "[0 1]", "<0 1>", "Kick 01.wav Snare 02.wav"):
            self.assertTrue(is_calculated_pool_query(expr, pool_items), expr)
            self.assertTrue(is_field_operator_expression(expr, pool_items), expr)

        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="preview")
        with tempfile.TemporaryDirectory() as tmpdir:
            p0 = os.path.join(tmpdir, "a.wav")
            p1 = os.path.join(tmpdir, "b.wav")
            p2 = os.path.join(tmpdir, "c.wav")
            sf.write(p0, np.full((sr // 10, 1), 0.2, dtype=np.float32), sr)
            sf.write(p1, np.full((sr // 10, 1), 0.5, dtype=np.float32), sr)
            sf.write(p2, np.full((sr // 10, 1), 0.9, dtype=np.float32), sr)
            items = [
                {"id": "ext:" + p0, "name": "a.wav", "filepath": p0, "is_external": True},
                {"id": "ext:" + p1, "name": "b.wav", "filepath": p1, "is_external": True},
                {"id": "ext:" + p2, "name": "c.wav", "filepath": p2, "is_external": True},
            ]

            # 1. Direct string name call stays pinned to b.wav regardless of global_seed and stays on fast path
            sample_name = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                stretch_mode="off",
                selected_items=items,
                pool_query="b.wav",
                global_seed=5,
                node_id=10,
            )
            sample_name.pool_node_id = 77
            leaf_name = _resolve_sample_leaf_filepath(sample_name, 120.0)
            self.assertIsNotNone(leaf_name)
            self.assertEqual(os.path.normcase(leaf_name[0]), os.path.normcase(p1))
            buf_name = sample_name.render(system)
            self.assertAlmostEqual(float(np.max(np.abs(buf_name))), 0.5, places=2)

            # 2. Integer index call "0" resolves permute_pool_items(items, 5, 77)[0] and stays on fast path
            expected_perm_0 = permute_pool_items(items, 5, 77)[0]
            expected_peak = {p0: 0.2, p1: 0.5, p2: 0.9}[expected_perm_0["filepath"]]
            sample_idx = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                stretch_mode="off",
                selected_items=items,
                pool_query="0",
                global_seed=5,
                node_id=10,
            )
            sample_idx.pool_node_id = 77
            leaf_idx = _resolve_sample_leaf_filepath(sample_idx, 120.0)
            self.assertIsNotNone(leaf_idx)
            self.assertEqual(os.path.normcase(leaf_idx[0]), os.path.normcase(expected_perm_0["filepath"]))
            buf_idx = sample_idx.render(system)
            self.assertAlmostEqual(float(np.max(np.abs(buf_idx))), expected_peak, places=2)

            # 3. Dynamic operator "rand" is NOT treated as static fast path
            sample_rand = SampleObject(
                filepath=p0,
                sample_type="one_shot",
                stretch_mode="off",
                selected_items=items,
                pool_query="rand",
                global_seed=5,
                node_id=10,
            )
            self.assertIsNone(_resolve_sample_leaf_filepath(sample_rand, 120.0))

            # 4. SequenceObject with inline sequence item in pool resolves and renders it
            seq_inline = SequenceObject(
                sequence=[1, 0, 0, 0],
                step_length=1.0,
                total_bars=1.0,
                selected_items=[
                    {
                        "id": "inline:test_1",
                        "name": "Offbeat Inline",
                        "filepath": "",
                        "is_inline": True,
                        "source": "inline",
                        "sequence": [0, 1, 0, 0],
                    }
                ],
                pool_query="Offbeat Inline",
                node_id=20,
            )
            seq_inline.add_child(
                SampleObject(filepath=p2, sample_type="one_shot", stretch_mode="off", node_id=21),
                0.0,
            )
            rendered_seq = seq_inline.render(system)
            flat_seq = rendered_seq.reshape(-1) if rendered_seq.ndim == 1 else np.max(np.abs(rendered_seq), axis=0)
            beat_samples = int((60.0 / 120.0) * sr)
            # Beat 0 must be silent (step 0 == 0), Beat 1 must hit (step 1 == 1, amplitude 0.9)
            self.assertAlmostEqual(float(np.max(np.abs(flat_seq[:beat_samples // 2]))), 0.0, places=3)
            self.assertAlmostEqual(float(np.max(np.abs(flat_seq[beat_samples : beat_samples + beat_samples // 4]))), 0.9, places=2)

    def test_compiler_forwards_field_operators_pool_query_and_master_key_both_entrypoints(self):
        from ermes.py.compiler import (
            compile_workspace_to_audio_node_model,
            graph_to_workspace,
            validate_graph,
        )

        doc = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 8.0, "key": "Dm"},
            "output": "master",
            "nodes": [
                {
                    "id": "pool1",
                    "type": "asset_filter",
                    "name": "Pool",
                    "properties": {
                        "selected_items": [{"id": 1}, {"id": 2}],
                        "playbackMode": "Sequential",
                        "refresh_mode": "global",
                    },
                },
                {
                    "id": "samp",
                    "type": "sample",
                    "name": "Samp",
                    "properties": {
                        "sample_type": "one_shot",
                        "key": "Am",
                        "pool_query": '<"WONKA Snare.wav" "MZ Clap [1Dirty].wav">',
                        "transpose": 0,
                        "cents": -5,
                        "field_operators": {"transpose": "<0 12>", "cents": "<-5..5>"},
                        "slots": [
                            {
                                "slot": 0,
                                "label": "A",
                                "pool_query": '<"Closed Hat (Day \'N\' Nite).wav" "Hat.wav">',
                                "field_operators": {"crop_start": "<0.0 0.25>"},
                                "crop_start": 0.0,
                                "crop_end": 0.8,
                                "pitch_shift": 2,
                                "time_stretch": 1.25,
                            },
                            {"slot": 1, "label": "B", "crop_start": 0.1, "crop_end": 0.9},
                        ],
                    },
                },
                {
                    "id": "seq",
                    "type": "sequence",
                    "name": "Seq",
                    "properties": {
                        "sequence": [1, 0, 1, 0],
                        "step_length": 0.5,
                        "release": 0.1,
                        "fade_ms": 2.0,
                        "field_operators": {"release": "0.1 0.3"},
                        "slots": [
                            {
                                "slot": 0,
                                "sequence": [1, 0, 1, 0],
                                "step_length": 0.5,
                                "release": 0.1,
                                "fade_ms": 2.0,
                                "field_operators": {"release": "0.1 0.3"},
                            }
                        ],
                    },
                },
                {"id": "master", "type": "track", "name": "Master", "role": "master", "properties": {}},
            ],
            "connections": [
                {"from": "samp", "to": "seq", "type": "audio"},
                {"from": "seq", "to": "master", "type": "audio"},
            ],
            "attachments": [{"owner": "samp", "modifier": "pool1", "type": "asset_pool"}],
        }

        ok, errs = validate_graph(doc)
        self.assertTrue(ok, errs)

        m_canon = compile_canonical_graph_to_audio_node_model(doc)
        m_ws = compile_workspace_to_audio_node_model(graph_to_workspace(doc))

        for label, m in (("canonical", m_canon), ("workspace", m_ws)):
            with self.subTest(entry=label):
                self.assertEqual(m.key, "Dm")
                seq_m = m.children[0]
                self.assertEqual(seq_m.field_operators, {"release": "0.1 0.3"})
                self.assertEqual(seq_m.slots[0].step_length, 0.5)
                self.assertEqual(seq_m.slots[0].release, 0.1)
                self.assertEqual(seq_m.slots[0].fade_ms, 2.0)
                self.assertEqual(seq_m.slots[0].field_operators, {"release": "0.1 0.3"})
                self.assertEqual(seq_m.wrapper_bars, 8.0)

                samp_m = seq_m.children[0]
                self.assertEqual(samp_m.key, "Am")
                self.assertEqual(samp_m.pool_query, '<"WONKA Snare.wav" "MZ Clap [1Dirty].wav">')
                self.assertEqual(samp_m.field_operators, {"transpose": "<0 12>", "cents": "<-5..5>"})
                self.assertEqual(samp_m.slots[0].pool_query, '<"Closed Hat (Day \'N\' Nite).wav" "Hat.wav">')
                self.assertEqual(samp_m.slots[0].field_operators, {"crop_start": "<0.0 0.25>"})
                self.assertEqual(samp_m.slots[0].pitch_shift, 2.0)
                self.assertEqual(samp_m.slots[0].time_stretch, 1.25)
                self.assertIsNone(samp_m.slots[1].field_operators)
                self.assertEqual(samp_m.wrapper_bars, 8.0)

        m_override = compile_canonical_graph_to_audio_node_model(doc, lead_key_override="F#m")
        self.assertEqual(m_override.key, "F#m")
        self.assertEqual(m_override.children[0].children[0].key, "Am")

        # Lead sample key feeds master fallback when no explicit override
        doc_lead = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 4.0, "key": "C"},
            "output": "master",
            "nodes": [
                {
                    "id": "lead_s",
                    "type": "sample",
                    "name": "Lead",
                    "properties": {"sample_type": "one_shot", "key": "Ebm", "key_match_mode": "lead"},
                },
                {"id": "master", "type": "track", "name": "Master", "role": "master", "properties": {}},
            ],
            "connections": [{"from": "lead_s", "to": "master", "type": "audio"}],
        }
        m_lead = compile_canonical_graph_to_audio_node_model(doc_lead)
        self.assertEqual(m_lead.key, "Ebm")
        self.assertEqual(m_lead.children[0].key, "Ebm")

    def test_compiler_and_validator_reject_invalid_operator_forms(self):
        from ermes.py.compiler import validate_graph

        def _make_doc(samp_props: dict, seq_props: dict | None = None) -> dict:
            nodes = [
                {"id": "s", "type": "sample", "name": "S", "properties": {"sample_type": "one_shot", **samp_props}},
                {"id": "q", "type": "sequence", "name": "Q", "properties": dict(seq_props or {})},
                {"id": "m", "type": "track", "name": "M", "role": "master", "properties": {}},
            ]
            return {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120.0, "total_bars": 4.0, "key": "C"},
                "output": "m",
                "nodes": nodes,
                "connections": [{"from": "s", "to": "q", "type": "audio"}, {"from": "q", "to": "m", "type": "audio"}],
            }

        bad_cases = [
            (_make_doc({"transpose": "<0 0 3 -2>"}), "field_operators"),
            (_make_doc({"crop_start": "[0 0.5]"}), "field_operators"),
            (_make_doc({}, {"release": "0.18 0.28"}), "field_operators"),
            (_make_doc({"slots": [{"slot": 0, "crop_start": "<0 0.2>"}]}), "field_operators"),
            (_make_doc({"field_operators": {"unknown_key": "<0 1>"}}), "unsupported field_operators key"),
            (_make_doc({"field_operators": {"transpose": "<0 1"}}), "unclosed bracket"),
            (_make_doc({"field_operators": {"transpose": "<>"}}), "empty bracket"),
            (_make_doc({"field_operators": {"transpose": "<foo bar>"}}), "invalid numeric token"),
            (_make_doc({"pool_query": "<a.wav"}), "unclosed bracket"),
        ]
        for doc, needle in bad_cases:
            with self.subTest(expected=needle):
                ok, errs = validate_graph(doc)
                self.assertFalse(ok)
                self.assertTrue(any(needle.lower() in e.lower() for e in errs), f"Expected {needle!r} in {errs}")
                with self.assertRaises(ValueError) as ctx:
                    compile_canonical_graph_to_audio_node_model(doc)
                self.assertIn(needle.lower(), str(ctx.exception).lower())

    def test_sample_object_pool_fallback_with_field_operators_changes_audio(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="offline")
        with tempfile.TemporaryDirectory() as tmpdir:
            wav = os.path.join(tmpdir, "tone.wav")
            t = np.arange(int(sr * 0.2), dtype=np.float32) / float(sr)
            sf.write(wav, (0.5 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32).reshape(-1, 1), sr)

            items = [{"id": 1, "name": "tone.wav", "filepath": wav}]
            static_seq = SequenceObject(sequence=[1, 0, 1, 0], step_length=0.5, total_bars=0.5, node_id=2)
            static_seq.add_child(
                SampleObject(
                    filepath=None, sample_type="one_shot", stretch_mode="off",
                    selected_items=items, node_id=1,
                ),
                0.0,
            )
            dyn_seq = SequenceObject(sequence=[1, 0, 1, 0], step_length=0.5, total_bars=0.5, node_id=4)
            dyn_seq.add_child(
                SampleObject(
                    filepath=None, sample_type="one_shot", stretch_mode="off",
                    selected_items=items, field_operators={"transpose": "<0 12>"}, node_id=3,
                ),
                0.0,
            )
            buf_static = static_seq.render(system)
            buf_dyn = dyn_seq.render(system)
            self.assertGreater(float(np.max(np.abs(buf_static))), 0.1)
            self.assertGreater(float(np.max(np.abs(buf_dyn))), 0.1)
            self.assertFalse(np.allclose(buf_static, buf_dyn, atol=1e-3))

    def test_no_operator_graph_compiles_deterministically(self):
        doc = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 4.0, "key": "Fm", "seed": 42},
            "output": "master",
            "nodes": [
                {"id": "k", "type": "sample", "name": "Kick", "properties": {"sample_type": "one_shot", "filepath": "k.wav"}},
                {"id": "s", "type": "sequence", "name": "Seq", "properties": {"sequence": [1, 0, 1, 0], "seed": 42}},
                {"id": "master", "type": "track", "name": "Master", "role": "master", "properties": {}},
            ],
            "connections": [{"from": "k", "to": "s", "type": "audio"}, {"from": "s", "to": "master", "type": "audio"}],
        }
        a = compile_canonical_graph_to_audio_node_model(doc).model_dump()
        b = compile_canonical_graph_to_audio_node_model(doc).model_dump()
        self.assertEqual(a, b)
        self.assertEqual(a["key"], "Fm")

    def test_arrangement_skips_muted_sections_without_rendering_or_advancing_triggers(self):
        sr = 44100
        system = System(sample_rate=sr, bpm=120.0, render_mode="offline")
        with tempfile.TemporaryDirectory() as tmpdir:
            wav = os.path.join(tmpdir, "hit.wav")
            sf.write(wav, np.full((sr // 10, 1), 0.5, dtype=np.float32), sr)

            def _make_arr(probs=None, enabled=None):
                sample = SampleObject(
                    filepath=wav,
                    sample_type="one_shot",
                    stretch_mode="off",
                    field_operators={"transpose": "<0 12>"},
                    node_id=101,
                )
                seq = SequenceObject(sequence=[1, 0, 1, 0], step_length=0.5, total_bars=0.5, node_id=102)
                seq.add_child(sample, 0.0)
                arr = ArrangementObject(
                    total_bars=2.0,
                    section_points=[1.0],
                    section_probability=probs,
                    section_enabled=enabled,
                    section_quant=["auto", "auto"],
                    node_id=103,
                )
                arr.add_child(seq, 0.0)
                return arr, seq

            # Muted first section via probability=0.0 must not invoke render_slot or advance trigger count
            arr_prob, seq_prob = _make_arr(probs=[0.0, 1.0])
            calls = [0]
            orig_rs = seq_prob.render_slot

            def _count_rs(*a, **kw):
                calls[0] += 1
                return orig_rs(*a, **kw)

            seq_prob.render_slot = _count_rs
            buf_prob = arr_prob.render(system)
            bar_samples = int(4 * (60.0 / 120.0) * sr)
            self.assertEqual(calls[0], 2)  # Only the 2 cycles in bar 1..2 (none in muted bar 0..1)
            self.assertEqual(seq_prob._sample_trigger_count, 4)  # Only 4 triggers from bar 1..2
            self.assertEqual(float(np.max(np.abs(buf_prob[..., :bar_samples]))), 0.0)
            self.assertGreater(float(np.max(np.abs(buf_prob[..., bar_samples:]))), 0.1)

            # Same guarantee when muted via section_enabled=[False, True]
            arr_en, seq_en = _make_arr(enabled=[False, True])
            calls_en = [0]
            orig_rs_en = seq_en.render_slot

            def _count_rs_en(*a, **kw):
                calls_en[0] += 1
                return orig_rs_en(*a, **kw)

            seq_en.render_slot = _count_rs_en
            arr_en.render(system)
            self.assertEqual(calls_en[0], 2)
            self.assertEqual(seq_en._sample_trigger_count, 4)


if __name__ == "__main__":
    unittest.main()
