"""Durable trigger registration shared by the desktop scheduler and its setup UI."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import uuid

from stockout_common import encoded
from stockout_schedule_queue import Queue


class Triggers:
    def __init__(self, workbench):
        self.workbench = Path(workbench)
        self.queue = Queue(self.workbench.parent)
        self.initialized = False

    @staticmethod
    def plans(db):
        return [json.loads(row[0]) for row in
                db.execute("SELECT payload FROM replenishment_plans ORDER BY rowid")]

    def initialize(self, *, create=False):
        if not self.initialized and self.queue.path.is_file():
            with self.queue.connect() as db:
                self.initialized = bool(db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='replenishment_plans'").fetchone())
        if self.initialized:
            return True
        previous = []
        if self.workbench.is_file():
            with closing(sqlite3.connect(self.workbench.as_uri() + '?mode=ro',
                                         uri=True, timeout=.05)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_arrangements'").fetchone():
                    previous = db.execute('SELECT id,payload FROM scheduled_arrangements ORDER BY rowid').fetchall()
        if not (previous or create):
            return False
        with self.queue.connect(True) as db:
            # Check again inside the transaction. Two windows may both have read the legacy version.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='replenishment_plans'").fetchone():
                db.execute('CREATE TABLE replenishment_plans(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
                db.execute('''CREATE TABLE replenishment_triggers (plan TEXT NOT NULL, planned_at TEXT NOT NULL, run TEXT UNIQUE NOT NULL,schedule TEXT NOT NULL, registered_at TEXT NOT NULL, handed_off INTEGER NOT NULL DEFAULT 0,PRIMARY KEY (plan,planned_at))''')
                db.executemany('INSERT INTO replenishment_plans VALUES(?,?)', previous)
        self.initialized = True
        return True

    def schedules(self):
        if not self.initialize():
            return []
        with self.queue.connect() as db:
            return self.plans(db)

    @staticmethod
    def register_plan(db, value, now, next_at, *, limit=64):
        count = 0
        pending = value.get('next_at')
        while value['enabled'] and pending and datetime.fromisoformat(pending) <= now:
            if count >= limit:
                break
            db.execute('INSERT OR IGNORE INTO replenishment_triggers '
                       '(plan,planned_at,run,schedule,registered_at) VALUES(?,?,?,?,?)',
                       (value['id'], pending, uuid.uuid4().hex, encoded(value), now.isoformat()))
            pending = next_at(value, datetime.fromisoformat(pending))
            count += 1
        if count:
            value = {**value, 'enabled': bool(pending), 'next_at': pending}
            db.execute('UPDATE replenishment_plans SET payload=? WHERE id=?',
                       (encoded(value), value['id']))
        return count

    def register(self, now, next_at):
        if not any(p['enabled'] and p.get('next_at') and datetime.fromisoformat(p['next_at']) <= now
                   for p in self.schedules()):
            return 0
        with self.queue.connect(True) as db:
            return sum(self.register_plan(db, value, now, next_at) for value in self.plans(db))

    def edit(self, value, expected, now, next_at):
        from work_repository import Conflict
        self.initialize(create=True)
        with self.queue.connect(True) as db:
            if expected:
                row = db.execute('SELECT payload FROM replenishment_plans WHERE id=?',
                                 (expected['id'],)).fetchone()
                current = json.loads(row[0]) if row else None
                if current is None or current['revision'] != expected['revision']:
                    raise Conflict('安排已变化，请刷新后编辑')
                # Freeze all already due occurrences under the old plan before the edit.
                while self.register_plan(db, current, now, next_at):
                    current = json.loads(db.execute('SELECT payload FROM replenishment_plans WHERE id=?',
                                                    (expected['id'],)).fetchone()[0])
            if value is None:
                db.execute('DELETE FROM replenishment_plans WHERE id=?', (expected['id'],))
            else:
                db.execute('INSERT INTO replenishment_plans VALUES(?,?) '
                           'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                           (value['id'], encoded(value)))

    def pending(self, limit=32):
        if not self.initialize():
            return []
        with self.queue.connect() as db:
            return [(plan, when, rid, json.loads(value), at) for plan, when, rid, value, at in db.execute(
                'SELECT plan,planned_at,run,schedule,registered_at FROM replenishment_triggers '
                'WHERE handed_off=0 ORDER BY planned_at,rowid LIMIT ?', (limit,))]

    def handed_off(self, rid, actual_rid):
        with self.queue.connect(True) as db:
            db.execute('UPDATE replenishment_triggers SET handed_off=1,run=? WHERE run=?',
                       (actual_rid, rid))
