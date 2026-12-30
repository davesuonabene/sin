"""Tests for multitrack layer cut & export, explicit sibling layers, portable sync, and CLI."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from gaia import (
    crud,
    database,
    integrity,
    main,
    models,
    project_service,
    reconciler,
    reference_service,
    schemas,
    vaults,
)
from gaia.cli import main as gaia_cli_main
from gaia.cli.client import GaiaCliError, GaiaClient
from gaia.editor.engines import simple_media
from tests.support import GaiaTestCase
from tests.test_gaia_agent_api import AsgiClient


class TestGaiaMultitrackExport(GaiaTestCase):
    def _write_mono_wav(self, path: Path, samples: np.ndarray, sr: int = 48000) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(path), samples.astype(np.float32), sr, subtype="PCM_24")
        return path

    def _register_audio(self, path: Path, vault_id: int, parent_id: int | None = None, item_type: str = "sample"):
        common = {
            "absolute_path": str(path.resolve()),
            "vault_id": vault_id,
            "parent_id": parent_id,
            "file_hash": integrity.calculate_file_hash(str(path)),
            "size_bytes": path.stat().st_size,
            "mime_type": "audio/wav",
        }
        if item_type == "sample":
            return crud.create_item(self.db, schemas.SampleItemCreate(**common))
        return crud.create_item(self.db, schemas.AudioItemCreate(**common))

    def _make_multitrack_source(self, sr: int = 48000, seconds: float = 1.0):
        n = int(sr * seconds)
        t = np.linspace(0, seconds, n, endpoint=False)
        # Kick is louder (0.4 peak), OH is quieter (0.1 peak) so ratio == 4.0
        kick_sig = (0.4 * np.sin(2 * np.pi * 60 * t)).astype(np.float32)
        oh_sig = (0.1 * np.sin(2 * np.pi * 2000 * t)).astype(np.float32)
        mt_dir = vaults.vault_store(self.vault) / "src_mt"
        kick_p = self._write_mono_wav(mt_dir / "1 KK 0001.wav", kick_sig, sr)
        oh_p = self._write_mono_wav(mt_dir / "5 OH L 0001.wav", oh_sig, sr)
        stems = [
            schemas.StemInfo(
                filename=p.name,
                relative_path=p.name,
                absolute_path=str(p.resolve()),
                duration_seconds=seconds,
                sample_rate=sr,
                channels=1,
                frames=n,
                stem_type=p.stem,
            )
            for p in (kick_p, oh_p)
        ]
        mt = crud.create_item(
            self.db,
            schemas.MultitrackItemCreate(
                absolute_path=str(mt_dir.resolve()),
                vault_id=self.vault.id,
                title="src_mt",
                source_kind="managed",
                source_path=str(mt_dir.resolve()),
                stems=stems,
                is_valid_length=True,
                length_variance=0.0,
            ),
        )
        kick_item = self._register_audio(kick_p, self.vault.id, parent_id=mt.id)
        oh_item = self._register_audio(oh_p, self.vault.id, parent_id=mt.id)
        return mt, kick_item, oh_item

    def test_multitrack_export_preserves_channels_ratio_and_reconciles_cleanly(self):
        mt, kick_item, oh_item = self._make_multitrack_source()
        proj = project_service.create_project(
            self.db, "yanama_test", "project", self.vault.id, project_kind="audio", editor_engine="simple_media"
        )
        req = schemas.MediaExportRequest(
            source_item_id=mt.id,
            segments=[schemas.MediaEditSegment(id="cut-01", label="kick_01", start_frame=0, end_frame=24000)],
            normalize=True,
            target_peak_db=-1.0,
            output_format="wav",
            export_mode="multitrack",
            destination=schemas.MediaExportDestination(
                mode="project",
                project_id=proj.id,
                filename="YNM",
                existing_output="new_version",
                set_master=False,
                link_sources=False,
            ),
        )
        res = simple_media.export_media(self.db, req)
        self.assertEqual(res["export_mode"], "multitrack")
        self.assertEqual(len(res["items"]), 1)
        out_mt_summary = res["items"][0]
        self.assertEqual(out_mt_summary["type"], "multitrack")

        out_mt = crud.get_item(self.db, out_mt_summary["id"])
        self.assertTrue(Path(out_mt.absolute_path).is_dir())
        children = (
            self.db.query(models.Item)
            .filter(models.Item.parent_id == out_mt.id)
            .order_by(models.Item.absolute_path.asc())
            .all()
        )
        self.assertEqual(len(children), 2)
        self.assertTrue(all(c.type == "sample" for c in children))

        peaks = []
        for c in children:
            data, sr = sf.read(c.absolute_path, dtype="float32", always_2d=True)
            self.assertEqual(sr, 48000)
            self.assertEqual(data.shape, (24000, 1))  # Native mono preserved
            peaks.append(float(np.max(np.abs(data))))

        expected_peak = 10.0 ** (-1.0 / 20.0)
        self.assertAlmostEqual(max(peaks), expected_peak, places=3)
        # Relative inter-layer ratio (4.0) preserved by uniform normalization
        self.assertAlmostEqual(max(peaks) / min(peaks), 4.0, places=2)

        # Derived provenance reference exists, and link_sources=False omits 'use' source links
        refs = reference_service.list_references(self.db, proj.id)
        derived_refs = [r for r in refs if r.to_item_id == out_mt.id]
        use_refs = [r for r in refs if r.relation_kind == "use"]
        self.assertEqual(len(derived_refs), 1)
        self.assertEqual(derived_refs[0].from_item_id, mt.id)
        self.assertEqual(use_refs, [])

        # Reconciler reports vault cleanly in sync with MultitrackItem inside files/cuts/
        status = reconciler.scan_vault_discrepancies(self.db, self.vault.id)
        self.assertTrue(status["in_sync"], f"Unexpected discrepancies: {status}")

    def test_multitrack_export_from_loose_project_sibling_layers_and_portable_sync(self):
        # Create source stems inside a project (no MultitrackItem wrapper)
        src_proj = project_service.create_project(
            self.db, "ribes_src", "project", self.vault.id, project_kind="audio", editor_engine="sin"
        )
        sr = 48000
        n = 48000
        t = np.linspace(0, 1.0, n, endpoint=False)
        s1_p = self._write_mono_wav(Path(src_proj.absolute_path) / "files" / "2 SNR TP.wav", 0.3 * np.sin(2 * np.pi * 200 * t), sr)
        s2_p = self._write_mono_wav(Path(src_proj.absolute_path) / "files" / "6 OH L.wav", 0.075 * np.sin(2 * np.pi * 1500 * t), sr)
        s1 = self._register_audio(s1_p, self.vault.id, parent_id=src_proj.id, item_type="audio")
        s2 = self._register_audio(s2_p, self.vault.id, parent_id=src_proj.id, item_type="audio")

        # Create a portable destination vault
        portable_root = self.temp_path / "portable_drive"
        portable_root.mkdir(parents=True, exist_ok=True)
        dest_vault = vaults.create_vault(
            self.db, "YANAMA", "Portable test vault", path=str(portable_root), is_portable=True
        )
        rev_before = dest_vault.portable_rev
        dest_proj = project_service.create_project(
            self.db, "yanama (vol.1)", "project", dest_vault.id, project_kind="audio", editor_engine="simple_media"
        )

        req = schemas.MediaExportRequest(
            source_item_id=src_proj.id,
            segments=[schemas.MediaEditSegment(id="s1", label="snare_layered_01", start_frame=0, end_frame=12000)],
            layers=[
                schemas.MediaEditLayer(item_id=s1.id, pre_gain_db=0.0, volume=1.0, muted=False),
                schemas.MediaEditLayer(item_id=s2.id, pre_gain_db=0.0, volume=1.0, muted=False),
            ],
            normalize=True,
            target_peak_db=-1.0,
            output_format="wav",
            export_mode="multitrack",
            destination=schemas.MediaExportDestination(
                mode="project",
                project_id=dest_proj.id,
                filename="YNM",
                existing_output="new_version",
                set_master=False,
            ),
        )
        res = simple_media.export_media(self.db, req)
        self.assertEqual(len(res["items"]), 1)
        out_mt = crud.get_item(self.db, res["items"][0]["id"])
        self.assertEqual(out_mt.vault_id, dest_vault.id)
        self.assertTrue(Path(out_mt.absolute_path).is_dir())

        db_dest_vault = self.db.query(models.Vault).filter(models.Vault.id == dest_vault.id).first()
        self.assertGreater(db_dest_vault.portable_rev, rev_before)

        sync_status = reconciler.scan_vault_discrepancies(self.db, dest_vault.id)
        self.assertTrue(sync_status["in_sync"], f"Unexpected portable discrepancies: {sync_status}")

    def test_cli_project_create_and_export_manifest_dry_run(self):
        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(main.app.dependency_overrides.clear)
        test_client = AsgiClient(main.app)

        def _patched_request(client_self, method, path, *, params=None, body=None, timeout=None):
            clean_params = {
                k: ("true" if v is True else ("false" if v is False else str(v)))
                for k, v in (params or {}).items()
                if v is not None and v != ""
            }
            resp = test_client.request(
                method,
                path,
                params=clean_params or None,
                json=body,
                headers={"X-Gaia-Actor": client_self.actor},
            )
            if resp.status_code >= 400:
                detail = resp.json().get("detail", resp.text) if resp.content else f"HTTP {resp.status_code}"
                raise GaiaCliError(str(detail), 2)
            return resp.json() if resp.content else {}

        mt, _, _ = self._make_multitrack_source()

        with patch.object(GaiaClient, "request", _patched_request):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = gaia_cli_main([
                    "project", "create", "cli-pack",
                    "--vault", self.vault.storage_key,
                    "--kind", "audio",
                    "--engine", "simple_media",
                    "--json",
                ])
            self.assertEqual(code, 0)
            proj_payload = json.loads(buf.getvalue())["data"]
            proj_id = proj_payload["id"]
            self.assertEqual(proj_payload["editor_engine"], "simple_media")

            manifest_path = self.temp_path / "exp.json"
            manifest_path.write_text(json.dumps([
                {
                    "source_item_id": mt.id,
                    "segments": [{"id": "c1", "label": "k1", "start_frame": 0, "end_frame": 12000}],
                    "normalize": True,
                    "target_peak_db": -1.0,
                    "output_format": "wav",
                    "export_mode": "multitrack",
                    "destination": {
                        "mode": "project",
                        "project_id": proj_id,
                        "filename": "YNM",
                        "existing_output": "new_version",
                        "set_master": False,
                    },
                }
            ]), encoding="utf-8")

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                code2 = gaia_cli_main(["export", "--manifest", str(manifest_path), "--dry-run", "--json"])
            self.assertEqual(code2, 0)
            dry_res = json.loads(buf2.getvalue())["data"]
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["count"], 1)
            self.assertEqual(dry_res["errors"], [])

    def test_direct_project_subfolder_export_cut_origin_and_recut(self):
        mt, kick_item, oh_item = self._make_multitrack_source(seconds=2.0)
        proj = project_service.create_project(
            self.db, "direct_pack", "project", self.vault.id, project_kind="audio", editor_engine="simple_media"
        )
        sub = project_service.create_folder(self.db, "Full_Kit", vault_id=self.vault.id, parent_id=proj.id)

        # 1. Direct multitrack export into project subfolder (no files/cuts/ dump)
        req_mt = schemas.MediaExportRequest(
            source_item_id=mt.id,
            segments=[schemas.MediaEditSegment(id="c1", label="loop_01", start_frame=12000, end_frame=36000)],
            normalize=True,
            target_peak_db=-1.0,
            output_format="wav",
            export_mode="multitrack",
            destination=schemas.MediaExportDestination(
                mode="project", project_id=proj.id, folder_id=sub.id,
                filename="YNM", existing_output="new_version", set_master=False, link_sources=False,
            ),
        )
        res_mt = simple_media.export_media(self.db, req_mt)
        out_mt = crud.get_item(self.db, res_mt["items"][0]["id"])
        self.assertEqual(out_mt.parent_id, sub.id)
        self.assertIn("Full_Kit", out_mt.absolute_path)
        self.assertNotIn("files/cuts", out_mt.absolute_path.replace("\\", "/"))
        self.assertTrue((out_mt.attributes or {}).get("cut_origin"))

        # 2. Check cut-origin context window
        ctx = simple_media.get_cut_origin_context(self.db, out_mt.id, context_sec=0.5)
        self.assertTrue(ctx["has_origin"])
        self.assertTrue(ctx["available"])
        self.assertEqual(ctx["context_start_frame"], 0)
        self.assertEqual(ctx["selection_start_frame"], 12000)
        self.assertEqual(ctx["selection_end_frame"], 36000)
        self.assertTrue(ctx["context_target"]["is_multitrack"])

        # 3. Recut multitrack in place (replace)
        recut_res = simple_media.recut_item(
            self.db, out_mt.id, schemas.RecutRequest(start_frame=10000, end_frame=40000, mode="replace")
        )
        self.assertEqual(recut_res["mode"], "replace")
        refreshed = crud.get_item(self.db, out_mt.id)
        self.assertEqual(refreshed.attributes["cut_origin"]["start_frame"], 10000)
        self.assertEqual(refreshed.attributes["cut_origin"]["end_frame"], 40000)
        children = self.db.query(models.Item).filter(models.Item.parent_id == out_mt.id).all()
        self.assertEqual(len(children), 2)
        for ch in children:
            info = sf.info(ch.absolute_path)
            self.assertEqual(info.frames, 30000)

        # 4. Direct single-track export + recut new_version
        req_s = schemas.MediaExportRequest(
            source_item_id=kick_item.id,
            segments=[schemas.MediaEditSegment(id="s1", label="kick_01", start_frame=0, end_frame=12000)],
            normalize=True,
            target_peak_db=-1.0,
            output_format="wav",
            export_mode="mix",
            destination=schemas.MediaExportDestination(
                mode="project", project_id=proj.id, folder_id=sub.id,
                filename="YNM", existing_output="new_version", set_master=False, link_sources=False,
            ),
        )
        res_s = simple_media.export_media(self.db, req_s)
        out_s = crud.get_item(self.db, res_s["items"][0]["id"])
        self.assertEqual(out_s.parent_id, sub.id)
        ver_res = simple_media.recut_item(
            self.db, out_s.id, schemas.RecutRequest(start_frame=2000, end_frame=16000, mode="new_version")
        )
        self.assertEqual(ver_res["mode"], "new_version")
        new_s_id = ver_res["result"]["items"][0]["id"]
        ver_refs = [r for r in reference_service.list_references(self.db, proj.id) if r.relation_kind == "version" and r.from_item_id == out_s.id and r.to_item_id == new_s_id]
        self.assertEqual(len(ver_refs), 1)

        # 5. Reconciler confirms vault is cleanly in sync
        status = reconciler.scan_vault_discrepancies(self.db, self.vault.id)
        self.assertTrue(status["in_sync"], f"Unexpected discrepancies: {status}")

        # 6. CLI origin & recut via AsgiClient
        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(main.app.dependency_overrides.clear)
        test_client = AsgiClient(main.app)

        def _patched_request(client_self, method, path, *, params=None, body=None, timeout=None):
            clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
            resp = test_client.request(method, path, params=clean_params or None, json=body, headers={"X-Gaia-Actor": client_self.actor})
            if resp.status_code >= 400:
                raise GaiaCliError(resp.text, 2)
            return resp.json() if resp.content else {}

        with patch.object(GaiaClient, "request", _patched_request):
            b1 = io.StringIO()
            with contextlib.redirect_stdout(b1):
                self.assertEqual(gaia_cli_main(["origin", str(out_s.id), "--json"]), 0)
            self.assertTrue(json.loads(b1.getvalue())["data"]["available"])

            b2 = io.StringIO()
            with contextlib.redirect_stdout(b2):
                self.assertEqual(gaia_cli_main(["recut", str(out_s.id), "--nudge-end-ms", "100", "--json"]), 0)
            rec_data = json.loads(b2.getvalue())["data"]
            self.assertEqual(rec_data["cut_origin"]["end_frame"], 16800)
