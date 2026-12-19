"""Collect and retain the current AX stock facts used by one policy round."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
import time

from aoxiang_acquisition import ACTIVE, configuration_for_new, manifest, prepare
from aoxiang_client import ComponentError
from aoxiang_jobs import Jobs
from app_defaults import load_default_config
from input_adapter import identifier, read_table
from runtime_support import checkpoint
from scheduled_platforms import Platforms
from work_repository import loads
import special_plans as plans

STAGE = '政策门店取数'
HOLDING = ('持有下限', '任选款')


def stock_value(value, *, nonnegative=False):
    if value is None or isinstance(value, bool) or not str(value).strip():
        raise ValueError('门店库存缺失')
    try:
        result = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError('门店库存格式无效') from exc
    if not result.is_finite() or nonnegative and result < 0:
        raise ValueError('门店库存格式无效')
    return format(result, 'f')


def read_stock(filename, store, skus, *, cancel=None, operating=None, expected=None, root=None):
    config = load_default_config()
    fields = config['sales_fields']
    codes = [fields[name] for name in ('store_code', 'sku', 'stock', 'inbound')]
    def wanted(row):
        checkpoint(cancel)
        other, problem = identifier(row.get(codes[0]))
        if problem or other != store:
            raise ValueError('补货建议含不同门店的明细，待核对文件')
        sku, problem = identifier(row.get(codes[1]))
        return not problem and sku in skus

    if operating:
        from operating_data.readers import sales
        if operating['use']!='strategy' or operating['ref']['access']['scope']!=store:
            raise ValueError('策略建议与本次资料范围不一致')
        _, (sheet, _, records, info)=sales(operating,root,codes,wanted,cancel,expected,filename)
        if sheet!=config['interface']['sales_sheet']:
            raise ValueError('策略建议的工作表与原设置不一致')
    else:
        records, info = read_table(filename, config['interface']['sales_sheet'], codes, include=wanted)
    if set(codes).intersection(info['duplicate_unused_headers']):
        raise ValueError('补货建议库存表头重复，请核对原文件')
    found = {}
    for row in records:
        sku, _ = identifier(row[codes[1]])
        try:
            value = [stock_value(row[codes[2]]), stock_value(row[codes[3]], nonnegative=True)]
        except ValueError as exc:
            value = str(exc)
        if sku in found and found[sku] != value:
            value = '同一商品在原文件的库存数据有冲突'
        found[sku] = value
    return found


def _job(client, jobs, command, progress, cancel, *, retry=()):
    job = jobs.get(command)
    if job['state'] == 'PREPARED':
        try:
            job = jobs.refresh(client, command)
        except ComponentError as exc:
            if exc.code != 'COMMAND_NOT_FOUND':
                raise
            job = jobs.dispatch(client, command)
    elif job['state'] not in ('ENDED', 'CANCELLED'):
        job = jobs.refresh(client, command)
        if retry:
            if job['state']=='NEEDS_REVIEW':
                for index,item in enumerate(job['record']['items']):
                    if item['warehouse_code'] in retry and item['state']!='SUCCEEDED':
                        request=plans.uid('policy-collection-retry',command,job['sequence'],index)
                        jobs.observe(command,client.request('collection.review_retry',command_id=command,
                                                            sequence=job['sequence'],index=index,retry_id=request))
                        job=jobs.refresh(client,command)
                        break
            elif Platforms.continue_sales(client,jobs,job,list(retry),None):
                job=jobs.get(command)
    while job['state'] in ACTIVE:
        checkpoint(cancel)
        record = job.get('record') or {}
        done = sum(i['state'] in ('SUCCEEDED', 'FAILED', 'ENDED') for i in record.get('items', []))
        progress(f'翱象补货建议 · 已处理 {done}/{len(job["command"]["scope"]["warehouse_codes"])} 家')
        time.sleep(.45)
        job = jobs.refresh(client, command)
    return job


def _associate(path, key, jobs, configuration, wanted, *, day, prior=None):
    """Link a durable command to the round before dispatching it."""
    with plans.connection(path, True) as db:
        saved = plans.latest(db, key, STAGE)
        entries = dict(saved['body']['commands']) if saved else {}
        if prior:
            for code,command in prior.items():
                entries.setdefault(code,command)
        for code, previous in tuple(wanted.items()):
            if code in entries and entries[code] != previous:
                wanted.pop(code)
        stores = list(wanted)
        for offset in range(0, len(stores), 256):
            group = stores[offset:offset+256]
            job = prepare(jobs, configuration, group, 'refresh', day=day)
            entries.update(dict.fromkeys(group, job['id']))
        return plans.record(db, key, STAGE, {'commands': entries}, '政策轮次取数')


def collect(path, manager, body, wave, lines, *, progress=lambda _: None, cancel=None,
            channel='手动', refresh=(), retry=()):
    day = plans.now()[:10]
    key = plans.uid('policy-advice', body['plan'], body['version'], wave, channel, day)
    wanted = defaultdict(set)
    scope = defaultdict(set)
    for line in body['lines']:
        scope[line['store']].add(line['merchant'])
    for line in lines:
        if line['merchant'] in scope[line['store']]:
            wanted[line['store']].add(line['sku'])
    if not wanted:
        return {'stores': {}, 'day': day}
    if manager is None:
        return {'stores': {code: {'error': '翱象连接不可用，请核验后继续取数'} for code in wanted}, 'day':day}
    state_root = manager.store.folder / 'component-state'
    jobs = Jobs(manager.store.folder / 'jobs.sqlite3')
    with plans.connection(path) as db:
        saved = plans.latest(db, key, STAGE)
        links = saved['body']['commands'] if saved else {}
        unresolved = set(wanted).difference(links)
        inherited = {}
        if unresolved and wave > 1:
            for raw, in db.execute('SELECT body FROM special_runs WHERE plan=? AND version=? AND wave<? ORDER BY wave DESC',
                                  (body['plan'],body['version'],wave)):
                stores = loads(raw).get('advice',{}).get('stores',{})
                for store in unresolved.intersection(stores):
                    unresolved.remove(store)
                    info = stores[store]
                    if info.get('command') and not info.get('sha256'):
                        inherited[store] = info['command']
                if not unresolved:
                    break
    if inherited:
        saved = _associate(path,key,jobs,None,{},day=day,prior=inherited)
        links = saved['body']['commands']
    results = {}
    client = manager.session.lease(cancelled=lambda: bool(cancel and cancel.is_set()), control_only=True)
    try:
        client.start()
        pending = {code: None for code in wanted if code not in links}
        for code in set(refresh).intersection(wanted).intersection(links):
            job = jobs.get(links[code])
            record = job.get('record') or {}
            item = next((i for i in record.get('items', []) if i['warehouse_code'] == code), None)
            if job['state'] not in ACTIVE and item and item['state'] == 'SUCCEEDED':
                pending[code] = links[code]
        if pending:
            configuration = configuration_for_new(client, progress, cancel)
            if not configuration.get('configured') or not configuration.get('enabled'):
                raise ValueError('请核验并启用翱象连接')
            merchant = configuration['account_binding']['merchant_code']
            available = {row['buyerWarehouseCode'] for row in configuration['targets'] if row.get('mappingVerifiedAt')}
            for code in tuple(pending):
                if scope[code] != {merchant}:
                    results[code] = {'error':'政策翱象商家与当前核验账号不一致'}
                elif code not in available:
                    results[code] = {'error':'门店未在当前翱象账号核验，请修复映射'}
                else:
                    continue
                del pending[code]
            if pending:
                saved = _associate(path, key, jobs, configuration, pending, day=day)
                links = saved['body']['commands']
        groups = defaultdict(list)
        for code in wanted:
            if code in links and code not in results:
                groups[links[code]].append(code)
        for command, stores in groups.items():
            checkpoint(cancel)
            try:
                job = _job(client, jobs, command, progress, cancel, retry=set(stores).intersection(retry))
                accepted = manifest(job, state_root, allow_empty=True, use='strategy',progress=progress,cancel=cancel)
                files = {item['warehouse_code']:item for item in accepted['files']}
                omitted = {item['warehouse_code']:item for item in accepted['omitted']}
                requested_at = job['context']['created']
            except (ValueError, OSError, ComponentError) as exc:
                for code in stores:
                    results[code] = {'error': str(exc), 'command': command}
                continue
            for code in stores:
                file = files.get(code)
                if not file:
                    observed = omitted.get(code, {})
                    issue = observed.get('error')
                    if isinstance(issue,dict):
                        issue = ' · '.join(str(issue[k]) for k in ('code','message') if issue.get(k))
                    results[code] = {'error': issue or '门店文件尚未验收',
                                     'command':command, 'task':observed.get('task_id')}
                    continue
                try:
                    merchant = file['account_binding']['merchant_code']
                    if scope[code] != {merchant} or file.get('acquisition_date', day) != day:
                        raise ValueError('补货建议商家或业务日期与本轮不符')
                    choice=file.get('operating')
                    if choice and choice['mode']=='active':
                        stock=read_stock(file['file'],code,wanted[code],cancel=cancel,operating=choice,
                                         expected=file['sha256'],root=Path(state_root).parent.parent)
                    else:
                        stock = read_stock(file['file'], code, wanted[code], cancel=cancel)
                    results[code] = {'stock':stock, 'sha256':file['sha256'], 'file':file['file'], 'merchant':merchant,
                                     'at': file.get('exported_at') or file.get('collected_at') or requested_at,
                                     'command':command, 'task':file.get('task_id') or file.get('run_id')}
                    if choice and choice['mode']=='active':
                        results[code]['operating']=choice
                except (ValueError, OSError) as exc:
                    results[code] = {'error':str(exc),'command':command}
    except (ValueError, OSError, ComponentError) as exc:
        for code in wanted:
            results.setdefault(code, {'error': str(exc), 'command': links.get(code)})
    finally:
        client.close()
    for code in wanted:
        results.setdefault(code, {'error': '尚未取得本轮补货建议', 'command': links.get(code)})
    return {'stores':results, 'day':day, 'key':key, 'channel':channel, 'commands':links}


def verify(db, advice):
    if not advice.get('key'):
        return
    current = plans.latest(db, advice['key'], STAGE)
    if current and any(current['body']['commands'].get(code) != command
                       for code, command in advice.get('commands', {}).items() if code in advice['stores']):
        raise ValueError('所选门店已采用新版补货建议，请重新预览差额')

def save_observations(path, body, advice):
    rows = []
    scope = {(r['store'],r['sku']) for r in body['lines']}
    for store, evidence in advice['stores'].items():
        if not evidence.get('sha256'):
            continue
        snapshot = plans.uid('ax-policy-stock', evidence['command'], evidence['sha256'], store)
        for sku, values in evidence.get('stock', {}).items():
            if (store,sku) in scope and isinstance(values, list):
                rows.append({'store':store,'sku':sku,'available':values[0],'transit':values[1],
                             'snapshot':snapshot,'at':evidence['at'],'source':'翱象补货建议'})
    if rows:
        plans.observe(path, body['plan'], rows, expected=body['version'])
