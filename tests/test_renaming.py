# -*- coding: utf-8 -*-
"""renaming.py: how a track file name is built, and renaming a set of files at once.

Run with:  python -m unittest discover -s tests -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "skills" / "music-library-tagger" / "scripts"))

import renaming  # noqa: E402

P = "{nn}. {title}.{ext}"


class Names(unittest.TestCase):
    def test_default_pattern(self):
        self.assertEqual(renaming.DEFAULT_PATTERN, P)
        self.assertEqual(renaming.build_name(P, 11, 2, "I Cried for You", "mp3"),
                         "11. I Cried for You.mp3")

    def test_number_is_padded_to_width(self):
        self.assertEqual(renaming.build_name(P, 2, 2, "Red", "flac"), "02. Red.flac")
        self.assertEqual(renaming.build_name(P, 2, 3, "Red", "mp3"), "002. Red.mp3")

    def test_longer_token_is_a_minimum_width(self):
        self.assertEqual(renaming.build_name("{nnn} - {title}.{ext}", 2, 2, "Red", "mp3"),
                         "002 - Red.mp3")

    def test_extension_is_lowercased(self):
        self.assertEqual(renaming.build_name(P, 1, 2, "Red", "MP3"), "01. Red.mp3")

    def test_no_name_without_number_or_title(self):
        self.assertIsNone(renaming.build_name(P, None, 2, "Red", "mp3"))
        self.assertIsNone(renaming.build_name(P, 1, 2, "", "mp3"))
        self.assertIsNone(renaming.build_name(P, 1, 2, " ?. ", "mp3"))

    def test_width_follows_track_count(self):
        self.assertEqual([renaming.number_width(n) for n in (9, 99, 100, 1000)],
                         [2, 2, 3, 4])

    def test_forbidden_characters(self):
        self.assertEqual(renaming.safe_title('A: B/C\\D|E "F" <G> H?*.'),
                         "A - B-C-D-E 'F' (G) H")
        self.assertEqual(renaming.safe_title("a\tb\x00  c"), "a b c")

    def test_reserved_device_name(self):
        self.assertEqual(renaming.build_name("{title}.{ext}", None, 2, "CON", "mp3"),
                         "CON_.mp3")

    def test_substituted_title_is_not_expanded_again(self):
        self.assertEqual(renaming.build_name(P, 1, 2, "{nn} {ext}", "mp3"),
                         "01. {nn} {ext}.mp3")

    def test_unusable_patterns(self):
        for bad in ("{nn}.mp3", "{title}", "x.{ext}", "{nn}/{title}.{ext}",
                    "{nn}: {title}.{ext}", "{foo} {title}.{ext}"):
            with self.subTest(bad), self.assertRaises(ValueError):
                renaming.check_pattern(bad)
        renaming.check_pattern(P)


class RenameAll(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mlt-ren-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make(self, name, body):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def contents(self):
        return {n: Path(self.tmp, n).read_text() for n in os.listdir(self.tmp)}

    def test_swap(self):
        a, b = self.make("a.mp3", "A"), self.make("b.mp3", "B")
        renaming.rename_all([(a, b), (b, a)])
        self.assertEqual(self.contents(), {"a.mp3": "B", "b.mp3": "A"})

    def test_case_only(self):
        a = self.make("red.mp3", "A")
        renaming.rename_all([(a, os.path.join(self.tmp, "Red.mp3"))])
        self.assertEqual(self.contents(), {"Red.mp3": "A"})

    def test_rollback(self):
        a, b = self.make("a.mp3", "A"), self.make("b.mp3", "B")
        real, calls = os.rename, []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) == 3:
                raise OSError("locked")
            real(src, dst)

        with mock.patch("os.rename", flaky), self.assertRaises(OSError):
            renaming.rename_all([(a, os.path.join(self.tmp, "c.mp3")),
                                 (b, os.path.join(self.tmp, "d.mp3"))])
        self.assertEqual(self.contents(), {"a.mp3": "A", "b.mp3": "B"})

    def failing_rename(self, errors):
        """os.rename that raises errors[n] on its n-th call."""
        real, calls = os.rename, []

        def rename(src, dst):
            calls.append(src)
            if len(calls) in errors:
                raise errors[len(calls)]
            real(src, dst)
        return mock.patch("os.rename", rename)

    def pairs(self):
        return [(self.make("a.mp3", "A"), os.path.join(self.tmp, "c.mp3")),
                (self.make("b.mp3", "B"), os.path.join(self.tmp, "d.mp3"))]

    def test_interrupt_rolls_back(self):
        pairs = self.pairs()
        with self.failing_rename({3: KeyboardInterrupt()}), self.assertRaises(KeyboardInterrupt):
            renaming.rename_all(pairs)
        self.assertEqual(self.contents(), {"a.mp3": "A", "b.mp3": "B"})

    def test_failed_rollback_goes_on_and_names_what_is_stranded(self):
        pairs = self.pairs()
        # The third rename fails, then so does the first step of the rollback.
        with self.failing_rename({3: OSError("locked"), 4: OSError("still locked")}), \
                self.assertRaises(renaming.Stranded) as caught:
            renaming.rename_all(pairs)
        left = self.contents()
        self.assertEqual(left.pop("a.mp3"), "A")
        (tmp, body), = left.items()
        self.assertEqual(body, "B")
        self.assertIn(tmp, str(caught.exception))
        self.assertIn("b.mp3", str(caught.exception))

    def test_existing_target_is_never_overwritten(self):
        a = self.make("a.mp3", "A")
        b = self.make("b.mp3", "B")
        with self.assertRaises(OSError):
            renaming.rename_all([(a, b)])
        self.assertEqual(self.contents(), {"a.mp3": "A", "b.mp3": "B"})


if __name__ == "__main__":
    unittest.main()
