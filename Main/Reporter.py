"""Structured run events, and the console renderer for them.

The core pipeline reports what it is doing through this module instead of printing. Each front end
installs its own reporter: Main installs ConsoleReporter, GUI installs GuiReporter. logging is still
used throughout for diagnostics (log.debug) and for genuine errors, but it is no longer how the
program talks to the user - so neither front end has to parse the other's output to find out what
happened.

Events are plain NamedTuples of simple values, which keeps them picklable: conversion workers run in
ProcessPoolExecutor children and report back through QueueReporter over a multiprocessing queue.
"""
import logging
import sys
import threading
import time
from typing import NamedTuple, Optional

log = logging.getLogger(__name__)


#per-book pipeline steps, in roughly the order processFile runs them
STEP_MERGE = "merge"
STEP_FETCH = "fetch"
STEP_SIDECAR = "sidecar"
STEP_CONVERT = "convert"
STEP_TAG = "tag"
STEP_MOVE = "move"
STEP_COPY = "copy"

#how a book ended
STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

#what each step is called when narrated to the user, and the glyph graphical renderers use
STEP_LABELS = {
    STEP_MERGE:   ("Combining chapters", "🧩"),
    STEP_FETCH:   ("Looking up metadata", "🔍"),
    STEP_SIDECAR: ("Creating info file", "📄"),
    STEP_CONVERT: ("Converting to M4B", "🔄"),
    STEP_TAG:     ("Writing tags", "🏷️"),
    STEP_MOVE:    ("Moving to library", "🚚"),
    STEP_COPY:    ("Copying to library", "📋"),
}


def stepLabel(step):
    return STEP_LABELS.get(step, (step.capitalize(), "•"))[0]


def stepGlyph(step):
    return STEP_LABELS.get(step, (step.capitalize(), "•"))[1]


# ---------- events ----------

class RunStarted(NamedTuple):
    mode: str                 #human name of the processing mode
    totalBooks: int           #-1 when not known up front
    settingsSummary: dict     #resolved settings, so GUI mode has a record of what ran


class PhaseStarted(NamedTuple):
    name: str
    total: int                #-1 when not known up front


class PhaseFinished(NamedTuple):
    name: str


#bookId identifies which book an event belongs to, where label is only what the user reads. The two
#cannot be the same thing: BookStarted labels by file name while cleanMetadata and createOpf label by
#title, and file names repeat across subfolders in recurseFetch. Front ends that keep per-book state
#(the GUI's rows) key on bookId; the console renderer ignores it.
class BookStarted(NamedTuple):
    index: int                #1-based position in the batch
    total: int
    label: str
    bookId: str


class BookStep(NamedTuple):
    step: str                 #one of the STEP_* constants
    label: str                #the book this belongs to
    detail: Optional[str]
    bookId: str


class StepProgress(NamedTuple):
    step: str
    label: str
    done: float               #same unit as total, usually seconds of audio
    total: float              #-1 when the total is unknown
    bookId: str


class Placement(NamedTuple):
    #Where a finished book ended up, as far as the --rename template is concerned
    path: str                 #relative to the output folder, e.g. "Andy Weir/Project Hail Mary.m4b"
    missing: tuple            #template placeholders with no value for this book, left out of the name


class PlannedBook(NamedTuple):
    #One line of a dry-run plan
    label: str
    detail: Optional[str] = None  #e.g. "(2 chapters) → Lib/Book.mp3"
    missing: tuple = ()           #template placeholders this book has no value for, so would be left out of its name


class BookFinished(NamedTuple):
    status: str               #one of the STATUS_* constants
    label: str
    reason: Optional[str]
    bookId: str
    placement: Optional[Placement] = None


class BookNote(NamedTuple):
    #Something worth knowing about this book that is not a problem, e.g. a file type that cannot
    #carry tags. Distinct from a skip/fail: the book carries on.
    text: str
    label: str
    bookId: str


class FetchFailed(NamedTuple):
    #why the link the user supplied was rejected, so the front end can re-prompt with the reason
    reason: str
    label: str
    bookId: str


class Notice(NamedTuple):
    text: str


