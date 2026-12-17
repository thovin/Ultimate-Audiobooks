"""The run's worker pool.

One pool lives for the whole run, so a book's conversion, copy or chapter merge can start the moment its
inputs are ready, while the user is still answering fetch prompts for later books. A pump thread owns
everything that happens after submission: it replays the workers' events into the reporter, collects
finished jobs and hands each to its callback, starts waiting jobs as slots free up, and rebuilds the pool
if a worker process dies.

Rules the rest of the program relies on:

* Workers never touch skip/fail bookkeeping. A job function returns a result (or raises) and the parent's
  callback decides what that means for the book.
* CPU-bound jobs (encodes) and I/O-bound jobs (copies, stream-copy merges) have separate slot counts, so a
  long copy never holds a core an encode could use, and encodes never starve the copies.
* A job that was running when the pool broke is retried on a fresh pool, up to MAX_ATTEMPTS times. Retrying
  is safe because every job writes a partial and renames it into place (see Safety), and removes its own
  stale partial when it starts.
* Callbacks run on the pump thread, so they must be quick and thread-safe. They may submit more jobs.
"""
import logging
import multiprocessing
import queue
import signal
import threading
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, CancelledError
from concurrent.futures.process import BrokenProcessPool

import psutil

import LogSetup
import Reporter
import Safety
import Util

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


def _initWorker(events, threads, run):
    #The parent decides when work stops; a terminal's Ctrl+C goes to the whole foreground process group and
    #must not kill a job halfway through. (An ignored signal stays ignored in the ffmpeg children too.)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    #workers start from a fresh interpreter (forkserver), so they inherit no reporter or logging setup
    Reporter.setReporter(Reporter.QueueReporter(events))
    LogSetup.setupWorkerLogging(events)
    Util.ffmpegThreads = threads
    Safety.runId = run


def _runJob(fn, payload, settings, bookId):
    #each pool process handles one job at a time, so naming the book once attributes every event it emits
    Reporter.setCurrentBook(bookId)
    return fn(payload, settings)


class Job:
    def __init__(self, fn, payload, bookId, kind, onResult, onError, onCancel=None, io=False, folder=None):
        self.fn = fn                #module-level function (job payload, settings) -> result; picklable by name
        self.payload = payload
        self.bookId = str(bookId)
        self.kind = kind            #what it is called in status lines: "converting", "merging", "copying"
        self.onResult = onResult    #(job, result)
        self.onError = onError      #(job, exception)
        self.onCancel = onCancel    #(job): never ran to completion because the run was stopped
        self.io = io
        self.folder = folder        #where it writes, so a hard stop can sweep its partial files
        self.attempts = 0
        self.generation = -1


