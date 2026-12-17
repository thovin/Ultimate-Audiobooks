"""Helpers that make every output either whole or absent, and let a run be stopped cleanly.

The rule they implement: nothing is ever written to its final name directly. Work goes to a hidden
partial name beside the destination, is verified, and is renamed into place in one step (os.replace is
atomic on one filesystem). A crash therefore leaves, at worst, a partial file with this tool's marker in
its name, never a half-written book under a real name. In move mode a source is removed only after its
output is in place, so at every instant a book exists in at least one complete copy.

Import-light on purpose: pool workers import this module.
"""
import hashlib
import logging
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

#every temporary output carries this in its name, so leftovers are recognizable as ours and nothing else
PARTIAL_MARK = ".ua-partial-"

#the id of the current run; set in the parent at run start and in each worker by the pool initializer
runId = ""


class RunAborted(BaseException):
    """Raised to unwind a run when the user asked it to stop (GUI Stop, closing the window).

    A BaseException on purpose: the per-book handlers catch Exception so one bad book cannot end a run,
    and a stop must not be mistaken for a bad book."""


#set by the front end to ask the run to stop at the next safe point
_abort = threading.Event()


def requestAbort():
    _abort.set()


def clearAbort():
    _abort.clear()


def abortRequested():
    return _abort.is_set()


def checkAbort():
    if _abort.is_set():
        raise RunAborted()


def newRunId():
    return uuid.uuid4().hex[:8]


def isPartial(path):
    return PARTIAL_MARK in Path(path).name


def partialFor(final, run=None, suffix=None):
    """The hidden working name for a final path. Same folder (so the rename into place is atomic), a
    leading dot, the run id, and a short hash of the full final path so a truncated stem cannot collide."""
    final = Path(final)
    run = run or runId or "norun"
    digest = hashlib.sha1(str(final).encode("utf-8", "replace")).hexdigest()[:6]
    stem = final.stem[:80]  #keep clear of the 255-byte filename limit however long the real name is
    return final.with_name(f".{stem}{PARTIAL_MARK}{run}-{digest}{suffix or final.suffix}")


def sweepPartials(folder, run):
    """Delete this run's partial files in one folder. Returns the paths removed."""
    removed = []
    try:
        for path in Path(folder).glob(f".*{PARTIAL_MARK}{run}-*"):
            try:
                if path.is_file():
                    path.unlink()
                    removed.append(path)
            except OSError:
                log.debug("Could not remove partial %s", path, exc_info=True)
    except OSError:
        pass
    return removed


def probeDuration(path):
    """Seconds of audio according to ffprobe, or None when it cannot be read."""
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', 'file:' + str(path)],
            capture_output=True, text=True, timeout=300)
        text = result.stdout.strip()
        return float(text) if result.returncode == 0 and text else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def verifyOutput(path, expectedSeconds=-1):
    """True when path is a readable, non-empty audio file of roughly the expected length.

    expectedSeconds should come from the same tool (probeDuration of the source) so the comparison is
    like for like; the tolerance only has to absorb encoder padding and container rounding, while a
    truncated or empty output is far outside it. With no expectation it only checks that the file reads."""
    path = Path(path)
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
    except OSError:
        return False

    duration = probeDuration(path)
    if duration is None:
        return False
    if expectedSeconds and expectedSeconds > 0:
        return abs(duration - expectedSeconds) <= max(3.0, expectedSeconds * 0.02)
    return True


def _fsync(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  #not every filesystem supports it; the rename below is still atomic
    finally:
        os.close(fd)


def commit(partial, final):
    """Make a finished partial the real file: flush it, rename it into place, flush the folder entry."""
    partial, final = Path(partial), Path(final)
    if final.exists():
        #final names are claimed by the parent so this should not happen; never overwrite a book if it does
        raise FileExistsError(f"Output already exists: {final}")
    _fsync(partial)
    os.replace(partial, final)
    if hasattr(os, "O_DIRECTORY"):
        _fsync(final.parent)
    return final


def sameDevice(a, b):
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def placeFile(source, final, move, run=None, tag=None):
    """Put source at final, whole or not at all. Returns final.

    move=True removes source, but only once final is in place. A same-device move that needs no tagging is
    a plain rename. Otherwise the content is copied to a partial, tagged if tag is given (tag(partial) is
    called on the copy, never on the original), checked, and renamed into place before the source goes.
    A crash between the rename and the unlink leaves two complete copies, never none."""
    source, final = Path(source), Path(final)
    final.parent.mkdir(parents=True, exist_ok=True)

    if final.exists():
        raise FileExistsError(f"Output already exists: {final}")

    if move and tag is None and sameDevice(source, final.parent):
        os.replace(source, final)
        return final

    partial = partialFor(final, run)
    partial.unlink(missing_ok=True)
    try:
        shutil.copy(source, partial)
        if tag is not None:
            tag(partial)
        elif partial.stat().st_size != source.stat().st_size:
            raise OSError(f"Copy of {source.name} is the wrong size")
        commit(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    if move:
        source.unlink(missing_ok=True)
    return final
