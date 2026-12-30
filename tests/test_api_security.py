"""Regression tests for SIN API route imports (A1) and path containment / traversal guards (A2)."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

import api as sin_api
from ermes import AudioNodeModel
from tests.support import working_directory
from tests.test_gaia_agent_api import AsgiClient


def _write_wav(path: Path, sr: int = 8000, frames: int = 800) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    audio = np.full((frames, 1), 0.25, dtype=np.float32)
    sf.write(str(path), audio, sr, subtype="PCM_16")
    return path


class TestApiRendersAndPathSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sin-api-security-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.outside_secret = self.outside / "secret.txt"
        self.outside_secret.write_text("top-secret-data", encoding="utf-8")
        self.outside_wav = _write_wav(self.outside / "private.wav")
        self.client = AsgiClient(sin_api.app)

    def test_renders_file_returns_rendered_wav_and_404_for_missing_without_import_error(self) -> None:
        with working_directory(self.workspace):
            rendered = _write_wav(self.workspace / "exports" / "beat_001.wav")
            resp = self.client.get("/api/renders/file", params={"path": "exports/beat_001.wav"})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.content, rendered.read_bytes())

            missing = self.client.get("/api/renders/file", params={"path": "exports/does_not_exist.wav"})
            self.assertEqual(missing.status_code, 404, missing.text)

    def test_renders_file_blocks_traversal_outside_paths_symlinks_and_windows_paths(self) -> None:
        with working_directory(self.workspace):
            exports = self.workspace / "exports"
            exports.mkdir()
            (self.workspace / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
            (exports / "notes.txt").write_text("not audio", encoding="utf-8")
            evil_link = exports / "escape.wav"
            try:
                evil_link.symlink_to(self.outside_wav)
                symlink_supported = True
            except OSError:
                symlink_supported = False

            blocked_paths = [
                str(self.outside_secret),
                str(self.outside_wav),
                "../outside/private.wav",
                "exports/../../outside/private.wav",
                "exports/%2e%2e/%2e%2e/outside/private.wav",
                "exports/%252e%252e%252f%252e%252e%252foutside%252fprivate.wav",
                "exports\\..\\..\\outside\\private.wav",
                "exports/..%5c..%5coutside%5cprivate.wav",
                ".env",
                "exports/notes.txt",
                r"C:\Windows\System32\drivers\etc\hosts",
                r"\\evil-host\share\clip.wav",
                "//evil-host/share/clip.wav",
            ]
            if symlink_supported:
                blocked_paths.append("exports/escape.wav")

            for bad in blocked_paths:
                with self.subTest(path=bad):
                    resp = self.client.get("/api/renders/file", params={"path": bad})
                    self.assertIn(resp.status_code, (400, 403), f"Expected 4xx for {bad!r}, got {resp.status_code}: {resp.text}")

    def test_renders_export_validates_filename_and_blocks_traversal_and_symlinks(self) -> None:
        with working_directory(self.workspace):
            temp_renders = self.workspace / "temp_renders"
            good_wav = _write_wav(temp_renders / "ok_render.wav")

            bad_filenames = [
                "",
                ".",
                "..",
                "../outside/private.wav",
                "..\\outside\\private.wav",
                "sub/ok_render.wav",
                "sub\\ok_render.wav",
                str(self.outside_wav),
                "%2e%2e%2foutside%2fprivate.wav",
                "ok%5crender.wav",
                r"C:\temp\ok_render.wav",
                r"\\server\share\ok_render.wav",
                "evil:stream.wav",
            ]
            for bad in bad_filenames:
                with self.subTest(filename=bad):
                    resp = self.client.post("/api/renders/export", json={"filename": bad})
                    self.assertIn(resp.status_code, (400, 403), f"Expected 4xx for {bad!r}, got {resp.status_code}: {resp.text}")

            # Symlink inside temp_renders pointing outside must be rejected
            sym_src = temp_renders / "link_outside.wav"
            try:
                sym_src.symlink_to(self.outside_wav)
            except OSError:
                sym_src = None
            if sym_src is not None:
                resp = self.client.post("/api/renders/export", json={"filename": "link_outside.wav"})
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertTrue(self.outside_wav.is_file())

            # Legitimate move succeeds
            ok = self.client.post("/api/renders/export", json={"filename": "ok_render.wav"})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["file_url"], "/export/ok_render.wav")
            self.assertFalse(good_wav.exists())
            self.assertTrue((self.workspace / "export" / "ok_render.wav").is_file())

    def test_directories_containment_and_legitimate_listing(self) -> None:
        with working_directory(self.workspace):
            (self.workspace / "exports" / "stems").mkdir(parents=True)
            (self.workspace / ".hidden_dir").mkdir()
            sym_dir = self.workspace / "link_out"
            try:
                sym_dir.symlink_to(self.outside)
                symlink_supported = True
            except OSError:
                symlink_supported = False

            # Root listing disables parent traversal and omits hidden / escaping symlink dirs
            root_resp = self.client.get("/api/directories")
            self.assertEqual(root_resp.status_code, 200, root_resp.text)
            root_data = root_resp.json()
            self.assertEqual(root_data["current_path"], "")
            self.assertIsNone(root_data["parent_path"])
            self.assertIn("exports", root_data["directories"])
            self.assertNotIn(".hidden_dir", root_data["directories"])
            self.assertNotIn("link_out", root_data["directories"])

            # Subdirectory listing works and points parent back to workspace root
            sub_resp = self.client.get("/api/directories", params={"path": "exports"})
            self.assertEqual(sub_resp.status_code, 200, sub_resp.text)
            sub_data = sub_resp.json()
            self.assertEqual(sub_data["current_path"], "exports")
            self.assertEqual(sub_data["parent_path"], "")
            self.assertEqual(sub_data["directories"], ["stems"])

            # Non-existent subdir inside allowed root returns empty list cleanly for UI
            future_resp = self.client.get("/api/directories", params={"path": "exports/new_folder"})
            self.assertEqual(future_resp.status_code, 200, future_resp.text)
            self.assertEqual(future_resp.json()["directories"], [])

            # Escapes must return 4xx
            bad_dirs = [
                str(self.outside),
                "..",
                "../outside",
                "exports/../../outside",
                "%2e%2e%2foutside",
                "..\\outside",
                r"C:\Windows",
                r"\\server\share",
                "//server/share",
            ]
            if symlink_supported:
                bad_dirs.append("link_out")

            for bad in bad_dirs:
                with self.subTest(path=bad):
                    resp = self.client.get("/api/directories", params={"path": bad})
                    self.assertIn(resp.status_code, (400, 403), f"Expected 4xx for {bad!r}, got {resp.status_code}: {resp.text}")

    def test_audio_endpoints_allow_legitimate_roots_and_gaia_assets_but_block_outside(self) -> None:
        with working_directory(self.workspace):
            asset_wav = _write_wav(self.workspace / "assets" / "kick.wav")
            export_wav = _write_wav(self.workspace / "exports" / "bounce.wav")

            # Legitimate relative and absolute reads inside workspace assets/exports
            for valid_path in ("kick.wav", "assets/kick.wav", str(asset_wav), str(export_wav)):
                with self.subTest(valid_path=valid_path):
                    r_file = self.client.get("/api/audio/file", params={"filepath": valid_path})
                    self.assertEqual(r_file.status_code, 200, r_file.text)
                    r_meta = self.client.get("/api/audio/metadata", params={"filepath": valid_path})
                    self.assertEqual(r_meta.status_code, 200, r_meta.text)
                    self.assertGreater(r_meta.json()["duration_seconds"], 0.0)

            # Symlink inside assets pointing outside must be blocked
            escape_wav = self.workspace / "assets" / "escape.wav"
            try:
                escape_wav.symlink_to(self.outside_wav)
                symlink_supported = True
            except OSError:
                symlink_supported = False

            blocked = [
                str(self.outside_wav),
                str(self.outside_secret),
                "../outside/private.wav",
                "../../outside/private.wav",
                "..\\..\\outside\\private.wav",
                "%2e%2e%2foutside%2fprivate.wav",
                r"C:\Windows\win.ini",
                r"\\server\share\clip.wav",
            ]
            if symlink_supported:
                blocked.append("assets/escape.wav")

            for bad in blocked:
                with self.subTest(bad=bad):
                    for endpoint in ("/api/audio/file", "/api/audio/metadata", "/api/audio/peaks"):
                        resp = self.client.get(endpoint, params={"filepath": bad})
                        self.assertIn(resp.status_code, (400, 403), f"{endpoint}({bad!r}) -> {resp.status_code}: {resp.text}")

            # External reference registered in GAIA DB IS authorized to read
            gaia_db = self.root / "gaia_sec.db"
            conn = sqlite3.connect(str(gaia_db))
            conn.execute("CREATE TABLE vaults (id INTEGER PRIMARY KEY, storage_key TEXT, custom_path TEXT, custom_layout TEXT)")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, absolute_path TEXT, type TEXT)")
            custom_vault_dir = self.root / "portable_vault"
            vault_wav = _write_wav(custom_vault_dir / "stems" / "snare.wav")
            ext_ref_wav = _write_wav(self.root / "external_ref_dir" / "hat.wav")
            conn.execute(
                "INSERT INTO vaults (id, storage_key, custom_path, custom_layout) VALUES (1, 'portable', ?, 'vault')",
                (str(custom_vault_dir),),
            )
            conn.execute("INSERT INTO items (id, absolute_path, type) VALUES (10, ?, 'sample')", (str(ext_ref_wav),))
            conn.commit()
            conn.close()

            with mock.patch.object(sin_api, "_gaia_db_path", return_value=gaia_db):
                r_vault = self.client.get("/api/audio/file", params={"filepath": str(vault_wav)})
                self.assertEqual(r_vault.status_code, 200, r_vault.text)
                r_ext = self.client.get("/api/audio/file", params={"filepath": str(ext_ref_wav)})
                self.assertEqual(r_ext.status_code, 200, r_ext.text)
                # Unregistered outside file is still denied
                r_unreg = self.client.get("/api/audio/file", params={"filepath": str(self.outside_wav)})
                self.assertEqual(r_unreg.status_code, 403, r_unreg.text)

    def test_sequence_midi_and_render_export_path_validation(self) -> None:
        with working_directory(self.workspace):
            # Sequence & MIDI parse block outside paths
            resp_seq = self.client.post("/api/sequence/parse", json={"filepath": str(self.outside_secret)})
            self.assertEqual(resp_seq.status_code, 403, resp_seq.text)
            resp_mid = self.client.post("/api/midi/parse", json={"filepath": str(self.outside_secret)})
            self.assertEqual(resp_mid.status_code, 403, resp_mid.text)

            # Render export_directory and export_pattern reject traversal with 4xx (never 500)
            bad_dir_payload = AudioNodeModel(
                node_name="Track",
                node_type="track",
                bpm=120.0,
                total_bars=1.0,
                export_directory=str(self.outside),
                export_pattern="{name}_{idx}",
            )
            with self.assertRaises(sin_api.HTTPException) as ctx_dir:
                sin_api.resolve_render_export(bad_dir_payload)
            self.assertIn(ctx_dir.exception.status_code, (400, 403))

            bad_pat_payload = AudioNodeModel(
                node_name="Track",
                node_type="track",
                bpm=120.0,
                total_bars=1.0,
                export_directory="exports",
                export_pattern="../../escape_{idx}",
            )
            with self.assertRaises(sin_api.HTTPException) as ctx_pat:
                sin_api.resolve_render_export(bad_pat_payload)
            self.assertIn(ctx_pat.exception.status_code, (400, 403))


if __name__ == "__main__":
    unittest.main()
