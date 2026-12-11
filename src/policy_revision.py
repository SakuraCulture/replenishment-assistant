"""Previews and drafts for the existing policy approval transaction."""
from collections import Counter, defaultdict
from decimal import Decimal

import policy_progress
import special_plans as plans
from daily_policy import dec
from jst_allocation import text
from work_repository import Conflict


def load_draft(path, plan, base_version, actor):
    key = plan or plans.uid(plans.POLICY_DRAFT, actor)
    with plans.connection(path) as db:
        saved = plans.latest(db, key, plans.POLICY_DRAFT)
    return (key, saved) if saved and saved['body'].get('base_version') == base_version else (key, None)


def save_draft(path, key, plan, base_version, data, actor, *, expected=None):
    with plans.connection(path, True) as db:
        if plan:
            plans.require_active(db, plan)
            if plans.read(db, plan)['version'] != base_version:
                raise Conflict('政策已修订，请重新打开当前版本后保存草稿')
        current = plans.latest(db, key, plans.POLICY_DRAFT)
        if (current['sha'] if current else None) != expected:
            if current is not None and current['body'].get('base_version') == base_version:
                raise Conflict('草稿在其它窗口已更新，请先重新读取')
        return plans.record(db, key, plans.POLICY_DRAFT,
                            {'base_version': base_version, 'editor': data}, actor)


def policy_versions(db, plan):
    return list(db.execute('SELECT version,at,actor,reason FROM special_versions WHERE plan=? ORDER BY version DESC',
                           (plan,)))


def history_stores(db, body):
    stores = set(body['stores'])
    for version, _, _, _ in policy_versions(db, body['plan']):
        if version != body['version']:
            stores.update(plans.read(db, body['plan'], version)['stores'])
    return sorted(stores)


def policy_kind(body, line):
    if 'goal_type' in line:
        return plans.LINE_KINDS[line['goal_type']]
    if body['mode'] in ('持有下限', '任选款'):
        return 'holding'
    return 'extra' if body.get('additional') else 'increment'


def route(line):
    if not line:
        return '—'
    return '随日常' if line.get('auto_warehouse') else line['warehouse']


def changes(before, after):
    old_rows = {r['id']: r for r in before['lines']} if before else {}
    new_rows = {r['id']: r for r in after['lines']}
    for key in dict.fromkeys((*new_rows, *old_rows)):
        old, new = old_rows.get(key), new_rows.get(key)
        a, b = (dec(r['target']) if r else Decimal(0) for r in (old, new))
        if not (a or b):
            continue
        labels = []
        if not a:
            labels.append('新增')
        elif not b:
            labels.append('取消')
        else:
            if a != b:
                labels.append('提高' if b > a else '降低')
            if policy_kind(before, old) != policy_kind(after, new):
                labels.append('目标类型')
            if route(old) != route(new):
                labels.append('供货仓')
        if before and any(before.get(k) != after.get(k) for k in ('start', 'end')):
            labels.append('有效期')
        if before and plans.execution_state(before) != plans.execution_state(after):
            labels.append('执行状态')
        yield key, old, new, a, b, labels


def credit_issue(target, old, amount):
    """The same identity and type checks apply to preview and future calculation."""
    if amount == 0:
        return ''
    if old['kind'] != target['kind'] or old['unit'] != target['unit'] or (
            not target.get('auto_warehouse') and old['warehouse'] != target['warehouse']):
        return '旧轮次目标类型、单位或归属变更，需核对原单'
    return ''


def validate_independent_revision(db, before, after):
    """Legacy reservations have no new-type credit contract."""
    if not any(before.get(k) != after.get(k) for k in ('mode', 'additional')):
        return
    if db.execute('SELECT 1 FROM special_claims WHERE plan=? LIMIT 1', (before['plan'],)).fetchone():
        raise ValueError('独立政策已有分配占用，转换目标类型须先核对旧轮次，当前版本未变更')


def independent_events(db, plan, progress=None):
    from special_waves import commitments

    used, _ = commitments(db, plan)
    orders = defaultdict(dict)
    for oid, number, version, key in db.execute(
            '''SELECT p.oid,p.number,n.version,c.line FROM special_packages p
               JOIN special_runs n ON n.run=p.run JOIN special_claims c ON c.oid=p.oid
               WHERE p.plan=? ORDER BY n.wave,p.position''', (plan,)):
        if number not in orders[key]:
            orders[key][number] = (oid, version)
    statuses = {}
    for rows in orders.values():
        for number, (oid, version) in rows.items():
            if number not in statuses:
                if progress:
                    progress()
                if plans.latest(db, oid, '未发送撤销'):
                    stage = '已撤销未发包'
                elif plans.latest(db, oid, '付款'):
                    stage = '已核对付款'
                elif plans.latest(db, oid, '原单') or plans.latest(db, oid, '聚水潭原单回读'):
                    stage = '已生成原单'
                else:
                    stage = '已分配，原单待核'
                statuses[number] = (version, stage)
    return used, {key: {n: statuses[n] for n in rows} for key, rows in orders.items()}


