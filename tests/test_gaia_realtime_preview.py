"""Unit tests for portable vault:// resolution and edit-aware realtime preview."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.plan_packer import pack_canonical_graph
from core.portable_paths import infer_vault_store, resolve_portable_path
from gaia import crud, database, models, project_manifest, schemas, vaults
from gaia.routers import editor as editor_router


def _write_wav(path: Path, sr: int = 48000, frames: int = 4800) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, frames / float(sr), frames, endpoint=False, dtype=np.float32)
    data = (0.25 * np.sin(2.0 * math.pi * 220.0 * t)).reshape(-1, 1)
    sf.write(str(path), data, sr, subtype="PCM_16")


class GaiaRealtimePreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault_store = self.root / "yanama"
        (self.vault_store / ".gaia").mkdir(parents=True, exist_ok=True)
        (self.vault_store / ".gaia" / "portable_vault.json").write_text('{"schema":1}', encoding="utf-8")

        self.proj_dir = self.vault_store / "my_proj"
        (self.proj_dir / ".gaia").mkdir(parents=True, exist_ok=True)

        self.mt_dir = self.proj_dir / "Full_Kit" / "YNM-loop_01"
        self.stem1 = self.mt_dir / "01_kick.wav"
        self.stem2 = self.mt_dir / "02_snare.wav"
        self.single = self.proj_dir / "Focused" / "kick_one.wav"
        _write_wav(self.stem1, frames=9600)
        _write_wav(self.stem2, frames=9600)
        _write_wav(self.single, frames=9600)

        db_path = self.root / "test.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        models.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmp.cleanup()

    def test_resolve_vault_uri_infers_vault_store_skipping_project_gaia(self) -> None:
        (self.proj_dir / "project.json").write_text("{}", encoding="utf-8")
        inferred = infer_vault_store(self.proj_dir)
        self.assertEqual(inferred, self.vault_store.resolve())

        uri = "vault://my_proj/Full_Kit/YNM-loop_01/01_kick.wav"
        resolved = resolve_portable_path(uri, project_root=self.proj_dir)
        self.assertEqual(resolved, self.stem1.resolve())
        self.assertTrue(resolved.is_file())

    def test_pack_canonical_graph_resolves_vault_uri_stems(self) -> None:
        (self.proj_dir / "project.json").write_text("{}", encoding="utf-8")
        graph = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0},
            "output": "master",
            "nodes": [
                {
                    "id": "src-1",
                    "type": "sample",
                    "properties": {
                        "node_name": "01_kick.wav",
                        "filepath": "vault://my_proj/Full_Kit/YNM-loop_01/01_kick.wav",
                        "crop_start": 0.0,
                        "crop_end": 1.0,
                    },
                },
                {"id": "ch-1", "type": "track", "properties": {"node_name": "Kick", "chain": []}},
                {
                    "id": "src-2",
                    "type": "sample",
                    "properties": {
                        "node_name": "02_snare.wav",
                        "filepath": "vault://my_proj/Full_Kit/YNM-loop_01/02_snare.wav",
                        "crop_start": 0.0,
                        "crop_end": 1.0,
                    },
                },
                {"id": "ch-2", "type": "track", "properties": {"node_name": "Snare", "chain": []}},
                {"id": "master", "type": "track", "properties": {"node_name": "Master", "chain": []}},
            ],
            "connections": [
                {"from": "src-1", "to": "ch-1", "type": "audio"},
                {"from": "ch-1", "to": "master", "type": "audio"},
                {"from": "src-2", "to": "ch-2", "type": "audio"},
                {"from": "ch-2", "to": "master", "type": "audio"},
            ],
        }
        plan = pack_canonical_graph(graph, project_root=self.proj_dir, sample_rate=48000)
        self.assertEqual(len(plan.sources), 2)
        self.assertEqual(len(plan.clips), 2)

    def test_resolve_gaia_item_preview_applies_simple_media_edits(self) -> None:
        with self.SessionLocal() as db:
            v = models.Vault(
                name="YANAMA",
                storage_key="yanama",
                custom_path=str(self.root),
                is_portable=True,
                preview="quick",
            )
            db.add(v)
            db.commit()
            db.refresh(v)

            proj = crud.create_item(
                db,
                schemas.ProjectItemCreate(
                    absolute_path=str(self.proj_dir),
                    vault_id=v.id,
                    title="my_proj",
                    project_kind="audio",
                    editor_engine="simple_media",
                ),
            )
            mt = crud.create_item(
                db,
                schemas.MultitrackItemCreate(
                    absolute_path=str(self.mt_dir),
                    vault_id=v.id,
                    parent_id=proj.id,
                    title="loop_01",
                    source_kind="managed",
                    source_path=str(self.mt_dir),
                    stems=[
                        schemas.StemInfo(filename="01_kick.wav", relative_path="01_kick.wav", absolute_path=str(self.stem1), duration_seconds=0.2, sample_rate=48000, channels=1, frames=9600),
                        schemas.StemInfo(filename="02_snare.wav", relative_path="02_snare.wav", absolute_path=str(self.stem2), duration_seconds=0.2, sample_rate=48000, channels=1, frames=9600),
                    ],
                ),
            )
            s1 = crud.create_item(
                db,
                schemas.SampleItemCreate(absolute_path=str(self.stem1), vault_id=v.id, parent_id=mt.id, title="01_kick.wav"),
            )
            s2 = crud.create_item(
                db,
                schemas.SampleItemCreate(absolute_path=str(self.stem2), vault_id=v.id, parent_id=mt.id, title="02_snare.wav"),
            )
            single = crud.create_item(
                db,
                schemas.SampleItemCreate(absolute_path=str(self.single), vault_id=v.id, parent_id=proj.id, title="kick_one.wav"),
            )

            # Save SimpleMediaEditor edits: trim 25%-75%, solo s2 (so s1 is effectively muted), master -6dB & vol 0.5
            project_manifest.write_project_session(
                db,
                proj.id,
                {
                    "engine": "simple_media",
                    "schema_version": 1,
                    "data": {
                        "active_target_id": f"item:{mt.id}",
                        "targets": {
                            f"item:{mt.id}": {
                                "main_start_frame": 2400,
                                "main_end_frame": 7200,
                                "pre_gain_db": -6.0,
                                "volume": 0.5,
                                "layers": [
                                    {"item_id": s1.id, "pre_gain_db": 3.0, "volume": 0.8, "muted": False, "solo": False},
                                    {"item_id": s2.id, "pre_gain_db": -2.0, "volume": 0.9, "muted": False, "solo": True},
                                ],
                            },
                            f"item:{single.id}": {
                                "main_start_frame": 2400,
                                "main_end_frame": 7200,
                                "pre_gain_db": 4.0,
                                "volume": 0.6,
                            },
                        },
                    },
                },
            )

            with mock.patch.object(database, "SessionLocal", self.SessionLocal):
                mt_spec = editor_router._resolve_gaia_item_preview(mt.id)
                self.assertIsNotNone(mt_spec)
                self.assertEqual(mt_spec["kind"], "canonical")
                nodes = {n["id"]: n["properties"] for n in mt_spec["graph"]["nodes"]}
                self.assertAlmostEqual(nodes[f"src-{s1.id}"]["crop_start"], 0.25, places=4)
                self.assertAlmostEqual(nodes[f"src-{s1.id}"]["crop_end"], 0.75, places=4)
                # s2 is soloed => ch-s1 muted, ch-s2 unmuted
                ch1_mute = next(c for c in nodes[f"ch-{s1.id}"]["chain"] if c["id"] == "mute")
                ch2_mute = next(c for c in nodes[f"ch-{s2.id}"]["chain"] if c["id"] == "mute")
                self.assertTrue(ch1_mute["enabled"])
                self.assertFalse(ch2_mute["enabled"])
                master_fader = next(c for c in nodes["master"]["chain"] if c["id"] == "fader")
                self.assertAlmostEqual(master_fader["params"]["gain"], 0.5, places=4)

                single_spec = editor_router._resolve_gaia_item_preview(single.id)
                self.assertIsNotNone(single_spec)
                self.assertEqual(single_spec["kind"], "file")
                self.assertAlmostEqual(single_spec["pre_gain_db"], 4.0, places=4)
                self.assertAlmostEqual(single_spec["volume"], 0.6, places=4)
                self.assertAlmostEqual(single_spec["crop_start"], 0.25, places=4)
                self.assertAlmostEqual(single_spec["crop_end"], 0.75, places=4)

    def test_realtime_host_persistent_monitor_bus_and_unity_peaks(self) -> None:
        from core.realtime_host import RealtimeAudioHost

        host = RealtimeAudioHost(name="test-monitor")
        try:
            # Persists before any engine or plan exists
            self.assertTrue(host.set_param("__monitor__", "volume", 0.35, 0.0))
            self.assertTrue(host.set_param("__monitor__", "mute", 1.0, 0.0))
            self.assertAlmostEqual(host._monitor_volume, 0.35, places=4)
            self.assertTrue(host._monitor_muted)

            # preview_file attaches __monitor__ while keeping offline peaks unscaled
            pv_res = host.preview_file(str(self.single), play=False, compute_peaks=True, peak_columns=32)
            self.assertTrue(pv_res.get("ok"), f"preview_file failed: {pv_res}")
            self.assertIn("__monitor__", host._active_plan.bus_id_map)
            mon_bid = host._active_plan.bus_id_map["__monitor__"]
            mon_bus = next(b for b in host._active_plan.buses if b.bus_id == mon_bid)
            self.assertEqual(mon_bus.parent_bus_id, 0)
            self.assertEqual(mon_bus.volume, 1.0)
            self.assertFalse(mon_bus.muted)
            self.assertGreater(max(abs(v) for v in (pv_res.get("master_peaks") or [0.0])), 0.1)

            # Monitor edits do not touch the preview bus edit gain
            self.assertTrue(host.set_param("preview", "volume", 0.8, 0.0))
            self.assertTrue(host.set_param("__monitor__", "volume", 0.25, 0.0))
            prev_bus = next(b for b in host._active_plan.buses if b.node_key == "preview")
            self.assertAlmostEqual(prev_bus.volume, 0.8, places=4)
            self.assertEqual(mon_bus.volume, 1.0)

            # load_canonical_plan attaches __monitor__ without disturbing master bus
            graph = {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120.0},
                "output": "master",
                "nodes": [
                    {
                        "id": "src-1",
                        "type": "sample",
                        "properties": {
                            "node_name": "01_kick.wav",
                            "filepath": str(self.stem1),
                            "crop_start": 0.0,
                            "crop_end": 1.0,
                        },
                    },
                    {"id": "master", "type": "track", "properties": {"node_name": "Master", "chain": []}},
                ],
                "connections": [{"from": "src-1", "to": "master", "type": "audio"}],
            }
            canon_res = host.load_canonical_plan(graph)
            self.assertTrue(canon_res.get("ok"), f"load_canonical_plan failed: {canon_res}")
            self.assertIn("__monitor__", canon_res["bus_ids"])
            master_bus = next(b for b in host._active_plan.buses if b.node_key == "master")
            canon_mon_bid = host._active_plan.bus_id_map["__monitor__"]
            self.assertEqual(master_bus.parent_bus_id, canon_mon_bid)
        finally:
            host.shutdown()


if __name__ == "__main__":
    unittest.main()
