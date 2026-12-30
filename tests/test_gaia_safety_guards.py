"""Guards that keep GAIA tests away from the developer's real database, plus
regression tests for the issues found while reviewing the AGY folder-alias fix."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, or_, text

from gaia import crud, database, models, project_service, schemas, trash_service, vaults
from tests.support import GaiaTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = PROJECT_ROOT / "tests"
ISOLATION_IMPORT = "import tests.gaia_test_isolation"
_IMPORT_LINE = re.compile(r"^(import\s+\w|from\s+[\w.]+\s+import\s)")
_GAIA_IMPORT = re.compile(r"^\s*(from|import)\s+(gaia|api)\b", re.M)


def _has_unique_absolute_path_index(engine) -> bool:
    with engine.connect() as conn:
        for row in conn.execute(text("PRAGMA index_list('items')")).fetchall():
            if int(row[2]) != 1:
                continue
            cols = [info[2] for info in conn.execute(text(f"PRAGMA index_info('{row[1]}')")).fetchall()]
            if cols == ["absolute_path"]:
                return True
    return False


def _developer_db() -> str:
    return os.path.normcase(str(database.DEVELOPER_DATABASE_PATH.resolve()))


class TestDatabaseIsolationGuard(unittest.TestCase):
    def test_this_process_uses_an_isolated_database(self):
        self.assertEqual(os.environ.get(database.TESTING_ENV_FLAG), "1")
        self.assertNotEqual(database.SQLALCHEMY_DATABASE_URL, database.DEFAULT_DATABASE_URL)
        path = database.sqlite_database_path(database.SQLALCHEMY_DATABASE_URL)
        self.assertIsNotNone(path)
        self.assertNotEqual(os.path.normcase(str(path)), _developer_db())

    def test_guard_rejects_default_and_developer_database(self):
        real_url = "sqlite:///" + database.DEVELOPER_DATABASE_PATH.resolve().as_posix()
        for url in (
            None,
            "",
            database.DEFAULT_DATABASE_URL,
            "sqlite:///gaia.db",
            "sqlite:///./gaia.db?mode=rw",
            real_url,
        ):
            with self.subTest(url=url):
                with self.assertRaises(database.UnsafeTestDatabaseError):
                    database.assert_safe_database_url(url, under_tests=True)
        with tempfile.TemporaryDirectory() as tmp:
            database.assert_safe_database_url("sqlite:///" + (Path(tmp) / "x.db").as_posix(), under_tests=True)
        database.assert_safe_database_url(database.DEFAULT_DATABASE_URL, under_tests=False)

    def test_guard_fires_when_gaia_database_is_imported_without_isolation(self):
        real_url = "sqlite:///" + database.DEVELOPER_DATABASE_PATH.resolve().as_posix()
        for url in (None, real_url):
            env = {k: v for k, v in os.environ.items() if k != "GAIA_DATABASE_URL"}
            env[database.TESTING_ENV_FLAG] = "1"
            if url:
                env["GAIA_DATABASE_URL"] = url
            with self.subTest(url=url):
                proc = subprocess.run(
                    [sys.executable, "-c", "import gaia.database"],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("UnsafeTestDatabaseError", proc.stderr)

    def test_every_test_module_that_imports_gaia_isolates_first(self):
        offenders = []
        for path in sorted(TESTS_DIR.glob("*.py")):
            if path.name in {"__init__.py", "conftest.py", "gaia_test_isolation.py", "run.py"}:
                continue
            source = path.read_text(encoding="utf-8")
            if not _GAIA_IMPORT.search(source):
                continue
            first_import = next(
                (
                    line.strip()
                    for line in source.splitlines()
                    if _IMPORT_LINE.match(line) and not line.startswith("from __future__")
                ),
                "",
            )
            if not first_import.startswith(ISOLATION_IMPORT):
                offenders.append(path.name)
        self.assertEqual(
            offenders,
            [],
            "These test modules import gaia/api without 'import tests.gaia_test_isolation' as their first import",
        )

    def test_api_sqlite_fallback_never_resolves_the_developer_database(self):
        import api

        resolved = api._gaia_db_path()
        if resolved is not None:
            self.assertNotEqual(os.path.normcase(str(resolved)), _developer_db())

    def test_default_database_url_is_anchored_and_independent_of_cwd(self):
        with tempfile.TemporaryDirectory(prefix="gaia-cwd-anchor-") as td:
            cwd_path = Path(td).resolve()
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("GAIA_DATABASE_URL", database.TESTING_ENV_FLAG, "SIN_TEST_INTEGRATION")
            }
            existing_pypath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = os.pathsep.join(
                [str(PROJECT_ROOT), *([existing_pypath] if existing_pypath else [])]
            )
            script = (
                "import json\n"
                "from gaia import database\n"
                "print(json.dumps({\n"
                "    'default_url': database.DEFAULT_DATABASE_URL,\n"
                "    'active_url': database.SQLALCHEMY_DATABASE_URL,\n"
                "    'resolved': str(database.sqlite_database_path(database.SQLALCHEMY_DATABASE_URL)),\n"
                "}))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(cwd_path),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            expected = str(database.DEVELOPER_DATABASE_PATH.resolve())
            self.assertEqual(os.path.normcase(payload["resolved"]), os.path.normcase(expected))
            self.assertEqual(payload["default_url"], "sqlite:///" + database.DEVELOPER_DATABASE_PATH.resolve().as_posix())
            self.assertEqual(payload["active_url"], payload["default_url"])
            self.assertFalse((cwd_path / "gaia.db").exists(), "Importing gaia.database must not create a CWD gaia.db")

    def test_metadata_cli_and_sin_resolvers_ignore_cwd_decoy_database(self):
        import api
        import cli as sin_cli
        from gaia import metadata_cli
        from tests.support import working_directory

        with tempfile.TemporaryDirectory(prefix="gaia-decoy-cwd-") as td:
            decoy_dir = Path(td).resolve()
            decoy_db = decoy_dir / "gaia.db"
            decoy_db.write_bytes(b"")
            expected = str(database.DEVELOPER_DATABASE_PATH.resolve())

            with working_directory(decoy_dir):
                # Without GAIA_DATABASE_URL, metadata_cli anchors to repo gaia.db (not decoy)
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GAIA_DATABASE_URL", None)
                    self.assertEqual(
                        os.path.normcase(str(metadata_cli.database_path())),
                        os.path.normcase(expected),
                    )
                # Explicit override still wins
                self.assertEqual(
                    os.path.normcase(str(metadata_cli.database_path(str(decoy_db)))),
                    os.path.normcase(str(decoy_db)),
                )
                with mock.patch.dict(os.environ, {"GAIA_DATABASE_URL": f"sqlite:///{decoy_db.as_posix()}"}, clear=False):
                    self.assertEqual(
                        os.path.normcase(str(metadata_cli.database_path())),
                        os.path.normcase(str(decoy_db)),
                    )

                # Production-mode api._gaia_db_path() and cli._get_gaia_db() ignore CWD decoy
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GAIA_DATABASE_URL", None)
                    os.environ.pop(database.TESTING_ENV_FLAG, None)
                    os.environ.pop("SIN_TEST_INTEGRATION", None)
                    api_resolved = api._gaia_db_path()
                    cli_resolved = sin_cli._get_gaia_db()
                    if api_resolved is not None:
                        self.assertNotEqual(os.path.normcase(str(api_resolved)), os.path.normcase(str(decoy_db)))
                    if cli_resolved is not None:
                        self.assertNotEqual(os.path.normcase(str(cli_resolved)), os.path.normcase(str(decoy_db)))


class TestCleanupItemDependentsContract(GaiaTestCase):
    def test_rejects_rows_queries_orm_objects_and_strings(self):
        folder = project_service.create_folder(self.db, "Contract", vault_id=self.vault.id)
        bad_inputs = [
            self.db.query(models.Item.id),
            self.db.query(models.Item.id).all(),
            [folder],
            "12",
            [str(folder.id)],
            5,
            [True],
        ]
        for bad in bad_inputs:
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(TypeError) as ctx:
                    crud.cleanup_item_dependents(self.db, bad)
                self.assertIn("integer item ids", str(ctx.exception))

    def test_accepts_plain_ids_from_any_iterable(self):
        folder = project_service.create_folder(self.db, "Contract", vault_id=self.vault.id)
        for ids in ([folder.id], {folder.id}, (i for i in [folder.id, None])):
            crud.cleanup_item_dependents(self.db, ids)
        self.assertEqual(crud.normalize_item_ids([folder.id, None, folder.id]), {folder.id})


class TestDeleteVaultWithDependents(GaiaTestCase):
    def test_delete_vault_with_contents_clears_import_logs_aliases_and_tags(self):
        doomed = vaults.create_vault(self.db, "Doomed", None, None, "quick")
        exports = project_service.create_folder(self.db, "Exports", vault_id=doomed.id)
        ext_file = self.write_audio(self.temp_path / "external", "Bounce.wav")
        bounce = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext_file.resolve()),
                vault_id=doomed.id,
                storage_mode="external_reference",
            ),
        )
        vaults.log_import(self.db, doomed.id, str(ext_file), "imported", "registered_asset", bounce.id)
        crud.set_item_tags(self.db, bounce.id, ["Keep"])
        demos = project_service.create_folder(self.db, "Demos", vault_id=self.vault.id)
        project_service.place_items(self.db, demos.id, [bounce.id], "reference")
        project_service.place_items(self.db, exports.id, [bounce.id], "reference")
        self.db.commit()

        doomed_ids = [
            int(row[0]) for row in self.db.query(models.Item.id).filter(models.Item.vault_id == doomed.id).all()
        ]
        self.assertGreaterEqual(len(doomed_ids), 2)
        self.assertGreaterEqual(
            self.db.query(models.VaultImportLog).filter(models.VaultImportLog.item_id.in_(doomed_ids)).count(), 1
        )
        alias_filter = (
            models.ItemReference.relation_kind == "link",
            models.ItemReference.visible_in_folder.is_(True),
            models.ItemReference.to_item_id == bounce.id,
        )
        self.assertEqual(self.db.query(models.ItemReference).filter(*alias_filter).count(), 2)

        vaults.delete_vault(self.db, doomed.id, delete_contents=True)
        self.db.expire_all()

        self.assertEqual(self.db.query(models.Item).filter(models.Item.id.in_(doomed_ids)).count(), 0)
        self.assertEqual(
            self.db.query(models.ItemReference)
            .filter(
                or_(
                    models.ItemReference.to_item_id.in_(doomed_ids),
                    models.ItemReference.from_item_id.in_(doomed_ids),
                    models.ItemReference.context_id.in_(doomed_ids),
                )
            )
            .count(),
            0,
        )
        self.assertEqual(
            self.db.query(models.VaultImportLog).filter(models.VaultImportLog.item_id.in_(doomed_ids)).count(), 0
        )
        self.assertEqual(
            self.db.execute(models.item_tags.select().where(models.item_tags.c.item_id.in_(doomed_ids))).fetchall(),
            [],
        )
        self.assertIsNotNone(self.db.query(models.FolderItem).filter(models.FolderItem.id == demos.id).first())
        self.assertTrue(ext_file.exists(), "external reference files must survive vault deletion")


class _TempSchemaTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="gaia-schema-tests-")
        self.addCleanup(self._tmp.cleanup)
        self.engine = create_engine(f"sqlite:///{Path(self._tmp.name) / 'schema.db'}")
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(bind=self.engine)

    def set_absolute_path_index(self, kind: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_items_absolute_path"))
            if kind == "unique":
                conn.execute(text("CREATE UNIQUE INDEX ix_items_absolute_path ON items (absolute_path)"))
            elif kind == "plain":
                conn.execute(text("CREATE INDEX ix_items_absolute_path ON items (absolute_path)"))


class TestAbsolutePathUniqueIndex(_TempSchemaTestCase):
    def test_gaia_startup_leaves_unique_index_on_isolated_database(self):
        from gaia import main as gaia_main

        gaia_main.initialize_gaia()
        self.assertTrue(_has_unique_absolute_path_index(database.engine))

    def test_main_runs_unique_index_migration_after_alias_migration(self):
        source = (PROJECT_ROOT / "gaia" / "main.py").read_text(encoding="utf-8")
        self.assertIn("database.migrate_items_absolute_path_unique()", source)
        self.assertLess(
            source.index("database.migrate_folder_aliases()"),
            source.index("database.migrate_items_absolute_path_unique()"),
        )

    def test_init_migrations_create_unique_index_and_are_idempotent(self):
        self.assertTrue(_has_unique_absolute_path_index(self.engine))
        self.assertEqual(database.migrate_items_absolute_path_unique(self.engine), "present")
        database.migrate_folder_aliases(self.engine)
        self.assertEqual(database.migrate_items_absolute_path_unique(self.engine), "present")
        self.assertTrue(_has_unique_absolute_path_index(self.engine))

    def test_old_schema_databases_get_the_unique_index_back(self):
        for kind in ("plain", "missing"):
            with self.subTest(kind=kind):
                self.set_absolute_path_index(kind)
                database.migrate_folder_aliases(self.engine)
                self.assertEqual(database.migrate_items_absolute_path_unique(self.engine), "restored")
                self.assertTrue(_has_unique_absolute_path_index(self.engine))

    def test_folder_alias_migration_never_drops_a_unique_index(self):
        self.set_absolute_path_index("unique")
        database.migrate_folder_aliases(self.engine)
        self.assertTrue(_has_unique_absolute_path_index(self.engine))


class TestAbsolutePathUniqueIndexWithDuplicates(GaiaTestCase):
    def test_duplicate_paths_are_logged_and_left_untouched(self):
        # Simulate a legacy database whose unique index was dropped before duplicates appeared.
        with self.engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_items_absolute_path"))
            conn.execute(text("CREATE INDEX ix_items_absolute_path ON items (absolute_path)"))
        shared = self.write_audio(self.temp_path / "shared", "Same.wav")
        second = vaults.create_vault(self.db, "Second", None, None, "quick")
        for vault_id in (self.vault.id, second.id):
            crud.create_item(
                self.db,
                schemas.AudioItemCreate(
                    absolute_path=str(shared.resolve()),
                    vault_id=vault_id,
                    storage_mode="external_reference",
                ),
            )
        self.db.commit()
        before = self.db.query(models.Item).count()
        with self.assertLogs("gaia.database", level="WARNING") as logs:
            status = database.migrate_items_absolute_path_unique(self.engine)
        self.assertEqual(status, "skipped_duplicates")
        self.assertIn("duplicated path", "\n".join(logs.output))
        self.assertFalse(_has_unique_absolute_path_index(self.engine))
        self.db.expire_all()
        self.assertEqual(self.db.query(models.Item).count(), before)


class TestCrossVaultReferenceConflict(GaiaTestCase):
    def test_reference_into_another_vault_is_a_conflict_not_a_duplicate(self):
        self.db.commit()
        self.assertTrue(_has_unique_absolute_path_index(self.engine))
        self.assertEqual(database.migrate_items_absolute_path_unique(self.engine), "present")
        ext = self.write_audio(self.temp_path / "external", "Export.wav")
        source = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext.resolve()),
                vault_id=self.vault.id,
                storage_mode="external_reference",
            ),
        )
        second = vaults.create_vault(self.db, "Second Vault", None, None, "quick")
        with self.assertRaises(crud.ConflictError):
            vaults.place_items_in_vault(self.db, second.id, [source.id], mode="reference")
        self.db.rollback()
        self.assertEqual(
            self.db.query(models.Item).filter(models.Item.absolute_path == str(ext.resolve())).count(), 1
        )

        # Even if the UNIQUE index is absent, vaults.place_items_in_vault still rejects with ConflictError.
        with self.engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_items_absolute_path"))
        with self.assertRaises(crud.ConflictError):
            vaults.place_items_in_vault(self.db, second.id, [source.id], mode="reference")
        self.db.rollback()
        self.assertEqual(
            self.db.query(models.Item).filter(models.Item.absolute_path == str(ext.resolve())).count(), 1
        )


class TestFolderAliasMigrationRunsOnce(_TempSchemaTestCase):
    def _run_traced(self) -> list[str]:
        statements: list[str] = []
        raw = self.engine.raw_connection()
        try:
            driver = raw.driver_connection
            driver.set_trace_callback(statements.append)
            try:
                database._ensure_folder_aliases_raw(raw)
                raw.commit()
            finally:
                driver.set_trace_callback(None)
        finally:
            raw.close()
        return statements

    def test_heavy_link_upgrade_runs_once_per_database(self):
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO vaults (name, preset, rules_json, storage_key, custom_layout, preview, is_portable, is_permanent, portable_rev) "
                    "VALUES ('Default', 'general', '{}', 'default', 'root', 'quick', 0, 1, 0)"
                )
            )
            vid = conn.execute(text("SELECT id FROM vaults WHERE storage_key = 'default'")).scalar()
            conn.execute(
                text(
                    "INSERT INTO items (absolute_path, vault_id, storage_mode, availability, metadata_json, type) "
                    "VALUES ('/tmp/folder', :vid, 'external_reference', 'ready', '{}', 'folder'), "
                    "('/tmp/track.wav', :vid, 'external_reference', 'ready', '{}', 'track')"
                ),
                {"vid": vid},
            )
            fid = conn.execute(text("SELECT id FROM items WHERE type = 'folder'")).scalar()
            tid = conn.execute(text("SELECT id FROM items WHERE type = 'track'")).scalar()
            conn.execute(
                text(
                    "INSERT INTO item_references (context_id, from_item_id, to_item_id, relation_kind, is_master, metadata_json, created_at, updated_at) "
                    "VALUES (:fid, :fid, :tid, 'use', 0, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"fid": fid, "tid": tid},
            )

        first = self._run_traced()
        second = self._run_traced()
        updates = lambda stmts: [s for s in stmts if "UPDATE item_references" in s]
        self.assertEqual(len(updates(first)), 1)
        self.assertEqual(updates(second), [])
        with self.engine.connect() as conn:
            marker = conn.execute(
                text("SELECT value FROM library_meta WHERE key = :k"),
                {"k": database.FOLDER_ALIAS_MIGRATION_MARKER},
            ).scalar()
            kind = conn.execute(
                text("SELECT relation_kind FROM item_references WHERE context_id = :fid AND to_item_id = :tid"),
                {"fid": fid, "tid": tid},
            ).scalar()
        self.assertEqual(marker, "1")
        self.assertEqual(kind, "alias")

    def test_catalog_acceleration_does_not_run_the_alias_migration(self):
        raw = self.engine.raw_connection()
        try:
            with mock.patch.object(database, "_ensure_folder_aliases_raw") as patched:
                database.ensure_catalog_acceleration_raw(raw)
            patched.assert_not_called()
        finally:
            raw.close()


class TestTrashRestoreAliasDedup(GaiaTestCase):
    def test_restore_skips_alias_links_that_already_exist(self):
        demos = project_service.create_folder(self.db, "Demos", vault_id=self.vault.id)
        ext = self.write_audio(self.temp_path / "external", "Mix.wav")
        item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext.resolve()),
                vault_id=self.vault.id,
                storage_mode="external_reference",
            ),
        )
        project_service.place_items(self.db, demos.id, [item.id], "reference")

        def alias_query():
            return self.db.query(models.ItemReference).filter(
                models.ItemReference.context_id == demos.id,
                models.ItemReference.to_item_id == item.id,
                models.ItemReference.relation_kind == "link",
                models.ItemReference.visible_in_folder.is_(True),
            )

        self.assertEqual(alias_query().count(), 1)
        self.assertFalse(trash_service._restore_alias_link(self.db, demos.id, item.id, set()))
        self.db.flush()
        self.assertEqual(alias_query().count(), 1)

        alias_query().delete(synchronize_session=False)
        self.db.flush()
        pairs: set[tuple[int, int]] = set()
        self.assertTrue(trash_service._restore_alias_link(self.db, demos.id, item.id, pairs))
        self.assertFalse(trash_service._restore_alias_link(self.db, demos.id, item.id, pairs))
        self.db.flush()
        self.assertEqual(alias_query().count(), 1)

    def test_restore_trash_entry_skips_existing_and_duplicate_alias_links(self):
        demos = project_service.create_folder(self.db, "Demos", vault_id=self.vault.id)
        ext = self.write_audio(self.temp_path / "external", "Stems.wav")
        item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext.resolve()),
                vault_id=self.vault.id,
                storage_mode="external_reference",
            ),
        )
        project_service.place_items(self.db, demos.id, [item.id], "reference")
        trashed = trash_service.trash_items(self.db, [item.id], record_history=False)
        trash_id = trashed["entries"][0]["id"]

        entry = self.db.query(models.TrashEntry).filter(models.TrashEntry.id == trash_id).one()
        snapshot = json.loads(entry.snapshot_json)
        snapshot["items"][0]["alias_folder_ids"] = [demos.id, demos.id]
        entry.snapshot_json = json.dumps(snapshot)
        self.db.commit()

        restored = trash_service.restore_trash_entry(self.db, trash_id, record_history=False)
        restored_id = restored["restored_item_id"]
        refs = (
            self.db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == demos.id,
                models.ItemReference.to_item_id == restored_id,
                models.ItemReference.relation_kind == "link",
                models.ItemReference.visible_in_folder.is_(True),
            )
            .all()
        )
        self.assertEqual(len(refs), 1)


class TestGaiaMainImportIsolation(unittest.TestCase):
    def test_importing_gaia_main_has_no_db_or_filesystem_side_effects_and_lifespan_initializes_once(self):
        with tempfile.TemporaryDirectory(prefix="gaia-import-check-") as td:
            sandbox = Path(td).resolve()
            db_file = sandbox / "gaia.db"
            asset_store = sandbox / "assets"
            gaia_home = sandbox / ".gaia"

            env = os.environ.copy()
            env[database.TESTING_ENV_FLAG] = "1"
            env["GAIA_DATABASE_URL"] = "sqlite:///" + db_file.as_posix()
            env["GAIA_ASSET_STORE"] = str(asset_store)
            env["GAIA_HOME"] = str(gaia_home)

            script = (
                "import asyncio, json\n"
                "from pathlib import Path\n"
                "import gaia.main as m\n"
                f"db_file = Path({str(db_file)!r})\n"
                f"asset_store = Path({str(asset_store)!r})\n"
                f"gaia_home = Path({str(gaia_home)!r})\n"
                "after_import = {\n"
                "    'db_exists': db_file.exists(),\n"
                "    'assets_exists': asset_store.exists(),\n"
                "    'home_exists': gaia_home.exists(),\n"
                "}\n"
                "async def run_lifespan():\n"
                "    async with m.lifespan(m.app):\n"
                "        first_again = m.initialize_gaia()\n"
                "    async with m.lifespan(m.app):\n"
                "        second_again = m.initialize_gaia()\n"
                "    return first_again, second_again\n"
                "first_again, second_again = asyncio.run(run_lifespan())\n"
                "after_lifespan = {\n"
                "    'db_exists': db_file.exists(),\n"
                "    'assets_exists': asset_store.exists(),\n"
                "    'profiles_exists': (gaia_home / 'profiles').is_dir(),\n"
                "    'irs_exists': (gaia_home / 'irs').is_dir(),\n"
                "    'first_reinit': first_again,\n"
                "    'second_reinit': second_again,\n"
                "}\n"
                "print(json.dumps({'after_import': after_import, 'after_lifespan': after_lifespan}))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(
                payload["after_import"],
                {"db_exists": False, "assets_exists": False, "home_exists": False},
                "Importing gaia.main must not create DB or filesystem artifacts",
            )
            self.assertTrue(payload["after_lifespan"]["db_exists"])
            self.assertTrue(payload["after_lifespan"]["assets_exists"])
            self.assertTrue(payload["after_lifespan"]["profiles_exists"])
            self.assertTrue(payload["after_lifespan"]["irs_exists"])
            self.assertFalse(payload["after_lifespan"]["first_reinit"])
            self.assertFalse(payload["after_lifespan"]["second_reinit"])


class TestNamedSuiteCoverage(unittest.TestCase):
    def test_every_test_file_belongs_to_a_named_suite(self):
        from tests import run as test_runner

        unassigned, nonexistent = test_runner.validate_suite_coverage()
        self.assertEqual(
            unassigned,
            [],
            f"Test file(s) not assigned to any named suite in tests/run.py: {unassigned}",
        )
        self.assertEqual(
            nonexistent,
            [],
            f"Named suite(s) in tests/run.py reference nonexistent file(s): {nonexistent}",
        )


if __name__ == "__main__":
    unittest.main()

