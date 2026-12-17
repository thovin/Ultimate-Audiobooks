"""The run journal: what lets a run that was killed (power loss, kill -9, a crash) be finished later.

Interactive fetching is the slow human part of a run, so the one thing worth surviving a crash is what the
user typed in. While a run goes, every book's progress is appended to a journal file, each line flushed to
disk as it is written. If the process dies, the next start finds the journal, sees that its owner is gone,
and offers to finish the unfinished books from it without asking the user again.

This is the one deliberate exception to "a run knows nothing about past runs": the journal is only ever read
by recovery, is never consulted for how a normal run behaves, and is deleted when its run completes.

Layout, outside the input and output folders so a later run finds it whatever folders it is given:

    Main/runs/<runId>/journal.jsonl   append-only, one JSON object per line
    Main/runs/<runId>/lock            the owning process (pid + start time) while the run is alive

Records ("t" is the kind). Book records update the book named by "id":

    header   run id, version, pid, start time, the full settings snapshot
    workdir  where this run keeps merge intermediates
    book     state planned | merged | fetched | done | failed | skipped, plus whatever else is known
             ("job" holds everything needed to rebuild the book's conversion or copy, "merge" the
             chapter merge's plan)

A truncated final line (a write cut short by the power going) is ignored on replay.
"""
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

import psutil

import Safety

log = logging.getLogger(__name__)

#anchored next to the code like settings.json, so it is found whatever directory the program is started from
RUNS_DIR = Path(__file__).resolve().parent / "runs"
VERSION = 1

TERMINAL = ("done", "failed", "skipped")


def _selfKey():
    pid = os.getpid()
    try:
        return {"pid": pid, "created": psutil.Process(pid).create_time()}
    except psutil.Error:
        return {"pid": pid, "created": 0}


def _ownerAlive(lock):
    """Is the process named in a lock file still running? Compares the start time too, so a recycled pid
    is not mistaken for the original owner."""
    try:
        process = psutil.Process(int(lock["pid"]))
        return process.is_running() and abs(process.create_time() - float(lock.get("created", 0))) < 2
    except (psutil.Error, KeyError, ValueError, TypeError):
        return False


class Journal:
    def __init__(self, runId, settings, root=None):
        self.runId = runId
        self.dir = Path(root or RUNS_DIR) / runId
        self.dir.mkdir(parents=True, exist_ok=True)
        self._mutex = threading.Lock()
        self._closed = False
        self._lockPath = self.dir / "lock"
        self._lockPath.write_text(json.dumps(_selfKey()))
        self._file = open(self.dir / "journal.jsonl", "a", encoding="utf-8")
        self.record("header", v=VERSION, runId=runId, pid=os.getpid(), started=time.time(),
                    settings=dict(vars(settings)))

    def record(self, kind, **fields):
        line = json.dumps({"t": kind, **fields}, default=str)
        with self._mutex:
            if self._closed:
                return
            try:
                self._file.write(line + "\n")
                self._file.flush()
                os.fsync(self._file.fileno())
            except OSError:
                #a journal that cannot be written must not stop the run it only exists to protect
                log.debug("Could not write the run journal", exc_info=True)

    def book(self, bookId, state, **fields):
        self.record("book", id=str(bookId), state=state, **fields)

    def close(self, keep):
        """End the run's journal. keep=False (everything finished) deletes it; keep=True leaves it for recovery."""
        with self._mutex:
            if self._closed:
                return
            self._closed = True
            try:
                self._file.close()
            except OSError:
                pass
        self._lockPath.unlink(missing_ok=True)
        if not keep:
            shutil.rmtree(self.dir, ignore_errors=True)


