"""Tests for GAIA's agent-first API: /health, /catalog/query, /catalog/tree, bulk ops,
physical folder rename, Virtual Trash Bin, Vault History/Undo, structure export, and /catalog/batch.
"""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import asyncio
import json
from pathlib import Path
import urllib.parse

from gaia import crud, database, main, models, reconciler, schemas, vaults
from tests.support import GaiaTestCase


class _AsgiResponse:
    def __init__(self, status_code: int, headers: dict[str, str], content: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class AsgiClient:
    """Minimal dependency-free ASGI test client (works without httpx)."""

    def __init__(self, app) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: object = None,
        headers: dict[str, str] | None = None,
    ) -> _AsgiResponse:
        import json as _json

        qs = ""
        if params:
            clean = [
                (k, "true" if v is True else ("false" if v is False else str(v)))
                for k, v in params.items()
                if v is not None and v != ""
            ]
            if clean:
                qs = urllib.parse.urlencode(clean)
        body_bytes = b""
        hdrs: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        if json is not None:
            body_bytes = _json.dumps(json).encode("utf-8")
            hdrs.append((b"content-type", b"application/json"))
            hdrs.append((b"content-length", str(len(body_bytes)).encode("ascii")))
        for k, v in (headers or {}).items():
            hdrs.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": qs.encode("ascii"),
            "headers": hdrs,
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8001),
        }
        status_holder = [500]
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []
        sent_body = False

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                status_holder[0] = int(message["status"])
                for k, v in message.get("headers", []):
                    resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return _AsgiResponse(status_holder[0], resp_headers, b"".join(chunks))

    def get(self, path: str, *, params=None, headers=None) -> _AsgiResponse:
        return self.request("GET", path, params=params, headers=headers)

    def post(self, path: str, *, params=None, json=None, headers=None) -> _AsgiResponse:
        return self.request("POST", path, params=params, json=json, headers=headers)

    def patch(self, path: str, *, params=None, json=None, headers=None) -> _AsgiResponse:
        return self.request("PATCH", path, params=params, json=json, headers=headers)

    def delete(self, path: str, *, params=None, headers=None) -> _AsgiResponse:
        return self.request("DELETE", path, params=params, headers=headers)


