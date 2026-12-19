"""A delayed local ledger creation cannot require another inventory adoption."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from catalog_sync import Adoptions
from runtime_support import Cancelled
from sqlite_write import CommitBusy
from storage_chunks import backup_before_write
from work_repository import Repository


class CatalogLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = Repository(root / 'settings')
        self.adopt = Adoptions(root / 'settings', self.repo.path, root / 'node')
        backup_before_write(self.repo.path)

    @staticmethod
    def exists(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_sync_applies'").fetchone()

    def test_reader_delays_same_schema_commit_without_replaying_sql(self):
        import workbench_writer
        commands, events, telemetry = [], [], []
        original = workbench_writer.connect

        def traced(*a, **kw):
            db = original(*a, **kw)
            db.set_trace_callback(commands.append)
            return db

        with closing(sqlite3.connect(self.repo.path)) as reader:
            reader.execute('BEGIN')
            self.assertIsNone(self.exists(reader))

            def wait(message):
                events.append(str(message))
                self.assertIsNone(self.exists(reader))
                reader.rollback()

            with (patch('workbench_writer.connect', side_effect=traced),
                  patch('sqlite_timing.record', side_effect=telemetry.append)):
                self.adopt.ensure(wait)
            self.assertTrue(self.exists(reader))
            self.assertEqual(reader.execute("SELECT count(*) FROM catalog_sync_applies").fetchone(), (0,))
        self.assertEqual(sum('CREATE TABLE IF NOT EXISTS catalog_sync_applies' in q for q in commands), 1)
        self.assertGreaterEqual(sum(q == 'COMMIT' for q in commands), 2)
        self.assertEqual(len(events), 1)
        attempts = [r for r in telemetry if r.get('operation') == 'catalog_sync.ensure']
        self.assertEqual([v['outcome'] for v in attempts], ['commit'])
        self.assertEqual(attempts[0]['sqlite_busy']['COMMIT'], sqlite3.SQLITE_BUSY)
        self.assertLessEqual(attempts[0]['writer_queued_ns'], attempts[0]['locked_ns'])

    def test_timeout_rolls_back_schema_and_no_receipt_appears(self):
        with closing(sqlite3.connect(self.repo.path)) as reader:
            reader.execute('BEGIN')
            self.assertIsNone(self.exists(reader))
            with patch('sqlite_write.BUSY_WAIT', .15), self.assertRaises(CommitBusy):
                self.adopt.ensure()
            reader.rollback()
            self.assertIsNone(self.exists(reader))
            self.assertIsNone(self.adopt.get('missing'))
            self.adopt.ensure()
            self.assertEqual(reader.execute("SELECT count(*) FROM catalog_sync_applies").fetchone(), (0,))
            self.assertEqual(reader.execute("PRAGMA quick_check").fetchone(), ('ok',))

    def test_cancellation_before_initialization_writes_nothing(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Cancelled):
            self.adopt.ensure(cancel=stop)
        with closing(sqlite3.connect(self.repo.path)) as reader:
            self.assertIsNone(self.exists(reader))

    def test_existing_table_and_state_survive_another_ensure(self):
        self.adopt.ensure()
        with closing(sqlite3.connect(self.repo.path)) as db:
            db.execute("INSERT INTO catalog_sync_applies VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ('key','batch','item','山东仓','allocation_baseline','APPLYING',None,None,
                        'source','{}','today'))
            db.commit()
        original = self.adopt.get('key')
        self.adopt.ensure()
        self.assertEqual(self.adopt.get('key'), original)
