"""Scope of one inventory preview. Opening task history is always non-creating."""
from contextlib import closing
from threading import Event

import sqlite3
from deletion_barrier import SourceDeleted
import work_repository as wr


def stamp(db, h):
    from jst_order_store import active, allocation_round
    from jst_auto_order_store import allocation_status
    return (active(db, h), (allocation_round(db, h) or (None,))[0], *(allocation_status(db,h) or ()))


class PreviewScope:
    """Allow replacement only for the allocation selected in the results table."""
    def __init__(self, versions=(), replacements=None):
        self.versions = {(oid, wh): v for oid, wh, v in versions}
        self.replacements = dict(replacements or {})
        self.retired = Event()

    def check(self, db, head):
        from daily_order_rounds import current
        from order_keys import validate_demand_basis
        from warehouse_execution import validate_visibility
        if self.retired.is_set():
            raise wr.Conflict('此分配预览已结束，请从订单跟踪核对当前仓单。')
        ref = head['oid'], head['warehouse']
        validate_visibility(db, head)
        validate_demand_basis(db, head)
        if self.versions:
            from lifecycle_store import latest_version
            op = latest_version(db, head, 'operations', effective=True)
            if not op or self.versions.get(ref) != op[0]:
                raise wr.Conflict(head['number'] + ' 运营签发已更新，请核对新版。')
        identity = stamp(db, head)
        if ref in self.replacements:
            if self.replacements[ref] != identity:
                raise wr.Conflict(head['number'] + ' 原分配已变化，请重新选择要更正的仓单。')
        else:
            # A revised upstream document clears the allocation digest, but
            # deliberately retains the old gid as a stock hold until handover.
            allocation = current(db, head, 'allocation')
            if (allocation and allocation['digest']) or (identity[0] and not allocation):
                raise wr.Conflict(head['number'] + ' 本轮已有分配，请从库存分配查看原结果。需要重做时明确选择重新分配。')
        return identity

    def available(self, path, heads):
        pending, skipped = [], []
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            for h in heads:
                try:
                    self.check(db, h)
                    pending.append(h)
                except (wr.Conflict, SourceDeleted) as exc:
                    skipped.append(dict(head=h, reason=str(exc)))
        return pending, skipped

    def checked(self, path, plan, skipped=()):
        """Another window can commit while the warehouse export is in flight."""
        import jst_orders
        from daily_order_rounds import allocation_basis
        with closing(wr.read_connection(path, timeout=.25)) as db:
            db.execute('BEGIN')
            for p in plan['payload']['plans']:
                self.check(db, p['head'])
                jst_orders.validate_replacement(db, p)
                if allocation_basis(db, p['head']) != p.get('warehouse_allocation_basis'):
                    raise wr.Conflict('运营签发或回传已更新，请核对当前仓单。')
        if skipped:
            plan['payload']['skipped'].extend(skipped)
            plan['digest'] = jst_orders.digest(plan['payload'])
        return plan


def shared_preview(center, heads, versions=(), replacements=None):
    """Resolve a fresh preview by the exact signed scope, independent of table sort.

    A list selection may have a demand stamp that the original handoff did not.
    Validate both against the live basis. Never widen an edited selection, reuse
    explicit corrections, or replace the order inside an existing preview.
    """
    from order_keys import execution_reference
    requested = {execution_reference(h)[:5]: h for h in heads}
    if len(requested) != len(heads):
        return None
    for key, view in tuple(center.views.items()):
        if (not isinstance(key, tuple) or len(key) != 5 or key[:3] != ('allocation', None, False)
                or len(key[3]) != len(requested) or {r[:5] for r in key[3]} != requested.keys()):
            continue
        scope = getattr(view, 'preview_scope', None)
        if (not scope or scope.retired.is_set() or view.batch_id or view.receipt
                or not view.replace_allocations or view.visit.message):
            continue
        if versions and {(oid, wh): v for oid, wh, v in versions} != scope.versions:
            continue
        if scope.versions and any(center.allocation_pending.get(ref) != key for ref in scope.versions):
            continue
        if scope.replacements != (replacements or {}):
            continue
        # A previously stamped selection must never follow a different demand.
        for old in key[3]:
            new = execution_reference(requested[old[:5]])
            if len(old) == len(new) and old != new:
                break
        else:
            with closing(wr.read_connection(view.path, timeout=.25)) as db:
                db.execute('BEGIN')
                for h in (*view.heads, *heads):
                    scope.check(db, h)
            return view
    return None


