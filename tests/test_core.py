from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf
from fastapi import HTTPException
from starlette.requests import Request
import api as sin_api

from api import (
    AudioNodeModel,
    RAM_PREVIEW_STORE,
    StageSaveRequest,
    clear_ram_preview_cache,
    export_ram_preview,
    load_current_stage,
    preview_graph_ram,
    render_graph,
    resolve_pool,
    resolve_render_export,
    save_current_stage,
    stream_ram_preview,
)
from core.analyzers import BPMAnalyzer
from core.audio_object import AudioObject, ArrangementObject, ItemPoolObject, SequenceObject
from core.dsp import load_sample, process_sample_transform
from core.runtime_trace import collect_runtime_trace
from core.engines import (
    ArrangementRenderer,
    SampleRenderer,
    SequenceRenderer,
    TrackRenderer,
    build_node_object,
    get_renderer_for_node,
)
from core.fx import DspProcessor, PROCESSOR_REGISTRY, process_chain
from core.system import System
from ermes import PoolResolveRequest
from tests.support import AudioFixtureTestCase, working_directory


class CountingPoolSample(AudioObject):
    def __init__(self, refresh_mode: str):
        super().__init__(name=f"{refresh_mode} pool")
        self.is_dynamic = refresh_mode == "local"
        self.render_count = 0

    def render(self, system=None, **kwargs):
        self.render_count += 1
        return np.ones(100, dtype=np.float32) * self.render_count