def describe(path, before, raw, progress=lambda _: None, cancel=None):
    """Compare immutable targets and current local fulfillment facts without refreshing them."""
    from runtime_support import checkpoint

    after = plans.normalize(raw)
    daily = after.get('execution') == 'daily'
    events = defaultdict(list)
    commitments, packages = {}, {}
    if before:
        progress('读取原版本关联的本地仓单与执行依据')
        with plans.connection(path) as db:
            if plans.read(db, before['plan'])['version'] != before['version']:
                raise Conflict('政策已修订，请打开新版本重新核对')
            if daily:
                stores = history_stores(db, before)
                for event in policy_progress.history(db, stores, plan=before['plan']):
                    checkpoint(cancel)
                    events[event[2]['id']].append(event)
            else:
                commitments, packages = independent_events(db, before['plan'], lambda: checkpoint(cancel))
    rows = []
    totals = Counter()
    affected = {}
    day = plans.now()[:10]
    for key, old, new, before_qty, after_qty, labels in changes(before, after):
        checkpoint(cancel)
        line = new or old
        old_type = (old.get('goal_type', before['mode']) if old else '—')
        new_type = (new.get('goal_type', after['mode']) if new and after_qty else '—')
        booked = packages.get(key, {})
        stages = {}
        why = []
        inherited = Decimal(0)
        original_used = Decimal(0)
        confirmed = Decimal(0)
        old_unknown = False
        if daily:
            target = {**line, 'kind': policy_kind(after, line)}
            for head, _, record, stage, quantity, amount, _ in events.get(key, ()):
                stages[head['number']] = (record['version'], stage)
                if amount is None:
                    old_unknown = True
                else:
                    original_used += amount
                if after_qty:
                    issue = credit_issue(target, record, amount)
                    if issue or amount is None:
                        why.append(issue or f'{head["number"]} 的原单依据待核')
                    elif (amount and head['day']==day and not head['policy_paid'] and
                          not head['policy_received'] and stage!=policy_progress.purchase.DONE):
                        why.append('同日存在未完结仓单，须按本轮是否重签核对覆盖')
                    elif target['kind'] == 'holding':
                        if not head['policy_received'] and (quantity is None or dec(quantity) > 0):
                            why.append('尚有原在办仓单，需核对是否计入最新在途')
                    else:
                        inherited += amount
                        if stage == policy_progress.purchase.DONE:
                            confirmed += amount
        else:
            inherited = original_used = commitments.get(key, Decimal(0))
            stages.update(booked)
            if labels and booked and before and before['mode'] != after['mode']:
                why.append('旧独立轮次的库存占用须按原类型核对')
        held = policy_kind(after, line) == 'holding'
        previously_held = bool(old and policy_kind(before, old) == 'holding')
        old_gap = ('—' if not before_qty else '待计算' if previously_held else '待核' if old_unknown
                   else text(max(Decimal(0), before_qty - original_used)))
        new_gap = ('0' if not after_qty else '待核' if why else '待计算' if held
                   else text(max(Decimal(0), after_qty - inherited)))
        excess = max(Decimal(0), inherited - after_qty) if after_qty and not held and not why else Decimal(0)
        coverage = ('待核' if why or old_unknown else '按最新库存位置重算' if held and after_qty
                    else text(original_used if not after_qty else inherited))
        if daily and after_qty and not held and not why and inherited != confirmed:
            coverage += f'（PO {text(confirmed)}，其余按当前阶段暂计）'
        if not daily and booked and not why:
            coverage += '（已占或已收）'
        if excess:
            totals['超目标覆盖'] += 1
        totals.update(labels)
        if why:
            totals['待核'] += 1
        if labels:
            affected.update(stages)
        effect = (f'涉及 {len(stages)} 张原仓单，继续按原版本核对' if stages else '尚无关联仓单')
        if excess:
            effect += f' · 超目标 {text(excess)}'
        if held and after_qty:
            effect += ' · 下次按最新可用库存＋全部在途计算'
        rows.append(dict(store=line['store'], store_name=line.get('store_name', ''), sku=line['sku'],
                         name=line.get('name', ''), old_type=old_type, new_type=new_type,
                         original=text(before_qty) if old else '—', target=text(after_qty),
                         coverage=coverage, old_gap=old_gap, gap=new_gap, old_route=route(old),
                         new_route=route(new) if after_qty else '—', labels=' / '.join(labels),
                         stages=' / '.join(dict.fromkeys(stage for _, stage in stages.values())) or '未发现签发依据',
                         orders=tuple(stages), effect=effect, issue='；'.join(dict.fromkeys(why))))
    return rows, totals, affected