class Scheduler:
    def __init__(self, settings, runId, cpuWorkers, ioSlots=2, threads=0):
        self.settings = settings
        self.runId = runId
        self.cpuWorkers = max(1, cpuWorkers)
        self.ioSlots = max(1, ioSlots)
        self.threads = threads

        self._cond = threading.Condition()
        self._waiting = deque()
        self._cpuRunning = 0
        self._ioRunning = 0
        self._outstanding = 0       #jobs submitted whose callback has not finished
        self._stopping = False
        self._exit = False
        self._generation = 0
        self._doneQueue = queue.Queue()
        self._folders = set()
        self._lastStatus = None
        self._manager = None
        self._executor = None
        self._thread = None
        self.events = None

    # ---------- lifecycle ----------

    def start(self):
        self._manager = multiprocessing.Manager()
        self.events = self._manager.Queue()
        self._executor = self._newExecutor()
        self._thread = threading.Thread(target=self._pump, name="scheduler", daemon=True)
        self._thread.start()

    def _newExecutor(self):
        try:
            context = multiprocessing.get_context("forkserver")
        except ValueError:
            context = multiprocessing.get_context()
        return ProcessPoolExecutor(max_workers=self.cpuWorkers + self.ioSlots, mp_context=context,
                                   initializer=_initWorker, initargs=(self.events, self.threads, self.runId))

    def close(self):
        """Stop the pump and release the pool. Call after join() or stop()."""
        with self._cond:
            self._exit = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout=30)
        try:
            self._executor.shutdown(wait=True, cancel_futures=True)
        except Exception:
            log.debug("Pool shutdown raised", exc_info=True)
        self._drainEvents(0)
        try:
            self._manager.shutdown()
        except Exception:
            pass

    # ---------- submitting ----------

    def submit(self, job):
        with self._cond:
            if self._stopping:
                cancelled = True
            else:
                cancelled = False
                self._outstanding += 1
                self._waiting.append(job)
                if job.folder:
                    self._folders.add(str(job.folder))
                self._cond.notify_all()
        if cancelled:
            self._safe(job.onCancel, job)

    def cancel(self, job):
        """Withdraw a job that has not started. Returns False if it is already running (or finished), in
        which case the caller must wait for its callback."""
        with self._cond:
            if job in self._waiting:
                self._waiting.remove(job)
                self._outstanding -= 1
                self._cond.notify_all()
                return True
        return False

    def join(self, timeout=None):
        """Wait until every submitted job, including ones submitted by callbacks, has finished. Raises
        RunAborted if a stop was requested meanwhile (unless this scheduler is already stopping)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._outstanding > 0:
                if not self._stopping:
                    Safety.checkAbort()
                if deadline is not None and time.monotonic() >= deadline:
                    return
                self._cond.wait(timeout=0.5)

    def activeCount(self):
        with self._cond:
            return self._outstanding

    def runningCount(self):
        """Jobs executing right now, not counting ones still waiting for a slot."""
        with self._cond:
            return self._cpuRunning + self._ioRunning

    def stop(self):
        """Graceful stop: nothing new starts, queued jobs are dropped, running jobs are left to finish."""
        with self._cond:
            self._stopping = True
            dropped = list(self._waiting)
            self._waiting.clear()
            self._outstanding -= len(dropped)
            self._cond.notify_all()
        for job in dropped:
            self._safe(job.onCancel, job)

    def abort(self):
        """Hard stop: as stop(), and kill the running jobs, then remove this run's partial files."""
        self.stop()
        #Only the workers and their ffmpeg/ffprobe children. The manager and the forkserver are left to
        #close() so they can clean up the shared resources they hold.
        victims = []
        try:
            workerPids = set(getattr(self._executor, "_processes", {}) or {})
            for child in psutil.Process().children(recursive=True):
                if child.pid in workerPids or child.name().lower().startswith(("ffmpeg", "ffprobe")):
                    victims.append(child)
        except psutil.Error:
            pass
        for victim in victims:
            try:
                victim.kill()
            except psutil.Error:
                pass
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self.sweepPartials()

    def sweepPartials(self):
        for folder in list(self._folders):
            Safety.sweepPartials(folder, self.runId)

    # ---------- the pump ----------

    def _drainEvents(self, timeout):
        #replay worker events into this process's reporter; the same queue carries workers' log records
        first = True
        while True:
            try:
                item = self.events.get(timeout=timeout) if first and timeout else self.events.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return  #manager queue torn down
            first = False
            if isinstance(item, logging.LogRecord):
                logging.getLogger(item.name).handle(item)
            else:
                Reporter.replay(item)

    def _pump(self):
        while True:
            self._drainEvents(0.1)

            while True:
                try:
                    job, future = self._doneQueue.get_nowait()
                except queue.Empty:
                    break
                self._complete(job, future)

            self._dispatch()
            self._publishStatus()

            with self._cond:
                if self._exit and self._outstanding <= 0:
                    return

    def _dispatch(self):
        with self._cond:
            if self._stopping or not self._waiting:
                return
            keep = deque()
            unstartable = []
            while self._waiting:
                job = self._waiting.popleft()
                free = (self._ioRunning < self.ioSlots) if job.io else (self._cpuRunning < self.cpuWorkers)
                if not free:
                    keep.append(job)
                elif not self._start(job):
                    unstartable.append(job)
            self._waiting = keep
        for job in unstartable:
            #the pool could not be used even after a rebuild: report each book rather than wait on it forever
            self._finish(job, lambda j=job: self._safe(j.onError, j, RuntimeError("The worker pool is unavailable")))

    def _start(self, job):
        #caller holds the condition
        for attempt in range(2):
            try:
                future = self._executor.submit(_runJob, job.fn, job.payload, self.settings, job.bookId)
                break
            except (BrokenProcessPool, RuntimeError):
                if attempt:
                    log.exception("The worker pool is unusable")
                    return False
                self._rebuild(self._generation)
        job.attempts += 1
        job.generation = self._generation
        if job.io:
            self._ioRunning += 1
        else:
            self._cpuRunning += 1
        future.add_done_callback(lambda f, j=job: self._doneQueue.put((j, f)))
        return True

    def _rebuild(self, generation):
        #caller holds the condition. Only the first job to notice a break rebuilds; the rest see a newer generation.
        if generation != self._generation:
            return
        log.warning("A worker process died; restarting the worker pool")
        old = self._executor
        self._generation += 1
        self._executor = self._newExecutor()
        try:
            old.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass

    def _complete(self, job, future):
        with self._cond:
            if job.io:
                self._ioRunning -= 1
            else:
                self._cpuRunning -= 1

        try:
            result = future.result()
        except BrokenProcessPool as e:
            self._handleBroken(job, e)
            return
        except CancelledError:
            self._finish(job, lambda: self._safe(job.onCancel, job))
            return
        except Exception as e:
            self._finish(job, lambda: self._safe(job.onError, job, e))
            return
        self._finish(job, lambda: self._safe(job.onResult, job, result))

    def _handleBroken(self, job, error):
        with self._cond:
            if not self._stopping:
                self._rebuild(job.generation)
            retry = job.attempts < MAX_ATTEMPTS and not self._stopping
            if retry:
                log.warning("Retrying %s job for %s (attempt %d of %d)", job.kind, job.bookId, job.attempts + 1, MAX_ATTEMPTS)
                self._waiting.appendleft(job)
                self._cond.notify_all()
                return
            stopping = self._stopping
        if stopping:
            self._finish(job, lambda: self._safe(job.onCancel, job))
        else:
            self._finish(job, lambda: self._safe(job.onError, job, error))

    def _finish(self, job, callback):
        try:
            callback()
        finally:
            with self._cond:
                self._outstanding -= 1
                self._cond.notify_all()

    def _safe(self, fn, *args):
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            log.exception("Error in a job callback")

    def _publishStatus(self):
        with self._cond:
            running = self._cpuRunning + self._ioRunning
            queued = len(self._waiting)
            status = (running, queued)
        if status != self._lastStatus:
            self._lastStatus = status
            Reporter.backgroundStatus(status[0], status[1])
