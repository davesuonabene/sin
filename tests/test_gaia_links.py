"""Comprehensive regression tests for GAIA's Unified Link Model."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import contextlib
import csv
import inspect
import io
import json
import os
from pathlib import Path
import re
import typing
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text

from gaia import (
    catalog,
    crud,
    database,
    disk_guard,
    history_service,
    link_kinds,
    link_matcher,
    link_service,
    main,
    mirrors,
    models,
    profiles,
    project_manifest,
    project_service,
    reference_service,
    schemas,
    trash_service,
    vaults,
)
from gaia.cli import main as gaia_cli_main
from gaia.cli import selectors as cli_selectors
from gaia.cli.client import EXIT_NOT_FOUND, EXIT_VALIDATION, GaiaCliError, GaiaClient
from gaia.editor.engines import simple_media, sin_engine
from gaia.routers import items as items_router, projects as projects_router
from tests.support import GaiaTestCase
from tests.test_gaia_agent_api import AsgiClient


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        st = p.stat()
        snap[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_size if p.is_file() else -1)
    return snap


class TestCanonicalKindsAndGrepGuard(unittest.TestCase):
    def test_canonical_kinds_align_across_modules(self):
        self.assertEqual(link_kinds.LINK_KINDS, reference_service.RELATION_KINDS)
        self.assertEqual(link_kinds.LINK_KINDS, profiles._RELATION_KINDS)
        schema_args = set(typing.get_args(schemas.ReferenceKind))
        self.assertEqual(schema_args, set(link_kinds.ALL_ACCEPTED_KINDS))

    def test_legacy_values_normalize_with_expected_defaults(self):
        self.assertEqual(link_kinds.normalize_relation_kind("alias"), "link")
        self.assertEqual(link_kinds.normalize_relation_kind("derived"), "link")
        self.assertEqual(link_kinds.normalize_relation_kind("LINK"), "link")
        with self.assertRaises(ValueError):
            link_kinds.normalize_relation_kind("bogus_kind")

        k1, v1, a1 = link_kinds.normalize_kind_and_defaults("alias")
        self.assertEqual((k1, v1, a1), ("link", True, {}))

        k2, v2, a2 = link_kinds.normalize_kind_and_defaults("derived")
        self.assertEqual((k2, v2, a2), ("link", False, {"role": "derived"}))

        k3, v3, _ = link_kinds.normalize_kind_and_defaults("version")
        self.assertEqual((k3, v3), ("version", False))

        req = schemas.ProjectReferenceCreate(from_item_id=1, to_item_id=2, relation_kind="derived")
        self.assertEqual(req.relation_kind, "link")
        self.assertFalse(req.visible_in_folder)
        self.assertEqual(req.attributes.get("role"), "derived")

    def test_no_stray_relation_kind_literal_comparisons_in_gaia(self):
        gaia_root = Path(__file__).resolve().parents[1] / "gaia"
        excluded = {
            gaia_root / "link_kinds.py",
            gaia_root / "database.py",
        }
        pattern = re.compile(r"""relation_kind\s*[!=]=\s*['"](?:alias|derived)['"]""")
        sql_pattern = re.compile(r"""relation_kind\s*(?:=|!=|IN)\s*['"](?:alias|derived)['"]""", re.IGNORECASE)
        offenders: list[str] = []
        for py_file in sorted(gaia_root.rglob("*.py")):
            if py_file in excluded:
                continue
            text_content = py_file.read_text(encoding="utf-8")
            for idx, line in enumerate(text_content.splitlines(), start=1):
                if pattern.search(line) or sql_pattern.search(line):
                    offenders.append(f"{py_file.relative_to(gaia_root)}:{idx}: {line.strip()}")
        self.assertEqual(offenders, [], f"Stray relation_kind literal comparisons found: {offenders}")


