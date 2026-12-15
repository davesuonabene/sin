"""Tests for GAIA type-dispatched track loudness & true-peak analysis."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import math
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from gaia import catalog, crud, database, integrity, models, schemas, track_analyzer, type_analyzers, vaults
from gaia.routers import catalog as catalog_router, items as items_router
from tests.support import GaiaTestCase


def _write_sine_wav(
    path: Path,
    *,
    amplitude_db: float = -6.0,
    duration_seconds: float = 4.0,
    sample_rate: int = 44100,
    freq_hz: float = 1000.0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    amplitude = 10.0 ** (amplitude_db / 20.0)
    total_frames = int(round(sample_rate * duration_seconds))
    frames_bytes = bytearray()
    two_pi_f = 2.0 * math.pi * freq_hz / sample_rate
    for i in range(total_frames):
        sample = max(-1.0, min(1.0, amplitude * math.sin(two_pi_f * i)))
        pcm = int(round(sample * 32767.0))
        frames_bytes.extend(struct.pack("<hh", pcm, pcm))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames_bytes))
    return path


class TestTrackAnalyzerUnit(unittest.TestCase):
    def test_parse_ebur128_output_normal_track(self):
        stderr = """
[Parsed_ebur128_0 @ 000001] t: 0.4   TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:  0.0 LU  FTPK: -inf dBFS  TPK: -inf dBFS
[Parsed_ebur128_0 @ 000001] t: 1.0   TARGET:-23 LUFS    M: -14.0 S: -16.0     I: -15.0 LUFS       LRA:  2.0 LU  FTPK: -2.0 dBFS  TPK: -1.5 dBFS
[Parsed_ebur128_0 @ 000001] t: 2.0   TARGET:-23 LUFS    M: -10.5 S: -12.0     I: -13.5 LUFS       LRA:  3.0 LU  FTPK: -1.2 dBFS  TPK: -1.1 dBFS
[Parsed_ebur128_0 @ 000001] t: 3.0   TARGET:-23 LUFS    M: -11.5 S: -13.0     I: -13.2 LUFS       LRA:  3.0 LU  FTPK: -1.3 dBFS  TPK: -1.1 dBFS
[Parsed_ebur128_0 @ 000001] t: 4.0   TARGET:-23 LUFS    M: -12.5 S: -14.0     I: -13.4 LUFS       LRA:  3.0 LU  FTPK: -1.4 dBFS  TPK: -1.1 dBFS
[Parsed_ebur128_0 @ 000001] Summary:
  Integrated loudness:
    I:         -13.4 LUFS
    Threshold: -23.4 LUFS
  Loudness range:
    LRA:         3.0 LU
  True peak:
    Peak:       -1.1 dBFS
"""
        metrics = track_analyzer.parse_ebur128_output(stderr)
        self.assertEqual(metrics["lufs_integrated"], -13.4)
        self.assertEqual(metrics["lufs_short_term_max"], -12.0)
        self.assertEqual(metrics["lufs_momentary_max"], -10.5)
        # Median of [-16.0, -12.0, -13.0, -14.0] is (-14.0 + -13.0) / 2 = -13.5 (silence frame -120.7 excluded)
        self.assertEqual(metrics["lufs_median"], -13.5)
        self.assertEqual(metrics["true_peak_dbtp"], -1.1)

    def test_parse_ebur128_output_digital_silence(self):
        stderr = """
[Parsed_ebur128_0 @ 000001] t: 1.699977   TARGET:-23 LUFS    M:-163.2 S:-120.7     I: -70.0 LUFS       LRA:  0.0 LU  FTPK:  -inf  -inf dBFS  TPK:  -inf  -inf dBFS
[Parsed_ebur128_0 @ 000001] Summary:
  Integrated loudness:
    I:         -70.0 LUFS
    Threshold:   0.0 LUFS
  True peak:
    Peak:       -inf dBFS
