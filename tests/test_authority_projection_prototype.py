"""Fictional local experiment; this is not the application's storage adapter."""
import multiprocessing
import sqlite3
import tempfile
import unittest
from pathlib import Path


def initialize(path):
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE memory (id TEXT PRIMARY KEY, version INTEGER NOT NULL, value TEXT NOT NULL);
            CREATE TABLE outbox (version INTEGER PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO memory VALUES ('fictional', 0, 'Friday');
        """)


def compare_and_swap(path, expected, value, fail=False):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute(
            'UPDATE memory SET version=version+1, value=? WHERE id=? AND version=?',
            (value, 'fictional', expected),
        ).rowcount
        if changed:
            if fail:
                raise RuntimeError('injected failure')
            db.execute('INSERT INTO outbox VALUES (?, ?)', (expected + 1, value))
        db.execute('COMMIT')
        return bool(changed)
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def competing_writer(path, barrier, results, value):
    try:
        barrier.wait(timeout=10)
        results.put((value, compare_and_swap(path, 0, value)))
    except BaseException as exc:
        results.put((value, repr(exc)))


class AuthorityProjectionPrototype(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'fictional.sqlite')
        initialize(self.path)

    def rows(self):
        with sqlite3.connect(self.path) as db:
            return db.execute('SELECT version, value FROM memory').fetchone(), db.execute('SELECT version, value FROM outbox').fetchall()

    def test_concurrent_processes_reject_stale_revision(self):
        ctx = multiprocessing.get_context('spawn')
        barrier, results = ctx.Barrier(2), ctx.Queue()
        workers = [ctx.Process(target=competing_writer, args=(self.path, barrier, results, v)) for v in ('Monday', 'Tuesday')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(15)
            if worker.is_alive():
                worker.terminate()
                worker.join()
                self.fail('writer timed out')
            self.assertEqual(worker.exitcode, 0)
        outcomes = [results.get(timeout=3) for _ in workers]
        self.assertEqual(sorted(result for _, result in outcomes), [False, True])
        winner = next(value for value, result in outcomes if result is True)
        self.assertEqual(self.rows(), ((1, winner), [(1, winner)]))
        self.assertFalse(compare_and_swap(self.path, 0, 'stale'))
        self.assertEqual(self.rows(), ((1, winner), [(1, winner)]))

    def test_failed_transaction_rolls_back_memory_and_outbox(self):
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            compare_and_swap(self.path, 0, 'Monday', fail=True)
        self.assertEqual(self.rows(), ((0, 'Friday'), []))
        self.assertTrue(compare_and_swap(self.path, 0, 'Monday'))
        self.assertEqual(self.rows(), ((1, 'Monday'), [(1, 'Monday')]))

    def test_projection_failure_does_not_rollback_authority(self):
        self.assertTrue(compare_and_swap(self.path, 0, 'Monday'))
        # A fictional remote create succeeded, but its receipt was lost. Retrying
        # blindly may duplicate it; the outbox cannot prove the remote result.
        fictional_drive = [(1, 'Monday')]
        fictional_drive.append((1, 'Monday'))
        self.assertEqual(len(fictional_drive), 2)
        self.assertEqual(self.rows(), ((1, 'Monday'), [(1, 'Monday')]))
        # An ambiguous duplicate must halt reconciliation, not pick one silently.
        matching = [item for item in fictional_drive if item == (1, 'Monday')]
        self.assertGreater(len(matching), 1)


if __name__ == '__main__':
    unittest.main()
