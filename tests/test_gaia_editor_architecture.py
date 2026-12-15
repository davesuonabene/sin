from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import create_engine, text

import api as sin_api
from gaia import (
    collection_importer,
    crud,
    database,
    models,
    project_manifest,
    project_service,
    reconciler,
    schemas,
    vaults,
)
from gaia.routers import (
    editor as editor_router,
    items as items_router,
    media_edits as media_edits_router,
    projects as projects_router,
)
from tests.support import GaiaTestCase


class TestGaiaEditorArchitecture(GaiaTestCase):
    def _register_external_audio(self, name: str = "Take.wav", seconds: float = 0.5) -> tuple[Path, models.Item]:
        wav_path = self.write_audio(self.temp_path / "external_src", name, seconds=seconds)
        item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(wav_path.resolve()),
                vault_id=self.vault.id,
                title=name,
                storage_mode="external_reference",
                file_hash="hash-" + name,
                size_bytes=wav_path.stat().st_size,
                mime_type="audio/wav",
            ),
        )
        self.db.commit()
        return wav_path, item

    def _register_managed_video(self, name: str = "clip.mp4") -> tuple[Path, models.VideoItem]:
        video_dir = vaults.vault_store(self.vault) / "videos"
        video_dir.mkdir(parents=True, exist_ok=True)
        video_path = video_dir / name
        video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomVIDEO_DATA")
        schema, tags = project_service.file_schema_for_path(video_path, self.vault.id, None)
        self.assertIsInstance(schema, schemas.VideoItemCreate)
        item = crud.create_item(self.db, schema)
        if tags:
            crud.set_item_tags(self.db, item.id, tags)
        self.db.commit()
        return video_path, item

    def _poll_media_job(self, job_id: str, timeout: float = 6.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = media_edits_router.read_media_job(job_id)
            if data["status"] in {"completed", "failed"}:
                return data
            time.sleep(0.05)
        self.fail(f"Media job {job_id} did not finish within {timeout}s")

    def test_video_classification_streaming_and_sin_exclusion(self):
        self.assertEqual(reconciler.infer_file_type(Path("clip.mp4")), "video")
        self.assertEqual(reconciler.infer_file_type(Path("take.mov")), "video")
        self.assertEqual(reconciler.infer_file_type(Path("rough.mkv")), "video")
        self.assertIn(reconciler.infer_file_type(Path("voice.m4a")), {"audio", "sample", "track"})
        self.assertIn(".mp4", collection_importer.VIDEO_EXTENSIONS)
        self.assertNotIn(".mp4", collection_importer.AUDIO_EXTENSIONS)
        self.assertIn(".m4a", collection_importer.AUDIO_EXTENSIONS)

        video_path, video_item = self._register_managed_video("studio_cut.mp4")
        _, audio_item = self._register_external_audio("bassline.wav")
        audio_proj = project_service.create_project(
            self.db, "Audio SIN Proj", "project", self.vault.id, project_kind="audio", editor_engine="sin"
        )
        video_proj = project_service.create_project(
            self.db, "Video Cut Proj", "project", self.vault.id, project_kind="video"
        )
        self.db.commit()

        # Streaming video resolves video/* FileResponse pointing to the managed file
        stream_resp = items_router.stream_item(video_item.id, self.db)
        self.assertIsInstance(stream_resp, FileResponse)
        self.assertTrue((stream_resp.media_type or "").startswith("video/"))
        self.assertEqual(Path(stream_resp.path).resolve(), video_path.resolve())

        # SIN /api/library SQLite fallback excludes both VideoItem and video ProjectItem
        with (
            patch("urllib.request.urlopen", side_effect=OSError("Gaia API offline")),
            patch.object(sin_api, "_gaia_db_path", return_value=self.temp_path / "test.db"),
        ):
            lib = sin_api.get_library()

        returned_ids = {int(entry["id"]) for entry in lib.get("files", [])}
        self.assertIn(audio_item.id, returned_ids)
        self.assertIn(audio_proj.id, returned_ids)
        self.assertNotIn(video_item.id, returned_ids)
        self.assertNotIn(video_proj.id, returned_ids)

    def test_project_kind_engine_registry_defaults_and_validation(self):
        reg = editor_router.list_editor_engines()
        self.assertEqual(reg["ephemeral_default_engine"], "simple_media")
        self.assertEqual({e["id"] for e in reg["engines"]}, {"sin", "simple_media"})

        audio_default = projects_router.create_project(
            schemas.ProjectCreateRequest(name="Default Audio", project_kind="audio", vault_id=self.vault.id),
            self.db,
        )
        self.assertEqual(audio_default.project_kind, "audio")
        self.assertEqual(audio_default.editor_engine, "sin")

        audio_simple = projects_router.create_project(
            schemas.ProjectCreateRequest(
                name="Simple Audio",
                project_kind="audio",
                editor_engine="simple_media",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        self.assertEqual(audio_simple.editor_engine, "simple_media")

        video_default = projects_router.create_project(
            schemas.ProjectCreateRequest(name="Default Video", project_kind="video", vault_id=self.vault.id),
            self.db,
        )
        self.assertEqual(video_default.project_kind, "video")
        self.assertEqual(video_default.editor_engine, "simple_media")

        with self.assertRaises(HTTPException) as ctx:
            projects_router.create_project(
                schemas.ProjectCreateRequest(
                    name="Invalid Video SIN",
                    project_kind="video",
                    editor_engine="sin",
                    vault_id=self.vault.id,
                ),
                self.db,
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_migrate_project_engines_backfills_legacy_rows(self):
        legacy_db_path = self.temp_path / "legacy_projects.sqlite"
        eng = create_engine(f"sqlite:///{legacy_db_path}")

        proj_edited = self.temp_path / "legacy_edited"
        proj_edited.mkdir()
        (proj_edited / "project.json").write_text(
            json.dumps({"schema": "gaia-project-state", "version": 2, "editor": {"target_id": "item:1"}}),
            encoding="utf-8",
        )
        proj_plain = self.temp_path / "legacy_plain"
        proj_plain.mkdir()
        (proj_plain / "project.json").write_text(
            json.dumps({"schema": "gaia-project-state", "version": 2}),
            encoding="utf-8",
        )

        try:
            with eng.begin() as conn:
                conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, absolute_path TEXT)"))
                conn.execute(
                    text(
                        "CREATE TABLE project_items (id INTEGER PRIMARY KEY, source_kind TEXT, "
                        "source_path TEXT, contents_json TEXT, warnings_json TEXT)"
                    )
                )
                conn.execute(text("INSERT INTO items (id, absolute_path) VALUES (1, :p)"), {"p": str(proj_edited)})
                conn.execute(text("INSERT INTO items (id, absolute_path) VALUES (2, :p)"), {"p": str(proj_plain)})
                conn.execute(
                    text("INSERT INTO project_items (id, source_kind) VALUES (1, 'managed'), (2, 'managed')")
                )

            with patch.object(database, "engine", eng):
                database.migrate_project_engines()

            with eng.connect() as conn:
                rows = dict(
                    conn.execute(text("SELECT id, project_kind || ':' || editor_engine FROM project_items")).fetchall()
                )
            self.assertEqual(rows[1], "audio:simple_media")
            self.assertEqual(rows[2], "audio:sin")
        finally:
            eng.dispose()

    def test_empty_projects_open_cleanly_in_both_engines(self):
        sin_proj = project_service.create_project(
            self.db, "Empty SIN", "project", self.vault.id, project_kind="audio", editor_engine="sin"
        )
        simple_proj = project_service.create_project(
            self.db, "Empty Simple", "project", self.vault.id, project_kind="audio", editor_engine="simple_media"
        )
        self.db.commit()

        sin_data = editor_router.open_editor_session(sin_proj.id, db=self.db)
        self.assertEqual(sin_data["persistence"], "project")
        self.assertTrue(sin_data["can_save"])
        self.assertTrue(sin_data["is_empty"])
        self.assertEqual(sin_data["editor_engine"], "sin")
        self.assertEqual([n["id"] for n in sin_data["session_data"]["graph"]["nodes"]], ["master"])
        self.assertEqual(sin_data["session_data"]["graph"]["connections"], [])

        simple_data = editor_router.open_editor_session(simple_proj.id, db=self.db)
        self.assertEqual(simple_data["persistence"], "project")
        self.assertTrue(simple_data["can_save"])
        self.assertTrue(simple_data["is_empty"])
        self.assertEqual(simple_data["editor_engine"], "simple_media")
        self.assertEqual(simple_data["targets"], [])
        self.assertIsNone(simple_data["current_target"])

    def test_multifile_simple_media_preserves_independent_targets_and_v3_manifest(self):
        _, a1 = self._register_external_audio("stem_a.wav", seconds=0.6)
        _, a2 = self._register_external_audio("stem_b.wav", seconds=0.6)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[a1.id, a2.id],
                mode="single",
                name="Multi Cut Proj",
                project_kind="audio",
                editor_engine="simple_media",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj_id = created[0].id

        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="simple_media",
                data={
                    "active_target_id": f"item:{a1.id}",
                    "targets": {
                        f"item:{a1.id}": {
                            "main_start_sec": 0.1,
                            "main_end_sec": 0.5,
                            "pre_gain_db": -3.0,
                            "volume": 0.9,
                            "cuts": [{"id": "c1", "label": "Kick", "start_sec": 0.1, "end_sec": 0.3}],
                        }
                    },
                },
            ),
            self.db,
        )

        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="simple_media",
                data={
                    "active_target_id": f"item:{a2.id}",
                    "targets": {
                        f"item:{a2.id}": {
                            "main_start_sec": 0.05,
                            "main_end_sec": 0.4,
                            "pre_gain_db": 2.0,
                            "cuts": [],
                        }
                    },
                },
            ),
            self.db,
        )

        sess = editor_router.open_editor_session(proj_id, db=self.db)
        targets_map = sess["session_data"]["targets"]
        self.assertIn(f"item:{a1.id}", targets_map)
        self.assertIn(f"item:{a2.id}", targets_map)
        self.assertEqual(targets_map[f"item:{a1.id}"]["cuts"][0]["label"], "Kick")
        self.assertEqual(targets_map[f"item:{a2.id}"]["pre_gain_db"], 2.0)

        proj_row = crud.get_item(self.db, proj_id)
        doc = project_manifest.read_project_manifest(proj_row)
        self.assertEqual(doc["version"], 3)
        self.assertEqual(doc["schema"], "gaia-project-state")
        self.assertEqual(doc["project_kind"], "audio")
        self.assertEqual(doc["editor_engine"], "simple_media")

        # Verify v2 fallback read when a legacy manifest lacks 'session'
        legacy_dir = self.temp_path / "v2_fallback_proj"
        legacy_dir.mkdir(exist_ok=True)
        (legacy_dir / "project.json").write_text(
            json.dumps({
                "schema": "gaia-project-state",
                "version": 2,
                "editor": {"target_id": f"item:{a1.id}", "gain_db": -1.5},
            }),
            encoding="utf-8",
        )
        dummy_proj = models.ProjectItem(
            id=9999,
            type="project",
            absolute_path=str(legacy_dir),
            vault_id=self.vault.id,
            project_kind="audio",
            editor_engine="simple_media",
        )
        v2_session = project_manifest.read_project_session(dummy_proj)
        self.assertIsNotNone(v2_session)
        self.assertEqual(v2_session["engine"], "simple_media")

    def test_strict_project_bound_persistence_and_ephemeral_guards(self):
        _, audio_item = self._register_external_audio("loose.wav")
        _, video_item = self._register_managed_video("loose.mp4")

        for item_id, expected_kind in ((audio_item.id, "audio"), (video_item.id, "video")):
            body = editor_router.open_editor_session(item_id, db=self.db)
            self.assertEqual(body["persistence"], "ephemeral")
            self.assertFalse(body["can_save"])
            self.assertEqual(body["editor_engine"], "simple_media")
            self.assertEqual(body["project_kind"], expected_kind)
            self.assertIsNone(body["project_id"])

            with self.assertRaises(HTTPException) as put_err:
                editor_router.save_project_editor_session(
                    item_id,
                    schemas.ProjectSessionSaveRequest(engine="simple_media", data={}),
                    self.db,
                )
            self.assertEqual(put_err.exception.status_code, 400)

        sin_proj = project_service.create_project(
            self.db, "Mismatch Proj", "project", self.vault.id, project_kind="audio", editor_engine="sin"
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as mismatch_err:
            editor_router.save_project_editor_session(
                sin_proj.id,
                schemas.ProjectSessionSaveRequest(engine="simple_media", data={}),
                self.db,
            )
        self.assertEqual(mismatch_err.exception.status_code, 400)

    def test_ephemeral_promotion_to_sin_autocreates_graph_and_snapshots(self):
        _, audio_item = self._register_external_audio("promote_me.wav", seconds=0.5)
        promo = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[audio_item.id],
                mode="single",
                name="Promoted SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
                initial_session={
                    "engine": "simple_media",
                    "data": {
                        "target_id": f"item:{audio_item.id}",
                        "main_start_sec": 0.1,
                        "main_end_sec": 0.4,
                        "pre_gain_db": -6.0,
                        "volume": 0.8,
                        "cuts": [
                            {"id": "cut-v", "label": "Verse", "start_sec": 0.1, "end_sec": 0.25},
                            {"id": "cut-c", "label": "Chorus", "start_sec": 0.25, "end_sec": 0.4},
                        ],
                    },
                },
            ),
            self.db,
        )
        proj_id = promo[0].id

        graph_payload = media_edits_router.read_item_graph(proj_id, db=self.db)
        node_by_id = {n["id"]: n for n in graph_payload["graph"]["nodes"]}
        src_node = node_by_id[f"src-{audio_item.id}"]
        self.assertAlmostEqual(src_node["properties"]["crop_start"], 0.2, places=2)
        self.assertAlmostEqual(src_node["properties"]["crop_end"], 0.8, places=2)

        snaps = graph_payload["snapshots"]
        self.assertEqual(len(snaps), 2)
        self.assertEqual([s["label"] for s in snaps], ["Verse", "Chorus"])
        self.assertEqual(snaps[0]["format"], "sin-snapshot")

        # Non-SIN projects reject /items/{id}/graph
        simple_proj = project_service.create_project(
            self.db, "No Graph Proj", "project", self.vault.id, project_kind="audio", editor_engine="simple_media"
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as reject_err:
            media_edits_router.read_item_graph(simple_proj.id, db=self.db)
        self.assertEqual(reject_err.exception.status_code, 400)

    def test_project_checkpoints_ignored_by_reconciler(self):
        _, audio_item = self._register_external_audio("ckpt_src.wav", seconds=0.5)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[audio_item.id],
                mode="single",
                name="Checkpoint Proj",
                project_kind="audio",
                editor_engine="simple_media",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj_id = created[0].id

        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="simple_media",
                data={
                    "active_target_id": f"item:{audio_item.id}",
                    "targets": {f"item:{audio_item.id}": {"pre_gain_db": -3.0, "cuts": []}},
                },
            ),
            self.db,
        )

        cp_res = editor_router.create_project_checkpoint(
            proj_id,
            schemas.ProjectCheckpointCreateRequest(label="Before chop"),
            self.db,
        )
        cp = cp_res["checkpoint"]

        proj_row = crud.get_item(self.db, proj_id)
        cp_file = Path(proj_row.absolute_path) / ".gaia" / "snapshots" / cp["filename"]
        self.assertTrue(cp_file.is_file())

        # Reconciler must NOT treat .gaia/snapshots/* as untracked media files
        sync_status = reconciler.scan_vault_discrepancies(self.db, self.vault.id)
        self.assertEqual(sync_status["untracked"], [])

        # Mutate session and restore checkpoint
        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="simple_media",
                data={
                    "active_target_id": f"item:{audio_item.id}",
                    "targets": {f"item:{audio_item.id}": {"pre_gain_db": 6.0, "cuts": []}},
                },
            ),
            self.db,
        )
        editor_router.restore_project_checkpoint(proj_id, cp["id"], self.db)
        after_sess = editor_router.open_editor_session(proj_id, db=self.db)
        self.assertEqual(
            after_sess["session_data"]["targets"][f"item:{audio_item.id}"]["pre_gain_db"],
            -3.0,
        )

        editor_router.delete_project_checkpoint(proj_id, cp["id"], self.db)
        self.assertFalse(cp_file.exists())

    def test_sin_checkpoint_restore_replaces_active_project_graph_and_keeps_backup(self):
        _, audio_item = self._register_external_audio("sin_ckpt_src.wav", seconds=0.5)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[audio_item.id],
                mode="single",
                name="SIN Checkpoint Proj",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj_id = created[0].id
        initial = editor_router.open_editor_session(proj_id, db=self.db)
        base_graph = dict(initial["session_data"]["graph"])
        base_graph["settings"] = dict(base_graph.get("settings") or {}, bpm=118.0)

        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="sin",
                data={"graph": base_graph, "snapshots": [], "active_snapshot_id": None, "workspace": None},
            ),
            self.db,
        )
        cp = editor_router.create_project_checkpoint(
            proj_id,
            schemas.ProjectCheckpointCreateRequest(label="Backup 118 BPM"),
            self.db,
        )["checkpoint"]

        # Mutate main active graph to 142 BPM
        mutated_graph = dict(base_graph, settings=dict(base_graph["settings"], bpm=142.0))
        editor_router.save_project_editor_session(
            proj_id,
            schemas.ProjectSessionSaveRequest(
                engine="sin",
                data={"graph": mutated_graph, "snapshots": [], "active_snapshot_id": None, "workspace": None},
            ),
            self.db,
        )
        self.assertEqual(
            editor_router.open_editor_session(proj_id, db=self.db)["session_data"]["graph"]["settings"]["bpm"],
            142.0,
        )

        # Explicit Restore replaces active project.json graph while preserving the backup entry
        editor_router.restore_project_checkpoint(proj_id, cp["id"], self.db)
        proj_row = crud.get_item(self.db, proj_id)
        manifest = project_manifest.read_project_manifest(proj_row)
        self.assertEqual(manifest["session"]["data"]["graph"]["settings"]["bpm"], 118.0)
        self.assertEqual(manifest["graph"]["settings"]["bpm"], 118.0)
        self.assertTrue(any(c["id"] == cp["id"] for c in manifest.get("checkpoints") or []))

        # Opening project in SIN immediately serves the restored active project.json
        reopened = editor_router.open_editor_session(proj_id, db=self.db)
        self.assertEqual(reopened["session_data"]["graph"]["settings"]["bpm"], 118.0)

    def test_non_destructive_export_vault_and_external_folder(self):
        ext_wav, ext_item = self._register_external_audio("field_take.wav", seconds=0.5)
        vault_store_root = vaults.vault_store(self.vault).resolve()

        # 1) Vault export (default) must materialize inside vault_store even for external_reference
        start_job = editor_router.start_media_export(
            schemas.MediaExportRequest(
                source_item_id=ext_item.id,
                main_start_sec=0.05,
                main_end_sec=0.35,
                output_format="wav",
                destination=schemas.MediaExportDestination(
                    mode="vault",
                    vault_id=self.vault.id,
                    filename="chopped",
                    existing_output="cancel",
                ),
            ),
            self.db,
        )
        job = self._poll_media_job(start_job["job_id"])
        self.assertEqual(job["status"], "completed", job.get("error"))
        result = job["result"]
        self.assertTrue(result["registered"])
        out_path = Path(result["exported_paths"][0]).resolve()
        self.assertTrue(out_path.is_file())
        self.assertEqual(out_path.parent, vault_store_root)
        self.assertNotEqual(out_path.parent, ext_wav.parent.resolve())

        conflicts = editor_router.check_export_conflicts(
            schemas.MediaExportRequest(
                source_item_id=ext_item.id,
                output_format="wav",
                destination=schemas.MediaExportDestination(
                    mode="vault",
                    vault_id=self.vault.id,
                    filename="chopped",
                ),
            ),
            self.db,
        )
        self.assertEqual(len(conflicts["conflicts"]), 1)

        # Sequential version export avoids overwrite
        job_v2_start = editor_router.start_media_export(
            schemas.MediaExportRequest(
                source_item_id=ext_item.id,
                output_format="wav",
                destination=schemas.MediaExportDestination(
                    mode="vault",
                    vault_id=self.vault.id,
                    filename="chopped",
                    existing_output="new_version",
                ),
            ),
            self.db,
        )
        job_v2 = self._poll_media_job(job_v2_start["job_id"])
        self.assertEqual(job_v2["status"], "completed", job_v2.get("error"))
        v2_path = Path(job_v2["result"]["exported_paths"][0]).resolve()
        self.assertTrue(v2_path.is_file())
        self.assertNotEqual(v2_path, out_path)

        # 2) External folder export skips GAIA DB registration completely
        db_count_before = self.db.query(models.Item).count()
        ext_out_dir = self.temp_path / "outside_gaia_exports"
        ext_out_dir.mkdir(parents=True, exist_ok=True)
        job_ext_start = editor_router.start_media_export(
            schemas.MediaExportRequest(
                source_item_id=ext_item.id,
                output_format="wav",
                destination=schemas.MediaExportDestination(
                    mode="external_folder",
                    directory_path=str(ext_out_dir),
                    filename="disk_only",
                    existing_output="cancel",
                ),
            ),
            self.db,
        )
        job_ext = self._poll_media_job(job_ext_start["job_id"])
        self.assertEqual(job_ext["status"], "completed", job_ext.get("error"))
        ext_result = job_ext["result"]
        self.assertFalse(ext_result["registered"])
        self.assertEqual(ext_result["items"], [])
        self.assertTrue((ext_out_dir / "disk_only.wav").is_file())
        self.db.expire_all()
        self.assertEqual(self.db.query(models.Item).count(), db_count_before)

    def test_full_length_track_renders_without_four_bar_truncation(self):
        from core.shared_dsp import resolve_and_render_graph
        from ermes.py.compiler import graph_to_workspace

        _, long_item = self._register_external_audio("long_field_take.wav", seconds=10.0)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[long_item.id],
                mode="single",
                name="Long Track SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj = created[0]
        sess = editor_router.open_editor_session(proj.id, db=self.db)
        graph = sess["session_data"]["graph"]
        self.assertEqual(graph["settings"]["total_bars"], "auto")

        # At 120 BPM, 4 bars is only 8.0s; a 10.0s track must render all ~10.0s!
        preview = media_edits_router.render_item_preview(
            proj.id,
            media_edits_router.PreviewRenderRequest(),
            self.db,
        )
        self.assertEqual(preview["status"], "success")
        self.assertGreaterEqual(preview["duration_seconds"], 9.95)
        self.assertEqual(preview["frames"], int(round(preview["duration_seconds"] * preview["sample_rate"])))
        self.assertGreater(len(preview["peaks"]), 100)

        # Workspace compilation path must ALSO preserve full ~10.0s duration!
        ws = graph_to_workspace(graph)
        audio_ws, sr_ws, _ = resolve_and_render_graph(
            base_graph=graph,
            project_root=Path(proj.absolute_path),
            workspace=ws,
        )
        self.assertGreaterEqual(audio_ws.shape[-1] / float(sr_ws), 9.95)

    def test_multitrack_project_autosets_stems_and_zoom_mixdown_mute(self):
        mt_dir = vaults.vault_store(self.vault) / "260720_test_zoom"
        mt_dir.mkdir(parents=True, exist_ok=True)
        zoom = crud.create_item(
            self.db,
            schemas.ZoomH4ItemCreate(
                absolute_path=str(mt_dir.resolve()),
                vault_id=self.vault.id,
                title="260720_test_zoom",
                source_kind="managed",
                source_path=str(mt_dir.resolve()),
            ),
        )
        tr1_p = self.write_audio(mt_dir, "260720_Tr1.WAV", seconds=9.5)
        tr_mic_p = self.write_audio(mt_dir, "260720_TrMic.WAV", seconds=9.5)
        tr_lr_p = self.write_audio(mt_dir, "260720_TrLR.WAV", seconds=9.5)

        stems = {}
        for name, p, role in (
            ("Tr1", tr1_p, "source_channel"),
            ("TrMic", tr_mic_p, "source_channel"),
            ("TrLR", tr_lr_p, "mixdown"),
        ):
            stems[name] = crud.create_item(
                self.db,
                schemas.TrackItemCreate(
                    absolute_path=str(p.resolve()),
                    vault_id=self.vault.id,
                    parent_id=zoom.id,
                    title=name,
                    mime_type="audio/wav",
                    file_hash="h-" + name,
                    size_bytes=p.stat().st_size,
                    attributes={"profile_role": role},
                ),
            )
        self.db.commit()

        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[zoom.id],
                mode="single",
                name="Zoom Auto SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj = created[0]
        sess = editor_router.open_editor_session(proj.id, db=self.db)
        self.assertTrue(sess["is_multitrack"])
        self.assertFalse(sess["is_empty"])

        graph_nodes = sess["session_data"]["graph"]["nodes"]
        node_ids = {n["id"] for n in graph_nodes}
        self.assertNotIn(f"src-{zoom.id}", node_ids)
        self.assertIn(f"grp-{zoom.id}", node_ids)

        layers_by_item = {l["item_id"]: l for l in sess["layers"]}
        self.assertEqual(set(layers_by_item.keys()), {stems["Tr1"].id, stems["TrMic"].id, stems["TrLR"].id})
        self.assertFalse(layers_by_item[stems["Tr1"].id]["muted"])
        self.assertFalse(layers_by_item[stems["TrMic"].id]["muted"])
        self.assertTrue(layers_by_item[stems["TrLR"].id]["muted"])
        self.assertTrue(layers_by_item[stems["TrLR"].id]["is_mixdown"])

        preview = media_edits_router.render_item_preview(
            proj.id,
            media_edits_router.PreviewRenderRequest(),
            self.db,
        )
        self.assertGreaterEqual(preview["duration_seconds"], 9.45)

    def test_graph_add_remove_reset_and_transient_overrides(self):
        _, audio_item = self._register_external_audio("chop_src.wav", seconds=2.0)
        sin_proj = projects_router.create_project(
            schemas.ProjectCreateRequest(
                name="Clean Start SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )

        # Load sample + cuts into empty SIN graph
        updated_sess = editor_router.add_item_to_project_graph(
            sin_proj.id,
            editor_router.GraphAddItemRequest(
                item_id=audio_item.id,
                crop_start=0.25,
                crop_end=0.75,
                pre_gain_db=-3.0,
                volume=0.8,
                cuts=[{"id": "cut-drop", "label": "Drop", "start_sec": 0.5, "end_sec": 1.0}],
            ),
            self.db,
        )
        self.assertEqual(len(updated_sess["layers"]), 1)
        layer = updated_sess["layers"][0]
        self.assertAlmostEqual(layer["crop_start"], 0.25, places=3)
        self.assertAlmostEqual(layer["crop_end"], 0.75, places=3)
        self.assertAlmostEqual(layer["pre_gain_db"], -3.0, places=1)
        self.assertAlmostEqual(layer["volume"], 0.8, places=2)
        self.assertEqual([s["label"] for s in updated_sess["session_data"]["snapshots"]], ["Drop"])

        # Preview with transient override cropping to 0.25..0.5 -> ~0.5s output
        preview = media_edits_router.render_item_preview(
            sin_proj.id,
            media_edits_router.PreviewRenderRequest(
                transient_overrides={f"src-{audio_item.id}": {"crop_start": 0.25, "crop_end": 0.5}}
            ),
            self.db,
        )
        self.assertAlmostEqual(preview["duration_seconds"], 0.5, places=1)

        # Remove channel without deleting underlying DB item
        after_remove = editor_router.remove_project_graph_channel(sin_proj.id, layer["ch_node_id"], self.db)
        self.assertEqual(after_remove["layers"], [])
        self.assertIsNotNone(crud.get_item(self.db, audio_item.id))

        # Add again then reset graph cleanly
        editor_router.add_item_to_project_graph(
            sin_proj.id,
            editor_router.GraphAddItemRequest(item_id=audio_item.id),
            self.db,
        )
        after_reset = editor_router.reset_project_sin_graph(sin_proj.id, self.db)
        self.assertTrue(after_reset["is_empty"])
        self.assertEqual(after_reset["layers"], [])

    def _create_zoom_multitrack(self, name: str = "260720_mt_simple", seconds: float = 1.0):
        mt_dir = vaults.vault_store(self.vault) / name
        mt_dir.mkdir(parents=True, exist_ok=True)
        zoom = crud.create_item(
            self.db,
            schemas.ZoomH4ItemCreate(
                absolute_path=str(mt_dir.resolve()),
                vault_id=self.vault.id,
                title=name,
                source_kind="managed",
                source_path=str(mt_dir.resolve()),
            ),
        )
        tr1_p = self.write_audio(mt_dir, f"{name}_Tr1.WAV", seconds=seconds)
        tr_mic_p = self.write_audio(mt_dir, f"{name}_TrMic.WAV", seconds=seconds)
        tr_lr_p = self.write_audio(mt_dir, f"{name}_TrLR.WAV", seconds=seconds)

        stems = {}
        for label, p, role in (
            ("Tr1", tr1_p, "source_channel"),
            ("TrMic", tr_mic_p, "source_channel"),
            ("TrLR", tr_lr_p, "mixdown"),
        ):
            stems[label] = crud.create_item(
                self.db,
                schemas.TrackItemCreate(
                    absolute_path=str(p.resolve()),
                    vault_id=self.vault.id,
                    parent_id=zoom.id,
                    title=label,
                    mime_type="audio/wav",
                    file_hash=f"h-{name}-{label}",
                    size_bytes=p.stat().st_size,
                    attributes={"profile_role": role},
                ),
            )
        self.db.commit()
        return zoom, stems

    def test_simple_media_multitrack_ephemeral_and_project_persistence(self):
        zoom, stems = self._create_zoom_multitrack("260720_ephemeral_mt", seconds=1.0)

        sess = editor_router.open_editor_session(zoom.id, db=self.db)
        self.assertEqual(sess["persistence"], "ephemeral")
        self.assertEqual(sess["editor_engine"], "simple_media")
        self.assertTrue(sess["is_multitrack"])
        self.assertEqual(len(sess["targets"]), 1)

        cur = sess["current_target"]
        self.assertEqual(cur["id"], f"item:{zoom.id}")
        self.assertTrue(cur["is_multitrack"])
        self.assertEqual(cur["layer_count"], 3)
        layers_by_id = {l["item_id"]: l for l in cur["layers"]}
        self.assertEqual(set(layers_by_id.keys()), {stems["Tr1"].id, stems["TrMic"].id, stems["TrLR"].id})
        self.assertFalse(layers_by_id[stems["Tr1"].id]["default_muted"])
        self.assertFalse(layers_by_id[stems["TrMic"].id]["default_muted"])
        self.assertTrue(layers_by_id[stems["TrLR"].id]["default_muted"])
        self.assertTrue(layers_by_id[stems["TrLR"].id]["is_mixdown"])

        # Realtime graph contains per-stem channels feeding single group bus -> master
        rt_graph = cur["realtime_graph"]
        self.assertIsNotNone(rt_graph)
        rt_nodes = {n["id"] for n in rt_graph["nodes"]}
        self.assertIn(f"grp-{zoom.id}", rt_nodes)
        self.assertIn("master", rt_nodes)
        for s in stems.values():
            self.assertIn(f"src-{s.id}", rt_nodes)
            self.assertIn(f"ch-{s.id}", rt_nodes)

        # Save and reload per-layer gain/mute/solo + global cuts in a Simple Media project
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[zoom.id],
                mode="single",
                name="Simple MT Proj",
                project_kind="audio",
                editor_engine="simple_media",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj = created[0]
        editor_router.save_project_editor_session(
            proj.id,
            schemas.ProjectSessionSaveRequest(
                engine="simple_media",
                data={
                    "active_target_id": f"item:{zoom.id}",
                    "targets": {
                        f"item:{zoom.id}": {
                            "main_start_sec": 0.1,
                            "main_end_sec": 0.9,
                            "pre_gain_db": -2.0,
                            "volume": 0.85,
                            "layers": [
                                {"item_id": stems["Tr1"].id, "pre_gain_db": 4.5, "volume": 1.0, "muted": False, "solo": False},
                                {"item_id": stems["TrMic"].id, "pre_gain_db": -3.0, "volume": 1.0, "muted": True, "solo": False},
                                {"item_id": stems["TrLR"].id, "pre_gain_db": 0.0, "volume": 1.0, "muted": True, "solo": True},
                            ],
                            "cuts": [
                                {"id": "gcut-1", "label": "Intro", "start_sec": 0.1, "end_sec": 0.5},
                                {"id": "gcut-2", "label": "Outro", "start_sec": 0.5, "end_sec": 0.9},
                            ],
                        }
                    },
                },
            ),
            self.db,
        )

        reopened = editor_router.open_editor_session(proj.id, db=self.db)
        saved_state = reopened["session_data"]["targets"][f"item:{zoom.id}"]
        self.assertTrue(saved_state["is_multitrack"])
        self.assertEqual([c["label"] for c in saved_state["cuts"]], ["Intro", "Outro"])
        saved_layers = {l["item_id"]: l for l in saved_state["layers"]}
        self.assertAlmostEqual(saved_layers[stems["Tr1"].id]["pre_gain_db"], 4.5)
        self.assertTrue(saved_layers[stems["TrMic"].id]["muted"])
        self.assertTrue(saved_layers[stems["TrLR"].id]["solo"])

    def test_simple_media_multitrack_sum_export_and_global_cuts(self):
        import soundfile as sf

        zoom, stems = self._create_zoom_multitrack("260720_export_mt", seconds=1.0)
        sr = sf.info(stems["Tr1"].absolute_path).samplerate
        vault_store_root = vaults.vault_store(self.vault).resolve()

        # All-muted export is rejected cleanly
        with self.assertRaises(HTTPException) as muted_err:
            editor_router.start_media_export(
                schemas.MediaExportRequest(
                    source_item_id=zoom.id,
                    target_id=f"item:{zoom.id}",
                    layers=[
                        schemas.MediaEditLayer(item_id=stems["Tr1"].id, muted=True),
                        schemas.MediaEditLayer(item_id=stems["TrMic"].id, muted=True),
                        schemas.MediaEditLayer(item_id=stems["TrLR"].id, muted=True),
                    ],
                    output_format="wav",
                    destination=schemas.MediaExportDestination(mode="vault", vault_id=self.vault.id, filename="bad_mute"),
                ),
                self.db,
            )
        self.assertEqual(muted_err.exception.status_code, 400)

        # Export 2 global summed cuts to vault (must land in vault root, not inside multitrack folder)
        start_job = editor_router.start_media_export(
            schemas.MediaExportRequest(
                source_item_id=zoom.id,
                target_id=f"item:{zoom.id}",
                segments=[
                    schemas.MediaEditSegment(id="c1", label="Verse", start_frame=0, end_frame=int(sr * 0.4)),
                    schemas.MediaEditSegment(id="c2", label="Hook", start_frame=int(sr * 0.4), end_frame=int(sr * 0.9)),
                ],
                layers=[
                    schemas.MediaEditLayer(item_id=stems["Tr1"].id, pre_gain_db=-6.0, muted=False, solo=False),
                    schemas.MediaEditLayer(item_id=stems["TrMic"].id, pre_gain_db=0.0, muted=False, solo=True),
                    schemas.MediaEditLayer(item_id=stems["TrLR"].id, pre_gain_db=0.0, muted=True, solo=False),
                ],
                pre_gain_db=-3.0,
                volume=1.0,
                output_format="wav",
                destination=schemas.MediaExportDestination(
                    mode="vault",
                    vault_id=self.vault.id,
                    filename="mt_sum",
                    existing_output="cancel",
                ),
            ),
            self.db,
        )
        job = self._poll_media_job(start_job["job_id"])
        self.assertEqual(job["status"], "completed", job.get("error"))
        paths = [Path(p).resolve() for p in job["result"]["exported_paths"]]
        self.assertEqual(len(paths), 2)
        for p in paths:
            self.assertTrue(p.is_file())
            self.assertEqual(p.parent, vault_store_root)
        self.assertAlmostEqual(sf.info(str(paths[0])).duration, 0.4, places=2)
        self.assertAlmostEqual(sf.info(str(paths[1])).duration, 0.5, places=2)

    def test_simple_media_multitrack_upgrade_to_sin_project_and_add_to_sin(self):
        zoom, stems = self._create_zoom_multitrack("260720_upgrade_mt", seconds=1.0)

        # 1) Upgrade ephemeral Simple Media multitrack session -> full SIN bus project
        promo = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[zoom.id],
                mode="single",
                name="Upgraded Multitrack SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
                initial_session={
                    "engine": "simple_media",
                    "data": {
                        "active_target_id": f"item:{zoom.id}",
                        "targets": {
                            f"item:{zoom.id}": {
                                "item_id": zoom.id,
                                "target_id": f"item:{zoom.id}",
                                "is_multitrack": True,
                                "main_start_sec": 0.1,
                                "main_end_sec": 0.8,
                                "pre_gain_db": -2.0,
                                "volume": 0.9,
                                "normalize": True,
                                "layers": [
                                    {"item_id": stems["Tr1"].id, "pre_gain_db": 3.0, "volume": 1.0, "muted": False, "solo": False},
                                    {"item_id": stems["TrMic"].id, "pre_gain_db": -6.0, "volume": 1.0, "muted": True, "solo": False},
                                    {"item_id": stems["TrLR"].id, "pre_gain_db": 0.0, "volume": 1.0, "muted": False, "solo": False},
                                ],
                                "cuts": [
                                    {"id": "cut-a", "label": "Part A", "start_sec": 0.1, "end_sec": 0.4},
                                    {"id": "cut-b", "label": "Part B", "start_sec": 0.4, "end_sec": 0.8},
                                ],
                            }
                        },
                    },
                },
            ),
            self.db,
        )
        proj = promo[0]
        sess = editor_router.open_editor_session(proj.id, db=self.db)
        graph = sess["session_data"]["graph"]
        nodes_by_id = {n["id"]: n for n in graph["nodes"]}
        conns = {(c["from"], c["to"]) for c in graph["connections"]}

        grp_id = f"grp-{zoom.id}"
        self.assertIn(grp_id, nodes_by_id)
        self.assertIn((grp_id, "master"), conns)
        self.assertTrue(graph["settings"]["output"]["normalize"])

        # Group bus carries global pre_gain_db & volume
        grp_chain = {m["id"]: m for m in nodes_by_id[grp_id]["properties"]["chain"]}
        self.assertAlmostEqual(grp_chain["pre"]["params"]["gain"], 10.0 ** (-2.0 / 20.0), places=3)
        self.assertAlmostEqual(grp_chain["fader"]["params"]["gain"], 0.9, places=3)

        # Every stem routes src-{id} -> ch-{id} -> grp-{zoom.id} -> master with global trim & per-layer gain/mute
        layers_by_id = {l["item_id"]: l for l in sess["layers"]}
        for label, stem in stems.items():
            src_id = f"src-{stem.id}"
            ch_id = f"ch-{stem.id}"
            self.assertIn((src_id, ch_id), conns)
            self.assertIn((ch_id, grp_id), conns)
            self.assertAlmostEqual(nodes_by_id[src_id]["properties"]["crop_start"], 0.1, places=2)
            self.assertAlmostEqual(nodes_by_id[src_id]["properties"]["crop_end"], 0.8, places=2)
            self.assertEqual(layers_by_id[stem.id]["group_node_id"], grp_id)

        self.assertAlmostEqual(layers_by_id[stems["Tr1"].id]["pre_gain_db"], 3.0, places=1)
        self.assertFalse(layers_by_id[stems["Tr1"].id]["muted"])
        self.assertAlmostEqual(layers_by_id[stems["TrMic"].id]["pre_gain_db"], -6.0, places=1)
        self.assertTrue(layers_by_id[stems["TrMic"].id]["muted"])
        self.assertFalse(layers_by_id[stems["TrLR"].id]["muted"])

        # Global cuts turned into multi-stem SIN snapshots covering all stems
        snaps = sess["session_data"]["snapshots"]
        self.assertEqual([s["label"] for s in snaps], ["Part A", "Part B"])
        for stem in stems.values():
            ov_a = snaps[0]["overrides"][f"src-{stem.id}"]
            self.assertAlmostEqual(ov_a["crop_start"], 0.1, places=2)
            self.assertAlmostEqual(ov_a["crop_end"], 0.4, places=2)
            ov_b = snaps[1]["overrides"][f"src-{stem.id}"]
            self.assertAlmostEqual(ov_b["crop_start"], 0.4, places=2)
            self.assertAlmostEqual(ov_b["crop_end"], 0.8, places=2)

        # Offline preview render of upgraded SIN multitrack succeeds
        preview = media_edits_router.render_item_preview(
            proj.id,
            media_edits_router.PreviewRenderRequest(),
            self.db,
        )
        self.assertEqual(preview["status"], "success")
        self.assertAlmostEqual(preview["duration_seconds"], 0.7, places=1)

        # 2) + SIN into an existing empty SIN project also preserves per-layer gains/solo and global cuts
        existing_sin = projects_router.create_project(
            schemas.ProjectCreateRequest(
                name="Target SIN",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        added_sess = editor_router.add_item_to_project_graph(
            existing_sin.id,
            editor_router.GraphAddItemRequest(
                item_id=zoom.id,
                crop_start=0.2,
                crop_end=0.7,
                pre_gain_db=-1.5,
                volume=0.8,
                layers=[
                    {"item_id": stems["Tr1"].id, "pre_gain_db": 2.0, "volume": 1.0, "muted": False, "solo": True},
                    {"item_id": stems["TrMic"].id, "pre_gain_db": 0.0, "volume": 1.0, "muted": False, "solo": False},
                    {"item_id": stems["TrLR"].id, "pre_gain_db": 0.0, "volume": 1.0, "muted": True, "solo": False},
                ],
                cuts=[{"id": "add-cut-1", "label": "Drop", "start_sec": 0.25, "end_sec": 0.6}],
            ),
            self.db,
        )
        added_layers = {l["item_id"]: l for l in added_sess["layers"]}
        self.assertFalse(added_layers[stems["Tr1"].id]["muted"])
        self.assertTrue(added_layers[stems["TrMic"].id]["muted"])
        self.assertTrue(added_layers[stems["TrLR"].id]["muted"])
        self.assertAlmostEqual(added_layers[stems["Tr1"].id]["pre_gain_db"], 2.0, places=1)
        self.assertEqual(len(added_sess["session_data"]["snapshots"]), 1)
        self.assertEqual(
            set(added_sess["session_data"]["snapshots"][0]["overrides"].keys()),
            {f"src-{s.id}" for s in stems.values()},
        )

    def test_in_place_multitrack_upgrade_inside_folder_wraps_multitrack_and_preserves_gain(self):
        from gaia import project_service, reconciler

        outer = project_service.create_folder(self.db, "Jam Sessions", vault_id=self.vault.id)
        mt_dir = Path(outer.absolute_path) / "Take 01"
        mt_dir.mkdir(parents=True, exist_ok=True)
        mt = crud.create_item(
            self.db,
            schemas.MultitrackItemCreate(
                absolute_path=str(mt_dir.resolve()),
                vault_id=self.vault.id,
                parent_id=outer.id,
                title="Take 01",
                source_kind="managed",
                source_path=str(mt_dir.resolve()),
            ),
        )
        kick_p = self.write_audio(mt_dir, "1 KK.wav", seconds=1.0)
        bass_p = self.write_audio(mt_dir, "2 Bass.wav", seconds=1.0)
        kick = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(kick_p.resolve()),
                vault_id=self.vault.id,
                parent_id=mt.id,
                file_hash="h-kk",
                size_bytes=kick_p.stat().st_size,
                mime_type="audio/wav",
            ),
        )
        bass = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(bass_p.resolve()),
                vault_id=self.vault.id,
                parent_id=mt.id,
                file_hash="h-bass",
                size_bytes=bass_p.stat().st_size,
                mime_type="audio/wav",
            ),
        )
        self.db.commit()

        # Upgrade same-name multitrack folder into a SIN project inside the outer folder,
        # moving the multitrack beneath the project and keeping Simple Media gain changes.
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[mt.id],
                mode="single",
                name="Take 01",
                vault_id=self.vault.id,
                parent_id=outer.id,
                move_files=True,
                project_kind="audio",
                editor_engine="sin",
                initial_session={
                    "engine": "simple_media",
                    "data": {
                        "active_target_id": f"item:{mt.id}",
                        "targets": {
                            f"item:{mt.id}": {
                                "item_id": mt.id,
                                "target_id": f"item:{mt.id}",
                                "is_multitrack": True,
                                "pre_gain_db": -1.5,
                                "volume": 0.9,
                                "layers": [
                                    {"item_id": kick.id, "pre_gain_db": 3.5, "volume": 0.8, "muted": False, "solo": False},
                                    {"item_id": bass.id, "pre_gain_db": -4.0, "volume": 0.7, "muted": True, "solo": False},
                                ],
                                "cuts": [
                                    {"id": "jam-cut-1", "label": "Groove", "start_sec": 0.1, "end_sec": 0.6},
                                ],
                            }
                        },
                    },
                },
            ),
            self.db,
        )
        proj = created[0]
        self.assertEqual(proj.parent_id, outer.id)
        self.assertEqual(Path(proj.absolute_path).resolve(), (Path(outer.absolute_path) / "Take 01").resolve())

        moved_mt = crud.get_item(self.db, mt.id)
        self.assertEqual(moved_mt.type, "multitrack")
        self.assertEqual(moved_mt.parent_id, proj.id)
        self.assertEqual(Path(moved_mt.absolute_path).resolve(), (Path(proj.absolute_path) / "Take 01").resolve())
        self.assertTrue((Path(moved_mt.absolute_path) / "1 KK.wav").is_file())
        self.assertTrue((Path(moved_mt.absolute_path) / "2 Bass.wav").is_file())

        sess = editor_router.open_editor_session(proj.id, db=self.db)
        self.assertTrue(sess["is_multitrack"])
        layers_by_id = {l["item_id"]: l for l in sess["layers"]}
        self.assertEqual(set(layers_by_id.keys()), {kick.id, bass.id})
        self.assertAlmostEqual(layers_by_id[kick.id]["pre_gain_db"], 3.5, places=1)
        self.assertAlmostEqual(layers_by_id[kick.id]["volume"], 0.8, places=2)
        self.assertFalse(layers_by_id[kick.id]["muted"])
        self.assertAlmostEqual(layers_by_id[bass.id]["pre_gain_db"], -4.0, places=1)
        self.assertAlmostEqual(layers_by_id[bass.id]["volume"], 0.7, places=2)
        self.assertTrue(layers_by_id[bass.id]["muted"])
        self.assertEqual([s["label"] for s in sess["session_data"]["snapshots"]], ["Groove"])

        preview = media_edits_router.render_item_preview(
            proj.id,
            media_edits_router.PreviewRenderRequest(),
            self.db,
        )
        self.assertEqual(preview["status"], "success")

        status = reconciler.scan_vault_discrepancies(self.db, self.vault.id)
        self.assertTrue(status["in_sync"], status)
        self.assertEqual(status["total_discrepancies"], 0)

    def test_open_in_sin_resolves_paths_sets_global_free_and_preserves_unity_stems(self):
        from ermes.py.compiler import compile_workspace_to_audio_node_model, graph_to_workspace
        from core.plan_packer import pack_audio_node_model
        from core.system import System

        mt_dir = vaults.vault_store(self.vault) / "Jam Take"
        mt_dir.mkdir(parents=True, exist_ok=True)
        mt = crud.create_item(
            self.db,
            schemas.MultitrackItemCreate(
                absolute_path=str(mt_dir.resolve()),
                vault_id=self.vault.id,
                title="Jam Take",
                source_kind="managed",
                source_path=str(mt_dir.resolve()),
            ),
        )
        kick_p = self.write_audio(mt_dir, "1 Kick.wav", seconds=9.5)
        bass_p = self.write_audio(mt_dir, "2 Bass.wav", seconds=9.5)
        kick = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(kick_p.resolve()),
                vault_id=self.vault.id,
                parent_id=mt.id,
                title="1 Kick",
                mime_type="audio/wav",
                file_hash="h-k-sin",
                size_bytes=kick_p.stat().st_size,
            ),
        )
        bass = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(bass_p.resolve()),
                vault_id=self.vault.id,
                parent_id=mt.id,
                title="2 Bass",
                mime_type="audio/wav",
                file_hash="h-b-sin",
                size_bytes=bass_p.stat().st_size,
            ),
        )
        self.db.commit()

        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[mt.id],
                mode="single",
                name="Jam Take",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
                move_files=True,
            ),
            self.db,
        )
        proj = created[0]
        sess = editor_router.open_editor_session(proj.id, db=self.db)
        self.assertEqual(Path(sess["project_root"]).resolve(), Path(proj.absolute_path).resolve())
        for layer in sess["layers"]:
            self.assertTrue(Path(layer["absolute_path"]).is_file())
            self.assertGreater(layer["duration_seconds"], 9.0)

        ws = graph_to_workspace(sess["session_data"]["graph"], project_root=sess["project_root"])
        gp = ws["graph"]["extra"]["global_parameters"]
        self.assertEqual(gp["total_bars"], -1)

        sample_nodes = [n for n in ws["graph"]["nodes"] if n["type"] == "Audio/Sample"]
        track_nodes = [n for n in ws["graph"]["nodes"] if n["type"] == "Audio/Track"]
        self.assertEqual(len(sample_nodes), 2)
        for sn in sample_nodes:
            props = sn["properties"]
            self.assertTrue(Path(props["filepath"]).is_absolute())
            self.assertTrue(Path(props["filepath"]).is_file())
            self.assertIn(props["library_item_id"], {kick.id, bass.id})
            self.assertFalse(props["is_external"])
            self.assertGreater(props["duration_seconds"], 9.0)
            self.assertEqual(props["chain"][0]["params"]["gain_db"], 0.0)
        for tn in track_nodes:
            self.assertEqual(tn["properties"]["total_bars"], "global")

        model = compile_workspace_to_audio_node_model(ws)
        self.assertIsNone(model.total_bars)
        plan = pack_audio_node_model(model, System(bpm=120.0, sample_rate=48000, render_mode="preview"))
        self.assertEqual(plan.explicit_duration_sec, 0.0)
        self.assertEqual(len(plan.sources), 2)

    def test_multistem_quick_peaks_sums_per_subgroup_transparently(self):
        import numpy as np
        import soundfile as sf
        from core.plan_packer import pack_canonical_graph
        from core.realtime_host import RealtimeAudioHost

        out_dir = vaults.vault_store(self.vault) / "subgroup_peaks"
        out_dir.mkdir(parents=True, exist_ok=True)
        sr = 48000
        n = sr * 2
        t = np.linspace(0.0, 2.0, n, endpoint=False, dtype=np.float32)

        # Drums active in first half only; Vocals active in second half only; Melodics silent
        drums_sig = np.where(t < 1.0, 0.4 * np.sin(2.0 * np.pi * 120.0 * t), 0.0).astype(np.float32)
        vocals_sig = np.where(t >= 1.0, 0.5 * np.sin(2.0 * np.pi * 440.0 * t), 0.0).astype(np.float32)
        silent_sig = np.zeros(n, dtype=np.float32)

        drums_p = out_dir / "kick.wav"
        vocals_p = out_dir / "vox.wav"
        silent_p = out_dir / "bass.wav"
        sf.write(str(drums_p), drums_sig, sr)
        sf.write(str(vocals_p), vocals_sig, sr)
        sf.write(str(silent_p), silent_sig, sr)

        graph = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": "auto"},
            "output": "master",
            "nodes": [
                {"id": "src-1", "type": "sample", "properties": {"node_name": "Kick", "filepath": str(drums_p), "sample_type": "one_shot", "stretch_mode": "off"}},
                {"id": "ch-1", "type": "track", "properties": {"node_name": "Kick", "total_bars": "auto", "chain": []}},
                {"id": "src-2", "type": "sample", "properties": {"node_name": "Bass", "filepath": str(silent_p), "sample_type": "one_shot", "stretch_mode": "off"}},
                {"id": "ch-2", "type": "track", "properties": {"node_name": "Bass", "total_bars": "auto", "chain": []}},
                {"id": "src-3", "type": "sample", "properties": {"node_name": "Vocal", "filepath": str(vocals_p), "sample_type": "one_shot", "stretch_mode": "off"}},
                {"id": "ch-3", "type": "track", "properties": {"node_name": "Vocal", "total_bars": "auto", "chain": []}},
                {"id": "grp-drums", "type": "track", "properties": {"node_name": "Drums", "total_bars": "auto", "chain": []}},
                {"id": "grp-melodics", "type": "track", "properties": {"node_name": "Melodics", "total_bars": "auto", "chain": []}},
                {"id": "grp-vocals", "type": "track", "properties": {"node_name": "Vocals", "total_bars": "auto", "chain": []}},
                {"id": "master", "type": "track", "role": "master", "properties": {"node_name": "Master Output", "total_bars": "auto", "chain": []}},
            ],
            "connections": [
                {"from": "src-1", "to": "ch-1", "type": "audio"},
                {"from": "ch-1", "to": "grp-drums", "type": "audio"},
                {"from": "src-2", "to": "ch-2", "type": "audio"},
                {"from": "ch-2", "to": "grp-melodics", "type": "audio"},
                {"from": "src-3", "to": "ch-3", "type": "audio"},
                {"from": "ch-3", "to": "grp-vocals", "type": "audio"},
                {"from": "grp-drums", "to": "master", "type": "audio"},
                {"from": "grp-melodics", "to": "master", "type": "audio"},
                {"from": "grp-vocals", "to": "master", "type": "audio"},
            ],
        }

        plan = pack_canonical_graph(graph, sample_rate=sr)
        host = RealtimeAudioHost("test-subgroups")
        master_peaks, bus_peaks = host._compute_multistem_quick_peaks(plan, 2.0, 64)

        def half_peak(arr, first_half: bool) -> float:
            pairs = len(arr) // 2
            sl = range(2, pairs // 2 - 2) if first_half else range(pairs // 2 + 2, pairs - 2)
            return max(abs(arr[i * 2 + 1]) for i in sl)

        self.assertGreater(half_peak(bus_peaks["grp-drums"], True), 0.3)
        self.assertLess(half_peak(bus_peaks["grp-drums"], False), 0.02)

        self.assertLess(half_peak(bus_peaks["grp-melodics"], True), 0.02)
        self.assertLess(half_peak(bus_peaks["grp-melodics"], False), 0.02)

        self.assertLess(half_peak(bus_peaks["grp-vocals"], True), 0.02)
        self.assertGreater(half_peak(bus_peaks["grp-vocals"], False), 0.4)

        # Master combines Drums (first half) + Vocals (second half)
        self.assertGreater(half_peak(master_peaks, True), 0.3)
        self.assertGreater(half_peak(master_peaks, False), 0.4)

    def test_extract_sin_snapshot_to_isolated_project_in_same_folder(self):
        from gaia import reference_service, vaults as gaia_vaults
        from gaia.editor import checkpoints as editor_checkpoints

        folder_path = gaia_vaults.vault_store(self.vault) / "Nested Jams"
        folder_path.mkdir(parents=True, exist_ok=True)
        folder = models.FolderItem(
            type="folder",
            title="Nested Jams",
            source_kind="folder",
            absolute_path=str(folder_path),
            vault_id=self.vault.id,
        )
        self.db.add(folder)
        self.db.flush()

        _, audio_item = self._register_external_audio("long_jam.wav", seconds=1.0)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[audio_item.id],
                mode="single",
                name="Long Jam",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
                parent_id=folder.id,
            ),
            self.db,
        )
        proj = created[0]
        src_id = f"src-{audio_item.id}"

        opened = editor_router.open_editor_session(proj.id, db=self.db)
        base_graph = opened["session_data"]["graph"]
        editor_router.save_project_sin_snapshot(
            proj.id,
            {
                "snapshot": {
                    "format": "sin-snapshot",
                    "version": 1,
                    "id": "song-11",
                    "label": "Song 11",
                    "overrides": {
                        src_id: {
                            "crop_start": 0.25,
                            "crop_end": 0.75,
                        }
                    },
                },
                "make_active": True,
            },
            db=self.db,
        )

        res = editor_router.extract_project_sin_snapshot(
            proj.id,
            "song-11",
            {"name": "Isolated Song 11"},
            db=self.db,
        )
        self.assertEqual(res["status"], "ok")
        new_proj = res["project"]
        self.assertNotEqual(new_proj["id"], proj.id)
        self.assertEqual(new_proj["parent_id"], folder.id)
        self.assertEqual(new_proj["vault_id"], self.vault.id)
        self.assertEqual(new_proj["title"], "Isolated Song 11")

        # Original project remains intact with its snapshot
        orig_opened = editor_router.open_editor_session(proj.id, db=self.db)
        self.assertEqual(len(orig_opened["session_data"]["snapshots"]), 1)

        # Extracted project has baked graph, empty snapshots, provenance, and baseline checkpoint
        new_opened = editor_router.open_editor_session(new_proj["id"], db=self.db)
        new_data = new_opened["session_data"]
        self.assertEqual(new_data["snapshots"], [])
        self.assertIsNone(new_data["active_snapshot_id"])
        self.assertEqual(new_data["extracted_from"]["project_id"], proj.id)
        self.assertEqual(new_data["extracted_from"]["snapshot_id"], "song-11")

        new_nodes = {n["id"]: n for n in new_data["graph"]["nodes"]}
        self.assertAlmostEqual(new_nodes[src_id]["properties"]["crop_start"], 0.25, places=4)
        self.assertAlmostEqual(new_nodes[src_id]["properties"]["crop_end"], 0.75, places=4)

        ckpts = editor_checkpoints.list_checkpoints(self.db, new_proj["id"])
        self.assertEqual(len(ckpts), 1)
        self.assertIn("Extracted baseline", ckpts[0]["label"])

        # Source audio is linked by reference without duplicating files
        refs = reference_service.list_references(self.db, new_proj["id"])
        self.assertTrue(any(r.to_item_id == audio_item.id and r.relation_kind == "use" for r in refs))

    def test_project_session_persists_bounded_history_and_save_log(self):
        from gaia.editor import checkpoints as editor_checkpoints

        _, audio_item = self._register_external_audio("hist_src.wav", seconds=0.5)
        created = projects_router.create_projects_from_items(
            schemas.ProjectFromItemsRequest(
                item_ids=[audio_item.id],
                mode="single",
                name="History Proj",
                project_kind="audio",
                editor_engine="sin",
                vault_id=self.vault.id,
            ),
            self.db,
        )
        proj_id = created[0].id
        initial = editor_router.open_editor_session(proj_id, db=self.db)
        base_graph = dict(initial["session_data"]["graph"])

        # Save 35 times with 60 distinct edits -> persisted caps (50 edits, 30 saves) must hold
        for idx in range(35):
            base_graph["settings"] = dict(base_graph.get("settings") or {}, bpm=100.0 + idx)
            batch_edits = [
                {
                    "id": f"ed-{idx}-a",
                    "at": f"2026-12-10T01:{idx:02d}:01+00:00",
                    "label": f"Edit {idx}A",
                    "category": "param",
                },
                {
                    "id": f"ed-{idx}-b",
                    "at": f"2026-12-10T01:{idx:02d}:02+00:00",
                    "label": f"Edit {idx}B",
                    "category": "fx",
                },
            ]
            save_res = editor_router.save_project_editor_session(
                proj_id,
                schemas.ProjectSessionSaveRequest(
                    engine="sin",
                    data={"graph": base_graph, "snapshots": [], "active_snapshot_id": None, "workspace": None},
                    history={
                        "last_edited_at": f"2026-12-10T01:{idx:02d}:02+00:00",
                        "edits_since_last_save": 2,
                        "save_summary": f"Saved step {idx}",
                        "recent_edits": batch_edits,
                    },
                ),
                self.db,
            )
            self.assertEqual(save_res["status"], "saved")

        reopened = editor_router.open_editor_session(proj_id, db=self.db)
        hist = reopened["history"]
        self.assertEqual(hist["last_edited_at"], "2026-12-10T01:34:02+00:00")
        self.assertIsNotNone(hist["last_saved_at"])
        self.assertEqual(len(hist["recent_edits"]), 50)
        self.assertEqual(len(hist["save_log"]), 30)
        self.assertEqual(hist["save_log"][-1]["source"], "sin")
        self.assertEqual(hist["save_log"][-1]["summary"], "Saved step 34")

        # Checkpoint creation + restore appends a checkpoint save_log entry and preserves recent_edits
        cp = editor_checkpoints.create_checkpoint(self.db, proj_id, label="V1")
        restore_res = editor_checkpoints.restore_checkpoint(self.db, proj_id, cp["id"])
        self.assertEqual(len(restore_res["history"]["recent_edits"]), 50)
        self.assertEqual(restore_res["history"]["save_log"][-1]["source"], "checkpoint")
        self.assertIn("Restored checkpoint: V1", restore_res["history"]["save_log"][-1]["summary"])


if __name__ == "__main__":
    unittest.main()