class TestUnifiedLinksMigration(GaiaTestCase):
    def _build_legacy_db(self, db_path: Path, *, with_duplicates: bool = False):
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        self.addCleanup(eng.dispose)
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE vaults (id INTEGER PRIMARY KEY, name TEXT, preset TEXT, rules_json TEXT, storage_key TEXT, custom_layout TEXT, preview TEXT, is_portable BOOLEAN, is_permanent BOOLEAN, portable_rev INTEGER)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE items (id INTEGER PRIMARY KEY, absolute_path TEXT UNIQUE NOT NULL, vault_id INTEGER NOT NULL, parent_id INTEGER, storage_mode TEXT NOT NULL DEFAULT 'managed', availability TEXT NOT NULL DEFAULT 'ready', metadata_json TEXT NOT NULL DEFAULT '{}', type TEXT)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE item_references (
                        id INTEGER PRIMARY KEY,
                        context_id INTEGER NOT NULL,
                        from_item_id INTEGER NOT NULL,
                        to_item_id INTEGER NOT NULL,
                        relation_kind TEXT NOT NULL DEFAULT 'use',
                        stage_name TEXT,
                        revision_label TEXT,
                        is_master BOOLEAN NOT NULL DEFAULT 0,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            conn.execute(
                text(
                    "INSERT INTO vaults (id, name, preset, rules_json, storage_key, custom_layout, preview, is_portable, is_permanent, portable_rev) "
                    "VALUES (1, 'Default', 'general', '{}', 'default', 'root', 'quick', 0, 1, 0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO items (id, absolute_path, vault_id, type) VALUES "
                    "(1, '/tmp/f1', 1, 'folder'), "
                    "(2, '/tmp/p1', 1, 'project'), "
                    "(3, '/tmp/a1.wav', 1, 'audio'), "
                    "(4, '/tmp/a2.wav', 1, 'audio'), "
                    "(5, '/tmp/a3.wav', 1, 'audio')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO item_references (id, context_id, from_item_id, to_item_id, relation_kind, metadata_json) VALUES "
                    "(10, 1, 1, 3, 'alias', '{}'), "
                    "(11, 2, 3, 4, 'derived', '{\"stage\":\"edit\"}'), "
                    "(12, 2, 3, 5, 'derived', ''), "
                    "(13, 2, 2, 3, 'use', '{}')"
                )
            )
            if with_duplicates:
                conn.execute(
                    text(
                        "INSERT INTO item_references (id, context_id, from_item_id, to_item_id, relation_kind, metadata_json) VALUES "
                        "(14, 1, 1, 3, 'alias', '{}')"
                    )
                )
        return eng

    def test_migration_upgrades_alias_and_derived_idempotently(self):
        eng = self._build_legacy_db(self.temp_path / "legacy.db")
        database.migrate_unified_links(eng)
        database.migrate_unified_links(eng)

        with eng.connect() as conn:
            marker = conn.execute(
                text("SELECT value FROM library_meta WHERE key = :k"),
                {"k": database.UNIFIED_LINKS_MIGRATION_MARKER},
            ).scalar()
            self.assertEqual(marker, "1")

            rows = {
                int(r[0]): (r[1], int(r[2]), json.loads(r[3]))
                for r in conn.execute(
                    text("SELECT id, relation_kind, visible_in_folder, metadata_json FROM item_references")
                ).fetchall()
            }
            self.assertEqual(rows[10], ("link", 1, {}))
            self.assertEqual(rows[11], ("link", 0, {"stage": "edit", "role": "derived"}))
            self.assertEqual(rows[12], ("link", 0, {"role": "derived"}))
            self.assertEqual(rows[13], ("use", 0, {}))

            idx_names = {r[1] for r in conn.execute(text("PRAGMA index_list('item_references')")).fetchall()}
            self.assertIn("ix_item_references_membership_lookup", idx_names)
            self.assertIn("uq_item_references_ctx_from_to_kind", idx_names)

    def test_migration_with_duplicates_skips_unique_index_without_data_loss(self):
        eng = self._build_legacy_db(self.temp_path / "legacy_dup.db", with_duplicates=True)
        with self.assertLogs(database.logger, level="WARNING"):
            database.migrate_unified_links(eng)

        with eng.connect() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM item_references")).scalar()
            self.assertEqual(count, 5)
            idx_names = {r[1] for r in conn.execute(text("PRAGMA index_list('item_references')")).fetchall()}
            self.assertNotIn("uq_item_references_ctx_from_to_kind", idx_names)

    def test_migration_on_fresh_db_is_safe(self):
        fresh_eng = create_engine(f"sqlite:///{self.temp_path / 'fresh.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(fresh_eng.dispose)
        models.Base.metadata.create_all(bind=fresh_eng)
        database.migrate_unified_links(fresh_eng)
        database.migrate_unified_links(fresh_eng)
        with fresh_eng.connect() as conn:
            marker = conn.execute(
                text("SELECT value FROM library_meta WHERE key = :k"),
                {"k": database.UNIFIED_LINKS_MIGRATION_MARKER},
            ).scalar()
            self.assertEqual(marker, "1")

    def test_migration_is_atomic_on_failure_after_alter(self):
        eng = self._build_legacy_db(self.temp_path / "atomic_fail.db")

        def _failing_updates(cur):
            cur.execute(
                "UPDATE item_references SET relation_kind = 'link', visible_in_folder = 1 WHERE relation_kind = 'alias'"
            )
            raise RuntimeError("injected failure after ALTER")

        with patch.object(database, "_apply_unified_links_updates", side_effect=_failing_updates):
            with self.assertRaises(RuntimeError):
                database.migrate_unified_links(eng)

        with eng.connect() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info('item_references')")).fetchall()}
            self.assertNotIn("visible_in_folder", cols)
            idx_names = {r[1] for r in conn.execute(text("PRAGMA index_list('item_references')")).fetchall()}
            self.assertNotIn("ix_item_references_membership_lookup", idx_names)
            self.assertNotIn("uq_item_references_ctx_from_to_kind", idx_names)
            tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
            if "library_meta" in tables:
                marker = conn.execute(
                    text("SELECT value FROM library_meta WHERE key = :k"),
                    {"k": database.UNIFIED_LINKS_MIGRATION_MARKER},
                ).scalar()
                self.assertIsNone(marker)
            kinds = {
                int(r[0]): r[1]
                for r in conn.execute(text("SELECT id, relation_kind FROM item_references")).fetchall()
            }
            self.assertEqual(kinds[10], "alias")
            self.assertEqual(kinds[11], "derived")
            self.assertEqual(kinds[12], "derived")
            self.assertEqual(kinds[13], "use")

        # Subsequent normal run completes cleanly and remains idempotent
        database.migrate_unified_links(eng)
        database.migrate_unified_links(eng)
        with eng.connect() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info('item_references')")).fetchall()}
            self.assertIn("visible_in_folder", cols)
            marker = conn.execute(
                text("SELECT value FROM library_meta WHERE key = :k"),
                {"k": database.UNIFIED_LINKS_MIGRATION_MARKER},
            ).scalar()
            self.assertEqual(marker, "1")


class TestUnifiedLinksBehavior(GaiaTestCase):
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
        self.asgi_client = AsgiClient(main.app)

    def _make_external_audio(self, subdir: str, name: str, *, parent_id: int | None = None) -> models.Item:
        p = self.write_audio(self.temp_path / "ext" / subdir, name)
        return crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(p.resolve()),
                vault_id=self.vault.id,
                parent_id=parent_id,
                type="track",
                size_bytes=p.stat().st_size,
                storage_mode="external_reference",
            ),
        )

    def test_visible_vs_hidden_links_in_catalog_query_and_tree(self):
        folder = project_service.create_folder(self.db, "Showcase", vault_id=self.vault.id)
        vis_item = self._make_external_audio("vis", "Visible.wav")
        hid_item = self._make_external_audio("hid", "Hidden.wav")

        link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=vis_item.id,
                    kind="link",
                    visible_in_folder=True,
                    role="export",
                ),
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=hid_item.id,
                    kind="link",
                    visible_in_folder=False,
                    role="derived",
                ),
            ],
        )

        res = catalog.query_catalog(self.db, parent_id=folder.id)
        self.assertEqual(res["total"], 1)
        row = res["items"][0]
        self.assertEqual(row["id"], vis_item.id)
        self.assertTrue(row["is_alias"])
        self.assertTrue(row["is_link"])
        self.assertEqual(row["link_role"], "export")
        self.assertEqual(row["alias_folder_id"], folder.id)

        tree = catalog.build_catalog_tree(self.db, root_item_id=folder.id)
        node = tree["root"]
        self.assertEqual(node["direct_items"], 1)
        self.assertEqual(node["direct_aliases"], 1)

    def test_context_rule_and_idempotency(self):
        src_folder = project_service.create_folder(self.db, "AbletonProj", vault_id=self.vault.id)
        other_folder = project_service.create_folder(self.db, "Exports", vault_id=self.vault.id)
        file_in_src = self._make_external_audio("src", "Take.wav", parent_id=src_folder.id)
        file_orphan = self._make_external_audio("orphan", "Orphan.wav", parent_id=None)
        file_target = self._make_external_audio("target", "Bounce.wav", parent_id=other_folder.id)

        # folder -> file => context = folder
        r1 = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=src_folder.id, to_item_id=file_target.id)],
        )
        self.assertEqual(r1["references"][0]["context_id"], src_folder.id)

        # file -> folder => context = file's parent
        r2 = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=file_in_src.id, to_item_id=other_folder.id, kind="link", visible_in_folder=False)],
        )
        self.assertEqual(r2["references"][0]["context_id"], src_folder.id)

        # file -> file => context = from's parent
        r3 = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=file_in_src.id, to_item_id=file_target.id, kind="version", revision_label="2")],
        )
        self.assertEqual(r3["references"][0]["context_id"], src_folder.id)
        self.assertFalse(r3["references"][0]["visible_in_folder"])

        # file without parent rejected unless explicit context_id passed
        with self.assertRaises(reference_service.ReferenceError):
            link_service.create_links(
                self.db,
                [schemas.LinkCreateItem(from_item_id=file_orphan.id, to_item_id=file_target.id)],
            )
        r4 = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=file_orphan.id, to_item_id=file_target.id, context_id=other_folder.id)],
        )
        self.assertEqual(r4["references"][0]["context_id"], other_folder.id)

        # self-link rejected
        with self.assertRaises(reference_service.ReferenceError):
            link_service.create_links(
                self.db,
                [schemas.LinkCreateItem(from_item_id=file_target.id, to_item_id=file_target.id)],
            )

        # duplicate hidden->visible upgrades and reports updated_reference_ids
        hid = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=other_folder.id, to_item_id=file_orphan.id, visible_in_folder=False)],
        )
        hid_id = hid["created_reference_ids"][0]
        up = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=other_folder.id, to_item_id=file_orphan.id, visible_in_folder=True)],
        )
        self.assertEqual(up["updated_reference_ids"], [hid_id])
        self.assertEqual(up["created_reference_ids"], [])
        idem = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=other_folder.id, to_item_id=file_orphan.id, visible_in_folder=True)],
        )
        self.assertEqual(idem["existing_reference_ids"], [hid_id])

    def test_place_items_preserves_other_kinds_and_unreference_only_removes_visible_links(self):
        folder = project_service.create_folder(self.db, "Curated", vault_id=self.vault.id)
        item = self._make_external_audio("cur", "Song.wav")

        # Existing version link in same folder context must NOT be rewritten by place_items
        ver = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=folder.id, to_item_id=item.id, kind="version", revision_label="2")],
        )
        ver_id = ver["created_reference_ids"][0]

        res1 = project_service.place_items(self.db, folder.id, [item.id], mode="reference")
        self.assertEqual(len(res1["created_reference_ids"]), 1)
        link_id = res1["created_reference_ids"][0]
        self.assertNotEqual(link_id, ver_id)

        # Version row still intact
        ver_row = self.db.query(models.ItemReference).filter(models.ItemReference.id == ver_id).one()
        self.assertEqual(ver_row.relation_kind, "version")

        # Repeated place_items is idempotent
        res2 = project_service.place_items(self.db, folder.id, [item.id], mode="reference")
        self.assertEqual(res2["created_reference_ids"], [])
        self.assertEqual(res2["skipped_item_ids"], [item.id])

        # Also add a hidden link to another item; default unreference leaves hidden link & version intact
        item2 = self._make_external_audio("cur", "Hidden.wav")
        hid = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=folder.id, to_item_id=item2.id, kind="link", visible_in_folder=False)],
        )
        hid_id = hid["created_reference_ids"][0]

        unref_res = project_service.unreference_items(self.db, folder.id, [item.id, item2.id])
        self.assertEqual(unref_res["removed_reference_ids"], [link_id])
        self.assertIsNotNone(self.db.query(models.ItemReference).filter(models.ItemReference.id == ver_id).first())
        self.assertIsNotNone(self.db.query(models.ItemReference).filter(models.ItemReference.id == hid_id).first())

        # Explicit kinds=["version"] removes version
        unref_ver = project_service.unreference_items(self.db, folder.id, [item.id], kinds=["version"])
        self.assertEqual(unref_ver["removed_reference_ids"], [ver_id])

    def test_delete_trash_restore_legacy_snapshot_and_undo_preserve_exact_links(self):
        folder = project_service.create_folder(self.db, "Bin", vault_id=self.vault.id)
        item = self._make_external_audio("tr", "TrackA.wav")

        created = link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=item.id,
                    kind="link",
                    visible_in_folder=True,
                    role="export",
                    revision_label="3",
                ),
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=item.id,
                    kind="version",
                    revision_label="4",
                ),
            ],
        )
        self.assertEqual(len(created["created_reference_ids"]), 2)

        # Undo link creation removes both, then redo via unlink/restore works
        hist_link = (
            self.db.query(models.VaultHistory)
            .filter(models.VaultHistory.op == "link")
            .order_by(models.VaultHistory.id.desc())
            .first()
        )
        history_service.undo_op(self.db, hist_link.id)
        self.assertEqual(self.db.query(models.ItemReference).count(), 0)

        # Recreate and delete via unlink -> undo restores exact attributes/role/revision_label
        created2 = link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=item.id,
                    kind="link",
                    visible_in_folder=True,
                    role="export",
                    revision_label="3",
                ),
                schemas.LinkCreateItem(
                    from_item_id=folder.id,
                    to_item_id=item.id,
                    kind="version",
                    revision_label="4",
                ),
            ],
        )
        link_service.delete_links(self.db, created2["created_reference_ids"])
        self.assertEqual(self.db.query(models.ItemReference).count(), 0)
        hist_unlink = (
            self.db.query(models.VaultHistory)
            .filter(models.VaultHistory.op == "unlink")
            .order_by(models.VaultHistory.id.desc())
            .first()
        )
        history_service.undo_op(self.db, hist_unlink.id)
        restored_refs = self.db.query(models.ItemReference).order_by(models.ItemReference.relation_kind.asc()).all()
        self.assertEqual(len(restored_refs), 2)
        self.assertEqual(restored_refs[0].relation_kind, "link")
        self.assertTrue(restored_refs[0].visible_in_folder)
        self.assertEqual(restored_refs[0].attributes.get("role"), "export")
        self.assertEqual(restored_refs[0].revision_label, "3")
        self.assertEqual(restored_refs[1].relation_kind, "version")
        self.assertEqual(restored_refs[1].revision_label, "4")

        # Trash item with both link + version rows succeeds (non-blocking) & restore recreates exact rows
        trashed = trash_service.trash_items(self.db, [item.id], record_history=False)
        trash_id = trashed["entries"][0]["id"]
        self.assertEqual(self.db.query(models.ItemReference).count(), 0)

        restored = trash_service.restore_trash_entry(self.db, trash_id, record_history=False)
        restored_id = restored["restored_item_id"]
        refs_after = (
            self.db.query(models.ItemReference)
            .filter(models.ItemReference.to_item_id == restored_id)
            .order_by(models.ItemReference.relation_kind.asc())
            .all()
        )
        self.assertEqual(len(refs_after), 2)
        self.assertEqual(refs_after[0].attributes.get("role"), "export")
        self.assertEqual(refs_after[1].relation_kind, "version")

        # Old-format trash snapshot with only alias_folder_ids still restores as visible link
        trashed2 = trash_service.trash_items(self.db, [restored_id], record_history=False)
        t2_id = trashed2["entries"][0]["id"]
        entry = self.db.query(models.TrashEntry).filter(models.TrashEntry.id == t2_id).one()
        snap = json.loads(entry.snapshot_json)
        snap.pop("links", None)
        snap["items"][0]["alias_folder_ids"] = [folder.id]
        entry.snapshot_json = json.dumps(snap)
        self.db.commit()

        restored2 = trash_service.restore_trash_entry(self.db, t2_id, record_history=False)
        legacy_ref = (
            self.db.query(models.ItemReference)
            .filter(models.ItemReference.to_item_id == restored2["restored_item_id"])
            .one()
        )
        self.assertEqual(legacy_ref.relation_kind, "link")
        self.assertTrue(legacy_ref.visible_in_folder)

        # Direct delete also succeeds with link + version rows
        link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=folder.id, to_item_id=restored2["restored_item_id"], kind="version")],
        )
        crud.delete_item(self.db, restored2["restored_item_id"])
        self.assertIsNone(crud.get_item(self.db, restored2["restored_item_id"]))

    def test_post_project_references_on_plain_folder_succeeds_without_manifest(self):
        plain_folder = project_service.create_folder(self.db, "Plain", vault_id=self.vault.id)
        item = self._make_external_audio("plain", "Loop.wav")
        ref = projects_router.create_project_reference(
            plain_folder.id,
            schemas.ProjectReferenceCreate(
                from_item_id=plain_folder.id,
                to_item_id=item.id,
                relation_kind="link",
                visible_in_folder=True,
            ),
            self.db,
        )
        self.assertEqual(ref.context_id, plain_folder.id)
        self.assertEqual(ref.relation_kind, "link")
        self.assertFalse((Path(plain_folder.absolute_path) / "project.json").exists())

    def test_mirror_vault_writes_nothing_to_disk_and_guards_manifest_and_derived(self):
        mirror_src = self.temp_path / "MirrorStudio"
        als_dir = mirror_src / "SongOne Project"
        exp_dir = mirror_src / "Exports"
        als_dir.mkdir(parents=True, exist_ok=True)
        exp_dir.mkdir(parents=True, exist_ok=True)
        (als_dir / "SongOne.als").write_bytes(b"ALS")
        exp_wav = self.write_audio(exp_dir, "SongOne.wav")

        mv = vaults.create_vault(self.db, "StudioRef", "Mirror reference vault")
        mirror = mirrors.create_mirror(
            self.db,
            mv.id,
            schemas.VaultMirrorCreate(source_path=str(mirror_src), mode="reference_1to1"),
        )
        mirrors.sync_mirror(self.db, mirror)
        self.db.commit()

        proj_folder = (
            self.db.query(models.FolderItem)
            .filter(models.FolderItem.vault_id == mv.id, models.FolderItem.title == "SongOne Project")
            .one()
        )
        exp_item = (
            self.db.query(models.Item)
            .filter(models.Item.vault_id == mv.id, models.Item.absolute_path == str(exp_wav.resolve()))
            .one()
        )

        before_snap = _snapshot_tree(mirror_src)
        created = link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=proj_folder.id,
                    to_item_id=exp_item.id,
                    kind="link",
                    visible_in_folder=True,
                    role="export",
                ),
                schemas.LinkCreateItem(
                    from_item_id=proj_folder.id,
                    to_item_id=exp_item.id,
                    kind="version",
                    revision_label="2",
                ),
            ],
        )
        link_service.delete_links(self.db, created["created_reference_ids"])
        after_snap = _snapshot_tree(mirror_src)
        self.assertEqual(before_snap, after_snap)

        # Manifest atomic write inside mirror raises MirrorWriteError
        with self.assertRaises(disk_guard.MirrorWriteError):
            project_manifest._atomic_write(als_dir / "project.json", {"test": 1}, db=self.db)

        # Sync project manifest on a ProjectItem pointing inside mirror raises MirrorWriteError
        ext_proj_dir = mirror_src / "ExtProjInMirror"
        ext_proj = models.ProjectItem(
            absolute_path=str(ext_proj_dir.resolve()),
            vault_id=mv.id,
            title="ExtProjInMirror",
            source_kind="folder",
            storage_mode="external_reference",
            project_kind="audio",
            editor_engine="sin",
        )
        self.db.add(ext_proj)
        self.db.commit()
        with self.assertRaises(disk_guard.MirrorWriteError):
            project_manifest.sync_project_manifest(self.db, ext_proj.id)

        # register_derived_path into mirror destination raises MirrorWriteError
        outside_audio = self.write_audio(self.temp_path / "renders", "Out.wav")
        with self.assertRaises(disk_guard.MirrorWriteError):
            project_service.register_derived_path(
                self.db,
                ext_proj.id,
                schemas.ProjectDerivedPathRequest(
                    source_path=str(outside_audio),
                    from_item_id=exp_item.id,
                    relation_kind="derived",
                ),
            )


