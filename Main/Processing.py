import logging
from Settings import getSettings
from pathlib import Path
import mutagen
import mutagen.mp3
from Util import (Metadata, Conversion, ConversionError, fetchMetadata, convertToM4B, placeBook,
                  getAudioFiles, getUniquePath, calculateWorkerCount, createSidecar, getAudioCodec,
                  canReadTags, canWriteTags, readTags, mergeMetadata, claimedPaths, ALWAYS_TRANSCODE_TYPES)
import FileMerger
from FileMerger import (MergePlanError, MergeJob, chapterFiles, findChapterFolders, prepareMerge,
                        runMergeJob, cleanupMerge)
from BookStatus import skipBook, failBook, getOriginalPath
import Naming
import Reporter
import Journal
import Safety
from Scheduler import Scheduler, Job
import os
import threading
import math
from typing import NamedTuple, Optional


log = logging.getLogger(__name__)
settings = None

#Sources belonging to an interrupted run that is still waiting to be resumed. A new run leaves them alone
#(see Recovery), so the same book is never processed twice.
excludedSources = set()


class JobResult(NamedTuple):
    """What a pool worker hands back. Workers never touch skip/fail bookkeeping (their module state is
    empty under forkserver); the parent decides what a result means for the book."""
    ok: bool
    reason: Optional[str] = None   #why it failed, when it did
    path: Optional[str] = None     #the output on success


class PlaceJob:
    #pickled to a worker: a book to copy or move as it is
    def __init__(self, file, final, md, label=None):
        self.file = file
        self.final = final
        self.md = md
        self.label = label


def loadSettings():
    global settings
    settings = getSettings()
    claimedPaths.clear()  #a fresh run must not inherit the previous run's claims (GUI reuses the process)
    excludedSources.clear()


# ---------- worker entry points (module level, so a pool can pickle them by name) ----------

def convertWorker(c, settings):
    try:
        final = convertToM4B(c.file, c.type, c.md, settings, c.duration, c.codec, c.label)
    except ConversionError as e:
        return JobResult(False, "Conversion failed", str(e.source))
    return JobResult(True, None, str(final))


def placeWorker(p, settings):
    try:
        final = placeBook(p.file, p.final, p.md, settings, p.label)
    except Exception as e:
        log.error(f"Could not place {Path(p.file).name}", exc_info=True)
        return JobResult(False, f"Could not {'move' if settings.move else 'copy'} the file: {e}", str(p.file))
    return JobResult(True, None, str(final))


def mergeWorker(job, settings):
    ok = runMergeJob(job, settings)
    return JobResult(ok, None if ok else "ffmpeg error during chapter merge", job.finalPath if ok else None)


def _workerCount():
    numWorkers = settings.workers
    if numWorkers == -1:
        numWorkers = math.floor(calculateWorkerCount())

        if numWorkers > 0:
            log.debug(f"Number of workers not specified, set to {numWorkers} based on system CPU count and available memory")
        else:
            numWorkers = 1
            log.debug("Number of workers not specified and unable to retrieve relevant system information. Defaulting to 1 worker.")
    return max(1, numWorkers)


def _dryRunSteps(combine=False):
    #Short human phrases for the per-book pipeline implied by the current settings, mirroring
    #processFile's decision flow. Keep in sync with processFile. No disk access.
    steps = []
    if combine:            steps.append("combine chapters")
    if settings.fetch:     steps.append(f"fetch metadata ({settings.fetch})")
    if settings.create:    steps.append(f"create {settings.create} sidecar")
    if settings.convert:   steps.append("convert .m4b")
    if settings.rename:    steps.append("rename")
    if settings.clean:     steps.append("write tags")
    steps.append("move" if settings.move else "copy")
    return steps


def _destinationKnown(combine=False):
    #A destination depends on the file's name, its own tags and the template, all readable without
    #writing anything, so it can be worked out exactly. It can't be when it needs fetched metadata (a
    #dry run deliberately doesn't fetch), or the tags of a merged file that doesn't exist yet.
    if not Naming.usesMetadata(Naming.effectiveTemplate(settings)):
        return True
    return not settings.fetch and not combine


