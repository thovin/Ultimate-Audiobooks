"""Tests for the pieces that keep a run from losing or damaging a book: atomic placement, output
verification, the run journal, and the scheduler's handling of failing and dying workers.

Run from the Main folder:   python -m unittest discover -s tests -t . -v
Needs ffmpeg/ffprobe on PATH, like the program itself.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import Journal
import Safety
from Scheduler import Scheduler, Job


def makeAudio(path, seconds=2, ext=None):
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}',
                    '-q:a', '5', str(path)], check=True)
    return Path(path)


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class PlaceFileTests(TempDirCase):
    def test_copy_leaves_source_and_no_partials(self):
        src = makeAudio(self.tmp / "a.mp3")
        final = self.tmp / "out" / "a.mp3"
        Safety.placeFile(src, final, move=False, run="t1")
        self.assertTrue(src.exists() and final.exists())
        self.assertEqual(list(final.parent.glob(".*")), [])

    def test_move_same_device_is_a_rename(self):
        src = makeAudio(self.tmp / "a.mp3")
        final = self.tmp / "out" / "a.mp3"
        Safety.placeFile(src, final, move=True, run="t1")
        self.assertFalse(src.exists())
        self.assertTrue(final.exists())

    def test_failed_tag_leaves_source_intact_and_no_output_or_partial(self):
        src = makeAudio(self.tmp / "a.mp3")
        before = src.read_bytes()
        final = self.tmp / "out" / "a.mp3"

        def boom(partial):
            raise OSError("tag write failed")

        with self.assertRaises(OSError):
            Safety.placeFile(src, final, move=True, run="t1", tag=boom)
        self.assertEqual(src.read_bytes(), before)       #the original was never touched
        self.assertFalse(final.exists())                 #nothing under the real name
        self.assertEqual(list(final.parent.glob(".*")), [])  #and nothing left behind

    def test_tag_is_applied_to_the_copy_not_the_original(self):
        src = makeAudio(self.tmp / "a.mp3")
        before = src.read_bytes()
        final = self.tmp / "out" / "a.mp3"
        seen = []
        Safety.placeFile(src, final, move=False, run="t1", tag=lambda p: seen.append(Path(p)))
        self.assertTrue(seen and seen[0] != src and Safety.isPartial(seen[0]))
        self.assertEqual(src.read_bytes(), before)

    def test_never_overwrites_an_existing_output(self):
        src = makeAudio(self.tmp / "a.mp3")
        final = self.tmp / "a2.mp3"
        final.write_bytes(b"precious")
        with self.assertRaises(FileExistsError):
            Safety.placeFile(src, final, move=True, run="t1")
        self.assertEqual(final.read_bytes(), b"precious")
        self.assertTrue(src.exists())

    def test_sweep_only_removes_this_runs_partials(self):
        mine = Safety.partialFor(self.tmp / "x.mp3", "run1")
        other = Safety.partialFor(self.tmp / "y.mp3", "run2")
        keep = self.tmp / "keep.mp3"
        for p in (mine, other, keep):
            p.write_bytes(b"x")
        Safety.sweepPartials(self.tmp, "run1")
        self.assertFalse(mine.exists())
        self.assertTrue(other.exists() and keep.exists())

    def test_partial_name_stays_inside_filename_limits(self):
        final = self.tmp / ("n" * 200 + ".m4b")
        self.assertLess(len(Safety.partialFor(final, "abcd1234").name.encode()), 255)


class VerifyTests(TempDirCase):
    def test_accepts_a_good_file_of_the_right_length(self):
        f = makeAudio(self.tmp / "a.mp3", seconds=5)
        self.assertTrue(Safety.verifyOutput(f, Safety.probeDuration(f)))

    def test_rejects_missing_empty_garbage_and_truncated(self):
        self.assertFalse(Safety.verifyOutput(self.tmp / "nope.mp3"))
        empty = self.tmp / "empty.mp3"
        empty.write_bytes(b"")
        self.assertFalse(Safety.verifyOutput(empty))
        junk = self.tmp / "junk.mp3"
        junk.write_bytes(os.urandom(4000))
        self.assertFalse(Safety.verifyOutput(junk))
        full = makeAudio(self.tmp / "full.mp3", seconds=30)
        short = makeAudio(self.tmp / "short.mp3", seconds=10)
        self.assertFalse(Safety.verifyOutput(short, Safety.probeDuration(full)))


class JournalTests(TempDirCase):
    def newJournal(self, run="r1"):
        return Journal.Journal(run, SimpleNamespace(input="/in", output="/out", move=True), root=self.tmp)

    def test_replay_merges_records_per_book(self):
        j = self.newJournal()
        j.book("/in/a.mp3", "planned", label="a.mp3")
        j.book("/in/a.mp3", "fetched", job={"final": "/out/a.m4b", "source": "/in/a.mp3"})
        j.book("/in/b.mp3", "planned")
        j.book("/in/c.mp3", "fetched", job={"final": "/out/c.m4b"})
        j.book("/in/c.mp3", "done")
        j.close(keep=True)
        info = Journal.load(self.tmp / "r1")
        self.assertTrue(info.valid)
        self.assertEqual([b["id"] for b in info.unfinished()], ["/in/a.mp3"])  #b was never fetched; c is done
        self.assertEqual(len(info.finished()), 1)

    def test_a_truncated_last_line_is_ignored(self):
        j = self.newJournal()
        j.book("/in/a.mp3", "fetched", job={"final": "/out/a.m4b"})
        j.close(keep=True)
        with open(self.tmp / "r1" / "journal.jsonl", "a") as f:
            f.write('{"t": "book", "id": "/in/b.mp3", "sta')  #power went out mid-write
        info = Journal.load(self.tmp / "r1")
        self.assertTrue(info.valid)
        self.assertEqual(len(info.unfinished()), 1)

    def test_scan_skips_live_owners_and_finds_dead_ones(self):
        live = self.newJournal("live")   #this process is alive
        dead = self.newJournal("dead")
        dead.close(keep=True)            #close removes the lock, as a dead owner's would be stale/absent
        found = {i.runId for i in Journal.scan(self.tmp)}
        self.assertEqual(found, {"dead"})
        live.close(keep=False)

    def test_a_recycled_pid_is_not_a_live_owner(self):
        j = self.newJournal("r2")
        j.close(keep=True)
        (self.tmp / "r2" / "lock").write_text(json.dumps({"pid": os.getpid(), "created": 12345.0}))
        self.assertEqual({i.runId for i in Journal.scan(self.tmp)}, {"r2"})

    def test_unknown_version_is_reported_not_resumable(self):
        d = self.tmp / "old"
        d.mkdir()
        (d / "journal.jsonl").write_text(json.dumps({"t": "header", "v": 999, "settings": {"input": "/in"}}) + "\n")
        info = Journal.load(d)
        self.assertFalse(info.valid)
        self.assertIn("version", info.reason)

    def test_complete_run_leaves_no_journal(self):
        j = self.newJournal()
        j.close(keep=False)
        self.assertFalse((self.tmp / "r1").exists())

    def test_discard_keeps_a_merged_file_that_is_the_only_copy(self):
        j = self.newJournal()
        merged = self.tmp / "work" / "book-001.mp3"
        merged.parent.mkdir()
        merged.write_bytes(b"merged")
        j.book("/in/Book", "planned", merge={"finalPath": str(merged), "files": [str(self.tmp / "gone1.mp3")],
                                              "concatPath": "", "chapPath": ""})
        j.close(keep=True)
        info = Journal.load(self.tmp / "r1")
        kept = Journal.discard(info)
        self.assertEqual(kept, [str(merged)])
        self.assertTrue(merged.exists())

    def test_discard_removes_partials_but_not_originals(self):
        src = makeAudio(self.tmp / "orig.mp3")
        outdir = self.tmp / "out"
        outdir.mkdir()
        final = outdir / "b.m4b"
        partial = Safety.partialFor(final, "r1")
        partial.write_bytes(b"half")
        j = self.newJournal()
        j.book(str(src), "fetched", job={"final": str(final), "source": str(src)})
        j.close(keep=True)
        Journal.discard(Journal.load(self.tmp / "r1"))
        self.assertFalse(partial.exists())
        self.assertTrue(src.exists())


# ---- scheduler: job functions must be module level so a worker can import them ----

def jobOk(payload, settings):
    return payload * 2


def jobRaises(payload, settings):
    raise ValueError("boom")


def jobKillsWorkerOnce(payload, settings):
    marker = Path(payload)
    if not marker.exists():
        marker.write_text("died once")
        os._exit(9)      #the worker dies abruptly, as an out-of-memory kill would
    return "survived"


def jobSleeps(payload, settings):
    time.sleep(payload)
    return "slept"


class SchedulerTests(TempDirCase):
    def run_jobs(self, jobs, cpu=2, **kw):
        sched = Scheduler(SimpleNamespace(), "test", cpu, ioSlots=1)
        sched.start()
        try:
            for job in jobs:
                sched.submit(job)
            sched.join(timeout=60)
        finally:
            sched.close()
        return sched

    def job(self, fn, payload, results, io=False):
        return Job(fn, payload, f"book-{payload}", "testing",
                   lambda j, r: results.append(("ok", r)), lambda j, e: results.append(("err", type(e).__name__)), io=io)

    def test_results_and_errors_reach_their_callbacks(self):
        results = []
        self.run_jobs([self.job(jobOk, 2, results), self.job(jobRaises, 3, results), self.job(jobOk, 5, results, io=True)])
        self.assertEqual(sorted(results, key=str), [("err", "ValueError"), ("ok", 10), ("ok", 4)])

    def test_a_worker_that_dies_is_retried_and_other_jobs_finish(self):
        results = []
        marker = self.tmp / "marker"
        self.run_jobs([self.job(jobKillsWorkerOnce, str(marker), results), self.job(jobOk, 7, results)])
        self.assertIn(("ok", "survived"), results)
        self.assertIn(("ok", 14), results)
        self.assertFalse(any(kind == "err" for kind, _ in results))

    def test_stop_drops_queued_jobs_and_lets_running_ones_finish(self):
        results, cancelled = [], []
        sched = Scheduler(SimpleNamespace(), "test", 1, ioSlots=1)
        sched.start()
        try:
            running = Job(jobSleeps, 2, "a", "testing", lambda j, r: results.append(r), lambda j, e: results.append("err"))
            queued = Job(jobSleeps, 2, "b", "testing", lambda j, r: results.append(r), lambda j, e: results.append("err"),
                         onCancel=lambda j: cancelled.append(j.bookId))
            sched.submit(running)
            deadline = time.time() + 20
            while sched.runningCount() == 0 and time.time() < deadline:
                time.sleep(0.05)
            sched.submit(queued)
            sched.stop()
            sched.join(timeout=30)
        finally:
            sched.close()
        self.assertEqual(results, ["slept"])      #the running job ran to completion
        self.assertEqual(cancelled, ["b"])        #the queued one never started

    def test_cancel_withdraws_a_job_that_has_not_started(self):
        sched = Scheduler(SimpleNamespace(), "test", 1, ioSlots=1)
        sched.start()
        try:
            results = []
            sched.submit(self.job(jobSleeps, 1, results))
            waiting = self.job(jobOk, 4, results)
            sched.submit(waiting)
            self.assertTrue(sched.cancel(waiting))
            sched.join(timeout=30)
        finally:
            sched.close()
        self.assertEqual(results, [("ok", "slept")])


if __name__ == "__main__":
    unittest.main()
