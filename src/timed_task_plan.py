"""One recurring plan and durable handoff for the existing timed executors."""
import json
import uuid
from sqlite3 import OperationalError
from datetime import date, datetime, time
from pathlib import Path

from scheduled_replenishment import next_at, stamp
from stockout_common import WAREHOUSES, encoded
from stockout_schedule_queue import Queue
from work_repository import Conflict

KINDS = {'restock':'日常补货', 'stockout':'缺货率', 'report':'报表导出'}
WEEKDAYS = range(7)


def tasks_for(plan, day):
    after_start = False
    for position, task in enumerate(plan['tasks']):
        after_start = after_start or task['id'] == plan['start']
        if after_start and task['enabled'] and day.weekday() in task.get('weekdays', WEEKDAYS):
            if task['kind'] != 'restock' or str(day.weekday()) in task['presets']:
                yield position, task


def timing(plan):
    return {key:plan[key] for key in ('kind','time','date','weekdays') if key in plan}


def validated(value, now):
    plan = dict(value)
    plan['name'] = str(plan.get('name') or '').strip()
    if not plan['name'] or len(plan['name']) > 80:
        raise ValueError('计划名称须为 1 至 80 字')
    parsed = time.fromisoformat(plan.get('time', ''))
    if parsed.tzinfo or len(plan['time']) != 5 or plan.get('kind') not in ('once', 'weekly'):
        raise ValueError('请选择执行日期和北京时间 HH:mm')
    if plan['kind'] == 'once':
        date.fromisoformat(plan['date'])
    elif not plan['weekdays'] or set(plan['weekdays'])-set(WEEKDAYS):
        raise ValueError('请勾选执行星期')
    tasks = plan['tasks']
    ids = [task['id'] for task in tasks]
    if not ids or len(ids) != len(set(ids)) or plan['start'] not in ids:
        raise ValueError('请选择任务及有效的起始项')
    for task in tasks:
        kind = task['kind']
        if kind not in KINDS or type(task['enabled']) is not bool or type(task['retry']) is not bool:
            raise ValueError('任务设置无效')
        if not task['enabled']:
            continue
        if kind == 'restock' and not task['presets']:
            raise ValueError('请为日常补货至少选择一天的补货预案')
        if kind == 'stockout':
            if task['mode'] not in ('store', 'warehouse', 'both'):
                raise ValueError('缺货率运行范围无效')
            if task['mode'] != 'store' and (not task['warehouses'] or set(task['warehouses'])-set(WAREHOUSES)):
                raise ValueError('请勾选缺货率仓范围')
        if kind == 'report':
            from timed_exports import plan_value
            plan_value({**task['spec'], **timing(plan)})
    if plan['enabled']:
        check_days = ([date.fromisoformat(plan['date'])] if plan['kind'] == 'once' else
                      [date(2024, 1, 1+day) for day in plan['weekdays']])
        if not any(list(tasks_for(plan, day)) for day in check_days):
            raise ValueError('起始项及后续任务在本计划的日期内均未勾选或无作业范围')
    plan['next_at'] = next_at(plan, now) if plan['enabled'] else None
    if plan['enabled'] and not plan['next_at']:
        raise ValueError('计划时点已过，请选择下一次时点')
    return plan


def legacy_plan(kind, key, spec, task):
    rid = 'legacy-'+kind+'-'+key
    task = {**task, 'kind':kind, 'id':rid, 'enabled':True, 'retry':False, 'legacy_key':key}
    return {'id':rid, 'revision':1, 'name':spec['name'], **timing(spec), 'tasks':[task], 'start':rid,
            'enabled':bool(spec['enabled']), 'next_at':spec.get('next_at')}