class RunInfo:
    """What replaying a journal found."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.runId = self.dir.name
        self.valid = False
        self.reason = ""
        self.version = 0
        self.started = 0.0
        self.settings = {}
        self.workDir = None
        self.books = {}   #id -> merged dict of everything recorded about the book

    def unfinished(self):
        """Books with a fetch on record and no outcome: the ones recovery can finish without asking again."""
        return [b for b in self.books.values() if b.get("job") and b.get("state") not in TERMINAL]

    def finished(self):
        return [b for b in self.books.values() if b.get("state") in TERMINAL]

    def partialFolders(self):
        """Folders where this run may have left partial files."""
        folders = set()
        for book in self.books.values():
            final = (book.get("job") or {}).get("final")
            if final:
                folders.add(str(Path(final).parent))
        if self.workDir:
            folders.add(self.workDir)
        return sorted(folders)


def load(directory):
    info = RunInfo(directory)
    path = info.dir / "journal.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        info.reason = f"journal unreadable: {e}"
        return info

    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue  #the truncated tail of an interrupted write, or damage; nothing after it can be trusted less than before
        kind = item.get("t")
        if kind == "header":
            info.version = item.get("v", 0)
            info.started = item.get("started", 0.0)
            info.settings = item.get("settings") or {}
        elif kind == "workdir":
            info.workDir = item.get("path")
        elif kind == "book" and "id" in item:
            book = info.books.setdefault(item["id"], {"id": item["id"]})
            book.update({k: v for k, v in item.items() if k not in ("t",)})

    if info.version != VERSION:
        info.reason = f"written by an unrecognized version ({info.version})"
    elif not info.settings:
        info.reason = "no settings recorded"
    else:
        info.valid = True
    return info


def scan(root=None):
    """Journals left by runs that are no longer alive, oldest first. A journal whose owner is still running
    is another instance at work and is never touched."""
    root = Path(root or RUNS_DIR)
    found = []
    if not root.is_dir():
        return found
    for directory in sorted(root.iterdir()):
        if not (directory / "journal.jsonl").is_file():
            continue
        lock = directory / "lock"
        try:
            if lock.is_file() and _ownerAlive(json.loads(lock.read_text())):
                continue
        except (OSError, ValueError):
            pass
        found.append(load(directory))
    return sorted(found, key=lambda i: i.started)


def pendingSources(infos):
    """Source paths of every unfinished book in these journals, so a new run leaves them alone."""
    sources = set()
    for info in infos:
        for book in info.unfinished():
            sources.add(str(book["id"]))
            for key in ("source",):
                if book.get(key):
                    sources.add(str(book[key]))
    return sources


def claimedFinals(infos):
    """Destination paths recovered books will land on, so a new run does not hand the same names out."""
    finals = set()
    for info in infos:
        for book in info.unfinished():
            final = (book.get("job") or {}).get("final")
            if final:
                finals.add(Path(final))
    return finals


def discard(info):
    """Delete a dead run's partial files and its journal. Returns paths deliberately left in place.

    A merged file in the temp folder is normally a copy of chapters that are still on disk, so it goes. If
    the chapters are gone and the book never reached its destination, it is the only copy and stays."""
    kept = []
    for folder in info.partialFolders():
        Safety.sweepPartials(folder, info.runId)

    for book in info.books.values():
        merge = book.get("merge")
        if not merge:
            continue
        merged = Path(merge.get("finalPath", ""))
        chapters = [Path(f) for f in merge.get("files", [])]
        finalExists = Path((book.get("job") or {}).get("final", "")).is_file() if book.get("job") else False
        onlyCopy = merged.is_file() and not any(c.exists() for c in chapters) and not finalExists
        if onlyCopy:
            kept.append(str(merged))
            continue
        for path in [merged, Path(merge.get("concatPath", "")), Path(merge.get("chapPath", ""))]:
            try:
                if path.name and path.is_file():
                    path.unlink()
            except OSError:
                pass

    if info.workDir and not kept:
        try:
            Path(info.workDir).rmdir()
        except OSError:
            pass
    if not kept:
        shutil.rmtree(info.dir, ignore_errors=True)
    else:
        log.debug("Journal %s kept: merged files with no other copy remain", info.runId)
    return kept
