# Ultimate Audiobooks

This program simplifies processing audiobook files into a clean library structure ready for apps like Audiobookshelf.

**AI disclosure:** While the original project was entirely written by hand, this tool has been significantly altered and added to with the assistence of generative AI. 

⚠️ **Warning:** Always back up your audiobook files before use. The tool defaults to copying files instead of moving them, but data safety is not guaranteed. If a failure occurs try re-running the program and it may be able to pick up where it was cut off.

If **fetch** is passed, books are organized into `<output>/<author>/<title>/`. Otherwise they go directly into `<output>`. Use `--rename` to choose your own layout (see [Naming templates](#naming-templates)).

---

## Features

- Copy or move audiobooks into structured folders (`Author/Title`)
- Fetch metadata from **Audible** and/or **Goodreads** interactively
- Clean and overwrite file tags with fetched metadata
- Convert audio files to `.m4b`
- Merge multi-chapter folders into single files with chapter markers
- Generate `.opf` or infotext `.nfo` metadata sidecar files for library apps like Audiobookshelf
- Batch processing
- Save, reload, and reset settings

**Supported input formats:** `.mp3`, `.mp4`, `.m4a`, `.m4b`, `.flac`, `.opus`, `.ogg`/`.oga`, `.wav`, `.wma`

Tag support varies by format. `.wav` files carry no readable tags, so `--fetch` searches by file name. `.wma` tags can be read but not written. Where a requested step can't apply to a file, a note is shown for that book. With `--convert` the finished `.m4b` is tagged normally whatever the source was.

---

## Requirements

- **Python 3.13**
- **System dependencies**
  - [ffmpeg](https://ffmpeg.org/) (for conversion and chapter merging)
  - Linux: clipboard utility such as `xclip` or `xsel` (for fetch support)
- **Python libraries** — install with:
  ```
  pip install -r requirements.txt
  ```
  (primary packages: `mutagen`, `requests`, `beautifulsoup4`, `pyperclip`, `psutil`, `pydub`)

---

## Arguments

### Input/Output
- `-I, --input <path>`
  **Required.** Path to input folder containing audiobook files.
- `-O, --output <path>`
  Destination folder. Defaults to a folder named `Ultimate Output` **next to** the input folder (`<input's parent>/Ultimate Output`).
- `-M, --move`
  Move files instead of copying (default is copy). In copy mode, skipped/failed books are left in place; in move mode they are moved to the skips/fails folders.

### Metadata
- `-FM, --fetch [audible|goodreads|both]`
  Interactive metadata fetch. A browser search opens for each book; copy the correct Audible/Goodreads book page link to your clipboard to continue, or copy the word `skip` to skip the book.
- `-CL, --clean`
  Overwrite file tags with fetched metadata (use together with `--fetch`).
- `-CR, --create [INFOTEXT|OPF]`
  Generate a metadata sidecar file beside each book: `metadata.opf` for OPF, or a plain-text `metadata.nfo` in the layout Audiobookshelf reads for INFOTEXT. Existing files are skipped unless `--force`.
- `-FO, --force`
  Overwrite existing sidecar files (**not yet implemented**).

### File Conversion
- `-CV, --convert`
  Convert all files to `.m4b` (requires ffmpeg). MP3, FLAC, Opus, Ogg, WAV and WMA are always transcoded to AAC. MP4/M4A/M4B files have their actual audio codec inspected: files already encoded as AAC or ALAC are passed through untouched (no quality loss). Anything else (e.g. a non-standard codec inside an `.mp4`/`.m4b` container) is transcoded to AAC.
- `-W, --workers <int>`
  Number of parallel conversion workers. Defaults to an automatic value based on CPU cores and available memory.

### Recursive Processing Mode (choose one — enforced)
Note: Combine and Preserve processing modes can be used on libraries of mixed whole book files and chapter files **as long as** every book has its own folder.
- `-RF, --recurseFetch`
  Process all files in input and subfolders as separate books.
- `-RC, --recurseCombine`
  Combine chapter files within subfolders into complete books with chapter markers. Chapters are ordered by track/disc number tags, with filename-number fallback. **Currently requires `--move`.**
- `-RP, --recursePreserve`
  Treat subfolder files as chapters without combining (**not yet implemented**).

### Execution Control
- `-B, --batch <int>`
  Max number of books per run. Default = 10.
- `-DR, --dryRun`
  Show what would happen and write nothing. 
- `-Q, --quick`
  Skip settings confirmation (for scripting).
- `-LL, --logLevel [DEBUG|INFO|WARNING|ERROR|CRITICAL]`
  Set logging verbosity. Default = INFO.
- `-RN, --rename <template>`
  Choose where each book goes and what it is called. See [Naming templates](#naming-templates).
- `-RQ, --require <fields>`
  Skip any book that has no value for one of these placeholders, e.g. `--require author,title` (comma separated, not case sensitive). Without it, a missing value is just left out of the name. Each field must appear in the rename template. See [Naming templates](#naming-templates).

### Saved Settings
Settings are stored in `settings.json` next to `Main.py`, so they work no matter which directory you launch from.
- `-S, --save`
  Save this run's settings (after defaults are resolved) for future use.
- `-L, --load`
  Load saved settings. Any option you explicitly pass on the command line overrides the saved value. The GUI has an option to automatically load saved settings on launch.
- `-D, --default`
  Reset saved settings by deleting `settings.json`, then continue the run with pure command-line values. Cannot be combined with `--load`. Combine with `--save` to reset and save fresh settings in one run.

---

# How to run

Clone this project, install requirements, then run `Main/Main.py` with args (examples below) — or launch the GUI.

```
pip install -r requirements.txt
python Main/Main.py --input /path/to/audiobooks [OPTIONS]
```

## GUI

```
python Main/GUI.py
```

- Metadata fetch uses an in-app panel per book, with a selectable input mode (**Clipboard is the default and recommended**): in Clipboard mode, the browser search opens automatically for each book (like the CLI) and simply copying the book page link continues the run — no extra clicks. in Paste box mode, nothing opens or is detected automatically — you open the search and paste the link deliberately.
- The window remembers its size, position, sidebar width, and interface settings between sessions (stored in `Main/gui_state.json`)
- Linux note: tkinter requires the system Tk package (`sudo pacman -S tk` on Arch, `sudo apt install python3-tk` on Debian/Ubuntu)

---

# Example calls

The most basic use. All audio files in the root **input** folder will be processed as individual books and copied to `c:\some\input\Ultimate Output` (a sibling of the input folder). Files in subdirectories will be ignored.

`Main.py --input c:\some\input\folder`

&nbsp;

This will **fetch** metadata interactively, **clean** the file tags, **create** an OPF metadata file, and **move** the books to `c:\some\input\Ultimate Output\<author>\<title>`. This is done for all books in the input folder and any subfolders until completion or the **batch** size is reached.

`Main.py --clean --create opf --fetch both --move --recurseFetch --input c:\some\input\folder`

&nbsp;

This will set the **batch** size to be virtually infinite, recursively combine and process all chapter files, and **output** them to `c:\some\output\folder`. It also **saves** the settings used on this execution for later reuse.

`Main.py --batch 99999 --save --move --recurseCombine --input c:\some\input\folder --output c:\some\output\folder`

&nbsp;

This will **load** the previously saved settings, overriding **input**, **move**, and **quick** with the values given here. Everything else (batch size, output, recursive mode, etc.) comes from the save file.

`Main.py --load --quick --move --input c:\some\input\folder`

---

## Naming templates

`--rename` takes a path template, relative to the output folder. `/` separates folder levels and the last part is the filename.

```bash
python Main.py -I books --fetch audible --rename "{author}/{series}/{series} {volume:02} - {title} ({year})"
# -> Barnaby Quillfeather/The Honk Chronicles/The Honk Chronicles 01 - How to Befriend a Goose (2021).m4b
```

**Data:** `{author}` `{authors}` `{title}` `{subtitle}` `{series}` `{volume}` `{narrator}` `{narrators}` `{publisher}` `{year}` `{genre}` `{asin}` `{isbn}` `{filename}`

- `{authors}` and `{narrators}` list everyone, joined with ` & `; `{author}`, `{narrator}` and `{genre}` are the first.
- `{filename}` is the original file name without its extension (for a combined book, the chapter folder's name).
- `{volume:02}` pads numbers (`1` becomes `01`, `1.5` becomes `01.5`).
- Values come from the file's own tags first, and anything `--fetch` finds replaces them. Tags are read strictly, because guessing wrong puts a book in the wrong folder: this tool's own tags (written by `--clean`), title, composer and album artist are used, but the generic `artist` and `album` tags are not, since taggers use them for author, narrator, book or series inconsistently. So an untagged file has no author or series, and `{title}` falls back to the file name.
- Empty values are dropped: a level whose placeholders are all empty disappears, and leftovers like `" - "` or `()` are tidied, so `{series}/{title}` gives plain `{title}` for a standalone book.
- Characters that are unsafe in file names (including commas) are removed from the data, and `/` inside a title can never create a folder.
- When a finished book has values left out, the run report shows the final path and which placeholders were not found. To prevent this truncation, use `--require`: a book missing a required field is skipped (listed with the reason in the skip summary, and moved to `Ultimate Audiobook skips/` with `--move`) instead of being filed without it. Example: `--rename "{author}/{title}/{title}" --require author` never files a book without an author folder.
- If two books end up with the same name, the later ones get ` - 1`, ` - 2`, and so on.
