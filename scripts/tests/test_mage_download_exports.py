import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

spec = importlib.util.spec_from_file_location(
    "mage_download_exports", Path(__file__).resolve().parents[1] / "mage_download_exports.py"
)
exports = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exports)


class MageDownloadExportsTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            "hash": "a" * 32,
            "type": "image",
            "url": f"https://cdn3.mage.space/image/{'a' * 32}.jpg",
            "architecture_config": {"prompt": "A brass automaton"},
            "embedding": [0.1, 0.2],
        }

    def test_deduplicates_exports_and_skips_videos(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "export.json"
            path.write_text(json.dumps({"creations": [self.row, {"type": "video"}]}))
            original = path.read_bytes()
            self.assertEqual(exports.read_exports([path, path]), [self.row])
            self.assertEqual(path.read_bytes(), original)
            path.write_text(json.dumps({"creations": [self.row, {**self.row, "id": "changed"}]}))
            with self.assertRaisesRegex(ValueError, "Conflicting metadata"):
                exports.read_exports([path])

    def test_groups_exact_prompts_and_reuses_topics(self):
        other = {**self.row, "hash": "b" * 32}
        catalog = {"groups": [{"prompt": "A brass automaton", "directory": "characters/automaton"}]}
        groups = exports.group_images([self.row, other], catalog)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][0], Path("characters/automaton"))
        self.assertEqual(groups[0][2], [self.row, other])
        self.assertEqual(exports.group_images([self.row]), exports.group_images([self.row]))
        catalog["groups"][0]["directory"] = "../escape"
        with self.assertRaisesRegex(ValueError, "Unsafe group directory"):
            exports.group_images([self.row], catalog)

    def test_partial_rerun_preserves_catalog_groups_and_hashes(self):
        catalog = {"groups": [
            {"prompt": "A brass automaton", "directory": "characters/automaton",
             "image_count": 1, "hashes": ["b" * 32], "topic": "characters"},
            {"prompt": "A factory", "directory": "workshops/factory",
             "image_count": 1, "hashes": ["c" * 32]},
        ]}
        groups = exports.group_images([self.row], catalog)
        index = exports.make_index(groups, catalog)
        self.assertEqual(index["distinct_prompt_count"], 2)
        self.assertEqual(index["image_count"], 3)
        self.assertEqual(index["groups"][0]["hashes"], ["b" * 32, "a" * 32])
        self.assertEqual(index["groups"][0]["topic"], "characters")
        self.assertEqual(index["groups"][1], catalog["groups"][1])
        self.assertEqual(catalog["groups"][0]["hashes"], ["b" * 32])
        self.assertEqual(exports.make_index(groups, index), index)

    def test_downloads_and_resumes_without_embedding(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "fixture.jpg"
            Image.new("RGB", (2, 2)).save(fixture)
            response = Mock()
            response.headers = {"Content-Type": "image/jpeg"}
            response.iter_content.return_value = [fixture.read_bytes()]
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            target = Path(folder) / "archive" / "image.jpg"
            with patch.object(exports.requests, "get", return_value=response) as get:
                exports.download_image(self.row, target)
                exports.download_image(self.row, target)
                get.assert_called_once()
            self.assertEqual(target.read_bytes(), fixture.read_bytes())
            metadata = json.loads(target.with_suffix(".json").read_text())
            self.assertEqual(metadata, {k: v for k, v in self.row.items() if k != "embedding"})
            self.assertIn("embedding", self.row)
            target.with_suffix(".json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "Existing sidecar differs"):
                exports.download_image(self.row, target)

    def test_failed_download_cleans_partial_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "image.jpg"
            response = Mock()
            response.headers = {"Content-Type": "image/jpeg"}
            response.iter_content.return_value = [b"not an image"]
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with patch.object(exports.requests, "get", return_value=response), patch.object(exports.time, "sleep"):
                with self.assertRaises(OSError):
                    exports.download_image(self.row, target)
            self.assertFalse(target.exists())
            self.assertFalse(target.with_suffix(".jpg.part").exists())
            self.assertFalse(target.with_suffix(".json").exists())


if __name__ == "__main__":
    unittest.main()
