from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np

from core.stretching import (
    StretchAlgorithm,
    _find_rubberband_executable,
    rubberband_options_for,
    stretch_with_rubberband,
)
from core.dsp import process_sample_transform


class TestRubberBandPresets(unittest.TestCase):
    def test_material_presets_select_the_intended_engine_options(self):
        self.assertEqual(rubberband_options_for(StretchAlgorithm.RUBBERBAND), {"--fine": ""})
        self.assertEqual(
            rubberband_options_for(StretchAlgorithm.RUBBERBAND_VOCAL),
            {"--fine": "", "--formant": ""},
        )
        self.assertEqual(
            rubberband_options_for(StretchAlgorithm.RUBBERBAND_PERCUSSIVE),
            {"--fast": "", "--crisp": "6"},
        )

    def test_preview_selects_fast_engine_without_changing_offline_default(self):
        audio = np.ones(128, dtype=np.float32)
        with patch("core.dsp.stretch_with_rubberband", return_value=audio) as stretch:
            process_sample_transform(
                audio,
                sr=8_000,
                original_bpm=100,
                target_bpm=120,
                fast_preview=True,
            )
            self.assertTrue(stretch.call_args.kwargs["fast_engine"])

            process_sample_transform(
                audio,
                sr=8_000,
                original_bpm=100,
                target_bpm=120,
            )
            self.assertFalse(stretch.call_args.kwargs["fast_engine"])

    @unittest.skipUnless(_find_rubberband_executable(), "Rubber Band executable is not installed")
    def test_every_preset_preserves_stereo_layout_and_requested_duration(self):
        phase = np.linspace(0.0, 8.0 * np.pi, 4_096, dtype=np.float32)
        stereo = np.stack([np.sin(phase), np.cos(phase)]).astype(np.float32)

        for algorithm in (
            StretchAlgorithm.RUBBERBAND,
            StretchAlgorithm.RUBBERBAND_VOCAL,
            StretchAlgorithm.RUBBERBAND_PERCUSSIVE,
        ):
            with self.subTest(algorithm=algorithm.value):
                result = stretch_with_rubberband(
                    stereo,
                    8_000,
                    algorithm=algorithm,
                    tempo_rate=2.0,
                    semitones=-5.0,
                )
                self.assertEqual(result.shape[0], 2)
                self.assertAlmostEqual(result.shape[-1], 2_048, delta=2)
                self.assertTrue(np.isfinite(result).all())

    def test_find_rubberband_executable_caches_and_invalidates_on_env_change(self):
        from core.stretching import _resolve_rubberband_executable

        _resolve_rubberband_executable.cache_clear()
        with patch("core.stretching.Path.is_file", return_value=False), \
             patch("core.stretching.shutil.which", return_value=None) as which_mock:
            with patch.dict("os.environ", {"SIN_RUBBERBAND_EXECUTABLE": ""}, clear=False):
                self.assertIsNone(_find_rubberband_executable())
                self.assertIsNone(_find_rubberband_executable())
                self.assertEqual(which_mock.call_count, 1)
            with patch.dict("os.environ", {"SIN_RUBBERBAND_EXECUTABLE": "C:/nonexistent/rb_alt.exe"}, clear=False):
                self.assertIsNone(_find_rubberband_executable())
                self.assertEqual(which_mock.call_count, 2)
        _resolve_rubberband_executable.cache_clear()

    def test_rubberband_unavailable_emits_one_time_warning_and_trace(self):
        from core.dsp import reset_rubberband_fallback_warning
        from core.runtime_trace import collect_runtime_trace
        from core.stretching import RubberBandUnavailableError

        audio = np.sin(np.linspace(0.0, 4.0 * np.pi, 1024, dtype=np.float32)).astype(np.float32)
        reset_rubberband_fallback_warning()
        with patch("core.dsp.stretch_with_rubberband", side_effect=RubberBandUnavailableError("missing rb")), \
             patch("core.dsp.librosa.effects.time_stretch", return_value=audio), \
             self.assertLogs("sin.dsp", level="WARNING") as logs:
            with collect_runtime_trace() as entries:
                process_sample_transform(audio, sr=8_000, original_bpm=100, target_bpm=120)
                process_sample_transform(audio, sr=8_000, original_bpm=100, target_bpm=125)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("librosa", logs.output[0].lower())
        warn_entries = [e for e in entries if e["level"] == "warning" and "librosa" in e["message"].lower()]
        self.assertEqual(len(warn_entries), 1)
        reset_rubberband_fallback_warning()

    def test_parallel_render_determinism_offline_and_preview(self):
        import hashlib
        import tempfile
        from pathlib import Path
        import soundfile as sf
        from core.audio_object import ArrangementObject, AudioObject, SampleObject, SequenceObject
        from core.runtime_trace import collect_runtime_trace
        from core.system import System

        def _build_graph(wav_a: Path, wav_b: Path) -> AudioObject:
            def _make_bus(bus_id: int, base_id: int, seed: int) -> AudioObject:
                bus = AudioObject(name=f"Bus{bus_id}", node_id=bus_id, node_type="track", total_bars=2.0)
                for a_off in (0, 1):
                    arr_id = base_id + a_off * 10
                    arr = ArrangementObject(
                        name=f"Arr{arr_id}",
                        total_bars=2.0,
                        seed=seed + a_off,
                        node_id=arr_id,
                    )
                    arr.sections = [
                        {"start_bar": 0.0, "end_bar": 1.0, "probability": 0.85, "quant": "1_bar", "anchor": "start", "slot": "0"},
                        {"start_bar": 1.0, "end_bar": 2.0, "probability": 0.75, "quant": "1_bar", "anchor": "end", "slot": "0"},
                    ]
                    seq = SequenceObject(
                        name=f"Seq{arr_id}",
                        sequence=[1, 0, 1, 1],
                        step_length=0.5,
                        seed=seed + a_off * 3,
                        node_id=arr_id + 1,
                    )
                    smp = SampleObject(
                        name=f"Smp{arr_id}",
                        filepath=str(wav_a),
                        sample_type="one_shot",
                        selected_items=[
                            {"id": 1, "filepath": str(wav_a), "absolute_path": str(wav_a)},
                            {"id": 2, "filepath": str(wav_b), "absolute_path": str(wav_b)},
                        ],
                        pool_query="rand(0, 1)",
                        stretch_algorithm="librosa",
                        field_operators={"cents": "rand(-15, 15)", "transpose": "rand(-1, 1)"},
                        seed=seed + a_off * 7,
                        node_id=arr_id + 2,
                    )
                    seq.add_child(smp, 0.0)
                    arr.add_child(seq, 0.0)
                    bus.add_child(arr, 0.0)
                return bus

            master = AudioObject(name="Master", node_id=1, node_type="track", total_bars=2.0)
            master.add_child(_make_bus(100, 110, 42), 0.0)
            master.add_child(_make_bus(200, 210, 99), 0.0)
            return master

        with tempfile.TemporaryDirectory(prefix="sin-det-") as td:
            root = Path(td)
            sr = 8000
            t = np.linspace(0.0, 0.1, sr // 10, endpoint=False, dtype=np.float32)
            wav_a = root / "a.wav"
            wav_b = root / "b.wav"
            sf.write(str(wav_a), np.stack([0.2 * np.sin(2 * np.pi * 220 * t), 0.2 * np.cos(2 * np.pi * 220 * t)], axis=1), sr)
            sf.write(str(wav_b), np.stack([0.2 * np.sin(2 * np.pi * 330 * t), 0.2 * np.cos(2 * np.pi * 330 * t)], axis=1), sr)

            for mode in ("offline", "preview"):
                baseline_hash = None
                baseline_manifest = None
                for workers in ("1", "1", "2", "4", "8", "8"):
                    with patch.dict("os.environ", {"SIN_MAX_RENDER_WORKERS": workers}, clear=False):
                        sys_obj = System(bpm=120.0, sample_rate=sr, render_mode=mode)
                        graph = _build_graph(wav_a, wav_b)
                        with collect_runtime_trace():
                            out = graph.render(sys_obj)
                    pcm_hash = hashlib.sha256(np.ascontiguousarray(out, dtype=np.float32).tobytes()).hexdigest()
                    manifest_sig = None
                    if mode == "preview":
                        manifest_sig = {
                            nid: sorted(
                                (e.get("time"), e.get("duration"), e.get("parent_id"))
                                for e in entry.get("events", [])
                            )
                            for nid, entry in sorted(sys_obj.manifest.get("nodes", {}).items())
                        }
                    if baseline_hash is None:
                        baseline_hash = pcm_hash
                        baseline_manifest = manifest_sig
                    else:
                        self.assertEqual(pcm_hash, baseline_hash, f"PCM mismatch mode={mode} workers={workers}")
                        if mode == "preview":
                            self.assertEqual(manifest_sig, baseline_manifest, f"Manifest mismatch mode={mode} workers={workers}")
