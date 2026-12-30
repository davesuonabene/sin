"""Multi-view architecture contract tests (HTTP API + `gaia` CLI + `sin` CLI).

Encodes the core invariants so future edits cannot drift:
1. Single backend contract (no direct SQLite bypasses in `gaia/cli/`; CLI mutations go
   through HTTP endpoints, bump `library_rev`, and record `VaultHistory` with `GAIA_ACTOR`).
2. Unified structured HTTP error envelope `{ok, error, message, hint, detail}` on both
   SIN (:8000) and GAIA (:8001), preserving `detail` for the classical web UI.
3. Unified structured CLI error contract: every registered subcommand supports `--json`,
   writes canonical JSON errors to stderr on failure with empty stdout and non-zero exit,
   and never leaks raw Python tracebacks.
4. Agent ergonomics: `--dry-run` performs zero DB/disk mutations, `--fields` / `--ids-only`
   bound output size, and `--if-not-exists` / `mkdir -p` support idempotent retries.
5. One-call bootstrap (`status --json`) and dynamic self-describing `schema --json`.
"""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf
from typer.testing import CliRunner

import api as sin_api
import cli as sin_cli
from core.api_errors import infer_error_code_and_hint
from gaia import catalog, crud, database, main as gaia_main, models, schemas, vaults
from gaia.cli import main as gaia_cli_main
from gaia.cli.client import (
    EXIT_CONFLICT,
    EXIT_NOT_FOUND,
    EXIT_SERVER_OFFLINE,
    EXIT_VALIDATION,
    GaiaCliError,
    GaiaClient,
)
from tests.support import GaiaTestCase
from tests.test_gaia_agent_api import AsgiClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_asgi_request_shim(test_client: AsgiClient):
    """Route GaiaClient.request through in-process ASGI while preserving backend error envelopes."""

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
            payload = None
            try:
                payload = resp.json() if resp.content else None
            except Exception:
                payload = None
            err_code = None
            hint = None
            if isinstance(payload, dict):
                detail = payload.get("message") or payload.get("detail") or resp.text or f"HTTP {resp.status_code}"
                err_code = payload.get("error") or payload.get("code")
                hint = payload.get("hint")
            else:
                detail = resp.text or f"HTTP {resp.status_code}"
            msg = str(detail)
            resolved_code, resolved_hint = infer_error_code_and_hint(
                resp.status_code,
                msg,
                explicit_code=str(err_code) if err_code else None,
                explicit_hint=str(hint) if hint else None,
                service="gaia",
            )
            if resp.status_code in (400, 422):
                exit_code = EXIT_VALIDATION
            elif resp.status_code == 404:
                exit_code = EXIT_NOT_FOUND
            elif resp.status_code in (403, 409):
                exit_code = EXIT_CONFLICT
            else:
                exit_code = 1
            raise GaiaCliError(msg, exit_code, error_code=resolved_code, hint=resolved_hint)
        if not resp.content:
            return {}
        return resp.json()

    return _patched_request


def _walk_leaf_commands(commands_map: dict, prefix: str = "") -> list[tuple[str, dict]]:
    leaves: list[tuple[str, dict]] = []
    for name, spec in sorted((commands_map or {}).items()):
        full_name = f"{prefix}.{name}" if prefix else name
        subs = spec.get("subcommands") or {}
        if subs:
            leaves.extend(_walk_leaf_commands(subs, full_name))
        else:
            leaves.append((full_name, spec))
    return leaves


def _all_flags_for_spec(spec: dict, global_options: list[dict] | None = None) -> set[str]:
    flags: set[str] = set()
    for opt in list(global_options or []) + list(spec.get("options") or []):
        for fl in opt.get("flags") or []:
            flags.add(fl)
    return flags