class TestSamplePipeline(AudioFixtureTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mono_path = cls.write_audio("loop_120bpm.wav", seconds=0.5)
        cls.stereo_path = cls.write_audio(
            "opposed-stereo.wav",
            seconds=0.1,
            channels=2,
            value=0.25,
        )

    def test_detection_loading_crop_and_sample_modes(self):
        for filename in ("sample_120bpm.wav", "track_120_bpm.wav", "loop 120 BPM.wav"):
            with self.subTest(filename=filename):
                self.assertEqual(BPMAnalyzer.from_filename(filename), 120.0)
        self.assertIsNone(BPMAnalyzer.from_filename("drums.wav"))
        self.assertAlmostEqual(BPMAnalyzer.from_duration(8.0), 120.0)

        with patch("core.dsp.librosa.load", side_effect=AssertionError("WAV used slow loader")):
            stereo, duration = load_sample(self.stereo_path, target_sr=self.sample_rate)
        self.assertEqual(stereo.shape, (2, 800))
        self.assertAlmostEqual(duration, 0.1)
        np.testing.assert_allclose(stereo[0], 0.25)
        np.testing.assert_allclose(stereo[1], -0.25)

        cropped = build_node_object(
            AudioNodeModel(
                node_name="Cropped one-shot",
                node_type="sample",
                filepath=str(self.mono_path),
                original_bpm=120.0,
                sample_type="one_shot",
                stretch_mode="off",
                crop_start=0.25,
                crop_end=0.75,
            )
        ).render(System(bpm=240.0, sample_rate=self.sample_rate))
        self.assertEqual(cropped.shape[-1], 2_000)

        loop_model = AudioNodeModel(
            node_name="Loop",
            node_type="sample",
            filepath=str(self.mono_path),
            original_bpm=120.0,
            sample_type="loop",
        )
        one_shot_model = loop_model.model_copy(
            update={"node_name": "One shot", "sample_type": "one_shot"}
        )
        system = System(bpm=240.0, sample_rate=self.sample_rate)
        self.assertAlmostEqual(SampleRenderer().render(loop_model, system).shape[-1], 2_000, delta=4)
        self.assertEqual(SampleRenderer().render(one_shot_model, system).shape[-1], 4_000)

    def test_render_trace_uses_request_local_file_cache(self):
        with collect_runtime_trace() as trace:
            first, _ = load_sample(self.stereo_path, target_sr=self.sample_rate)
            second, _ = load_sample(self.stereo_path, target_sr=self.sample_rate)

        self.assertIs(first, second)
        messages = [entry["message"] for entry in trace]
        self.assertTrue(any(message.startswith("File loaded via SoundFile") for message in messages))
        self.assertTrue(any(message.startswith("File cache hit") for message in messages))

    def test_transform_modes_preserve_channels_and_expected_duration(self):
        phase = np.linspace(0.0, 8.0 * np.pi, 4_096, dtype=np.float32)
        stereo = np.stack([np.sin(phase), np.cos(phase)]).astype(np.float32)

        stretched = process_sample_transform(
            stereo,
            sr=self.sample_rate,
            sample_type="one_shot",
            stretch_mode="time_stretch",
            stretch_factor=2.0,
        )
        repitched = process_sample_transform(
            stereo,
            sr=self.sample_rate,
            sample_type="one_shot",
            stretch_mode="pitch_shift",
            transpose=12.0,
        )

        self.assertEqual(stretched.shape[0], 2)
        self.assertAlmostEqual(stretched.shape[-1], 2_048, delta=2)
        self.assertEqual(repitched.shape[0], 2)
        self.assertAlmostEqual(repitched.shape[-1], 2_048, delta=2)

    def test_stereo_mix_and_effect_chain(self):
        system = System(bpm=120.0, sample_rate=1_000)
        stereo = AudioObject(
            audio_data=np.stack([
                np.full(256, 0.2, dtype=np.float32),
                np.full(256, 0.4, dtype=np.float32),
            ]),
            sample_type="one_shot",
            stretch_mode="off",
        )
        mono = AudioObject(
            audio_data=np.full(256, 0.1, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        track = AudioObject(name="Stereo mix")
        track.add_child(stereo, 0.0)
        track.add_child(mono, 0.0)
        mixed = track.render(system)
        self.assertEqual(mixed.shape, (2, 256))
        np.testing.assert_allclose(mixed[0], 0.3)
        np.testing.assert_allclose(mixed[1], 0.5)

        chain = [
            {"type": "gain", "params": {"gain": 0.5}},
            {"type": "unregistered_noop", "params": {"mix": 0.5}},
            {"type": "gain", "params": {"gain": 2.0}},
        ]
        processed = process_chain(mixed, chain, sample_rate=system.sample_rate)
        self.assertEqual(processed.shape, mixed.shape)
        self.assertTrue(np.all(np.isfinite(processed)))
        np.testing.assert_allclose(processed, mixed, rtol=1e-6)


class TestGraphRendering(AudioFixtureTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sample_path = cls.write_audio("graph-sample.wav", seconds=0.05, value=0.25)

    def test_recursive_builder_and_renderer_registry(self):
        expected_renderers = {
            "track": TrackRenderer,
            "sample": SampleRenderer,
            "sequence": SequenceRenderer,
            "arrangement": ArrangementRenderer,
        }
        for node_type, renderer_type in expected_renderers.items():
            with self.subTest(node_type=node_type):
                self.assertIsInstance(get_renderer_for_node(node_type), renderer_type)

        payload = AudioNodeModel(
            node_name="Master",
            node_type="track",
            bpm=120.0,
            total_bars=0.25,
            children=[
                AudioNodeModel(
                    node_name="Pattern",
                    node_type="sequence",
                    sequence=[1, 0, 1, 0],
                    step_length=0.25,
                    play_mode="trigger",
                    release=0.6,
                    children=[
                        AudioNodeModel(
                            node_name="Sample",
                            node_type="sample",
                            filepath=str(self.sample_path),
                            sample_type="one_shot",
                            stretch_mode="off",
                        )
                    ],
                )
            ],
        )
        graph = build_node_object(payload)
        self.assertIsInstance(graph.children[0][1], SequenceObject)
        self.assertEqual(graph.children[0][1].release, 0.6)
        rendered = TrackRenderer().render(payload, System(bpm=120.0, sample_rate=self.sample_rate))
        self.assertEqual(rendered.shape[-1], 4_000)
        self.assertGreater(float(np.max(rendered)), 0.0)

    def test_sequence_timing_modes_and_fades(self):
        system = System(bpm=60.0, sample_rate=100)
        impulse = AudioObject(
            audio_data=np.ones(1, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        sequence = SequenceObject(
            sequence=[1, 1, 1],
            step_length=1.0,
            step_parameters=[
                {"offset": 0.5, "velocity": 0.5, "probability": 100},
                {"probability": 100, "subdivisions": 2},
                {"probability": 0},
            ],
        )
        sequence.add_child(impulse, 0.0)
        output = sequence.render(system)
        self.assertEqual(output[50], np.float32(0.5))
        self.assertEqual(output[100], np.float32(1.0))
        self.assertEqual(output[150], np.float32(1.0))
        self.assertEqual(output[200], np.float32(0.0))

        long_sample = AudioObject(
            audio_data=np.ones(100, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        # 1. Gate length reduces duration: gate_length=0.4 multiplier on 100-sample sample = 40 samples
        gated_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            step_parameters=[{"gate_length": 0.4}],
            release=0.0,
        )
        gated_seq.add_child(long_sample, 0.0)
        gated_out = gated_seq.render(system)
        self.assertTrue(np.all(gated_out[:40] == 1.0))
        self.assertTrue(np.all(gated_out[40:] == 0.0))

        # 2. Sample start offset: starts from 0.5 (50%) into a ramp sample
        ramp_sample = AudioObject(
            audio_data=np.arange(100, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        start_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            step_parameters=[{"sample_start": 0.5, "gate_length": 1.0}],
            release=0.0,
        )
        start_seq.add_child(ramp_sample, 0.0)
        start_out = start_seq.render(system)
        self.assertEqual(start_out[0], np.float32(50.0))
        self.assertEqual(start_out[24], np.float32(74.0))

        # 3. Open gate (gate_length=1.0, release=0.0):
        # Even in mono ("gate") mode, sample plays out for its full 100 samples when no other note enters.
        open_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            play_mode="gate",
            step_parameters=[{"gate_length": 1.0}],
            release=0.0,
        )
        open_seq.add_child(long_sample, 0.0)
        open_out = open_seq.render(system)
        self.assertEqual(open_out.shape[-1], 100)
        self.assertTrue(np.all(open_out == 1.0))

        # Open gate with release:
        # Long sample (100 samples) with release=0.5 sustains for first 50 samples and fades across samples 50..99
        rel_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            play_mode="trigger",
            step_parameters=[{"gate_length": 1.0}],
            release=0.5,
        )
        rel_seq.add_child(long_sample, 0.0)
        rel_out = rel_seq.render(system)
        self.assertTrue(np.all(rel_out[:50] == 1.0))
        self.assertAlmostEqual(rel_out[50], 1.0, places=4)
        self.assertAlmostEqual(rel_out[75], 0.4897959, places=2)
        self.assertAlmostEqual(rel_out[99], 0.0, places=4)
        self.assertTrue(np.all(rel_out[100:] == 0.0))

        # Short gated step followed by release:
        # Sample is 100 samples with gate_length=0.4 (40 samples sustain) + release=0.2 (20 samples fade out)
        # Total active duration = 40 + 20 = 60 samples
        gated_rel_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            play_mode="trigger",
            step_parameters=[{"gate_length": 0.4}],
            release=0.2,
        )
        gated_rel_seq.add_child(long_sample, 0.0)
        gated_rel_out = gated_rel_seq.render(system)
        self.assertTrue(np.all(gated_rel_out[:40] == 1.0))
        self.assertAlmostEqual(gated_rel_out[40], 1.0, places=4)
        self.assertAlmostEqual(gated_rel_out[59], 0.0, places=4)
        self.assertTrue(np.all(gated_rel_out[60:] == 0.0))

        # Short sample fitting inside gate (20 samples < 25-sample gate):
        # Releases over its last 50% (10 samples sustain, 10 samples fade)
        short_sample = AudioObject(
            audio_data=np.ones(20, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        short_rel_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            step_parameters=[{"gate_length": 1.0}],
            release=0.5,
        )
        short_rel_seq.add_child(short_sample, 0.0)
        short_rel_out = short_rel_seq.render(system)
        self.assertTrue(np.all(short_rel_out[:10] == 1.0))
        self.assertAlmostEqual(short_rel_out[19], 0.0, places=4)
        self.assertTrue(np.all(short_rel_out[20:] == 0.0))

        # 4. In gate mode, audio is truncated as other notes enter; in multivoice (trigger), it is not
        mono_seq = SequenceObject(
            sequence=[1, 1, 0, 0],
            step_length=0.25,
            play_mode="gate",  # mono
            release=0.5,       # would play 75 samples, but truncated at sample 25 when step 1 enters
        )
        mono_seq.add_child(long_sample, 0.0)
        mono_out = mono_seq.render(system)

        multi_seq = SequenceObject(
            sequence=[1, 1, 0, 0],
            step_length=0.25,
            play_mode="trigger",  # multivoice
            release=0.5,          # plays full 75 samples, overlapping step 1 at sample 25
        )
        multi_seq.add_child(long_sample, 0.0)
        multi_out = multi_seq.render(system)

        # At sample 25, mono cut step 0 so only step 1 plays (value = 1.0)
        # Multivoice allows step 0 release to overlap with step 1 (value = 2.0)
        self.assertEqual(mono_out[25], np.float32(1.0))
        self.assertEqual(multi_out[25], np.float32(2.0))

        # Gate length 0.9 reflects 90% of real sample length (90 samples), exceeding 25-sample step:
        gate_09_seq = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            step_parameters=[{"gate_length": 0.9}],
            release=0.0,
        )
        gate_09_seq.add_child(long_sample, 0.0)
        gate_09_out = gate_09_seq.render(system)
        self.assertEqual(gate_09_out.shape[-1], 100)
        self.assertTrue(np.all(gate_09_out[:90] == 1.0))
        self.assertTrue(np.all(gate_09_out[90:] == 0.0))

        # In mono mode, gate_length 0.9 is cut off when note 1 enters:
        gate_09_mono = SequenceObject(
            sequence=[1, 1, 0, 0],
            step_length=0.25,
            play_mode="gate",  # mono
            step_parameters=[{"gate_length": 0.9}, {"gate_length": 0.9}],
            release=0.0,
        )
        gate_09_mono.add_child(long_sample, 0.0)
        gate_09_mono_out = gate_09_mono.render(system)
        self.assertEqual(gate_09_mono_out.shape[-1], 115)  # 25 + 90
        self.assertEqual(gate_09_mono_out[24], np.float32(1.0))
        self.assertEqual(gate_09_mono_out[25], np.float32(1.0))  # step 1, not 2.0
        self.assertTrue(np.all(gate_09_mono_out[25:115] == 1.0))

        stereo_sample = AudioObject(
            audio_data=np.ones((2, 20), dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        faded = SequenceObject(
            sequence=[1],
            step_length=0.01,
            play_mode="gate",
            fade_ms=2.0,
        )
        faded.add_child(stereo_sample, 0.0)
        faded_output = faded.render(System(bpm=60.0, sample_rate=1_000))
        expected = np.array([0.0, 0.5] + [1.0] * 16 + [0.5, 0.0], dtype=np.float32)
        np.testing.assert_allclose(faded_output[0], expected)

        # 5. SequenceObject node_id registers edge in GLOBAL_DAG_CACHE
        from core.dag_cache import GLOBAL_DAG_CACHE
        GLOBAL_DAG_CACHE.clear()
        seq_with_id = SequenceObject(
            sequence=[1, 0, 0, 0],
            step_length=0.25,
            node_id=101,
        )
        sample_with_id = AudioObject(
            audio_data=np.ones(10, dtype=np.float32),
            node_id=102,
        )
        seq_with_id.add_child(sample_with_id, 0.0)
        seq_with_id.render(system)
        downstream = GLOBAL_DAG_CACHE.invalidate_downstream(102)
        self.assertIn('101', downstream)
        np.testing.assert_allclose(faded_output[1], expected)

    def test_sequence_seed_and_pool_refresh_contracts(self):
        system = System(bpm=60.0, sample_rate=100)
        impulse = AudioObject(
            audio_data=np.ones(1, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        parameters = [{"probability": 50.0} for _ in range(16)]
        fixed = SequenceObject(
            sequence=[1] * 16,
            step_length=0.25,
            step_parameters=parameters,
            seed=12345,
            seed_mode="fixed",
        )
        fixed.add_child(impulse, 0.0)
        np.testing.assert_array_equal(fixed.render(system, iteration=0), fixed.render(system, iteration=1))

        moving = SequenceObject(
            sequence=[1] * 16,
            step_length=0.25,
            step_parameters=parameters,
            seed=12345,
            seed_mode="moving",
        )
        moving.add_child(impulse, 0.0)
        self.assertFalse(np.array_equal(
            moving.render(system, iteration=0),
            moving.render(system, iteration=1),
        ))

        local_pool = CountingPoolSample("local")
        local_sequence = SequenceObject(sequence=[1, 1, 1, 1], step_length=0.25)
        local_sequence.add_child(local_pool, 0.0)
        local_sequence.render(system)
        self.assertEqual(local_pool.render_count, 4)

        parent_pool = CountingPoolSample("parent")
        parent_sequence = SequenceObject(sequence=[1, 1, 1, 1], step_length=0.25)
        parent_sequence.add_child(parent_pool, 0.0)
        arrangement = ArrangementObject(total_bars=1.0, seed=4, section_quant=["auto"])
        arrangement.add_child(parent_sequence, 0.0)
        arrangement.render(system)
        self.assertEqual(parent_pool.render_count, 4)

    def test_sequence_loops_across_total_bars(self):
        system = System(bpm=60.0, sample_rate=100)
        impulse = AudioObject(
            audio_data=np.ones(10, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        seq = [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        looped_sequence = SequenceObject(
            sequence=seq,
            step_length=0.25,
            total_bars=4.0,
            play_mode="trigger",
        )
        looped_sequence.add_child(impulse, 0.0)
        out = looped_sequence.render(system)
        self.assertEqual(out.shape[-1], 1600)
        self.assertEqual(out[0], 1.0)
        self.assertEqual(out[400], 1.0)
        self.assertEqual(out[800], 1.0)
        self.assertEqual(out[1200], 1.0)

    def test_track_with_sequence_inherits_parent_total_bars(self):
        system = System(bpm=60.0, sample_rate=100)
        impulse = AudioObject(
            audio_data=np.ones(10, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        seq = [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        sequence_node = SequenceObject(
            sequence=seq,
            step_length=0.25,
            total_bars=None,
            play_mode="trigger",
        )
        sequence_node.add_child(impulse, 0.0)

        track = AudioObject(total_bars=8.0)
        track.add_child(sequence_node, 0.0)
        out = track.render(system)

        self.assertEqual(out.shape[-1], 3200)
        for bar in range(8):
            self.assertEqual(out[bar * 400], 1.0)

        pool = ItemPoolObject(
            selected_items=[{"id": index, "absolute_path": f"{name}.wav"}
                            for index, name in enumerate(("one", "two", "three"), start=1)],
            playback_mode="Sequential",
            refresh_mode="local",
        )
        self.assertEqual(
            [pool.getNextSample(advance=True) for _ in range(3)],
            ["one.wav", "two.wav", "three.wav"],
        )
        explicit_pool = ItemPoolObject(
            selected_items=[
                {"id": 10, "absolute_path": "kick-one.wav", "type": "sample"},
                {"id": 11, "absolute_path": "kick-two.wav", "type": "sample"},
            ],
            playback_mode="Sequential",
            refresh_mode="local",
        )
        self.assertEqual(
            [item["absolute_path"] for item in explicit_pool.current_pool],
            ["kick-one.wav", "kick-two.wav"],
        )
        with patch.object(sin_api, "get_library", return_value={
            "files": [{
                "id": 352,
                "absolute_path": "gaia-kick.wav",
                "name": "Kick 01.wav",
                "type": "sample",
                "bpm": 120.0,
            }]
        }):
            resolved_key = resolve_pool(PoolResolveRequest(
                selected_items=[{"id": 352, "absolute_path": "stale-wrong-file.wav"}],
                playbackMode="Sequential",
            ))
            self.assertEqual(resolved_key["sample"], "gaia-kick.wav")
            self.assertEqual(resolved_key["items"][0]["id"], 352)
            with self.assertRaises(HTTPException):
                resolve_pool(PoolResolveRequest(
                    selected_items=[{"id": 999999, "absolute_path": "stale-wrong-file.wav"}],
                    playbackMode="Sequential",
                ))
        with patch.object(sin_api, "get_library", return_value={
            "files": [{"id": 41, "absolute_path": "loop.wav", "bpm": 140.0}]
        }):
            resolved = resolve_pool(
                PoolResolveRequest(
                    selected_items=[{"id": 41, "bpm": 140.0}],
                    playbackMode="Sequential",
                )
            )
        self.assertEqual((resolved["sample"], resolved["bpm"]), ("loop.wav", 140.0))

        # The editor has already refreshed these exact IDs in one batch. Pool
        # selection must not rebuild the full library or decode audio metadata.
        with patch.object(sin_api, "get_library", side_effect=AssertionError("full library loaded")):
            resolved_snapshot = resolve_pool(PoolResolveRequest(
                selected_items=[{"id": 41, "absolute_path": "already-resolved.wav"}],
                playbackMode="Sequential",
                items_resolved=True,
            ))
        self.assertEqual(resolved_snapshot["sample"], "already-resolved.wav")

        different_snapshot = resolve_pool(PoolResolveRequest(
            selected_items=[
                {"id": 41, "absolute_path": "first.wav"},
                {"id": 42, "absolute_path": "second.wav"},
            ],
            playbackMode="Sequential",
            items_resolved=True,
            previous_sample="first.wav",
            prefer_different=True,
        ))
        self.assertEqual(different_snapshot["sample"], "second.wav")

    def test_arrangement_sections_quantization_and_timeline(self):
        system = System(bpm=120.0, sample_rate=100)
        ramp = AudioObject(
            audio_data=np.arange(50, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )
        arrangement = ArrangementObject(
            total_bars=2.0,
            section_points=[1.0],
            section_probability=[1.0, 1.0],
            section_quant=["none", "0.5"],
            section_quant_anchor=["start", "end"],
            seed=1,
        )
        arrangement.add_child(ramp, 0.0)
        output = arrangement.render(system)
        self.assertEqual(output.shape[-1], 400)
        np.testing.assert_array_equal(output[:50], np.arange(50, dtype=np.float32))
        self.assertTrue(np.all(output[50:200] == 0.0))
        self.assertTrue(np.all(output[200:250] == 0.0))
        np.testing.assert_array_equal(output[250:300], np.arange(50, dtype=np.float32))
        self.assertTrue(np.all(output[300:350] == 0.0))
        np.testing.assert_array_equal(output[350:400], np.arange(50, dtype=np.float32))

        probability_zero = ArrangementObject(
            total_bars=2.0,
            section_points=[1.0],
            section_probability=[1.0, 0.0],
            section_quant=["none", "none"],
        )
        probability_zero.add_child(AudioObject(
            audio_data=np.ones(50, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        ), 0.0)
        probability_zero_output = probability_zero.render(system)
        self.assertTrue(np.all(probability_zero_output[:50] == 1.0))
        self.assertTrue(np.all(probability_zero_output[50:] == 0.0))

        # Legacy node-wide settings are folded into every local section at the
        # API boundary, so old work remains faithful without runtime globals.
        legacy = ArrangementObject(
            total_bars=1.0,
            probability=0.4,
            quant="auto",
            quant_anchor="end",
            section_quant=["global"],
            section_quant_anchor=["global"],
        )
        self.assertEqual(legacy.get_section_quant(0), "auto")
        self.assertEqual(legacy.get_section_quant_anchor(0), "end")
        self.assertEqual(legacy.get_section_probability(0), 0.4)

        legacy_disabled = ArrangementObject(section_enabled=[False])
        self.assertEqual(legacy_disabled.get_section_probability(0), 0.0)

        # An arrangement with default quant fills all bars and sections with repetitions
        default_arrangement = ArrangementObject(total_bars=4.0)
        default_arrangement.add_child(AudioObject(
            audio_data=np.ones(100, dtype=np.float32),
            sample_type="loop",
            stretch_mode="off",
            total_bars=1.0,
        ), 0.0)
        full_output = default_arrangement.render(system)
        self.assertEqual(full_output.shape[-1], 800)
        self.assertTrue(np.all(full_output[0:100] == 1.0))
        self.assertTrue(np.all(full_output[200:300] == 1.0))
        self.assertTrue(np.all(full_output[400:500] == 1.0))
        self.assertTrue(np.all(full_output[600:700] == 1.0))

    def test_arrangement_continuous_vs_quantized(self):
        system = System(bpm=120.0, sample_rate=100)
        # 50-sample one-shot inside a 1-bar (200 samples) arrangement
        clip = AudioObject(
            audio_data=np.arange(50, dtype=np.float32),
            sample_type="one_shot",
            stretch_mode="off",
        )

        # 1. Continuous quantize: clip loops onto itself across the section
        continuous_arr = ArrangementObject(
            total_bars=1.0,
            section_points=[],
            section_probability=[1.0],
            section_quant=["auto"],
        )
        continuous_arr.add_child(clip, 0.0)
        cont_output = continuous_arr.render(system)
        self.assertEqual(cont_output.shape[-1], 200)
        np.testing.assert_array_equal(cont_output[:50], np.arange(50, dtype=np.float32))
        np.testing.assert_array_equal(cont_output[50:100], np.arange(50, dtype=np.float32))
        np.testing.assert_array_equal(cont_output[100:150], np.arange(50, dtype=np.float32))
        np.testing.assert_array_equal(cont_output[150:200], np.arange(50, dtype=np.float32))

        # 2. Non-continuous quantize: playback stops when reaching the end of the sample
        # 0.5 bar = 100 samples per quant cell
        quant_arr = ArrangementObject(
            total_bars=1.0,
            section_points=[],
            section_probability=[1.0],
            section_quant=["0.5"],
            section_quant_anchor=["start"],
        )
        quant_arr.add_child(clip, 0.0)
        quant_output = quant_arr.render(system)
        self.assertEqual(quant_output.shape[-1], 200)
        # Cell 1 (0..100): plays 50 samples [0..50], then stops (silence for samples 50..100)
        np.testing.assert_array_equal(quant_output[:50], np.arange(50, dtype=np.float32))
        self.assertTrue(np.all(quant_output[50:100] == 0.0))
        # Cell 2 (100..200): retriggers at 100, plays [0..50], then stops (silence for 150..200)
        np.testing.assert_array_equal(quant_output[100:150], np.arange(50, dtype=np.float32))
        self.assertTrue(np.all(quant_output[150:200] == 0.0))

    def test_arrangement_replicates_child_manifest_events_across_repetitions(self):
        system = System(bpm=120.0, render_mode="preview")
        system.sample_rate = 200

        sample = AudioObject(audio_data=np.ones(10, dtype=np.float32), sample_type="one_shot")
        sample.node_id = 99

        seq = SequenceObject(
            sequence=[1, 0, 1, 0],
            step_length=1.0,
            total_bars=1.0,
        )
        seq.node_id = 88
        seq.add_child(sample, 0.0)

        arr = ArrangementObject(total_bars=4.0, quant="auto")
        arr.node_id = 77
        arr.add_child(seq, 0.0)

        arr.render(system)

        sample_events = system.manifest["nodes"].get("99", {}).get("events", [])
        self.assertEqual(len(sample_events), 8)
        seq_events = system.manifest["nodes"].get("88", {}).get("events", [])
        self.assertEqual(len(seq_events), 4)


class TestApiAudioFlow(AudioFixtureTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stereo_path = cls.write_audio(
            "api-stereo.wav",
            seconds=0.1,
            channels=2,
            value=0.25,
        )

    def test_preview_range_export_and_render_are_disposable(self):
        payload = AudioNodeModel(
            node_name="API sample",
            node_type="sample",
            filepath=str(self.stereo_path),
            original_bpm=120.0,
            sample_type="one_shot",
            stretch_mode="off",
            filename="api_test",
        )

        with tempfile.TemporaryDirectory(prefix="sin-api-test-") as directory:
            with working_directory(Path(directory)):
                preview_response = preview_graph_ram(payload)
                self.assertTrue(preview_response["runtime_log"])
                self.assertTrue(any(
                    ("File loaded via SoundFile" in entry["message"] or "Native libsin_dsp" in entry["message"])
                    for entry in preview_response["runtime_log"]
                ))
                cached_response = preview_graph_ram(payload)
                self.assertTrue(cached_response["cached"])
                self.assertTrue(any(
                    "Preview cache hit" in entry["message"]
                    for entry in cached_response["runtime_log"]
                ))
                preview_id = preview_response["preview_id"]
                self.assertIn("manifest", preview_response)
                self.assertIn("nodes", preview_response["manifest"])
                self.addCleanup(RAM_PREVIEW_STORE.pop, preview_id, None)

                full_request = Request({
                    "type": "http",
                    "method": "GET",
                    "path": f"/api/preview/stream/{preview_id}",
                    "headers": [],
                })
                full_response = stream_ram_preview(preview_id, full_request)
                self.assertEqual(full_response.media_type, "audio/wav")
                self.assertEqual(full_response.headers["accept-ranges"], "bytes")
                self.assertIn("max-age=300", full_response.headers["cache-control"])

                range_request = Request({
                    "type": "http",
                    "method": "GET",
                    "path": f"/api/preview/stream/{preview_id}",
                    "headers": [(b"range", b"bytes=10-29")],
                })
                range_response = stream_ram_preview(preview_id, range_request)
                self.assertEqual(range_response.status_code, 206)
                self.assertEqual(len(range_response.body), 20)

                preview = RAM_PREVIEW_STORE[preview_id]
                with sf.SoundFile(__import__("io").BytesIO(preview["wav_bytes"])) as wav:
                    self.assertEqual(wav.channels, 2)

                export_response = export_ram_preview(preview_id, payload)
                self.assertTrue((Path("export") / export_response["filename"]).is_file())

                render_response = render_graph(payload)
                self.assertTrue((Path("temp_renders") / render_response["filename"]).is_file())

                # Test wiping RAM store on workspace change
                self.assertGreater(len(RAM_PREVIEW_STORE), 0)
                clear_res = clear_ram_preview_cache()
                self.assertEqual(clear_res["status"], "success")
                self.assertEqual(len(RAM_PREVIEW_STORE), 0)



class TestCurrentStagePersistence(unittest.TestCase):
    def test_current_stage_is_replaced_atomically_and_can_be_loaded(self):
        original_saves_dir = sin_api.SAVES_DIR
        original_stage_path = sin_api.STAGE_SAVE_PATH
        with tempfile.TemporaryDirectory(prefix="sin-current-stage-") as directory:
            stage_dir = Path(directory) / "saves"
            sin_api.SAVES_DIR = stage_dir
            sin_api.STAGE_SAVE_PATH = stage_dir / ".current-stage.json"
            try:
                first_stage = {"version": 2, "graph": {"nodes": [], "links": []}}
                second_stage = {"version": 2, "graph": {"nodes": [{"id": 7}], "links": []}}

                self.assertEqual(save_current_stage(StageSaveRequest(stage=first_stage))["status"], "saved")
                self.assertEqual(load_current_stage()["stage"], first_stage)

                self.assertEqual(save_current_stage(StageSaveRequest(stage=second_stage))["status"], "saved")
                self.assertEqual(load_current_stage()["stage"], second_stage)
                self.assertFalse((stage_dir / ".current-stage.tmp").exists())
            finally:
                sin_api.SAVES_DIR = original_saves_dir
                sin_api.STAGE_SAVE_PATH = original_stage_path


class TestRenderExportResolution(unittest.TestCase):
    def test_export_variable_substitution_and_incremental_indexing(self):
        with tempfile.TemporaryDirectory(prefix="sin-export-test-") as temp_dir, patch.dict(
            os.environ, {"SIN_EXPORT_DIR": temp_dir}
        ):
            payload = AudioNodeModel(
                node_id=15,
                node_name="Kick Drum",
                node_type="sample",
                bpm=124.0,
                total_bars=4.0,
                key="Am",
                export_directory=temp_dir,
                export_pattern="{name}_{bpm}bpm_{idx}",
                export_overwrite_mode="incremental"
            )

            target_dir, filename_1, url_1 = resolve_render_export(payload)
            self.assertEqual(filename_1, "Kick_Drum_124bpm_001.wav")
            # Create the file on disk to simulate first render
            (Path(target_dir) / filename_1).touch()

            # Second render with same payload should increment to 002
            _, filename_2, url_2 = resolve_render_export(payload)
            self.assertEqual(filename_2, "Kick_Drum_124bpm_002.wav")
            (Path(target_dir) / filename_2).touch()

            # Third render should increment to 003
            _, filename_3, _ = resolve_render_export(payload)
            self.assertEqual(filename_3, "Kick_Drum_124bpm_003.wav")

    def test_export_overwrite_mode(self):
        with tempfile.TemporaryDirectory(prefix="sin-export-test-") as temp_dir, patch.dict(
            os.environ, {"SIN_EXPORT_DIR": temp_dir}
        ):
            payload = AudioNodeModel(
                node_name="Bass Synth",
                bpm=130.0,
                export_directory=temp_dir,
                export_pattern="{name}_{idx}",
                export_overwrite_mode="overwrite"
            )
            target_dir, filename_1, _ = resolve_render_export(payload)
            self.assertEqual(filename_1, "Bass_Synth_001.wav")
            (Path(target_dir) / filename_1).touch()

            # In overwrite mode, it stays 001
            _, filename_2, _ = resolve_render_export(payload)
            self.assertEqual(filename_2, "Bass_Synth_001.wav")

    def test_export_project_variable_substitution(self):
        with tempfile.TemporaryDirectory(prefix="sin-export-test-") as temp_dir, patch.dict(
            os.environ, {"SIN_EXPORT_DIR": temp_dir}
        ):
            payload = AudioNodeModel(
                node_name="Lead Synth",
                project_name="house_deep",
                export_directory=temp_dir,
                export_pattern="{project}_{name}_{idx}",
                export_overwrite_mode="incremental"
            )
            target_dir, filename, _ = resolve_render_export(payload)
            self.assertEqual(filename, "house_deep_Lead_Synth_001.wav")

            # Test default pattern fallback when pattern is unset
            payload_default = AudioNodeModel(
                node_name="Kick",
                project_name="techno_raw",
                export_directory=temp_dir,
            )
            _, default_filename, _ = resolve_render_export(payload_default)
            self.assertEqual(default_filename, "techno_raw_Kick_001.wav")

    @patch("core.audio_object.process_sample_transform")
    def test_sample_object_individual_target_bpm(self, mock_transform):
        mock_transform.return_value = np.zeros(1000, dtype=np.float32)
        system = System(bpm=120.0, sample_rate=44100)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_path = tf.name
            sf.write(wav_path, np.zeros(44100, dtype=np.float32), 44100)

        try:
            # 1. When target_bpm is "global" / None, uses system.bpm
            obj_global = build_node_object({
                "node_type": "sample",
                "node_name": "Loop",
                "filepath": wav_path,
                "original_bpm": 120.0,
                "target_bpm": "global"
            })
            self.assertIsNone(obj_global.target_bpm)
            obj_global.render(system)
            self.assertEqual(mock_transform.call_args[1]["target_bpm"], 120.0)

            # 2. When target_bpm is decoupled to custom 140.0, uses 140.0
            obj_custom = build_node_object({
                "node_type": "sample",
                "node_name": "Loop",
                "filepath": wav_path,
                "original_bpm": 120.0,
                "target_bpm": 140.0
            })
            self.assertEqual(obj_custom.target_bpm, 140.0)
            obj_custom.render(system)
            self.assertEqual(mock_transform.call_args[1]["target_bpm"], 140.0)
        finally:
            Path(wav_path).unlink(missing_ok=True)

    def test_sequence_with_loop_sample_renders_single_cycle_per_trigger(self):
        from core.dag_cache import GLOBAL_DAG_CACHE
        GLOBAL_DAG_CACHE.clear()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_path = tf.name
            # 0.5s sample at 8000 Hz = 4000 samples (1 beat at 120 BPM)
            sf.write(wav_path, np.ones(4000, dtype=np.float32) * 0.5, 8000)

        try:
            payload = AudioNodeModel(
                id=200,
                node_name="SeqWithLoopChild",
                node_type="sequence",
                total_bars=2.0,
                sequence=[1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
                step_length=0.25,
                play_mode="trigger",
                children=[
                    AudioNodeModel(
                        id=201,
                        node_name="LoopChild",
                        node_type="sample",
                        filepath=wav_path,
                        sample_type="loop",
                        original_bpm=120.0,
                        stretch_mode="off",
                    )
                ],
            )
            system = System(bpm=120.0, sample_rate=8000)
            seq_obj = build_node_object(payload)
            rendered = seq_obj.render(system)
            # In a 2-bar sequence (16 beats = 8.0s = 64000 samples), step 0 triggers at beat 0
            # and repeats at bar 2 (beat 4 = 2.0s = sample 16000).
            # Because loop=False is passed when SequenceObject renders its child, the 0.5s sample
            # must NOT tile across beats 1, 2, 3 (samples 4000..15999 must be silent).
            self.assertGreater(float(np.max(np.abs(rendered[:3900]))), 0.1)
            self.assertAlmostEqual(float(np.max(np.abs(rendered[4500:15500]))), 0.0, places=5)
        finally:
            Path(wav_path).unlink(missing_ok=True)
            GLOBAL_DAG_CACHE.clear()

    def test_top_level_gain_db_normalized_into_chain(self):
        node_obj = build_node_object({
            "id": 300,
            "node_type": "track",
            "node_name": "GainTrack",
            "gain": -6.0,
            "chain": []
        })
        self.assertEqual(len(node_obj.chain), 1)
        self.assertEqual(node_obj.chain[0]["type"], "gain")
        self.assertAlmostEqual(node_obj.chain[0]["params"]["gain_db"], -6.0, places=4)

    def test_dsp_processor_registry_and_passthrough(self):
        from ermes.py.compiler import KNOWN_FX_TYPES

        expected_types = frozenset({"gain", "param_eq", "comp", "clipper", "limiter", "utility", "noise_gate", "convolver"})
        self.assertEqual(PROCESSOR_REGISTRY.types(), expected_types)
        self.assertEqual(KNOWN_FX_TYPES, expected_types)
        proc = PROCESSOR_REGISTRY.get("gain")
        self.assertIsNotNone(proc)
        self.assertIsInstance(proc, DspProcessor)

        buf = np.ones((2, 32), dtype=np.float32) * 0.5
        out = process_chain(buf, [{"type": "unregistered_noop", "params": {"x": 1}}, {"type": "gain", "params": {"gain": 0.5}}], sample_rate=48000)
        np.testing.assert_allclose(out, 0.25, atol=1e-6)

        ng_pass = process_chain(buf, [{"type": "noise_gate", "params": {"floor_db": 0.0}}], sample_rate=48000)
        np.testing.assert_allclose(ng_pass, buf, atol=1e-6)

        st_buf = np.stack([np.full(16, 0.8, dtype=np.float32), np.full(16, 0.2, dtype=np.float32)], axis=0)
        mid_out = process_chain(st_buf, [{"type": "utility", "params": {"mode": 5}}], sample_rate=48000)
        side_out = process_chain(st_buf, [{"type": "utility", "params": {"mode": 6}}], sample_rate=48000)
        np.testing.assert_allclose(mid_out + side_out, st_buf, atol=1e-6)
        inv_pan = process_chain(st_buf, [{"type": "utility", "params": {"mode": 1, "invert_r": 1, "pan": -0.5}}], sample_rate=48000)
        import math
        ang = (-0.5 * 0.5 + 0.5) * (math.pi * 0.5)
        gl = min(1.0, math.cos(ang) * math.sqrt(2.0))
        gr = min(1.0, math.sin(ang) * math.sqrt(2.0))
        np.testing.assert_allclose(inv_pan[0], 0.3 * gl, atol=1e-5)
        np.testing.assert_allclose(inv_pan[1], 0.3 * gr, atol=1e-5)

        hard_l = process_chain(st_buf, [{"type": "utility", "params": {"mode": 0, "pan": -1.0}}], sample_rate=48000)
        np.testing.assert_allclose(hard_l[0], 0.8, atol=1e-5)
        np.testing.assert_allclose(hard_l[1], 0.0, atol=1e-5)
        hard_r = process_chain(st_buf, [{"type": "utility", "params": {"mode": 0, "pan": 1.0}}], sample_rate=48000)
        np.testing.assert_allclose(hard_r[0], 0.0, atol=1e-5)
        np.testing.assert_allclose(hard_r[1], 0.2, atol=1e-5)

    def test_external_sample_stage_inspect_and_pool_resolve(self):
        import asyncio
        import shutil

        sr = 22050
        with tempfile.TemporaryDirectory() as tmpdir:
            src_wav = Path(tmpdir) / "os_kick_128bpm.wav"
            sf.write(str(src_wav), np.full((sr // 2, 1), 0.4, dtype=np.float32), sr)
            wav_bytes = src_wav.read_bytes()

            # 1. Inspect existing local path via /api/external/inspect
            inspected = sin_api.inspect_external_file(sin_api.ExternalInspectRequest(filepath=str(src_wav)))
            self.assertTrue(inspected["is_external"])
            self.assertEqual(inspected["source"], "external")
            self.assertEqual(inspected["name"], "os_kick_128bpm.wav")
            self.assertTrue(str(inspected["id"]).startswith("ext:"))
            self.assertAlmostEqual(float(inspected["duration_seconds"]), 0.5, places=2)

            # 2. Stage raw bytes via /api/external/stage into .runtime/external_samples/<hash>/
            staged_path = None
            try:
                async def _make_request(payload_bytes: bytes) -> Request:
                    sent = False
                    async def receive():
                        nonlocal sent
                        if not sent:
                            sent = True
                            return {"type": "http.request", "body": payload_bytes, "more_body": False}
                        return {"type": "http.request", "body": b"", "more_body": False}
                    return Request({"type": "http", "method": "POST", "path": "/api/external/stage", "headers": []}, receive)

                req1 = asyncio.run(_make_request(wav_bytes))
                staged1 = asyncio.run(sin_api.stage_external_file(filename="os_kick_128bpm.wav", request=req1))
                staged_path = Path(staged1["filepath"])
                self.assertTrue(staged_path.exists())
                self.assertTrue(staged1["is_external"])
                self.assertEqual(staged1["source"], "external")
                self.assertAlmostEqual(float(staged1["duration_seconds"]), 0.5, places=2)

                # Identical bytes deduplicate to the same staged local path
                req2 = asyncio.run(_make_request(wav_bytes))
                staged2 = asyncio.run(sin_api.stage_external_file(filename="os_kick_128bpm.wav", request=req2))
                self.assertEqual(staged2["filepath"], staged1["filepath"])

                # Unsupported file extension is rejected with HTTP 400
                req_bad = asyncio.run(_make_request(b"not audio"))
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(sin_api.stage_external_file(filename="notes.txt", request=req_bad))
                self.assertEqual(ctx.exception.status_code, 400)

                # 3. resolve_pool accepts external and inline items without hitting GAIA DB,
                #    while still rejecting unknown plain GAIA IDs with HTTP 422.
                with patch.object(sin_api, "get_library", side_effect=AssertionError("should not load full GAIA library for external/inline")):
                    ext_resolved = resolve_pool(PoolResolveRequest(
                        selected_items=[staged1],
                        playbackMode="Sequential",
                    ))
                    self.assertEqual(ext_resolved["sample"], str(staged_path))
                    self.assertTrue(ext_resolved["items"][0]["is_external"])

                    inline_resolved = resolve_pool(PoolResolveRequest(
                        selected_items=[{
                            "id": "inline:seq_1",
                            "name": "Scratch Seq",
                            "filepath": "",
                            "is_inline": True,
                            "source": "inline",
                            "sequence": [1, 0, 1, 0],
                        }],
                        playbackMode="Sequential",
                    ))
                    self.assertTrue(inline_resolved["items"][0]["is_inline"])
            finally:
                if staged_path is not None and staged_path.parent.exists():
                    shutil.rmtree(staged_path.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

