import unittest

from kalium.jackify import (
    PINNED_VERSION,
    parse_version,
    is_newer,
)


class JackifyTests(unittest.TestCase):
    def test_pinned_release_tracks_current_public_release_but_remains_fallback(self):
        self.assertEqual(PINNED_VERSION, "0.8.2")

    def test_parse_version(self):
        self.assertEqual(parse_version("Jackify version 0.8.2"), "0.8.2")
        self.assertEqual(parse_version("build: 123\nJackify version 0.8.2\n", strict=True), "0.8.2")

    def test_version_comparison(self):
        self.assertTrue(is_newer("0.8.2", "0.8.1.3"))
        self.assertFalse(is_newer("0.8.1.3", "0.8.2"))


if __name__ == "__main__":
    unittest.main()