class TestUnifiedHttpErrorContract(GaiaTestCase):
    """Verify both SIN (:8000) and GAIA (:8001) emit canonical error envelopes preserving `detail`."""

    def setUp(self):
        super().setUp()
        catalog.catalog_runtime.ensure_schema(catalog.unwrap_raw_connection(self.db))

        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        gaia_main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(gaia_main.app.dependency_overrides.clear)
        self.gaia_http = AsgiClient(gaia_main.app)
        self.sin_http = AsgiClient(sin_api.app)

    def _assert_error_shape(self, body: dict, *, expected_code: str | None = None):
        self.assertIs(body.get("ok"), False, f"Expected ok=False in {body}")
        self.assertTrue(isinstance(body.get("error"), str) and body["error"], f"Missing error code in {body}")
        self.assertTrue(isinstance(body.get("message"), str) and body["message"], f"Missing message in {body}")
        self.assertTrue(isinstance(body.get("hint"), str) and body["hint"], f"Missing actionable hint in {body}")
        self.assertIn("detail", body, f"Must preserve FastAPI `detail` for web UI compatibility: {body}")
        if expected_code is not None:
            self.assertEqual(body["error"], expected_code, f"Unexpected error code in {body}")

    def test_gaia_http_error_shapes_across_status_codes(self):
        # 404 Not Found
        r404 = self.gaia_http.get("/items/9999999")
        self.assertEqual(r404.status_code, 404)
        self._assert_error_shape(r404.json(), expected_code="not_found")

        # 422 RequestValidationError (preserves list detail for FastAPI clients)
        r422 = self.gaia_http.post("/vaults/", json={})
        self.assertEqual(r422.status_code, 422)
        b422 = r422.json()
        self._assert_error_shape(b422, expected_code="validation_error")
        self.assertIsInstance(b422["detail"], list)

        # Duplicate tag without if_not_exists -> 400 with already_exists + --if-not-exists hint
        r1 = self.gaia_http.post("/tags/", json={"name": "ContractDupTag"})
        self.assertEqual(r1.status_code, 200)
        r_dup_tag = self.gaia_http.post("/tags/", json={"name": "ContractDupTag"})
        self.assertEqual(r_dup_tag.status_code, 400)
        b_dup_tag = r_dup_tag.json()
        self._assert_error_shape(b_dup_tag, expected_code="already_exists")
        self.assertIn("if-not-exists", b_dup_tag["hint"].lower())

        # Idempotent retry via ?if_not_exists=true returns existing tag with HTTP 200
        r_idem = self.gaia_http.post("/tags/", params={"if_not_exists": "true"}, json={"name": "ContractDupTag"})
        self.assertEqual(r_idem.status_code, 200)
        self.assertEqual(r_idem.json()["id"], r1.json()["id"])

        # Duplicate playlist without if_not_exists -> 400 with already_exists + --if-not-exists hint
        p1 = self.gaia_http.post("/playlists/", json={"name": "ContractDupPlaylist"})
        self.assertIn(p1.status_code, (200, 201))
        p_dup = self.gaia_http.post("/playlists/", json={"name": "ContractDupPlaylist"})
        self.assertEqual(p_dup.status_code, 400)
        b_dup_pl = p_dup.json()
        self._assert_error_shape(b_dup_pl, expected_code="already_exists")
        self.assertIn("if-not-exists", b_dup_pl["hint"].lower())

        p_idem = self.gaia_http.post(
            "/playlists/", params={"if_not_exists": "true"}, json={"name": "ContractDupPlaylist"}
        )
        self.assertIn(p_idem.status_code, (200, 201))
        self.assertEqual(p_idem.json()["id"], p1.json()["id"])

        # 409 Conflict via custom VaultOfflineError exception handler
        offline_vault = models.Vault(
            name="Offline Portable",
            storage_key="offline-portable",
            custom_path=str(vaults.vault_store(self.vault).parent / "unmounted_drive_xyz"),
            custom_layout="vault",
            is_portable=True,
        )
        self.db.add(offline_vault)
        self.db.commit()
        self.db.refresh(offline_vault)
        v409 = self.gaia_http.post(
            "/items/folders/create",
            json={"name": "CannotWrite", "vault_id": offline_vault.id},
        )
        self.assertEqual(v409.status_code, 409)
        self._assert_error_shape(v409.json(), expected_code="vault_offline")
        self.assertEqual(v409.json().get("code"), "vault_offline")

    def test_sin_http_error_shapes_across_status_codes(self):
        # 400 invalid workspace name
        r400 = self.sin_http.get("/api/workspaces/__contract_missing_ws__")
        self.assertEqual(r400.status_code, 400)
        self._assert_error_shape(r400.json(), expected_code="validation_error")

        # 404 workspace not found
        r404 = self.sin_http.get("/api/workspaces/contractmissingws")
        self.assertEqual(r404.status_code, 404)
        self._assert_error_shape(r404.json(), expected_code="not_found")

        # 403 path traversal outside allowed roots
        r403 = self.sin_http.get("/api/renders/file", params={"path": "/etc/passwd"})
        self.assertEqual(r403.status_code, 403)
        self._assert_error_shape(r403.json(), expected_code="path_outside_root")

        # 422 RequestValidationError
        r422 = self.sin_http.post("/api/render", json={"bpm": "not-a-number"})
        self.assertEqual(r422.status_code, 422)
        b422 = r422.json()
        self._assert_error_shape(b422, expected_code="validation_error")
        self.assertIsInstance(b422["detail"], list)


