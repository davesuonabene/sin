import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from typer.testing import CliRunner

import cli as sin_cli
from core.playlist_resolver import (
    PlaylistResolutionError,
    resolve_graph_playlist_sources,
    resolve_playlist_source,
)
from ermes.py.compiler import compile_any_to_audio_node_model, validate_graph
from ermes.py.slot_language import get_pool_permutation_order, permute_pool_items
from ermes.py.snapshot import apply_snapshot, diff_snapshot
from gaia import crud, database, models, schemas, trash_service
from gaia.routers import playlists as pl_router


@contextmanager
def _temp_env(**overrides):
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestPlaylistPools(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "test_gaia.db"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        database._enable_sqlite_foreign_keys(self.engine.raw_connection(), None)
        models.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        self.vault = models.Vault(name="Test Vault", storage_key="test-vault")
        self.db.add(self.vault)
        self.db.commit()
        self.db.refresh(self.vault)

        # Create real files on disk for library verify
        self.files = []
        self.items = []
        for idx, name in enumerate(["kick_a.wav", "kick_b.wav", "kick_c.wav", "kick_d.wav"]):
            fp = self.root / name
            fp.write_bytes(b"RIFFtest")
            self.files.append(fp)
            it = models.SampleItem(
                absolute_path=str(fp),
                vault_id=self.vault.id,
                type="sample",
                bpm=120 + idx,
                key="F#m",
            )
            self.db.add(it)
            self.items.append(it)
        self.db.commit()
        for it in self.items:
            self.db.refresh(it)

        self.runner = CliRunner()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _start_playlist_http_server(self, seen_actors: list[str] | None = None):
        session_factory = self.SessionLocal

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if seen_actors is not None:
                    seen_actors.append(self.headers.get("X-Gaia-Actor", ""))
                if self.path.startswith("/playlists/"):
                    raw_id = self.path.split("/playlists/", 1)[1].split("?", 1)[0]
                    if raw_id.isdigit():
                        pid = int(raw_id)
                        with session_factory() as s:
                            pl = crud.get_playlist(s, pid)
                            if not pl:
                                body = json.dumps({"detail": "Playlist not found"}).encode("utf-8")
                                self.send_response(404)
                                self.send_header("Content-Type", "application/json")
                                self.end_headers()
                                self.wfile.write(body)
                                return
                            pl_items = crud.get_playlist_items(s, pid)
                            payload = {
                                "id": pl.id,
                                "name": pl.name,
                                "item_count": len(pl_items),
                                "updated_at": pl.updated_at.isoformat() if pl.updated_at else None,
                                "items": [
                                    {
                                        "id": x["id"],
                                        "absolute_path": x["absolute_path"],
                                        "title": x.get("title"),
                                        "type": x.get("type"),
                                        "key": x.get("key"),
                                        "bpm": x.get("bpm"),
                                    }
                                    for x in pl_items
                                ],
                            }
                            body = json.dumps(payload).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{port}"

    def _make_canonical_graph(self, pool_source, *, stale_items=None):
        return {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 140, "total_bars": 4, "key": "F#m"},
            "output": "master",
            "nodes": [
                {
                    "id": "kick-pool",
                    "type": "asset_filter",
                    "name": "Kick Pool",
                    "properties": {
                        "node_name": "Kick Pool",
                        "output_type": "asset_path",
                        "playbackMode": "Random",
                        "refresh_mode": "global",
                        "seed": 11,
                        **({"source": pool_source} if pool_source is not None else {}),
                        "selected_items": stale_items if stale_items is not None else [],
                    },
                },
                {
                    "id": "kick-src",
                    "type": "sample",
                    "name": "Kick",
                    "properties": {
                        "node_name": "Kick",
                        "sample_type": "one_shot",
                    },
                },
                {
                    "id": "master",
                    "type": "track",
                    "role": "master",
                    "name": "Master",
                    "properties": {"node_name": "Master"},
                },
            ],
            "connections": [{"from": "kick-src", "to": "master", "type": "audio"}],
            "attachments": [{"owner": "kick-src", "modifier": "kick-pool", "type": "asset_pool"}],
        }

    def test_tied_positions_canonical_order_and_compaction(self):
        pl = crud.create_playlist(self.db, "ronald \u00b7 tied")
        # Insert entries with deliberately tied positions in reverse item order
        e_high = models.PlaylistItem(playlist_id=pl.id, item_id=self.items[3].id, position=0)
        e_low = models.PlaylistItem(playlist_id=pl.id, item_id=self.items[1].id, position=0)
        e_mid = models.PlaylistItem(playlist_id=pl.id, item_id=self.items[2].id, position=1)
        e_tie = models.PlaylistItem(playlist_id=pl.id, item_id=self.items[0].id, position=1)
        self.db.add(e_high)
        self.db.flush()
        self.db.add(e_low)
        self.db.flush()
        self.db.add(e_mid)
        self.db.flush()
        self.db.add(e_tie)
        self.db.commit()

        # Relationship order_by must break ties by PlaylistItem.id ASC
        self.db.refresh(pl)
        rel_ids = [e.item_id for e in pl.entries]
        expected = [self.items[3].id, self.items[1].id, self.items[2].id, self.items[0].id]
        self.assertEqual(rel_ids, expected)

        # Router GET /{id} matches exact order
        detail = pl_router.read_playlist(pl.id, db=self.db)
        self.assertEqual([x["id"] for x in detail["items"]], expected)

        # Remove an item -> positions compacted to dense 0..N-1
        crud.remove_playlist_item(self.db, pl.id, self.items[1].id)
        after_rm = crud.get_playlist_items(self.db, pl.id)
        self.assertEqual([x["position"] for x in after_rm], [0, 1, 2])
        self.assertEqual([x["id"] for x in after_rm], [self.items[3].id, self.items[2].id, self.items[0].id])

        # Partial reorder with duplicates -> no position collisions, dense 0..N-1
        crud.reorder_playlist_items(self.db, pl.id, [self.items[0].id, self.items[0].id])
        after_reorder = crud.get_playlist_items(self.db, pl.id)
        self.assertEqual([x["position"] for x in after_reorder], [0, 1, 2])
        self.assertEqual(
            [x["id"] for x in after_reorder],
            [self.items[0].id, self.items[3].id, self.items[2].id],
        )

        # Delete via cleanup_item_dependents (used by dissolve/delete) -> compacted
        crud.cleanup_item_dependents(self.db, [self.items[3].id], clear_playlists=True)
        self.db.commit()
        after_cleanup = crud.get_playlist_items(self.db, pl.id)
        self.assertEqual([x["position"] for x in after_cleanup], [0, 1])
        self.assertEqual([x["id"] for x in after_cleanup], [self.items[0].id, self.items[2].id])

        # Trash & restore preserves valid dense positions (no duplicates)
        trash_res = trash_service.trash_items(self.db, [self.items[0].id], actor="test")
        trash_id = trash_res["entries"][0]["id"]
        trash_service.restore_trash_entry(self.db, trash_id, actor="test")
        after_restore = crud.get_playlist_items(self.db, pl.id)
        positions = [x["position"] for x in after_restore]
        self.assertEqual(positions, list(range(len(after_restore))))

    def test_resolution_http_and_sqlite_fallback_and_precedence(self):
        pl = crud.create_playlist(self.db, "ronald \u00b7 switch \u00b7 kick")
        crud.add_playlist_items(self.db, pl.id, [it.id for it in self.items[:3]])

        seen_actors: list[str] = []
        server, base_url = self._start_playlist_http_server(seen_actors)
        try:
            # 1. HTTP path with X-Gaia-Actor
            with _temp_env(
                GAIA_TESTING="1",
                GAIA_URL=base_url,
                GAIA_DATABASE_URL=f"sqlite:///{self.db_path}",
                GAIA_ACTOR="pool-test-actor",
            ):
                resolved_items, meta = resolve_playlist_source({"type": "playlist", "id": pl.id, "name": "stale name"})
                self.assertEqual(meta["backend"], "http")
                self.assertEqual(meta["playlist_name"], "ronald \u00b7 switch \u00b7 kick")
                self.assertEqual([it["id"] for it in resolved_items], [it.id for it in self.items[:3]])
                self.assertIn("pool-test-actor", seen_actors)

            # 2. Live 404 from HTTP must NOT silently fall back to SQLite
            missing_id = 999999
            with _temp_env(
                GAIA_TESTING="1",
                GAIA_URL=base_url,
                GAIA_DATABASE_URL=f"sqlite:///{self.db_path}",
            ):
                with self.assertRaises(PlaylistResolutionError) as ctx:
                    resolve_playlist_source({"type": "playlist", "id": missing_id})
                self.assertEqual(ctx.exception.code, "playlist_not_found")
                self.assertIn("gaia playlist list", ctx.exception.hint)
        finally:
            server.shutdown()
            server.server_close()

        # 3. Read-only SQLite fallback when GAIA_DATABASE_URL is set and GAIA_URL is unset
        stale = [{"id": 999, "filepath": "/stale/wrong.wav", "name": "wrong.wav"}]
        graph = self._make_canonical_graph({"type": "playlist", "id": pl.id, "name": "old"}, stale_items=stale)
        with _temp_env(
            GAIA_TESTING="1",
            GAIA_URL=None,
            GAIA_DATABASE_URL=f"sqlite:///{self.db_path}",
        ):
            resolved_graph, resolved_meta = resolve_graph_playlist_sources(graph)
            self.assertEqual(len(resolved_meta), 1)
            self.assertEqual(resolved_meta[0]["backend"], "sqlite")
            self.assertEqual(resolved_meta[0]["playlist_id"], pl.id)
            pool_props = resolved_graph["nodes"][0]["properties"]
            # Precedence: live playlist wins over stale cached selected_items
            self.assertEqual([x["id"] for x in pool_props["selected_items"]], [it.id for it in self.items[:3]])
            self.assertEqual(pool_props["source"]["name"], "ronald \u00b7 switch \u00b7 kick")

    def test_missing_empty_unreachable_fail_fast_with_hint(self):
        empty_pl = crud.create_playlist(self.db, "empty-pool")

        with _temp_env(
            GAIA_TESTING="1",
            GAIA_URL=None,
            GAIA_DATABASE_URL=f"sqlite:///{self.db_path}",
        ):
            with self.assertRaises(PlaylistResolutionError) as ctx_empty:
                resolve_playlist_source({"type": "playlist", "id": empty_pl.id})
            self.assertEqual(ctx_empty.exception.code, "playlist_empty")
            self.assertTrue(ctx_empty.exception.hint)

            with self.assertRaises(PlaylistResolutionError) as ctx_missing:
                resolve_playlist_source({"type": "playlist", "id": 424242})
            self.assertEqual(ctx_missing.exception.code, "playlist_not_found")
            self.assertTrue(ctx_missing.exception.hint)

        # Unreachable with no DB
        with _temp_env(
            GAIA_TESTING="1",
            GAIA_URL="http://127.0.0.1:1",
            GAIA_DATABASE_URL=None,
        ):
            with self.assertRaises(PlaylistResolutionError) as ctx_unreach:
                resolve_playlist_source({"type": "playlist", "id": 1})
            self.assertEqual(ctx_unreach.exception.code, "gaia_unreachable")
            self.assertTrue(ctx_unreach.exception.hint)

    def test_explicit_gaia_url_and_http_500_do_not_fallback_to_local_db(self):
        from core.playlist_resolver import extract_pool_source
        from unittest import mock

        # Non-pool nodes with generic `source` property must be ignored by extract_pool_source
        self.assertIsNone(extract_pool_source({"id": "s1", "type": "sample", "properties": {"source": "gaia"}}))
        self.assertIsNotNone(
            extract_pool_source({"id": "p1", "type": "asset_filter", "properties": {"source": {"type": "playlist", "id": 1}}})
        )

        # Fake repo-local gaia.db should NEVER be consulted when explicit non-default GAIA_URL fails
        # or when GAIA returns HTTP 500 without explicit GAIA_DATABASE_URL.
        with mock.patch("core.gaia_connection.resolve_gaia_db_path", return_value=self.db_path):
            with _temp_env(
                GAIA_TESTING="1",
                GAIA_URL="http://10.255.255.1:9999",
                GAIA_DATABASE_URL=None,
            ):
                with mock.patch("core.playlist_resolver._fetch_playlist_http", side_effect=OSError("refused")):
                    with self.assertRaises(PlaylistResolutionError) as ctx_ext:
                        resolve_playlist_source({"type": "playlist", "id": 1})
                    self.assertEqual(ctx_ext.exception.code, "gaia_unreachable")

            class _Http500Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b'{"detail":"boom"}')
                def log_message(self, *args):
                    return

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _Http500Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with _temp_env(
                    GAIA_TESTING="1",
                    GAIA_URL=f"http://127.0.0.1:{port}",
                    GAIA_DATABASE_URL=None,
                ):
                    with self.assertRaises(PlaylistResolutionError) as ctx_500:
                        resolve_playlist_source({"type": "playlist", "id": 1})
                    self.assertEqual(ctx_500.exception.code, "gaia_http_error")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_static_pool_bypasses_resolution_and_validates(self):
        static_graph = self._make_canonical_graph(
            None,
            stale_items=[{"id": self.items[0].id, "filepath": str(self.files[0]), "name": "kick_a.wav"}],
        )
        ok, errs = validate_graph(static_graph)
        self.assertTrue(ok, errs)
        with _temp_env(GAIA_TESTING="1", GAIA_URL="http://127.0.0.1:1", GAIA_DATABASE_URL=None):
            out, meta = resolve_graph_playlist_sources(static_graph)
            self.assertIs(out, static_graph)  # zero-copy fast path
            self.assertEqual(meta, [])

        bad_graph = self._make_canonical_graph({"type": "folder", "id": -5})
        ok_bad, errs_bad = validate_graph(bad_graph)
        self.assertFalse(ok_bad)
        self.assertTrue(any("source" in e for e in errs_bad))

    def test_seed_determinism_reroll_and_snapshot_pinning_across_edit(self):
        pl = crud.create_playlist(self.db, "live-kicks")
        crud.add_playlist_items(self.db, pl.id, [self.items[0].id, self.items[1].id, self.items[2].id])
        base_graph = self._make_canonical_graph({"type": "playlist", "id": pl.id, "name": "live-kicks"})

        with _temp_env(GAIA_TESTING="1", GAIA_URL=None, GAIA_DATABASE_URL=f"sqlite:///{self.db_path}"):
            m1 = compile_any_to_audio_node_model(base_graph, seed=42)
            m2 = compile_any_to_audio_node_model(base_graph, seed=42)
            self.assertEqual(m1.children[0].filepath, m2.children[0].filepath)

            m_reroll = compile_any_to_audio_node_model(base_graph, seed=42, reroll="pools")
            self.assertIn(
                m_reroll.children[0].filepath,
                {str(f) for f in self.files[:3]},
            )

            # Capture a snapshot with a pinned filepath + playlist provenance
            resolved_before, _ = resolve_graph_playlist_sources(base_graph)
            pinned = json.loads(json.dumps(resolved_before))
            pinned["nodes"][1]["properties"]["filepath"] = str(self.files[0])
            pinned["nodes"][1]["properties"]["library_item_id"] = self.items[0].id
            snap = diff_snapshot(base_graph, pinned, snapshot_id="cut1", label="Cut 1")
            self.assertIn("playlists", snap["meta"])
            self.assertEqual(
                snap["meta"]["playlists"]["kick-pool"]["item_ids"],
                [self.items[0].id, self.items[1].id, self.items[2].id],
            )

            # Edit the live playlist (replace with item 3 only)
            crud.remove_playlist_item(self.db, pl.id, self.items[0].id)
            crud.remove_playlist_item(self.db, pl.id, self.items[1].id)
            crud.remove_playlist_item(self.db, pl.id, self.items[2].id)
            crud.add_playlist_items(self.db, pl.id, [self.items[3].id])

            # Without reroll: snapshot-pinned filepath survives playlist edit
            snap_applied = apply_snapshot(base_graph, snap)
            m_pinned = compile_any_to_audio_node_model(snap_applied)
            self.assertEqual(m_pinned.children[0].filepath, str(self.files[0]))

            # With --reroll pools: re-picks from the edited live playlist (item 3)
            m_live_reroll = compile_any_to_audio_node_model(snap_applied, reroll="pools")
            self.assertEqual(m_live_reroll.children[0].filepath, str(self.files[3]))

            # Dry-run CLI with snapshot detects drift
            g_path = self.root / "graph.json"
            s_path = self.root / "snap.json"
            g_path.write_text(json.dumps(base_graph), encoding="utf-8")
            s_path.write_text(json.dumps(snap), encoding="utf-8")
            res = self.runner.invoke(
                sin_cli.app,
                ["render", str(g_path), "--snapshot", str(s_path), "--dry-run", "--json"],
            )
            self.assertEqual(res.exit_code, 0, res.stdout)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["playlist_drifted"])
            self.assertEqual(payload["resolved_playlists"][0]["item_ids"], [self.items[3].id])

    def test_cli_library_verify_and_compose_validate(self):
        pl = crud.create_playlist(self.db, "verify-kicks")
        crud.add_playlist_items(self.db, pl.id, [self.items[0].id, self.items[1].id])
        g_path = self.root / "verify_graph.json"
        g_path.write_text(
            json.dumps(self._make_canonical_graph({"type": "playlist", "id": pl.id, "name": "verify-kicks"})),
            encoding="utf-8",
        )

        with _temp_env(GAIA_TESTING="1", GAIA_URL=None, GAIA_DATABASE_URL=f"sqlite:///{self.db_path}"):
            res_ok = self.runner.invoke(sin_cli.app, ["library", "verify", str(g_path), "--json"])
            self.assertEqual(res_ok.exit_code, 0, res_ok.stdout)
            rep = json.loads(res_ok.stdout)
            self.assertTrue(rep["verified"])
            self.assertEqual(rep["playlists"][0]["playlist_id"], pl.id)
            self.assertEqual(rep["verified_count"], 2)

            res_val = self.runner.invoke(sin_cli.app, ["compose", "validate", str(g_path), "--json"])
            self.assertEqual(res_val.exit_code, 0, res_val.stdout)
            val_rep = json.loads(res_val.stdout)
            self.assertTrue(val_rep["valid"])
            self.assertEqual(val_rep["resolved_playlists"][0]["item_ids"], [self.items[0].id, self.items[1].id])

            # Delete a file on disk -> library verify fails
            self.files[1].unlink()
            res_miss = self.runner.invoke(sin_cli.app, ["library", "verify", str(g_path), "--json"])
            self.assertEqual(res_miss.exit_code, 1)
            rep_miss = json.loads(res_miss.stdout)
            self.assertFalse(rep_miss["verified"])
            self.assertEqual(len(rep_miss["missing_references"]), 1)

            # Delete playlist -> library verify fails with playlist_not_found
            crud.delete_playlist(self.db, pl.id)
            res_del = self.runner.invoke(sin_cli.app, ["library", "verify", str(g_path), "--json"])
            self.assertEqual(res_del.exit_code, 1)
            rep_del = json.loads(res_del.stdout)
            self.assertEqual(rep_del["playlists"][0]["status"], "playlist_not_found")

    def test_shared_parity_fixture_python(self):
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "playlist_pool_parity.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        # Sorting unsorted DB rows by (position ASC, id ASC) must produce canonical_items order
        sorted_rows = sorted(fixture["db_rows_unsorted"], key=lambda r: (r["position"], r["id"]))
        self.assertEqual(
            [r["id"] for r in sorted_rows],
            [it["id"] for it in fixture["canonical_items"]],
        )
        node_id = fixture["node_id"]
        for seed in fixture["seeds"]:
            exp = fixture["expected"][str(seed)]
            self.assertEqual(
                get_pool_permutation_order(len(fixture["canonical_items"]), seed, node_id),
                exp["order"],
            )
            self.assertEqual(
                [it["id"] for it in permute_pool_items(fixture["canonical_items"], seed, node_id)],
                exp["ids"],
            )

    def test_gaia_cli_non_ascii_json_and_stdin_under_cp1252(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env["PYTHONUTF8"] = "0"
        pl_name = "ronald \u00b7 test"
        from core.api_errors import format_cli_error_json

        err_json = format_cli_error_json("not_found", f"Item '{pl_name}' not found")
        self.assertNotIn("\u00b7", err_json)
        self.assertIn("\\u00b7", err_json)
        self.assertEqual(json.loads(err_json)["message"], f"Item '{pl_name}' not found")

        proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8=0",
                "-c",
                "import sys; sys.stdin.reconfigure(encoding='utf-8', errors='replace'); from gaia.cli.formatters import print_json; print_json({'name': sys.stdin.read().strip()})",
            ],
            input=pl_name.encode("utf-8"),
            env=env,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        # Decoding raw bytes as cp1252 MUST still produce the exact Unicode string via \u00b7 escaping
        parsed = json.loads(proc.stdout.decode("cp1252"))
        self.assertEqual(parsed["data"]["name"], pl_name)


if __name__ == "__main__":
    unittest.main()
