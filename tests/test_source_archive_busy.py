import hashlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import source_archive
import sqlite_write


class SourceArchiveCommit(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'workbench.sqlite3'
        self.file = self.path.with_name('本日.xlsx')
        self.data = b'test archive' * 256
        self.file.write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.reader = sqlite3.connect(self.path)
        self.addCleanup(self.reader.close)
        self.reader.execute('CREATE TABLE existing(id PRIMARY KEY)')
        self.reader.execute('BEGIN')
        self.reader.execute('SELECT * FROM existing').fetchall()

    def test_blocked_commit_does_not_repeat_the_archive_write(self):
        seen = []

        def progress(message):
            if '等待提交' in message:
                self.assertIsNone(source_archive.read(self.reader, self.digest))
                seen.append(message)
                self.reader.rollback()

        with patch.object(source_archive.wr, 'now', wraps=source_archive.wr.now) as timestamp:
            self.assertEqual(source_archive.capture(self.path, self.file, self.digest, progress), self.digest)
            self.assertEqual(len(seen), 1)
            # Re-opening the worker with the same confirmed source must reuse the original.
            self.assertEqual(source_archive.capture(self.path, self.file, self.digest), self.digest)
            self.assertEqual(timestamp.call_count, 1)
        self.assertEqual(source_archive.read(self.reader, self.digest), (self.file.name, self.data))
        self.assertEqual(self.reader.execute('SELECT COUNT(*) FROM source_files').fetchone()[0], 1)

    def test_busy_timeout_does_not_publish_a_partial_archive(self):
        from scheduled_wait import code
        with patch.object(sqlite_write, 'BUSY_WAIT', 0):
            with self.assertRaises(sqlite_write.CommitBusy) as failure:
                source_archive.capture(self.path, self.file, self.digest)
        self.assertEqual(code(failure.exception), 'WAIT_WRITE_LOCK')
        self.reader.rollback()
        self.assertIsNone(source_archive.read(self.reader, self.digest))
        self.file.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '原文件在校验后变化'):
            source_archive.capture(self.path, self.file, self.digest)
        self.assertIsNone(source_archive.read(self.reader, self.digest))