class RecoveryOffer(NamedTuple):
    #An interrupted run found at startup, described for the user to decide on
    runId: str
    started: float             #epoch seconds
    input: str
    output: str
    mode: str                  #"move" or "copy"
    done: int                  #books already finished
    unfinished: int            #books that can be finished without fetching again
    differences: list          #"setting: then -> now" lines where this run's settings differ from the new run's
    valid: bool = True         #False when the journal can only be discarded or left (damaged, or another version)
    problem: str = ""


class DryRunPlan(NamedTuple):
    #What a run would do, described rather than performed. Every front end renders this same
    #structure, so the terminal plan and the GUI plan can never drift apart.
    output: str
    verb: str          #"move" or "copy"
    modeNote: str      #what happens to the originals
    layout: str        #the effective naming template, e.g. "{author}/{title}/{title}"
    layoutExample: str #that template resolved against a sample book
    steps: list        #per-book pipeline phrases, in order
    books: list        #PlannedBook, one per book
    combine: bool      #chapter folders being assembled rather than files processed
    emptyNote: str     #why there is nothing to do, when books is empty
    required: str = "" #placeholders a book must have a value for (--require), e.g. "author, title"


class DryRunPlanned(NamedTuple):
    plan: DryRunPlan


class BackgroundStatus(NamedTuple):
    #how much work the worker pool has in hand, whenever that changes. The front end uses it to tell the user
    #the run is still working (and so is not safe to close) while they are busy answering fetch prompts.
    running: int
    queued: int


class PromptStarted(NamedTuple):
    #the run is now waiting on the user (a fetch prompt); a console quiets itself until it ends
    label: str
    bookId: str


class PromptFinished(NamedTuple):
    pass


class FetchStageFinished(NamedTuple):
    #every book that needed the user has been dealt with; whatever is still running is unattended
    pass


class RunFinished(NamedTuple):
    skips: list                #relative path strings
    fails: list                #relative path strings
    dryRun: bool
    outputDir: str = ""       #where the finished books are
    stopped: bool = False     #the run was cut short, so some books were never processed
    resumable: int = 0        #books with fetched metadata left unfinished, which a later start can complete


# ---------- reporter registry ----------

class Reporter:
    """Base reporter. Handles every event by ignoring it, so subclasses only override what they show."""

    def handle(self, event):
        pass

    def confirmSettings(self, values):
        #Interactive, not an event: return False to abort the run before anything is touched.
        return True

    def chooseRecovery(self, offers, quick=False):
        #Interactive, not an event. The safe default is to touch nothing.
        return {o.runId: "leave" for o in offers}


_reporter = None

#The book whose events are currently being emitted, so call sites deep in the pipeline don't have to
#thread an id through every signature. One per process is unambiguous: the parent's book loop is
#serial, and each pool child converts exactly one book.
_currentBookId = None


def setReporter(reporter):
    global _reporter
    _reporter = reporter


def setCurrentBook(bookId):
    """Attribute subsequent step/progress/finish events to this book.

    Called by bookStarted, and by each conversion worker once it knows which book it has."""
    global _currentBookId
    _currentBookId = str(bookId) if bookId else None


def getReporter():
    return _reporter


def _emit(event):
    if _reporter is None:
        return
    try:
        _reporter.handle(event)
    except Exception:
        #a broken renderer must never take the run down with it
        log.debug("Reporter failed to handle %s", type(event).__name__, exc_info=True)


def replay(event):
    """Feed an already-built event to the installed reporter.

    Used to relay events that were produced in another process (see QueueReporter)."""
    _emit(event)


def confirmSettings(values):
    if _reporter is None:
        return True
    return _reporter.confirmSettings(values)


#terse emit helpers, so call sites stay as short as the log.info they replace
def runStarted(mode, totalBooks=-1, settingsSummary=None):
    _emit(RunStarted(mode, totalBooks, settingsSummary or {}))


def phaseStarted(name, total=-1):
    setCurrentBook(None)  #a new phase means no book is current, so stray events aren't misattributed
    _emit(PhaseStarted(name, total))


def phaseFinished(name):
    setCurrentBook(None)
    _emit(PhaseFinished(name))


def bookStarted(index, total, label, bookId=None):
    #also makes this the current book, so the steps that follow attribute themselves to it
    setCurrentBook(bookId or label)
    _emit(BookStarted(index, total, label, _currentBookId))


