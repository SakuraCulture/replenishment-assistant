"""Synthetic signed documents, prior native previews and independent expected quantities."""
from contextlib import closing
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'src'), str(ROOT/'tests')]

import jst_auto_order as auto
import jst_auto_order_store as tasks
import jst_batches as batches
from jst_one_click_fixture import WAREHOUSES, SKUS
import jst_order_store as generations
import normal_orders as normal
import payment_shop_names as shops
import purchases
from test_archive_orders import seed
from test_jst_auto_order import CONTACT, Portal
from test_jst_one_click import OneClick
from test_lifecycle import LifecycleTests
import work_repository as wr
from verify_jst_one_click_exe import write

STORES = {'CXTCXQA18':'柴小囤便利超市（曹县店）', 'N':'改址店（合成）',
          'T':'常规店（合成）', 'Z':'范围对照店（合成）'}
QUANTITY = dict(zip(STORES, (4, 6, 8, 3)))
CHANGE = {'河北仓':'配送地址变更', '山东仓':'店铺映射变更'}


def make(case):
    case.mkdir()
    sample = LifecycleTests()
    sample.root = case
    sample.work, sample.repo, sample.payload = seed(case)
    sample.path = path = sample.work.path
    day = wr.today()
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    with closing(sample.work.connect()) as db, db:
        for code, name in STORES.items():
            p = deepcopy(sample.payload)
            p['result'].update(store=code, store_name=name)
            fingerprint = normal.fingerprint(p['result'])
            blob = normal.encode(p, db)
            for business in ([previous, day] if code in ('T','N') else [day]):
                oid = 'oid' if (code, business) == ('T', day) else code+'-'+business
                number = 'BH-'+business.replace('-', '')+'-'+code+'-ZC'
                if oid == 'oid':
                    db.execute('UPDATE normal_orders SET number=? WHERE oid=?',(number, oid))
                    db.execute('UPDATE normal_revisions SET digest=?,payload=? WHERE oid=?',(fingerprint, blob, oid))
                else:
                    db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',
                               (business, code, 'normal_model', oid, number, 1))
                    db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,fingerprint,wr.now(),blob))
    sample.heads = purchases.targets(path)
    sample.h, sample.count = sample.heads[0], 0
    old = [h for h in sample.heads if h['day']==previous]
    selected = [h for h in sample.heads if h['day']==day]
    assert len(selected)==8 and len(old)==4
    for stage in ('return', 'operations'):
        sample.save(stage, [{'补货单号':h['number'], '门店编码':h['store'], '供货仓':h['warehouse'],
                             '商品编码':SKUS[h['warehouse']], '门店确认数量':QUANTITY[h['store']]}
                            for h in sample.heads])

    def save_names(patches):
        with closing(wr.read_connection(path)) as db:
            values = shops.records(db)
        shops.save(path, shops.prepare({'names':STORES, 'records':values}, patches))

    save_names([dict(store=c, warehouse=w, value=c+' · '+w+'合成店铺') for c in STORES for w in WAREHOUSES])
    for c in STORES:
        for w in WAREHOUSES:
            auto.save_profile(path,c,w,dict(CONTACT,recipient=c+'合成收货人',
                              address='' if (c,w)==('Z','山东仓') else c+'合成路1号'),None)
    from jst_one_click_fixture import Component
    scenario = OneClick()
    scenario.seed, scenario.path = sample, path
    scenario.component = Component(case/'fixture-seed')
    with scenario.sync_once(100):
        for w in WAREHOUSES:
            scenario.refresh(w)
    receipt = batches.execute(path, batches.preview_new(path, old))
    assert not receipt['errors'] and len(receipt['generated'])==4, receipt
    with closing(wr.read_connection(path)) as db:
        historical = [{'head':h, 'gid':generations.active(db,h)} for h in old]
        profile = tasks.profile(db,'N','河北仓')
    prepared = auto.prepare(path, historical)
    assert len(prepared['ready'])==4, prepared
    assert all(r['ok'] for r in auto.process(path, prepared['ready'], Portal(), 'preview'))
    auto.save_profile(path,'N','河北仓',dict(profile['values'], address='合成新路99号'),profile['version'])
    save_names([dict(store='N', warehouse='山东仓', value='N · 山东仓新店铺')])
    items = []
    for h in selected:
        code, wh = h['store'], h['warehouse']
        source = {'T':'历史已核', 'N':CHANGE[wh], 'CXTCXQA18':'首次下单',
                  'Z':'配送资料缺失' if wh=='山东仓' else '不勾选'}[code]
        items.append(dict(store=code, name=h['name'], warehouse=wh, number=h['number'], oid=h['oid'],
                          source=source, sku=SKUS[wh], price='2', qty=QUANTITY[code], revision=h['revision']))
    write(case/'synthetic.json',dict(case='jst-review', synthetic=True, live_platform=False, day=day,
                                     orders=items, stock={'河北仓':19, '山东仓':18}))
    return path, selected
