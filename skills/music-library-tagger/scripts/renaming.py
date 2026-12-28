# -*- coding: utf-8 -*-
"""Track file names: how one is built from a pattern, and renaming many at once.

A pattern is made of {nn} (track number; more n's mean a wider minimum), {title}
and {ext}, for example "{nn}. {title}.{ext}".
"""
import os
import re
import uuid

DEFAULT_PATTERN = "{nn}. {title}.{ext}"

TOKEN = re.compile(r"\{(n{2,}|title|ext)\}")
FORBIDDEN = '<>:"/\\|?*'
# Names Windows reserves for devices, with or without an extension.
RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(?=\.|$)")


class Stranded(OSError):
    """A rename failed and some files could not be given their names back."""


def check_pattern(pattern):
    """Raise ValueError if `pattern` cannot name the tracks of a disc."""
    literal = TOKEN.sub("", pattern)
    if not pattern.endswith(".{ext}"):
        raise ValueError("a file name pattern must end with .{ext}: %r" % pattern)
    if not any(t == "title" or t.startswith("n") for t in TOKEN.findall(pattern)):
        raise ValueError("a file name pattern needs {nn} or {title}: %r" % pattern)
    if any(c in FORBIDDEN or c in "{}" or ord(c) < 32 for c in literal):
        raise ValueError("a file name pattern holds an unknown {token} or a character "
                         "file names cannot have: %r" % pattern)


def number_width(total):
    """Digits of a track number on a disc of `total` tracks: at least two."""
    return max(2, len(str(total)))


def safe_title(title):
    """The title as it can appear in a file name. Tags keep the original."""
    title = re.sub(r"\s*:\s*", " - ", title)
    title = title.translate(str.maketrans({
        "/": "-", "\\": "-", "|": "-", '"': "'", "<": "(", ">": ")",
        "?": None, "*": None}))
    title = re.sub(r"\s+", " ", title)
    title = "".join(c for c in title if ord(c) >= 32)
    return re.sub(r"\s+", " ", title).strip().rstrip(". ")


def build_name(pattern, track, width, title, ext):
    """The file name of a track, or None if the pattern needs something it lacks."""
    title = safe_title(title or "")
    missing = []

    def fill(match):
        token = match.group(1)
        if token == "ext":
            return ext.lower()
        if token == "title":
            if not title:
                missing.append(token)
            return title
        if track is None:
            missing.append(token)
            return ""
        return str(track).zfill(max(width, len(token)))

    name = TOKEN.sub(fill, pattern)
    return None if missing else RESERVED.sub(r"\1_", name)


def rename_all(pairs):
    """Rename every (source, target) pair of paths, or none of them.

    If undoing a failed run fails too, Stranded names each file left behind.

    Two passes through temporary names, so that names can be swapped and a change of
    case alone works on case-insensitive filesystems. Nothing is overwritten.
    """
    done = []

    def move(src, dst):
        # os.rename replaces an existing file on POSIX, so look first.
        if os.path.lexists(dst):
            raise FileExistsError("will not overwrite %s" % dst)
        os.rename(src, dst)
        done.append((src, dst))

    staged = []
    try:
        for src, dst in pairs:
            tmp = os.path.join(os.path.dirname(src), ".mlt-%s.tmp" % uuid.uuid4().hex)
            move(src, tmp)
            staged.append((src, tmp, dst))
        for _, tmp, dst in staged:
            move(tmp, dst)
    except BaseException as error:  # Ctrl+C must not leave temporary names either
        left = {}  # where a file is now -> the name it had
        original = {tmp: src for src, tmp, _ in staged}
        original.update({dst: src for src, _, dst in staged})
        for src, dst in reversed(done):
            try:
                os.rename(dst, src)
            except OSError:
                left[dst] = original.get(dst, src)
        if left:
            raise Stranded("%s; rename these back by hand:\n%s" % (error, "\n".join(
                "  %s -> %s" % (now, was) for now, was in left.items()))) from error
        raise