class AllocationVisit:
    """The route keeps only IDs after close, never a factory or the editor's rows."""
    def __init__(self, center, key, heads):
        self.center, self.key = center, key
        self.numbers = tuple(h['number'] for h in heads)
        self.gids = ()
        self.message = ''

    def __call__(self):
        view = self.center.views.get(self.key)
        if (not self.message and view is not None and getattr(view, 'return_task', None) is self):
            if view.preview_scope and view.plan and not view.batch_id and not view.stock_busy():
                try:
                    view.preview_scope.checked(view.path, view.plan)
                except (OSError, sqlite3.Error) as exc:
                    self.center.notice('本次未能核对分配', str(exc))
                    return
                except ValueError as exc:
                    view.preview_scope.retired.set()
                    view.generate_btn.setEnabled(False)
                    self.end(str(exc))
                    view.reject()
                    self.center.notice('原分配预览已失效', str(exc))
                    return
            view.show()
            view.raise_()
            return view
        host = self.center.host
        if self.gids:
            from jst_ui import detail
            return detail(host, host, (), frozen_gids=self.gids)
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(host, '分配记录 · 只读',
            (self.message or '原预览已关闭。') + '\n未刷新库存，未新增分配。可在订单跟踪按原单号查看。\n' +
            '\n'.join(self.numbers))

    def saved_result(self):
        # A separate route identity keeps unresolved save/export reviews intact.
        return self()

    def end(self, message, receipt=None):
        if self.message and not receipt:
            return
        self.message = message
        if receipt:
            self.gids = tuple(receipt.get('generated', ()))
        for item in self.center.items:
            if item.route is self and item.state == 'REVIEW':
                item.state = 'COMPLETE' if receipt else 'CANCELLED'
                item.message = message
        self.center.changed.emit()
        self.center.decisions_changed.emit()


def saved_details(path, gids, progress=lambda _: None, cancel=None):
    """Read the original allocation and its own platform references in one local snapshot."""
    from collections import defaultdict
    from jst_order_store import read_generation
    from jst_auto_order_store import exists, HISTORY, STAGES, display_stage
    from jst_order_confirmation import exception_title
    from runtime_support import checkpoint
    import json

    plans = []
    references = defaultdict(list)
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        for gid in gids:
            checkpoint(cancel)
            plans.append(read_generation(db, gid)[0])
        for table in ('jst_auto_orders', HISTORY):
            if not exists(db, table):
                continue
            for start in range(0, len(gids), 400):
                checkpoint(cancel)
                batch = gids[start:start+400]
                placeholders = ','.join('?' for _ in batch)
                rows = db.execute(f"""SELECT gid,oid,warehouse,online,internal,stage,
                          json_extract(proof,'$.original_exception'),json_extract(proof,'$.import_receipt')
                      FROM {table} WHERE gid IN ({placeholders}) ORDER BY created DESC""", batch)
                for gid,oid,wh,online,internal,stage,observed,receipt in rows:
                    stage = display_stage(stage, json.loads(receipt) if receipt else None)
                    identity = '已关联内部号 '+internal if internal else '未关联内部号'
                    status = STAGES.get(stage,'原单待核')
                    if observed:
                        info = json.loads(observed)
                        status = exception_title(info)+' · 原单待核'
                        if not internal:
                            identity = '页面内部号 '+info['internal']+'（未关联）'
                    source = '历史记录' if table==HISTORY else '本地记录'
                    references[gid,oid,wh].append(f'{source} · {status} · 线上号 {online} · {identity}')
    summaries = []
    for plan in plans:
        head = plan['head']
        entries = references[plan['gid'],head['oid'],head['warehouse']]
        summaries.append('\n'.join(entries) or '本次分配未查到本地平台记录，不能据此认定平台未建单。')
    return plans,summaries
