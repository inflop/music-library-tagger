# -*- coding: utf-8 -*-
"""
Apply a tagging plan (plan.json) to an MP3 / FLAC library, or restore from a backup.

Before writing, backs up every text frame and every embedded cover of the files
it is about to touch, so --restore can undo the run. Artwork is copied out to a
sidecar folder next to the backup JSON and re-embedded verbatim.

This script knows nothing about tag formats. Each file is handed to the backend
that tagio.py picks by extension (ID3 for MP3, Vorbis comments for FLAC, ...), and
the format-specific rules -- which frames or fields are backed up, how a restore
treats tags the tool never wrote, ID3 versions -- are documented in that backend's
module. A backup entry carries "format": <backend name>; an entry without it is
ID3 (the layout from before other formats existed), so old backups still restore.
The plan is the same for every format: options.id3_version only applies to MP3,
and options.strip_frames takes ID3 frame ids (mapped to the native field names
where there are any) or native field names.
Only tags, artwork and (on request) track file names are touched -- the audio
stream is never re-encoded.

With options.rename_pattern (see renaming.py) each track is renamed, after tagging,
from its "track" and "title"; a same-named .lrc follows it. The backup records the
renames so --restore undoes them, and <backup dir>/renamed.json remembers them so a
full run after a pilot finds the pilot's files. Several runs are undone newest first.

Usage:
    python apply_plan.py --plan plan.json [--dry-run] [--albums "Red,Discipline"] [--limit N]
    python apply_plan.py --plan plan.json --dry-run --preview-names "{nn}. {title}.{ext}"
    python apply_plan.py --restore <backup.json> [--dry-run]

plan.json schema (all paths are RELATIVE to "root", forward slashes ok):
{
  "root": "G:/Music/Some Band",
  "options": {
     "artist": "Some Band",              # artist tag on every track (optional)
     "album_artist": "Some Band",        # album artist tag on every track (optional)
     "genre": "Progressive Rock",        # genre default (optional)
     "strip_frames": ["COMM", "TENC"],   # ID3 frame ids (or native field names) to delete
     "id3_version": 3,                   # MP3 only: save as ID3v2.3 (widest compatibility)
     "cover_embed": true,
     "cover_folder_jpg": true,
     "cover_max_px": 1400,               # downscale embedded/cover.jpg if larger
     "move_images_mode": "copy",         # "copy" (safe) or "move"
     "rename_pattern": "{nn}. {title}.{ext}"  # omit to keep file names
  },
  "albums": [
    {
      "album": "Red",
      "year": 1974,                       # release year tag
      "genre": "Progressive Rock",        # optional per-album override
      "album_path": "ORIGINAL/1974 - Red",# where album-level cover.jpg is written
      "album_cover": "ORIGINAL/1974 - Red/covers/Cover.jpg",  # optional
      "discs": [
        {
          "path": "ORIGINAL/1974 - Red",
          "disc": 1, "disc_total": 1,     # omit / null for single-disc (no disc tag)
          "cover": "ORIGINAL/1974 - Red/covers/Cover.jpg",     # embedded + cover.jpg here
          "move_images": [["…/covers/Disc 1.jpg", "…/CD 1"]],  # optional [src, dst_dir]
          "tracks": [
            {"file": "01 - Red.mp3", "track": 1, "track_total": 5, "title": "Red"}
          ]
        }
      ]
    }
  ]
}
"""
import os, sys, io, json, time, argparse, shutil, hashlib, stat, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import renaming
import tagio

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")


def log(msg):
    print(msg)


def rp(root, rel):
    if not rel:
        return None
    if os.path.isabs(rel):
        return rel
    return os.path.join(root, rel.replace("/", os.sep))


ART_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
           "image/gif": ".gif", "image/webp": ".webp"}

def within(base, rel):
    """Resolve `rel` under `base`, or return None if it escapes.

    Paths in a backup file are data, not instructions: an absolute path would
    make os.path.join discard `base` entirely, and `..` would walk out of it.
    Neither should be able to steer a restore at the rest of the filesystem.
    """
    if not rel:
        return None
    # realpath, not abspath: a symlink inside the folder must not be a way out.
    base = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base, rel))
    n_base, n_target = os.path.normcase(base), os.path.normcase(target)
    try:
        # commonpath rather than a prefix test: a base that is a filesystem or
        # drive root already ends with a separator, and appending another would
        # match nothing.
        if os.path.commonpath([n_base, n_target]) != n_base:
            return None
    except ValueError:
        # Different drives, or a mix of absolute and relative paths.
        return None
    return target


