import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase

from operating_data.audit import ReviewRequired, changes, controls


class ColdControls(TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.path = Path(area.name)/"workbench.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE jobs(day TEXT PRIMARY KEY,payload BLOB)")
        self.db.executemany("INSERT INTO jobs VALUES(?,?)", [('2020-01-01',b'secret'), ('2020-01-02',b'B')])
        self.db.commit()

    def test_detect_swapped_blobs_equal_count(self):
        before = controls(self.path)
        self.assertNotIn('secret', str(before))
        self.assertEqual([], list(changes(before, controls(self.path))))
        self.db.execute("UPDATE jobs SET payload=CASE WHEN day='2020-01-01' THEN ? ELSE ? END",(b'B',b'secret'))
        self.db.commit()
        self.assertEqual(3,len(list(changes(before, controls(self.path)))))

    def test_no_missing_db_creation_or_ignored_wal(self):
        missing = self.path.with_name("other.sqlite")
        with self.assertRaises(ReviewRequired):
            controls(missing)
        self.assertFalse(missing.exists())
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("INSERT INTO jobs VALUES('2020-01-03',NULL)")
        self.db.commit()
        with self.assertRaises(ReviewRequired):
            controls(self.path)
