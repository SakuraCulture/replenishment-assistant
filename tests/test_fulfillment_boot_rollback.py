"""Startup may let SQLite roll back an interrupted commit, never force an upgrade."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import startup_order_upgrade as startup
import work_repository
from test_relocation_integrity import seed_hot_journal


class StartupReadRecovery(unittest.TestCase):
    def test_real_interrupted_transaction_and_repeated_open(self):
        with tempfile.TemporaryDirectory() as td:
            path = seed_hot_journal(Path(td) / 'workbench.sqlite3')
            def committed(reader):
                self.assertEqual(reader.execute("SELECT count(*) FROM payload WHERE value LIKE 'committed-%'").fetchone(), (96,))
                self.assertEqual(reader.execute('PRAGMA quick_check').fetchall(), [('ok',)])
                self.assertEqual(reader.execute("SELECT name FROM sqlite_master").fetchall(), [('payload',)])
                return False
            with closing(work_repository.read_connection(path)) as db:
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    db.execute('SELECT 1 FROM sqlite_master')
                self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY_ROLLBACK)
            with patch.object(startup.normal_orders, 'needs_order_header_backup', side_effect=committed) as check:
                startup.prepare_existing_orders(path)
                startup.prepare_existing_orders(path)
                self.assertEqual(check.call_count, 3)

    def test_does_not_create_a_missing_file_or_retry_plain_permission_failure(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'workbench.sqlite3'
            startup.prepare_existing_orders(path)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE untouched(x)')
            error = sqlite3.OperationalError('read only')
            error.sqlite_errorcode = sqlite3.SQLITE_READONLY
            with patch('workbench_writer.recover_interrupted_read') as recover, patch.object(
                    startup.normal_orders, 'needs_order_header_backup', side_effect=error):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    startup.prepare_existing_orders(path)
                self.assertIs(raised.exception, error)
                recover.assert_not_called()

    def test_reprobe_required_even_if_quick_recovery_races(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'workbench.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE untouched(x)')
            error = sqlite3.OperationalError('recovery needed')
            error.sqlite_errorcode = sqlite3.SQLITE_READONLY_RECOVERY
            with patch.object(startup.normal_orders, 'needs_order_header_backup', side_effect=error) as check:
                with self.assertRaises(sqlite3.OperationalError):
                    startup.prepare_existing_orders(path)
                self.assertEqual(check.call_count, 2)