def bookStep(step, label, detail=None, bookId=None):
    _emit(BookStep(step, label, detail, str(bookId) if bookId else _currentBookId))


def stepProgress(step, label, done, total=-1, bookId=None):
    _emit(StepProgress(step, label, done, total, str(bookId) if bookId else _currentBookId))


def bookFinished(status, label, reason=None, bookId=None, placement=None):
    _emit(BookFinished(status, label, reason, str(bookId) if bookId else _currentBookId, placement))


def bookNote(text, label="", bookId=None):
    _emit(BookNote(text, label, str(bookId) if bookId else _currentBookId))


def fetchFailed(reason, label="", bookId=None):
    _emit(FetchFailed(reason, label, str(bookId) if bookId else _currentBookId))


def dryRunPlanned(plan):
    _emit(DryRunPlanned(plan))


def runFinished(skips, fails, dryRun=False, outputDir="", stopped=False, resumable=0):
    _emit(RunFinished(list(skips), list(fails), dryRun, str(outputDir), stopped, resumable))


def backgroundStatus(running, queued):
    _emit(BackgroundStatus(running, queued))


def promptStarted(label="", bookId=""):
    _emit(PromptStarted(label, str(bookId)))


def promptFinished():
    _emit(PromptFinished())


def fetchStageFinished():
    _emit(FetchStageFinished())


def chooseRecovery(offers, quick=False):
    """Ask the front end what to do about each interrupted run found at startup. offers is a list of
    RecoveryOffer; returns {runId: "resume" | "discard" | "leave"}. With no front end, nothing is touched.
    quick means the run was started to be unattended, so a terminal must not stop and ask."""
    if _reporter is None:
        return {o.runId: "leave" for o in offers}
    return _reporter.chooseRecovery(offers, quick)


def notice(text):
    """A message for the user that is not tied to a book (recovery results, leftovers found)."""
    _emit(Notice(text))


class QueueReporter(Reporter):
    """Forwards events to another process over a multiprocessing queue.

    Conversion workers start from a fresh interpreter under the forkserver start method, so they
    inherit neither the installed reporter nor any logging configuration. Each worker installs one of
    these; the Scheduler's pump thread drains the queue in the parent and replays the events into the real
    reporter."""

    def __init__(self, queue):
        self.queue = queue

    def handle(self, event):
        try:
            self.queue.put(event)
        except Exception:
            pass  #the parent may have gone away; losing a progress tick is not worth failing a conversion


# ---------- console rendering ----------

def dryRunPlanText(plan):
    #Text form of the plan for the terminal: the shared pipeline printed once, then a numbered
    #per-book list.
    lines = ["[DRY RUN] Planned run — nothing will be written",
             f"  Output:    {plan.output}",
             f"  Layout:    {plan.layout}",
             f"             e.g. {plan.layoutExample}",
             *([f"  Required:  {plan.required} (books missing any are skipped)"] if plan.required else []),
             f"  Mode:      {plan.verb} ({plan.modeNote})",
             f"  Each book: {' → '.join(plan.steps)}",
             ""]
    if not plan.books:
        lines.append(f"  Nothing to do — {plan.emptyNote}")
        return lines

    noun = "book" if len(plan.books) == 1 else "books"
    lines.append(f"  {len(plan.books)} {noun} to {'assemble' if plan.combine else 'process'}:")
    width = len(str(len(plan.books)))
    for number, book in enumerate(plan.books, 1):
        lines.append(f"    {number:>{width}}. {book.label}" + (f"  {book.detail}" if book.detail else ""))
        if book.missing:
            lines.append(" " * (width + 7) + "Not found, would be left out of the name: " + ", ".join("{" + m + "}" for m in book.missing))
    return lines