"""
        metrics = track_analyzer.parse_ebur128_output(stderr)
        self.assertIsNone(metrics["lufs_integrated"])
        self.assertIsNone(metrics["lufs_short_term_max"])
        self.assertIsNone(metrics["lufs_momentary_max"])
        self.assertIsNone(metrics["lufs_median"])
        self.assertIsNone(metrics["true_peak_dbtp"])


class TestGaiaTrackAnalysis(GaiaTestCase):
    def _make_client(self) -> TestClient:
        app = FastAPI()
        app.include_router(items_router.router)
        app.include_router(catalog_router.router)

        def _override_db():
            yield self.db

        app.dependency_overrides[database.get_db] = _override_db
        return TestClient(app)

    def test_analyze_track_loudness_real_wav(self):
        wav_path = _write_sine_wav(self.temp_path / "sine_minus6db.wav", amplitude_db=-6.0, duration_seconds=4.0)
        metrics = track_analyzer.analyze_track_loudness(wav_path)
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertIsNotNone(metrics[field], f"Expected {field} to be populated")
            self.assertTrue(math.isfinite(metrics[field]))
        # 1 kHz stereo sine at -6 dBFS has True Peak near -6.0 dBTP and LUFS near -6.0 LUFS (stereo L+R power sum)
        self.assertAlmostEqual(metrics["true_peak_dbtp"], -6.0, delta=0.5)
        self.assertAlmostEqual(metrics["lufs_integrated"], -6.0, delta=1.0)
        self.assertGreaterEqual(metrics["lufs_momentary_max"], metrics["lufs_short_term_max"] - 0.5)

    def test_analyze_endpoint_populates_track_and_skips_sample(self):
        client = self._make_client()
        store = vaults.vault_store(self.vault)
        track_path = _write_sine_wav(store / "Mixdown_Master.wav", amplitude_db=-6.0, duration_seconds=4.0)
        sample_path = _write_sine_wav(store / "Kick_OneShot.wav", amplitude_db=-6.0, duration_seconds=4.0)

        track_item = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(track_path.resolve()),
                vault_id=self.vault.id,
                type="track",
            ),
        )
        sample_item = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(sample_path.resolve()),
                vault_id=self.vault.id,
                type="sample",
            ),
        )

        res_track = client.post(f"/items/{track_item.id}/analyze")
        self.assertEqual(res_track.status_code, 200, res_track.text)
        track_payload = res_track.json()
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertIsNotNone(track_payload[field])

        res_get = client.get(f"/items/{track_item.id}")
        self.assertEqual(res_get.status_code, 200)
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertEqual(res_get.json()[field], track_payload[field])

        res_summary = client.get(f"/items/summaries?vault_id={self.vault.id}")
        self.assertEqual(res_summary.status_code, 200)
        summary_by_id = {row["id"]: row for row in res_summary.json()}
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertEqual(summary_by_id[track_item.id][field], track_payload[field])

        snap_doc = catalog.build_snapshot_dict(self.db, vault_id=self.vault.id)
        extra_idx = snap_doc["columns"].index("extra")
        id_idx = snap_doc["columns"].index("id")
        snap_rows = {row[id_idx]: row[extra_idx] for row in snap_doc["rows"]}
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertEqual(snap_rows[track_item.id][field], track_payload[field])

        # Samples must NOT receive track loudness metrics
        res_sample = client.post(f"/items/{sample_item.id}/analyze")
        self.assertEqual(res_sample.status_code, 200, res_sample.text)
        sample_payload = res_sample.json()
        for field in track_analyzer.TRACK_LOUDNESS_FIELDS:
            self.assertIsNone(sample_payload.get(field))

    def test_reclassify_audio_to_track_auto_analyzes_and_explicit_reanalyze_recomputes(self):
        client = self._make_client()
        store = vaults.vault_store(self.vault)
        audio_path = _write_sine_wav(store / "Demo_Bounce.wav", amplitude_db=-6.0, duration_seconds=4.0)
        audio_item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(audio_path.resolve()),
                vault_id=self.vault.id,
                type="audio",
            ),
        )

        # Reclassify audio -> track: automatically runs track loudness analysis when empty
        reclass_res = client.patch(f"/items/{audio_item.id}", json={"type": "track"})
        self.assertEqual(reclass_res.status_code, 200, reclass_res.text)
        first_payload = reclass_res.json()
        self.assertEqual(first_payload["type"], "track")
        self.assertIsNotNone(first_payload["lufs_integrated"])
        self.assertAlmostEqual(first_payload["true_peak_dbtp"], -6.0, delta=0.5)

        # Overwrite WAV with quieter -18 dBFS signal and explicitly re-analyze
        _write_sine_wav(audio_path, amplitude_db=-18.0, duration_seconds=4.0)
        reanalyze_res = client.post(f"/items/{audio_item.id}/analyze")
        self.assertEqual(reanalyze_res.status_code, 200, reanalyze_res.text)
        second_payload = reanalyze_res.json()
        self.assertAlmostEqual(second_payload["true_peak_dbtp"], -18.0, delta=0.5)
        self.assertLess(second_payload["lufs_integrated"], first_payload["lufs_integrated"] - 8.0)

    def test_hash_caching_skips_ffmpeg_when_force_false(self):
        store = vaults.vault_store(self.vault)
        track_path = _write_sine_wav(store / "Cached_Track.wav", amplitude_db=-6.0, duration_seconds=4.0)
        file_hash = integrity.calculate_file_hash(str(track_path))
        track_item = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(track_path.resolve()),
                vault_id=self.vault.id,
                type="track",
                file_hash=file_hash,
            ),
        )
        items_router._analyze_and_update_item(self.db, track_item)
        refreshed = crud.get_item(self.db, track_item.id)
        self.assertIsNotNone(refreshed.lufs_integrated)

        with patch("gaia.track_analyzer.analyze_track_loudness", side_effect=AssertionError("Should skip ffmpeg")):
            analysis = type_analyzers.analyze_item_by_type(
                track_path,
                "track",
                db_item=refreshed,
                force=False,
                file_hash=file_hash,
            )
        self.assertEqual(analysis["lufs_integrated"], refreshed.lufs_integrated)
        self.assertEqual(analysis["true_peak_dbtp"], refreshed.true_peak_dbtp)

    def test_migrate_track_loudness_is_idempotent_on_legacy_table(self):
        legacy_db_path = self.temp_path / "legacy_track.db"
        legacy_engine = create_engine(f"sqlite:///{legacy_db_path}")
        self.addCleanup(legacy_engine.dispose)
        with legacy_engine.begin() as conn:
            conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE audio_items (id INTEGER PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE track_items (id INTEGER PRIMARY KEY)"))

        database.migrate_track_loudness(legacy_engine)
        database.migrate_track_loudness(legacy_engine)
        cols = {c["name"] for c in inspect(legacy_engine).get_columns("track_items")}
        for field in (*track_analyzer.TRACK_LOUDNESS_FIELDS, "loudness_file_hash"):
            self.assertIn(field, cols)