class TestLinkMatcherAndCli(GaiaTestCase):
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
            return resp.json() if resp.content else {}

        patcher = patch.object(GaiaClient, "request", _patched_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gaia_cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_pure_link_matcher_rules_and_ambiguity(self):
        cands = [
            link_matcher.SourceCandidate(10, "/s/Song Project", "Song Project", ("Song.als",)),
            link_matcher.SourceCandidate(11, "/s/Mon Chéri Project", "Mon Chéri Project", ("mc_live.als",)),
            link_matcher.SourceCandidate(12, "/s/Rici Project", "Rici Project", ("riciclette.als",)),
            link_matcher.SourceCandidate(13, "/s/DupOne", "Dup", ("dup.als",)),
            link_matcher.SourceCandidate(14, "/s/DupTwo", "Dup", ("dup.als",)),
            link_matcher.SourceCandidate(15, "/exports/InsideExports", "InsideExports", ("InsideExports.als",)),
        ]
        exports = [
            link_matcher.ExportItem(100, "/exports/Song.mp3", "Song.mp3"),
            link_matcher.ExportItem(101, "/exports/mon cheri 4.mp3", "mon cheri 4.mp3"),
            link_matcher.ExportItem(102, "/exports/riciclette_beat.wav", "riciclette_beat.wav"),
            link_matcher.ExportItem(103, "/exports/song_vox_2.mp3", "song_vox_2.mp3"),
            link_matcher.ExportItem(104, "/exports/mc_live.wav", "mc_live.wav"),
            link_matcher.ExportItem(105, "/exports/dup.wav", "dup.wav"),
            link_matcher.ExportItem(106, "/exports/InsideExports.wav", "InsideExports.wav"),
            link_matcher.ExportItem(107, "/exports/Already.wav", "Already.wav"),
        ]
        cands.append(link_matcher.SourceCandidate(16, "/s/Already Project", "Already Project", ("Already.als",)))
        existing = [link_matcher.ExistingLink(16, 107, "link")]

        props = {
            p.export_id: p
            for p in link_matcher.propose_export_links(
                exports,
                cands,
                existing,
                exports_folder_id=99,
                exports_folder_path="/exports",
            )
        }
        self.assertEqual((props[100].status, props[100].source_folder_id, props[100].rule), ("unique", 10, "exact"))
        self.assertEqual(props[100].reason, "exact folder title")
        self.assertEqual(
            (props[101].status, props[101].source_folder_id, props[101].rule, props[101].revision_label),
            ("unique", 11, "version", "4"),
        )
        self.assertEqual(
            (props[102].status, props[102].source_folder_id, props[102].rule, props[102].role),
            ("unique", 12, "suffix", "beat"),
        )
        self.assertEqual(
            (props[103].status, props[103].source_folder_id, props[103].rule, props[103].role, props[103].revision_label),
            ("unique", 10, "suffix+version", "vox", "2"),
        )
        self.assertEqual((props[104].status, props[104].source_folder_id, props[104].rule), ("unique", 11, "als-name"))
        self.assertEqual(props[104].confidence, 0.75)
        self.assertEqual(props[104].reason, "als name differs from folder title")
        self.assertEqual(props[105].status, "ambiguous")
        self.assertEqual(len(props[105].candidates), 2)
        self.assertEqual(props[106].status, "unmatched")
        self.assertEqual(props[107].status, "already_linked")
        for prop in props.values():
            self.assertTrue(prop.reason, f"Missing reason on proposal {prop.export_id}")

    def test_cli_link_unlink_links_and_link_exports_dry_run_and_apply(self):
        studio = self.temp_path / "StudioWork"
        proj_a = studio / "Mon Cheri Project"
        proj_b = studio / "Riciclette Project"
        exp_dir = studio / "Exports"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)
        (proj_a / "Mon Cheri.als").write_bytes(b"ALS")
        (proj_b / "riciclette.als").write_bytes(b"ALS")
        exp_dir.mkdir(parents=True, exist_ok=True)
        exp1 = exp_dir / "mon cheri 4.mp3"
        exp1.write_bytes(b"ID3dummy")
        exp2 = self.write_audio(exp_dir, "riciclette_beat.wav")

        mirror = mirrors.create_mirror(
            self.db,
            self.vault.id,
            schemas.VaultMirrorCreate(source_path=str(studio), mode="reference_1to1", target_folder_path="Studio"),
        )
        mirrors.sync_mirror(self.db, mirror)
        self.db.commit()

        exp_folder = self.db.query(models.FolderItem).filter(models.FolderItem.title == "Exports").one()
        proj_a_folder = self.db.query(models.FolderItem).filter(models.FolderItem.title == "Mon Cheri Project").one()
        exp1_item = self.db.query(models.Item).filter(models.Item.absolute_path == str(exp1.resolve())).one()

        # Dry-run performs ZERO DB writes, ZERO history rows, ZERO filesystem writes
        disk_before = _snapshot_tree(studio)
        refs_before = self.db.query(models.ItemReference).count()
        hist_before = self.db.query(models.VaultHistory).count()
        csv_file = self.temp_path / "proposals.csv"

        code, out, err = self._run_cli(["link-exports", str(exp_folder.id), "--csv", str(csv_file), "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)["data"]
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["counts"]["unique"], 2)
        self.assertEqual(self.db.query(models.ItemReference).count(), refs_before)
        self.assertEqual(self.db.query(models.VaultHistory).count(), hist_before)
        self.assertEqual(_snapshot_tree(studio), disk_before)
        with open(csv_file, "r", encoding="utf-8") as fh:
            csv_rows = list(csv.DictReader(fh))
        self.assertEqual(len(csv_rows), 2)

        # --apply creates visible link rows with role='export' & revision_label
        code, out, err = self._run_cli(["link-exports", str(exp_folder.id), "--apply", "--json"])
        self.assertEqual(code, 0, err)
        apply_data = json.loads(out)["data"]
        self.assertEqual(apply_data["applied_created_count"], 2)
        self.assertEqual(_snapshot_tree(studio), disk_before)

        created_ref = (
            self.db.query(models.ItemReference)
            .filter(models.ItemReference.from_item_id == proj_a_folder.id, models.ItemReference.to_item_id == exp1_item.id)
            .one()
        )
        self.assertEqual(created_ref.relation_kind, "link")
        self.assertTrue(created_ref.visible_in_folder)
        self.assertEqual(created_ref.attributes.get("role"), "export")
        self.assertEqual(created_ref.revision_label, "4")

        # `gaia links` shows the link
        code, out, err = self._run_cli(["links", str(exp1_item.id)])
        self.assertEqual(code, 0, err)
        self.assertIn("Incoming", out)
        self.assertIn("export", out)

        # `gaia link` + `gaia unlink <from> <to> --kind`
        code, out, err = self._run_cli(["link", str(proj_a_folder.id), str(exp1_item.id), "--kind", "version", "--revision", "5"])
        self.assertEqual(code, 0, err)
        code, out, err = self._run_cli(["unlink", str(proj_a_folder.id), str(exp1_item.id), "--kind", "version"])
        self.assertEqual(code, 0, err)
        self.assertIn("removed 1 link", out)

        # `gaia unlink <ref_id>`
        code, out, err = self._run_cli(["unlink", str(created_ref.id)])
        self.assertEqual(code, 0, err)
        self.assertIn("removed 1 link", out)

    def test_exact_resolver_and_cli_over_1000_paging(self):
        store = vaults.vault_store(self.vault)
        sub = store / "BigDir"
        f = self.write_audio(sub, "Needle.wav")
        item = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(f.resolve()),
                vault_id=self.vault.id,
                storage_mode="managed",
            ),
        )
        # GET /items/resolve works by absolute path and vault:/relative path
        resolved_abs = link_service.resolve_item_by_path(self.db, path=str(f.resolve()))
        self.assertEqual(resolved_abs["id"], item.id)
        resolved_rel = link_service.resolve_item_by_path(
            self.db, path=f"{self.vault.storage_key}:/BigDir/Needle.wav"
        )
        self.assertEqual(resolved_rel["id"], item.id)

        # Mock client returning 2 pages (1000 + 250) to verify selectors.resolve_item pages past 1000
        page1 = [{"id": i, "title": "SameName", "relative_path": f"FolderA/item_{i}.wav", "path": f"/x/FolderA/item_{i}.wav", "type": "audio"} for i in range(1, 1001)]
        page2 = [{"id": i, "title": "SameName", "relative_path": f"FolderB/item_{i}.wav", "path": f"/x/FolderB/item_{i}.wav", "type": "audio"} for i in range(1001, 1251)]

        class _PagedMockClient:
            def vaults(self):
                return [{"id": 1, "storage_key": "default", "name": "Default"}]

            def request(self, method, path, *, params=None, body=None, timeout=None):
                if path == "/items/resolve":
                    raise GaiaCliError("Not found", 3)
                if path == "/catalog/query":
                    offset = int((params or {}).get("offset") or 0)
                    chunk = page1 if offset == 0 else page2
                    return {"total": 1250, "items": chunk}
                raise AssertionError(f"Unexpected call {method} {path}")

        hit = cli_selectors.resolve_item(_PagedMockClient(), "FolderB/item_1200.wav")
        self.assertEqual(hit["id"], 1200)

    def test_cli_resolve_backward_compat_422_404_405_and_paging_cap(self):
        # (a) 422 from old /items/{item_id} route falls back to catalog & caches unavailable
        calls_422: list[str] = []

        class _Client422:
            def vaults(self):
                return [{"id": 1, "storage_key": "default", "name": "Default"}]

            def request(self, method, path, *, params=None, body=None, timeout=None):
                calls_422.append(path)
                if path == "/items/resolve":
                    raise GaiaCliError("Input should be a valid integer", EXIT_VALIDATION, status_code=422)
                if path == "/catalog/query":
                    return {
                        "total": 2,
                        "items": [
                            {"id": 41, "title": "Kick.wav", "relative_path": "Drums/Kick.wav", "path": "/v/Drums/Kick.wav", "type": "sample"},
                            {"id": 42, "title": "Snare.wav", "relative_path": "Drums/Snare.wav", "path": "/v/Drums/Snare.wav", "type": "sample"},
                        ],
                    }
                raise AssertionError(f"Unexpected {method} {path}")

        c422 = _Client422()
        hit1 = cli_selectors.resolve_item(c422, "default:/Drums/Kick.wav")
        self.assertEqual(hit1["id"], 41)
        hit2 = cli_selectors.resolve_item(c422, "default:/Drums/Snare.wav")
        self.assertEqual(hit2["id"], 42)
        self.assertEqual(calls_422.count("/items/resolve"), 1)

        # (b) 404 falls back to catalog
        class _Client404:
            def vaults(self):
                return [{"id": 1, "storage_key": "default", "name": "Default"}]

            def request(self, method, path, *, params=None, body=None, timeout=None):
                if path == "/items/resolve":
                    raise GaiaCliError("Not found", EXIT_NOT_FOUND, status_code=404)
                if path == "/catalog/query":
                    return {
                        "total": 1,
                        "items": [
                            {"id": 55, "title": "Bass.wav", "relative_path": "Synth/Bass.wav", "path": "/v/Synth/Bass.wav", "type": "sample"},
                        ],
                    }
                raise AssertionError(f"Unexpected {method} {path}")

        self.assertEqual(cli_selectors.resolve_item(_Client404(), "Synth/Bass.wav")["id"], 55)

        # (c) 405 or non-item response falls back & caches unavailable
        calls_405: list[str] = []

        class _Client405:
            def vaults(self):
                return [{"id": 1, "storage_key": "default", "name": "Default"}]

            def request(self, method, path, *, params=None, body=None, timeout=None):
                calls_405.append(path)
                if path == "/items/resolve":
                    raise GaiaCliError("Method Not Allowed", 1, status_code=405)
                if path == "/catalog/query":
                    return {
                        "total": 1,
                        "items": [
                            {"id": 66, "title": "Lead.wav", "relative_path": "Synth/Lead.wav", "path": "/v/Synth/Lead.wav", "type": "sample"},
                        ],
                    }
                raise AssertionError(f"Unexpected {method} {path}")

        c405 = _Client405()
        self.assertEqual(cli_selectors.resolve_item(c405, "Synth/Lead.wav")["id"], 66)
        self.assertEqual(cli_selectors.resolve_item(c405, "Synth/Lead.wav")["id"], 66)
        self.assertEqual(calls_405.count("/items/resolve"), 1)

        # (d) Unfiltered fallback paging cap raises clear error suggesting numeric ID
        class _HugeClient:
            def vaults(self):
                return [{"id": 1, "storage_key": "default", "name": "Default"}]

            def request(self, method, path, *, params=None, body=None, timeout=None):
                if path == "/items/resolve":
                    raise GaiaCliError("Not found", EXIT_NOT_FOUND, status_code=404)
                if path == "/catalog/query":
                    if (params or {}).get("q"):
                        return {"total": 0, "items": []}
                    offset = int((params or {}).get("offset") or 0)
                    return {
                        "total": 100000,
                        "items": [
                            {"id": offset + i + 1, "title": "Other", "relative_path": f"X/o_{offset + i}.wav", "path": f"/X/o_{offset + i}.wav", "type": "audio"}
                            for i in range(1000)
                        ],
                    }
                raise AssertionError(f"Unexpected {method} {path}")

        with self.assertRaises(GaiaCliError) as ctx:
            cli_selectors.resolve_item(_HugeClient(), "Missing/Needle.wav")
        self.assertIn("ID", str(ctx.exception))

    def test_round3_weak_keys_needs_review_als_confidence_and_apply_guard(self):
        # 1. Pure matcher & key-quality checks
        self.assertTrue(link_matcher.is_weak_key("~ 01"))
        self.assertTrue(link_matcher.is_weak_key("001"))
        self.assertTrue(link_matcher.is_weak_key("$2"))
        self.assertTrue(link_matcher.is_weak_key("ab"))
        self.assertFalse(link_matcher.is_weak_key("feeling good"))
        self.assertFalse(link_matcher.is_weak_key("a1b"))

        cands = [
            link_matcher.SourceCandidate(1, "/s/1_VOULEZ VOUS", "1_VOULEZ VOUS", ("~_01.als",)),
            link_matcher.SourceCandidate(2, "/s/001 Project", "001 Project", ("001.als",)),
            link_matcher.SourceCandidate(3, "/s/$2 Project", "$2 Project", ("$2.als",)),
            link_matcher.SourceCandidate(4, "/s/feeling good Project", "feeling good Project", ("feeling good.als",)),
            link_matcher.SourceCandidate(5, "/s/Cool Track", "Cool Track", ("my_jam.als",)),
        ]
        exports = [
            link_matcher.ExportItem(10, "/exp/~_01.mp3", "~_01.mp3"),
            link_matcher.ExportItem(11, "/exp/001.mp3", "001.mp3"),
            link_matcher.ExportItem(12, "/exp/$2.mp3", "$2.mp3"),
            link_matcher.ExportItem(13, "/exp/feeling good.mp3", "feeling good.mp3"),
            link_matcher.ExportItem(14, "/exp/my_jam.mp3", "my_jam.mp3"),
        ]
        props = {p.export_id: p for p in link_matcher.propose_export_links(exports, cands)}

        self.assertEqual(props[10].status, "needs_review")
        self.assertEqual(props[10].source_folder_id, 1)
        self.assertEqual(props[10].source_folder_title, "1_VOULEZ VOUS")
        self.assertEqual(props[10].rule, "als-name")
        self.assertEqual(props[10].reason, "weak_key")
        self.assertLessEqual(props[10].confidence, 0.5)

        self.assertEqual(props[11].status, "needs_review")
        self.assertEqual(props[11].source_folder_id, 2)
        self.assertEqual(props[11].source_folder_title, "001 Project")
        self.assertEqual(props[11].rule, "exact")
        self.assertEqual(props[11].reason, "weak_key")

        self.assertEqual(props[12].status, "needs_review")
        self.assertEqual(props[12].source_folder_id, 3)
        self.assertEqual(props[12].reason, "weak_key")

        self.assertEqual(props[13].status, "unique")
        self.assertEqual(props[13].source_folder_id, 4)
        self.assertEqual(props[13].rule, "exact")
        self.assertEqual(props[13].confidence, 1.0)
        self.assertEqual(props[13].reason, "exact folder title")

        self.assertEqual(props[14].status, "unique")
        self.assertEqual(props[14].source_folder_id, 5)
        self.assertEqual(props[14].rule, "als-name")
        self.assertEqual(props[14].confidence, 0.75)
        self.assertEqual(props[14].reason, "als name differs from folder title")

        for p in props.values():
            d = p.to_dict()
            self.assertTrue(isinstance(d.get("reason"), str) and len(d["reason"]) > 0)

        # 2. Integration + API + CLI + CSV + --apply checks in isolated mirror
        studio = self.temp_path / "Round3Studio"
        f_voulez = studio / "1_VOULEZ VOUS"
        f_001 = studio / "001 Project"
        f_good = studio / "feeling good Project"
        f_exp = studio / "Exports"
        for d in (f_voulez, f_001, f_good, f_exp):
            d.mkdir(parents=True, exist_ok=True)
        (f_voulez / "~_01.als").write_bytes(b"ALS")
        (f_001 / "001.als").write_bytes(b"ALS")
        (f_good / "feeling good.als").write_bytes(b"ALS")
        exp_tilde = f_exp / "~_01.mp3"
        exp_001 = f_exp / "001.mp3"
        exp_good = f_exp / "feeling good.mp3"
        for ef in (exp_tilde, exp_001, exp_good):
            ef.write_bytes(b"ID3dummy")

        mirror = mirrors.create_mirror(
            self.db,
            self.vault.id,
            schemas.VaultMirrorCreate(source_path=str(studio), mode="reference_1to1", target_folder_path="R3"),
        )
        mirrors.sync_mirror(self.db, mirror)
        self.db.commit()

        exp_folder = self.db.query(models.FolderItem).filter(models.FolderItem.title == "Exports").one()
        good_folder = self.db.query(models.FolderItem).filter(models.FolderItem.title == "feeling good Project").one()
        tilde_item = self.db.query(models.Item).filter(models.Item.absolute_path == str(exp_tilde.resolve())).one()
        item_001 = self.db.query(models.Item).filter(models.Item.absolute_path == str(exp_001.resolve())).one()
        good_item = self.db.query(models.Item).filter(models.Item.absolute_path == str(exp_good.resolve())).one()

        disk_before = _snapshot_tree(studio)
        api_resp = self.test_client.request(
            "POST",
            "/links/propose-exports",
            json={"exports_folder_id": exp_folder.id},
        )
        self.assertEqual(api_resp.status_code, 200)
        api_data = api_resp.json()
        self.assertEqual(
            api_data["counts"],
            {"unique": 1, "needs_review": 2, "ambiguous": 0, "unmatched": 0, "already_linked": 0},
        )
        by_exp_id = {p["export_id"]: p for p in api_data["proposals"]}
        self.assertEqual(by_exp_id[tilde_item.id]["status"], "needs_review")
        self.assertEqual(by_exp_id[tilde_item.id]["source_folder_title"], "1_VOULEZ VOUS")
        self.assertEqual(by_exp_id[tilde_item.id]["reason"], "weak_key")
        self.assertEqual(by_exp_id[item_001.id]["status"], "needs_review")
        self.assertEqual(by_exp_id[item_001.id]["source_folder_title"], "001 Project")
        self.assertEqual(by_exp_id[item_001.id]["reason"], "weak_key")
        self.assertEqual(by_exp_id[good_item.id]["status"], "unique")

        # Dry-run CLI + CSV
        csv_file = self.temp_path / "r3_proposals.csv"
        code, out, err = self._run_cli(["link-exports", str(exp_folder.id), "--csv", str(csv_file)])
        self.assertEqual(code, 0, err)
        self.assertIn("unique=1", out)
        self.assertIn("needs_review=2", out)
        self.assertIn("needs_review", out)
        self.assertIn("weak_key", out)
        self.assertEqual(self.db.query(models.ItemReference).count(), 0)
        with open(csv_file, "r", encoding="utf-8") as fh:
            csv_rows = list(csv.DictReader(fh))
        self.assertEqual(len(csv_rows), 3)
        csv_by_id = {int(r["export_id"]): r for r in csv_rows}
        self.assertEqual(csv_by_id[tilde_item.id]["status"], "needs_review")
        self.assertEqual(csv_by_id[tilde_item.id]["reason"], "weak_key")
        self.assertEqual(csv_by_id[item_001.id]["status"], "needs_review")
        self.assertEqual(csv_by_id[good_item.id]["status"], "unique")
        self.assertEqual(csv_by_id[good_item.id]["reason"], "exact folder title")

        # Apply only links 'unique' (feeling good.mp3), never 'needs_review'
        code, out, err = self._run_cli(["link-exports", str(exp_folder.id), "--apply", "--json"])
        self.assertEqual(code, 0, err)
        apply_data = json.loads(out)["data"]
        self.assertEqual(apply_data["applied_created_count"], 1)
        refs = self.db.query(models.ItemReference).all()
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].from_item_id, good_folder.id)
        self.assertEqual(refs[0].to_item_id, good_item.id)
        self.assertEqual(_snapshot_tree(studio), disk_before)


