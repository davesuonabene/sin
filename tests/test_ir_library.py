"""Tests for GAIA-owned Impulse Response (IR) library and read-only SIN endpoints."""

from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np
import soundfile as sf
from fastapi import HTTPException


class IrLibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_ir_dir = os.environ.get("SIN_IR_DIR")
        os.environ["SIN_IR_DIR"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_ir_dir is None:
            os.environ.pop("SIN_IR_DIR", None)
        else:
            os.environ["SIN_IR_DIR"] = self._old_ir_dir
        self._tmp.cleanup()

    def test_list_ir_library_is_strictly_read_only(self) -> None:
        from core.ir_library import default_irs_directory, list_ir_library, user_irs_directory

        sub = Path(self._tmp.name) / "uncreated_store"
        os.environ["SIN_IR_DIR"] = str(sub)
        self.assertFalse(sub.exists())
        inv = list_ir_library()
        self.assertEqual(inv["items"], [])
        self.assertFalse(default_irs_directory().exists())
        self.assertFalse(user_irs_directory().exists())

    def test_ensure_default_irs_and_user_folder_and_security(self) -> None:
        from core.ir_library import (
            MAX_IR_DURATION_SEC,
            compute_ir_preview,
            ensure_default_irs,
            list_ir_library,
            load_ir_audio,
            resolve_ir_path,
            user_irs_directory,
        )

        res1 = ensure_default_irs()
        self.assertEqual(res1["total_defaults"], 16)
        self.assertEqual(len(res1["created"]), 16)
        self.assertEqual(len(res1["skipped"]), 0)

        # Idempotent second call skips existing files
        res2 = ensure_default_irs()
        self.assertEqual(len(res2["created"]), 0)
        self.assertEqual(len(res2["skipped"]), 16)

        inv = list_ir_library()
        defaults = [i for i in inv["items"] if i["scope"] == "default"]
        self.assertEqual(len(defaults), 16)
        cats = {i["category"] for i in defaults}
        self.assertEqual(cats, {"reverb", "slap", "lofi_phone", "reamp"})
        for item in defaults:
            self.assertLessEqual(item["duration_sec"], MAX_IR_DURATION_SEC)
            self.assertFalse(item["truncated"])

        # Add a flat user IR and a >4s user IR inside a category subfolder
        usr_dir = user_irs_directory()
        sf.write(str(usr_dir / "my_plate.wav"), np.full((2400, 2), 0.1, dtype=np.float32), 48000, subtype="PCM_16")
        cat_dir = usr_dir / "cabs"
        cat_dir.mkdir(parents=True, exist_ok=True)
        long_sig = np.zeros((48000 * 5, 1), dtype=np.float32)
        long_sig[0, 0] = 0.5
        long_sig[-10, 0] = 0.5
        sf.write(str(cat_dir / "long_cab.wav"), long_sig, 48000, subtype="PCM_16")

        inv2 = list_ir_library()
        users = {i["id"]: i for i in inv2["items"] if i["scope"] == "user"}
        self.assertIn("user:my_plate.wav", users)
        self.assertIn("user:cabs/long_cab.wav", users)
        self.assertFalse(users["user:my_plate.wav"]["truncated"])
        self.assertTrue(users["user:cabs/long_cab.wav"]["truncated"])
        self.assertEqual(users["user:cabs/long_cab.wav"]["effective_duration_sec"], MAX_IR_DURATION_SEC)

        # Path traversal rejection
        self.assertIsNone(resolve_ir_path("default:../user/my_plate.wav"))
        self.assertIsNone(resolve_ir_path("user:../../etc/passwd"))
        self.assertIsNotNone(resolve_ir_path("default:reverb/small_room.wav"))
        self.assertIsNotNone(resolve_ir_path("user:cabs/long_cab.wav"))

        # Load caps >4s IR cleanly and computes positive auto-gain
        ir_audio, ag = load_ir_audio(resolve_ir_path("user:cabs/long_cab.wav"), target_sr=48000)
        self.assertEqual(ir_audio.shape, (2, 48000 * 4))
        self.assertGreater(ag, 1.0)
        self.assertLessEqual(ag, 20.0)

        # Preview endpoint data
        prev = compute_ir_preview("default:lofi_phone/telephone_handset.wav", columns=64, spec_bins=32)
        self.assertIsNotNone(prev)
        self.assertEqual(len(prev["peaks"]), 64)
        self.assertEqual(len(prev["spectrum_db"]), 32)
        self.assertEqual(prev["channels"], 1)

    def test_gaia_and_sin_ir_endpoints(self) -> None:
        import api as sin_api
        from core.ir_library import ensure_default_irs
        from gaia.routers import irs as gaia_irs_router

        ensure_default_irs()

        g_list = gaia_irs_router.get_ir_library()
        self.assertEqual(len(g_list["items"]), 16)

        g_prev = gaia_irs_router.get_ir_preview(ir_id="default:reamp/british_stack_4x12.wav", columns=128, spec_bins=64)
        self.assertEqual(len(g_prev["peaks"]), 128)
        self.assertEqual(len(g_prev["spectrum_db"]), 64)

        s_list = sin_api.list_dsp_irs()
        self.assertEqual(len(s_list["items"]), 16)

        s_prev = sin_api.preview_dsp_ir(ir_id="default:lofi_phone/telephone_handset.wav", columns=64, spec_bins=32)
        self.assertEqual(len(s_prev["peaks"]), 64)

        with self.assertRaises(HTTPException) as ctx:
            sin_api.preview_dsp_ir(ir_id="default:does_not_exist.wav")
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
