"""Read existing summaries and task records for the supply plan console."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import json
import sqlite3
import time

from stockout_common import TZ, today
from work_repository import read_connection


def local_time(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, TZ)
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
    return value.astimezone(TZ) if value.tzinfo else value.replace(tzinfo=TZ)


def clock():
    return datetime.now(TZ)


def signed_value(path, heads):
    from analytics_stage_totals import number
    from storage_chunks import load
    from warehouse_execution import active_snapshot_source

    amount = Decimal(0)
    missing = 0
    if not heads:
        return amount, missing
    with closing(read_connection(path, timeout=.5)) as db:
        db.execute('BEGIN')
        for head in heads:
            # A legacy parent amount cannot be assigned to one of its warehouses.
            if not head.get('snapshot_digest'):
                missing += 1
                continue
            _, digest, _, blob = active_snapshot_source(db, head)
            field = ('result', 'summary')
            value = number(load(blob, db, paths=[field], binding=digest).get(field, {}).get('amount'))
            if value is None:
                missing += 1
            else:
                amount += value
    return amount if missing < len(heads) else None, missing


def stockout_snapshot(folder):
    from stockout_common import StockoutDatabase

    repo = StockoutDatabase(folder)
    if not repo.path.is_file():
        return None
    from stockout_metrics import LINKS, aggregation, rate
    with repo.connect(timeout=.35) as db:
        db.execute('BEGIN')
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        days = db.execute("""SELECT d.day,p.created,p.run FROM current_days d JOIN publications p
                             ON p.id=d.publication WHERE d.day<=? ORDER BY d.day DESC LIMIT 2""",
                          (today(),)).fetchall()
        if not days:
            return None
        day, published, rid = days[0]
        # Uses the official assessment exclusion on already aggregated dimensions.
        # Old stored 'all' totals used another assessment rule.
        sums = aggregation({'view': 'all', 'exclude_stopped': True, 'exclude_disabled': True})
        scope = f'FROM {LINKS} JOIN aggregate_facts f ON f.snapshot=s.id WHERE d.day=? AND s.state=\'READY\''
        total = db.execute(f'SELECT {sums} {scope}', (day,)).fetchone()
        mandatory = db.execute(f'SELECT {sums} {scope} AND f.mandatory=1', (day,)).fetchone()
        previous = db.execute(f'SELECT {sums} {scope}', (days[1][0],)).fetchone() if len(days) > 1 else None
        selected = db.execute("SELECT count(*) FROM run_stores WHERE run=?", (rid,)).fetchone()[0]
        # Count only the published day, even if the acquisition returned mixed dates.
        complete = db.execute(f'SELECT count(DISTINCT s.store) FROM {LINKS} WHERE d.day=? AND s.state=\'READY\'',
                              (day,)).fetchone()[0]
        return {'day': day, 'published': published, 'complete': complete, 'selected': selected,
                'total': rate(total), 'mandatory': rate(mandatory),
                'previous': rate(previous) if previous is not None else None,
                'previous_day': days[1][0] if len(days) > 1 else None}


def plan_row(at, title, scope, target, state, *, key=None, note=''):
    return {'at': local_time(at), 'title': title, 'scope': scope, 'target': target,
            'state': state, 'key': key, 'note': note}


def timed_plans(plans, now=None):
    from timed_task_plan import KINDS, tasks_for

    now = now or clock()
    rows = []
    for plan in plans:
        at = local_time(plan.get('next_at'))
        if not plan.get('enabled') or not at:
            continue
        tasks = [task for _, task in tasks_for(plan, at.date())]
        if not tasks:
            continue
        names = list(dict.fromkeys(KINDS[t['kind']] for t in tasks))
        scopes = []
        for task in tasks:
            if task['kind'] == 'stockout':
                mode = {'both': '门店及大仓', 'store': '门店', 'warehouse': '大仓'}.get(task.get('mode'), '')
                scopes.append(' · '.join(filter(None, (mode, '、'.join(task.get('warehouses', []))))))
            elif task['kind'] == 'restock':
                chosen = task['presets'].get(str(at.weekday()), {})
                scopes.append(chosen.get('name') or '保存的补货预案')
            elif task['kind'] == 'report':
                scopes.append(task.get('name') or '保存的报表范围')
        scope = '、'.join(dict.fromkeys(filter(None, scopes))) or '保存的计划范围'
        title = plan['name']
        if names != [title]:
            title += ' · ' + '／'.join(names)
        rows.append(plan_row(at, title, scope, 'timed', '等待执行' if at > now else '到点，待原工作台登记'))
    return rows


def special_plans(path):
    import special_plans as special

    rows = []
    with special.connection(path) as db:
        if not special.exists(db, 'special_tickets'):
            return rows
        waiting = db.execute("""SELECT p.plan,p.kind,p.title,p.version,t.body
            FROM special_tickets t JOIN special_plans p ON p.plan=t.plan
            WHERE t.state='等待' ORDER BY t.rowid DESC""").fetchall()
        plans = {}
        for pid, kind, title, version, body in waiting:
            if pid not in plans:
                plans[pid] = (special.read(db, pid, version)
                              if special.enabled(db, kind) and not special.is_deleted(db, pid) else None)
            plan = plans[pid]
            ticket = json.loads(body)
            if not plan or plan.get('execution') == 'daily' or ticket['view']['version'] != version:
                continue
            at = local_time(ticket.get('due', plan.get('start')))
            end = local_time(plan.get('end'))
            now = clock()
            if not at or (end and max(at, now) >= end):
                continue
            scope = {packet['scope']['store'] for packet in ticket['view']['packets']}
            rows.append(plan_row(at, ('政策订单' if kind == 'policy' else '新店开业') + ' · ' + title,
                                 f'{len(scope)} 家门店' if scope else '原任务范围', kind,
                                 '等待执行' if at > now else '到点，等待原任务处理', key=pid))
    return rows


def read_ax(path):
    """Use SQLite read-only: the workflow manager owns queue initialization."""
    from aoxiang_workflow_state import ACTIVE
    from aoxiang_purchase_messages import waiting
    from aoxiang_workflows import DONE_ITEM
    from aoxiang_workflow_ui import KINDS, STATES

    if not Path(path).is_file():
        return [], [], []
    with closing(read_connection(path, timeout=.5)) as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'ax_schedules', 'ax_workflows'} <= tables:
            return [], [], []
        plans = []
        now = clock()
        for (raw,) in db.execute('SELECT payload FROM ax_schedules'):
            spec = json.loads(raw)
            at = local_time(spec.get('next_at'))
            if spec.get('enabled') and not spec.get('terminal') and not spec.get('retired') and at and not spec.get('active_job'):
                plans.append(plan_row(at, '翱象收货同步', spec.get('display_name') or str(spec.get('order_id') or '原采购单'),
                                      'receipts', '等待执行' if at > now else '到点，等待同步'))
        jobs = db.execute("""SELECT payload FROM ax_workflows
              WHERE rowid IN (SELECT rowid FROM ax_workflows ORDER BY rowid DESC LIMIT 18)
              OR state IN (?,?,?,?) ORDER BY rowid DESC""", ACTIVE)
        history, exceptions = [], []
        for (raw,) in jobs:
            job = json.loads(raw)
            kind, status, items = job['kind'], job['state'], job['items']
            at = job.get('updated_at', job.get('created_at'))
            progress = f"{sum(item['state'] in DONE_ITEM for item in items)}/{len(items)} 单已检查"
            record = plan_row(at, '翱象' + KINDS[kind], progress, 'ax', STATES.get(status, status),
                              key=job['id'], note=job.get('message', ''))
            history.append({**record, 'status': status})
            if kind != 'upload' or status == 'CANCELLED':
                continue
            for item in items if len(exceptions) < 12 else ():
                if item['state'] not in ('REVIEW', 'FAILED', 'ACCEPTED') or item.get('rebuild_to') or item.get('source_deleted'):
                    continue
                head = item.get('head') or item.get('basis') or {}
                detail = (item.get('error') or {}).get('message') or job.get('message', '')
                code = (item.get('error') or {}).get('code')
                unknown = code in ('SUBMISSION_UNKNOWN', 'DISPATCH_UNKNOWN', 'RESPONSE_UNKNOWN', 'WORKER_RESPONSE_UNKNOWN')
                title = '平台受理待核' if item['state'] == 'ACCEPTED' or waiting(item, kind) or unknown else '采购任务待核'
                name = ' · '.join(str(v) for v in (head.get('name'), head.get('warehouse'), head.get('number')) if v)
                exceptions.append(plan_row(at, title, name or progress, 'ax', STATES[item['state']],
                                           key=job['id'], note=detail))
                if len(exceptions) == 12:
                    break
        return plans, history, exceptions[:12]


def report_runs(folder):
    from timed_exports import DATABASE, KINDS, STATES
    path = Path(folder) / DATABASE
    if not path.is_file():
        return []
    with closing(read_connection(path, timeout=.5)) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='timed_runs'").fetchone()
        if not table:
            return []
        rows = []
        for (raw,) in db.execute("""SELECT payload FROM timed_runs
          WHERE rowid IN (SELECT rowid FROM timed_runs ORDER BY rowid DESC LIMIT 12)
          OR state IN ('QUEUED','WAITING','RUNNING') ORDER BY rowid DESC"""):
            run = json.loads(raw)
            status = run['state']
            plan = run.get('plan') or {}
            title = plan.get('name') or KINDS.get(plan.get('type')) or '定时报表'
            rows.append({**plan_row(run.get('updated', run.get('scheduled_at')), title, '',
                                    'report_runs', STATES.get(status, status), key=run.get('id'), note=run.get('message', '')),
                         'status': status})
        return rows


def stockout_runs(folder):
    from stockout_common import StockoutDatabase
    repo = StockoutDatabase(folder)
    if not repo.path.is_file():
        return []
    with repo.connect(timeout=.35) as db:
        sql = """SELECT id,updated,state,message,day FROM runs
                 WHERE coalesce(json_extract(external,'$.log_deleted_at'),'')=''
                 ORDER BY rowid DESC LIMIT 12"""
        labels = {'COMPLETE': '采集完成', 'PARTIAL': '部分完成', 'FAILED': '采集失败',
                  'RUNNING': '执行中', 'PAUSED': '已暂停', 'ENDED': '已结束'}
        return [{**plan_row(updated, '门店缺货采集', day, 'stockout', labels.get(state, state), key=rid,
                            note=message), 'status': state} for rid, updated, state, message, day in db.execute(sql)]


def acquisitions(folder):
    path = Path(folder)/'aoxiang'/'jobs.sqlite3'
    if not path.is_file():
        return []
    with closing(read_connection(path, timeout=.25)) as db:
        rows = db.execute("""SELECT id,state,record,last_error,updated FROM ax_jobs
                             WHERE state IN ('QUEUED','RUNNING','PAUSED','NEEDS_REVIEW','INTERRUPTED')
                                OR rowid IN (SELECT rowid FROM ax_jobs ORDER BY updated DESC LIMIT 16)
                             ORDER BY updated DESC""")
        out = []
        for key, state, raw, error, updated in rows:
            record = json.loads(raw) if raw else {}
            items = record.get('items', [])
            if record.get('purpose') == 'analysis':
                continue
            scope = f"{sum(item['state']=='SUCCEEDED' for item in items)}/{len(items)} 家验收" if items else '原采集范围'
            out.append({**plan_row(updated,'翱象门店资料采集',scope,'ax_fetch',state,key=key,
                                   note=error or '按原采集记录查看逐店文件'), 'status':state})
        return out


def read_sections(path, folder, ax_path):
    from business_decisions import policy_revision_drafts, read_platform

    readers = {'stockout': lambda: stockout_snapshot(folder), 'special': lambda: special_plans(path),
               'ax': lambda: read_ax(ax_path), 'reports': lambda: report_runs(folder),
               'stockout_runs': lambda: stockout_runs(folder), 'fetch': lambda:acquisitions(folder),
               'platform': lambda: read_platform(path, ax_path), 'policy_drafts': lambda: policy_revision_drafts(path)}
    values, errors = {}, {}
    for key, read in readers.items():
        try:
            values[key] = read()
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            errors[key] = str(exc)
    return values, errors
