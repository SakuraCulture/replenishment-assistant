"""Display recorded policy execution with the version of each original source."""
from collections import defaultdict
from decimal import Decimal

import order_lifecycle as lifecycle
import policy_progress as progress_data
from policy_round import project
import special_plans as plans
import special_settlement as settlement
from daily_policy import dec
from policy_revision import history_stores
from runtime_support import checkpoint


def receipt_quantity(db, head):
    doc = lifecycle.current(db, head, 'receipt')
    if not doc or doc['payload'].get('pending'):
        return None, '实收待核' if doc else '未登记实收'
    return sum((dec(row['base_quantity']) for row in doc['payload']['rows']), Decimal(0)), f"实收 V{doc['version']:03d}"


def load(path, body, progress=lambda _: None, cancel=None):
    """Count one effective source per warehouse order and keep replaced signatures queryable."""
    progress('读取相关仓单与本地采购关联')
    key = body['plan']
    with plans.connection(path) as db:
        stores = history_stores(db, body)
        daily = progress_data.history_heads(db, stores, plan=key)
        packages = settlement.packages(db, key)
        independent = [(package, settlement.head(db, package)) for package in packages]
        bindings = progress_data.purchase.bindings(db, [*daily, *(h for _, h in independent)])
        orders, purchases, traces = [], [], []
        for head in daily:
            checkpoint(cancel)
            events = list(progress_data.head_events(db, head, bindings, plan=key))
            if not events:
                continue
            versions = {a['version'] for _,_,a,_,_,_,_ in events}
            by_sku = {sku: info['signed'] for _,sku,_,_,_,_,info in events}
            receipt, receipt_status = receipt_quantity(db, head) if head.get('policy_received') else (None, '未核实收')
            stage = events[0][3]
            order = dict(number=head['number'], day=head['day'], store=head['store'], warehouse=head['warehouse'],
                         versions=versions, quantity=sum(map(dec, by_sku.values())), wave='日常签发',
                         stage=stage, po=head.get('policy_po'), state=head['policy_state'], daily=True)
            orders.append(order)
            purchases.append(purchase_row(order, bindings.get(head['number']), receipt, receipt_status))
            traces.extend(project(*event) for event in events)

        for package, head in independent:
            checkpoint(cancel)
            version, wave, stamp = db.execute('SELECT version,wave,stamp FROM special_runs WHERE run=?',
                                              (package['run'],)).fetchone()
            stage, _ = progress_data.stages(db, head, bindings)
            if plans.latest(db, package['oid'], '未发送撤销'):
                stage = '已撤销未发包'
            receipt, receipt_status = receipt_quantity(db, head) if head.get('policy_received') else (None, '未核实收')
            order = dict(number=head['number'], day=stamp[:10], store=package['scope']['store'],
                         warehouse=head['warehouse'], versions={version}, quantity=sum(
                             (dec(item['quantity']) for item in package['items']), Decimal(0)), wave=f'第 {wave} 轮',
                         stage=stage, po=head.get('policy_po'), state=head['policy_state'], daily=False)
            orders.append(order)
            purchases.append(purchase_row(order, bindings.get(head['number']), receipt, receipt_status))

        if plans.exists(db, progress_data.TABLE):
            saved = db.execute("""SELECT l.oid,l.warehouse,l.revision,l.store,l.day,l.number
                                FROM daily_policy_orders l
                                WHERE NOT EXISTS (SELECT 1 FROM warehouse_execution_heads h
                                  WHERE h.oid=l.oid AND h.warehouse=l.warehouse AND h.source_revision=l.revision
                                    AND h.state='active')
                                AND EXISTS(SELECT 1 FROM json_each(l.body) s,json_each(s.value,'$.targets') t
                                    WHERE json_extract(t.value,'$.plan')=?)""", (key,))
            for oid, warehouse, revision, store, day, number in saved:
                checkpoint(cancel)
                by_sku = defaultdict(dict)
                signed = progress_data.signed(db, dict(oid=oid,warehouse=warehouse,revision=revision))
                for sku, info in signed.items():
                    for a in info['targets']:
                        if a['plan']==key:
                            by_sku[a['version']][sku]=info['signed']
                for version, quantities in by_sku.items():
                    orders.append(dict(oid=oid,revision=revision,number=number, day=day, store=store, warehouse=warehouse, versions={version},
                                       quantity=sum(map(dec, quantities.values())), wave=f'历史签发 R{revision}',
                                       stage='历史签发快照', state='已被后续业务替代', daily=True, archived=True))
    return orders, purchases, traces


def purchase_row(order, binding, receipt, receipt_status):
    valid = order['state'] == progress_data.purchase.DONE and binding and 'values' in binding
    purchased = sum(map(dec, binding['values'].values())) if valid else None
    return dict(order, purchase=purchased, received=receipt, receipt_status=receipt_status,
                platform=binding['status'] if valid else order['state'],
                gap=max(Decimal(0), purchased-receipt) if purchased is not None and receipt is not None else None)