def _tagsOf(file):
    #the book's own tags for a dry run; a folder (combine) or unreadable file has none
    try:
        return readTags(mutagen.File(file, easy=True)) if Path(file).is_file() else Metadata()
    except Exception:
        return Metadata()


def _plannedDestination(file, suffix, source=None):
    #"-> path under the output folder" for the dry run, from the same _destination the real run uses
    #returns (text, placeholders that would be left out of the name)
    md = _tagsOf(file)
    missing = Naming.missingRequired(Naming.parseRequired(settings.require), md)
    if missing:
        return "→ would be skipped: not found: " + ", ".join(missing), ()
    path = _destination(file, md, suffix, source)
    return "→ " + path.relative_to(settings.output).as_posix(), tuple(md.renameMissing)


def _planBooks(files):
    #(label, detail) for each file, with the destination as the detail when it can be known
    known = _destinationKnown()
    books = []
    for f in files:
        detail, missing = _plannedDestination(f, ".m4b" if settings.convert else f.suffix.lower()) if known else (None, ())
        books.append(Reporter.PlannedBook(f.name, detail, missing))
    claimedPaths.clear()  #the preview reserved names to show collisions; none of that should outlive it
    return books


def _reportDryRunPlan(books, combine=False, emptyNote="no audio files found in the input folder"):
    #Describe the run rather than performing it. Every front end renders the same plan object.
    #books: list of (label, detail-or-None), detail e.g. "(2 chapters) → Lib/Book.mp3".
    example = Naming.preview(Naming.effectiveTemplate(settings), ".m4b" if settings.convert else ".mp3")
    if not _destinationKnown(combine):
        example += "  (sample book; real names come from each book's metadata)"
    Reporter.dryRunPlanned(Reporter.DryRunPlan(
        output=settings.output,
        verb="move" if settings.move else "copy",
        modeNote="originals removed from source" if settings.move else "originals left in place",
        layout=Naming.effectiveTemplate(settings),
        layoutExample=example,
        steps=_dryRunSteps(combine),
        books=list(books),
        combine=combine,
        emptyNote=emptyNote,
        required=", ".join(Naming.parseRequired(settings.require))))


def dryRunCombine(infolder):
    #Folder-level preview of recurse-combine without invoking the ffmpeg merge. Each
    #subfolder that holds audio files is treated as one book (as combineAndFindChapters does).
    books = []
    known = _destinationKnown(combine=True)
    for folder in sorted(p for p in infolder.rglob('*') if p.is_dir()):
        if len(books) >= settings.batch:
            break
        files = getAudioFiles(folder)
        if files:
            detail = f"({len(files)} chapter{'s' if len(files) != 1 else ''})"
            missing = ()
            if known:
                #several chapters merge into one file; same suffix rule as FileMerger.mergeBook
                first = files[0].suffix.lower()
                suffix = ".m4b" if settings.convert or (len(files) > 1 and first in ALWAYS_TRANSCODE_TYPES) else first
                text, missing = _plannedDestination(folder, suffix, source=folder.name)
                detail += " " + text
            books.append(Reporter.PlannedBook(folder.name, detail, missing))
    claimedPaths.clear()
    _reportDryRunPlan(books, combine=True,
                      emptyNote="no subfolders with audio files found to combine")


def _destination(file, md, suffix, source=None):
    #Where a book lands, unique among the files already there and the books already placed this run.
    #The one place the --rename template meets the file system, shared by the real run and the dry run
    #so a preview cannot drift from what happens. source overrides {filename} (default: derived from file).
    folders, stem, md.renameMissing = Naming.resolve(Naming.effectiveTemplate(settings), md, source or _sourceName(file))
    folder = Path(settings.output).joinpath(*folders)
    return getUniquePath(stem + suffix, folder, claim=True)


