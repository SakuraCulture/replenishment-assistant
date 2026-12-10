"""Scope and freshness rules for the policy execution workbench."""
from collections import defaultdict
from decimal import Decimal

import policy_advice as advice_service
import special_plans as plans
import work_repository as work


def lines_in_scope(body, selection):
    if selection is None:
        return body['lines']
    chosen = set(selection)
    found = [row for row in body['lines'] if row['id'] in chosen]
    if not found or len(found) != len(chosen):
        raise ValueError('所选门店商品已变化，请重新勾选')
    return found


def next_wave(db, plan):
    return db.execute('SELECT coalesce(max(wave),0)+1 FROM special_runs WHERE plan=?',(plan,)).fetchone()[0]


def current_bodies(db):
    bodies = (plans.read(db, key, version) for key, _, version in
              sorted(plans.plan_headers(db, 'policy')))
    return [body for body in bodies if plans.execution_state(body) == '执行中']


def preview(path, manager, plan, selection=None, *, expected=None, wave=None, channel='手动',
            refresh=(), retry=(), progress=lambda _:None, cancel=None):
    from special_waves import preview as prepare
    with plans.connection(path) as db:
        plans.require_active(db, plan)
        body = plans.read(db, plan)
        plans.require_executable(body)
        if body.get('execution')=='daily':raise ValueError('此政策随日常补货执行')
        following = next_wave(db, plan)
        if expected is not None and body['version'] != expected or wave is not None and wave != following:
            raise work.Conflict('政策版本或轮次已更新，请查看原轮次')
        selected = lines_in_scope(body, selection)
        codes = {row['store'] for row in selected}
        sources = ([r for b in current_bodies(db) if b.get('execution')!='daily' and b['mode'] in advice_service.HOLDING
                    for r in b['lines'] if r['store'] in codes and Decimal(r['target']) > 0]
                   if body['mode'] in advice_service.HOLDING else [])
    advice = None
    if sources:
        advice = advice_service.collect(path, manager, body, following, sources, progress=progress, cancel=cancel,
                                        channel=channel, refresh=refresh, retry=retry)
        advice_service.save_observations(path, body, advice)
    ticket = prepare(path, plan, selection=selection, advice=advice, expected=body['version'], wave=following)
    return {**ticket, 'channel': channel}


def fact(advice, row):
    store = advice['stores'].get(row['store'], {})
    if 'stock' not in store:
        return None, store.get('error') or '待取本轮门店补货建议'
    if store.get('merchant') != row['merchant']:
        return None, '门店补货建议的翱象商家与政策不一致'
    value = store['stock'].get(row['sku'])
    if not isinstance(value, list):
        return None, value or '最新补货建议缺少该商品'
    return sum(map(Decimal,value)), ''


def _seen_attainment(db, body, row, target):
    if body['maintain']:
        return None
    for snapshot, available, transit in db.execute(
            '''SELECT snapshot,json_extract(body,'$.available'),json_extract(body,'$.transit')
               FROM special_observations WHERE plan=? AND store=? AND sku=? AND at>=?
               AND json_extract(body,'$.source')='翱象补货建议' ORDER BY at,rowid''',
            (body['plan'],row['store'],row['sku'],max(body['start'],row.get('start',body['start'])))):
        if Decimal(available) + Decimal(transit) >= target:
            return snapshot
    return None


def identity(row):
    return row['merchant'], row['store'], row['sku'], row['unit']


def holding_context(db, advice, at, plan, scoped_lines):
    """The winning policy and eligible candidate items use the same current store facts."""
    scope = {line['id'] for line in scoped_lines}
    leaders = {}
    picks = {}
    facts = {}
    for policy in current_bodies(db):
        if policy.get('execution')=='daily':continue
        if policy['mode'] not in advice_service.HOLDING:
            continue
        replies = {}
        if policy['require_confirmation']:
            replies = {s:work.loads(raw) for s,raw in db.execute(
                'SELECT store,body FROM special_confirmations WHERE plan=? AND version=? ORDER BY seq',
                (policy['plan'],policy['version']))}
        stores = defaultdict(list)
        for row in policy['lines']:
            if row['store'] not in advice['stores'] or policy['plan']==plan and row['id'] not in scope:
                continue
            reply = replies.get(row['store'])
            if policy['require_confirmation'] and reply is None:
                continue
            target = Decimal(row['target']) if reply is None else Decimal(reply.get(row['id'],'0'))
            if not target:
                continue
            current, error = fact(advice,row)
            attained = _seen_attainment(db,policy,row,target)
            reached = attained is not None or current is not None and current >= target
            item = (row,target,current,error,attained,reached)
            facts[policy['plan'],row['id']] = item
            stores[row['store']].append(item)
        for items in stores.values():
            current_items = [i for i in items if plans.in_window(policy,i[0],max(at,plans.instant(policy['start'])))]
            # An upcoming policy can be previewed, but it cannot suppress another policy today.
            if policy['mode'] == '任选款':
                current_items = sorted(current_items,key=lambda item:not item[-1])
                skus = list(dict.fromkeys(i[0]['sku'] for i in current_items))[:policy['k']]
                current_items = [i for i in current_items if i[0]['sku'] in skus]
            for row, target, current, error, attained, reached in current_items:
                picks[policy['plan'],row['id']] = True
                if reached or error or not plans.in_window(policy,row,at):
                    continue
                key = identity(row)
                existing = leaders.get(key)
                if existing is None or target > existing[0]:
                    leaders[key] = (target,policy['plan'],policy['title'])
    return leaders, picks, facts


def waiting_for_stock(db, row, current, outstanding):
    """An unreflected holding execution remains an original task, not a fresh dispatch."""
    for generation, qty in outstanding:
        result = db.execute(
            'SELECT n.body FROM special_packages p JOIN special_runs n ON n.run=p.run WHERE p.gid=?',
            (generation,)).fetchone()
        if not result:
            continue
        old = work.loads(result[0])
        if not old.get('advice'):
            continue
        for planned in old['rows']:
            if (identity(planned) == identity(row) and planned.get('observed') is not None
                    and Decimal(planned['quantity']) > 0 and current < Decimal(planned['observed']) + qty):
                return True
    return False


def payload(view):
    """Business effect approved for a timed round, independent of a fresh file's provenance."""
    from jst_order_store import digest
    return digest({'plan':view['plan'], 'version':view['version'], 'selection':view.get('selection'),
                   'packets':[{'scope':p['scope'],'items':[
                       {k:item[k] for k in ('sku','unit','price','quantity','amount','claims')} for item in p['items']]}
                       for p in view['packets']]})
