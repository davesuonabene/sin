"""Tests for the ERMES sin-snapshot engine."""

import unittest
from ermes.py.snapshot import apply_snapshot, diff_snapshot, validate_snapshot, SNAPSHOT_FORMAT


class TestErmesSnapshot(unittest.TestCase):
    def setUp(self):
        self.base_graph = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 4.0},
            "output": "master",
            "nodes": [
                {
                    "id": "src-1",
                    "type": "sample",
                    "properties": {
                        "filepath": "files/kick.wav",
                        "crop_start": 0.0,
                        "crop_end": 1.0,
                    },
                },
                {
                    "id": "ch-1",
                    "type": "track",
                    "properties": {
                        "node_name": "Kick Bus",
                        "chain": [
                            {"id": "pre", "type": "gain", "enabled": true if hasattr(__builtins__, 'true') else True, "params": {"gain": 1.0}},
                            {"id": "fader", "type": "gain", "enabled": True, "params": {"gain": 0.8}},
                            {"id": "mute", "type": "gain", "enabled": False, "params": {"gain": 0.0}},
                        ],
                    },
                },
                {
                    "id": "master",
                    "type": "track",
                    "role": "master",
                    "properties": {"node_name": "Master Output"},
                },
            ],
            "connections": [
                {"from": "src-1", "to": "ch-1", "type": "audio"},
                {"from": "ch-1", "to": "master", "type": "audio"},
            ],
        }

    def test_apply_snapshot_overrides_properties(self):
        snapshot = {
            "format": SNAPSHOT_FORMAT,
            "version": 1,
            "id": "cut-1",
            "label": "Cut 1",
            "root": "master",
            "overrides": {
                "src-1": {"crop_start": 0.25, "crop_end": 0.75},
                "ch-1": {
                    "chain.fader.params.gain": 0.5,
                    "chain.mute.enabled": True,
                },
            },
        }

        resolved = apply_snapshot(self.base_graph, snapshot)

        # Base graph is not mutated
        self.assertEqual(self.base_graph["nodes"][0]["properties"]["crop_start"], 0.0)

        # Resolved graph has snapshot overrides
        src_props = resolved["nodes"][0]["properties"]
        self.assertEqual(src_props["crop_start"], 0.25)
        self.assertEqual(src_props["crop_end"], 0.75)

        ch_chain = resolved["nodes"][1]["properties"]["chain"]
        fader = next(m for m in ch_chain if m["id"] == "fader")
        mute = next(m for m in ch_chain if m["id"] == "mute")
        self.assertEqual(fader["params"]["gain"], 0.5)
        self.assertTrue(mute["enabled"])

    def test_apply_transient_overrides_on_top(self):
        snapshot = {
            "format": SNAPSHOT_FORMAT,
            "version": 1,
            "id": "cut-1",
            "overrides": {
                "ch-1": {"chain.fader.params.gain": 0.5},
            },
        }
        transient = {
            "ch-1": {"chain.fader.params.gain": 0.99},
        }

        resolved = apply_snapshot(self.base_graph, snapshot, transient_overrides=transient)
        fader = next(m for m in resolved["nodes"][1]["properties"]["chain"] if m["id"] == "fader")
        self.assertEqual(fader["params"]["gain"], 0.99)

    def test_diff_snapshot_computes_minimal_delta(self):
        modified = apply_snapshot(
            self.base_graph,
            {
                "overrides": {
                    "src-1": {"crop_start": 0.3},
                    "ch-1": {"chain.mute.enabled": True},
                }
            },
        )

        diff = diff_snapshot(self.base_graph, modified, "cut-diff", "Cut Diff")
        self.assertEqual(diff["format"], SNAPSHOT_FORMAT)
        self.assertEqual(diff["id"], "cut-diff")
        self.assertEqual(diff["overrides"]["src-1"], {"crop_start": 0.3})
        self.assertEqual(diff["overrides"]["ch-1"], {"chain.mute.enabled": True})

    def test_validate_snapshot(self):
        valid_snap = {
            "format": SNAPSHOT_FORMAT,
            "version": 1,
            "id": "snap-ok",
            "overrides": {"src-1": {"crop_start": 0.1}},
        }
        is_valid, errors = validate_snapshot(self.base_graph, valid_snap)
        self.assertTrue(is_valid)
        self.assertEqual(errors, [])

        invalid_snap = {
            "format": "wrong-format",
            "id": "",
            "overrides": "not-a-dict",
        }
        is_valid, errors = validate_snapshot(self.base_graph, invalid_snap)
        self.assertFalse(is_valid)
        self.assertTrue(len(errors) >= 2)

    def test_graph_to_workspace_preserves_positions_dimensions_and_hide_show(self):
        from ermes.py.compiler import collect_graph_warnings, compute_auto_layout_positions, graph_to_workspace

        doc = {
            "format": "sin-graph",
            "version": 1,
            "settings": {"bpm": 120.0, "total_bars": 4.0, "key": "C"},
            "output": "master",
            "nodes": [
                {
                    "id": "src-1",
                    "type": "sample",
                    "name": "Kick",
                    "position": [111, 222],
                    "properties": {
                        "filepath": "files/kick.wav",
                        "visualization_enabled": False,
                        "visual_width": 260,
                        "visual_height": 90,
                        "color": "#ef4444",
                    },
                },
                {
                    "id": "ch-1",
                    "type": "track",
                    "name": "Kick Bus",
                    "position": [333, 444],
                    "properties": {
                        "node_name": "Kick Bus",
                        "visualization_enabled": True,
                        "visual_width": 310,
                        "visual_height": 115,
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
            "connections": [
                {"from": "src-1", "to": "ch-1", "type": "audio"},
                {"from": "ch-1", "to": "master", "type": "audio"},
            ],
        }

        positions = compute_auto_layout_positions(doc)
        self.assertEqual(positions["src-1"], (111, 222))
        self.assertEqual(positions["ch-1"], (333, 444))
        self.assertIn("master", positions)

        ws = graph_to_workspace(doc)
        ws_by_cid = {n["properties"]["canonical_id"]: n for n in ws["graph"]["nodes"]}
        self.assertEqual(ws_by_cid["src-1"]["pos"], [111, 222])
        self.assertEqual(ws_by_cid["src-1"]["size"], [44, 44])
        self.assertFalse(ws_by_cid["src-1"]["properties"]["visualization_enabled"])
        self.assertEqual(ws_by_cid["ch-1"]["pos"], [333, 444])
        self.assertEqual(ws_by_cid["ch-1"]["size"], [310, 115])
        self.assertTrue(ws_by_cid["ch-1"]["properties"]["visualization_enabled"])

        warnings = collect_graph_warnings(doc)
        self.assertEqual(warnings, [])

    def test_apply_snapshot_on_workspace_dict_keys_by_canonical_id_and_syncs_slot(self):
        ws = {
            "version": 1,
            "graph": {
                "nodes": [
                    {
                        "id": 1,
                        "type": "Audio/Sample",
                        "properties": {
                            "canonical_id": "src-1",
                            "filepath": "files/kick_base.wav",
                            "crop_start": 0.0,
                            "crop_end": 1.0,
                            "active_slot": 0,
                            "slots": [{"slot": 0, "filepath": "files/kick_base.wav", "crop_start": 0.0}],
                        },
                    },
                    {
                        "id": 2,
                        "type": "Audio/Track",
                        "properties": {
                            "canonical_id": "ch-1",
                            "node_name": "Kick Bus",
                            "chain": [
                                {"id": "post_1", "type": "gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                            ],
                        },
                    },
                ],
                "links": [[1, 1, 0, 2, 0, "audio"]],
                "extra": {"global_parameters": {"bpm": 120.0, "total_bars": 4.0, "key": "C"}, "main_preview": {"node_id": 2}},
            },
        }
        snap = {
            "format": SNAPSHOT_FORMAT,
            "version": 1,
            "id": "ws-cut",
            "overrides": {
                "src-1": {"filepath": "files/kick_alt.wav", "crop_start": 0.25},
                "ch-1": {"chain.post_1.params.gain_db": -6.0},
            },
        }

        resolved = apply_snapshot(ws, snap)
        src_props = resolved["graph"]["nodes"][0]["properties"]
        self.assertEqual(src_props["filepath"], "files/kick_alt.wav")
        self.assertEqual(src_props["crop_start"], 0.25)
        self.assertEqual(src_props["slots"][0]["filepath"], "files/kick_alt.wav")
        self.assertEqual(src_props["slots"][0]["crop_start"], 0.25)
        post = resolved["graph"]["nodes"][1]["properties"]["chain"][0]
        self.assertEqual(post["params"]["gain_db"], -6.0)
        # Original workspace dict is not mutated
        self.assertEqual(ws["graph"]["nodes"][0]["properties"]["filepath"], "files/kick_base.wav")

    def test_cli_render_workspace_with_snapshot_file_id_and_label(self):
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys
        import tempfile
        import numpy as np
        import soundfile as sf

        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wav_a = str(tmp_dir / "a.wav")
            wav_b = str(tmp_dir / "b.wav")
            sf.write(wav_a, np.full((8000, 2), 0.25, dtype=np.float32), 8000)
            sf.write(wav_b, np.full((8000, 2), 0.5, dtype=np.float32), 8000)

            base_graph = {
                "format": "sin-graph",
                "version": 1,
                "settings": {"bpm": 120.0, "total_bars": "auto", "key": "C"},
                "output": "master",
                "nodes": [
                    {
                        "id": "src-1",
                        "type": "sample",
                        "properties": {
                            "node_name": "Kick",
                            "filepath": wav_a,
                            "crop_start": 0.0,
                            "crop_end": 1.0,
                            "chain": [
                                {"id": "post_1", "type": "gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                            ],
                        },
                    },
                    {
                        "id": "master",
                        "type": "track",
                        "role": "master",
                        "properties": {
                            "node_name": "Master",
                            "chain": [
                                {"id": "m_post", "type": "gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                            ],
                        },
                    },
                ],
                "connections": [{"from": "src-1", "to": "master", "type": "audio"}],
            }
            snap = {
                "format": SNAPSHOT_FORMAT,
                "version": 1,
                "id": "snap-vertigo",
                "label": "VERTIGO CUT",
                "overrides": {
                    "src-1": {
                        "filepath": wav_b,
                        "field_operators.chain.post_1.gain_db": "0 at(0.2..0.4, -3, 10ms)",
                    },
                },
            }
            ws_with_state = {
                "version": 1,
                "graph": {
                    "nodes": [
                        {
                            "id": 1,
                            "type": "Audio/Sample",
                            "properties": {
                                "canonical_id": "src-1",
                                "filepath": wav_a,
                                "chain": [
                                    {"id": "post_1", "type": "gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                                ],
                            },
                        },
                        {
                            "id": 2,
                            "type": "Audio/Track",
                            "properties": {
                                "canonical_id": "master",
                                "role": "master",
                                "is_main_preview": True,
                                "chain": [
                                    {"id": "m_post", "type": "gain", "enabled": True, "fixed": True, "params": {"gain_db": 0.0, "gain": 1.0}},
                                ],
                            },
                        },
                    ],
                    "links": [[1, 1, 0, 2, 0, "audio"]],
                    "extra": {"global_parameters": {"bpm": 120.0, "total_bars": -1, "key": "C"}, "main_preview": {"node_id": 2}},
                },
                "snapshots_state": {
                    "base_graph": base_graph,
                    "snapshots": [snap],
                    "active_snapshot_id": None,
                },
            }
            ws_no_state = {
                "version": 1,
                "graph": ws_with_state["graph"],
            }

            ws_state_path = tmp_dir / "ws_state.json"
            ws_fallback_path = tmp_dir / "ws_fallback.json"
            snap_path = tmp_dir / "snap.json"
            ws_state_path.write_text(json.dumps(ws_with_state), encoding="utf-8")
            ws_fallback_path.write_text(json.dumps(ws_no_state), encoding="utf-8")
            snap_path.write_text(json.dumps(snap), encoding="utf-8")

            env = {**os.environ, "GAIA_TESTING": "1"}
            for ws_file, snap_arg in (
                (ws_state_path, str(snap_path)),
                (ws_state_path, "snap-vertigo"),
                (ws_state_path, "VERTIGO CUT"),
                (ws_fallback_path, str(snap_path)),
            ):
                proc = subprocess.run(
                    [sys.executable, "-B", str(repo_root / "cli.py"), "render", str(ws_file), "--snapshot", snap_arg, "--dry-run", "--json"],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, f"{ws_file.name} {snap_arg}: {proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertTrue(payload.get("gain_automations"), f"{ws_file.name} {snap_arg}: missing gain_automations")
                first = next(iter(payload["gain_automations"].values()))[0]
                self.assertEqual(first["expression"], "0 at(0.2..0.4, -3, 10ms)")


if __name__ == "__main__":
    unittest.main()
