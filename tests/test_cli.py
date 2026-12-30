"""Tests for the SIN command-line interface."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf
from typer.testing import CliRunner

from cli import app
from ermes.py.compiler import compile_any_to_audio_node_model

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures" / "canonical_graphs" / "drums"
ALL_CANONICAL_FIXTURES = [
    CANONICAL_FIXTURES_DIR / "drum_lab_trap_bounce.json",
    CANONICAL_FIXTURES_DIR / "drum_lab_dilla_lofi.json",
    CANONICAL_FIXTURES_DIR / "drum_lab_boom_bap_turnaround.json",
    CANONICAL_FIXTURES_DIR / "drum_lab_memphis_phonk.json",
    CANONICAL_FIXTURES_DIR / "drum_lab_west_coast_gfunk.json",
]
ALL_PRESETS = ALL_CANONICAL_FIXTURES


class TestSinCli(unittest.TestCase):
    """Test suite for SIN CLI commands, validation, interop, and headless rendering."""

    def setUp(self):
        self.runner = CliRunner()

    def test_cli_and_subcommands_help(self):
        """Consolidated test verifying root and all subcommands render help without errors."""
        invocations = [
            ([], ["serve", "render", "compose", "library"]),
            (["serve", "--help"], ["--host", "--port"]),
            (["render", "--help"], ["--out", "--dry-run", "--qa", "--stems", "--isolate"]),
            (["compose", "--help"], ["validate", "info", "compile", "convert"]),
            (["library", "--help"], ["search", "verify"]),
        ]
        for args, expected_tokens in invocations:
            result = self.runner.invoke(app, args if args else ["--help"])
            self.assertEqual(result.exit_code, 0, f"Help failed for args: {args}")
            for token in expected_tokens:
                self.assertIn(token, result.stdout)

    def test_compose_validate_presets(self):
        """All canonical presets must validate without topological or syntax errors."""
        for preset_path in ALL_PRESETS:
            self.assertTrue(preset_path.is_file(), f"Preset missing: {preset_path}")
            result = self.runner.invoke(app, ["compose", "validate", str(preset_path), "--json"])
            self.assertEqual(result.exit_code, 0, f"Validation failed on {preset_path}: {result.stdout}")
            payload = json.loads(result.stdout)
            self.assertTrue(payload.get("valid"))
            self.assertEqual(payload.get("errors"), [])

    def test_compose_validate_warnings_and_strict(self):
        """Unused audio-node properties emit non-fatal warnings by default, fatal in strict mode."""
        dummy_graph = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120, "total_bars": 4, "key": "C"},
            "output": "master",
            "nodes": [
                {
                    "id": "master",
                    "type": "track",
                    "properties": {
                        "node_name": "Master",
                        "unsupported_random_field": 42,
                        "chain": [{"type": "unknown_fx_filter_type", "enabled": True}],
                    },
                }
            ],
            "connections": [],
            "attachments": [],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(dummy_graph, tf)
            tf_path = Path(tf.name)

        try:
            # Non-strict: valid, but emits warnings in json payload
            result_lenient = self.runner.invoke(app, ["compose", "validate", str(tf_path), "--json"])
            self.assertEqual(result_lenient.exit_code, 0)
            data_lenient = json.loads(result_lenient.stdout)
            self.assertTrue(data_lenient["valid"])
            self.assertGreater(len(data_lenient["warnings"]), 0)

            # Strict: treated as invalid
            result_strict = self.runner.invoke(app, ["compose", "validate", str(tf_path), "--strict", "--json"])
            self.assertEqual(result_strict.exit_code, 1)
            data_strict = json.loads(result_strict.stdout)
            self.assertFalse(data_strict["valid"])
            self.assertTrue(any("Strict mode" in err for err in data_strict["errors"]))
        finally:
            if tf_path.is_file():
                tf_path.unlink()

    def test_compose_info_json(self):
        result = self.runner.invoke(app, ["compose", "info", str(ALL_PRESETS[0]), "--json"])
        self.assertEqual(result.exit_code, 0)
        info = json.loads(result.stdout)
        self.assertEqual(info["format"], "sin-graph")
        self.assertEqual(info["bpm"], 140)
        self.assertEqual(info["total_bars"], 16)
        self.assertEqual(info["key"], "Fm")
        self.assertEqual(info["total_nodes"], 25)

    def test_compose_compile(self):
        result = self.runner.invoke(app, ["compose", "compile", str(ALL_PRESETS[1])])
        self.assertEqual(result.exit_code, 0)
        model_dict = json.loads(result.stdout)
        self.assertEqual(model_dict["node_name"], "Master Output")
        self.assertEqual(model_dict["bpm"], 84.0)
        self.assertGreater(len(model_dict["children"]), 0)

    def test_render_dry_run_json(self):
        result = self.runner.invoke(app, ["render", str(ALL_PRESETS[0]), "--dry-run", "--json"])
        self.assertEqual(result.exit_code, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "success")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["bpm"], 140.0)
        self.assertEqual(payload["children_count"], 2)

    def test_compose_convert_auto_layout(self):
        result = self.runner.invoke(app, ["compose", "convert", str(ALL_PRESETS[2]), "--to", "workspace"])
        self.assertEqual(result.exit_code, 0)
        ws = json.loads(result.stdout)
        self.assertEqual(ws["version"], 2)
        nodes = ws["graph"]["nodes"]
        self.assertEqual(len(nodes), 25)
        for node in nodes:
            self.assertIn("pos", node)
            self.assertEqual(len(node["pos"]), 2)
            self.assertIsInstance(node["pos"][0], (int, float))
            self.assertIsInstance(node["pos"][1], (int, float))

    def _seed_preset_gaia_db(self, root: Path, presets: list[Path]) -> Path:
        """Create a self-contained SQLite DB containing every GAIA item ID referenced by presets."""
        item_ids: set[int] = set()
        for preset_path in presets:
            doc = json.loads(preset_path.read_text(encoding="utf-8"))
            for node in doc.get("nodes", []):
                for item in (node.get("properties") or {}).get("selected_items", []):
                    raw_id = item.get("id") if isinstance(item, dict) else item
                    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                        item_ids.add(raw_id)

        sr = 44100
        t = np.arange(int(sr * 0.08), dtype=np.float32) / float(sr)
        wav = (0.12 * np.sin(2.0 * np.pi * 160.0 * t) * np.exp(-30.0 * t)).astype(np.float32)
        wav_path = root / "preset_hit.wav"
        sf.write(str(wav_path), wav.reshape(-1, 1), sr, subtype="PCM_16")

        db_path = root / "preset_gaia.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE vaults (id INTEGER PRIMARY KEY, storage_key TEXT, name TEXT)")
            conn.execute(
                "CREATE TABLE items ("
                "id INTEGER PRIMARY KEY, vault_id INTEGER, absolute_path TEXT, "
                "type TEXT, storage_mode TEXT, availability TEXT, metadata_json TEXT"
                ")"
            )
            conn.execute("CREATE TABLE sample_items (id INTEGER PRIMARY KEY, bpm REAL, key TEXT)")
            conn.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE TABLE item_tags (item_id INTEGER, tag_id INTEGER)")
            conn.execute("INSERT INTO vaults (id, storage_key, name) VALUES (1, 'drums-vault', 'Drums Vault')")
            conn.executemany(
                "INSERT INTO items (id, vault_id, absolute_path, type, storage_mode, availability, metadata_json) "
                "VALUES (?, 1, ?, 'sample', 'managed', 'ready', '{}')",
                [(iid, str(wav_path)) for iid in sorted(item_ids)],
            )
            conn.executemany(
                "INSERT INTO sample_items (id, bpm, key) VALUES (?, 120.0, 'C')",
                [(iid,) for iid in sorted(item_ids)],
            )
            conn.commit()
        finally:
            conn.close()
        return db_path

    def test_library_search_json(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, _ = self._make_isolated_gaia_db(Path(td))
            db_url = f"sqlite:///{db_path.as_posix()}"
            env_patch = {"GAIA_DATABASE_URL": db_url}
            with mock.patch.dict(os.environ, env_patch, clear=False):
                os.environ.pop("GAIA_URL", None)
                result = self.runner.invoke(app, ["library", "search", "--tag", "Kick", "--limit", "3", "--json"])
            self.assertEqual(result.exit_code, 0, result.output)
            items = json.loads(result.stdout)
            self.assertIsInstance(items, list)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], 10)
            self.assertEqual(items[0]["vault"], "drums-vault")

    def test_library_verify_presets(self):
        presets = [ALL_PRESETS[0], ALL_PRESETS[3], ALL_PRESETS[4]]
        with tempfile.TemporaryDirectory() as td:
            db_path = self._seed_preset_gaia_db(Path(td), presets)
            db_url = f"sqlite:///{db_path.as_posix()}"
            with mock.patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                os.environ.pop("GAIA_URL", None)
                for preset in presets:
                    with self.subTest(preset=preset.name):
                        result = self.runner.invoke(app, ["library", "verify", str(preset), "--json"])
                        self.assertEqual(result.exit_code, 0, result.output)
                        report = json.loads(result.stdout)
                        self.assertTrue(report["verified"])
                        self.assertGreater(report["verified_count"], 0)
                        self.assertEqual(len(report["missing_references"]), 0)

    def test_render_canonical_preset_qa(self):
        """Render preset with automated QA metrics, verifying no clipping and proper duration."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = self._seed_preset_gaia_db(root, [ALL_PRESETS[3]])
            db_url = f"sqlite:///{db_path.as_posix()}"
            out_wav = root / "rendered_qa.wav"
            with mock.patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                os.environ.pop("GAIA_URL", None)
                result = self.runner.invoke(app, [
                    "render",
                    str(ALL_PRESETS[3]),
                    "-o", str(out_wav),
                    "--qa",
                    "--json",
                ])
            self.assertEqual(result.exit_code, 0, f"Render failed: {result.stdout}")
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "success")
            metrics = payload["metrics"]
            self.assertFalse(metrics["has_clipping"], f"Unexpected clipping detected: {metrics}")
            self.assertFalse(metrics["is_silent"], "Rendered audio is unexpectedly silent")
            self.assertGreater(metrics["duration_seconds"], 20.0)

    def test_workspace_save_bare_name_resolution(self):
        """CLI resolves workspace saves by bare name in saves/."""
        source_save = PROJECT_ROOT / "saves" / "0004.json"
        test_save = PROJECT_ROOT / "saves" / "_cli_test_bare_name.json"
        try:
            with open(source_save, "r", encoding="utf-8") as f:
                data = json.load(f)
            with open(test_save, "w", encoding="utf-8") as f:
                json.dump(data, f)

            # Test compose info with bare name
            result_info = self.runner.invoke(app, ["compose", "info", "_cli_test_bare_name", "--json"])
            self.assertEqual(result_info.exit_code, 0)
            info = json.loads(result_info.stdout)
            self.assertEqual(info["format"], "workspace-save")
            self.assertEqual(info["bpm"], 142)

            # Test render with bare name in dry-run mode
            result_render = self.runner.invoke(app, ["render", "_cli_test_bare_name", "--dry-run", "--json"])
            self.assertEqual(result_render.exit_code, 0)
            rendered = json.loads(result_render.stdout)
            self.assertEqual(rendered["status"], "success")
            self.assertTrue(rendered["dry_run"])
        finally:
            if test_save.is_file():
                test_save.unlink()

    def _make_isolated_gaia_db(self, root: Path) -> tuple[Path, Path]:
        db_path = root / "isolated_gaia.db"
        wav_a = root / "kick_a.wav"
        sf.write(str(wav_a), np.full((800, 1), 0.25, dtype=np.float32), 8000, subtype="PCM_16")
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE vaults (id INTEGER PRIMARY KEY, storage_key TEXT, name TEXT)")
        conn.execute(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, vault_id INTEGER, absolute_path TEXT, type TEXT, storage_mode TEXT, availability TEXT)"
        )
        conn.execute("CREATE TABLE sample_items (id INTEGER PRIMARY KEY, bpm REAL, key TEXT)")
        conn.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE item_tags (item_id INTEGER, tag_id INTEGER)")
        conn.executemany(
            "INSERT INTO vaults (id, storage_key, name) VALUES (?, ?, ?)",
            [(1, "drums-vault", "Drums Vault"), (2, "synths-vault", "Synths Vault")],
        )
        conn.executemany(
            "INSERT INTO items (id, vault_id, absolute_path, type, storage_mode, availability) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (10, 1, str(wav_a), "sample", "managed", "ready"),
                (20, 2, str(root / "synth_b.wav"), "sample", "managed", "ready"),
                (30, 1, None, "virtual", "virtual", "virtual"),
                (40, 1, None, "sample", "external_reference", "ready"),
            ],
        )
        conn.executemany("INSERT INTO sample_items (id, bpm, key) VALUES (?, ?, ?)", [(10, 128.0, "C"), (20, 140.0, "Am")])
        conn.execute("INSERT INTO tags (id, name) VALUES (1, 'Kick')")
        conn.execute("INSERT INTO item_tags (item_id, tag_id) VALUES (10, 1)")
        conn.commit()
        conn.close()
        return db_path, wav_a

    def test_library_search_unknown_vault_fails_consistently_http_and_sqlite(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, _ = self._make_isolated_gaia_db(Path(td))
            db_url = f"sqlite:///{db_path.as_posix()}"

            # 1. SQLite path: unknown vault exits non-zero instead of returning all vaults
            with mock.patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}, clear=False):
                os.environ.pop("GAIA_URL", None)
                bad = self.runner.invoke(app, ["library", "search", "--vault", "nonexistent-vault", "--json"])
                self.assertNotEqual(bad.exit_code, 0)
                self.assertIn("not found", bad.output.lower())

                # Valid vault matched by ID, case-insensitive storage_key, and name returns ONLY that vault
                for selector in ("1", "DRUMS-VAULT", "drums vault"):
                    with self.subTest(sqlite_selector=selector):
                        ok = self.runner.invoke(app, ["library", "search", "--vault", selector, "--type", "sample", "--json"])
                        self.assertEqual(ok.exit_code, 0, ok.output)
                        rows = json.loads(ok.stdout)
                        self.assertTrue(rows)
                        self.assertTrue(all(r["vault"] == "drums-vault" for r in rows))

            # 2. HTTP path: unknown vault exits non-zero and NEVER falls through to all vaults
            called_urls: list[str] = []

            class _FakeResp:
                def __init__(self, payload):
                    self._raw = json.dumps(payload).encode("utf-8")

                def read(self):
                    return self._raw

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def _fake_urlopen(url, timeout=1.0):
                called_urls.append(str(url))
                if str(url).endswith("/vaults/"):
                    return _FakeResp([
                        {"id": 1, "storage_key": "drums-vault", "name": "Drums Vault"},
                        {"id": 2, "storage_key": "synths-vault", "name": "Synths Vault"},
                    ])
                return _FakeResp({"items": [{"id": 10, "title": "Kick", "type": "sample", "vault": "drums-vault", "path": "/tmp/k.wav"}]})

            with mock.patch.dict(os.environ, {"GAIA_URL": "http://127.0.0.1:19999", "GAIA_DATABASE_URL": db_url}):
                with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    bad_http = self.runner.invoke(app, ["library", "search", "--vault", "no-such-vault", "--json"])
                    self.assertNotEqual(bad_http.exit_code, 0)
                    self.assertIn("not found", bad_http.output.lower())
                    # Must never have queried /catalog/query without a vault_id!
                    self.assertFalse(any("/catalog/query" in u for u in called_urls))

                    called_urls.clear()
                    ok_http = self.runner.invoke(app, ["library", "search", "--vault", "Drums Vault", "--json"])
                    self.assertEqual(ok_http.exit_code, 0, ok_http.output)
                    self.assertTrue(any("vault_id=1" in u for u in called_urls))

    def test_library_verify_handles_null_paths_and_virtual_items_without_traceback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, _ = self._make_isolated_gaia_db(root)
            db_url = f"sqlite:///{db_path.as_posix()}"

            # Graph with valid item (10) + virtual NULL-path item (30) + inline item -> passes, classifies virtual as skipped
            graph_ok = {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120, "total_bars": 2, "key": "C"},
                "output": "m",
                "nodes": [
                    {
                        "id": "pool",
                        "type": "asset_filter",
                        "properties": {
                            "selected_items": [
                                {"id": 10},
                                {"id": 30},
                                {"id": "inline:seq_1", "name": "Inline Pattern", "is_inline": True, "sequence": [1, 0, 1, 0]},
                            ]
                        },
                    },
                    {"id": "m", "type": "track", "properties": {"node_name": "Master"}},
                ],
                "connections": [],
                "attachments": [],
            }
            graph_ok_path = root / "verify_ok.json"
            graph_ok_path.write_text(json.dumps(graph_ok), encoding="utf-8")

            # Graph referencing sample item (40) with NULL disk path -> fails cleanly (exit 1, well-formed JSON, no TypeError)
            graph_bad = {
                **graph_ok,
                "nodes": [
                    {"id": "pool", "type": "asset_filter", "properties": {"selected_items": [{"id": 10}, {"id": 30}, {"id": 40}]}},
                    {"id": "m", "type": "track", "properties": {"node_name": "Master"}},
                ],
            }
            graph_bad_path = root / "verify_bad.json"
            graph_bad_path.write_text(json.dumps(graph_bad), encoding="utf-8")

            with mock.patch.dict(os.environ, {"GAIA_DATABASE_URL": db_url}):
                res_ok = self.runner.invoke(app, ["library", "verify", str(graph_ok_path), "--json"])
                self.assertEqual(res_ok.exit_code, 0, res_ok.output)
                rep_ok = json.loads(res_ok.stdout)
                self.assertTrue(rep_ok["verified"])
                self.assertEqual(rep_ok["verified_count"], 1)
                self.assertEqual(len(rep_ok["skipped_references"]), 2)
                self.assertTrue(all(r["status"] == "virtual" for r in rep_ok["skipped_references"]))
                self.assertEqual(rep_ok["missing_references"], [])

                res_bad = self.runner.invoke(app, ["library", "verify", str(graph_bad_path), "--json"])
                self.assertEqual(res_bad.exit_code, 1, res_bad.output)
                self.assertNotIn("Traceback", res_bad.output)
                rep_bad = json.loads(res_bad.stdout)
                self.assertFalse(rep_bad["verified"])
                self.assertEqual(rep_bad["verified_count"], 1)
                self.assertEqual(len(rep_bad["skipped_references"]), 1)
                self.assertEqual(len(rep_bad["missing_references"]), 1)
                self.assertEqual(rep_bad["missing_references"][0]["id"], 40)
                self.assertEqual(rep_bad["missing_references"][0]["status"], "missing_path")

    def _write_test_tone(self, path: Path, freq: float, amp: float = 0.3, sr: int = 8000, seconds: float = 0.5) -> Path:
        t = np.arange(int(sr * seconds), dtype=np.float32) / float(sr)
        wave = (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)
        sf.write(str(path), wave.reshape(-1, 1), sr, subtype="FLOAT")
        return path

    def test_render_qa_fails_on_silence_and_clipping_and_passes_on_clean_audio(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            clean_wav = self._write_test_tone(root / "clean.wav", freq=220.0, amp=0.25)
            hot_wav = self._write_test_tone(root / "hot.wav", freq=220.0, amp=1.0)

            def _make_graph(filepath: str | None, gain_db: float = 0.0) -> Path:
                nodes = [
                    {
                        "id": "src",
                        "type": "sample",
                        "properties": {"node_name": "Tone", "filepath": filepath, "sample_type": "loop", "gain": gain_db},
                    }
                    if filepath
                    else {"id": "src", "type": "track", "properties": {"node_name": "Empty"}},
                    {"id": "master", "type": "track", "properties": {"node_name": "Master", "total_bars": 1}},
                ]
                doc = {
                    "format": "sin-graph",
                    "version": 1,
                    "settings": {"bpm": 120, "total_bars": 1, "key": "C"},
                    "output": "master",
                    "nodes": nodes,
                    "connections": [{"from": "src", "to": "master", "type": "audio"}],
                    "attachments": [],
                }
                p = root / f"qa_{'silent' if not filepath else ('clip' if gain_db > 0 else 'ok')}.json"
                p.write_text(json.dumps(doc), encoding="utf-8")
                return p

            silent_graph = _make_graph(None)
            clip_graph = _make_graph(str(hot_wav), gain_db=12.0)
            clean_graph = _make_graph(str(clean_wav), gain_db=0.0)

            # Silent -> --qa fails with exit code 1
            r_silent = self.runner.invoke(app, ["render", str(silent_graph), "-o", str(root / "s.wav"), "--qa", "--json"])
            self.assertEqual(r_silent.exit_code, 1, r_silent.output)
            p_silent = json.loads(r_silent.stdout)
            self.assertEqual(p_silent["status"], "qa_failed")
            self.assertFalse(p_silent["qa"]["passed"])
            self.assertTrue(p_silent["metrics"]["is_silent"])

            # Clipping -> --qa fails with exit code 1
            r_clip = self.runner.invoke(app, ["render", str(clip_graph), "-o", str(root / "c.wav"), "--qa", "--json"])
            self.assertEqual(r_clip.exit_code, 1, r_clip.output)
            p_clip = json.loads(r_clip.stdout)
            self.assertEqual(p_clip["status"], "qa_failed")
            self.assertFalse(p_clip["qa"]["passed"])
            self.assertTrue(p_clip["metrics"]["has_clipping"])

            # Clean -> --qa passes with exit code 0
            r_clean = self.runner.invoke(app, ["render", str(clean_graph), "-o", str(root / "ok.wav"), "--qa", "--json"])
            self.assertEqual(r_clean.exit_code, 0, r_clean.output)
            p_clean = json.loads(r_clean.stdout)
            self.assertEqual(p_clean["status"], "success")
            self.assertTrue(p_clean["qa"]["passed"])

    def test_render_overrides_seed_reroll_bpm_key_bars_reach_child_nodes_deterministically(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            samples = [
                self._write_test_tone(root / f"tone_{i}.wav", freq=180.0 + i * 70.0, amp=0.3, seconds=0.25)
                for i in range(8)
            ]
            pool_items = [{"id": f"ext:t{i}", "is_external": True, "source": "external", "filepath": str(s)} for i, s in enumerate(samples)]
            graph = {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120, "total_bars": 4, "key": "C"},
                "output": "master",
                "nodes": [
                    {
                        "id": "pool",
                        "type": "asset_filter",
                        "properties": {
                            "selected_items": pool_items,
                            "playbackMode": "Random",
                            "refresh_mode": "global",
                            "seed": 10,
                            "output_value": str(samples[0]),
                        },
                    },
                    {
                        "id": "src",
                        "type": "sample",
                        "properties": {
                            "node_name": "Pool Sample",
                            "filepath": str(samples[0]),
                            "sample_type": "one_shot",
                            "key": "C",
                            "key_match_mode": "follow",
                            "key_match_algorithm": "nearest",
                            "key_match_transpose": 0.0,
                            "bpm": 120,
                            "target_bpm": 120,
                        },
                    },
                    {
                        "id": "rnd",
                        "type": "random",
                        "properties": {
                            "seed": 10,
                            "destinations": [
                                {"id": "v", "paramKey": "velocity", "minPercent": -50, "maxPercent": 0, "baseValue": 0.8, "enabled": True}
                            ],
                        },
                    },
                    {
                        "id": "seq",
                        "type": "sequence",
                        "properties": {
                            "node_name": "Pattern",
                            "total_bars": 4,
                            "step_length": 0.25,
                            "play_mode": "trigger",
                            "seed": 10,
                            "sequence": [1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0],
                        },
                    },
                    {"id": "master", "type": "track", "properties": {"node_name": "Master", "total_bars": 4}},
                ],
                "connections": [
                    {"from": "src", "to": "seq", "type": "audio"},
                    {"from": "seq", "to": "master", "type": "audio"},
                ],
                "attachments": [
                    {"owner": "src", "modifier": "pool", "type": "asset_pool"},
                    {"owner": "seq", "modifier": "rnd", "type": "random"},
                ],
            }
            graph_path = root / "overrides_graph.json"
            graph_path.write_text(json.dumps(graph), encoding="utf-8")

            # 1. No overrides -> unchanged defaults
            m_default = compile_any_to_audio_node_model(graph)
            self.assertEqual(m_default.bpm, 120.0)
            self.assertEqual(m_default.total_bars, 4.0)
            self.assertEqual(m_default.children[0].total_bars, 4.0)
            self.assertEqual(m_default.children[0].children[0].transpose, 0.0)
            self.assertEqual(m_default.children[0].children[0].filepath, str(samples[0]))

            # 2. --bpm, --key, --bars reach child nodes
            m_over = compile_any_to_audio_node_model(graph, bpm=150.0, key="D", bars=2.0)
            self.assertEqual(m_over.bpm, 150.0)
            self.assertEqual(m_over.total_bars, 2.0)
            seq_node = m_over.children[0]
            smp_node = seq_node.children[0]
            self.assertEqual(seq_node.bpm, 150.0)
            self.assertEqual(seq_node.total_bars, 2.0)
            self.assertEqual(smp_node.bpm, 150.0)
            self.assertEqual(smp_node.target_bpm, 150.0)
            self.assertEqual(smp_node.transpose, 2.0)  # C -> D is +2 semitones

            # 3. Same --seed -> identical compiled slots/steps; different --seed -> different pool/steps
            m_s1a = compile_any_to_audio_node_model(graph, seed=101)
            m_s1b = compile_any_to_audio_node_model(graph, seed=101)
            self.assertEqual(m_s1a.model_dump(), m_s1b.model_dump())

            different_found = False
            for alt_seed in (202, 303, 404, 505):
                m_alt = compile_any_to_audio_node_model(graph, seed=alt_seed)
                if (
                    m_alt.children[0].children[0].filepath != m_s1a.children[0].children[0].filepath
                    and m_alt.children[0].step_parameters != m_s1a.children[0].step_parameters
                ):
                    different_found = True
                    break
            self.assertTrue(different_found, "Different --seed values must yield different pool items and step parameters")

            # 4. --reroll scopes work deterministically and selectively
            m_reroll_pools = compile_any_to_audio_node_model(graph, reroll="pools")
            self.assertNotEqual(m_reroll_pools.children[0].children[0].seed, m_default.children[0].children[0].seed)
            self.assertEqual(m_reroll_pools.children[0].step_parameters, m_default.children[0].step_parameters)

            m_reroll_patterns = compile_any_to_audio_node_model(graph, reroll="patterns")
            self.assertEqual(m_reroll_patterns.children[0].children[0].filepath, m_default.children[0].children[0].filepath)
            self.assertNotEqual(m_reroll_patterns.children[0].step_parameters, m_default.children[0].step_parameters)

            m_reroll_global_1 = compile_any_to_audio_node_model(graph, reroll="global")
            m_reroll_global_2 = compile_any_to_audio_node_model(graph, reroll="global")
            self.assertEqual(m_reroll_global_1.model_dump(), m_reroll_global_2.model_dump())
            self.assertNotEqual(m_reroll_global_1.children[0].step_parameters, m_default.children[0].step_parameters)

            # 5. End-to-end CLI render confirms determinism, duration scaling, and invalid --reroll rejection
            out_a = root / "seed_a.wav"
            out_b = root / "seed_b.wav"
            out_short = root / "short.wav"
            r1 = self.runner.invoke(app, ["render", str(graph_path), "-o", str(out_a), "--seed", "77", "--bars", "1", "--bpm", "120", "--json"])
            r2 = self.runner.invoke(app, ["render", str(graph_path), "-o", str(out_b), "--seed", "77", "--bars", "1", "--bpm", "120", "--json"])
            r3 = self.runner.invoke(app, ["render", str(graph_path), "-o", str(out_short), "--seed", "77", "--bars", "1", "--bpm", "240", "--json"])
            self.assertEqual(r1.exit_code, 0, r1.output)
            self.assertEqual(r2.exit_code, 0, r2.output)
            self.assertEqual(r3.exit_code, 0, r3.output)
            self.assertEqual(out_a.read_bytes(), out_b.read_bytes())
            # 1 bar @ 120 BPM = 2.0s; 1 bar @ 240 BPM = 1.0s
            self.assertAlmostEqual(json.loads(r1.stdout)["metrics"]["duration_seconds"], 2.0, delta=0.1)
            self.assertAlmostEqual(json.loads(r3.stdout)["metrics"]["duration_seconds"], 1.0, delta=0.1)

            r_bad_reroll = self.runner.invoke(app, ["render", str(graph_path), "--reroll", "bogus", "--dry-run"])
            self.assertNotEqual(r_bad_reroll.exit_code, 0)
            self.assertIn("invalid --reroll", r_bad_reroll.output.lower())

    def test_haze_and_switch_fixtures_dry_run_key_and_operators(self):
        cases = [
            (PROJECT_ROOT / "saves" / "HAZE.json", "Dm"),
            (PROJECT_ROOT / "saves" / "SWITCH.json", "F#m"),
        ]
        for fixture_path, expected_key in cases:
            if not fixture_path.is_file():
                continue
            with self.subTest(fixture=fixture_path.name):
                res = self.runner.invoke(app, ["render", str(fixture_path), "--dry-run", "--json"])
                self.assertEqual(res.exit_code, 0, res.output)
                payload = json.loads(res.stdout)
                self.assertEqual(payload["key"], expected_key)
                self.assertGreater(payload["field_operators_count"], 0)
                self.assertGreater(payload["pool_queries_count"], 0)

    def test_status_reports_runtime_python_and_stretch_backend(self):
        res = self.runner.invoke(app, ["status", "--json"])
        self.assertEqual(res.exit_code, 0, res.output)
        payload = json.loads(res.stdout)
        runtime = payload.get("runtime")
        self.assertIsInstance(runtime, dict)
        self.assertTrue(runtime.get("python"))
        self.assertTrue(runtime.get("python_version"))
        self.assertIsInstance(runtime.get("in_venv"), bool)
        sb = runtime.get("stretch_backend")
        self.assertIsInstance(sb, dict)
        self.assertIn(sb.get("active"), ("rubberband", "librosa_fallback"))
        self.assertIn("rubberband_available", sb)


if __name__ == "__main__":
    unittest.main()
