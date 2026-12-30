import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import os
import unittest
from unittest.mock import patch
import json
from pathlib import Path

import api
from tests.support import GaiaTestCase, integration


class GaiaContainerLibraryTestCase(unittest.TestCase):
    def test_prepare_and_filter_library_preserves_external_paths(self):
        """Verify prepare_and_filter_library does not overwrite valid absolute paths with root-joined paths."""
        raw_items = [
            {
                "id": 999,
                "type": "collection",
                "name": "Test Collection",
                "absolute_path": "C:/Projects/Project1",
                "contents": [
                    {
                        "id": 1001,
                        "title": "External Recording.wav",
                        "absolute_path": "D:/External/Sounds/rec.wav",
                        "relative_path": "rec.wav",
                        "folder": "field",
                        "is_external": True,
                        "type": "sample",
                    },
                    {
                        "id": 1002,
                        "title": "Nested Sample.wav",
                        "relative_path": "drums/snare.wav",
                        "type": "sample",
                    },
                ],
            }
        ]

        # Call get_library's internal preparation or simulate via prepare_and_filter_library logic
        # We can run api.get_library with a mocked response returning raw_items
        mock_response_data = json.dumps(raw_items).encode("utf-8")
        class FakeResponse:
            def __init__(self, data):
                self.data = data
                self.status = 200
            def read(self):
                return self.data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        with patch.dict(os.environ, {"GAIA_URL": "http://127.0.0.1:8001"}, clear=False), \
             patch("urllib.request.urlopen", return_value=FakeResponse(mock_response_data)):
            with patch.object(api, "_get_gaia_vaults", return_value=[]):
                res = api.get_library(vault_id=99)
                files = res.get("files", [])
                self.assertEqual(len(files), 1)
                project = files[0]
                contents = project.get("contents", [])
                self.assertEqual(len(contents), 2)

                ext_item = next(c for c in contents if c.get("id") == 1001)
                self.assertEqual(ext_item["absolute_path"], "D:/External/Sounds/rec.wav")
                self.assertEqual(ext_item["folder"], "field")
                self.assertTrue(ext_item["is_external"])

                nested_item = next(c for c in contents if c.get("id") == 1002)
                self.assertEqual(nested_item["folder"], "drums")


class GaiaLibraryFallbackHermeticTestCase(GaiaTestCase):
    def test_sqlite_fallback_reads_isolated_gaia_database(self):
        """The offline SQLite path lists items from whichever GAIA database it is given."""
        from gaia import models

        audio_path = self.write_audio(self.asset_store, "fixture-kick.wav")
        sample = models.SampleItem(absolute_path=str(audio_path), vault_id=self.vault.id, bpm=120, key="C")
        sample.tags.append(models.Tag(name="Kick"))
        self.db.add(sample)
        self.db.commit()

        with (
            patch("urllib.request.urlopen", side_effect=OSError("Gaia API offline")),
            patch.object(api, "_gaia_db_path", return_value=self.temp_path / "test.db"),
        ):
            files = api.get_library().get("files", [])

        listed = next((f for f in files if f.get("id") == sample.id), None)
        self.assertIsNotNone(listed, f"fixture sample missing from fallback listing: {files}")
        self.assertEqual(Path(listed["absolute_path"]).name, "fixture-kick.wav")


if __name__ == "__main__":
    unittest.main()