def _placement(finalPath, md):
    #what a finished book reports about where it went: its path under the output folder, and which
    #template placeholders had nothing to fill them
    try:
        relative = Path(finalPath).relative_to(settings.output).as_posix()
    except ValueError:
        relative = Path(finalPath).name
    return Reporter.Placement(relative, tuple(md.renameMissing))


def _sourceName(file):
    #What {filename} means for this book: its own name, or for a combined book the chapter folder
    #it was assembled from (the merged file in the temp folder has an assembled name nobody chose)
    original = getOriginalPath(file)
    return original.name if original.is_dir() else original.stem




# ---------- the per-book pipeline ----------

class Book:
    """One book as the parent tracks it through a run. A plain book is a file; a combined book is a chapter
    folder whose merge runs in the background while the user is still answering fetch prompts."""

    def __init__(self, source, label, sourceName=None):
        self.source = Path(source)        #the file, or for a combined book its chapter folder
        self.id = str(source)
        self.label = label
        self.sourceName = sourceName      #what {filename} means; None means derive it from the file
        self.merge = None                 #MergeJob for a combined book
        self.firstTrack = None
        self.planError = None
        self.lock = threading.Lock()
        self.mergeState = "none"          #none | queued | done | failed | cancelled
        self.mergeJob = None
        self.pending = None               #("skip"|"fail", reason) to apply once a running merge has stopped
        self.metadataReady = False
        self.submitted = False
        self.finished = False
        self.md = None
        self.type = ""
        self.duration = -1
        self.codec = None
        self.final = None


class Run:
    """The state of one run of the pipeline: its scheduler, journal, and temp folder."""

    def __init__(self):
        self.runId = Safety.newRunId()
        self.scheduler = None
        self.journal = None
        self.workDir = None
        self.books = {}


_run = None


def _currentRun():
    return _run


def _filterExcluded(items):
    if not excludedSources:
        return list(items)
    kept = [i for i in items if str(i) not in excludedSources]
    if len(kept) != len(items):
        log.debug("Leaving %d item(s) alone: they belong to an interrupted run awaiting recovery", len(items) - len(kept))
    return kept


def _release(book):
    #give back the destination name a book claimed but never used
    if book.final:
        claimedPaths.discard(Path(book.final))


def _settle(book, status, reason):
    """Mark a book skipped or failed. A combined book whose merge is running can't be touched (ffmpeg is
    reading its chapters), so the outcome waits until the merge has stopped."""
    run = _run
    with book.lock:
        if book.merge and book.mergeState == "queued":
            if run.scheduler.cancel(book.mergeJob):
                book.mergeState = "cancelled"
            else:
                book.pending = (status, reason)
                return
    _applySettle(book, status, reason)


def _applySettle(book, status, reason):
    run = _run
    if book.finished:
        return
    book.finished = True
    if book.merge:
        cleanupMerge(book.merge, removeChapters=False)  #the chapters are the book; only the working files go
    _release(book)
    if status == "skip":
        skipBook(book.source, reason, bookId=book.id)
        run.journal.book(book.id, "skipped", reason=reason)
    else:
        failBook(book.source, reason, bookId=book.id)
        run.journal.book(book.id, "failed", reason=reason)


def _onMergeResult(book, job, result):
    with book.lock:
        book.mergeState = "done" if result.ok else "failed"
        pending = book.pending
    if pending:
        _applySettle(book, *pending)
    elif not result.ok:
        _applySettle(book, "fail", result.reason or "ffmpeg error during chapter merge")
    else:
        _run.journal.book(book.id, "merged")
        _maybeSubmit(book)


def _onMergeError(book, job, error):
    log.error("Error merging chapters: %s", error)
    _onMergeResult(book, job, JobResult(False, "ffmpeg error during chapter merge"))


def _onMergeCancel(book, job):
    with book.lock:
        book.mergeState = "cancelled"


