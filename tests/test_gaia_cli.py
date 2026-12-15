"""End-to-end tests for the lean pure-stdlib `gaia` CLI."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from gaia import crud, database, main, schemas, vaults
from gaia.cli import main as gaia_cli_main
from gaia.cli.client import GaiaCliError, GaiaClient
from tests.support import GaiaTestCase
from tests.test_gaia_agent_api import AsgiClient


class TestGaiaCli(GaiaTestCase):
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
        self.test_client = AsgiClient(main.app)

        # Route GaiaClient.request directly to FastAPI TestClient so CLI formatting,
        # selector resolution, actor headers, and error codes are tested without sockets.
        test_client = self.test_client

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
                code = 2 if resp.status_code in (400, 422) else (3 if resp.status_code == 404 else (4 if resp.status_code == 409 else 1))
                raise GaiaCliError(str(detail), code)
            if not resp.content:
                return {}
            return resp.json()

        patcher = patch.object(GaiaClient, "request", _patched_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_cli(self, argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if stdin_text is not None:
                with patch.object(sys, "stdin", io.StringIO(stdin_text)):
                    code = gaia_cli_main(argv)
            else:
                code = gaia_cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cli_workflow_tree_search_batch_trash_and_undo(self):
        store = vaults.vault_store(self.vault)
        inbox = store / "Inbox"
        w1 = self.write_audio(inbox, "Kick_01.wav")
        w2 = self.write_audio(inbox, "Hat_02.wav")

        inbox_folder = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(inbox.resolve()),
                vault_id=self.vault.id,
                title="Inbox",
                source_kind="managed",
                type="folder",
            ),
        )
        s1 = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(w1.resolve()),
                vault_id=self.vault.id,
                parent_id=inbox_folder.id,
                type="sample",
                bpm=128,
                size_bytes=w1.stat().st_size,
            ),
        )
        s2 = crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(w2.resolve()),
                vault_id=self.vault.id,
                parent_id=inbox_folder.id,
                type="sample",
                bpm=128,
                size_bytes=w2.stat().st_size,
            ),
        )

        # status & tree
        code, out, _ = self._run_cli(["status", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])

        code, out, _ = self._run_cli(["tree", "--depth", "2"])
        self.assertEqual(code, 0)
        self.assertIn("Inbox/", out)

        # path selector + ids piping -> tag add
        code, ids_out, _ = self._run_cli(["search", "Kick", "--vault", self.vault.storage_key, "--ids"])
        self.assertEqual(code, 0)
        self.assertEqual(ids_out.strip(), str(s1.id))

        code, _, _ = self._run_cli(["--actor", "cli-bot", "tag", "add", "-", "Kick", "Bass", "--json"], stdin_text=ids_out)
        self.assertEqual(code, 0)

        # mkdir -p with vault prefix & mv by path
        code, _, _ = self._run_cli(["mkdir", "-p", f"{self.vault.storage_key}:/Drums/Kicks"])
        self.assertEqual(code, 0)

        code, _, _ = self._run_cli(["mv", f"{self.vault.storage_key}:/Inbox/Kick_01.wav", f"{self.vault.storage_key}:/Drums/Kicks"])
        self.assertEqual(code, 0)
        self.assertTrue((store / "Drums" / "Kicks" / "Kick_01.wav").is_file())

        # rm -> Virtual Trash -> trash restore
        code, _, _ = self._run_cli(["rm", str(s2.id)])
        self.assertEqual(code, 0)
        self.assertFalse(w2.exists())

        code, out, _ = self._run_cli(["trash", "list", "--json"])
        self.assertEqual(code, 0)
        trash_rows = json.loads(out)["data"]
        self.assertEqual(len(trash_rows), 1)

        code, out, _ = self._run_cli(["trash", "restore", str(trash_rows[0]["id"]), "--json"])
        self.assertEqual(code, 0)
        restored_s2_id = json.loads(out)["data"]["restored_item_id"]
        self.assertTrue(w2.is_file())

        # history + undo latest reversible op (restore doesn't undo, so pick move or test undo)
        code, out, _ = self._run_cli(["history", "--json"])
        self.assertEqual(code, 0)
        hist = json.loads(out)["data"]
        move_op = next(h for h in hist if h["op"] == "move")
        code, _, _ = self._run_cli(["undo", str(move_op["id"])])
        self.assertEqual(code, 0)
        self.assertTrue((store / "Inbox" / "Kick_01.wav").is_file())

        # batch --dry-run via stdin
        plan = json.dumps([
            {"op": "mkdir", "name": "Perc", "vault_id": self.vault.id, "ref": "$perc"},
            {"op": "move", "item_ids": [restored_s2_id], "target_folder_id": "$perc"},
        ])
        code, out, _ = self._run_cli(["batch", "-", "--dry-run", "--json"], stdin_text=plan)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["data"]["dry_run"])
        self.assertFalse((store / "Perc").exists())

    def test_cli_reference_alias_unref_dissolve_and_conflict(self):
        ext_dir = self.temp_path / "Studio" / "Track1"
        wav = self.write_audio(ext_dir, "Track1_Demo.wav")
        src_folder = crud.create_item(
            self.db,
            schemas.FolderItemCreate(
                absolute_path=str(ext_dir.resolve()),
                vault_id=self.vault.id,
                title="Track1",
                source_kind="external",
                type="folder",
                storage_mode="external_reference",
            ),
        )
        track = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(wav.resolve()),
                vault_id=self.vault.id,
                parent_id=src_folder.id,
                type="track",
                size_bytes=wav.stat().st_size,
                storage_mode="external_reference",
            ),
        )

        # Create Demos folder and an empty Scratch folder
        code, _, err = self._run_cli(["mkdir", f"{self.vault.storage_key}:/Demos"])
        self.assertEqual(code, 0, err)
        code, _, err = self._run_cli(["mkdir", f"{self.vault.storage_key}:/Scratch"])
        self.assertEqual(code, 0, err)

        # dissolve empty folder succeeds
        code, out, err = self._run_cli(["dissolve", f"{self.vault.storage_key}:/Scratch"])
        self.assertEqual(code, 0, err)
        self.assertIn("Dissolved folder", out)

        # mv --reference to vault root returns conflict exit code 4 (not 1/500)
        code, _, err = self._run_cli(["mv", "--reference", str(track.id), f"{self.vault.storage_key}:/"])
        self.assertEqual(code, 4)
        self.assertIn("already in vault", err.lower())

        # mv --reference into Demos creates visible alias
        code, out, err = self._run_cli(["mv", "--reference", str(track.id), f"{self.vault.storage_key}:/Demos"])
        self.assertEqual(code, 0, err)
        self.assertIn("aliased 1 item", out)

        # tree shows Demos with 1 item and 1 refs
        code, out, _ = self._run_cli(["tree", "--depth", "2"])
        self.assertEqual(code, 0)
        self.assertIn("Demos/", out)
        self.assertIn("1 refs", out)

        # ls shows [alias] and --ids returns pure item ID
        code, out, _ = self._run_cli(["ls", f"{self.vault.storage_key}:/Demos"])
        self.assertEqual(code, 0)
        self.assertIn("[alias]", out)
        self.assertIn("Track1_Demo.wav", out)

        code, out, _ = self._run_cli(["ls", f"{self.vault.storage_key}:/Demos", "--ids"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), str(track.id))

        # search --under finds the aliased item
        code, out, _ = self._run_cli(["search", "--under", f"{self.vault.storage_key}:/Demos", "--ids"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), str(track.id))

        # inspect lists Alias in: Demos
        code, out, _ = self._run_cli(["inspect", str(track.id)])
        self.assertEqual(code, 0)
        self.assertIn("Alias in:", out)
        self.assertIn("Demos", out)

        # unref removes the alias without touching original, and undo restores it
        code, out, err = self._run_cli(["unref", str(track.id), f"{self.vault.storage_key}:/Demos"])
        self.assertEqual(code, 0, err)
        self.assertIn("removed 1 alias", out)
        code, out, _ = self._run_cli(["ls", f"{self.vault.storage_key}:/Demos"])
        self.assertIn("(no items)", out)

        code, _, err = self._run_cli(["undo"])
        self.assertEqual(code, 0, err)
        code, out, _ = self._run_cli(["ls", f"{self.vault.storage_key}:/Demos", "--ids"])
        self.assertEqual(out.strip(), str(track.id))
        self.assertTrue(wav.is_file())

    def test_cli_cold_start_stays_fast_and_stdlib_only(self):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "gaia.cli", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        elapsed = time.perf_counter() - t0
        self.assertEqual(proc.returncode, 0)
        self.assertIn("usage: gaia", proc.stdout)
        self.assertLess(elapsed, 1.0, f"gaia CLI --help took too long: {elapsed:.2f}s")
