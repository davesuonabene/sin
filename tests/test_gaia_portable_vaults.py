from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from fastapi import BackgroundTasks
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from core import portable_paths
from gaia import crud, database, main, models, portable_vaults, reconciler, schemas, vaults
from gaia.editor.engines.sin_engine import sin_engine
from gaia.routers import items as items_router, projects as projects_router, vaults as vaults_router
from tests.support import GaiaTestCase


class TestGaiaPortableVaults(GaiaTestCase):

    def test_portable_paths_round_trip_and_mac_translation(self):
        fake_ssd = self.temp_path / "CrucialSSD"
        vault_dir = fake_ssd / "live-recordings"
        ext_file = self.write_audio(fake_ssd / "Ribes Jam" / "Recorded", "1 KK.wav")
        proj_dir = vault_dir / "2026-11-26" / "Session"
        proj_dir.mkdir(parents=True, exist_ok=True)
        local_stem = self.write_audio(proj_dir / "Session", "2 SNR.wav")

        volumes = [{"label": "Crucial X10", "mount": str(fake_ssd.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            # Project-relative path stays project-relative
            self.assertEqual(
                portable_paths.to_portable_uri(local_stem, vault_store=vault_dir, project_root=proj_dir),
                "Session/2 SNR.wav",
            )
            # Vault-internal file outside project becomes vault://
            vault_loose = self.write_audio(vault_dir / "Loose", "Kick.wav")
            self.assertEqual(
                portable_paths.to_portable_uri(vault_loose, vault_store=vault_dir, project_root=proj_dir),
                "vault://Loose/Kick.wav",
            )
            # Sibling file on same labeled volume becomes volume://<Label>/...
            uri = portable_paths.to_portable_uri(ext_file, vault_store=vault_dir, project_root=proj_dir)
            self.assertEqual(uri, "volume://Crucial X10/Ribes Jam/Recorded/1 KK.wav")

            # Round-trip volume:// URI back to local path
            self.assertEqual(
                portable_paths.resolve_portable_path(uri, project_root=proj_dir, vault_store=vault_dir),
                ext_file.resolve(),
            )
            # Legacy macOS /Volumes/<Label>/... resolves dynamically to fake_ssd!
            mac_legacy = "/Volumes/Crucial X10/Ribes Jam/Recorded/1 KK.wav"
            self.assertEqual(
                portable_paths.resolve_portable_path(mac_legacy, project_root=proj_dir, vault_store=vault_dir),
                ext_file.resolve(),
            )

    def test_attach_vault_bootstraps_projects_and_avoids_asset_ref_collisions(self):
        # Populate a colliding item in the default vault first so IDs overlap with Mac's asset_ref=2
        wrong_audio = self.write_audio(vaults.vault_store(self.vault) / "Packs", "WrongPackSample.wav")
        wrong_item = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(wrong_audio.resolve()),
                vault_id=self.vault.id,
                type="sample",
            ),
        )
        colliding_id = wrong_item.id

        # Build an external SSD folder structure with two projects:
        # 1) Relative multitrack project
        # 2) External-ref project referencing /Volumes/Crucial X10/Ribes Jam/... with colliding asset_ref
        fake_ssd = self.temp_path / "CrucialSSD"
        vault_dir = fake_ssd / "live-recordings"
        ev1 = vault_dir / "2026-10-22 — Dekap" / "2026-10-22 20-42"
        mt_dir = ev1 / "2026-10-22 20-42"
        rel_kick = self.write_audio(mt_dir, "1 KK.wav", seconds=0.25)
        (ev1 / "project.json").write_text(
            json.dumps({
                "format": "gaia-project",
                "version": 3,
                "project_kind": "audio",
                "editor_engine": "sin",
                "references": [
                    {
                        "relation_kind": "use",
                        "item": {
                            "id": 9991,
                            "type": "multitrack",
                            "title": "2026-10-22 20-42",
                            "path": {"scope": "project", "relative_path": "2026-10-22 20-42"},
                        },
                    }
                ],
                "session": {
                    "engine": "sin",
                    "schema_version": 1,
                    "data": {
                        "graph": {
                            "format": "sin-graph",
                            "version": 1,
                            "settings": {"bpm": 120, "total_bars": "auto"},
                            "output": "master",
                            "nodes": [
                                {"id": "master", "type": "track", "role": "master", "properties": {"chain": []}},
                                {
                                    "id": "src-9992",
                                    "type": "sample",
                                    "properties": {
                                        "node_name": "1 KK",
                                        "filepath": "2026-10-22 20-42/1 KK.wav",
                                        "asset_ref": 9992,
                                    },
                                },
                                {"id": "ch-9992", "type": "track", "properties": {"chain": []}},
                            ],
                            "connections": [
                                {"from": "src-9992", "to": "ch-9992", "type": "audio"},
                                {"from": "ch-9992", "to": "master", "type": "audio"},
                            ],
                        },
                        "snapshots": [],
                    },
                },
            }),
            encoding="utf-8",
        )

        ev2 = vault_dir / "2026-11-26 — Ribes Jam" / "2026-11-26 21-50"
        ev2.mkdir(parents=True, exist_ok=True)
        ext_kick = self.write_audio(fake_ssd / "Ribes Jam" / "Recorded", "1 KK Real.wav", seconds=0.4)
        (ev2 / "project.json").write_text(
            json.dumps({
                "format": "gaia-project",
                "version": 3,
                "project_kind": "audio",
                "editor_engine": "sin",
                "references": [
                    {
                        "relation_kind": "use",
                        "item": {
                            "id": colliding_id,
                            "type": "sample",
                            "title": "1 KK Real.wav",
                            "file_hash": "abc123",
                            "size_bytes": ext_kick.stat().st_size,
                            "path": {
                                "scope": "library",
                                "absolute_path": "/Volumes/Crucial X10/Ribes Jam/Recorded/1 KK Real.wav",
                            },
                        },
                    }
                ],
                "session": {
                    "engine": "sin",
                    "schema_version": 1,
                    "data": {
                        "graph": {
                            "format": "sin-graph",
                            "version": 1,
                            "settings": {"bpm": 120, "total_bars": "auto"},
                            "output": "master",
                            "nodes": [
                                {"id": "master", "type": "track", "role": "master", "properties": {"chain": []}},
                                {
                                    "id": f"src-{colliding_id}",
                                    "type": "sample",
                                    "properties": {
                                        "node_name": "1 KK Real",
                                        "filepath": "/Volumes/Crucial X10/Ribes Jam/Recorded/1 KK Real.wav",
                                        "asset_ref": colliding_id,
                                    },
                                },
                                {"id": f"ch-{colliding_id}", "type": "track", "properties": {"chain": []}},
                            ],
                            "connections": [
                                {"from": f"src-{colliding_id}", "to": f"ch-{colliding_id}", "type": "audio"},
                                {"from": f"ch-{colliding_id}", "to": "master", "type": "audio"},
                            ],
                        },
                        "snapshots": [],
                    },
                },
            }),
            encoding="utf-8",
        )

        volumes = [{"label": "Crucial X10", "mount": str(fake_ssd.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            attached = vaults.attach_vault(self.db, str(vault_dir), name="ribes recs (portable)")
            self.assertTrue(attached.is_portable)
            self.assertTrue(attached.online)
            self.assertEqual(attached.volume_label, "Crucial X10")
            self.assertEqual(attached.storage_key, "live-recordings")

            # Verify no marker file was created at SSD root
            self.assertFalse((fake_ssd / ".gaia-volume.json").exists())
            # Verify sidecar exists
            self.assertTrue((vault_dir / ".gaia" / "vault.json").is_file())

            # Verify root items: 2 event folders + 1 external folder ('Ribes Jam'), no loose WAVs at root
            roots = (
                self.db.query(models.Item)
                .filter(models.Item.vault_id == attached.id, models.Item.parent_id.is_(None))
                .all()
            )
            root_names = {Path(r.absolute_path).name for r in roots}
            self.assertEqual(root_names, {"2026-10-22 — Dekap", "2026-11-26 — Ribes Jam", "Ribes Jam"})

            # Verify colliding asset_ref resolves to ext_kick in attached vault, NOT wrong_item in self.vault!
            proj2 = (
                self.db.query(models.ProjectItem)
                .filter(models.ProjectItem.vault_id == attached.id, models.ProjectItem.title == "2026-11-26 21-50")
                .one()
            )
            session_payload = sin_engine.build_project_session(self.db, proj2)
            self.assertEqual(len(session_payload["layers"]), 1)
            layer = session_payload["layers"][0]
            self.assertEqual(Path(layer["absolute_path"]).resolve(), ext_kick.resolve())
            self.assertNotEqual(layer["item_id"], colliding_id)
            resolved_db_item = crud.get_item(self.db, layer["item_id"])
            self.assertEqual(resolved_db_item.vault_id, attached.id)
            self.assertEqual(layer["src_node_id"], f"src-{colliding_id}")

            # Verify in-memory graph node asset_ref is rebound to local DB item_id without changing node id
            graph_src = next(n for n in session_payload["session_data"]["graph"]["nodes"] if n["id"] == f"src-{colliding_id}")
            self.assertEqual(graph_src["properties"]["asset_ref"], layer["item_id"])
            self.assertEqual(Path(graph_src["properties"]["filepath"]).resolve(), ext_kick.resolve())

            # Verify api._resolve_library_references resolves colliding ID + path to ext_kick, not wrong_item
            import api as sin_api
            with patch.object(sin_api, "_gaia_db_path", return_value=self.temp_path / "test.db"):
                resolved_api = sin_api._resolve_library_references([
                    {"id": colliding_id, "absolute_path": str(ext_kick.resolve())}
                ])
                self.assertEqual(len(resolved_api["files"]), 1)
                self.assertEqual(resolved_api["files"][0]["id"], layer["item_id"])
                self.assertEqual(Path(resolved_api["files"][0]["absolute_path"]).resolve(), ext_kick.resolve())

            # Verify relative multitrack project + referenced-items schema validation (StemInfo)
            proj1 = (
                self.db.query(models.ProjectItem)
                .filter(models.ProjectItem.vault_id == attached.id, models.ProjectItem.title == "2026-10-22 20-42")
                .one()
            )
            ref_items = projects_router.get_project_referenced_items(proj1.id, self.db)
            validated_refs = [schemas.Item.model_validate(it) for it in ref_items]
            self.assertTrue(len(validated_refs) >= 1)
            mt_ref = next(it for it in validated_refs if it.type == "multitrack")
            self.assertTrue(mt_ref.stems[0].duration_seconds > 0.0)

            session1 = sin_engine.build_project_session(self.db, proj1)
            self.assertEqual(len(session1["layers"]), 1)
            self.assertEqual(Path(session1["layers"][0]["absolute_path"]).resolve(), rel_kick.resolve())

    def test_portable_sync_round_trip_and_startup_adopt_into_second_db(self):
        fake_ssd_win = self.temp_path / "WinDrive"
        vault_dir = fake_ssd_win / "live-recordings"
        ev = vault_dir / "Event A" / "Proj A"
        stem = self.write_audio(ev / "files", "Drum.wav", seconds=0.2)
        (ev / "project.json").write_text(
            json.dumps({
                "format": "gaia-project",
                "version": 3,
                "project_kind": "audio",
                "editor_engine": "sin",
                "references": [
                    {
                        "relation_kind": "use",
                        "item": {
                            "id": 10,
                            "type": "sample",
                            "title": "Drum.wav",
                            "path": {"scope": "project", "relative_path": "files/Drum.wav"},
                        },
                    }
                ],
            }),
            encoding="utf-8",
        )

        win_vols = [{"label": "Crucial X10", "mount": str(fake_ssd_win.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=win_vols):
            attached = vaults.attach_vault(self.db, str(vault_dir), name="ribes recs (portable)")
            proj = self.db.query(models.ProjectItem).filter(models.ProjectItem.vault_id == attached.id).one()
            # Add a tag and export sidecar
            drum_item = (
                self.db.query(models.SampleItem)
                .filter(models.SampleItem.vault_id == attached.id)
                .one()
            )
            crud.set_item_tags(self.db, drum_item.id, ["live", "drums"])
            proj.color = "orange"
            drum_item.color = "green"
            self.db.commit()
            portable_vaults.export_portable_vault_manifest(self.db, attached.id, bump_rev=True)

        # Simulate moving the SSD to a second machine (different mount path) with a fresh local DB
        # that previously had an older non-portable custom vault pointing at the same folder
        fake_ssd_mac = self.temp_path / "MacVolumes" / "Crucial X10"
        fake_ssd_mac.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(fake_ssd_win), str(fake_ssd_mac))

        db2_engine = create_engine(
            f"sqlite:///{self.temp_path / 'mac.db'}",
            connect_args={"check_same_thread": False},
        )
        event.listen(db2_engine, "connect", lambda conn, _r: conn.execute("PRAGMA foreign_keys=ON"))
        models.Base.metadata.create_all(bind=db2_engine)
        self.addCleanup(db2_engine.dispose)
        db2 = sessionmaker(autocommit=False, autoflush=False, bind=db2_engine)()
        self.addCleanup(db2.close)

        old_mac_vault = models.Vault(
            name="Old Mac Recs",
            storage_key="live-recordings",
            custom_path=str(fake_ssd_mac.resolve()),
            custom_layout="root",
            is_portable=False,
        )
        db2.add(old_mac_vault)
        db2.flush()
        # Seed stale local item that should be completely reset on first link
        db2.add(models.SampleItem(
            absolute_path=str((fake_ssd_mac / "live-recordings" / "stale.wav").resolve()),
            vault_id=old_mac_vault.id,
        ))
        db2.commit()

        mac_vols = [{"label": "Crucial X10", "mount": str(fake_ssd_mac.resolve()), "filesystem": "APFS"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=mac_vols):
            stats = portable_vaults.startup_sync_portable_vaults(db2)
            self.assertEqual(stats["adopted"], 1)

            db2.refresh(old_mac_vault)
            self.assertTrue(old_mac_vault.is_portable)
            self.assertEqual(old_mac_vault.vault_uid, attached.vault_uid)

            # Stale item was wiped; synced Drum.wav with tags is present at the new mount path
            mac_items = db2.query(models.Item).filter(models.Item.vault_id == old_mac_vault.id).all()
            self.assertFalse(any("stale.wav" in it.absolute_path for it in mac_items))
            mac_drum = db2.query(models.SampleItem).filter(models.SampleItem.vault_id == old_mac_vault.id).one()
            self.assertEqual(
                Path(mac_drum.absolute_path).resolve(),
                (fake_ssd_mac / "live-recordings" / "Event A" / "Proj A" / "files" / "Drum.wav").resolve(),
            )
            self.assertEqual({t.name for t in mac_drum.tags}, {"live", "drums"})
            self.assertEqual(mac_drum.color, "green")
            mac_proj = db2.query(models.ProjectItem).filter(models.ProjectItem.vault_id == old_mac_vault.id).one()
            self.assertEqual(mac_proj.color, "orange")

    def test_offline_portable_vault_protection_relocate_and_detach(self):
        ssd_root = self.temp_path / "SSD1"
        ssd_root.mkdir(parents=True, exist_ok=True)
        vault_dir = ssd_root / "portable-live"
        volumes = [{"label": "Crucial X10", "mount": str(ssd_root.resolve()), "filesystem": "exFAT"}]

        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            pv = vaults.create_vault(self.db, "Portable Live", None, path=str(ssd_root), is_portable=True)
            sample_file = self.write_audio(vault_dir / "Hits", "Snare.wav")
            item = crud.create_item(
                self.db,
                schemas.SampleItemCreate(
                    absolute_path=str(sample_file.resolve()),
                    vault_id=pv.id,
                    type="sample",
                ),
            )
            portable_vaults.export_portable_vault_manifest(self.db, pv.id, bump_rev=True)

        # Disconnect the SSD (move folder aside so path is gone and no matching volume is mounted)
        moved_aside = self.temp_path / "UnmountedSSD" / "portable-live-renamed"
        moved_aside.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(vault_dir), str(moved_aside))

        with patch.object(portable_paths, "list_mounted_volumes", return_value=[]):
            # get_vault must NOT recreate the missing directory!
            fetched = vaults.get_vault(self.db, pv.id)
            self.assertFalse(fetched.online)
            self.assertFalse(vault_dir.exists())

            # Reconciler reports offline=True, in_sync=True, 0 missing items
            scan = reconciler.scan_vault_discrepancies(self.db, pv.id)
            self.assertTrue(scan["offline"])
            self.assertTrue(scan["in_sync"])
            self.assertEqual(scan["missing"], [])

            # Mutating endpoints must raise VaultOfflineError (mapped to HTTP 409 by FastAPI handler)
            with self.assertRaises(portable_vaults.VaultOfflineError) as ctx_patch:
                items_router.update_item(item.id, schemas.ItemUpdate(bpm=125), self.db)
            resp_409 = asyncio.run(main._handle_vault_offline(None, ctx_patch.exception))
            self.assertEqual(resp_409.status_code, 409)
            self.assertEqual(json.loads(resp_409.body.decode())["code"], "vault_offline")

            with self.assertRaises(portable_vaults.VaultOfflineError):
                items_router.delete_item_route(item.id, BackgroundTasks(), self.db)

            with self.assertRaises(portable_vaults.VaultOfflineError):
                vaults_router.reconcile_vault_endpoint(
                    pv.id,
                    schemas.VaultReconcileRequest(mark_all_missing=True),
                    self.db,
                )

            with self.assertRaises(portable_vaults.VaultOfflineError):
                vaults_router.update_vault(
                    pv.id,
                    schemas.VaultUpdate(name="Renamed Offline", preview="quick"),
                    self.db,
                )

            with self.assertRaises(portable_vaults.VaultOfflineError):
                projects_router.create_project(
                    schemas.ProjectCreateRequest(name="Nope", project_type="project", vault_id=pv.id),
                    self.db,
                )

            # Manual relocate rebinds to the renamed folder without moving files
            reloc_data = vaults_router.relocate_vault(
                pv.id,
                schemas.VaultRelocate(path=str(moved_aside)),
                self.db,
            )
            self.assertTrue(reloc_data.online)
            self.assertEqual(Path(reloc_data.path).resolve(), moved_aside.resolve())

            self.db.refresh(item)
            self.assertEqual(Path(item.absolute_path).resolve(), (moved_aside / "Hits" / "Snare.wav").resolve())

            # Detach removes only local DB rows, leaving files on disk intact
            resp = vaults_router.detach_vault(pv.id, self.db)
            self.assertEqual(resp.status_code, 204)
            self.assertIsNone(self.db.query(models.Vault).filter(models.Vault.id == pv.id).first())
            self.assertTrue((moved_aside / "Hits" / "Snare.wav").is_file())

    def test_reconciler_auto_recognizes_portable_vault_and_syncs_metadata(self):
        ssd_root = self.temp_path / "CrucialX10"
        vault_dir = ssd_root / "live-recordings"
        track_file = self.write_audio(vault_dir / "Exports", "001_cut.wav")
        missing_ext = ssd_root / "Ribes Jam" / "MissingStem.wav"

        # Build a portable manifest on disk (as if created on another machine)
        manifest_doc = {
            "format": portable_vaults.VAULT_MANIFEST_FORMAT,
            "version": portable_vaults.VAULT_MANIFEST_VERSION,
            "vault_uid": "uid-portable-123",
            "name": "ribes recs (portable)",
            "description": None,
            "storage_key": "live-recordings",
            "volume_label": "Crucial X10",
            "volume_rel_path": "live-recordings",
            "preview": "quick",
            "rev": 42,
            "items": [
                {
                    "portable_path": "vault://Exports",
                    "parent_portable_path": None,
                    "type": "folder",
                    "storage_mode": "managed",
                    "availability": "ready",
                    "title": "Exports",
                    "source_kind": "managed",
                    "source_portable_path": "vault://Exports",
                    "tags": [],
                    "attributes": {"is_folder": True},
                },
                {
                    "portable_path": "vault://Exports/001_cut.wav",
                    "parent_portable_path": "vault://Exports",
                    "type": "track",
                    "storage_mode": "managed",
                    "availability": "ready",
                    "size_bytes": track_file.stat().st_size,
                    "tags": ["live"],
                    "attributes": {"title": "001_cut"},
                },
                {
                    "portable_path": "volume://Crucial X10/Ribes Jam/MissingStem.wav",
                    "parent_portable_path": None,
                    "type": "sample",
                    "storage_mode": "external_reference",
                    "availability": "missing",
                    "tags": [],
                    "attributes": {"title": "MissingStem"},
                },
            ],
            "references": [],
            "mirrors": [],
        }
        portable_vaults._atomic_write_json(portable_vaults.vault_manifest_path(vault_dir), manifest_doc)

        # Local DB has an older non-portable custom vault pointing at the same folder
        local_vault = models.Vault(
            name="live recordings",
            description="Old local description",
            storage_key="live-recordings",
            custom_path=str(ssd_root.resolve()),
            custom_layout="root",
            is_portable=False,
        )
        self.db.add(local_vault)
        self.db.flush()
        self.db.add(models.SampleItem(
            absolute_path=str((vault_dir / "stale_local.wav").resolve()),
            vault_id=local_vault.id,
        ))
        self.db.commit()

        volumes = [{"label": "Crucial X10", "mount": str(ssd_root.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            # Reconciler auto-recognizes the portable vault during scan_all_vaults_discrepancies
            all_status = reconciler.scan_all_vaults_discrepancies(self.db)
            self.assertTrue(all_status["portable_synced"])
            self.assertTrue(all_status["in_sync"])

            self.db.refresh(local_vault)
            self.assertTrue(local_vault.is_portable)
            self.assertEqual(local_vault.name, "ribes recs (portable)")
            self.assertIsNone(local_vault.description)
            self.assertEqual(local_vault.vault_uid, "uid-portable-123")
            self.assertEqual(local_vault.portable_rev, 42)

            items = self.db.query(models.Item).filter(models.Item.vault_id == local_vault.id).all()
            self.assertFalse(any("stale_local.wav" in it.absolute_path for it in items))
            self.assertEqual(len(items), 3)

            # Single-vault scan stays clean and does not re-report already-missing item
            single_status = reconciler.scan_vault_discrepancies(self.db, local_vault.id)
            self.assertTrue(single_status["in_sync"])
            self.assertFalse(single_status["portable_synced"])
            self.assertEqual(single_status["missing"], [])

    def test_reconciler_auto_relocates_unmarked_vault_when_mount_changed(self):
        ssd_root = self.temp_path / "NewMount"
        vault_dir = ssd_root / "live-recordings"
        kick_file = self.write_audio(vault_dir / "Drums", "Kick.wav")
        portable_vaults._atomic_write_json(
            portable_vaults.vault_manifest_path(vault_dir),
            {
                "format": portable_vaults.VAULT_MANIFEST_FORMAT,
                "version": portable_vaults.VAULT_MANIFEST_VERSION,
                "vault_uid": "uid-reloc-456",
                "name": "ribes recs (portable)",
                "storage_key": "live-recordings",
                "volume_label": "Crucial X10",
                "volume_rel_path": "live-recordings",
                "preview": "quick",
                "rev": 5,
                "items": [
                    {
                        "portable_path": "vault://Drums/Kick.wav",
                        "parent_portable_path": None,
                        "type": "sample",
                        "storage_mode": "managed",
                        "availability": "ready",
                        "size_bytes": kick_file.stat().st_size,
                        "tags": [],
                        "attributes": {},
                    }
                ],
                "references": [],
                "mirrors": [],
            },
        )

        # Simulate a legacy non-portable entry whose path pointed to another OS mount
        local_vault = models.Vault(
            name="live recordings",
            storage_key="live-recordings",
            custom_path="/Volumes/DisconnectedOldMount",
            custom_layout="root",
            is_portable=False,
        )
        self.db.add(local_vault)
        self.db.commit()

        volumes = [{"label": "Crucial X10", "mount": str(ssd_root.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            status = reconciler.scan_vault_discrepancies(self.db, local_vault.id)
            self.assertTrue(status["portable_synced"])
            self.assertTrue(status["in_sync"])

            self.db.refresh(local_vault)
            self.assertTrue(local_vault.is_portable)
            self.assertEqual(Path(vaults.vault_store(local_vault)).resolve(), vault_dir.resolve())
            self.assertEqual(local_vault.name, "ribes recs (portable)")
            synced_kick = self.db.query(models.SampleItem).filter(models.SampleItem.vault_id == local_vault.id).one()
            self.assertEqual(Path(synced_kick.absolute_path).resolve(), kick_file.resolve())

    def test_ssd_portable_vault_auto_discovery_transient_vs_permanent_cache(self):
        ssd_root = self.temp_path / "CrucialX10"
        vault_dir = ssd_root / "ribes-jam-ssd"
        snare_file = self.write_audio(vault_dir / "Hits", "Snare.wav")
        portable_vaults._atomic_write_json(
            portable_vaults.vault_manifest_path(vault_dir),
            {
                "format": portable_vaults.VAULT_MANIFEST_FORMAT,
                "version": portable_vaults.VAULT_MANIFEST_VERSION,
                "vault_uid": "uid-ssd-transient-789",
                "name": "Ribes SSD Session",
                "storage_key": "ribes-jam-ssd",
                "volume_label": "Crucial X10",
                "volume_rel_path": "ribes-jam-ssd",
                "preview": "quick",
                "rev": 7,
                "items": [
                    {
                        "portable_path": "vault://Hits/Snare.wav",
                        "parent_portable_path": None,
                        "type": "sample",
                        "storage_mode": "managed",
                        "availability": "ready",
                        "size_bytes": snare_file.stat().st_size,
                        "tags": [],
                        "attributes": {},
                    }
                ],
                "references": [],
                "mirrors": [],
            },
        )

        volumes = [{"label": "Crucial X10", "mount": str(ssd_root.resolve()), "filesystem": "exFAT"}]
        # 1. Connect SSD -> vault appears automatically in GAIA without opening reconciler or attaching
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            listed = vaults_router.read_vaults(db=self.db)
            ssd_vault = next((v for v in listed if v.vault_uid == "uid-ssd-transient-789"), None)
            self.assertIsNotNone(ssd_vault)
            self.assertTrue(ssd_vault.is_portable)
            self.assertFalse(ssd_vault.is_permanent)
            self.assertTrue(ssd_vault.online)
            self.assertEqual(ssd_vault.volume_label, "Crucial X10")
            self.assertEqual(ssd_vault.name, "Ribes SSD Session")

            # No audio files were copied into the local asset store
            self.assertFalse(list((self.asset_store / "vaults").rglob("Snare.wav")))
            # Sync status exposes portable + transient state for reconciler UI
            sync_stat = vaults_router.read_vault_sync_status(ssd_vault.id, self.db)
            self.assertTrue(sync_stat["is_portable"])
            self.assertFalse(sync_stat["is_permanent"])
            self.assertTrue(sync_stat["in_sync"])

        # 2. Disconnect SSD without saving as permanent -> transient vault disappears cleanly
        unmounted_root = self.temp_path / "UnmountedCrucialX10"
        shutil.move(str(ssd_root), str(unmounted_root))
        with patch.object(portable_paths, "list_mounted_volumes", return_value=[]):
            listed_after_unplug = vaults_router.read_vaults(db=self.db)
            self.assertFalse(any(v.vault_uid == "uid-ssd-transient-789" for v in listed_after_unplug))

        # 3. Reconnect SSD, save as permanent image cache in reconciler, then disconnect
        shutil.move(str(unmounted_root), str(ssd_root))
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            listed_reconnected = vaults_router.read_vaults(db=self.db)
            ssd_vault_2 = next(v for v in listed_reconnected if v.vault_uid == "uid-ssd-transient-789")
            cache_res = vaults_router.set_portable_cache(
                ssd_vault_2.id,
                schemas.VaultPortableCacheRequest(permanent=True),
                self.db,
            )
            self.assertTrue(cache_res["is_permanent"])
            self.assertFalse(cache_res["removed"])
            cached_vault_id = ssd_vault_2.id

        shutil.move(str(ssd_root), str(unmounted_root))
        with patch.object(portable_paths, "list_mounted_volumes", return_value=[]):
            listed_offline = vaults_router.read_vaults(db=self.db)
            persisted = next((v for v in listed_offline if v.id == cached_vault_id), None)
            self.assertIsNotNone(persisted)
            self.assertTrue(persisted.is_permanent)
            self.assertFalse(persisted.online)
            # Cached metadata item remains queryable while offline (no files copied locally)
            cached_items = self.db.query(models.SampleItem).filter(models.SampleItem.vault_id == cached_vault_id).all()
            self.assertEqual(len(cached_items), 1)
            self.assertFalse(list((self.asset_store / "vaults").rglob("Snare.wav")))

            # Removing permanent cache while offline deletes the cached DB rows
            uncache_res = vaults_router.set_portable_cache(
                cached_vault_id,
                schemas.VaultPortableCacheRequest(permanent=False),
                self.db,
            )
            self.assertTrue(uncache_res["removed"])
            self.assertIsNone(self.db.query(models.Vault).filter(models.Vault.id == cached_vault_id).first())

    def test_edit_project_asset_filter_cross_os_rebind_and_portable_save(self):
        # Create a colliding item in the default vault with a different file to test ID-collision safety
        wrong_file = self.write_audio(vaults.vault_store(self.vault) / "Wrong", "Wrong.wav")
        wrong_item = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(wrong_file.resolve()),
                vault_id=self.vault.id,
                type="sample",
            ),
        )
        foreign_id = wrong_item.id

        ssd_root = self.temp_path / "CrucialSSD"
        vault_dir = ssd_root / "live-recordings"
        ext_kick = self.write_audio(ssd_root / "Ribes Jam" / "SELECTED" / "Recorded", "4 KK 0013.wav", seconds=0.2)
        proj_dir = vault_dir / "2026-01-29" / "#029 - Edit Song"
        proj_dir.mkdir(parents=True, exist_ok=True)
        win_path = "H:\\Ribes Jam\\SELECTED\\Recorded\\4 KK 0013.wav"

        (proj_dir / "project.json").write_text(
            json.dumps({
                "format": "gaia-project",
                "version": 3,
                "project_kind": "audio",
                "editor_engine": "sin",
                "references": [
                    {
                        "relation_kind": "use",
                        "item": {
                            "id": foreign_id,
                            "type": "sample",
                            "title": "4 KK 0013.wav",
                            "path": {
                                "scope": "portable",
                                "portable_path": "volume://Crucial X10/Ribes Jam/SELECTED/Recorded/4 KK 0013.wav",
                                "absolute_path": "volume://Crucial X10/Ribes Jam/SELECTED/Recorded/4 KK 0013.wav",
                            },
                        },
                    }
                ],
                "session": {
                    "engine": "sin",
                    "schema_version": 1,
                    "data": {
                        "graph": {
                            "format": "sin-graph",
                            "version": 1,
                            "settings": {"bpm": 120, "total_bars": "auto"},
                            "output": "master",
                            "nodes": [
                                {"id": "master", "type": "track", "role": "master", "properties": {"chain": []}},
                                {
                                    "id": "n-37",
                                    "type": "asset_filter",
                                    "properties": {
                                        "output_item_id": foreign_id,
                                        "output_value": win_path,
                                        "selected_items": [
                                            {
                                                "id": foreign_id,
                                                "vault_id": 12,
                                                "collection_id": 14700,
                                                "name": "4 KK 0013.wav",
                                                "filepath": win_path,
                                                "absolute_path": win_path,
                                                "source": "gaia",
                                                "type": "sample",
                                            }
                                        ],
                                    },
                                },
                                {
                                    "id": "src-2256",
                                    "type": "sample",
                                    "properties": {
                                        "node_name": "Kick",
                                        "filepath": "volume://Crucial X10/Ribes Jam/SELECTED/Recorded/4 KK 0013.wav",
                                        "asset_ref": foreign_id,
                                    },
                                },
                                {"id": "ch-2256", "type": "track", "properties": {"chain": []}},
                            ],
                            "connections": [
                                {"from": "src-2256", "to": "ch-2256", "type": "audio"},
                                {"from": "ch-2256", "to": "master", "type": "audio"},
                            ],
                        },
                        "snapshots": [],
                    },
                },
            }),
            encoding="utf-8",
        )

        volumes = [{"label": "Crucial X10", "mount": str(ssd_root.resolve()), "filesystem": "exFAT"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=volumes):
            # 1. portable_paths resolves legacy Windows path without volume_label_hint
            if os.name != "nt":
                self.assertEqual(
                    portable_paths.resolve_portable_path(win_path),
                    ext_kick.resolve(),
                )

            attached = vaults.attach_vault(self.db, str(vault_dir), name="ribes recs (portable)")
            proj = (
                self.db.query(models.ProjectItem)
                .filter(models.ProjectItem.vault_id == attached.id, models.ProjectItem.title == "#029 - Edit Song")
                .one()
            )
            local_item = (
                self.db.query(models.SampleItem)
                .filter(models.SampleItem.vault_id == attached.id)
                .one()
            )

            # 2. build_project_session rebinds asset_filter output_value, output_item_id, and selected_items
            session = sin_engine.build_project_session(self.db, proj)
            af_node = next(n for n in session["session_data"]["graph"]["nodes"] if n["id"] == "n-37")
            self.assertEqual(Path(af_node["properties"]["output_value"]).resolve(), ext_kick.resolve())
            self.assertEqual(af_node["properties"]["output_item_id"], local_item.id)
            sel0 = af_node["properties"]["selected_items"][0]
            self.assertEqual(sel0["id"], local_item.id)
            self.assertEqual(sel0["vault_id"], attached.id)
            self.assertEqual(Path(sel0["filepath"]).resolve(), ext_kick.resolve())
            self.assertEqual(Path(sel0["absolute_path"]).resolve(), ext_kick.resolve())

            # 3. validate_and_merge_session normalizes asset_filter back to portable volume:// URIs
            merged = sin_engine.validate_and_merge_session(
                self.db,
                proj,
                {"graph": session["session_data"]["graph"]},
                session["session_data"],
            )
            af_saved = next(n for n in merged["graph"]["nodes"] if n["id"] == "n-37")
            self.assertEqual(
                af_saved["properties"]["output_value"],
                "volume://Crucial X10/Ribes Jam/SELECTED/Recorded/4 KK 0013.wav",
            )
            self.assertEqual(
                af_saved["properties"]["selected_items"][0]["filepath"],
                "volume://Crucial X10/Ribes Jam/SELECTED/Recorded/4 KK 0013.wav",
            )

            # 4. api._resolve_pool_asset_keys resolves foreign Windows ID + H:\ path to local item
            import api as sin_api
            fake_library = {
                "files": [
                    {
                        "id": wrong_item.id,
                        "vault_id": self.vault.id,
                        "absolute_path": str(wrong_file.resolve()),
                        "name": wrong_file.name,
                        "type": "sample",
                    },
                    {
                        "id": local_item.id,
                        "vault_id": attached.id,
                        "collection_id": local_item.parent_id,
                        "absolute_path": str(ext_kick.resolve()),
                        "name": ext_kick.name,
                        "type": "sample",
                    },
                ]
            }
            with patch.object(sin_api, "get_library", return_value=fake_library):
                resolved_pool = sin_api._resolve_pool_asset_keys([
                    {
                        "id": foreign_id,
                        "vault_id": 12,
                        "name": "4 KK 0013.wav",
                        "filepath": win_path,
                        "absolute_path": win_path,
                        "source": "gaia",
                        "type": "sample",
                    }
                ])
                self.assertEqual(len(resolved_pool), 1)
                self.assertEqual(resolved_pool[0]["id"], local_item.id)
                self.assertEqual(Path(resolved_pool[0]["absolute_path"]).resolve(), ext_kick.resolve())

    def test_save_project_session_skips_full_portable_manifest_export(self):
        from gaia.editor import session_service

        ssd_root = self.temp_path / "PortSaveSSD"
        vault_dir = ssd_root / "port-save"
        proj_dir = vault_dir / "Proj"
        stem = self.write_audio(proj_dir / "files", "Kick.wav", seconds=0.1)
        (proj_dir / "project.json").write_text(
            json.dumps({
                "format": "gaia-project",
                "version": 3,
                "project_kind": "audio",
                "editor_engine": "sin",
                "references": [
                    {
                        "relation_kind": "use",
                        "item": {
                            "id": 1,
                            "type": "sample",
                            "title": "Kick.wav",
                            "path": {"scope": "project", "relative_path": "files/Kick.wav"},
                        },
                    }
                ],
            }),
            encoding="utf-8",
        )
        vols = [{"label": "TestSSD", "mount": str(ssd_root.resolve()), "filesystem": "APFS"}]
        with patch.object(portable_paths, "list_mounted_volumes", return_value=vols):
            attached = vaults.attach_vault(self.db, str(vault_dir), name="Port Save")
            proj = self.db.query(models.ProjectItem).filter(models.ProjectItem.vault_id == attached.id).one()
            rev_before = int(attached.portable_rev or 0)
            env = session_service.get_or_init_project_session_envelope(self.db, proj)
            with patch.object(portable_vaults, "export_portable_vault_manifest") as mock_export:
                session_service.save_project_session(self.db, proj.id, "sin", env["data"])
                mock_export.assert_not_called()
            self.db.refresh(attached)
            self.assertEqual(int(attached.portable_rev or 0), rev_before)
            self.assertTrue((proj_dir / "project.json").is_file())
            doc = portable_vaults.export_portable_vault_manifest(self.db, attached.id, bump_rev=True)
            self.assertIsNotNone(doc)
            self.assertGreaterEqual(len(doc["items"]), 2)
            self.assertGreaterEqual(len(doc["references"]), 1)