def _maybeSubmit(book):
    """Queue the book's convert/copy job once both halves are ready: its metadata is settled and, for a
    combined book, its merge is done. Either can finish first."""
    with book.lock:
        if book.submitted or not book.metadataReady or book.pending or book.finished:
            return
        if book.merge and book.mergeState != "done":
            return
        book.submitted = True

    source = book.merge.finalPath if book.merge else str(book.source)
    folder = Path(book.final).parent
    if settings.convert:
        passthrough = book.codec in ('aac', 'alac')
        payload = Conversion(source, book.type, book.md, book.duration, book.codec, book.label)
        job = Job(convertWorker, payload, book.id, "converting", lambda j, r: _onJobResult(book, r),
                  lambda j, e: _onJobError(book, e), io=passthrough, folder=folder)
    else:
        job = Job(placeWorker, PlaceJob(source, book.final, book.md, book.label), book.id,
                  "moving" if settings.move else "copying", lambda j, r: _onJobResult(book, r),
                  lambda j, e: _onJobError(book, e), io=True, folder=folder)
    _run.scheduler.submit(job)


def _onJobResult(book, result):
    if not result.ok:
        _applySettle(book, "fail", result.reason or "Processing failed")
        return

    book.finished = True
    md = book.md
    if settings.fetch and settings.create:
        try:
            createSidecar(md)
        except Exception as e:
            log.error(f"Could not write the sidecar for {book.label}", exc_info=True)
            Reporter.bookNote(f"The info file could not be written: {e}", book.label, bookId=book.id)
    if book.merge:
        cleanupMerge(book.merge, removeChapters=settings.move)  #the output exists now; the chapters have done their job
    _run.journal.book(book.id, "done", final=result.path)
    Reporter.bookFinished(Reporter.STATUS_OK, book.label, bookId=book.id, placement=_placement(result.path, md))


def _onJobError(book, error):
    log.error(f"Error processing {book.label}: {error}")
    _applySettle(book, "fail", "Processing raised an error")


def _jobRecord(book, source):
    return {"kind": "convert" if settings.convert else "place", "source": str(source), "type": book.type,
            "final": str(book.final), "md": dict(vars(book.md)), "duration": book.duration,
            "codec": book.codec, "sourceName": book.sourceName}


def _processBook(book, index, total):
    """Everything that needs the user, for one book, then hand the rest to the scheduler."""
    Reporter.bookStarted(index, total, book.label, bookId=book.id)
    Safety.checkAbort()
    journal = _run.journal

    if book.planError:
        _settle(book, "fail", book.planError)
        return

    if book.merge:
        track = book.firstTrack
        md = Metadata()   #the chapters' tags describe chapters, not the book
        type = Path(book.merge.finalPath).suffix.lower()
        duration = -1
        search = book.merge.search
    else:
        file = book.source
        type = file.suffix.lower()
        try:
            track = mutagen.File(file, easy=True)
        except mutagen.mp3.HeaderNotFoundError:
            _settle(book, "fail", "Corrupt or unreadable audio file")
            return

        if track == None:
            _settle(book, "fail", "Unable to process file")
            return

        #what the file's own tags say; a fetch below overrides whatever it finds
        md = readTags(track)
        duration = float(getattr(track.info, 'length', -1) or -1)
        search = None

        #say so up front when this file type rules out something the user asked for, instead of trying
        #it and reporting an error. Only the requests that will really be affected are mentioned.
        if settings.fetch:
            if not canReadTags(track):
                Reporter.bookNote(f"{type} files have no readable tags; searching by file name instead", file.name)
            #a converted book is tagged after it becomes an M4B, so only an unconverted file is affected
            if settings.clean and not settings.convert and not canWriteTags(track):
                Reporter.bookNote(f"Tags can't be written to {type} files; leaving them untagged", file.name)

    if settings.fetch:
        #existing OPF is ignored in single level batch
        fetched = fetchMetadata(book.source, track, searchText=search, skip=lambda item, reason: _settle(book, "skip", reason))

        if fetched is None:
            # Book was skipped or failed during metadata fetch
            return
        md = mergeMetadata(md, fetched)

    #--require: a book missing a required field is skipped rather than filed under a name that omits it.
    #Checked before the destination is claimed, so nothing is created or reserved for a skipped book.
    missing = Naming.missingRequired(Naming.parseRequired(settings.require), md)
    if missing:
        _settle(book, "skip", "Not found: " + ", ".join(missing) + " (required)")
        return

    #The --rename template (or the default layout) decides where the book lands, with or without
    #fetched metadata. The final name is settled here, in the parent, so books that map to the same
    #name get distinct paths even while their conversions are still queued.
    newPath = _destination(book.source, md, ".m4b" if settings.convert else type, book.sourceName)
    md.bookPath = str(newPath.parent)
    md.fileStem = newPath.stem

    book.md = md
    book.type = type
    book.duration = duration
    book.final = str(newPath)
    book.codec = getAudioCodec(book.source) if (settings.convert and type in ('.mp4', '.m4a', '.m4b') and not book.merge) else None

    #the user's work is now safe: a crash from here on can be resumed without asking for it again
    source = book.merge.finalPath if book.merge else book.source
    journal.book(book.id, "fetched", job=_jobRecord(book, source))

    book.metadataReady = True
    _maybeSubmit(book)