class TestRound2UnifiedLinksRegressions(GaiaTestCase):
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
        self.asgi_client = AsgiClient(main.app)

    def _make_audio(self, vault_obj: models.Vault, subdir: str, name: str, *, parent_id: int | None = None) -> models.Item:
        p = self.write_audio(self.temp_path / f"v{vault_obj.id}" / subdir, name)
        return crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(p.resolve()),
                vault_id=vault_obj.id,
                parent_id=parent_id,
                type="track",
                size_bytes=p.stat().st_size,
                storage_mode="external_reference",
            ),
        )

    def test_propose_exports_defaults_to_exports_vault_and_rejects_cross_vault_visible_links(self):
        vault_b = vaults.create_vault(self.db, "SecondVault", "Other vault")
        exp_folder_a = project_service.create_folder(self.db, "Exports", vault_id=self.vault.id)
        self._make_audio(self.vault, "exp", "CrossSong.wav", parent_id=exp_folder_a.id)

        # Matching .als project lives in Vault B
        proj_b = project_service.create_folder(self.db, "CrossSong Project", vault_id=vault_b.id)
        als_p = Path(proj_b.absolute_path) / "CrossSong.als"
        als_p.write_bytes(b"ALS")
        crud.create_item(
            self.db,
            schemas.ItemCreate(
                absolute_path=str(als_p.resolve()),
                vault_id=vault_b.id,
                parent_id=proj_b.id,
                type="item",
                storage_mode="managed",
            ),
        )

        # Default scope must stay inside exports_folder.vault_id (Vault A)
        res_default = link_service.propose_exports(self.db, exports_folder_id=exp_folder_a.id)
        self.assertEqual(res_default["candidate_folders"], 0)
        self.assertEqual(res_default["counts"]["unmatched"], 1)

        # Explicit vault_id=vault_b.id finds Vault B's candidate
        res_scoped = link_service.propose_exports(self.db, exports_folder_id=exp_folder_a.id, vault_id=vault_b.id)
        self.assertEqual(res_scoped["candidate_folders"], 1)
        self.assertEqual(res_scoped["counts"]["unique"], 1)

        # Visible cross-vault link rejected with ConflictError -> HTTP 409
        item_b = self._make_audio(vault_b, "b", "TargetB.wav")
        with self.assertRaises(crud.ConflictError):
            link_service.create_links(
                self.db,
                [schemas.LinkCreateItem(from_item_id=exp_folder_a.id, to_item_id=item_b.id, kind="link", visible_in_folder=True)],
            )
        resp_409 = self.asgi_client.request(
            "POST",
            "/links",
            json={
                "links": [
                    {"from_item_id": exp_folder_a.id, "to_item_id": item_b.id, "kind": "link", "visible_in_folder": True}
                ]
            },
        )
        self.assertEqual(resp_409.status_code, 409)

        # Hidden cross-vault link & version link succeed
        resp_hid = self.asgi_client.request(
            "POST",
            "/links",
            json={
                "links": [
                    {"from_item_id": exp_folder_a.id, "to_item_id": item_b.id, "kind": "link", "visible_in_folder": False},
                    {"from_item_id": exp_folder_a.id, "to_item_id": item_b.id, "kind": "version", "revision_label": "2"},
                ]
            },
        )
        self.assertEqual(resp_hid.status_code, 200)
        self.assertEqual(len(resp_hid.json()["created_reference_ids"]), 2)

        # Upgrading that cross-vault hidden link to visible also returns HTTP 409
        resp_upgrade_409 = self.asgi_client.request(
            "POST",
            "/links",
            json={
                "links": [
                    {"from_item_id": exp_folder_a.id, "to_item_id": item_b.id, "kind": "link", "visible_in_folder": True}
                ]
            },
        )
        self.assertEqual(resp_upgrade_409.status_code, 409)

    def test_matcher_already_linked_cross_folder_and_excludes_ableton_backups(self):
        # Pure matcher checks: reverse/hidden/version with any candidate & backup exclusions
        cands = [
            link_matcher.SourceCandidate(10, "/s/Alpha Project", "Alpha Project", ("Alpha.als",)),
            link_matcher.SourceCandidate(11, "/s/Beta Project", "Beta Project", ("Beta.als",)),
            link_matcher.SourceCandidate(12, "/s/Alpha Project/Backup", "Backup", ("Alpha [2023-01-01 120000].als",)),
            link_matcher.SourceCandidate(13, "/s/OnlyBackupAls", "OnlyBackupAls", ("Ghost [2024-05-06 235959].als",)),
        ]
        exports = [
            link_matcher.ExportItem(100, "/exp/Beta.mp3", "Beta.mp3"),
            link_matcher.ExportItem(101, "/exp/Backup.mp3", "Backup.mp3"),
            link_matcher.ExportItem(102, "/exp/Ghost.mp3", "Ghost.mp3"),
            link_matcher.ExportItem(103, "/exp/OutsideLinked.mp3", "OutsideLinked.mp3"),
        ]
        existing = [
            # Export 100 (named "Beta") already linked in reverse via version to Alpha (10) -> must NOT propose Beta (11)
            link_matcher.ExistingLink(100, 10, "version"),
            # Export 103 has visible link from an outside .als folder (999)
            link_matcher.ExistingLink(
                999,
                103,
                "link",
                visible_in_folder=True,
                folder_id=999,
                folder_path="/other/RealAlsProj",
                folder_title="RealAlsProj",
                folder_has_als=True,
            ),
        ]
        props = {
            p.export_id: p
            for p in link_matcher.propose_export_links(exports, cands, existing)
        }
        self.assertEqual(props[100].status, "already_linked")
        self.assertEqual(props[100].source_folder_id, 10)
        self.assertEqual(props[100].source_folder_path, "/s/Alpha Project")
        self.assertEqual(props[101].status, "unmatched")
        self.assertEqual(props[102].status, "unmatched")
        self.assertEqual(props[103].status, "already_linked")
        self.assertEqual(props[103].source_folder_id, 999)
        self.assertEqual(props[103].source_folder_path, "/other/RealAlsProj")

        # Integration check via propose_exports: Backup folder & backup .als excluded,
        # and visible link from outside .als folder marks already_linked while plain folder link does not
        scope_dir = project_service.create_folder(self.db, "ScopeArea", vault_id=self.vault.id)
        song_proj = project_service.create_folder(self.db, "Nova Project", vault_id=self.vault.id, parent_id=scope_dir.id)
        backup_sub = project_service.create_folder(self.db, "Backup", vault_id=self.vault.id, parent_id=song_proj.id)
        other_als_proj = project_service.create_folder(self.db, "OutsideAls Project", vault_id=self.vault.id)
        plain_bin = project_service.create_folder(self.db, "ListeningBin", vault_id=self.vault.id)
        exp_dir = project_service.create_folder(self.db, "Bounces", vault_id=self.vault.id)

        for folder_obj, als_name in (
            (song_proj, "Nova.als"),
            (song_proj, "Nova [2023-02-03 101112].als"),
            (backup_sub, "Nova [2023-02-03 101112].als"),
            (backup_sub, "Backup.als"),
            (other_als_proj, "OutsideAls.als"),
        ):
            ap = Path(folder_obj.absolute_path) / als_name
            ap.write_bytes(b"ALS")
            crud.create_item(
                self.db,
                schemas.ItemCreate(
                    absolute_path=str(ap.resolve()),
                    vault_id=self.vault.id,
                    parent_id=folder_obj.id,
                    type="item",
                    storage_mode="managed",
                ),
            )

        exp_linked_als = self._make_audio(self.vault, "bnc", "Nova.wav", parent_id=exp_dir.id)
        exp_linked_plain = self._make_audio(self.vault, "bnc", "Nova 2.wav", parent_id=exp_dir.id)
        link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(from_item_id=other_als_proj.id, to_item_id=exp_linked_als.id, visible_in_folder=True),
                schemas.LinkCreateItem(from_item_id=plain_bin.id, to_item_id=exp_linked_plain.id, visible_in_folder=True),
            ],
        )

        res = link_service.propose_exports(
            self.db,
            exports_folder_id=exp_dir.id,
            scope_folder_id=scope_dir.id,
        )
        self.assertEqual(res["candidate_folders"], 1)  # Backup folder excluded
        by_exp = {p["export_id"]: p for p in res["proposals"]}
        self.assertEqual(by_exp[exp_linked_als.id]["status"], "already_linked")
        self.assertEqual(by_exp[exp_linked_als.id]["source_folder_id"], other_als_proj.id)
        self.assertEqual(by_exp[exp_linked_plain.id]["status"], "unique")
        self.assertEqual(by_exp[exp_linked_plain.id]["source_folder_id"], song_proj.id)

    def test_place_items_hidden_to_visible_records_history_and_undoes(self):
        folder = project_service.create_folder(self.db, "Showcase", vault_id=self.vault.id)
        item = self._make_audio(self.vault, "vis", "HiddenFirst.wav")

        created = link_service.create_links(
            self.db,
            [schemas.LinkCreateItem(from_item_id=folder.id, to_item_id=item.id, kind="link", visible_in_folder=False, role="derived")],
            record_history=False,
        )
        ref_id = created["created_reference_ids"][0]

        res = items_router.place_items_in_folder(
            folder.id,
            schemas.FolderPlacementRequest(item_ids=[item.id], mode="reference"),
            db=self.db,
            request=None,
        )
        self.assertEqual(res["updated_reference_ids"], [ref_id])
        self.assertEqual(res["skipped_item_ids"], [])

        ref_row = self.db.query(models.ItemReference).filter(models.ItemReference.id == ref_id).one()
        self.assertTrue(ref_row.visible_in_folder)

        hist_op = (
            self.db.query(models.VaultHistory)
            .filter(models.VaultHistory.op == "reference")
            .order_by(models.VaultHistory.id.desc())
            .first()
        )
        self.assertIsNotNone(hist_op)
        history_service.undo_op(self.db, hist_op.id)

        self.db.expire_all()
        ref_after_undo = self.db.query(models.ItemReference).filter(models.ItemReference.id == ref_id).one()
        self.assertFalse(ref_after_undo.visible_in_folder)

    def test_trash_restore_link_payload_skips_bookkeeping_when_endpoint_missing(self):
        folder = project_service.create_folder(self.db, "AliasDest", vault_id=self.vault.id)
        item = self._make_audio(self.vault, "tr2", "LegacyFallback.wav")
        missing_folder_id = 999999

        restored_keys: set[tuple[int, int, int, str]] = set()
        restored_alias_pairs: set[tuple[int, int]] = set()

        # Payload points to a non-existent target/context -> must NOT record restored_keys or restored_alias_pairs
        res_skip = trash_service._restore_link_payload(
            self.db,
            {
                "context_id": folder.id,
                "from_item_id": folder.id,
                "to_item_id": missing_folder_id,
                "relation_kind": "link",
                "visible_in_folder": True,
            },
            {},
            restored_keys,
            restored_alias_pairs,
        )
        self.assertIsNone(res_skip)
        self.assertEqual(restored_keys, set())
        self.assertEqual(restored_alias_pairs, set())

        # Also when old_to_new_id is empty and payload has missing endpoint matching (folder.id, item.id) -> not suppressed
        res_skip2 = trash_service._restore_link_payload(
            self.db,
            {
                "context_id": folder.id,
                "from_item_id": folder.id,
                "to_item_id": item.id,
                "relation_kind": "link",
                "visible_in_folder": True,
            },
            {item.id: 888888},  # remapped to missing ID
            restored_keys,
            restored_alias_pairs,
        )
        self.assertIsNone(res_skip2)
        self.assertNotIn((folder.id, item.id), restored_alias_pairs)
        self.assertTrue(trash_service._restore_alias_link(self.db, folder.id, item.id, restored_alias_pairs))
        self.db.commit()

    def test_duplicate_create_reference_and_post_project_references_never_raise_integrity_error(self):
        proj = project_service.create_project(self.db, "DedupProj", "project", self.vault.id)
        src_folder = project_service.create_folder(self.db, "Stems", vault_id=self.vault.id)
        item = self._make_audio(self.vault, "dupref", "Kick.wav", parent_id=src_folder.id)

        # Direct reference_service.create_reference twice
        r1 = reference_service.create_reference(
            self.db,
            schemas.ProjectReferenceCreate(from_item_id=proj.id, to_item_id=item.id, relation_kind="use", tags=["drums"]),
            context_id=proj.id,
        )
        r2 = reference_service.create_reference(
            self.db,
            schemas.ProjectReferenceCreate(from_item_id=proj.id, to_item_id=item.id, relation_kind="use", tags=["kick"]),
            context_id=proj.id,
        )
        self.assertEqual(r1.id, r2.id)
        self.assertEqual(set(reference_service.relation_tags(r2)), {"drums", "kick"})

        # Router POST /projects/{id}/references twice with same (context, from, to, kind)
        req = schemas.ProjectReferenceCreate(
            from_item_id=proj.id,
            to_item_id=item.id,
            relation_kind="link",
            visible_in_folder=False,
            revision_label="1",
        )
        pr1 = projects_router.create_project_reference(proj.id, req, self.db)
        pr2 = projects_router.create_project_reference(proj.id, req, self.db)
        self.assertEqual(pr1.id, pr2.id)
        count_links = (
            self.db.query(models.ItemReference)
            .filter(
                models.ItemReference.context_id == proj.id,
                models.ItemReference.from_item_id == proj.id,
                models.ItemReference.to_item_id == item.id,
                models.ItemReference.relation_kind == "link",
            )
            .count()
        )
        self.assertEqual(count_links, 1)


