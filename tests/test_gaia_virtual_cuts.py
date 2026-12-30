"""Unit tests for the unified Virtual Cut (`.gcut`) architecture across core, GAIA, SIN, and CLI."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import dsp, virtual_cut
from core.plan_packer import pack_canonical_graph
from gaia import crud, models, portable_vaults, reconciler, schemas, vaults
from gaia.editor.engines import simple_media


def _make_tone_wav(path: Path, freq_hz: float, sr: int = 48000, seconds: float = 1.0, amp: float = 0.25) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(sr * seconds)
    t = np.linspace(0.0, seconds, frames, endpoint=False, dtype=np.float32)
    data = (amp * np.sin(2.0 * math.pi * freq_hz * t)).reshape(-1, 1)
    sf.write(str(path), data, sr, subtype="PCM_24")


class GaiaVirtualCutsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src_root = self.root / "src_vault_root"
        self.dst_root = self.root / "dst_vault_root"
        self.src_root.mkdir(parents=True, exist_ok=True)
        self.dst_root.mkdir(parents=True, exist_ok=True)

        db_path = self.root / "test.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        models.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        with self.SessionLocal() as db:
            self.src_vault = vaults.create_vault(db, "SRC", None, path=str(self.src_root), is_portable=True)
            self.dst_vault = vaults.create_vault(db, "DST", None, path=str(self.dst_root), is_portable=True)
            self.src_store = vaults.vault_store(self.src_vault).resolve()
            self.dst_store = vaults.vault_store(self.dst_vault).resolve()

            self.kick_path = self.src_store / "kick.wav"
            self.snare_path = self.src_store / "snare.wav"
            _make_tone_wav(self.kick_path, 80.0, seconds=2.0, amp=0.25)
            _make_tone_wav(self.snare_path, 220.0, seconds=2.0, amp=0.20)

            self.kick = crud.create_item(
                db, schemas.SampleItemCreate(absolute_path=str(self.kick_path), vault_id=self.src_vault.id, title="kick.wav")
            )
            self.snare = crud.create_item(
                db, schemas.SampleItemCreate(absolute_path=str(self.snare_path), vault_id=self.src_vault.id, title="snare.wav")
            )

            self.proj_dir = self.dst_store / "pack"
            self.sub_dir = self.proj_dir / "Loops"
            self.sub_dir.mkdir(parents=True, exist_ok=True)
            self.proj = crud.create_item(
                db,
                schemas.ProjectItemCreate(
                    absolute_path=str(self.proj_dir),
                    vault_id=self.dst_vault.id,
                    title="pack",
                    project_kind="audio",
                    editor_engine="simple_media",
                ),
            )
            self.folder = crud.create_item(
                db,
                schemas.FolderItemCreate(
                    absolute_path=str(self.sub_dir),
                    vault_id=self.dst_vault.id,
                    parent_id=self.proj.id,
                    title="Loops",
                    source_kind="managed",
                    source_path=str(self.sub_dir),
                ),
            )
            self.src_vault_id = self.src_vault.id
            self.dst_vault_id = self.dst_vault.id
            self.src_vault_uid = self.src_vault.vault_uid
            self.dst_vault_uid = self.dst_vault.vault_uid
            self.proj_id = self.proj.id
            self.folder_id = self.folder.id
            self.kick_id = self.kick.id
            self.snare_id = self.snare.id
        stores = {self.src_vault_uid: self.src_store, self.dst_vault_uid: self.dst_store}
        virtual_cut.register_vault_store_resolver(lambda uid: stores.get(uid))

    def tearDown(self) -> None:
        virtual_cut.register_vault_store_resolver(None)
        self.engine.dispose()
        self._tmp.cleanup()

    def test_virtual_single_and_multitrack_lifecycle(self) -> None:
        with self.SessionLocal() as db:
            # 1) Create virtual single-track .gcut directly inside project subfolder
            req_single = schemas.MediaExportRequest(
                source_item_id=self.kick_id,
                segments=[schemas.MediaEditSegment(id="s1", label="kick_cut", start_frame=4800, end_frame=19200)],
                normalize=True,
                target_peak_db=-1.0,
                export_mode="mix",
                virtual=True,
                destination=schemas.MediaExportDestination(
                    mode="project",
                    project_id=self.proj_id,
                    folder_id=self.folder_id,
                    filename="YNM",
                    existing_output="new_version",
                    set_master=False,
                    link_sources=False,
                ),
            )
            res_s = simple_media.export_media(db, req_single)
            self.assertTrue(res_s["virtual"])
            s_item_id = int(res_s["items"][0]["id"])
            s_gcut = Path(res_s["exported_paths"][0])
            self.assertTrue(s_gcut.is_file())
            self.assertEqual(s_gcut.suffix, ".gcut")

            # 2) Create virtual multitrack .gcut (zero child WAVs!)
            req_mt = schemas.MediaExportRequest(
                source_item_id=self.kick_id,
                segments=[schemas.MediaEditSegment(id="m1", label="kit_cut", start_frame=0, end_frame=24000)],
                layers=[
                    schemas.MediaEditLayer(item_id=self.kick_id, pre_gain_db=0.0, volume=1.0, muted=False),
                    schemas.MediaEditLayer(item_id=self.snare_id, pre_gain_db=-3.0, volume=0.9, muted=False),
                ],
                normalize=True,
                target_peak_db=-1.0,
                export_mode="multitrack",
                virtual=True,
                destination=schemas.MediaExportDestination(
                    mode="project",
                    project_id=self.proj_id,
                    folder_id=self.folder_id,
                    filename="YNM",
                    existing_output="new_version",
                    set_master=False,
                    link_sources=False,
                ),
            )
            res_mt = simple_media.export_media(db, req_mt)
            mt_item_id = int(res_mt["items"][0]["id"])
            mt_gcut = Path(res_mt["exported_paths"][0])
            self.assertTrue(mt_gcut.is_file())
            self.assertEqual(mt_gcut.suffix, ".gcut")
            # Zero WAV files created in destination vault!
            self.assertEqual(list(self.dst_store.rglob("*.wav")), [])
            # Zero child DB rows created under virtual multitrack!
            self.assertEqual(db.query(models.Item).filter(models.Item.parent_id == mt_item_id).count(), 0)

            # 3) Reconciler sees .gcut items cleanly 1-1
            sync_st = reconciler.scan_vault_discrepancies(db, self.dst_vault_id)
            self.assertTrue(sync_st["in_sync"], f"Discrepancies: {sync_st}")
            self.assertEqual(sync_st["total_discrepancies"], 0)

            # 4) SIN core.dsp.load_sample decodes virtual .gcut directly into RAM normalized to -1 dB
            pcm_s, dur_s = dsp.load_sample(s_gcut, target_sr=48000)
            self.assertAlmostEqual(dur_s, 0.3, places=3)
            pk_db = 20.0 * math.log10(float(np.max(np.abs(pcm_s))))
            self.assertAlmostEqual(pk_db, -1.0, places=1)

            # 5) pack_canonical_graph loads virtual multitrack layers as RAM SourceSpec.pcm (no filepath!)
            #    AND build_project_session opens childless virtual multitrack targets cleanly
            mt_item = crud.get_item(db, mt_item_id)
            session = simple_media.simple_media_engine.build_project_session(
                db, crud.get_item(db, self.proj_id), target_id=f"item:{mt_item_id}"
            )
            self.assertEqual(session["current_target"]["item_id"], mt_item_id)
            self.assertTrue(session["current_target"]["is_virtual_cut"])
            desc = simple_media._describe_multitrack_target(mt_item)
            self.assertTrue(desc["is_virtual_cut"])
            plan = pack_canonical_graph(desc["realtime_graph"], project_root=self.proj_dir, sample_rate=48000)
            self.assertEqual(len(plan.sources), 2)
            for src in plan.sources:
                self.assertIsNotNone(src.pcm)
                self.assertIsNone(src.filepath)

            # 6) Instant recut on virtual single-track (replace) updates .gcut in place
            rc_res = simple_media.recut_item(
                db,
                s_item_id,
                schemas.RecutRequest(start_frame=0, end_frame=24000, mode="replace"),
            )
            self.assertEqual(rc_res["mode"], "replace")
            meta_after = virtual_cut.cut_metadata(s_gcut)
            self.assertAlmostEqual(meta_after["duration_seconds"], 0.5, places=3)

            # 7) Materialize recursively converts both virtual cuts to real WAV / multitrack dir in place
            mat = simple_media.materialize_items(db, [self.folder_id], recursive=True, output_format="wav")
            self.assertEqual(mat["count"], 2)
            self.assertEqual(mat["failed"], 0)
            self.assertFalse(s_gcut.exists())
            self.assertFalse(mt_gcut.exists())

            s_after = crud.get_item(db, s_item_id)
            mt_after = crud.get_item(db, mt_item_id)
            self.assertTrue(Path(s_after.absolute_path).suffix == ".wav" and Path(s_after.absolute_path).is_file())
            self.assertTrue(Path(mt_after.absolute_path).is_dir())
            self.assertFalse(bool((s_after.attributes or {}).get("virtual_cut")))
            self.assertFalse(bool((mt_after.attributes or {}).get("virtual_cut")))
            self.assertEqual(db.query(models.Item).filter(models.Item.parent_id == mt_item_id).count(), 2)
            # Preserved cut_origin for future Adjust in Original!
            self.assertIsInstance((s_after.attributes or {}).get("cut_origin"), dict)
            self.assertIsInstance((mt_after.attributes or {}).get("cut_origin"), dict)

            sync_end = reconciler.scan_vault_discrepancies(db, self.dst_vault_id)
            self.assertTrue(sync_end["in_sync"], f"End discrepancies: {sync_end}")


if __name__ == "__main__":
    unittest.main()
