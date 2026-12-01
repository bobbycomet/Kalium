import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from kalium.wabbajack import ModlistInfo, read_modlist_info, normalize_game_type


class WabbajackTests(unittest.TestCase):
    def test_normalizes_common_game_type_names(self):
        self.assertEqual(normalize_game_type("SkyrimSpecialEdition"), "Skyrim Special Edition")
        self.assertEqual(normalize_game_type("Wabbajack.GameType.SkyrimSpecialEdition"), "Skyrim Special Edition")
        self.assertEqual(normalize_game_type("FalloutNewVegas"), "Fallout New Vegas")
        self.assertIsNone(normalize_game_type("UnsupportedGame"))

    def test_reads_modlist_manifest_and_archive_sources(self):
        data = {
            "Name": "Example",
            "Author": "Tester",
            "Version": "1.0",
            "GameType": "SkyrimSpecialEdition",
            "Description": "",
            "Website": "",
            "IsNSFW": False,
            "Archives": [
                {"State": {"$type": "NexusDownloader+State"}, "Size": 10},
                {"State": {"$type": "ManualDownloader+State"}, "Size": "20"},
                "unexpected",
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "example.wabbajack"
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("modlist", json.dumps(data))
            info = read_modlist_info(path)

        self.assertIsInstance(info, ModlistInfo)
        self.assertEqual(info.name, "Example")
        self.assertEqual(info.game_name, "Skyrim Special Edition")
        self.assertEqual(info.archive_count, 3)
        self.assertEqual(info.sources, {"Nexus": 1, "Manual": 1})
        self.assertEqual(info.download_size, 30)


if __name__ == "__main__":
    unittest.main()
