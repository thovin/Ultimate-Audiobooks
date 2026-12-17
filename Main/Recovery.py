"""Finishing, or cleaning up after, a run that did not end normally.

At startup this looks for journals (see Journal) left by runs whose process is gone, shows each to the user,
and does what they choose:

  resume   finish the unfinished books from what was recorded, without fetching them again. They are
           finished under the settings that run was started with, not the new run's: the destinations and
           names were decided under those, and mixing the two would put books where neither run meant.
           The new run's own settings then apply to everything else.
  discard  delete that run's leftover partial files and its journal. Originals are never touched.
  leave    do nothing now. The new run steps around those books (their sources and destination names are
           reserved), so nothing is processed twice and nothing collides.

Unattended runs (--quick, or no terminal) never resume or discard on their own: deleting or finishing work
nobody asked about is not a decision a script should make for the user.
"""
import logging
from argparse import Namespace
from pathlib import Path

import Journal
import Processing
import Reporter
import Safety
import Settings
from Util import Metadata, claimedPaths

log = logging.getLogger(__name__)

#settings whose difference between the interrupted run and this one matters enough to mention
_COMPARED = ("input", "output", "move", "convert", "clean", "fetch", "create", "rename", "require", "force")


def _differences(old, current):
    lines = []
    for key in _COMPARED:
        then, now = old.get(key), getattr(current, key, None)
        if (then or None) != (now or None):
            lines.append(f"{key}: {then} → {now}")
    return lines


def _offer(info, current):
    settings = info.settings
    return Reporter.RecoveryOffer(
        runId=info.runId, started=info.started, input=str(settings.get("input", "?")),
        output=str(settings.get("output", "?")), mode="move" if settings.get("move") else "copy",
        done=len(info.finished()), unfinished=len(info.unfinished()),
        differences=_differences(settings, current) if info.valid else [],
        valid=info.valid, problem=info.reason)


def check(current, apply):
    """Run the startup check. current is this run's Settings; apply(settings) installs a Settings object
    in every module that holds one (Main supplies it)."""
    infos = Journal.scan()
    if not infos:
        return

    choices = Reporter.chooseRecovery([_offer(i, current) for i in infos], current.quick)

    left = []
    for info in infos:
        action = choices.get(info.runId, "leave")
        if action == "discard":
            kept = Journal.discard(info)
            Reporter.notice(f"Discarded the interrupted run's leftovers ({info.runId})."
                            + (f" Kept {len(kept)} merged file(s) that have no other copy: {', '.join(kept)}" if kept else ""))
            if kept:
                left.append(info)
        elif action == "resume" and info.valid:
            if not _resume(info, current, apply):
                left.append(info)
        else:
            left.append(info)

    apply(current)   #whatever a resume did to the modules' settings, this run's are what the rest of the run uses
    for info in left:
        for book in info.unfinished():
            Processing.excludedSources.add(str(book["id"]))
            source = (book.get("job") or {}).get("source")
            if source:
                Processing.excludedSources.add(str(source))
    claimedPaths.update(Journal.claimedFinals(left))
    if left:
        Reporter.notice(f"{len(left)} interrupted run{'s' if len(left) != 1 else ''} left for later. "
                        "Their books will be skipped by this run.")


def _bookFrom(record):
    job = record["job"]
    book = Processing.Book(record["id"], record.get("label") or Path(record["id"]).name, record.get("sourceName"))
    if (record.get("merge") or {}).get("files"):
        pass  #a combined book: the merge is planned again from its chapter folder
    else:
        book.source = Path(job["source"])
        book.id = record["id"]
    md = Metadata()
    for key, value in job["md"].items():
        setattr(md, key, value)
    book.md, book.type, book.final = md, job["type"], job["final"]
    book.duration, book.codec = job.get("duration", -1), job.get("codec")
    return book


def _alreadyDone(record):
    """A book whose output is in place but whose journal never said so (the crash came between the two)."""
    job = record["job"]
    if not Safety.verifyOutput(job["final"]):
        return False
    merge = record.get("merge") or {}
    if Processing.settings.move:
        for path in [job["source"], *merge.get("files", [])]:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
    return True


def _resume(info, current, apply):
    """Finish an interrupted run's unfinished books under its own settings. True once it has dealt with them."""
    args = {**Settings.defaults(), **info.settings, "quick": True, "save": False, "load": False,
            "default": False, "dryRun": False}
    try:
        old = Settings.Settings(Namespace(**args))
    except Settings.ConfigError as e:
        Reporter.notice(f"Can't resume the interrupted run ({info.runId}): {e}")
        return False

    apply(old)
    Path(old.output).mkdir(parents=True, exist_ok=True)
    Reporter.notice(f"Resuming {len(info.unfinished())} book(s) from an interrupted run, under that run's settings.")

    books = []
    for record in info.unfinished():
        label = record.get("label") or Path(record["id"]).name
        if _alreadyDone(record):
            Reporter.notice(f"{label}: already finished before the interruption.")
            continue
        merging = bool(record.get("merge"))
        source = Path(record["id"] if merging else record["job"]["source"])
        if not source.exists():
            Reporter.notice(f"{label}: its source is gone ({source}); can't resume it.")
            continue
        book = _bookFrom(record)
        claimedPaths.add(Path(book.final))
        books.append(book)

    stopped = False
    try:
        if books:
            stopped, left = Processing._runBooks(books, "Resuming an interrupted run",
                                                 combine=any(b.source.is_dir() for b in books), resumed=True)
            if not stopped:
                Reporter.phaseFinished("Interrupted run completed")
    finally:
        Journal.discard(info)  #its unfinished books now live in the resumed run's own journal
    return True
