---
name: music-library-tagger
description: >
  Clean up an artist's album collection (MP3/ID3, FLAC, Ogg/Opus, M4A) for a self-hosted music
  server such as Navidrome: correct album names, release years, track titles,
  genres, multi-disc numbering (disc 1/2/3…), album artist, and cover art
  (embedded + cover.jpg), and wrong track file names, verifying facts against public sources
  (MusicBrainz / Cover Art Archive / discography info). Run it inside a folder that holds one
  band's albums. It analyzes current tags, asks a few decisions, writes a
  reviewable Markdown plan, and applies it reversibly. Use when the user wants
  to "fix tags", "organize albums for Navidrome/Plex/Jellyfin", "add covers",
  "fix multi-disc albums", or similar.
---

# Music Library Tagger

Turn a messy single-artist album folder into a clean, consistent library that a
music server (Navidrome, Plex, Jellyfin, Subsonic…) displays correctly.

**Golden rules**
- **Never touch the audio stream** — only tags (ID3 for MP3, Vorbis comments for FLAC and Ogg, MP4 atoms for M4A),
  artwork and, only when the user says yes, track file names. Other audio formats (wav, wv, ape, mp4/m4b…) are not supported: `analyze.py` lists
  them as skipped — tell the user, and never try to tag them by hand.
- **Always back up first** (`apply_plan.py` backs up every text tag and every embedded
  cover before any change, so a restore brings back the user's original covers too;
  ratings, lyrics and other non-text ID3 frames are left untouched rather than rewritten).
- **Verify against public sources** — don't trust existing tags or folder names blindly.
- **Privacy**: never write personally identifying data (name, email, username, local
  paths) into tags, `cover.jpg`, filenames, or image metadata. Web requests use a
  User-Agent that identifies the tool and links to the project, never the user.
  See `references/conventions.md`.
- **Approval gate**: present the plan and get a green light before applying; offer a
  2-album pilot first.

The helper scripts live in the `scripts/` folder next to this file. Resolve that
absolute directory once (call it `$SKILL`) and run scripts with the machine's Python
(e.g. `python "$SKILL/scripts/analyze.py" …`). When this skill is installed as a plugin,
`$SKILL` is `${CLAUDE_PLUGIN_ROOT}/skills/music-library-tagger`. Read
`references/conventions.md` before building the plan.

---

## Phase 0 — Environment

Confirm Python and libraries; install what's missing:
`python -m pip install mutagen Pillow`
(`mutagen` = tag read/write, required; `Pillow` = image dimensions + clean re-encode.)

## Phase 1 — Analyze (read-only)

Run:
`python "$SKILL/scripts/analyze.py" "<ROOT>" --json "<ROOT>/.music-tagger/analysis.json"`

This detects albums (incl. multi-disc sets grouped from `CD1/CD2/Vol. I…` subfolders),
dumps current tags (MP3, FLAC, Ogg and M4A alike; the report has a `FORMATS` line), lists every
distinct comment/encoder field, and measures cover dimensions. If a `SKIPPED AUDIO` section
appears, some files are in a format this tool cannot tag — say so before planning. Read
the report. Note: file **size in KB is not quality** — check pixel
dimensions, and beware "front" scans that are really 2:1 gatefold spreads.

Summarize for the user what's wrong: inconsistent/garbage album names, wrong/missing
years, empty disc numbers on multi-disc sets, missing/embedded covers, genre spread,
junk comments, title glitches (double spaces, backslashes, casing), and file names that are
wrong or inconsistent (wrong number, wrong or misspelled title, mixed layouts).

## Phase 2 — Ask the decisions

Use `AskUserQuestion`. Standard set (adapt to what analysis found):
1. **Multiple editions** of the same album (Original / remaster / anniversary): append an
   edition suffix to the album title (keeps them separate) vs. clean canonical title.
