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


if __name__ == "__main__":
    unittest.main()