class TestEditorEngineParity(GaiaTestCase):
    def test_migrated_derived_link_matches_legacy_editor_behavior(self):
        src_p = self.write_audio(self.temp_path / "src", "Source.wav")
        source = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(src_p.resolve()),
                vault_id=self.vault.id,
                size_bytes=src_p.stat().st_size,
                storage_mode="external_reference",
            ),
        )
        proj = project_service.create_from_items(
            self.db, [source.id], "single", "ParityProj", "project", self.vault.id
        )[0]
        ext_render = self.write_audio(self.temp_path / "out", "Bounce.wav")
        artifact, ref = project_service.register_derived_path(
            self.db,
            proj.id,
            schemas.ProjectDerivedPathRequest(
                source_path=str(ext_render),
                from_item_id=source.id,
                relation_kind="derived",
                stage_name="derived",
                revision_label="01",
                target_type="track",
            ),
        )
        self.assertEqual(ref.relation_kind, "link")
        self.assertFalse(ref.visible_in_folder)
        self.assertEqual(ref.attributes.get("role"), "derived")

        targets = simple_media._collect_targets(self.db, proj)
        roles_by_id = {it.id: role for role, it in targets}
        self.assertEqual(roles_by_id[source.id], "source")
        self.assertEqual(roles_by_id[artifact.id], "derived")

        # sin_engine snapshot extraction skips non-source links (derived/export/version/supersedes)
        ext_derived_p = self.write_audio(self.temp_path / "ext_der", "ExtDerived.wav")
        ext_derived = crud.create_item(
            self.db,
            schemas.AudioItemCreate(
                absolute_path=str(ext_derived_p.resolve()),
                vault_id=self.vault.id,
                size_bytes=ext_derived_p.stat().st_size,
                storage_mode="external_reference",
            ),
        )
        link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=source.id,
                    to_item_id=ext_derived.id,
                    kind="derived",
                    context_id=proj.id,
                )
            ],
        )

        engine = sin_engine.SinEditorEngine()
        engine.save_snapshot(
            self.db,
            proj,
            {"id": "snap-1", "label": "Cut 1", "overrides": {}},
        )
        extracted = engine.extract_snapshot_to_project(
            self.db,
            proj,
            "snap-1",
            name="ExtractedProj",
        )
        extracted_targets = {
            r.to_item_id for r in reference_service.list_references(self.db, extracted.id)
        }
        self.assertIn(source.id, extracted_targets)
        self.assertNotIn(ext_derived.id, extracted_targets)