2. **Year field**: the edition's actual release year vs. the original album year.
3. **Cover source**: web-first (Cover Art Archive) vs. local scans; and embed in the
   audio files + `cover.jpg` vs. one of them.
4. **Genre**: unify to one value vs. leave as-is.
5. **Comments/encoder frames**: strip vs. keep (show the distinct COMM values first — some
   may be useful liner notes, most are ripper junk).
6. **Title case**: canonical (lowercase articles/prepositions) vs. preserve.
7. **Multi-disc art**: if a shared `covers/` folder holds per-disc images (`Disc 1`, `CD One`,
   `front CD2`…), distribute them into the disc subfolders so each disc gets dedicated art.
8. **Missing covers**: for albums with no good local front, download from the web vs. skip.

Also flag anything non-obvious you found and ask what to do (per the user's own data).

## Phase 3 — Verify facts online

For each album, confirm the **canonical album title, release year, and track titles** against
public sources (MusicBrainz, Wikipedia, Discogs search results). Pay special attention to:
- reissues/anniversary editions (real release year vs. original),
- live albums (recording year vs. release year),
- box sets (unified album title + disc subtitles),
- typos in existing tags (e.g. a year of `1082`).
Note per-album `⚠` where your corrected value differs from the current tag/folder.
Respect MusicBrainz rate limits (~1 req/s) and the tool's declared User-Agent.

## Phase 4 — Write the plan + build plan.json

Write a human Markdown plan to `<ROOT>/PLAN-TAGI.md` (or similar) with: decisions taken,
per-album target table (album title, year, disc numbering, genre), cover strategy, disc-art
redistribution map, flagged anomalies, privacy note, and execution order.

Then build the machine-readable `<ROOT>/.music-tagger/plan.json` that
`apply_plan.py` consumes (schema documented at the top of `apply_plan.py`). Fill titles,
years, `track`/`track_total`, `disc`/`disc_total`, chosen `cover` per disc, optional
`move_images`, and the global `options` (artist, album_artist, genre, strip_frames,
id3_version=3, cover flags, move_images_mode). The plan is the same for every format
(`track` entries just name the `.mp3`, `.flac`, `.ogg`, `.opus` or `.m4a` file); `id3_version` only affects MP3,
and `strip_frames` takes ID3 ids (`COMM`, `TENC`…) which are mapped to their Vorbis
fields for FLAC and Ogg and to MP4 atoms for M4A.

## Phase 4b — File names

Preview the names the verified data would give (nothing is written):
`python "$SKILL/scripts/apply_plan.py" --plan "<ROOT>/.music-tagger/plan.json" --dry-run --preview-names "{nn}. {title}.{ext}"`

If it lists no `rename:` lines, the names are already right: say nothing more. Otherwise show the
user a `current name -> proposed name` table and ask with `AskUserQuestion` whether to rename, and
with which pattern:
1. `{nn}. {title}.{ext}` (Recommended), e.g. `11. I Cried for You.mp3`
2. `{nn} - {title}.{ext}`
3. `{nn} {title}.{ext}`
4. "Keep current names"

A custom pattern comes in through "Other"; it uses `{nn}`, `{title}`, `{ext}` and ends in `.{ext}`.
**Only after a yes**, set `options.rename_pattern` in plan.json to the chosen pattern, preview it
again if it is not the one already shown, and record it in the Markdown plan. Without that option
no file is renamed.

The script builds every name from `track` and `title`, so never rename files by hand. The number
is padded to the disc's track count (`02`, `002` from 100 tracks); put the disc's full count in
`track_total` even if files are missing. A same-named `.lrc` follows its track. If the preview
warns about playlists or `.cue` files, tell the user they are not edited and may stop working.
If it reports colliding names, fix the plan data or choose another pattern.

Once a pilot has renamed files, **do not edit those albums in plan.json before the full run**: the
script stops if you do. To correct something, `--restore` the pilot's backup, edit, and run again.
If you analyze the library again and build a new plan, delete `<ROOT>/.music-tagger/renamed.json`.

## Phase 5 — Covers

For each album, pick the best front:
- Try `python "$SKILL/scripts/fetch_cover.py" --artist "<Band>" --album "<Title>" [--year N]
  --out "<ROOT>/.music-tagger/covers/<slug>.jpg"` (Cover Art Archive, 1200px, neutral UA).
- Compare with the best local scan (dimensions + that it's a real square front, not a spread).
- Choose the better one; record its path as the disc/album `cover` in plan.json.
Build a small **preview/contact sheet** (an HTML file or a table of paths + dimensions +
source) and show the user before embedding. `apply_plan.py` re-encodes every cover to a
clean JPEG (RGB, EXIF stripped) automatically.

## Phase 6 — Apply (reversible)

Dry run first: `python "$SKILL/scripts/apply_plan.py" --plan "<ROOT>/.music-tagger/plan.json" --dry-run`
Then, after approval, run a **pilot** on 1 simple album + 1 box with the plan filter, never by
editing plan.json (the plan that was reviewed must be the plan that runs):
`… --plan <plan.json> --albums "Red,Discipline"` (titles or `album_path`, case ignored,
comma separated or repeated) or `--limit 2` for the first two albums. A dry run takes the same
flags. Show before/after tags and file layout. Then ask the user with `AskUserQuestion`, with
**"Apply plan for all (Recommended)" as the first option, pre-selected**, versus "Pilot only —
stop here". Only on "apply for all" run the full plan (`--plan <plan.json>`, no filter). Do not
make the user type the confirmation by hand. Each run writes its own backup to
`<ROOT>/.music-tagger/tags_backup_*.json`, covering only the albums it touched.

## Phase 7 — Verify & report

Re-run `analyze.py` and confirm names/years/discs/covers are consistent. Tell the user:
- to trigger a **full rescan** in their server,
- optional Navidrome tip: set `CoverArtPriority = cover.*, front.*, embedded` if they want the
  folder cover.jpg to win over embedded art for album thumbnails.

## Phase 8 — Clean up

Last step. Ask the user with `AskUserQuestion`, with these options (the first one is the default,
**pre-selected**):
1. **"Delete all tool files (Recommended)"**: remove the whole `<ROOT>/.music-tagger/` folder and
   `<ROOT>/PLAN-TAGI.md`. This also removes the tag backups, so **undo (`--restore`) is no longer
   possible** after this. Say so explicitly in the question.
2. **"Delete working files, keep backups"**: remove `analysis.json`, `plan.json`, `covers/`, the
   preview/contact sheet (if saved to disk), `renamed.json` and `PLAN-TAGI.md`. Keep `tags_backup_*.json` and
   `tags_backup_*_art/`, so undo still works.
3. **"Keep everything"**: remove nothing.

Whatever the choice, **never delete `cover.jpg` or other images that `apply_plan.py` wrote into the
album folders**. They are the result of the job.

Delete only the paths listed for the chosen option. Do not delete anything else in `<ROOT>`. Afterwards,
tell the user which paths were removed and which were kept, and if the backups were removed, say that
undo is no longer available.

## Restore

`python "$SKILL/scripts/apply_plan.py" --restore "<ROOT>/.music-tagger/tags_backup_<ts>.json"`
reverts text tags, gives renamed files their old names back and re-embeds the artwork each file originally had (add `--dry-run` first to
preview it: nothing is changed and the entries that would fail are listed), read from the
`tags_backup_<ts>_art/` folder written next to the backup — keep the two together.
(Copied/moved image files and `cover.jpg` are logged but not auto-deleted — remove them
manually if needed. Prefer `move_images_mode: "copy"` unless the user explicitly wants
files moved.)
After several runs (a pilot, then the full plan) restore the **newest backup first**. Phase 8's
"Delete working files" option also removes `.music-tagger/renamed.json`.
