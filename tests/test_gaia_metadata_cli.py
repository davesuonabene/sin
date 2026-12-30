from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gaia import catalog, crud, database, history_service, main as gaia_main, metadata_cli, models, schemas, vaults
from tests.support import GaiaTestCase
from tests.test_gaia_agent_api import AsgiClient


class TestGaiaMetadataCli(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="gaia-metadata-cli-")
        self.addCleanup(self.temporary_directory.cleanup)
        self.database = Path(self.temporary_directory.name) / "gaia.db"
        self.connection = sqlite3.connect(self.database)
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.connection.execute(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                type TEXT NOT NULL,
                absolute_path TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                updated_at TEXT
            )
            """
        )
        self.connection.executemany(
            "INSERT INTO items (id, type, absolute_path, metadata_json) VALUES (?, ?, ?, ?)",
            (
                (1, "track", str(Path(self.temporary_directory.name) / "one.wav"), json.dumps({"audio_metadata": {"title": "One", "release_year": 1991}})),
                (2, "track", str(Path(self.temporary_directory.name) / "two.wav"), json.dumps({"audio_metadata": {"title": "Two"}})),
                (3, "sample", str(Path(self.temporary_directory.name) / "sample.wav"), "{}"),
            ),
        )
        self.connection.commit()

    def test_list_show_and_update_track_metadata(self):
        self.assertEqual([row["item_id"] for row in metadata_cli.list_tracks(self.connection)], [1, 2])
        self.assertEqual(metadata_cli.show_track(self.connection, 1)["release_year"], 1991)

        result = metadata_cli.update_track(
            self.connection,
            1,
            {"release_year": "2004", "album": "Catalog Album", "comment": None},
        )
        self.connection.commit()

        self.assertEqual(result["before"]["release_year"], 1991)
        self.assertEqual((result["after"]["release_year"], result["after"]["album"]), (2004, "Catalog Album"))
        self.assertEqual(metadata_cli.show_track(self.connection, 1)["release_year"], 2004)

    def test_batch_is_validated_before_writes_and_supports_dry_run(self):
        document = [
            {"item_id": 1, "changes": {"release_year": 2001}},
            {"item_id": 2, "release_year": 2002},
        ]
        preview = metadata_cli.apply_batch(self.connection, document, dry_run=True)
        self.assertEqual([row["after"]["release_year"] for row in preview], [2001, 2002])
        self.assertEqual(metadata_cli.show_track(self.connection, 1)["release_year"], 1991)

        with self.assertRaises(metadata_cli.MetadataEditError):
            metadata_cli.apply_batch(
                self.connection,
                [
                    {"item_id": 1, "release_year": 2001},
                    {"item_id": 3, "release_year": 2003},
                ],
            )
        self.assertEqual(metadata_cli.show_track(self.connection, 1)["release_year"], 1991)

        metadata_cli.apply_batch(self.connection, document)
        self.connection.commit()
        self.assertEqual(metadata_cli.show_track(self.connection, 2)["release_year"], 2002)


class TestGaiaMetadataCliSideEffects(GaiaTestCase):
    def setUp(self):
        super().setUp()
        raw = self.engine.raw_connection()
        try:
            database.ensure_catalog_acceleration_raw(raw)
            raw.commit()
        finally:
            raw.close()
        self.db_path = self.temp_path / "test.db"

        store = vaults.vault_store(self.vault)
        w1 = self.write_audio(store / "tracks", "One.wav")
        w2 = self.write_audio(store / "tracks", "Two.wav")
        self.track1 = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(w1.resolve()),
                vault_id=self.vault.id,
                type="track",
                title="Track One",
                album="Original Album",
                release_year=1995,
            ),
        )
        self.track2 = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(w2.resolve()),
                vault_id=self.vault.id,
                type="track",
                title="Track Two",
                album="Second Album",
                release_year=1998,
            ),
        )
        self.db.commit()

    def _run_cli(self, argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = metadata_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_offline_sqlite_set_and_apply_record_history_actor_rev_and_support_undo(self):
        rev_before = catalog.get_library_rev(catalog.unwrap_raw_connection(self.db))

        # Single set with GAIA_ACTOR attribution
        code, stdout, stderr = self._run_cli(
            ["--database", str(self.db_path), "set", str(self.track1.id), "album=Remastered", "release_year=2020"],
            env={"GAIA_ACTOR": "agent:meta-test"},
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("deprecated", stderr.lower())
        payload = json.loads(stdout)
        self.assertEqual(payload["before"]["album"], "Original Album")
        self.assertEqual(payload["after"]["album"], "Remastered")
        self.assertEqual(payload["after"]["release_year"], 2020)

        self.db.expire_all()
        rev_after = catalog.get_library_rev(catalog.unwrap_raw_connection(self.db))
        self.assertGreater(rev_after, rev_before)

        hist_rows = history_service.list_history(self.db, limit=10)
        self.assertEqual(len(hist_rows), 1)
        h0 = hist_rows[0]
        self.assertEqual(h0["op"], "patch")
        self.assertEqual(h0["actor"], "agent:meta-test")
        self.assertEqual(h0["vault_id"], self.vault.id)
        self.assertTrue(h0["reversible"])

        # Undo via GAIA history_service must cleanly restore original metadata!
        history_service.undo_op(self.db, h0["id"], actor="test-undo")
        self.db.expire_all()
        restored = crud.get_item(self.db, self.track1.id)
        self.assertEqual(restored.audio_metadata.get("album"), "Original Album")
        self.assertEqual(restored.audio_metadata.get("release_year"), 1995)

        # Atomic batch apply records a single reversible history row covering both tracks
        batch_file = self.temp_path / "batch.json"
        batch_file.write_text(
            json.dumps([
                {"item_id": self.track1.id, "genre": "Ambient"},
                {"item_id": self.track2.id, "release_year": 2024},
            ]),
            encoding="utf-8",
        )
        rev_before_batch = catalog.get_library_rev(catalog.unwrap_raw_connection(self.db))
        code_b, out_b, err_b = self._run_cli(
            ["--database", str(self.db_path), "apply", str(batch_file)],
            env={"GAIA_ACTOR": "batch-script"},
        )
        self.assertEqual(code_b, 0, err_b)
        self.assertEqual(len(json.loads(out_b)), 2)

        self.db.expire_all()
        self.assertGreater(catalog.get_library_rev(catalog.unwrap_raw_connection(self.db)), rev_before_batch)
        latest_hist = history_service.list_history(self.db, limit=1)[0]
        self.assertEqual(latest_hist["op"], "patch")
        self.assertEqual(latest_hist["actor"], "batch-script")
        self.assertEqual(latest_hist["after"]["updated_ids"], [self.track1.id, self.track2.id])

        history_service.undo_op(self.db, latest_hist["id"], actor="test-undo")
        self.db.expire_all()
        self.assertIsNone(crud.get_item(self.db, self.track1.id).audio_metadata.get("genre"))
        self.assertEqual(crud.get_item(self.db, self.track2.id).audio_metadata.get("release_year"), 1998)

    def test_online_http_mode_routes_set_and_apply_through_gaia_api_with_actor(self):
        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        gaia_main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(gaia_main.app.dependency_overrides.clear)
        asgi = AsgiClient(gaia_main.app)

        def _fake_api_request(base_url, method, path, *, actor, params=None, body=None, timeout=10.0):
            resp = asgi.request(method, path, params=params, json=body, headers={"X-Gaia-Actor": actor})
            if resp.status_code >= 400:
                raise metadata_cli.MetadataEditError(f"GAIA API error (HTTP {resp.status_code}): {resp.text}")
            return resp.json() if resp.content else {}

        with patch.object(metadata_cli, "_api_request", side_effect=_fake_api_request):
            rev_before = catalog.get_library_rev(catalog.unwrap_raw_connection(self.db))
            code, stdout, stderr = self._run_cli(
                ["--url", "http://127.0.0.1:18001", "set", str(self.track1.id), "album=ViaHTTP", "release_year=2025"],
                env={"GAIA_ACTOR": "http-cli-agent"},
            )
            self.assertEqual(code, 0, stderr)
            res = json.loads(stdout)
            self.assertEqual(res["after"]["album"], "ViaHTTP")
            self.assertEqual(res["after"]["release_year"], 2025)

            self.db.expire_all()
            self.assertGreater(catalog.get_library_rev(catalog.unwrap_raw_connection(self.db)), rev_before)
            h_set = history_service.list_history(self.db, limit=1)[0]
            self.assertEqual(h_set["op"], "patch")
            self.assertEqual(h_set["actor"], "http-cli-agent")

            # Batch apply over HTTP uses /catalog/batch atomically
            batch_file = self.temp_path / "http_batch.json"
            batch_file.write_text(
                json.dumps([
                    {"item_id": self.track1.id, "comment": "Batch HTTP"},
                    {"item_id": self.track2.id, "album": "Batch Two"},
                ]),
                encoding="utf-8",
            )
            code_b, out_b, err_b = self._run_cli(
                ["--url", "http://127.0.0.1:18001", "apply", str(batch_file)],
                env={"GAIA_ACTOR": "http-batch-agent"},
            )
            self.assertEqual(code_b, 0, err_b)
            self.assertEqual(len(json.loads(out_b)), 2)

            self.db.expire_all()
            h_batch = history_service.list_history(self.db, limit=1)[0]
            self.assertEqual(h_batch["op"], "batch")
            self.assertEqual(h_batch["actor"], "http-batch-agent")
            self.assertTrue(h_batch["reversible"])

            history_service.undo_op(self.db, h_batch["id"], actor="test-undo")
            self.db.expire_all()
            self.assertEqual(crud.get_item(self.db, self.track2.id).audio_metadata.get("album"), "Second Album")


if __name__ == "__main__":
    unittest.main()
