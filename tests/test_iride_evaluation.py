"""Tests for unified evaluation-native IRIDE spectrum, live probes, and post-FX peak evaluator."""

from __future__ import annotations

import ctypes
from pathlib import Path
import tempfile
import time
import unittest
import numpy as np
import soundfile as sf

from core.audio_engine import is_native_engine_available
from core.peak_evaluator import PlanPeakEvaluator
from core.realtime_host import RealtimeAudioHost
from core.render_plan import (
    SIN_PROC_CLIPPER,
    SIN_PROC_COMP,
    BusSpec,
    ChainStageSpec,
    ClipSpec,
    SinRenderPlan,
    SourceSpec,
)
from core.spectrum import SPECTRUM_MAX_FREQ, SPECTRUM_MIN_FREQ, SPECTRUM_NUM_BANDS, compute_log_spectrum_4096


def _sine(freq_hz: float, dur_sec: float, sr: int = 48000, amp: float = 0.5) -> np.ndarray:
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    return (amp * np.sin(2.0 * np.pi * float(freq_hz) * t)).astype(np.float32)


def _band_freq(idx: int) -> float:
    return SPECTRUM_MIN_FREQ * ((SPECTRUM_MAX_FREQ / SPECTRUM_MIN_FREQ) ** ((idx + 0.5) / SPECTRUM_NUM_BANDS))


