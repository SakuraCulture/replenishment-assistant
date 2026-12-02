"""Readiness and priority shared by restock, stockout and report executors."""
from datetime import timedelta
from sqlite3 import OperationalError

from aoxiang_client import ComponentError
from business_daily import PendingInputs
from scheduled_wait import Wait
from timed_task_plan import Plans


def ranked(restock, stockout, reports):
    rows = [('restock', row, row['schedule'].get('_dispatch', {}), row.get('planned_at',row['created']))
            for row in restock]
    rows.extend(('stockout', row, row.get('dispatch', {}), row['slot']) for row in stockout)
    rows.extend(('report', row, row['plan'].get('_dispatch', {}), row['scheduled_at']) for row in reports)
    def rank(item):
        kind,row,scope,at = item
        return (row['state'] in ('REVIEW','PARTIAL') or row.get('dispatch_retry',False), at,
                scope.get('order',0), scope.get('plan',''), row['id'])
    return sorted(rows, key=rank)


class Dispatch:
    def __init__(self, repository):
        self.restock = repository
        self.clock = repository.clock
        self.plans = Plans(repository.path, self.clock)
        self.queue = self.plans.queue

    def recover_and_handoff(self, reports, *, recover=False):
        if recover:
            self.restock.recover(after_process_exit=True)
            self.queue.recover()
            reports.recover()
        from sqlite_write import is_busy
        try:
            self.restock.handoff_due()
        except OperationalError as exc:
            if not is_busy(exc):raise
        self.plans.handoff(self.restock, reports)

    def ready(self, reports, report_backend, platforms, *, normal_only=False):
        now = self.clock()
        candidates = ranked(self.restock.workbench_candidates(),self.queue.workbench_candidates(now),
                            reports.workbench_candidates())
        for kind, run, scope, _ in candidates:
            automatic = run['state'] in ('PARTIAL','REVIEW')
            retry = automatic or run.get('dispatch_retry',False)
            if normal_only and retry:
                return None
            try:
                if kind == 'restock':
                    prepared = self.prepare_restock(run, platforms)
                elif kind == 'stockout':
                    prepared = self.prepare_stockout(run, platforms)
                else:
                    prepared = report_backend.ready(run)
            except (ValueError, OSError, OperationalError, PendingInputs, Wait, ComponentError) as exc:
                repository = {'restock':self.restock,'stockout':self.queue,'report':reports}[kind]
                repository.wait_workbench(run,'等待前置条件 · '+str(exc), (now+timedelta(seconds=15)).isoformat())
                continue
            return kind,run,prepared,automatic,retry
        return None

    def prepare_restock(self, run, platforms):
        from scheduled_execution import freeze, require_arranged_stores
        from scheduled_replenishment import has_verified_bindings
        schedule = run['schedule']
        prepared = self.restock.value(run['id'],'basis')
        if prepared is None:
            if not has_verified_bindings(schedule):
                raise ValueError('请先核验日常补货安排的门店和仓账号')
            day = run['day']
            if not run.get('started_at') and run['trigger']=='timer':
                day=self.clock().date().isoformat()
            prepared = freeze(self.plans.root,schedule,day)
            if schedule.get('stores'):
                require_arranged_stores(prepared,schedule)
        if not self.restock.value(run['id'],'sales') and not run['external'].get('ax'):
            platforms.check_saved(prepared, lambda _:None)
        return prepared

    def prepare_stockout(self, run, platforms):
        from stockout_hub_service import Journal, preview
        args = run['request']
        if Journal(self.plans.root).path(run['id']).is_file():
            return args
        if args.get('input_error'):
            raise ValueError(args['input_error'])
        plan = args.get('plan')
        if plan is None:
            plan = preview(self.plans.root,args['mode'],args.get('warehouses'),
                           basis_version=args.get('basis_version'))
        if plan['stores']:
            # Store-file acquisition can proceed while a warehouse observation is pending.
            platforms.check_saved({'plan':{'stores':plan['stores']},'warehouses':[]},lambda _:None)
        else:
            platforms.check_warehouse_bindings(plan['required'])
        return {**args,'plan':plan}
