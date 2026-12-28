# -*- coding: utf-8 -*-
"""options.rename_pattern: apply renames tracks, and --restore brings the names back.

Run with:  python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from audio_fixtures import write_mp3  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402

SCRIPT = (Path(__file__).resolve().parents[1]
          / "skills" / "music-library-tagger" / "scripts" / "apply_plan.py")
PATTERN = "{nn}. {title}.{ext}"
FOLDER = "1974 - Red"


class Library(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mlt-rename-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = Path(self.tmp) / "Band"
        self.disc = self.root / FOLDER
        self.disc.mkdir(parents=True)
        for name, mark in (("01.mp3", b"A"), ("02.mp3", b"B")):
            self.track(name, mark)
        (self.disc / "01.lrc").write_text("words", encoding="utf-8")

    def track(self, name, mark):
        """A track whose audio ends in `mark`, so it can be followed across renames."""
        path = self.disc / name
        write_mp3(path, album="old", title="old " + mark.decode(), cover=None)
        with open(path, "ab") as f:
            f.write(b"MARK" + mark)

    def plan(self, tracks=None, pattern=PATTERN, **extra):
        tracks = tracks or [("01.mp3", 1, "Red"), ("02.mp3", 2, "Fallen Angel")]
        options = {"cover_embed": False, "cover_folder_jpg": False}
        if pattern:
            options["rename_pattern"] = pattern
        path = Path(self.tmp) / "plan.json"
        path.write_text(json.dumps({
            "root": str(self.root), "options": options,
            "albums": [{"album": "Red", "album_path": FOLDER, "discs": [{
                "path": FOLDER,
                "tracks": [dict({"file": f, "track": n, "title": t}, **extra)
                           for f, n, t in tracks]}]}],
        }), encoding="utf-8")
        return path

    def run_script(self, *args, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPT)] + [str(a) for a in args],
                              capture_output=True, encoding="utf-8")
        out = done.stdout + done.stderr
        self.assertEqual(done.returncode == 0, ok, out)
        return out

    def apply(self, plan, *args, **kw):
        return self.run_script("--plan", plan, *args, **kw)

    def names(self):
        return sorted(os.listdir(self.disc))

    def state(self):
        return {n: (self.disc / n).read_bytes() for n in self.names()}

    def mark(self, name):
        return (self.disc / name).read_bytes()[-1:]

    def title(self, name):
        return str(ID3(self.disc / name)["TIT2"])

    def backups(self):
        return sorted((self.root / ".music-tagger").glob("tags_backup_*.json"))

    def swap_plan(self):
        (self.disc / "01.lrc").unlink()
        return self.plan([("01.mp3", 2, "new A"), ("02.mp3", 1, "new B")],
                         pattern="{nn}.{ext}")


class Apply(Library):
    def test_renames_track_and_lyrics(self):
        self.apply(self.plan())
        self.assertEqual(self.names(),
                         ["01. Red.lrc", "01. Red.mp3", "02. Fallen Angel.mp3"])
        self.assertEqual(self.title("01. Red.mp3"), "Red")
        self.assertEqual(self.mark("01. Red.mp3"), b"A")

    def test_no_pattern_keeps_names(self):
        self.apply(self.plan(pattern=None))
        self.assertEqual(self.names(), ["01.lrc", "01.mp3", "02.mp3"])

    def test_preview_changes_nothing(self):
        before = self.state()
        out = self.apply(self.plan(pattern=None), "--dry-run", "--preview-names", PATTERN)
        self.assertIn("01.mp3 -> 01. Red.mp3", out)
        self.assertEqual(self.state(), before)

    def test_preview_requires_dry_run(self):
        before = self.state()
        self.apply(self.plan(), "--preview-names", PATTERN, ok=False)
        self.assertEqual(self.state(), before)

    def test_unusable_pattern_changes_nothing(self):
        before = self.state()
        self.apply(self.plan(pattern="{title}"), ok=False)
        self.assertEqual(self.state(), before)

    def test_taken_target_aborts_everything(self):
        (self.disc / "01. red.mp3").write_bytes(b"someone else's")
        before = self.state()
        out = self.apply(self.plan(), ok=False)
        self.assertIn("01. Red.mp3", out)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.backups(), [])

    def test_duplicate_targets_abort(self):
        before = self.state()
        self.apply(self.plan([("01.mp3", 1, "Red"), ("02.mp3", 1, "RED")]), ok=False)
        self.assertEqual(self.state(), before)

    def test_width_from_track_total(self):
        self.apply(self.plan(track_total=120))
        self.assertIn("001. Red.mp3", self.names())

    def test_full_run_after_pilot(self):
        plan = self.plan()
        self.apply(plan, "--limit", "1")
        out = self.apply(plan)
        self.assertNotIn("missing file", out)
        self.assertEqual(self.names(),
                         ["01. Red.lrc", "01. Red.mp3", "02. Fallen Angel.mp3"])

    def test_full_run_after_swap_pilot(self):
        plan = self.swap_plan()
        self.apply(plan)
        self.apply(plan)
        self.assertEqual((self.mark("02.mp3"), self.title("02.mp3")), (b"A", "new A"))
        self.assertEqual((self.mark("01.mp3"), self.title("01.mp3")), (b"B", "new B"))

    def test_playlist_warning(self):
        (self.disc / "list.m3u").write_text("01.mp3\n", encoding="utf-8")
        out = self.apply(self.plan())
        self.assertIn("list.m3u", out)
        self.assertEqual((self.disc / "list.m3u").read_text(encoding="utf-8"), "01.mp3\n")


class Restore(Library):
    def restore(self, *args):
        return self.run_script("--restore", self.backups()[-1], *args)

    def test_restore_brings_names_back(self):
        self.apply(self.plan())
        self.restore()
        self.assertEqual(self.names(), ["01.lrc", "01.mp3", "02.mp3"])
        self.assertEqual(self.title("01.mp3"), "old A")

    def test_restore_case_only(self):
        (self.disc / "01.lrc").unlink()
        (self.disc / "01.mp3").rename(self.disc / "red.mp3")
        self.apply(self.plan([("red.mp3", 1, "Red")], pattern="{title}.{ext}"))
        self.assertIn("Red.mp3", self.names())
        self.restore()
        self.assertIn("red.mp3", self.names())

    def test_restore_twice(self):
        self.apply(self.swap_plan())
        self.restore()
        self.restore()
        self.assertEqual((self.mark("01.mp3"), self.mark("02.mp3")), (b"A", b"B"))
        self.assertEqual(self.title("01.mp3"), "old A")

    def test_restore_dry_run(self):
        self.apply(self.plan())
        before = self.state()
        out = self.restore("--dry-run")
        self.assertIn("would restore tags on 2 files", out)
        self.assertNotIn("missing", out)
        self.assertEqual(self.state(), before)

    def test_restore_leaves_a_blocked_name_alone(self):
        self.apply(self.plan())
        (self.disc / "01.mp3").write_bytes(b"new arrival")
        self.restore()
        self.assertEqual((self.disc / "01.mp3").read_bytes(), b"new arrival")
        self.assertEqual(self.title("01. Red.mp3"), "Red")
        self.assertEqual(self.title("02.mp3"), "old B")


class AcrossRuns(Library):
    def restore(self, *args, **kw):
        return self.run_script("--restore", self.backups()[-1], *args, **kw)

    def test_edited_pilot_album_stops_the_run(self):
        self.apply(self.swap_plan())
        before = self.state()
        edited = self.plan([("01.mp3", 2, "fixed A"), ("02.mp3", 1, "new B")],
                           pattern="{nn}.{ext}")
        self.assertIn("renamed.json", self.apply(edited, ok=False))
        self.assertEqual(self.state(), before)

    def test_blocked_restore_stays_pending(self):
        self.apply(self.plan())
        (self.disc / "01.mp3").write_bytes(b"new arrival")
        self.restore()
        self.restore()
        self.assertEqual((self.disc / "01.mp3").read_bytes(), b"new arrival")
        (self.disc / "01.mp3").unlink()
        self.restore()
        self.assertEqual(self.title("01.mp3"), "old A")
        self.assertNotIn("01. Red.mp3", self.names())

    def test_restoring_the_second_run_keeps_the_first_findable(self):
        first = self.plan()
        self.apply(first)
        second = self.plan(pattern="{nn} - {title}.{ext}")
        self.apply(second)
        # Two runs within a second are numbered "_2", which sorts before ".json".
        newest = max(self.backups(), key=lambda p: p.stat().st_mtime_ns)
        self.run_script("--restore", newest)
        out = self.apply(second)
        self.assertNotIn("missing file", out)
        self.assertIn("01 - Red.mp3", self.names())

    def interrupted(self, done):
        """Make the last run look killed: renames recorded as pending, `done` kept."""
        backup = self.backups()[-1]
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["renames_done"] = "pending"
        backup.write_text(json.dumps(data), encoding="utf-8")
        (self.root / ".music-tagger" / "renamed.json").unlink()
        for old, new in data["renames"]:
            if old not in done:
                (self.root / new).rename(self.root / old)

    def test_restore_after_interrupted_renaming(self):
        self.apply(self.plan())
        self.interrupted(done=[FOLDER + "/01.mp3"])
        self.restore()
        self.assertEqual(self.names(), ["01.lrc", "01.mp3", "02.mp3"])
        self.assertEqual((self.title("01.mp3"), self.title("02.mp3")), ("old A", "old B"))

    def test_restore_after_interrupted_case_change(self):
        (self.disc / "01.lrc").unlink()
        (self.disc / "01.mp3").rename(self.disc / "red.mp3")
        self.apply(self.plan([("red.mp3", 1, "Red")], pattern="{title}.{ext}"))
        self.interrupted(done=[FOLDER + "/red.mp3"])
        self.restore()
        self.assertIn("red.mp3", self.names())

    def test_interrupted_swap_is_not_guessed(self):
        self.apply(self.swap_plan())
        self.interrupted(done=[FOLDER + "/01.mp3", FOLDER + "/02.mp3"])
        before = self.state()
        self.assertIn("nothing restored", self.restore())
        self.assertEqual(self.state(), before)


class SharedFolder(Library):
    def two_discs(self, first, second):
        path = self.plan([("01.mp3", 1, first)])
        data = json.loads(path.read_text(encoding="utf-8"))
        data["albums"][0]["discs"].append(
            {"path": FOLDER, "tracks": [{"file": "02.mp3", "track": 1, "title": second}]})
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_collision_between_discs_changes_nothing(self):
        before = self.state()
        self.apply(self.two_discs("Intro", "Intro"), ok=False)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.backups(), [])


if __name__ == "__main__":
    unittest.main()
