import unittest

from kalium.game_finder.known_games import find_by_title
from kalium.game_finder.vdf_parse import AppManifest


class GameFinderTests(unittest.TestCase):
    def test_state_flags_installed_bit_is_detected(self):
        self.assertTrue(AppManifest("489830", "Skyrim SE", "Skyrim Special Edition", 4).is_installed())
        self.assertTrue(AppManifest("489830", "Skyrim SE", "Skyrim Special Edition", 1030).is_installed())
        self.assertFalse(AppManifest("489830", "Skyrim SE", "Skyrim Special Edition", 0).is_installed())

    def test_steam_display_title_matches_known_game(self):
        self.assertEqual(
            find_by_title("The Elder Scrolls V: Skyrim").name,
            "Skyrim",
        )
        self.assertEqual(
            find_by_title("The Elder Scrolls V: Skyrim Special Edition").name,
            "Skyrim Special Edition",
        )
        self.assertEqual(find_by_title("Fallout: New Vegas").name, "Fallout New Vegas")

    def test_partial_title_does_not_create_false_match(self):
        self.assertIsNone(find_by_title("Totally Unrelated Game"))


if __name__ == "__main__":
    unittest.main()