def count(n, noun):
    """'1 file', '2 files': the noun agrees with the number."""
    return "%d %s%s" % (n, noun, "" if n == 1 else "s")


def unreadable_reason(backend, path):
    """None if the backend can open the file, else why it cannot.

    The extension alone proves nothing: a Speex stream named .ogg, a truncated or
    mislabelled file. Such a file is skipped by the backup and by apply alike, so a
    file that was not backed up is never written, and one bad file does not abort
    the run (or, in a dry run, get counted as taggable).
    """
    try:
        backend.read_summary(path)
    except Exception as e:
        return "%s: %s" % (type(e).__name__, e)
    return None


def process_cover_bytes(img_path, max_px):
    """Return clean JPEG bytes (RGB, no EXIF) for embedding / cover.jpg."""
    from PIL import Image
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        if max_px and max(im.size) > max_px:
            im.thumbnail((max_px, max_px), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90, optimize=True)  # no exif passed => stripped
        return buf.getvalue()


# ------------------------------- backup / restore -------------------------------

# ------------------------------- file names -------------------------------

JOURNAL = "renamed.json"
PLAYLIST_EXT = (".m3u", ".m3u8", ".pls", ".cue")


def rel_path(*parts):
    return os.path.normpath(os.path.join(*parts)).replace("\\", "/")


def album_hash(album):
    return hashlib.sha1(json.dumps(album, sort_keys=True).encode("utf-8")).hexdigest()