class ConsoleReporter(Reporter):
    """Renders events as terminal output. Owns every piece of CLI formatting in the program."""

    def __init__(self):
        self._progressActive = False
        self._lastPercent = {}
        self._currentBook = None
        #Events arrive from the run thread and the scheduler's pump thread, so rendering is serialized.
        self._lock = threading.RLock()
        #While the user is at a fetch prompt, what the background work reports is held back so it cannot
        #scribble over the prompt; one status line says it is still going, and the rest is shown afterwards.
        self._prompting = False
        self._held = []
        self._background = (0, 0)
        self._statusShown = None

    def handle(self, event):
        with self._lock:
            kind = type(event)
            if kind is PromptStarted:
                self._clearProgress()
                self._prompting = True
                self._statusShown = None
                self._showBackground()
                return
            if kind is PromptFinished:
                self._prompting = False
                held, self._held = self._held, []
                for item in held:
                    self._dispatch(item)
                return
            if kind is BackgroundStatus:
                self._background = (event.running, event.queued)
                if self._prompting:
                    self._showBackground()
                return
            if self._prompting and kind in (StepProgress, BookStep, BookFinished, BookNote):
                if kind is not StepProgress:  #a progress tick is stale by the time it could be shown
                    self._held.append(event)
                return
            self._dispatch(event)

    def _dispatch(self, event):
        handler = self._HANDLERS.get(type(event))
        if handler:
            handler(self, event)

    def _showBackground(self):
        running, queued = self._background
        if self._statusShown == (running, queued) or (running + queued) == 0:
            self._statusShown = (running, queued)
            return
        self._statusShown = (running, queued)
        waiting = f", {queued} waiting" if queued else ""
        log.info(f"  Background work: {running} running{waiting}. Don't close this program yet; Ctrl+C stops it safely.")

    # --- progress line ---

    def _interactive(self):
        try:
            return sys.stdout.isatty()
        except Exception:
            return False

    def _clearProgress(self):
        if self._progressActive:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
            self._progressActive = False

    def _qualify(self, label):
        #Steps belonging to the book we just announced need no label. Conversions run in parallel
        #after the per-book loop, so those do - without it the lines are unattributable.
        return "" if (not label or label == self._currentBook) else f" {label}"

    def _onStepProgress(self, event):
        if event.total <= 0:
            return
        percent = min(100, int(event.done / event.total * 100))

        if not self._interactive():
            #piped or redirected output: one line per 25% so logs stay readable
            key = (event.step, event.label)
            if percent // 25 > self._lastPercent.get(key, -1) // 25:
                self._lastPercent[key] = percent
                log.info(f"  {stepLabel(event.step)}{self._qualify(event.label)}: {percent}%")
            return

        filled = percent * 24 // 100
        bar = "█" * filled + "░" * (24 - filled)
        sys.stdout.write(f"\r\033[K  {stepLabel(event.step)}{self._qualify(event.label)} "
                         f"[{bar}] {percent:3d}%")
        sys.stdout.flush()
        self._progressActive = True

    # --- everything else ---

    def _onRunStarted(self, event):
        #The phase headlines that follow say the same thing more precisely, so this stays at debug
        #rather than opening every run with two near-identical lines. Richer front ends use the
        #mode and the settings summary as a run header.
        self._clearProgress()
        log.debug("Run started: %s %s", event.mode, event.settingsSummary)

    def _onPhaseStarted(self, event):
        self._clearProgress()
        self._currentBook = None  #a new phase means the per-book narration no longer applies
        log.info(event.name)

    def _onPhaseFinished(self, event):
        self._clearProgress()
        self._currentBook = None
        log.info(event.name)

    def _onBookStarted(self, event):
        self._clearProgress()
        self._currentBook = event.label
        if event.total > 0:
            log.info(f"[{event.index}/{event.total}] {event.label}")
        else:
            log.info(f"Processing {event.label}")

    def _onBookStep(self, event):
        self._clearProgress()
        detail = f" - {event.detail}" if event.detail else ""
        log.info(f"  {stepLabel(event.step)}{self._qualify(event.label)}{detail}")

    def _onBookFinished(self, event):
        self._clearProgress()
        reason = f" - {event.reason}" if event.reason else ""
        if event.status == STATUS_FAILED:
            log.error(f"  Failed: {event.label}{reason}")
        elif event.status == STATUS_SKIPPED:
            log.warning(f"  Skipped: {event.label}{reason}")
        elif event.placement:
            log.info(f"  → {event.placement.path}")
            if event.placement.missing:
                log.warning("  Not found, left out of the name: " + ", ".join("{" + m + "}" for m in event.placement.missing))

    def _onBookNote(self, event):
        self._clearProgress()
        log.info(f"  Note{self._qualify(event.label)}: {event.text}")

    def _onFetchFailed(self, event):
        self._clearProgress()
        log.error(event.reason)

    def _onFetchStageFinished(self, event):
        running, queued = self._background
        if running + queued:
            log.info(f"All metadata collected. {running + queued} job{'s' if running + queued != 1 else ''} still running: "
                     "you can walk away now. Don't close this program until it finishes.")
        else:
            log.info("All metadata collected.")

    def _onNotice(self, event):
        self._clearProgress()
        log.info(event.text)

    def _onDryRunPlanned(self, event):
        self._clearProgress()
        log.info("\n".join(dryRunPlanText(event.plan)))

    def _onRunFinished(self, event):
        self._clearProgress()
        if event.dryRun:
            log.info("Dry run finished. Nothing was written.")
            return

        if event.stopped:
            log.warning("The run was stopped before every book was processed. Books not yet started were left untouched.")
        if event.resumable:
            log.warning(f"{event.resumable} book{'s' if event.resumable != 1 else ''} with fetched metadata "
                        "did not finish. Start the program again to resume without fetching them a second time.")

        if not event.skips and not event.fails:
            log.info("No books were skipped or failed.")
            if event.outputDir:
                log.info(f"Books are in: {event.outputDir}")
            return

        log.info("=" * 60)
        log.info("SKIP/FAIL SUMMARY")
        log.info("=" * 60)

        if event.skips:
            log.info(f"\nSkipped books ({len(event.skips)}):")
            for item in event.skips:
                log.info(f"  - {item}")

        if event.fails:
            log.info(f"\nFailed books ({len(event.fails)}):")
            for item in event.fails:
                log.info(f"  - {item}")

        if event.outputDir:
            log.info(f"\nBooks are in: {event.outputDir}")
        log.info("=" * 60)

    _HANDLERS = {
        RunStarted:    _onRunStarted,
        PhaseStarted:  _onPhaseStarted,
        PhaseFinished: _onPhaseFinished,
        BookStarted:   _onBookStarted,
        BookStep:      _onBookStep,
        StepProgress:  _onStepProgress,
        BookFinished:  _onBookFinished,
        BookNote:      _onBookNote,
        FetchFailed:   _onFetchFailed,
        DryRunPlanned: _onDryRunPlanned,
        RunFinished:   _onRunFinished,
        FetchStageFinished: _onFetchStageFinished,
        Notice:        _onNotice,
    }

    # --- interactive ---

    def confirmSettings(self, values):
        for key, value in values.items():
            print(f"{key}: {value}")

        while True:
            userInput = input("Continue program execution? (y/n): ").lower()
            if userInput == 'y':
                return True
            elif userInput == 'n':
                print("Confirmed, exiting...")
                return False

    def chooseRecovery(self, offers, quick=False):
        """Ask, at the terminal, what to do about each interrupted run. Unattended (no terminal, or --quick)
        nothing is touched: the runs are only mentioned, and stay for a later start."""
        choices = {}
        interactive = False
        try:
            interactive = sys.stdin.isatty() and not quick
        except Exception:
            pass

        for offer in offers:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(offer.started)) if offer.started else "unknown time"
            print()
            print(f"An earlier run did not finish ({when}).")
            print(f"  Input:  {offer.input}")
            print(f"  Output: {offer.output}  ({offer.mode})")
            if offer.valid:
                print(f"  {offer.done} book{'s' if offer.done != 1 else ''} finished, "
                      f"{offer.unfinished} can be completed without fetching again.")
                for line in offer.differences:
                    print(f"  Its settings differ from this run's: {line}")
                if offer.differences:
                    print("  Resuming uses the earlier run's own settings for those books; this run's settings apply to everything else.")
            else:
                print(f"  This record can't be resumed ({offer.problem}).")

            if not interactive:
                print("  Leaving it alone for now (unattended run). Start the program without --quick, at a terminal, to resume or discard it.")
                choices[offer.runId] = "leave"
                continue

            options = "[r]esume, [d]iscard, [l]eave for later" if offer.valid else "[d]iscard, [l]eave for later"
            while True:
                answer = input(f"  {options}: ").strip().lower()[:1]
                if answer == "r" and offer.valid:
                    choices[offer.runId] = "resume"
                elif answer == "d":
                    choices[offer.runId] = "discard"
                elif answer == "l":
                    choices[offer.runId] = "leave"
                else:
                    continue
                break
        return choices
