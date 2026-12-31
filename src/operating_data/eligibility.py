"""Current local authority for a new read. Never log in or submit an export.

A frozen receipt, an explicitly selected historical original and the recommended
version for a new job serve different purposes. This module does not rewrite
receipts or resolve an unknown platform operation.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from .audit import ReviewRequired, checked_file, token
from .receipts import SHANGHAI


def instant(day, value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() is None:
            return ''
        dt = dt.astimezone(SHANGHAI)
        if dt.date().isoformat() == day:
            return dt.isoformat(timespec='microseconds')
    except (TypeError, ValueError, OverflowError):
        pass
    return ''


def observation(day, result):
    """Use the platform observation, never download, file or job update time.

    For the AX machine protocol the asset's collectedAt is copied from
    attempt.query.observedAt, including for a reused original asset. Older
    imports lacking a dated machine receipt don't acquire that meaning.
    """
    if not isinstance(result, dict):
        return '', '无原回执'
    if result.get('acquisition_date') not in (None, day):
        return '', '原采集日不符'
    explicit = [result[k] for k in ('stock_at', 'inventory_at') if result.get(k) is not None]
    if explicit:
        values = {instant(day, v) for v in explicit}
        if len(values) != 1 or '' in values:
            return '', '库存时点缺失、冲突或不属本日'
        return values.pop(), '平台库存时点'
    if (result.get('acquisition_date') == day and result.get('semantic_version')
            and result.get('task_id') and result.get('run_id')):
        dt = instant(day, result.get('collected_at'))
        if dt:
            return dt, '原平台查询时点'
    return '', '缺可靠观测时间'


@dataclass(frozen=True)
class Authority:
    account: str
    targets: dict
    merchant: str

    def check(self, job, code):
        command, context = job['command'], job['context']
        if (token(command.get('account_binding')) != self.account or
                command.get('operation') != 'replenishment.export'):
            raise ReviewRequired('当前翱象企业或账号与原任务不一致，先核对绑定')
        if code not in self.targets:
            raise ReviewRequired('门店未绑定、重复或已停用，请核对门店目录')
        if command['scope']['warehouse_codes'].count(code) != 1:
            raise ReviewRequired('原采集门店范围重复或已变化')
        previous = [v for v in context.get('stores', ()) if v.get('buyerWarehouseCode') == code]
        if len(previous) != 1:
            raise ReviewRequired('原任务缺唯一门店映射，请核对原始采集记录')
        current = self.targets[code]
        if (not previous[0].get('enabled', True)
                or any(previous[0].get(k) != current.get(k) for k in
                       ('buyerWarehouseId', 'warehouseId', 'merchantCode', 'storeId', 'storeCode'))):
            raise ReviewRequired('门店与平台映射发生变化，请核对原任务')
        return token(self.account, code, current)


def local_authority(root):
    path = Path(root) / 'aoxiang/component-state/config/portable.config.json'
    try:
        cfg = json.loads(checked_file(path).read_text('utf-8-sig'))
        tenant = cfg['tenantBinding']
        binding = dict(merchant_code=tenant['merchantCode'], account_id=tenant['accountId'])
        if cfg.get('enabled') is not True or not all(binding.values()):
            raise ValueError()
        counts = Counter(t['buyerWarehouseCode'] for t in cfg['targets'])
        targets = {t['buyerWarehouseCode']: t for t in cfg['targets']
                   if t.get('enabled', True) and counts[t['buyerWarehouseCode']] == 1}
        return Authority(token(binding), targets, str(binding['merchant_code']))
    except (KeyError, ValueError, OSError, TypeError, AttributeError) as exc:
        raise ReviewRequired('请先核对本机翱象绑定和门店目录，保留原任务') from exc


def check_receipt(job, item, day, code):
    from aoxiang_jobs import fingerprint
    ctx, cmd, rec = job['context'], job['command'], job['record']
    purpose = ctx.get('purpose') or 'replenishment'
    if (ctx['day'] != day or purpose != cmd.get('consumer', {}).get('purpose', 'replenishment')
            or rec.get('fingerprint') != fingerprint(cmd)
            or job['state'] in ('CANCELLED', 'ENDED')
            or rec.get('state') in ('CANCELLED', 'ENDED')
            or code in ctx.get('local_ended_codes', ())
            or item.get('state') != 'SUCCEEDED' or item.get('warehouse_code') != code):
        raise ReviewRequired('原任务回执、用途或业务日已变化，请按原号核查')
    if (item.get('result') or {}).get('acquisition_date') not in (None, day):
        raise ReviewRequired('原采集日与业务日不一致，不能换用其他日期资料')


def no_conflict(db, event_id):
    if db.execute("""SELECT 1 FROM incident WHERE event_id=? AND
                     code IN ('CONFLICT','HISTORY_CONFLICT') LIMIT 1""", (event_id,)).fetchone():
        raise ReviewRequired('同一原任务项回执冲突，已保留原版。请核对原任务，勿再次采集')

def warehouse_authority(root, events):
    """Re-read the local journal. A successful earlier import is not a login.

    Compare an active reader only with the same warehouse's verified binding,
    not with a global revision or the other warehouse's current employee.
    Never use this for historical display, payment or order recovery.
    """
    if not events:
        return
    from .receipts import jst_access
    folder = Path(root) / 'jst_catalog_sync'
    try:
        journal = json.loads(checked_file(folder/'jobs.json').read_text('utf8'))
        marker = json.loads(checked_file(folder/'store.guard.json').read_text('utf8'))
        if (not marker.get('storeId') or marker['storeId'] != journal['storeId']
                or journal['schemaVersion'] != 1):
            raise ValueError()
        for event in events:
            wh = event.access.scope
            accounts = [v for v in journal['accounts'].values() if v.get('warehouse') == wh]
            if len(accounts) != 1:
                raise ReviewRequired(wh+' 当前绑定缺失或重名，请先核对本仓')
            account = accounts[0]
            if (not account.get('enabled') or not account.get('mappingVerified')
                    or jst_access(account,event.access.purpose) != event.access
                    or event.binding_version and str(account.get('bindingVersion','')) != event.binding_version):
                raise ReviewRequired(wh+' 企业、账号或绑定已变化，保留原作业，请先核对本仓')
    except ReviewRequired:
        raise
    except (KeyError, TypeError, OSError, AttributeError, ValueError) as exc:
        raise ReviewRequired('无法核清聚水潭本仓绑定，请先恢复本机原采集账本') from exc


def calculation_scope(root, proofs, codes, *, continuing=False, cancel=None):
    """Gate a new dispatch after a UI choice, never select another version."""
    from .compatibility import permits
    from .identity import Access
    from .receipts import ax_event
    from .store import Center
    from runtime_support import checkpoint
    from store_originals import _records
    if not proofs:
        return
    codes = set(codes)
    root = Path(root)
    center = Center(root)
    jobs = {}
    authority = None
    warehouses = []
    resolved = []
    with center.reader() as db:
        for choice in proofs:
            checkpoint(cancel)
            ref, use = choice['ref'], choice['use']
            access = Access(**ref['access'])
            code = access.scope
            if access.platform == 'ax' and code not in codes:
                continue
            event, data = center.resolve_on(db,ref['dataset'],access,use)
            if choice['mode'] != 'active' or ref != center._ref(event,data):
                raise ReviewRequired(code+' · 原版本摘要或采用方式变化，请重新核对')
            no_conflict(db,event.id)
            resolved.append((event, access, use, ref))

    # A commit queued behind this snapshot can prevent a second SQLite
    # reader from opening. Release the snapshot before looking up current
    # permissions, the original job or an earlier application receipt.
    for event, access, use, ref in resolved:
        checkpoint(cancel)
        code = access.scope
        if not (permits(center,access,use,ref) if continuing else use in center.features(access)):
            raise ReviewRequired(code+' · 本入口读取许可已变化，未切换到其他来源')
        if access.platform == 'jst':
            warehouses.append(event)
            continue
        if access.purpose != 'replenishment' or use not in ('daily','update','scheduled'):
            raise ReviewRequired(code+' · 所选资料不能用于日常补货')
        if authority is None:
            authority = local_authority(root)
        key = event.day, event.operation
        if key not in jobs:
            jobs[key] = next(_records(root/'aoxiang', *key), None)
        job = jobs[key]
        if not job:
            raise ReviewRequired(code+' · 原门店任务缺少回执，保留原版')
        authority.check(job,code)
        index = int(event.item)
        check_receipt(job,job['record']['items'][index],event.day,code)
        if ax_event(job,index).fingerprint != event.fingerprint:
            raise ReviewRequired(code+' · 原任务项已变化，请从原号核对')
    warehouse_authority(root,warehouses)