class TestGaiaAgentApi(GaiaTestCase):
    def setUp(self):
        super().setUp()

        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(main.app.dependency_overrides.clear)
        self.client = AsgiClient(main.app)

    def _seed_sample_tree(self):
        store = vaults.vault_store(self.vault)
        drums_dir = store / "Drums"
        kicks_dir = drums_dir / "Kicks"
        kick_a_path = self.write_audio(kicks_dir, "Punchy_Kick_128.wav")
        kick_b_path = self.write_audio(kicks_dir, "Sub_Kick_120.wav")
        snare_path = self.write_audio(drums_dir, "Crisp_Snare.wav")

        drums = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(drums_dir.resolve()),
                vault_id=self.vault.id,
                title="Drums",
                source_kind="managed",
                type="folder",
            ),
        )
        kicks = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(kicks_dir.resolve()),
                vault_id=self.vault.id,
                parent_id=drums.id,
                title="Kicks",
                source_kind="managed",
                type="folder",
            ),
        )
        kick_a = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(kick_a_path.resolve()),
                vault_id=self.vault.id,
                parent_id=kicks.id,
                type="sample",
                bpm=128,
                key="C",
                is_loop=False,
                size_bytes=kick_a_path.stat().st_size,
                file_hash="hash_kick_a",
            ),
        )
        kick_b = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(kick_b_path.resolve()),
                vault_id=self.vault.id,
                parent_id=kicks.id,
                type="sample",
                bpm=120,
                key="F",
                is_loop=False,
                size_bytes=kick_b_path.stat().st_size,
                file_hash="hash_dup",
            ),
        )
        snare = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(snare_path.resolve()),
                vault_id=self.vault.id,
                parent_id=drums.id,
                type="sample",
                bpm=124,
                key="D",
                is_loop=False,
                size_bytes=snare_path.stat().st_size,
                file_hash="hash_dup",
            ),
        )
        crud.set_item_tags(self.db, kick_a.id, ["Kick", "Punchy"])
        return store, drums, kicks, kick_a, kick_b, snare

    def test_health_tree_and_filtered_query(self):
        _store, drums, kicks, kick_a, kick_b, snare = self._seed_sample_tree()

        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["ok"])
        self.assertGreaterEqual(health.json()["vaults_count"], 1)

        tree_resp = self.client.get("/catalog/tree", params={"vault_id": self.vault.id, "depth": 3})
        self.assertEqual(tree_resp.status_code, 200)
        tree = tree_resp.json()
        self.assertEqual(tree["vaults"][0]["total_items"], 3)
        self.assertEqual(tree["vaults"][0]["folders"][0]["title"], "Drums")
        self.assertEqual(tree["vaults"][0]["folders"][0]["total_items"], 3)

        # Query untagged inside subtree
        untagged_resp = self.client.get(
            "/catalog/query",
            params={"subtree_of": drums.id, "untagged": True, "type": "sample"},
        )
        self.assertEqual(untagged_resp.status_code, 200)
        untagged_ids = {it["id"] for it in untagged_resp.json()["items"]}
        self.assertEqual(untagged_ids, {kick_b.id, snare.id})

        # Query BPM range + FTS
        bpm_resp = self.client.get("/catalog/query", params={"q": "Punchy", "bpm_min": 125, "bpm_max": 135})
        self.assertEqual(bpm_resp.status_code, 200)
        self.assertEqual([it["id"] for it in bpm_resp.json()["items"]], [kick_a.id])

        # Duplicates filter
        dup_resp = self.client.get("/catalog/query", params={"duplicates": True})
        self.assertEqual(dup_resp.status_code, 200)
        self.assertEqual({it["id"] for it in dup_resp.json()["items"]}, {kick_b.id, snare.id})

        # Root only filter
        root_resp = self.client.get("/catalog/query", params={"vault_id": self.vault.id, "root_only": True})
        self.assertEqual([it["id"] for it in root_resp.json()["items"]], [drums.id])

    def test_bulk_tags_bulk_patch_tag_merge_and_folder_rename(self):
        store, drums, kicks, kick_a, kick_b, snare = self._seed_sample_tree()

        # Bulk tags recursive on Kicks folder
        r1 = self.client.post(
            "/items/bulk-tags",
            json={"item_ids": [kicks.id], "add": ["LowEnd", "Club"], "recursive": True},
            headers={"X-Gaia-Actor": "agent-test"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(set(r1.json()["updated_ids"]), {kick_a.id, kick_b.id})

        # Tag list with counts + merge rename
        tags_resp = self.client.get("/tags/", params={"include_counts": True})
        self.assertEqual(tags_resp.status_code, 200)
        club_tag = next(t for t in tags_resp.json() if t["name"] == "Club")
        self.assertEqual(club_tag["item_count"], 2)

        merge_resp = self.client.patch(f"/tags/{club_tag['id']}", json={"name": "Punchy"})
        self.assertEqual(merge_resp.status_code, 200)
        self.assertEqual(merge_resp.json()["name"], "Punchy")

        # Bulk patch BPM on Kicks subtree
        p_resp = self.client.post(
            "/items/bulk-patch",
            json={"item_ids": [kicks.id], "fields": {"bpm": 130}, "recursive": True},
        )
        self.assertEqual(p_resp.status_code, 200)
        self.assertEqual(p_resp.json()["updated_count"], 2)

        # Managed folder physical rename updates disk directory AND descendant paths
        ren_resp = self.client.post(
            f"/items/folders/{kicks.id}/rename",
            json={"name": "SubKicks"},
            headers={"X-Gaia-Actor": "agent-test"},
        )
        self.assertEqual(ren_resp.status_code, 200)
        self.assertEqual(ren_resp.json()["title"], "SubKicks")
        self.assertTrue((store / "Drums" / "SubKicks" / "Punchy_Kick_128.wav").is_file())
        self.assertFalse((store / "Drums" / "Kicks").exists())

        self.db.expire_all()
        refreshed_kick = crud.get_item(self.db, kick_a.id)
        self.assertEqual(
            Path(refreshed_kick.absolute_path).resolve(),
            (store / "Drums" / "SubKicks" / "Punchy_Kick_128.wav").resolve(),
        )

        # External reference folder cannot be renamed on disk without title_only=True
        ext_dir = self.temp_path / "ext_pack"
        ext_dir.mkdir(parents=True, exist_ok=True)
        ext_folder = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(ext_dir.resolve()),
                vault_id=self.vault.id,
                title="ExtPack",
                source_kind="external",
                storage_mode="external_reference",
                type="folder",
            ),
        )
        fail_ren = self.client.post(f"/items/folders/{ext_folder.id}/rename", json={"name": "RenamedExt"})
        self.assertEqual(fail_ren.status_code, 400)
        self.assertTrue(ext_dir.is_dir())

        ok_title = self.client.post(
            f"/items/folders/{ext_folder.id}/rename",
            json={"name": "RenamedExt", "title_only": True},
        )
        self.assertEqual(ok_title.status_code, 200)
        self.assertEqual(ok_title.json()["title"], "RenamedExt")
        self.assertTrue(ext_dir.is_dir())

    def test_virtual_trash_restore_purge_and_reconciler_isolation(self):
        store, drums, kicks, kick_a, kick_b, _snare = self._seed_sample_tree()
        pl = crud.create_playlist(self.db, "LiveSet")
        crud.add_playlist_items(self.db, pl.id, [kick_a.id])

        # Also create an external reference file to verify disk is untouched when trashed
        ext_wav = self.write_audio(self.temp_path / "external_src", "Ext_Perc.wav")
        ext_item = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(ext_wav.resolve()),
                vault_id=self.vault.id,
                type="sample",
                storage_mode="external_reference",
                size_bytes=ext_wav.stat().st_size,
            ),
        )

        # Trash managed Kicks folder + external reference item
        tr_resp = self.client.post(
            "/trash/items",
            json={"item_ids": [kicks.id, ext_item.id]},
            headers={"X-Gaia-Actor": "agent-bot"},
        )
        self.assertEqual(tr_resp.status_code, 200)
        self.assertEqual(tr_resp.json()["trashed_count"], 2)
        self.assertFalse((store / "Drums" / "Kicks").exists())
        self.assertTrue(ext_wav.is_file(), "External reference file must NEVER be deleted or moved on disk")

        # Reconciler must ignore .gaia/trash/ and report in_sync=True
        self.db.expire_all()
        sync_status = reconciler.scan_vault_discrepancies(self.db, self.vault.id)
        self.assertTrue(sync_status["in_sync"], f"Unexpected drift: {sync_status}")

        # Restore Kicks folder from trash
        trash_list = self.client.get("/trash/").json()
        kicks_trash = next(e for e in trash_list if e["title"] == "Kicks")
        ext_trash = next(e for e in trash_list if e["storage_mode"] == "external_reference")

        res_resp = self.client.post(f"/trash/{kicks_trash['id']}/restore")
        self.assertEqual(res_resp.status_code, 200)
        self.assertEqual(res_resp.json()["restored_count"], 3)  # Kicks + 2 samples
        self.assertTrue((store / "Drums" / "Kicks" / "Punchy_Kick_128.wav").is_file())

        # Tags and playlist link survived restore
        pl_detail = self.client.get(f"/playlists/{pl.id}").json()
        self.assertEqual(pl_detail["item_count"], 1)
        self.assertIn("Kick", pl_detail["items"][0]["tags"])

        # Purge remaining external trash entry
        del_resp = self.client.delete(f"/trash/{ext_trash['id']}")
        self.assertEqual(del_resp.status_code, 200)
        self.assertTrue(ext_wav.is_file())
        self.assertEqual(self.client.get("/trash/").json(), [])

    def test_batch_dry_run_execute_history_undo_and_structure(self):
        store, drums, kicks, kick_a, kick_b, snare = self._seed_sample_tree()

        routine = [
            {"op": "mkdir", "name": "Sorted/Heavy", "vault_id": self.vault.id, "parents": True, "ref": "$heavy"},
            {"op": "move", "item_ids": [snare.id], "target_folder_id": "$heavy"},
            {"op": "tag_add", "item_ids": [snare.id], "tags": ["Heavy", "Snare"]},
            {"op": "trash", "item_ids": [kick_b.id]},
        ]

        # Dry-run creates nothing
        dry = self.client.post("/catalog/batch", json={"operations": routine, "dry_run": True})
        self.assertEqual(dry.status_code, 200)
        self.assertTrue(dry.json()["dry_run"])
        self.assertFalse((store / "Sorted").exists())
        self.assertTrue((store / "Drums" / "Kicks" / "Sub_Kick_120.wav").is_file())

        # Real execution
        run = self.client.post(
            "/catalog/batch",
            json={"operations": routine, "dry_run": False},
            headers={"X-Gaia-Actor": "agent-routine"},
        )
        self.assertEqual(run.status_code, 200)
        body = run.json()
        self.assertTrue(body["ok"])
        history_op_id = body["history_op_id"]
        self.assertTrue((store / "Sorted" / "Heavy" / "Crisp_Snare.wav").is_file())
        self.assertFalse((store / "Drums" / "Kicks" / "Sub_Kick_120.wav").exists())

        # History JSONL sidecar recorded inside .gaia/history.jsonl
        jsonl_path = store / ".gaia" / "history.jsonl"
        self.assertTrue(jsonl_path.is_file())
        lines = [json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(l["op"] == "batch" and l["actor"] == "agent-routine" for l in lines))

        # Structure export works
        struct = self.client.get(f"/vaults/{self.vault.id}/structure")
        self.assertEqual(struct.status_code, 200)
        self.assertEqual(struct.json()["schema"], "gaia-vault-structure-v1")

        # Undo reverses the entire batch!
        undo_resp = self.client.post(f"/history/{history_op_id}/undo", headers={"X-Gaia-Actor": "ui"})
        self.assertEqual(undo_resp.status_code, 200)
        self.assertTrue((store / "Drums" / "Crisp_Snare.wav").is_file())
        self.assertTrue((store / "Drums" / "Kicks" / "Sub_Kick_120.wav").is_file())
        self.assertFalse((store / "Sorted").exists())
        self.assertEqual(self.client.get("/trash/").json(), [])

    def test_dissolve_empty_folder_with_legacy_import_log_fk_and_dependents(self):
        """Reproduce the legacy gaia.db schema (vault_import_logs.item_id without ON DELETE)
        and verify dissolve_folder + reconciler purge cleanly clear dependent rows."""
        from sqlalchemy import text

        # Replace vault_import_logs with the legacy DDL (no ON DELETE SET NULL on item_id)
        with self.engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text("DROP TABLE vault_import_logs"))
            conn.execute(
                text(
                    """
                    CREATE TABLE vault_import_logs (
                        id INTEGER NOT NULL PRIMARY KEY,
                        vault_id INTEGER NOT NULL,
                        source_path VARCHAR NOT NULL,
                        item_id INTEGER,
                        status VARCHAR NOT NULL,
                        action VARCHAR NOT NULL,
                        detail VARCHAR,
                        created_at DATETIME,
                        FOREIGN KEY(vault_id) REFERENCES vaults (id),
                        FOREIGN KEY(item_id) REFERENCES items (id)
                    )
                    """
                )
            )
            conn.execute(text("PRAGMA foreign_keys=ON"))

        # Creating a folder writes a vault_import_logs row referencing folder.id
        mk = self.client.post(
            "/items/folders/create",
            json={"name": "EmptyArchive", "vault_id": self.vault.id},
        )
        self.assertEqual(mk.status_code, 200)
        folder_id = mk.json()["id"]
        folder_disk = Path(mk.json()["absolute_path"])
        self.assertTrue(folder_disk.is_dir())

        # Also attach a tag and a playlist entry to verify all dependent rows clear cleanly
        tag_resp = self.client.post(
            "/items/bulk-tags",
            json={"item_ids": [folder_id], "add": ["TempFolder"]},
        )
        self.assertEqual(tag_resp.status_code, 200)
        pl = crud.create_playlist(self.db, "FolderPL")
        crud.add_playlist_items(self.db, pl.id, [folder_id])

        # Verify the import log row points at folder_id before dissolve
        log_count = (
            self.db.query(models.VaultImportLog)
            .filter(models.VaultImportLog.item_id == folder_id)
            .count()
        )
        self.assertGreaterEqual(log_count, 1)

        # Dissolve must succeed (200, not 500 IntegrityError)
        dis = self.client.post(f"/items/folders/{folder_id}/dissolve")
        self.assertEqual(dis.status_code, 200, dis.text)
        self.assertEqual(dis.json()["dissolved_folder_id"], folder_id)
        self.assertEqual(dis.json()["moved_count"], 0)
        self.assertFalse(folder_disk.exists())

        self.db.expire_all()
        self.assertIsNone(crud.get_item(self.db, folder_id))
        self.assertEqual(
            self.db.query(models.VaultImportLog)
            .filter(models.VaultImportLog.item_id == folder_id)
            .count(),
            0,
        )

        # Also verify reconciler purge_missing clears legacy vault_import_logs cleanly
        ext_dir = self.temp_path / "ext_missing"
        ext_file = self.write_audio(ext_dir, "Gone.wav")
        ext_item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext_file.resolve()),
                vault_id=self.vault.id,
                storage_mode="external_reference",
                availability="missing",
            ),
        )
        vaults.log_import(self.db, self.vault.id, str(ext_file.resolve()), "imported", "ref", ext_item.id)
        self.db.commit()
        ext_file.unlink()

        rec_res = reconciler.reconcile_vault(
            self.db,
            self.vault.id,
            schemas.VaultReconcileRequest(purge_missing=[ext_item.id]),
        )
        self.assertEqual(rec_res.purged_count, 1)
        self.assertIsNone(crud.get_item(self.db, ext_item.id))

    def test_virtual_folder_aliases_visibility_undo_trash_and_409_conflict(self):
        """External files can be curated into virtual folders as visible, undoable,
        non-blocking aliases; vault-root re-referencing returns 409 instead of 500."""
        ext_root = self.temp_path / "Studio" / "SongA"
        export_wav = self.write_audio(ext_root, "SongA_Export.wav")

        # Register external project folder + external file (never touched on disk)
        proj_folder = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(ext_root.resolve()),
                vault_id=self.vault.id,
                title="SongA",
                source_kind="external",
                type="folder",
                storage_mode="external_reference",
            ),
        )
        export_item = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(export_wav.resolve()),
                vault_id=self.vault.id,
                parent_id=proj_folder.id,
                type="track",
                size_bytes=export_wav.stat().st_size,
                storage_mode="external_reference",
            ),
        )
        crud.set_item_tags(self.db, export_item.id, ["export"])

        # Create curated Demos/2025 folder hierarchy
        demos = self.client.post(
            "/items/folders/create",
            json={"name": "Demos", "vault_id": self.vault.id},
        ).json()
        demos_2025 = self.client.post(
            "/items/folders/create",
            json={"name": "2025", "vault_id": self.vault.id, "parent_id": demos["id"]},
        ).json()

        # 1) Referencing an already-in-vault item to vault root returns 409 (not 500)
        dup_root = self.client.post(
            f"/vaults/{self.vault.id}/place-items",
            json={"item_ids": [export_item.id], "mode": "reference"},
        )
        self.assertEqual(dup_root.status_code, 409, dup_root.text)
        self.assertIn("already in vault", dup_root.json()["detail"].lower())

        # 2) Reference export_item into Demos/2025
        ref_resp = self.client.post(
            f"/items/{demos_2025['id']}/place-items",
            json={"item_ids": [export_item.id], "mode": "reference"},
            headers={"X-Gaia-Actor": "curator"},
        )
        self.assertEqual(ref_resp.status_code, 200, ref_resp.text)
        ref_body = ref_resp.json()
        self.assertEqual(len(ref_body["created_reference_ids"]), 1)
        self.assertTrue(export_wav.is_file())
        self.db.expire_all()
        self.assertEqual(crud.get_item(self.db, export_item.id).parent_id, proj_folder.id)

        # Idempotent re-reference creates no duplicate alias
        ref_again = self.client.post(
            f"/items/{demos_2025['id']}/place-items",
            json={"item_ids": [export_item.id], "mode": "reference"},
        )
        self.assertEqual(ref_again.status_code, 200)
        self.assertEqual(ref_again.json()["created_reference_ids"], [])
        self.assertEqual(ref_again.json()["skipped_item_ids"], [export_item.id])

        # 3) Visible in tree (folder counts include alias, vault total does NOT double-count)
        tree = self.client.get("/catalog/tree", params={"vault_id": self.vault.id, "depth": 3}).json()
        v_node = tree["vaults"][0]
        self.assertEqual(v_node["total_items"], 1)  # unique item count in vault
        demos_node = next(f for f in v_node["folders"] if f["id"] == demos["id"])
        self.assertEqual(demos_node["total_items"], 1)
        self.assertEqual(demos_node["total_aliases"], 1)
        y2025_node = demos_node["children"][0]
        self.assertEqual(y2025_node["direct_items"], 1)
        self.assertEqual(y2025_node["direct_aliases"], 1)

        # 4) Visible in ls (/catalog/query?parent_id=...) and search --under (?subtree_of=...)
        ls_res = self.client.get(
            "/catalog/query",
            params={"vault_id": self.vault.id, "parent_id": demos_2025["id"]},
        ).json()
        self.assertEqual(ls_res["total"], 1)
        self.assertEqual(ls_res["items"][0]["id"], export_item.id)
        self.assertTrue(ls_res["items"][0]["is_alias"])
        self.assertEqual(ls_res["items"][0]["alias_folder_id"], demos_2025["id"])

        search_res = self.client.get(
            "/catalog/query",
            params={"vault_id": self.vault.id, "subtree_of": demos["id"], "tag": "export"},
        ).json()
        self.assertEqual(search_res["total"], 1)
        self.assertEqual(search_res["items"][0]["id"], export_item.id)
        self.assertTrue(search_res["items"][0]["is_alias"])

        # 5) Visible in locate/inspect and GET /items/{folder_id}/references
        loc = self.client.get(f"/items/{export_item.id}/locate").json()
        self.assertEqual(len(loc["alias_folders"]), 1)
        self.assertEqual(loc["alias_folders"][0]["folder_id"], demos_2025["id"])
        refs_list = self.client.get(f"/items/{demos_2025['id']}/references").json()
        self.assertEqual(len(refs_list), 1)
        self.assertEqual(refs_list[0]["item_id"], export_item.id)

        # 6) History shows reference as reversible and undo removes the alias without touching original
        hist = self.client.get("/history/", params={"op": "reference"}).json()
        ref_op = next(h for h in hist if h["actor"] == "curator")
        self.assertTrue(ref_op["reversible"])
        undo_res = self.client.post(f"/history/{ref_op['id']}/undo")
        self.assertEqual(undo_res.status_code, 200, undo_res.text)
        ls_after_undo = self.client.get(
            "/catalog/query",
            params={"vault_id": self.vault.id, "parent_id": demos_2025["id"]},
        ).json()
        self.assertEqual(ls_after_undo["total"], 0)
        self.assertIsNotNone(crud.get_item(self.db, export_item.id))
        self.assertTrue(export_wav.is_file())

        # 7) Re-alias, test unreference + undo of unreference
        self.client.post(
            f"/items/{demos_2025['id']}/place-items",
            json={"item_ids": [export_item.id], "mode": "reference"},
        )
        unref = self.client.post(
            f"/items/{demos_2025['id']}/unreference",
            json={"item_ids": [export_item.id]},
        )
        self.assertEqual(unref.status_code, 200)
        self.assertEqual(unref.json()["removed_count"], 1)
        self.assertEqual(
            self.client.get("/catalog/query", params={"parent_id": demos_2025["id"]}).json()["total"],
            0,
        )
        unref_hist = self.client.get("/history/", params={"op": "unreference"}).json()[0]
        self.assertTrue(unref_hist["reversible"])
        self.assertEqual(self.client.post(f"/history/{unref_hist['id']}/undo").status_code, 200)
        self.assertEqual(
            self.client.get("/catalog/query", params={"parent_id": demos_2025["id"]}).json()["total"],
            1,
        )

        # 8) Dissolving Demos/2025 promotes its alias up to Demos!
        dis = self.client.post(f"/items/folders/{demos_2025['id']}/dissolve")
        self.assertEqual(dis.status_code, 200, dis.text)
        ls_demos = self.client.get("/catalog/query", params={"parent_id": demos["id"]}).json()
        self.assertEqual(ls_demos["total"], 1)
        self.assertEqual(ls_demos["items"][0]["id"], export_item.id)
        self.assertTrue(ls_demos["items"][0]["is_alias"])

        # 9) Trashing the ORIGINAL item is NOT blocked by folder aliases, and restoring brings the alias back!
        tr = self.client.post("/trash/items", json={"item_ids": [export_item.id]})
        self.assertEqual(tr.status_code, 200, tr.text)
        self.assertTrue(export_wav.is_file())  # external file untouched on disk
        self.assertEqual(
            self.client.get("/catalog/query", params={"parent_id": demos["id"]}).json()["total"],
            0,
        )
        trash_id = tr.json()["entries"][0]["id"]
        rest = self.client.post(f"/trash/{trash_id}/restore")
        self.assertEqual(rest.status_code, 200, rest.text)
        restored_id = rest.json()["restored_item_id"]
        ls_demos_restored = self.client.get("/catalog/query", params={"parent_id": demos["id"]}).json()
        self.assertEqual(ls_demos_restored["total"], 1)
        self.assertEqual(ls_demos_restored["items"][0]["id"], restored_id)
        self.assertTrue(ls_demos_restored["items"][0]["is_alias"])

    def test_migrate_folder_aliases_keeps_unique_index_and_upgrades_hidden_links(self):
        """Migration keeps the UNIQUE ix_items_absolute_path index and upgrades
        legacy hidden non-project folder ItemReference rows to visible aliases."""
        from sqlalchemy import text

        ext_file = self.write_audio(self.temp_path / "LegacyStudio", "Bounce.wav")
        item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext_file.resolve()),
                vault_id=self.vault.id,
                storage_mode="external_reference",
            ),
        )
        demos = self.client.post(
            "/items/folders/create",
            json={"name": "LegacyDemos", "vault_id": self.vault.id},
        ).json()

        # Simulate legacy DB state: UNIQUE ix_items_absolute_path + hidden 'use' link on standard folder
        with self.engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_items_absolute_path"))
            conn.execute(text("CREATE UNIQUE INDEX ix_items_absolute_path ON items (absolute_path)"))
            conn.execute(
                text(
                    """
                    INSERT INTO item_references
                        (context_id, from_item_id, to_item_id, relation_kind, is_master, metadata_json, created_at, updated_at)
                    VALUES (:fid, :fid, :iid, 'use', 0, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """
                ),
                {"fid": demos["id"], "iid": item.id},
            )

        database.migrate_folder_aliases(self.engine)
        database.migrate_unified_links(self.engine)

        # The UNIQUE index on items.absolute_path must survive the alias migration
        with self.engine.connect() as conn:
            idx_list = conn.execute(text("PRAGMA index_list('items')")).fetchall()
            abs_idx = [r for r in idx_list if r[1] == "ix_items_absolute_path"]
            self.assertEqual(len(abs_idx), 1)
            self.assertEqual(int(abs_idx[0][2]), 1)

        # Verify hidden folder link was upgraded to canonical visible 'link' and is visible in ls
        self.db.expire_all()
        ref = (
            self.db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == demos["id"],
                models.ItemReference.to_item_id == item.id,
            )
            .one()
        )
        self.assertEqual(ref.relation_kind, "link")
        self.assertTrue(ref.visible_in_folder)
        ls_res = self.client.get("/catalog/query", params={"parent_id": demos["id"]}).json()
        self.assertEqual(ls_res["total"], 1)
        self.assertEqual(ls_res["items"][0]["id"], item.id)

    def test_batch_reference_and_unreference_are_reversible_and_nonreversible_batch_flags_false(self):
        ext_file = self.write_audio(self.temp_path / "BatchStudio", "DemoBounce.wav")
        item = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(ext_file.resolve()),
                vault_id=self.vault.id,
                type="track",
                storage_mode="external_reference",
            ),
        )
        # Batch with mkdir + reference -> dry-run, execute, verify visible, then undo!
        ops = [
            {"op": "mkdir", "name": "CuratedDemos", "vault_id": self.vault.id, "ref": "$demos"},
            {"op": "reference", "item_ids": [item.id], "target_folder_id": "$demos"},
        ]
        dry = self.client.post("/catalog/batch", json={"operations": ops, "dry_run": True})
        self.assertEqual(dry.status_code, 200)
        run = self.client.post("/catalog/batch", json={"operations": ops, "dry_run": False})
        self.assertEqual(run.status_code, 200, run.text)
        demos_id = run.json()["refs"]["$demos"]
        hist_id = run.json()["history_op_id"]

        self.assertEqual(
            self.client.get("/catalog/query", params={"parent_id": demos_id}).json()["total"],
            1,
        )
        hist = self.client.get("/history/").json()
        batch_row = next(h for h in hist if h["id"] == hist_id)
        self.assertTrue(batch_row["reversible"])

        # Undo removes both the alias and the newly created folder
        undo = self.client.post(f"/history/{hist_id}/undo")
        self.assertEqual(undo.status_code, 200, undo.text)
        self.db.expire_all()
        self.assertIsNone(crud.get_item(self.db, demos_id))
        self.assertIsNotNone(crud.get_item(self.db, item.id))

        # A batch containing ONLY a non-reversible op (dissolve) accurately reports reversible=False
        tmp_folder = self.client.post(
            "/items/folders/create",
            json={"name": "OneOff", "vault_id": self.vault.id},
        ).json()
        dis_batch = self.client.post(
            "/catalog/batch",
            json={"operations": [{"op": "dissolve", "folder_id": tmp_folder["id"]}], "dry_run": False},
        )
        self.assertEqual(dis_batch.status_code, 200, dis_batch.text)
        dis_hist_id = dis_batch.json()["history_op_id"]
        hist2 = self.client.get("/history/").json()
        dis_row = next(h for h in hist2 if h["id"] == dis_hist_id)
        self.assertFalse(dis_row["reversible"])
