"""One stable, filtered order-tracking projection per history reader."""
import sqlite3
import time
from pathlib import Path

import daily_batch
from performance_counters import Counters
from runtime_support import checkpoint
import work_repository as wr


class _SnapshotChanged(wr.Conflict):
    """The tracking reader saw different committed versions in one projection."""


class Query:
    def __init__(self, path, cache):
        self.path, self.cache = Path(path), cache
        self.sources = (self.path, self.path.parent/'aoxiang/component-state/state.sqlite',
                        self.path.parent/'aoxiang/workflows.sqlite3')
        self.connections = {}
        self.result = None
        self.projection = None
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
        # A large signature can finish while the next allocation job updates
        # the same database. Discard the mixed projection and only re-read.
        # Keep the exact page, revisions and checks. Never replay a business action.
        delays = (0, .06, .18, .40)
        changed = False
        settled = 0
        for attempt, delay in enumerate(delays):
            checkpoint(cancel)
            if (changed and attempt == len(delays)-1 and request.get('_fulfillment')
                    and not request.get('_fulfillment_selection')):
                # A payment COMMIT can be followed by dozens of preview writes.
                # Save the last full read for a quiet interval. This runs in the
                # existing cancellable reader, never a timer on the business page.
                progress({'tracking_settling': True, 'done': 0, 'total': 0})
                settled = self._wait_for_quiet(cancel)
            elif delay:
                time.sleep(delay)
                checkpoint(cancel)
            try:
                result = self._read_once(request, cancel, progress)
            except (_SnapshotChanged, sqlite3.OperationalError) as exc:
                if (isinstance(exc, sqlite3.OperationalError) and
                        (getattr(exc, 'sqlite_errorcode', 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                    raise
                self.result = self.projection = None
                changed = isinstance(exc, _SnapshotChanged)
                if attempt == len(delays)-1:
                    raise
            else:
                break
        read = self.counters.process().get('read_bytes')
        result['tracking_metrics'].update(
            snapshot_retries=attempt, quiet_probes=settled, seconds=round(time.perf_counter()-started, 6),
            logical_read_bytes=None if before is None or read is None else read-before,
            page=result['page']+1, visible=len(result['records']), total=result['count'])
        return result

    def _wait_for_quiet(self, cancel):
        # Two unchanged samples only choose *when* to read. _read_once still
        # checks all three source versions on either side of the projection.
        # Sixty preview commits can outlast the normal six-second window.
        # Only evidence of ongoing local commits extends it. Reduce the probe
        # rate then; keep cancellation responsive and the full-read cap at four.
        started = time.monotonic()
        previous = self._version()
        same = 0
        moving = False
        for probe in range(1, 91):
            for _ in range(1 if probe <= 30 else 2):
                checkpoint(cancel)
                time.sleep(.2)
                checkpoint(cancel)
            current = self._version()
            if previous is not None and current is not None and current != previous:
                moving = True
            same = same+1 if current is not None and current == previous else 0
            previous = current
            elapsed = time.monotonic()-started
            if same >= 2 or elapsed >= 30:
                break
            if (probe >= 30 or elapsed >= 6) and (not moving or current is None):
                break
        checkpoint(cancel)
        return probe

    def _read_once(self, request, cancel, progress):
        metrics = {'snapshot_decodes': 0, 'header_orders': 0, 'reused': False}
        select_all = request.get('_fulfillment_selection', False)
        key = {k: v for k, v in request.items()
               if k not in ('page', '_reuse_tracking_query', '_fulfillment_selection', '_fulfillment_chosen')}
        version = self._version()
        checkpoint(cancel)
        if (request.get('_reuse_tracking_query') and version is not None and
                self.result is not None and self.result[:2] == (key, version)):
            result = {**self.result[2], 'page': 0} if select_all else daily_batch.page(self.path, request, self.result[2])
            if version == self._version():
                metrics['reused'] = True
            else:
                version = self._version()
        if not metrics['reused']:
            self.result = None
            projection = None
            if request.get('_fulfillment'):
                scope = tuple(key.get(k) for k in ('from', 'to', 'order_kind', 'platform_tracking'))
                if version is not None and self.projection is not None and self.projection[:2] == (scope, version):
                    projection = self.projection[2]
                    metrics['projection_reused'] = True
                else:
                    self.projection = None
                    projection = daily_batch.project(self.path, self.cache, {**key, 'search': ''}, cancel, progress, metrics=metrics)
            matched = daily_batch.read(self.path, self.cache, key, cancel, progress,
                                       defer_page=True, metrics=metrics, projection=projection)
            result = {**matched, 'page': 0} if select_all else daily_batch.page(self.path, request, matched)
            checkpoint(cancel)
            after = self._version()
            if version is not None and after is not None:
                if version != after:
                    raise _SnapshotChanged('仓单作业状态持续变化，原办理范围已保留，请稍后点「查询」。')
                self.result = (key, version, matched)
                if projection is not None:
                    self.projection = (scope, version, projection)
        checkpoint(cancel)
        chosen = request.get('_fulfillment_chosen')
        if chosen:
            from order_keys import warehouse_revision
            keys = {warehouse_revision(h) for h in chosen}
            # Match against the full projection, including selections beyond
            # the currently rendered page. Never select an additional order.
            source = self.result[2] if metrics['reused'] else matched
            result = {**result, 'selected_rows': [
                h for h in source['records'] if warehouse_revision(h) in keys]}
        if chosen and not metrics['reused']:
            from contextlib import closing
            from order_keys import validate_demand_basis
            from warehouse_execution import validate_visibility
            invalid = []
            with closing(wr.read_connection(self.path)) as db:
                for head in chosen:
                    checkpoint(cancel)
                    try:
                        validate_visibility(db, head)
                        validate_demand_basis(db, head)
                    except ValueError:
                        invalid.append(warehouse_revision(head))
            result = {**result, 'invalid_selection': invalid}
        return {**result, 'tracking_metrics': metrics}