def read_journal(bdir):
    """{plan path: {"now": current path, "album": hash of the plan's album}}."""
    try:
        with open(os.path.join(bdir, JOURNAL), encoding="utf-8") as f:
            files = json.load(f)["files"]
        return files if isinstance(files, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def write_json(path, data):
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(path + ".new", path)


def resolve_names(plan, journal):
    """The plan with each track's file replaced by the name an earlier run gave it.

    Returns (plan, origin) where origin maps a current path to (plan path, album hash).
    An entry counts only while its album is unchanged in the plan and the file is there;
    going by the journal, not by which name exists, is what keeps swapped names straight.
    """
    root, origin, albums = plan["root"], {}, []
    for alb in plan["albums"]:
        digest, discs = album_hash(alb), []
        for disc in alb["discs"]:
            tracks = []
            for tr in disc["tracks"]:
                planned = rel_path(disc["path"], tr["file"])
                entry = journal.get(planned)
                now = planned
                found = entry.get("now") if isinstance(entry, dict) else None
                if (isinstance(found, str) and found != planned
                        and within(root, found) is not None
                        and os.path.isfile(os.path.join(root, found))):
                    if entry.get("album") != digest:
                        # Following the plan's name could tag another track (swapped names).
                        raise ValueError(
                            "%s was renamed to %s by an earlier run, and album %r has been "
                            "edited since. Restore that run's backup first (--restore), or, "
                            "if this plan comes from a new analysis, delete %s."
                            % (planned, found, alb.get("album"), JOURNAL))
                    now = found
                    tr = dict(tr, file=os.path.basename(now))
                origin[now] = (planned, digest)
                tracks.append(tr)
            discs.append(dict(disc, tracks=tracks))
        albums.append(dict(alb, discs=discs))
    return dict(plan, albums=albums), origin


def plan_renames(plan, pattern):
    """(pairs, conflicts): root-relative (old, new) names, and why some cannot be used."""
    root = plan["root"]
    pairs, conflicts, claimed = [], [], set()
    folders = {}  # real folder -> its moves; several discs may share one
    for alb in plan["albums"]:
        for disc in alb["discs"]:
            dpath = rp(root, disc["path"])
            if not os.path.isdir(dpath):
                continue
            listing = os.listdir(dpath)
            tracks = disc["tracks"]
            width = renaming.number_width(max(
                [len(tracks)] + [int(tr.get(k) or 0) for tr in tracks
                                 for k in ("track", "track_total")]))
            moves = []  # (old name, new name) within this folder
            for tr in tracks:
                old = tr["file"]
                path = os.path.join(dpath, old)
                backend = tagio.backend_for(path)
                if (backend is None or not os.path.isfile(path)
                        or unreadable_reason(backend, path)):
                    continue
                stem, ext = os.path.splitext(old)
                new = renaming.build_name(pattern, tr.get("track"), width,
                                          tr.get("title"), ext[1:])
                if new is None:
                    log("  name kept (no track number or title): %s" % rel_path(disc["path"], old))
                    continue
                if new == old:
                    continue
                moves.append((old, new))
                for name in listing:
                    base, side = os.path.splitext(name)
                    if base == stem and side.lower() == ".lrc":
                        moves.append((name, os.path.splitext(new)[0] + ".lrc"))
            folder = folders.setdefault(
                os.path.normcase(os.path.realpath(dpath)),
                {"listing": listing, "moves": [], "playlists": {}})
            for old, new in moves:
                key = rel_path(disc["path"], old)
                if key.casefold() not in claimed and old != new:
                    claimed.add(key.casefold())
                    folder["moves"].append((disc["path"], old, new))
                    for name in (disc["path"], alb.get("album_path") or disc["path"]):
                        folder["playlists"][name] = True
    warned = set()
    for folder in folders.values():
        # Compared without case: NTFS and macOS would treat such names as one file.
        leaving = {old.casefold() for _, old, _ in folder["moves"]}
        staying = {name.casefold() for name in folder["listing"]} - leaving
        targets = set()
        for path, old, new in folder["moves"]:
            shown = "%s -> %s" % (rel_path(path, old), new)
            if new.casefold() in targets:
                conflicts.append("%s: two files would get this name" % shown)
            elif new.casefold() in staying:
                conflicts.append("%s: the name is already taken" % shown)
            targets.add(new.casefold())
            pairs.append((rel_path(path, old), rel_path(path, new)))
        for path in folder["playlists"]:
            full = rp(root, path)
            for name in sorted(os.listdir(full)) if os.path.isdir(full) else []:
                shown = rel_path(path, name)
                if name.lower().endswith(PLAYLIST_EXT) and shown not in warned:
                    warned.add(shown)
                    log("  !! %s is not edited and may stop working after renaming" % shown)
    return pairs, conflicts


def rename_files(root, pairs):
    renaming.rename_all([(os.path.join(root, a), os.path.join(root, b)) for a, b in pairs])


def revert_pairs(root, renames):
    """(pairs to run as (new, old), (old, new) pairs that cannot get their name back)."""
    valid, blocked = [], []
    for item in renames if isinstance(renames, list) else []:
        try:
            old, new = item
            ext = os.path.splitext(old)[1].lower()
            # within() is asked about the folder only: on Windows it would give a file
            # the spelling it has on disk, and lose a change of case.
            folder = within(root, os.path.dirname(old) or ".")
            if (folder is None or os.path.dirname(old) != os.path.dirname(new)
                    or os.path.splitext(new)[1].lower() != ext
                    or ext not in tagio.AUDIO_EXT + (".lrc",)
                    or os.path.basename(new) in ("", ".", "..")):
                raise ValueError
        except (TypeError, ValueError):
            log("  !! refusing a damaged or unsafe rename entry: %r" % (item,))
            continue
        if os.path.isfile(os.path.join(root, new)):
            valid.append((new, old))
        else:
            log("  !! %s is missing, its old name is not restored" % new)
            blocked.append((old, new))
    while True:
        leaving = {new.casefold() for new, _ in valid}
        taken = [(new, old) for new, old in valid
                 if os.path.lexists(os.path.join(root, old)) and old.casefold() not in leaving]
        if not taken:
            return valid, blocked
        for new, old in taken:
            log("  !! %s is taken, %s keeps its name" % (old, new))
            valid.remove((new, old))
            blocked.append((old, new))


def settle_interrupted(root, renames):
    """The renames of an interrupted run that did happen, or None if that cannot be told.

    Where one file's old name is another's new name, a name on disk does not say whose
    file it holds.
    """
    try:
        pairs = [(str(old), str(new)) for old, new in renames]
        news = [new.casefold() for _, new in pairs]
        for i, (old, _) in enumerate(pairs):
            if any(i != j and old.casefold() == new for j, new in enumerate(news)):
                return None

        def there(rel):
            # Exact spelling: a change of case alone must be seen.
            folder = within(root, os.path.dirname(rel) or ".")
            return (folder is not None and os.path.isdir(folder)
                    and os.path.basename(rel) in os.listdir(folder))

        done = []
        for old, new in pairs:
            if there(new) and not there(old):
                done.append([old, new])
            elif not (there(old) and not there(new)):
                return None
        return done
    except (TypeError, ValueError, OSError):
        return None


def backup_tags(root, plan, backup_path, renames=()):
    # Artwork cannot live in the JSON, so it goes to a sidecar folder named after
    # the backup file. Images are deduplicated by SHA-1: the same front cover is
    # embedded in every track of an album, and storing it once per track would
    # bloat the backup by the track count for no gain.
    art_dir = os.path.splitext(backup_path)[0] + "_art"
    art_rel = os.path.basename(art_dir)
    seen = {}

    def stash(blob, mime):
        """Store an image once in the sidecar folder; return (sha1, file name)."""
        digest = hashlib.sha1(blob).hexdigest()
        if digest not in seen:
            os.makedirs(art_dir, exist_ok=True)
            name = digest + ART_EXT.get((mime or "").lower(), ".bin")
            with open(os.path.join(art_dir, name), "wb") as af:
                af.write(blob)
            seen[digest] = name
        return digest, seen[digest]

    data = {"root": root, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "files": {}}
    for alb in plan["albums"]:
        for disc in alb["discs"]:
            dpath = rp(root, disc["path"])
            for tr in disc["tracks"]:
                fpath = os.path.join(dpath, tr["file"])
                if not os.path.isfile(fpath):
                    continue
                backend = tagio.backend_for(fpath)
                if backend is None:
                    log("  !! not a supported audio file, not backed up: %s" % fpath)
                    continue
                why = unreadable_reason(backend, fpath)
                if why:
                    log("  !! cannot read %s (%s): not backed up, and apply will not touch it"
                        % (fpath, why))
                    continue
                payload, pictures = backend.snapshot(fpath)
                art = []
                for pic in pictures:
                    if not pic["data"]:
                        continue
                    digest, name = stash(pic["data"], pic["mime"])
                    item = {k: v for k, v in pic.items() if k != "data"}
                    item.update(sha1=digest, file="%s/%s" % (art_rel, name),
                                mime=pic["mime"] or "image/jpeg",
                                desc=pic["desc"] or "")
                    art.append(item)
                entry = dict(payload, had_apic=bool(art), apic=art)
                if backend.NAME != tagio.LEGACY_FORMAT:
                    entry["format"] = backend.NAME
                data["files"][os.path.relpath(fpath, root).replace("\\", "/")] = entry
    if renames:
        data.update(renames=[list(p) for p in renames], renames_done=False)
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    log("Backup of %d files (%d distinct artwork images) -> %s"
        % (len(data["files"]), len(seen), backup_path))


def load_artwork(art, bdir):
    """Artwork entries of a backup, read back from the sidecar folder.

    Returns dicts with the image bytes (`data`) and its `mime`, `type`, `desc`
    plus the raw entry (`item`). A damaged entry is logged and skipped.
    """
    out = []
    if not isinstance(art, list):
        art = []
    for item in art:
        # Everything here is data from a file a human may have edited -- down to
        # whether the entry is an object at all. Whatever is wrong with it, it
        # costs its own image and nothing more. Guarding field by field would
        # never end; this boundary is what makes that guarantee hold.
        try:
            if not isinstance(item, dict):
                log("  !! artwork entry is not an object, skipped")
                continue
            name = item.get("file")
            if not isinstance(name, str) or not name:
                log("  !! artwork entry with no usable path, skipped")
                continue
            apath = within(bdir, name.replace("/", os.sep))
            if apath is None:
                log("  !! refusing artwork path outside the backup folder: %s"
                    % name)
                continue
            if not os.path.isfile(apath):
                log("  !! missing backup artwork: %s" % name)
                continue
            try:
                pic_type = int(item.get("type", 3))
            except (TypeError, ValueError):
                pic_type = 3
            # mutagen str()s whatever it is given, so a number or a list here
            # would not fail -- it would quietly write "123" as the MIME type of
            # a picture in someone's file. Case is left alone: it is copied from
            # the frame the backup read, and normalising it would be less
            # faithful, not more.
            mime = item.get("mime")
            if not isinstance(mime, str) or not mime:
                mime = "image/jpeg"
            desc = item.get("desc")
            if not isinstance(desc, str):
                desc = ""
            with open(apath, "rb") as af:
                out.append({"data": af.read(), "mime": mime, "type": pic_type,
                            "desc": desc, "item": item})
        except Exception as e:
            log("  !! skipping a damaged artwork entry: %s: %s"
                % (type(e).__name__, e))
    return out


def restore(backup_path, dry=False):
    """Undo a run from its backup. With `dry`, change nothing and say what would happen.

    A dry run restores onto a temporary copy of each file, so it exercises exactly the
    checks a real restore does (entry shape, artwork, the file's real format) and reports
    entries that would fail. The original is never modified: it is opened for update
    (r+b) with nothing written, only to learn whether the real restore could replace it.
    """
    with open(backup_path, encoding="utf-8") as f:
        data = json.load(f)
    # Check the shape once here rather than guarding every field downstream.
    if (not isinstance(data, dict) or not isinstance(data.get("root"), str)
            or not isinstance(data.get("files"), dict)):
        log("!! %s is not a usable backup: expected a root path and a files "
            "mapping." % backup_path)
        return
    root = data["root"]
    bdir = os.path.dirname(os.path.abspath(backup_path))
    n = 0
    n_art = 0
    legacy = 0
    failed = 0
    current = {}    # old path -> where a dry run finds the file now
    blocked = []
    state, renames = data.get("renames_done"), data.get("renames")
    if state == "pending":
        renames = settle_interrupted(root, renames)
        if renames is None:
            log("!! renaming was interrupted and it cannot be told which file is which, "
                "nothing restored. Compare these with the files and set the names right "
                "by hand, then set \"renames_done\" to false in the backup:")
            for item in data.get("renames") or []:
                log("     %r" % (item,))
            return
    if state:
        pairs, waiting = revert_pairs(root, renames)
        # Their old paths may hold another file by now: leave those tags alone.
        blocked = [old for old, _ in waiting]
        if dry:
            current = {old: new for new, old in pairs}
            for new, old in pairs:
                log("  would rename back: %s -> %s" % (new, os.path.basename(old)))
        else:
            try:
                rename_files(root, pairs)
            except OSError as e:
                # With swapped names, restoring tags now would hit the wrong files.
                log("!! could not rename files back, nothing restored: %s" % e)
                return
            # What could not be renamed stays pending for the next restore.
            data["renames"] = [list(pair) for pair in waiting]
            data["renames_done"] = bool(waiting)
            write_json(backup_path, data)
            # I2: the journal is keyed by plan path, not by this run's old names.
            journal = read_journal(bdir)
            back = dict(pairs)
            left = {}
            for planned, entry in journal.items():
                now = entry.get("now") if isinstance(entry, dict) else None
                if isinstance(now, str) and now in back:
                    if back[now] == planned:
                        continue
                    entry = dict(entry, now=back[now])
                left[planned] = entry
            if left != journal:
                write_json(os.path.join(bdir, JOURNAL), {"files": left})
    for rel, info in data["files"].items():
        if rel in blocked:
            failed += 1
            continue
        if not isinstance(info, dict):
            log("  !! skipping %s: its backup entry is not an object" % rel)
            failed += 1
            continue
        fpath = within(root, current.get(rel, rel).replace("/", os.sep))
        if fpath is None:
            log("  !! refusing path outside the backup root: %s" % rel)
            failed += 1
            continue
        backend = tagio.backend_for(fpath)
        if backend is None:
            log("  !! refusing a target that is not a supported audio file: %s" % rel)
            failed += 1
            continue
        if not os.path.isfile(fpath):
            log("  !! %s is missing, nothing to restore" % rel)
            failed += 1
            continue
        if info.get("format", tagio.LEGACY_FORMAT) != backend.NAME:
            log("  !! backup entry does not match the file type, skipped: %s" % rel)
            failed += 1
            continue
        if info.get("apic") is None and info.get("had_apic"):
            # Backup written before artwork was stored: the original image is not
            # recoverable, so say so instead of dropping it silently.
            legacy += 1
        try:
            pictures = load_artwork(info.get("apic"), bdir)
            if dry:
                # The probe below is a copy this process owns, so it is always writable.
                # Open the real file for update (writing nothing) to learn whether the
                # real restore could replace it.
                with open(fpath, "r+b"):
                    pass
                with tempfile.TemporaryDirectory(prefix="mlt-restore-") as tmp:
                    probe = os.path.join(tmp, os.path.basename(fpath))
                    shutil.copy2(fpath, probe)
                    # The real file passed the update check above; the copy is this
                    # process's own, and copy2 carried the source's permission bits
                    # over (a group-writable file, say, is read-only for its new owner).
                    os.chmod(probe, stat.S_IREAD | stat.S_IWRITE)
                    backend.restore(probe, info, pictures)
            else:
                backend.restore(fpath, info, pictures)
            n_art += len(pictures)
        except Exception as e:
            # Undoing a run halfway is worse than skipping one file, so a damaged
            # entry is reported and stepped over rather than aborting the rest.
            failed += 1
            log("  !! could not restore %s: %s: %s" % (rel, type(e).__name__, e))
            continue
        n += 1
    if dry:
        log("DRY-RUN: would restore tags on %s, %s would be reinstated "
            "(nothing was changed)." % (count(n, "file"), count(n_art, "artwork image")))
    else:
        log("Restored tags on %s, %s reinstated "
            "(moved image files NOT reverted)." % (count(n, "file"), count(n_art, "artwork image")))
    if legacy:
        log("  !! %d file(s) came from an old backup that stored no artwork -- "
            "their original embedded covers could not be restored." % legacy)
    if failed:
        log("  !! %d file(s) %s be restored -- see the lines above."
            % (failed, "would not" if dry else "could not"))


# ------------------------------- apply -------------------------------

def apply(plan, dry):
    root = os.path.abspath(rp(os.getcwd(), plan["root"]) if not os.path.isabs(plan["root"]) else plan["root"])
    opt = plan.get("options", {})
    strip = set(opt.get("strip_frames", []))
    embed = opt.get("cover_embed", True)
    folder_jpg = opt.get("cover_folder_jpg", True)
    max_px = opt.get("cover_max_px", 1400)
    move_mode = opt.get("move_images_mode", "copy")
    def_artist = opt.get("artist")
    def_aa = opt.get("album_artist")
    def_genre = opt.get("genre")

    changes = {"tracks": 0, "covers_embedded": 0, "cover_jpgs": 0, "moved": 0,
               "unreadable": 0}

    for alb in plan["albums"]:
        album = alb["album"]
        year = str(alb["year"]) if alb.get("year") is not None else None
        genre = alb.get("genre", def_genre)
        aa = alb.get("album_artist", def_aa)
        artist = alb.get("artist", def_artist)

        # pre-process album-level cover once
        album_src = rp(root, alb["album_cover"]) if alb.get("album_cover") else None
        has_album_cover = bool(album_src and os.path.isfile(album_src))
        album_cover_bytes = (process_cover_bytes(album_src, max_px)
                             if has_album_cover and not dry else None)

        for disc in alb["discs"]:
            dpath = rp(root, disc["path"])
            disc_no = disc.get("disc")
            disc_total = disc.get("disc_total")

            # disc cover bytes
            csrc = rp(root, disc["cover"]) if disc.get("cover") else None
            has_cover = bool(csrc and os.path.isfile(csrc))
            cover_bytes = (process_cover_bytes(csrc, max_px)
                           if has_cover and not dry else None)

            # relocate extra named scans into this disc folder
            for pair in disc.get("move_images", []):
                s, ddir = rp(root, pair[0]), rp(root, pair[1])
                if s and os.path.isfile(s) and ddir:
                    dst = os.path.join(ddir, os.path.basename(s))
                    log("  %s image: %s -> %s" % (move_mode, pair[0], pair[1]))
                    if not dry:
                        os.makedirs(ddir, exist_ok=True)
                        if move_mode == "move":
                            shutil.move(s, dst)
                        else:
                            shutil.copy2(s, dst)
                    changes["moved"] += 1

            for tr in disc["tracks"]:
                fpath = os.path.join(dpath, tr["file"])
                if not os.path.isfile(fpath):
                    log("  !! missing file: %s" % fpath); continue

                backend = tagio.backend_for(fpath)
                if backend is None:
                    log("  !! not a supported audio file, skipped: %s" % fpath)
                    continue
                why = unreadable_reason(backend, fpath)
                if why:
                    log("  !! cannot read %s (%s), skipped" % (fpath, why))
                    changes["unreadable"] += 1
                    continue

                use_cover = embed and has_cover
                if not dry:
                    backend.write(fpath, {
                        "album": album, "title": tr.get("title"),
                        "artist": artist, "album_artist": aa, "year": year,
                        "genre": genre, "track": tr.get("track"),
                        "track_total": tr.get("track_total"), "disc": disc_no,
                        "disc_total": disc_total,
                    }, strip, cover_bytes if use_cover else None, opt)
                if use_cover:
                    changes["covers_embedded"] += 1
                changes["tracks"] += 1

            # write disc-level cover.jpg
            if folder_jpg and has_cover:
                out = os.path.join(dpath, "cover.jpg")
                if not dry:
                    with open(out, "wb") as f:
                        f.write(cover_bytes)
                changes["cover_jpgs"] += 1
                log("  cover.jpg -> %s" % os.path.relpath(out, root))

        # album-level cover.jpg (multi-disc parent)
        if folder_jpg and has_album_cover and alb.get("album_path"):
            apath = rp(root, alb["album_path"])
            out = os.path.join(apath, "cover.jpg")
            if not dry:
                os.makedirs(apath, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(album_cover_bytes)
            changes["cover_jpgs"] += 1
            log("  album cover.jpg -> %s" % os.path.relpath(out, root))

        log("Album done: %s" % album)

    log("\n%s SUMMARY: %s" % ("DRY-RUN" if dry else "APPLIED", json.dumps(changes)))


def select_albums(plan, names=None, limit=None):
    """A plan holding only the chosen albums, or ValueError if the choice is not usable.

    `names` are the values of --albums: each is an album title or album_path (case and
    surrounding spaces ignored). A value that matches an album as a whole is taken as
    one name, which keeps a title like "Red, White & Blue" intact; otherwise it is split
    on commas. `limit` keeps the first N of what is left. Albums stay in plan order.
    The original plan is not modified.
    """
    albums = plan["albums"]
    listing = ", ".join(a["album"] for a in albums)
    if limit is not None and limit < 1:
        raise ValueError("--limit must be 1 or more, not %d. Albums in the plan: %s"
                         % (limit, listing))

    def hits(token):
        token = token.strip().lower()
        return [i for i, alb in enumerate(albums)
                if token in (alb["album"].lower(), (alb.get("album_path") or "").lower())]

    chosen = albums
    if names:
        keep, unknown = set(), []
        for value in names:
            tokens = [value] if hits(value) else value.split(",")
            for token in tokens:
                if not token.strip():
                    continue
                found = hits(token)
                if found:
                    keep.update(found)
                else:
                    unknown.append(token.strip())
        if unknown:
            raise ValueError("no such album in the plan: %s. Albums in the plan: %s"
                             % (", ".join(unknown), listing))
        if not keep:
            # Only blanks or commas: an empty shell variable must not turn "apply these
            # albums" into a run that quietly applies none.
            raise ValueError("--albums names no album")
        chosen = [alb for i, alb in enumerate(albums) if i in keep]
    if limit is not None:
        chosen = chosen[:limit]
    if (names or limit is not None) and not chosen:
        raise ValueError("the plan has no albums to select")
    if len(chosen) == len(albums):
        return plan
    return dict(plan, albums=chosen)


def new_backup_path(bdir):
    """Reserve tags_backup_<timestamp>.json in `bdir`, numbered if the name (or its _art folder) is taken.

    The timestamp has one-second resolution, and pilots make several runs in quick
    succession. A shared name would let the second run overwrite the first backup, and
    with it the way back from the first run. The file is created here, exclusively,
    rather than merely checked: otherwise two simultaneous runs could both find the same
    name free and both write to it. backup_tags() then fills in the reserved file.
    """
    stamp = time.strftime("%Y%m%d_%H%M%S")
    n = 1
    while True:
        name = "tags_backup_%s.json" % stamp if n == 1 else "tags_backup_%s_%d.json" % (stamp, n)
        path = os.path.join(bdir, name)
        if not os.path.exists(os.path.splitext(path)[0] + "_art"):
            try:
                # 0o666, like open(..., 'w'): the umask trims it; the default 0o777 would make an executable backup.
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
                return path
            except FileExistsError:
                pass
        n += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore")
    ap.add_argument("--albums", action="append", metavar="NAMES",
                    help="only these albums of the plan (titles or album_path, comma separated; "
                         "may be repeated): a pilot without editing plan.json")
    ap.add_argument("--limit", type=int, metavar="N",
                    help="only the first N albums of the plan (after --albums)")
    ap.add_argument("--preview-names", metavar="PATTERN",
                    help="with --dry-run: list the renames this pattern would make")
    ap.add_argument("--backup-dir", default=None,
                    help="where to write the pre-change backup (default: <root>/.music-tagger)")
    args = ap.parse_args()

    if args.restore:
        if args.albums or args.limit is not None:
            ap.error("--albums and --limit select albums of a plan; with --restore the "
                     "backup file decides what is restored")
        restore(args.restore, args.dry_run); return

    if args.preview_names is not None and not args.dry_run:
        ap.error("--preview-names only previews: add --dry-run")

    if not args.plan:
        ap.error("--plan or --restore required")
    with open(args.plan, encoding="utf-8") as f:
        plan = json.load(f)
    root = os.path.abspath(plan["root"])
    plan["root"] = root

    total = len(plan["albums"])
    try:
        plan = select_albums(plan, args.albums, args.limit)
    except ValueError as e:
        ap.error(str(e))
    if len(plan["albums"]) != total:
        log("Selected %d of %d albums: %s"
            % (len(plan["albums"]), total, ", ".join(a["album"] for a in plan["albums"])))

    bdir = args.backup_dir or os.path.join(root, ".music-tagger")
    try:
        plan, origin = resolve_names(plan, read_journal(bdir))
    except ValueError as e:
        ap.error(str(e))
    pattern = (args.preview_names if args.preview_names is not None
               else plan.get("options", {}).get("rename_pattern"))
    pairs = []
    if pattern is not None:
        try:
            renaming.check_pattern(pattern)
        except ValueError as e:
            ap.error(str(e))
        pairs, conflicts = plan_renames(plan, pattern)
        for old, new in pairs:
            log("  rename: %s -> %s" % (old, os.path.basename(new)))
        if conflicts:
            ap.error("file names collide, nothing was changed:\n  " + "\n  ".join(conflicts))

    if not args.dry_run:
        os.makedirs(bdir, exist_ok=True)
        bpath = new_backup_path(bdir)
        try:
            backup_tags(root, plan, bpath, pairs)
        except BaseException:
            # The name was reserved before anything was written. An empty or half-written
            # file would pass for a backup and confuse --restore, so take it away.
            for leftover in (bpath, os.path.splitext(bpath)[0] + "_art"):
                if os.path.isdir(leftover):
                    shutil.rmtree(leftover, ignore_errors=True)
                elif os.path.exists(leftover):
                    os.remove(leftover)
            raise

    apply(plan, args.dry_run)

    if pairs and not args.dry_run:
        with open(bpath, encoding="utf-8") as f:
            data = json.load(f)
        # Recorded before the first rename, so a killed run can still be undone.
        data["renames_done"] = "pending"
        write_json(bpath, data)
        try:
            rename_files(root, pairs)
        except renaming.Stranded as e:
            sys.exit("!! tags were applied, renaming failed: %s" % e)
        except OSError as e:
            data["renames_done"] = False
            write_json(bpath, data)
            sys.exit("!! tags were applied, but no file was renamed: %s" % e)
        journal = read_journal(bdir)
        moved = dict(pairs)
        journal.update({planned: {"now": moved[now], "album": digest}
                        for now, (planned, digest) in origin.items() if now in moved})
        write_json(os.path.join(bdir, JOURNAL), {"files": journal})
        data["renames_done"] = True
        write_json(bpath, data)
        log("Renamed %s" % count(len(pairs), "file"))

if __name__ == "__main__":
    main()