class TestIrideEvaluation(unittest.TestCase):
    def test_spectrum_4096_resolves_low_fundamentals_and_peak_hz(self):
        sr = 48000
        s55 = _sine(55.0, 0.25, sr=sr, amp=0.5)
        s65 = _sine(65.4, 0.25, sr=sr, amp=0.5)
        s82 = _sine(82.4, 0.25, sr=sr, amp=0.5)

        b55, f55 = compute_log_spectrum_4096(s55, sr)
        b65, f65 = compute_log_spectrum_4096(s65, sr)
        b82, f82 = compute_log_spectrum_4096(s82, sr)

        self.assertEqual(len(b55), SPECTRUM_NUM_BANDS)
        self.assertLessEqual(abs(f55 - 55.0), 1.5)
        self.assertLessEqual(abs(f65 - 65.4), 1.5)
        self.assertLessEqual(abs(f82 - 82.4), 1.5)

        idx55 = int(np.argmax(b55))
        idx65 = int(np.argmax(b65))
        idx82 = int(np.argmax(b82))
        self.assertLess(idx55, idx65)
        self.assertLess(idx65, idx82)
        self.assertLess(abs(_band_freq(idx55) - 55.0), 6.0)
        self.assertLess(abs(_band_freq(idx82) - 82.4), 8.0)

        full_bands, _ = compute_log_spectrum_4096(_sine(440.0, 0.2, sr=sr, amp=1.0), sr)
        self.assertGreaterEqual(max(full_bands), 250)
        sil_bands, sil_hz = compute_log_spectrum_4096(np.zeros(4096, dtype=np.float32), sr)
        self.assertEqual(sil_bands, [])
        self.assertEqual(sil_hz, 0.0)

    @unittest.skipUnless(is_native_engine_available(), "Native libsin_dsp unavailable")
    def test_peak_evaluator_continuous_and_proxy_modes_reflect_fx(self):
        sr = 48000
        ev = PlanPeakEvaluator()
        try:
            # 1. Continuous mode (dur = 2.0s <= 12s)
            s1 = _sine(200.0, 2.0, sr=sr, amp=0.8)
            s2 = _sine(1000.0, 2.0, sr=sr, amp=0.2)
            plan_short = SinRenderPlan(
                sample_rate=sr,
                bpm=120.0,
                explicit_duration_sec=2.0,
                sources=[
                    SourceSpec(source_id=1, pcm=np.stack([s1, s1]), sample_rate=sr, num_frames=s1.shape[0], content_hash=11),
                    SourceSpec(source_id=2, pcm=np.stack([s2, s2]), sample_rate=sr, num_frames=s2.shape[0], content_hash=22),
                ],
                buses=[
                    BusSpec(bus_id=10, parent_bus_id=20, node_key="ch-1", node_type="track"),
                    BusSpec(bus_id=11, parent_bus_id=20, node_key="ch-2", node_type="track"),
                    BusSpec(bus_id=20, parent_bus_id=1, node_key="grp-1", node_type="track"),
                    BusSpec(bus_id=1, parent_bus_id=0, node_key="master", node_type="track"),
                ],
                clips=[
                    ClipSpec(clip_id=1, source_id=1, target_bus_id=10, timeline_start_frame=0, timeline_length_frames=s1.shape[0]),
                    ClipSpec(clip_id=2, source_id=2, target_bus_id=11, timeline_start_frame=0, timeline_length_frames=s2.shape[0]),
                ],
                stages=[
                    ChainStageSpec(bus_id=10, stage_index=0, processor_type=SIN_PROC_CLIPPER, enabled=True, params=[0.0, 0.0, -12.0, 0.5, 0.0]),
                ],
                bus_id_map={"ch-1": 10, "ch-2": 11, "grp-1": 20, "master": 1},
                bus_key_map={10: "ch-1", 11: "ch-2", 20: "grp-1", 1: "master"},
            )

            m_clip, b_clip = ev.evaluate(plan_short, 2.0, 0.0, 2.0, 64)
            max_ch1_clip = max(abs(x) for x in b_clip["ch-1"])
            max_ch2_clip = max(abs(x) for x in b_clip["ch-2"])
            max_grp_clip = max(abs(x) for x in b_clip["grp-1"])
            self.assertGreaterEqual(max_ch1_clip, 0.22)
            self.assertLessEqual(max_ch1_clip, 0.27)
            self.assertGreaterEqual(max_ch2_clip, 0.18)
            self.assertLessEqual(max_ch2_clip, 0.22)
            self.assertLess(max_grp_clip, 0.50)

            plan_short.stages[0].enabled = False
            m_byp, b_byp = ev.evaluate(plan_short, 2.0, 0.0, 2.0, 64)
            self.assertGreater(max(abs(x) for x in b_byp["ch-1"]), 0.75)
            self.assertGreater(max(abs(x) for x in b_byp["grp-1"]), 0.85)
            self.assertGreater(max(abs(x) for x in m_byp), 0.85)
            self.assertLess(abs(max(abs(x) for x in b_byp["ch-2"]) - max_ch2_clip), 0.01)

            # 2. Strided sampled-window proxy mode (dur = 30.0s > 12s)
            s_long1 = _sine(150.0, 30.0, sr=sr, amp=0.8)
            s_long2 = _sine(2000.0, 30.0, sr=sr, amp=0.2)
            plan_long = SinRenderPlan(
                sample_rate=sr,
                bpm=120.0,
                explicit_duration_sec=30.0,
                sources=[
                    SourceSpec(source_id=1, pcm=np.stack([s_long1, s_long1]), sample_rate=sr, num_frames=s_long1.shape[0], content_hash=33),
                    SourceSpec(source_id=2, pcm=np.stack([s_long2, s_long2]), sample_rate=sr, num_frames=s_long2.shape[0], content_hash=44),
                ],
                buses=list(plan_short.buses),
                clips=[
                    ClipSpec(clip_id=1, source_id=1, target_bus_id=10, timeline_start_frame=0, timeline_length_frames=s_long1.shape[0]),
                    ClipSpec(clip_id=2, source_id=2, target_bus_id=11, timeline_start_frame=0, timeline_length_frames=s_long2.shape[0]),
                ],
                stages=[
                    ChainStageSpec(bus_id=10, stage_index=0, processor_type=SIN_PROC_COMP, enabled=True, params=[-24.0, 8.0, 1.0, 50.0, 0.0, 0.0, 100.0]),
                ],
                bus_id_map=dict(plan_short.bus_id_map),
                bus_key_map=dict(plan_short.bus_key_map),
            )
            m_long_comp, b_long_comp = ev.evaluate(plan_long, 30.0, 0.0, 30.0, 64)
            ch1_comp_peak = max(abs(x) for x in b_long_comp["ch-1"][8:])
            self.assertLess(ch1_comp_peak, 0.35)

            plan_long.stages[0].enabled = False
            m_long_byp, b_long_byp = ev.evaluate(plan_long, 30.0, 0.0, 30.0, 64)
            self.assertGreater(max(abs(x) for x in b_long_byp["ch-1"]), 0.75)
            self.assertGreater(max(abs(x) for x in m_long_byp), max(abs(x) for x in m_long_comp))
        finally:
            ev.close()

    @unittest.skipUnless(is_native_engine_available(), "Native libsin_dsp unavailable")
    def test_realtime_host_isolated_node_probes(self):
        sr = 48000
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bass_path = tmp_path / "bass.wav"
            treble_path = tmp_path / "treble.wav"
            sf.write(str(bass_path), _sine(60.0, 1.0, sr=sr, amp=0.5), sr)
            sf.write(str(treble_path), _sine(5000.0, 1.0, sr=sr, amp=0.5), sr)

            host = RealtimeAudioHost(name="test-probes", sample_rate=sr, include_scope=True)
            try:
                model = {
                    "node_id": 3,
                    "node_name": "Master Output",
                    "node_type": "track",
                    "bpm": 120.0,
                    "total_bars": 0.5,
                    "children": [
                        {
                            "node_id": 1,
                            "node_name": "Bass",
                            "node_type": "sample",
                            "filepath": str(bass_path),
                            "sample_type": "loop",
                            "stretch_mode": "off",
                        },
                        {
                            "node_id": 2,
                            "node_name": "Treble",
                            "node_type": "sample",
                            "filepath": str(treble_path),
                            "sample_type": "loop",
                            "stretch_mode": "off",
                        },
                    ],
                }
                res = host.load_node_model_plan(model, compute_peaks=False)
                self.assertTrue(res["ok"])

                host.set_probes([{"node_id": "1", "stage_index": -1}])
                eng = host._engine
                self.assertIsNotNone(eng)
                eng.set_transport(playing=True, seek_sec=0.0, loop_enabled=True)

                if eng.is_device_running():
                    time.sleep(0.14)
                    deadline = time.perf_counter() + 1.5
                    while time.perf_counter() < deadline:
                        tel = host.read_telemetry()
                        if "1" in tel.get("node_spectra", {}):
                            break
                        time.sleep(0.02)
                else:
                    out_l = np.zeros(2048, dtype=np.float32)
                    out_r = np.zeros(2048, dtype=np.float32)
                    pl = out_l.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
                    pr = out_r.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
                    for _ in range(3):
                        eng._lib.sin_engine_process(eng._handle, pl, pr, 2048)

                tel = host.read_telemetry()
                self.assertIn("1", tel["node_spectra"])
                self.assertNotIn("2", tel["node_spectra"])
                self.assertNotIn("3", tel["node_spectra"])
                self.assertLessEqual(abs(tel["node_peak_freqs"].get("1", 0.0) - 60.0), 2.0)
            finally:
                host.shutdown()


if __name__ == "__main__":
    unittest.main()