class TestLinkOriginalPathUIAndApi(GaiaTestCase):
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
        self.asgi_client = AsgiClient(main.app)

    def test_folder_references_and_item_links_include_original_absolute_paths(self):
        src_folder = project_service.create_folder(self.db, "_mp3", vault_id=self.vault.id)
        dst_folder = project_service.create_folder(self.db, "Song Project", vault_id=self.vault.id)
        audio_p = self.write_audio(self.temp_path / "_mp3", "tan tan.wav")
        item = crud.create_item(
            self.db,
            schemas.TrackItemCreate(
                absolute_path=str(audio_p.resolve()),
                vault_id=self.vault.id,
                parent_id=src_folder.id,
                type="track",
                size_bytes=audio_p.stat().st_size,
                storage_mode="external_reference",
            ),
        )

        link_service.create_links(
            self.db,
            [
                schemas.LinkCreateItem(
                    from_item_id=dst_folder.id,
                    to_item_id=item.id,
                    kind="link",
                    visible_in_folder=True,
                    role="export",
                )
            ],
        )

        refs_resp = self.asgi_client.get(f"/items/{dst_folder.id}/references")
        self.assertEqual(refs_resp.status_code, 200, refs_resp.text)
        refs = refs_resp.json()
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["item_id"], item.id)
        self.assertEqual(refs[0]["role"], "export")
        self.assertEqual(refs[0]["item"]["absolute_path"], item.absolute_path)

        folder_links_resp = self.asgi_client.get(f"/items/{dst_folder.id}/links")
        self.assertEqual(folder_links_resp.status_code, 200, folder_links_resp.text)
        folder_links = folder_links_resp.json()
        outgoing = [entry for entry in folder_links["outgoing"] if entry["kind"] == "link"]
        self.assertEqual(len(outgoing), 1)
        self.assertEqual(outgoing[0]["item"]["id"], item.id)
        self.assertEqual(outgoing[0]["item"]["path"], item.absolute_path)

        item_links_resp = self.asgi_client.get(f"/items/{item.id}/links")
        self.assertEqual(item_links_resp.status_code, 200, item_links_resp.text)
        item_links = item_links_resp.json()
        incoming = [entry for entry in item_links["incoming"] if entry["kind"] == "link"]
        self.assertEqual(len(incoming), 1)
        self.assertEqual(incoming[0]["item"]["id"], dst_folder.id)
        self.assertEqual(incoming[0]["item"]["path"], dst_folder.absolute_path)

        locate_resp = self.asgi_client.get(f"/items/{item.id}/locate")
        self.assertEqual(locate_resp.status_code, 200, locate_resp.text)
        loc = locate_resp.json()
        self.assertEqual(loc["item_id"], item.id)
        self.assertEqual(loc["ancestor_ids"], [src_folder.id])

    def test_ui_link_original_path_and_show_original_static_guard(self):
        static_dir = Path(__file__).resolve().parents[1] / "gaia" / "static"
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")
        styles_css = (static_dir / "styles.css").read_text(encoding="utf-8")
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")

        self.assertNotIn("origin: ", app_js)
        self.assertIn("original: ${linkOriginalPath}", app_js)
        self.assertIn("entry.item?.absolute_path", app_js)
        self.assertIn("link-entry-path", app_js)
        self.assertIn("link.item.path", app_js)
        self.assertIn(".link-entry-path", styles_css)
        self.assertIn("targetEntry.kind === 'folder_link'", app_js)
        self.assertIn("entry.kind === 'folder_link'", app_js)
        self.assertIn("!isAliasOrRefEntry(e)", app_js)
        self.assertGreaterEqual(_extract_asset_version(index_html, "styles.css"), 80)
        self.assertGreaterEqual(_extract_asset_version(index_html, "app.js"), 110)