class TestSingleBackendAndCliContract(GaiaTestCase):
    """Verify thin-CLI architecture, dynamic schemas, dry-run safety, actor audit, and ergonomics."""

    def setUp(self):
        super().setUp()
        catalog.catalog_runtime.ensure_schema(catalog.unwrap_raw_connection(self.db))

        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        gaia_main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(gaia_main.app.dependency_overrides.clear)
        self.gaia_http = AsgiClient(gaia_main.app)

        patcher = patch.object(GaiaClient, "request", _make_asgi_request_shim(self.gaia_http))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sin_runner = CliRunner()

    def _run_gaia(self, argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if stdin_text is not None:
                with patch.object(sys, "stdin", io.StringIO(stdin_text)):
                    code = gaia_cli_main(argv)
            else:
                code = gaia_cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def _seed_sample_items(self) -> tuple[models.Item, models.Item, models.Item]:
        store = vaults.vault_store(self.vault)
        inbox = store / "Inbox"
        w1 = self.write_audio(inbox, "Kick_01.wav")
        w2 = self.write_audio(inbox, "Snare_02.wav")

        folder = crud.create_item(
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
                parent_id=folder.id,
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
                parent_id=folder.id,
                type="sample",
                bpm=140,
                size_bytes=w2.stat().st_size,
            ),
        )
        return folder, s1, s2

    def test_gaia_cli_has_no_direct_sqlite_or_db_imports(self):
        """Architectural guard: gaia/cli/* must remain a thin HTTP client with zero DB imports."""
        cli_dir = PROJECT_ROOT / "gaia" / "cli"
        forbidden_roots = {"sqlite3", "sqlalchemy"}
        forbidden_dotted = {"gaia.database", "gaia.models", "gaia.crud"}
        violations: list[str] = []

        for py_file in sorted(cli_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root in forbidden_roots or alias.name in forbidden_dotted:
                            violations.append(f"{py_file.name}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    root = mod.split(".")[0]
                    if root in forbidden_roots or mod in forbidden_dotted:
                        violations.append(f"{py_file.name}: from {mod} import ...")
                    if mod == "gaia":
                        for alias in node.names:
                            if alias.name in {"database", "models", "crud"}:
                                violations.append(f"{py_file.name}: from gaia import {alias.name}")

        self.assertEqual(violations, [], f"Direct DB bypass found in gaia/cli: {violations}")

    def test_gaia_dynamic_schema_covers_json_and_dry_run_invariants(self):
        code, out, err = self._run_gaia(["schema", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        env = json.loads(out)
        self.assertTrue(env["ok"])
        schema = env["data"]
        self.assertEqual(schema["cli"], "gaia")

        global_opts = schema.get("global_options") or []
        leaves = _walk_leaf_commands(schema.get("commands") or {})
        self.assertGreaterEqual(len(leaves), 30)

        # Every single registered leaf subcommand must support --json
        missing_json = [name for name, spec in leaves if "--json" not in _all_flags_for_spec(spec, global_opts)]
        self.assertEqual(missing_json, [], f"GAIA commands missing --json: {missing_json}")

        # Every mutating GAIA command must expose --dry-run
        expected_dry_run = {
            "mkdir",
            "mv",
            "unref",
            "rename",
            "dissolve",
            "rm",
            "undo",
            "collect",
            "import",
            "batch",
            "link",
            "unlink",
            "export",
            "render",
            "recut",
            "link-exports",
            "trash.restore",
            "trash.purge",
            "trash.empty",
            "tag.create",
            "tag.rename",
            "tag.delete",
            "tag.add",
            "tag.rm",
            "tag.set",
            "meta.set",
            "vault.create",
            "sync.reconcile",
            "playlist.create",
            "playlist.rename",
            "playlist.delete",
            "playlist.add",
            "playlist.rm",
            "project.create",
        }
        leaf_map = dict(leaves)
        for cmd_name in sorted(expected_dry_run):
            self.assertIn(cmd_name, leaf_map, f"Expected command '{cmd_name}' missing from gaia schema")
            self.assertIn(
                "--dry-run",
                _all_flags_for_spec(leaf_map[cmd_name], global_opts),
                f"Mutating GAIA command '{cmd_name}' missing --dry-run",
            )

        # Filtered schema + OpenAPI summary
        code_oa, out_oa, err_oa = self._run_gaia(["schema", "search", "--include-openapi", "--json"])
        self.assertEqual(code_oa, 0, err_oa)
        oa_data = json.loads(out_oa)["data"]
        self.assertEqual(oa_data["command"]["name"], "search")
        self.assertIn("openapi", oa_data)
        self.assertGreater(oa_data["openapi"]["endpoint_count"], 20)
        endpoint_paths = {ep["path"] for ep in oa_data["openapi"]["endpoints"]}
        self.assertIn("/catalog/query", endpoint_paths)
        self.assertIn("/catalog/batch", endpoint_paths)

    def test_sin_dynamic_schema_covers_all_subcommands_with_json(self):
        res = self.sin_runner.invoke(sin_cli.app, ["schema", "--json"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        schema = json.loads(res.stdout)
        self.assertEqual(schema["cli"], "sin")

        leaves = _walk_leaf_commands(schema.get("commands") or {})
        leaf_names = {name for name, _ in leaves}
        for expected in (
            "serve",
            "status",
            "schema",
            "render",
            "models",
            "calibrate-preamp",
            "compose.validate",
            "compose.info",
            "compose.compile",
            "compose.convert",
            "library.search",
            "library.verify",
        ):
            self.assertIn(expected, leaf_names)

        missing_json = [name for name, spec in leaves if "--json" not in _all_flags_for_spec(spec)]
        self.assertEqual(missing_json, [], f"SIN commands missing --json: {missing_json}")

        # Dry-run serve works cleanly with --json
        res_serve = self.sin_runner.invoke(sin_cli.app, ["serve", "--dry-run", "--json"])
        self.assertEqual(res_serve.exit_code, 0, res_serve.stderr)
        serve_payload = json.loads(res_serve.stdout)
        self.assertTrue(serve_payload["dry_run"])
        self.assertEqual(serve_payload["port"], 8000)

    def test_structured_cli_errors_on_stderr_without_tracebacks(self):
        # 1. GAIA CLI invalid args / unknown command / unknown vault / unknown schema filter
        for argv, expected_code, expected_err in (
            (["unknown-cmd-xyz", "--json"], EXIT_VALIDATION, "usage_error"),
            (["ls", "--no-such-flag", "--json"], EXIT_VALIDATION, "usage_error"),
            (["mv", "--json"], EXIT_VALIDATION, "usage_error"),
            (["ls", "--vault", "no-such-vault", "--json"], EXIT_NOT_FOUND, "not_found"),
            (["schema", "no-such-cmd", "--json"], EXIT_NOT_FOUND, "not_found"),
            (["inspect", "9999999", "--json"], EXIT_NOT_FOUND, "not_found"),
        ):
            with self.subTest(gaia_argv=argv):
                code, out, err = self._run_gaia(argv)
                self.assertEqual(code, expected_code, f"stdout={out!r} stderr={err!r}")
                self.assertEqual(out.strip(), "", f"Expected empty stdout on error, got: {out!r}")
                self.assertNotIn("Traceback", err)
                err_obj = json.loads(err)
                self.assertIs(err_obj["ok"], False)
                self.assertEqual(err_obj["error"], expected_err)
                self.assertTrue(err_obj.get("message"))
                self.assertTrue(err_obj.get("hint"))

        # Human mode prints actionable Hint and no traceback
        code_h, out_h, err_h = self._run_gaia(["ls", "--vault", "no-such-vault"])
        self.assertEqual(code_h, EXIT_NOT_FOUND)
        self.assertEqual(out_h.strip(), "")
        self.assertIn("Hint:", err_h)
        self.assertNotIn("Traceback", err_h)

        offline_err = GaiaCliError(
            "Cannot reach GAIA server at http://127.0.0.1:1: refused",
            EXIT_SERVER_OFFLINE,
            error_code="service_unavailable",
            hint="Ensure GAIA (:8001) is running.",
        )
        with patch.object(GaiaClient, "request", side_effect=offline_err):
            code_off, out_off, err_off = self._run_gaia(["status", "--json"])
            self.assertEqual(code_off, EXIT_SERVER_OFFLINE)
            self.assertEqual(out_off.strip(), "")
            off_obj = json.loads(err_off)
            self.assertEqual(off_obj["error"], "service_unavailable")
            self.assertTrue(off_obj["hint"])

        # 2. SIN CLI invalid flags / missing files / unknown schema command
        for argv, expected_err in (
            (["render", "--no-such-flag", "--json"], "usage_error"),
            (["compose", "info", "--json"], "usage_error"),
            (["render", "does_not_exist_999.json", "--json"], "not_found"),
            (["compose", "compile", "does_not_exist_999.json", "--json"], "not_found"),
            (["compose", "convert", "does_not_exist_999.json", "--json"], "not_found"),
            (["schema", "does_not_exist", "--json"], "not_found"),
        ):
            with self.subTest(sin_argv=argv):
                res = self.sin_runner.invoke(sin_cli.app, argv)
                self.assertNotEqual(res.exit_code, 0, f"Expected non-zero for {argv}")
                self.assertEqual(res.stdout.strip(), "", f"Expected empty stdout on error: {res.stdout!r}")
                self.assertNotIn("Traceback", res.stderr)
                err_obj = json.loads(res.stderr)
                self.assertIs(err_obj["ok"], False)
                self.assertEqual(err_obj["error"], expected_err)
                self.assertTrue(err_obj.get("message"))
                self.assertTrue(err_obj.get("hint"))

    def test_gaia_dry_run_never_mutates_db_or_rev(self):
        folder, s1, s2 = self._seed_sample_items()
        vkey = self.vault.storage_key
        rev_before = self.gaia_http.get("/health").json()["rev"]
        item_count_before = self.db.query(models.Item).count()
        tag_count_before = self.db.query(models.Tag).count()
        playlist_count_before = self.db.query(models.Playlist).count()

        dry_commands = [
            ["mkdir", "-p", f"{vkey}:/DryFolder/Sub", "--dry-run", "--json"],
            ["mv", str(s1.id), f"{vkey}:/", "--dry-run", "--json"],
            ["rename", str(s1.id), "DryName", "--title-only", "--dry-run", "--json"],
            ["dissolve", str(folder.id), "--dry-run", "--json"],
            ["rm", str(s1.id), "--dry-run", "--json"],
            ["meta", "set", str(s1.id), "bpm=133", "--dry-run", "--json"],
            ["tag", "create", "DryTag", "--dry-run", "--json"],
            ["tag", "add", str(s1.id), "DryTag", "--dry-run", "--json"],
            ["playlist", "create", "DryPlaylist", "--dry-run", "--json"],
            ["project", "create", "DryProject", "--vault", vkey, "--dry-run", "--json"],
            ["link", str(folder.id), str(s2.id), "--kind", "use", "--dry-run", "--json"],
            ["collect", str(s1.id), "--dry-run", "--json"],
        ]
        for argv in dry_commands:
            with self.subTest(dry_argv=argv):
                code, out, err = self._run_gaia(argv)
                self.assertEqual(code, 0, f"stderr={err!r} stdout={out!r}")
                payload = json.loads(out)
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["data"].get("dry_run"), f"Expected dry_run=True in {payload}")

        self.db.expire_all()
        self.assertEqual(self.gaia_http.get("/health").json()["rev"], rev_before)
        self.assertEqual(self.db.query(models.Item).count(), item_count_before)
        self.assertEqual(self.db.query(models.Tag).count(), tag_count_before)
        self.assertEqual(self.db.query(models.Playlist).count(), playlist_count_before)
        self.assertFalse((vaults.vault_store(self.vault) / "DryFolder").exists())

    def test_gaia_actor_history_idempotency_and_context_budget_controls(self):
        folder, s1, s2 = self._seed_sample_items()
        vkey = self.vault.storage_key
        rev0 = self.gaia_http.get("/health").json()["rev"]

        # 1. Idempotent mkdir -p with explicit --actor
        c1, o1, e1 = self._run_gaia(["--actor", "agent-alpha", "mkdir", "-p", f"{vkey}:/Organized/Drums", "--json"])
        self.assertEqual(c1, 0, e1)
        fid1 = json.loads(o1)["data"]["id"]
        c2, o2, e2 = self._run_gaia(["--actor", "agent-alpha", "mkdir", "-p", f"{vkey}:/Organized/Drums", "--json"])
        self.assertEqual(c2, 0, e2)
        self.assertEqual(json.loads(o2)["data"]["id"], fid1)

        # 2. Idempotent tag create --if-not-exists & playlist create --if-not-exists
        ct1, ot1, _ = self._run_gaia(["tag", "create", "Punchy", "--if-not-exists", "--json"])
        ct2, ot2, _ = self._run_gaia(["tag", "create", "Punchy", "--if-not-exists", "--json"])
        self.assertEqual(ct1, 0)
        self.assertEqual(ct2, 0)
        self.assertEqual(json.loads(ot1)["data"]["id"], json.loads(ot2)["data"]["id"])

        cp1, op1, _ = self._run_gaia(["playlist", "create", "LiveSet", "--if-not-exists", "--json"])
        cp2, op2, _ = self._run_gaia(["playlist", "create", "LiveSet", "--if-not-exists", "--json"])
        self.assertEqual(cp1, 0)
        self.assertEqual(cp2, 0)
        self.assertEqual(json.loads(op1)["data"]["id"], json.loads(op2)["data"]["id"])

        # 3. Project create + meta set record VaultHistory with exact GAIA_ACTOR and bump rev
        c_proj, o_proj, e_proj = self._run_gaia(
            ["--actor", "agent-beta", "project", "create", "BeatSession", "--vault", vkey, "--json"]
        )
        self.assertEqual(c_proj, 0, e_proj)
        proj_id = json.loads(o_proj)["data"]["id"]

        c_meta, o_meta, e_meta = self._run_gaia(
            ["--actor", "agent-beta", "meta", "set", str(s1.id), "bpm=132", "--json"]
        )
        self.assertEqual(c_meta, 0, e_meta)

        rev1 = self.gaia_http.get("/health").json()["rev"]
        self.assertGreater(rev1, rev0)

        c_hist, o_hist, _ = self._run_gaia(
            ["history", "--filter-actor", "agent-beta", "--fields", "id,actor,op", "--json"]
        )
        self.assertEqual(c_hist, 0)
        hist_rows = json.loads(o_hist)["data"]
        self.assertTrue(hist_rows)
        self.assertTrue(all(set(r.keys()) == {"id", "actor", "op"} for r in hist_rows))
        self.assertTrue(all(r["actor"] == "agent-beta" for r in hist_rows))
        self.assertIn("create_project", {r["op"] for r in hist_rows})

        # 4. Context budget: --fields and --ids-only on search & status bootstrap
        c_s, o_s, _ = self._run_gaia(["search", "--type", "sample", "--fields", "id,title,bpm", "--limit", "2", "--json"])
        self.assertEqual(c_s, 0)
        s_items = json.loads(o_s)["data"]
        self.assertEqual(len(s_items), 2)
        self.assertTrue(all(set(row.keys()) == {"id", "title", "bpm"} for row in s_items))

        c_ids, o_ids, _ = self._run_gaia(["search", "--type", "sample", "--ids-only", "--json"])
        self.assertEqual(c_ids, 0)
        ids_list = json.loads(o_ids)["data"]
        self.assertEqual(set(ids_list), {s1.id, s2.id})

        # One-call bootstrap gaia status --json surfaces projects and discovery pointers
        c_st, o_st, _ = self._run_gaia(["status", "--json"])
        self.assertEqual(c_st, 0)
        st = json.loads(o_st)["data"]
        self.assertIn("services", st)
        self.assertTrue(st["services"]["gaia"]["online"])
        self.assertEqual(st["projects_count"], 1)
        self.assertEqual(st["projects"][0]["id"], proj_id)
        self.assertEqual(st["discovery"]["schema_command"], "gaia schema --json")

    def test_sin_library_ergonomics_and_http_first_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wav_ok = root / "kick.wav"
            sf.write(str(wav_ok), np.full((800, 1), 0.2, dtype=np.float32), 8000, subtype="PCM_16")
            db_path = root / "iso.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE vaults (id INTEGER PRIMARY KEY, storage_key TEXT, name TEXT)")
            conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, vault_id INTEGER, absolute_path TEXT, type TEXT, storage_mode TEXT, availability TEXT)"
            )
            conn.execute("CREATE TABLE sample_items (id INTEGER PRIMARY KEY, bpm REAL, key TEXT)")
            conn.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE TABLE item_tags (item_id INTEGER, tag_id INTEGER)")
            conn.execute("INSERT INTO vaults VALUES (1, 'drums', 'Drums')")
            conn.executemany(
                "INSERT INTO items VALUES (?, 1, ?, 'sample', 'managed', 'ready')",
                [(10, str(wav_ok)), (11, str(wav_ok))],
            )
            conn.executemany("INSERT INTO sample_items VALUES (?, ?, ?)", [(10, 124.0, "C"), (11, 130.0, "Fm")])
            conn.commit()
            conn.close()

            db_url = f"sqlite:///{db_path.as_posix()}"
            with patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                os.environ.pop("GAIA_URL", None)

                # --fields + --offset + --limit
                r_proj = self.sin_runner.invoke(
                    sin_cli.app,
                    ["library", "search", "--fields", "id,bpm", "--limit", "1", "--offset", "1", "--json"],
                )
                self.assertEqual(r_proj.exit_code, 0, r_proj.stderr)
                rows = json.loads(r_proj.stdout)
                self.assertEqual(rows, [{"id": 11, "bpm": 130.0}])

                # --ids-only --json
                r_ids = self.sin_runner.invoke(sin_cli.app, ["library", "search", "--ids-only", "--json"])
                self.assertEqual(r_ids.exit_code, 0, r_ids.stderr)
                self.assertEqual(json.loads(r_ids.stdout), [10, 11])

            # library verify prefers GAIA :8001 HTTP API when online
            graph_doc = {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120, "total_bars": 2, "key": "C"},
                "output": "m",
                "nodes": [
                    {"id": "pool", "type": "asset_filter", "properties": {"selected_items": [{"id": 10}]}},
                    {"id": "m", "type": "track", "properties": {"node_name": "Master"}},
                ],
                "connections": [],
                "attachments": [],
            }
            g_path = root / "verify_http.json"
            g_path.write_text(json.dumps(graph_doc), encoding="utf-8")

            def _fake_http_get(url, *, timeout=2.0, actor=None):
                if url.endswith("/health"):
                    return {"status": "ok", "rev": 1}
                if url.endswith("/items/10"):
                    return {
                        "id": 10,
                        "title": "kick.wav",
                        "absolute_path": str(wav_ok),
                        "type": "sample",
                        "storage_mode": "managed",
                        "availability": "ready",
                    }
                raise AssertionError(f"Unexpected URL: {url}")

            with patch.dict(os.environ, {"GAIA_URL": "http://127.0.0.1:19999"}, clear=False):
                with patch.object(sin_cli, "_http_get_json", side_effect=_fake_http_get):
                    r_ver = self.sin_runner.invoke(sin_cli.app, ["library", "verify", str(g_path), "--json"])
                    self.assertEqual(r_ver.exit_code, 0, r_ver.stderr)
                    rep = json.loads(r_ver.stdout)
                    self.assertTrue(rep["verified"])
                    self.assertEqual(rep["source"], "http")
                    self.assertEqual(rep["verified_count"], 1)

            # One-call sin status --json works cleanly even in GAIA_TESTING=1
            r_st = self.sin_runner.invoke(sin_cli.app, ["status", "--json"])
            self.assertEqual(r_st.exit_code, 0, r_st.stderr)
            st = json.loads(r_st.stdout)
            self.assertIn("services", st)
            self.assertIn("saves", st)
            self.assertEqual(st["discovery"]["sin_schema"], "sin schema --json")


_KNOWN_SIN_DOCS_FLAG_DRIFT = frozenset({
    ("calibrate-preamp", "--id"),       # docs/cli.md lists --profile-id
    ("calibrate-preamp", "--family"),   # docs/cli.md lists --device-family
    ("library.search", "--type"),       # docs/cli.md lists --item-type
})

_KNOWN_GAIA_GLOBAL_FLAG_DRIFT = frozenset({
    "--url",
    "--quiet",
})


class TestCliSchemaDocsDrift(unittest.TestCase):
    """Cheap, deterministic drift checks between live CLI schemas and docs/cli.md."""

    @classmethod
    def setUpClass(cls) -> None:
        from gaia.cli.commands import build_parser
        from gaia.cli.schema import introspect_argparse

        cls.docs_text = (PROJECT_ROOT / "docs" / "cli.md").read_text(encoding="utf-8")
        res = CliRunner().invoke(sin_cli.app, ["schema", "--json"])
        if res.exit_code != 0:
            raise AssertionError(f"sin schema --json failed: {res.stderr}")
        cls.sin_schema = json.loads(res.stdout)
        cls.gaia_schema = introspect_argparse(build_parser())

    def test_docs_cli_mentions_every_sin_and_gaia_command(self) -> None:
        missing_sin: list[str] = []
        for cmd_key, _spec in _walk_leaf_commands(self.sin_schema.get("commands") or {}):
            cmd_text = cmd_key.replace(".", " ")
            if cmd_text not in self.docs_text:
                missing_sin.append(f"sin {cmd_text}")

        missing_gaia: list[str] = []
        for cmd_key, _spec in _walk_leaf_commands(self.gaia_schema.get("commands") or {}):
            parts = cmd_key.split(".")
            if len(parts) == 1:
                ok = bool(re.search(rf"`[^`]*\b{re.escape(parts[0])}\b[^`]*`", self.docs_text))
            else:
                ok = bool(
                    re.search(
                        rf"`[^`]*\b{re.escape(parts[0])}\b[^`]*\b{re.escape(parts[1])}\b[^`]*`",
                        self.docs_text,
                    )
                )
            if not ok:
                missing_gaia.append(f"gaia {' '.join(parts)}")

        self.assertEqual(
            missing_sin + missing_gaia,
            [],
            f"Commands present in live CLI schema but missing from docs/cli.md: {missing_sin + missing_gaia}",
        )

    def test_docs_cli_sin_flags_and_gaia_documented_flags_drift(self) -> None:
        missing_sin_flags: set[tuple[str, str]] = set()
        for cmd_key, spec in _walk_leaf_commands(self.sin_schema.get("commands") or {}):
            for opt in spec.get("options") or []:
                longs = [f for f in (opt.get("flags") or []) if f.startswith("--")]
                if longs and not any(
                    re.search(rf"(?<![A-Za-z0-9_-]){re.escape(f)}(?![A-Za-z0-9_-])", self.docs_text)
                    for f in longs
                ):
                    missing_sin_flags.add((cmd_key, longs[0]))

        unexpected_sin = sorted(missing_sin_flags - _KNOWN_SIN_DOCS_FLAG_DRIFT)
        self.assertEqual(
            unexpected_sin,
            [],
            f"New undocumented SIN CLI flag(s) missing from docs/cli.md: {unexpected_sin}",
        )

        # GAIA global options
        missing_gaia_globals: set[str] = set()
        for opt in self.gaia_schema.get("global_options") or []:
            longs = [f for f in (opt.get("flags") or []) if f.startswith("--")]
            if longs and not any(
                re.search(rf"(?<![A-Za-z0-9_-]){re.escape(f)}(?![A-Za-z0-9_-])", self.docs_text)
                for f in longs
            ):
                missing_gaia_globals.add(longs[0])

        unexpected_globals = sorted(missing_gaia_globals - _KNOWN_GAIA_GLOBAL_FLAG_DRIFT)
        self.assertEqual(
            unexpected_globals,
            [],
            f"New undocumented GAIA global flag(s) missing from docs/cli.md: {unexpected_globals}",
        )

        # Core contract flags must be documented
        all_gaia_flags: set[str] = set()
        for opt in self.gaia_schema.get("global_options") or []:
            all_gaia_flags.update(opt.get("flags") or [])
        for _cmd, spec in _walk_leaf_commands(self.gaia_schema.get("commands") or {}):
            for opt in spec.get("options") or []:
                all_gaia_flags.update(opt.get("flags") or [])

        for core_flag in (
            "--json",
            "--actor",
            "--dry-run",
            "--fields",
            "--ids",
            "--ids-only",
            "--if-not-exists",
            "--include-openapi",
        ):
            self.assertIn(core_flag, all_gaia_flags, f"Live gaia CLI missing core flag {core_flag}")
            self.assertRegex(
                self.docs_text,
                rf"(?<![A-Za-z0-9_-]){re.escape(core_flag)}(?![A-Za-z0-9_-])",
                f"docs/cli.md missing core flag {core_flag}",
            )

        # Reverse drift: every --flag mentioned inside the `gaia` section of docs/cli.md must exist in live schema
        gaia_start = self.docs_text.index("## 3. `gaia` CLI")
        gaia_end = self.docs_text.index("## 4. ", gaia_start)
        gaia_section = self.docs_text[gaia_start:gaia_end]
        doc_gaia_flags = set(re.findall(r"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]*)", gaia_section))
        stale_gaia_flags = sorted(doc_gaia_flags - all_gaia_flags)
        self.assertEqual(
            stale_gaia_flags,
            [],
            f"Flag(s) documented in docs/cli.md GAIA section do not exist in live gaia schema: {stale_gaia_flags}",
        )


class TestVaultSelectorParity(GaiaTestCase):
    """Verify identical --vault matching and error semantics across `gaia` and `sin` CLIs."""

    def setUp(self):
        super().setUp()
        catalog.catalog_runtime.ensure_schema(catalog.unwrap_raw_connection(self.db))

        def _override_get_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        gaia_main.app.dependency_overrides[database.get_db] = _override_get_db
        self.addCleanup(gaia_main.app.dependency_overrides.clear)
        self.gaia_http = AsgiClient(gaia_main.app)

        # Add a second vault and two vaults sharing the same display name for ambiguity testing
        self.vault_other = vaults.create_vault(self.db, "Synths Vault", None, None, "quick")
        self.vault_dup_a = vaults.create_vault(self.db, "Shared Name", None, None, "quick")
        self.vault_dup_b = vaults.create_vault(self.db, "Shared Name Temp", None, None, "quick")
        self.vault_dup_b.name = "shared name"  # Case-insensitive ambiguity (SQLite UNIQUE is case-sensitive)
        w_default = self.write_audio(vaults.vault_store(self.vault), "Kick_Default.wav")
        w_other = self.write_audio(vaults.vault_store(self.vault_other), "Lead_Synth.wav")
        crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(w_default.resolve()),
                vault_id=self.vault.id,
                type="sample",
                bpm=128,
            ),
        )
        crud.create_item(
            self.db,
            schemas.SampleItemCreate(
                absolute_path=str(w_other.resolve()),
                vault_id=self.vault_other.id,
                type="sample",
                bpm=140,
            ),
        )
        self.db.commit()

        patcher = patch.object(GaiaClient, "request", _make_asgi_request_shim(self.gaia_http))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sin_runner = CliRunner()

    def _run_gaia(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gaia_cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def _make_parity_db(self, root: Path) -> tuple[str, list[dict]]:
        db_path = root / "parity.db"
        wav_a = root / "a.wav"
        wav_b = root / "b.wav"
        sf.write(str(wav_a), np.full((800, 1), 0.2, dtype=np.float32), 8000, subtype="PCM_16")
        sf.write(str(wav_b), np.full((800, 1), 0.2, dtype=np.float32), 8000, subtype="PCM_16")
        vault_rows = [
            {"id": self.vault.id, "storage_key": self.vault.storage_key, "name": self.vault.name},
            {"id": self.vault_other.id, "storage_key": self.vault_other.storage_key, "name": self.vault_other.name},
            {"id": self.vault_dup_a.id, "storage_key": self.vault_dup_a.storage_key, "name": "Shared Name"},
            {"id": self.vault_dup_b.id, "storage_key": self.vault_dup_b.storage_key, "name": "Shared Name"},
        ]
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE vaults (id INTEGER PRIMARY KEY, storage_key TEXT, name TEXT)")
            conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, vault_id INTEGER, absolute_path TEXT, type TEXT, storage_mode TEXT, availability TEXT)"
            )
            conn.execute("CREATE TABLE sample_items (id INTEGER PRIMARY KEY, bpm REAL, key TEXT)")
            conn.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE TABLE item_tags (item_id INTEGER, tag_id INTEGER)")
            conn.executemany(
                "INSERT INTO vaults (id, storage_key, name) VALUES (?, ?, ?)",
                [(v["id"], v["storage_key"], v["name"]) for v in vault_rows],
            )
            conn.executemany(
                "INSERT INTO items (id, vault_id, absolute_path, type, storage_mode, availability) VALUES (?, ?, ?, 'sample', 'managed', 'ready')",
                [(100, self.vault.id, str(wav_a)), (200, self.vault_other.id, str(wav_b))],
            )
            conn.executemany("INSERT INTO sample_items (id, bpm, key) VALUES (?, ?, ?)", [(100, 128.0, "C"), (200, 140.0, "Am")])
            conn.commit()
        finally:
            conn.close()
        return f"sqlite:///{db_path.as_posix()}", vault_rows

    def test_vault_selector_parity_valid_and_invalid_across_gaia_and_sin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_url, vault_rows = self._make_parity_db(Path(td))

            valid_selectors = (
                str(self.vault.id),
                self.vault.storage_key.upper(),
                self.vault.name.lower(),
            )
            for selector in valid_selectors:
                with self.subTest(valid_selector=selector):
                    # gaia search
                    c_g, o_g, e_g = self._run_gaia(["search", "--vault", selector, "--json"])
                    self.assertEqual(c_g, 0, e_g)
                    g_items = json.loads(o_g)["data"]
                    self.assertTrue(g_items)
                    self.assertTrue(all(it["vault_id"] == self.vault.id for it in g_items))

                    # sin library search (SQLite offline)
                    with patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                        os.environ.pop("GAIA_URL", None)
                        r_s = self.sin_runner.invoke(sin_cli.app, ["library", "search", "--vault", selector, "--json"])
                    self.assertEqual(r_s.exit_code, 0, r_s.stderr)
                    s_items = json.loads(r_s.stdout)
                    self.assertTrue(s_items)
                    self.assertTrue(all(it["vault"] == self.vault.storage_key for it in s_items))

            invalid_cases = (
                ("unknown-name", "not_found"),
                ("999999", "not_found"),
                ("Shared Name", "validation_error"),
                ("", "validation_error"),
                ("   ", "validation_error"),
                ("\u00b2", "not_found"),  # unicode digit '²' must not crash int()
            )
            for selector, expected_error in invalid_cases:
                with self.subTest(invalid_selector=selector):
                    # gaia search & gaia ls
                    for g_cmd in ("search", "ls"):
                        c_g, o_g, e_g = self._run_gaia([g_cmd, "--vault", selector, "--json"])
                        self.assertNotEqual(c_g, 0, f"gaia {g_cmd} --vault {selector!r} should fail")
                        self.assertEqual(o_g.strip(), "", f"Expected empty stdout: {o_g!r}")
                        self.assertNotIn("Traceback", e_g)
                        err_g = json.loads(e_g)
                        self.assertEqual(err_g["error"], expected_error, err_g)
                        self.assertTrue(err_g.get("hint"), err_g)

                    # sin library search (SQLite offline)
                    with patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                        os.environ.pop("GAIA_URL", None)
                        r_s = self.sin_runner.invoke(sin_cli.app, ["library", "search", "--vault", selector, "--json"])
                    self.assertNotEqual(r_s.exit_code, 0, f"sin --vault {selector!r} should fail")
                    self.assertEqual(r_s.stdout.strip(), "", f"Expected empty stdout: {r_s.stdout!r}")
                    self.assertNotIn("Traceback", r_s.stderr)
                    err_s = json.loads(r_s.stderr)
                    self.assertEqual(err_s["error"], expected_error, err_s)
                    self.assertTrue(err_s.get("hint"), err_s)

                    # sin library search (HTTP path must never fall back to SQLite or return other vaults)
                    def _fake_http(url, *, timeout=2.0, actor=None):
                        if url.endswith("/vaults/"):
                            return vault_rows
                        raise AssertionError(f"Must not query catalog when --vault {selector!r} is invalid: {url}")

                    with patch.dict(os.environ, {"GAIA_URL": "http://127.0.0.1:19999", "GAIA_DATABASE_URL": db_url}, clear=False):
                        with patch.object(sin_cli, "_http_get_json", side_effect=_fake_http):
                            r_sh = self.sin_runner.invoke(sin_cli.app, ["library", "search", "--vault", selector, "--json"])
                    self.assertNotEqual(r_sh.exit_code, 0, f"sin HTTP --vault {selector!r} should fail")
                    self.assertEqual(r_sh.stdout.strip(), "")
                    err_sh = json.loads(r_sh.stderr)
                    self.assertEqual(err_sh["error"], expected_error, err_sh)
                    self.assertTrue(err_sh.get("hint"), err_sh)


if __name__ == "__main__":
    unittest.main()