class Plans:
    def __init__(self, workbench, clock=stamp):
        self.workbench = Path(workbench)
        self.root = self.workbench.parent
        self.clock = clock
        self.queue = Queue(self.root)

    def initialized(self):
        if not self.queue.path.is_file():
            return False
        with self.queue.connect() as db:
            return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_plans'").fetchone())

    def legacy(self):
        from schedule_dispatch import Triggers
        from timed_exports import DATABASE, Repository

        result = []
        for spec in Triggers(self.workbench).schedules():
            on = spec.get('weekdays', list(WEEKDAYS))
            task = {'name':spec['name'], 'template':spec,
                    'presets':{str(day):{'id':spec['plan_id']} for day in on}}
            result.append(legacy_plan('restock', spec['id'], spec, task))
        groups = {}
        for name, item in self.queue.plans().items():
            if item['enabled']:
                groups.setdefault(item['at'], []).append((name,item))
        for at, values in groups.items():
            mode = set()
            warehouses = set()
            for name, item in values:
                scope = item.get('mode') or ('warehouse' if 'warehouse-' in name else 'store')
                mode.update(('store','warehouse') if scope == 'both' else (scope,))
                if scope != 'store':
                    warehouses.update(item.get('warehouses', WAREHOUSES))
            earliest = min(item['next_at'] for _,item in values if item.get('next_at'))
            spec = {'name':'缺货率 '+at, 'enabled':True, 'time':at, 'kind':'weekly',
                    'weekdays':list(WEEKDAYS), 'next_at':earliest}
            task = {'name':'缺货率', 'mode':'both' if len(mode)==2 else next(iter(mode)),
                    'warehouses':sorted(warehouses)}
            result.append(legacy_plan('stockout', at, spec, task))
        for spec in Repository(self.root/DATABASE,self.clock).specs():
            result.append(legacy_plan('report', spec['id'], spec, {'name':spec['name'],'spec':spec}))
        return result

    def initialize(self, *, create=False):
        if self.initialized():
            return True
        previous = self.legacy()
        if not previous and not create:
            return False
        with self.queue.connect(True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='workbench_plans'").fetchone():
                return True
            db.execute('CREATE TABLE workbench_plans(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            db.execute("""CREATE TABLE workbench_outbox(id TEXT PRIMARY KEY, at TEXT NOT NULL,
                 payload TEXT NOT NULL, handed INTEGER NOT NULL DEFAULT 0)""")
            db.execute('CREATE INDEX workbench_pending ON workbench_outbox(at) WHERE handed=0')
            db.executemany('INSERT INTO workbench_plans VALUES(?,?)',
                           [(plan['id'],encoded(plan)) for plan in previous])
        return True

    def specs(self, db=None):
        if db is not None:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM workbench_plans ORDER BY rowid')]
        if not self.initialize():
            return []
        with self.queue.connect() as opened:
            return self.specs(opened)

    def save(self, value, expected=None):
        self.initialize(create=True)
        now = self.clock()
        plan = validated(value, now)
        plan['id'] = expected['id'] if expected else uuid.uuid4().hex
        plan['revision'] = expected['revision']+1 if expected else 1
        with self.queue.connect(True) as db:
            if expected:
                row = db.execute('SELECT payload FROM workbench_plans WHERE id=?',(expected['id'],)).fetchone()
                if not row or json.loads(row[0])['revision'] != expected['revision']:
                    raise Conflict('执行计划已变化，请刷新')
                self._register(db, json.loads(row[0]), now, limit=None)
            db.execute('INSERT INTO workbench_plans VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                       (plan['id'], encoded(plan)))
        return plan

    def _register(self, db, plan, now, *, limit=64):
        count = 0
        while plan['enabled'] and plan.get('next_at') and datetime.fromisoformat(plan['next_at']) <= now:
            if limit is not None and count >= limit:
                break
            at = plan['next_at']
            when = datetime.fromisoformat(at)
            for order, task in tasks_for(plan, when.date()):
                scope = {'order':order, 'plan':plan['id'], 'name':plan['name'], 'retry':task['retry']}
                key = task.get('legacy_key')
                if key is not None and plan['id'].startswith('legacy-'):
                    key = at if task['kind']=='stockout' else key+':'+at
                else:
                    key = plan['id']+':'+at+':'+task['id']
                rid = uuid.uuid5(uuid.NAMESPACE_OID, 'workbench:'+task['kind']+':'+key).hex
                row = {'id':rid, 'at':at, 'created':now.isoformat(), 'key':key,
                       'scope':scope, 'task':task, 'timing':timing(plan)}
                db.execute('INSERT OR IGNORE INTO workbench_outbox(id,at,payload) VALUES(?,?,?)',
                           (rid, at, encoded(row)))
            plan['next_at'] = next_at(plan, when)
            plan['enabled'] = bool(plan['next_at'])
            count+=1
        if count:
            db.execute('UPDATE workbench_plans SET payload=? WHERE id=?',(encoded(plan),plan['id']))

    def due(self):
        if not self.initialize():
            return
        now = self.clock()
        plans = self.specs()
        if any(p['enabled'] and p.get('next_at') and datetime.fromisoformat(p['next_at'])<=now for p in plans):
            with self.queue.connect(True) as db:
                for plan in self.specs(db):
                    self._register(db, plan, now)

    def pending_restock(self):
        """Return only already registered slots. Viewing the queue must never register a task."""
        if not self.initialized():
            return []
        with self.queue.connect() as db:
            return [(rid, at) for rid, at, raw in db.execute(
                'SELECT id,at,payload FROM workbench_outbox WHERE handed=0 ORDER BY at,rowid')
                if json.loads(raw)['task']['kind'] == 'restock']

    def handoff(self, restock, reports):
        if not self.initialized():
            return
        with self.queue.connect() as db:
            pending = [json.loads(value) for value, in db.execute(
                'SELECT payload FROM workbench_outbox WHERE handed=0 ORDER BY at,rowid LIMIT 64')]
        for row in pending:
            task, at = row['task'], row['at']
            when = datetime.fromisoformat(at)
            dispatch = row['scope']
            if task['kind']=='restock':
                preset = task['presets'][str(when.weekday())]
                scope = {'preset':preset} if 'stores' in preset else {}
                spec = {**task.get('template', {}), **row['timing'], 'name':task['name'], 'plan_id':preset['id'],
                        '_dispatch':{**dispatch, **scope}}
                if 'stores' in preset:
                    spec.update(stores=preset['stores'], reuse_verified_bindings=True)
                try:
                    restock.accept_workbench(spec,row['key'],when,row['id'],row['created'])
                except OperationalError as exc:
                    from sqlite_write import is_busy
                    if not is_busy(exc):raise
                    continue
            elif task['kind']=='report':
                spec = {**task['spec'], **row['timing'], '_dispatch':dispatch}
                try:
                    reports.accept_workbench(spec,row['key'],when,row['id'])
                except OperationalError as exc:
                    from sqlite_write import is_busy
                    if not is_busy(exc):raise
                    continue
            else:
                requested = {'mode':task['mode'], 'warehouses':task['warehouses'],
                             'trigger':'schedule:'+row['id'], 'basis_version':task.get('basis_version')}
                self.queue.accept_workbench(row['id'],row['key'],at,row['created'],requested,dispatch)
            with self.queue.connect(True) as db:
                db.execute('UPDATE workbench_outbox SET handed=1 WHERE id=?',(row['id'],))
