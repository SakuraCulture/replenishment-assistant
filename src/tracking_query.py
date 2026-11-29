"""One stable, filtered order-tracking projection per history reader."""
import sqlite3
import time
from pathlib import Path

import daily_batch
from performance_counters import Counters
from runtime_support import checkpoint
import work_repository as wr


class Query:
    def __init__(self, path, cache):
        self.path, self.cache = Path(path), cache
        self.sources = (self.path, self.path.parent/'aoxiang/component-state/state.sqlite',
                        self.path.parent/'aoxiang/workflows.sqlite3')
        self.connections = {}
        self.result = None
        self.counters = Counters()

    def close(self):
        for _, db in self.connections.values():
            db.close()
        self.connections.clear()

    def _version(self):
        versions = []
        for source in self.sources:
            try:
                stat = source.stat()
            except FileNotFoundError:
                if source in self.connections:
                    self.connections.pop(source)[1].close()
                versions.append(None)
                continue
            identity = stat.st_dev, stat.st_ino
            try:
                if source not in self.connections or self.connections[source][0] != identity:
                    if source in self.connections:
                        self.connections.pop(source)[1].close()
                    self.connections[source] = identity, wr.read_connection(source, timeout=.2)
                database = self.connections[source][1]
                versions.append((identity, database.execute('PRAGMA data_version').fetchone()[0]))
            except (sqlite3.Error, OSError):
                # A busy or unavailable auxiliary database never produces a
                # reusable snapshot; the existing projection handles its read.
                return None
        return tuple(versions)

    def read(self, request, cancel, progress):
        started = time.perf_counter()
        before = self.counters.process().get('read_bytes')
        metrics = {'snapshot_decodes': 0, 'header_orders': 0, 'reused': False}
        key = {k: v for k, v in request.items() if k not in ('page', '_reuse_tracking_query')}
        version = self._version()
        checkpoint(cancel)
        if (request.get('_reuse_tracking_query') and version is not None and
                self.result is not None and self.result[:2] == (key, version)):
            result = daily_batch.page(self.path, request, self.result[2])
            if version == self._version():
                metrics['reused'] = True
            else:
                version = self._version()
        if not metrics['reused']:
            self.result = None
            matched = daily_batch.read(self.path, self.cache, key, cancel, progress,
                                       defer_page=True, metrics=metrics)
            result = daily_batch.page(self.path, request, matched)
            checkpoint(cancel)
            after = self._version()
            if version is not None and after is not None:
                if version != after:
                    raise wr.Conflict('仓单作业状态在查询期间变化，请刷新')
                self.result = (key, version, matched)
        checkpoint(cancel)
        read = self.counters.process().get('read_bytes')
        metrics.update(seconds=round(time.perf_counter()-started, 6),
                       logical_read_bytes=None if before is None or read is None else read-before,
                       page=result['page']+1, visible=len(result['records']), total=result['count'])
        return {**result, 'tracking_metrics': metrics}
