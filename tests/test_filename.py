import unittest

from utils.filename import sanitize_filename, youtube_title


class YoutubeTitleTest(unittest.TestCase):
    def test_keeps_characters_that_only_filenames_forbid(self):
        title = "I'm sick :( | aion 2 / petit? \"valo\" 🎄"
        self.assertEqual(youtube_title(title), title)

    def test_replaces_angle_brackets(self):
        self.assertEqual(youtube_title("PP TIME -> <3"), "PP TIME -＞ ＜3")

    def test_long_title_is_cut_but_suffix_survives(self):
        title = youtube_title("中" * 140, " (part 2)")
        self.assertEqual(len(title), 100)
        self.assertTrue(title.endswith("... (part 2)"))

    def test_emoji_counted_conservatively(self):
        title = youtube_title("🎄" * 80)
        self.assertLessEqual(len(title.encode("utf-16-le")) // 2, 100)

    def test_exactly_100_characters_is_untouched(self):
        self.assertEqual(youtube_title("a" * 100), "a" * 100)

    def test_control_characters_removed(self):
        self.assertEqual(youtube_title("a\nb\x00c"), "a b c")


class SanitizeFilenameTest(unittest.TestCase):
    def test_illegal_characters_and_emoji(self):
        self.assertEqual(
            sanitize_filename("PP TIME -> SPOOKY: STREAM 👻"),
            "PP TIME -_ SPOOKY_ STREAM",
        )

    def test_falls_back_when_nothing_left(self):
        self.assertEqual(sanitize_filename("🎄", fallback="x_1"), "x_1")