def _extract_asset_version(html: str, filename: str) -> int:
    match = re.search(rf"{re.escape(filename)}\?v=(\d+)", html)
    if not match:
        raise AssertionError(f"Expected versioned asset reference '{filename}?v=<N>' in index.html")
    return int(match.group(1))


class TestInfoPanelAndLinkIconRevertGuards(unittest.TestCase):
    def test_reverted_link_icon_and_incoming_links_removed(self):
        repo_root = Path(__file__).resolve().parents[1]
        catalog_py = (repo_root / "gaia" / "catalog.py").read_text(encoding="utf-8")
        catalog_store_js = (repo_root / "packages" / "gaia-catalog-client" / "src" / "catalog-store.js").read_text(
            encoding="utf-8"
        )
        static_dir = repo_root / "gaia" / "static"
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")
        styles_css = (static_dir / "styles.css").read_text(encoding="utf-8")
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")

        for token in ("_load_visible_incoming_links", '"has_links"', '"link_count"', '"linked_from"', '"incoming_links"'):
            self.assertNotIn(token, catalog_py)

        cache_match = re.search(r"const CACHE_FORMAT_VERSION = (\d+);", catalog_store_js)
        self.assertIsNotNone(cache_match, "Expected CACHE_FORMAT_VERSION constant in catalog-store.js")
        cache_version = int(cache_match.group(1))
        self.assertGreaterEqual(cache_version, 6)
        self.assertEqual(
            _extract_asset_version(index_html, "catalog-store.js"),
            cache_version,
            "index.html catalog-store.js?v=<N> must stay in sync with CACHE_FORMAT_VERSION",
        )
        for token in ("incomingLinks", "_applyIncomingLinksToItem", "incoming_links"):
            self.assertNotIn(token, catalog_store_js)

        for token in ("link-target-badge", "openLinkedProjectForEntry", "entryIncomingLinks", "context-go-to-linked"):
            self.assertNotIn(token, app_js)

        self.assertNotIn(".link-target-badge", styles_css)
        self.assertNotIn("context-go-to-linked", index_html)
        self.assertGreaterEqual(_extract_asset_version(index_html, "styles.css"), 80)
        self.assertGreaterEqual(_extract_asset_version(index_html, "app.js"), 110)

        # Existing link-row badge, original-path tooltip, and Show original file stay intact
        self.assertIn("link-row-badge", app_js)
        self.assertIn("original: ${linkOriginalPath}", app_js)
        self.assertIn('id="context-show-original"', index_html)

    def test_info_panel_side_only_toolbar_toggle_resizing_and_transport_clearance(self):
        static_dir = Path(__file__).resolve().parents[1] / "gaia" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        styles_css = (static_dir / "styles.css").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        # HTML structure: side-only info panel, toolbar toggle next to filter toggle, and sectioned body
        for marker in (
            'class="asset-list-toolbar-actions"',
            'id="toggle-filters"',
            'id="toggle-info-panel"',
            'aria-controls="item-links-panel"',
            'id="asset-workspace"',
            'class="asset-main-pane"',
            'id="asset-list"',
            'id="track-inspector-panel"',
            'id="item-links-panel"',
            'id="info-panel-resizer"',
            'aria-orientation="vertical"',
            'id="info-panel-body"',
            'id="info-panel-empty"',
            'id="info-section-links"',
            'id="info-section-details"',
            'id="info-details-list"',
        ):
            self.assertIn(marker, index_html)
        for removed_marker in (
            "info-panel-dock-toggle",
            "info-dock-bottom",
            'data-dock="bottom"',
            "Dock right",
            "Dock bottom",
        ):
            self.assertNotIn(removed_marker, index_html)

        toolbar_start = index_html.index('class="asset-list-toolbar-actions"')
        toolbar_end = index_html.index("</div>", toolbar_start)
        toolbar_html = index_html[toolbar_start:toolbar_end]
        filters_bar_idx = index_html.index('id="library-filters"')
        self.assertLess(toolbar_end, filters_bar_idx, "Toolbar actions must sit above the filter bar")
        self.assertIn('id="toggle-filters"', toolbar_html)
        self.assertIn('id="toggle-info-panel"', toolbar_html)
        self.assertLess(
            toolbar_html.index('id="toggle-filters"'),
            toolbar_html.index('id="toggle-info-panel"'),
            "Filter toggle must precede info panel toggle inside .asset-list-toolbar-actions",
        )
        # Only toolbar button controls may live inside .asset-list-toolbar-actions
        for tag in re.findall(r"<([a-zA-Z0-9-]+)\b", toolbar_html):
            self.assertIn(
                tag.lower(),
                {"button", "svg", "path", "rect", "line", "circle", "polyline", "polygon"},
                f"Unexpected non-button element <{tag}> inside .asset-list-toolbar-actions",
            )

        self.assertLess(
            index_html.index('id="info-section-links"'),
            index_html.index('id="info-section-details"'),
            "Links section must be first inside the Info panel",
        )

        # CSS layout: transport height clearance via CSS variable, side-only layout, width resize handle, internal scroll
        for marker in (
            "var(--ui-transport-h",
            ".asset-list-toolbar-actions",
            ".asset-workspace",
            "flex-direction: row;",
            "--info-panel-width",
            "clamp(",
            ".info-panel-resizer",
            "cursor: ew-resize;",
            "overflow-y: auto;",
            ".track-inspector-panel",
        ):
            self.assertIn(marker, styles_css)
        for removed_css in (
            "calc(100dvh - 196px)",
            "info-dock-bottom",
            "info-dock-right",
            "data-dock",
            "--info-panel-height",
            "ns-resize",
            "data-resize-axis",
        ):
            self.assertNotIn(removed_css, styles_css)

        # JS: persistence, legacy pref migration (rightWidth), toolbar toggle, width drag-resizing, Details & Links
        for marker in (
            "INFO_PANEL_PREFERENCES_KEY",
            "localStorage.getItem(INFO_PANEL_PREFERENCES_KEY)",
            "localStorage.setItem(INFO_PANEL_PREFERENCES_KEY",
            "toggle-info-panel",
            "info-panel-resizer",
            "rightWidth",
            "'pointerdown'",
            "'pointermove'",
            "'pointerup'",
            "renderInfoDetailsSection",
            "'Derived from'",
            "'Exports / Linked items'",
            "'Versions'",
            "navigateToItemId",
        ):
            self.assertIn(marker, app_js)
        for removed_js in (
            "info-panel-dock-toggle",
            "info-dock-bottom",
            "bottomHeight",
            "--info-panel-height",
            "Dock right",
            "Dock bottom",
            "resizeAxis",
        ):
            self.assertNotIn(removed_js, app_js)

        links_fetches = re.findall(r"fetch\([^)]*/items/[^)]*/links[^)]*\)", app_js)
        self.assertEqual(len(links_fetches), 1, f"Expected single /items/.../links fetch, found: {links_fetches}")


if __name__ == "__main__":
    unittest.main()