def _fail(book, error):
    log.error("Unexpected error processing %s: %s", book.label, error, exc_info=True)
    try:
        _settle(book, "fail", f"Unexpected error: {error}")
    except Exception:
        log.exception("Could not mark %s as failed", book.label)


def _stopRun(scheduler):
    """Wind a run down after a stop request or Ctrl+C. Nothing new starts and queued work is dropped; what is
    already running is allowed to finish so no book is left half done. A second Ctrl+C aborts it."""
    count = scheduler.runningCount()
    if count:
        Reporter.notice(f"Stopping: waiting for {count} running job{'s' if count != 1 else ''} to finish so no book "
                        "is left half done. Press Ctrl+C again to abort them now.")
    scheduler.stop()
    try:
        scheduler.join()
    except KeyboardInterrupt:
        Reporter.notice("Aborting running jobs. Originals are untouched; partial files are being removed.")
        scheduler.abort()
        scheduler.join(timeout=15)


def _runBooks(books, phase, combine=False, resumed=False):
    """Run books through the pipeline. Returns (stopped, resumable): whether the run was cut short, and how
    many books with fetched metadata were left unfinished."""
    global _run
    run = Run()
    _run = run
    Safety.runId = run.runId
    Safety.clearAbort()
    run.books = {b.id: b for b in books}
    run.journal = Journal.Journal(run.runId, settings)

    workers = _workerCount()
    run.scheduler = Scheduler(settings, run.runId, workers, ioSlots=2,
                              threads=max(1, (os.cpu_count() or 1) // workers))
    stopped = False
    try:
        run.scheduler.start()

        if combine:
            tempRoot = Path(settings.input) / "Ultimate temp"
            run.workDir = tempRoot / f"run-{run.runId}"
            run.workDir.mkdir(parents=True)
            run.journal.record("workdir", path=str(run.workDir))

        for book in books:
            run.journal.book(book.id, "planned", label=book.label, sourceName=book.sourceName)

        if combine:
            #Plan every merge up front and start them all, so they run while the user is fetching. Planning only
            #reads tags and writes lists in the temp folder; the chapter files are never modified.
            number = 0
            for book in books:
                if book.source.is_dir():
                    number += 1
                    try:
                        book.merge, book.firstTrack = prepareMerge(book.source, run.workDir, number)
                    except MergePlanError as e:
                        book.planError = str(e)
                        continue
                    run.journal.book(book.id, "planned", merge=dict(vars(book.merge), folderPath=str(book.merge.folderPath)))
                    book.mergeState = "queued"
                    book.mergeJob = Job(mergeWorker, book.merge, book.id, "merging",
                                        lambda j, r, b=book: _onMergeResult(b, j, r),
                                        lambda j, e, b=book: _onMergeError(b, j, e),
                                        lambda j, b=book: _onMergeCancel(b, j),
                                        io=not book.merge.transcode, folder=run.workDir)
                    run.scheduler.submit(book.mergeJob)

        Reporter.phaseStarted(phase, len(books))
        for index, book in enumerate(books, 1):
            try:
                if resumed:
                    _resumeBook(book)
                else:
                    _processBook(book, index, len(books))
            except Exception as e:
                _fail(book, e)

        if settings.fetch and not resumed:
            Reporter.fetchStageFinished()
        run.scheduler.join()
    except (KeyboardInterrupt, Safety.RunAborted):
        stopped = True
        _stopRun(run.scheduler)
    finally:
        try:
            run.scheduler.close()
        except Exception:
            log.debug("Scheduler close failed", exc_info=True)
        run.scheduler.sweepPartials()

        unfinished = [b for b in books if b.metadataReady and not b.finished]
        for book in books:
            if book.merge and not book.finished:
                cleanupMerge(book.merge, removeChapters=False)  #re-created on resume; the chapters are untouched
        run.journal.close(keep=bool(unfinished))
        if run.workDir:
            try:
                run.workDir.rmdir()
                run.workDir.parent.rmdir()
            except OSError:
                log.debug("Temp folder %s not removed (not empty)", run.workDir)
        _run = None

    return stopped, len(unfinished)


def _resumeBook(book):
    """A book recovered from a journal already has its metadata and destination; it only needs queueing."""
    Reporter.bookStarted(0, -1, book.label, bookId=book.id)
    if book.planError:
        _settle(book, "fail", book.planError)
        return
    _run.journal.book(book.id, "fetched",
                      job=_jobRecord(book, book.merge.finalPath if book.merge else book.source))
    book.metadataReady = True
    _maybeSubmit(book)


def requestStop():
    """Ask the running pipeline to stop at the next safe point (the GUI's Stop). Running jobs finish; nothing
    new starts; books not yet started are left untouched."""
    Safety.requestAbort()


def abortNow():
    """Hard stop for when the program is about to exit: kill the workers and remove their partial files.
    Originals are never touched, and the journal is left so a later start can resume."""
    Safety.requestAbort()
    run = _run
    if run and run.scheduler:
        run.scheduler.abort()


def _finishRun(result, phase_done):
    stopped, resumable = result
    if not stopped:
        Reporter.phaseFinished(phase_done)
    return stopped, resumable


# ---------- the processing modes ----------

def recursivelyCombineBatch():
    infolder = Path(settings.input)

    if settings.dryRun:
        dryRunCombine(infolder)
        return None

    tempRoot = infolder / "Ultimate temp"
    folders = _filterExcluded(findChapterFolders(infolder, 10**9, tempRoot))[:settings.batch]

    books = []
    for folder in folders:
        files = chapterFiles(folder)
        if len(files) == 1:
            #a folder holding one file needs no merging; the folder name still means {filename}
            books.append(Book(files[0], folder.name, sourceName=folder.name))
        else:
            books.append(Book(folder, folder.name))

    return _finishRun(_runBooks(books, "Combining chapter folders into books", combine=True), "Batch completed. Enjoy your audiobooks!")


def recursivelyPreserveBatch():
    Reporter.phaseStarted("Recurse preserve is not implemented yet")
    return None


def _plainBatch(files, phase):
    if settings.dryRun:
        _reportDryRunPlan(_planBooks(files))
        return None

    books = [Book(f, f.name) for f in files]
    return _finishRun(_runBooks(books, phase), "Batch completed. Enjoy your audiobooks!")


def singleLevelBatch(infolder=None):
    if infolder == None:
        infolder = Path(settings.input)
    files = _filterExcluded(getAudioFiles(infolder))[:settings.batch]
    return _plainBatch(files, "Processing books")


def recursivelyFetchBatch():    #Since the only difference is passing true to getAudioFiles, I could probably fold this into another batch
    infolder = Path(settings.input)
    files = _filterExcluded(getAudioFiles(infolder, recurse=True))[:settings.batch]
    return _plainBatch(files, "Processing complete books in all subfolders")
