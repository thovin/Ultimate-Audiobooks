# TODO

Planned work for Ultimate Audiobooks. Items marked *(from code)* come from existing TODO comments or "not yet implemented" notes.

## Features

- [ ] Implement `--recursePreserve` *(from code: `Processing.py`)*
- [ ] Add an in-place mode that performs fetch, clean, convert and create on files where they already are, without copying or moving them to an output folder (working name `--inPlace`; CLI and GUI)
  - Operations: tag writing (`--fetch` + `--clean`), `--convert`, and sidecar creation beside the book. No output folder, no `--rename` layout, no skips/fails folders (problem books are simply left alone, as in copy mode today)
  - Mutually exclusive with `--move` and `--output`; `--rename` is either invalid with it or means renaming within the same folder. Decide which
  - It is destructive by nature: the original is the only copy, so it needs the safest write path. Work on a temp file in the same folder and rename over the original only when verified (see Failure safety / recovery), and take extra care with `--clean`, which wipes existing tags (see Clean)
  - Convert changes the extension (`.mp3` to `.m4b`): decide whether the original is then deleted, kept alongside, or kept under an opt-in `--keepOriginal`. An existing `.m4b` of the same name needs a collision rule
  - Optional backup: copy originals to a backup folder first, or at least require explicit confirmation (not skipped by `--quick` unless the user also opts in)
  - Dry run must list each file and what would change; the settings confirmation must state plainly that files are modified in place
  - Recursive modes: `--recurseFetch` is straightforward. `--recurseCombine` creates a new file and removes chapters, so it is not really in place; decide whether it is allowed, and where the merged file goes. See also the `--includeRoot` item
  - Re-runs: with no output folder to separate done from not-done, a `--batch` of 10 would pick the same first 10 files every run. Decide how a run knows what is finished, within the clean-and-fresh principle (inspecting the file itself, e.g. already has this tool's tags or is already `.m4b`, is allowed; remembering past runs is not)
  - Preserve what in-place edits can otherwise disturb: file modification times (a library scanner may treat a changed file as new), permissions and ownership, hard links and symlinks, read-only files, files on network shares, and enough free space for the temp copy
  - Threading: two workers must never touch the same file; ties into the threading and duplicates items
  - Update the README, `CLAUDE.md` and the GUI form

## CLI

- [ ] Make `--fetch` default to `both` when passed with no argument (`--fetch` alone currently seems to require a value; `Settings.py` has no optional-arg handling for it, though the README already documents it as `[audible|goodreads|both]`)
  - Keep fetch off when the flag is absent entirely
  - Check `--load`/`--save`: a bare `--fetch` should be stored and restored as `both`
  - Update the README and `CLAUDE.md` flag tables to state the default
- [ ] Make `--input` optional on the CLI, defaulting to the current working directory (it is **required** today)
  - The default output is a sibling `Ultimate Output` next to the input, so running from a folder would write to `<cwd's parent>/Ultimate Output`; decide whether that is still right or whether the default should be inside/next to the cwd
  - Safety: running from a directory like `$HOME` or `/` would sweep up whatever audio is there (especially with a recursive mode and `--move`); consider requiring confirmation when the input was defaulted, unless `--quick`
  - Make it obvious in the settings confirmation and the dry run that the input was defaulted to the cwd
  - `--load`: a saved `input` shouldn't be silently replaced by the cwd; define precedence (explicit flag, then saved value, then cwd)
  - The VSCode debug configs and `Settings.py` validation currently assume an input is always given
  - Update the README and `CLAUDE.md` flag tables

- [ ] Add an opt-in modifier (working name `--includeRoot`) that also processes loose files in the input root when a recursive mode is active, available in both the CLI and the GUI (checkbox)
  - Off by default, so no recursive run gains a processing level the user didn't ask for, which matters most with `--move`
  - A modifier, not a mode: the one-recursive-mode rule stays, and it is only valid together with a recursive mode (otherwise a validation error)
  - Investigate first: how `--recurseCombine` currently treats files in the root. The README says Combine works on mixed libraries "as long as every book has its own folder", so root files may be ignored or mishandled today. Also check what `--recurseFetch` does (it looks like it already includes the root) and what `--recursePreserve` should do once implemented
  - Decide whether, in combine mode, root files are treated as standalone books (as in a plain single-level run) or as chapters of one book. Leaning toward standalone books, which means loose chapters in the root must be put in a folder first; document that clearly
  - Settings confirmation and dry run must say the root is included and list those files separately from the subfolder books
  - `--batch`: do root files count toward the limit, and do they go first or last?
  - `--save`/`--load` carry the setting; GUI form control, saved GUI state, and `Settings.py` validation need it too (`Settings.py` stays the single source of the CLI contract)
  - Update the README and `CLAUDE.md` flag tables
  - Related to the `--input` default item: with no `--input`, the cwd becomes the root being included

## GUI

- [ ] Add a Stop button that gracefully ends a run, so users can change settings or cut short a batch size larger than they have time for
  - **Groundwork in place, no button yet:** `Processing.requestStop()` (graceful, also unblocks a pending fetch panel) and `Processing.abortNow()`; closing the window mid-run now asks first and aborts safely. The CLI already does the graceful stop on Ctrl+C and aborts on the second press.
  - Stop should finish or cleanly abandon the current book, never leave a half-written file in the output or a half-moved book in the input
  - Should work while waiting on a fetch (clipboard or paste panel), not only during conversion
  - The closing summary should still report what was processed, skipped and left untouched
  - Open: finish the current book, or cancel in-flight conversions immediately?
  - Open: should the CLI get the same behavior on Ctrl+C?

## Packaging

- [ ] Package the script so it can be installed and run without cloning the repo and managing a venv
  - Decide target platforms (Linux only, or Windows/macOS too; the README examples use Windows paths)
  - Decide the format: PyInstaller or Nuitka single binary, AppImage/Flatpak, `pipx`-installable package, or a mix
  - ffmpeg/ffprobe: bundle, or require on PATH with a clear first-run error
  - Clipboard helper (`xclip`/`xsel`) on Linux, and the system Tk package for the GUI
  - `ProcessPoolExecutor` conversion workers need `multiprocessing.freeze_support()` and a re-launchable entry point in a frozen build
  - `settings.json`, `gui_state.json` and `Main/logs/` live next to the script today; a packaged app needs a per-user config/log directory
  - One entry point for both CLI and GUI (e.g. `ultimate-audiobooks` and `ultimate-audiobooks --gui`)
  - Versioning and a release process
- [ ] **Low priority:** optional Docker image for headless use (requested by a user once)
  - Main value is bundling Python 3.13, ffmpeg and the pip dependencies, and running on a NAS (Unraid, Synology, TrueNAS) next to Audiobookshelf where Docker is the normal install route
  - Fits the non-interactive modes only: convert, merge chapters, rename from existing tags, OPF generation. Usage would be `docker run` with input and output volumes
  - The interactive fetch can't work as it stands: no browser to open and no clipboard to watch in a container, and the GUI needs a display
  - Not a watch-folder service: that conflicts with the run-clean-every-time design. Users who want scheduling can schedule `docker run` themselves
  - Option to consider: a terminal paste mode for fetch, where the user pastes the book link at a prompt instead of copying it to the clipboard. It would make fetch usable in a container, over SSH and on headless machines, and is worth having independent of Docker
  - Decide base image (ffmpeg build, image size), non-root user and volume file permissions, and where `settings.json` and logs live (see per-user config dirs above)

## Clean (tag writing)

- [ ] Audit `--clean` (`Util.py:cleanMetadata`): confirm it does what's expected, and that the tags it writes actually land in the files
  - Define the expected behavior first: which tags should end up on each format (MP3, M4A/M4B, FLAC/Ogg/Opus), and whether `--clean` should replace all existing tags or only update the ones it knows about
  - Verify writes by reading each file back after `save()` and comparing against the metadata; test every format, in move, copy and convert modes, using the files in `ultimateTestEnvironment/`
  - Check the three call sites separately: conversion worker (`processConversion`), move (tags the original before moving), and copy (tags the copy after copying)
  - Review `track.delete()` / `tags.clear()`, which wipe every existing tag before writing. Confirm what this does to embedded cover art, chapter markers, and any tags the script doesn't know about
  - Formats are treated differently: MP3 and MP4 write empty strings for missing values, while Vorbis only writes non-empty ones. Decide which is right and make them consistent
  - Check custom keys round-trip (`registerCustomKeys` then `readTags`): `author`, `narrator`, `series`, `series_index`, `asin`, `isbn`, `publisher`, `subtitle`, `description`. MP3 reuses `artist` for narrators and `album` for series; verify that's what Audiobookshelf and other players read
  - `save()` has no error handling and "Metadata cleaned" is logged before it runs. A failed write (read-only file, permissions, full disk) should be reported to the user and recorded as a failed step, not silently missed
  - `--clean` only runs when `--fetch` is also set. Decide whether `--clean` alone should do something, or should warn that it does nothing without `--fetch`
  - Check multi-value fields (authors, narrators, genres) are written as multiple values and read back as such
  - Watch for ID3 version issues (v2.3 vs v2.4, leftover ID3v1) that make some players show stale or different values
  - Add repeatable tests for this, since the check should be able to run again after future changes

## Duplicates

- [ ] Better detection and more flexible handling of duplicate books
  - Today a name collision just gets ` - 1`, ` - 2` appended (README, Naming templates), so the same book can be filed twice under different suffixes, and two different books that merely share a name look the same as true duplicates
  - Detection: match on ASIN/ISBN when known, then normalized author + title, then audio fingerprint such as duration and size as a fallback
  - Scope: duplicates within the input, against the output library, or both
  - Distinguish true duplicates from legitimate variants: different narrators, abridged vs unabridged, different editions, format differences (`.mp3` vs `.m4b`)
  - Handling options, ideally a setting such as `--duplicates skip|rename|replace|ask`: skip, keep both (the current suffix behavior), replace, or keep the better one by bitrate or length
  - Interactive prompt in the CLI and GUI for ambiguous matches, with enough info to decide (both paths, durations, formats, bitrates)
  - Report: list duplicates found and what was done with them in the closing summary, and in the skips folder when moving
  - Dry run should show which books would be treated as duplicates
  - Must respect `--move` safety: never delete or overwrite the only copy of a book without an explicit setting
  - Threading: destination-name claims already guard against races in a run; duplicate decisions need the same care when books are processed concurrently

## Extra files

- [ ] Carry along additional files that ship with a book (cover art, existing metadata files, etc.) into the output folder; nothing in `Main/` appears to handle them today, so only the audio and the generated sidecar make it across
  - Decide which files count: images (`cover.jpg`, `folder.jpg`), existing `metadata.opf`/`.nfo`/`.cue`, PDFs and other companion documents
  - Decide how they are matched to a book: same folder as the book's files, or same file stem
  - Behavior per mode: copy vs `--move`, and a folder shared by several single-file books (a file can't belong to just one of them)
  - Interaction with `--rename`: companion files follow the book's destination folder, and renamed to match where it makes sense (e.g. `cover.jpg`)
  - Collisions with generated files: an existing `metadata.opf` vs the one `--create` writes (see `--force`), and cover art vs any art embedded in the audio
  - Merge mode: chapter folders usually hold the cover, and those folders are slated for cleanup after merging, so extras must be carried out before anything is deleted
  - Should it be opt-in (a flag and GUI toggle) or always on?

## Cleanup

- [ ] Have the recursive modes (`--recurseFetch`, `--recurseCombine`, `--recursePreserve`) delete empty directories left behind in the input, only when moving
  - Never in copy mode, and never in a dry run (the dry run should list the directories it would remove)
  - Only remove directories that are truly empty after the run; a folder still holding anything (leftover non-audio files, skipped or failed books, files the user keeps) stays
  - Decide how to treat directories that contain only junk files (`Thumbs.db`, `.DS_Store`, stray `.nfo`/`.jpg`); safest default is to leave them and say so
  - Work bottom-up so nested empty folders collapse, but never remove the input root itself
  - Books moved to `Ultimate Audiobook skips/` and `Ultimate Audiobook fails/` leave their old folders empty too; those count
  - Interaction with Extra files: companion files carried along must be moved before a folder is judged empty, otherwise the folder is wrongly kept (or, worse, wrongly deleted before they're carried)
  - Overlaps with the merge cleanup item below (delete chapter files and folder after merging); one shared cleanup step may be better than two
  - Probably a setting (flag and GUI toggle), and report removed directories in the closing summary
  - Should respect the Stop button: a stopped run only cleans up folders it fully finished

## Merging / chapters

- [ ] Make `--recurseCombine` work with copy mode, not just `--move` *(from code: `FileMerger.py`)*
- [ ] Delete chapter files and folder after merging, without touching subfolders *(from code: `FileMerger.py`)*
  - Chapter files are now removed (after the final output exists); the emptied chapter folder is still left behind, which the Cleanup item covers
- [ ] Detect odd disc-number formats *(from code: `FileMerger.py`)*
- [ ] Handle multi-disc books with no disc tags *(from code: `FileMerger.py`)*
- [ ] Keep original chapter names in chapter metadata *(from code: `FileMerger.py`)*
- [ ] Skip a book that errors during merge instead of crashing the whole run *(from code: `FileMerger.py`)*
  - Implemented, awaiting verification: a plan or merge failure now fails only that book (chapters left intact, moved to the fails folder in move mode)
- [ ] Parse known ffmpeg warnings instead of passing them through *(from code: `FileMerger.py`)*

## Docs

- [ ] Reconcile `--force` status: README says not implemented, `CLAUDE.md` says it works

## Ideas (to discuss)

_Nothing yet._
