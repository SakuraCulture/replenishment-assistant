"""Isolated 30-store dual-warehouse layout and scope fixture for the purchase EXE smoke."""
from contextlib import closing
import copy
import json
import sqlite3


def seed_batches(root):
    from test_archive_orders import seed
    import normal_orders as no
    import work_repository as wr
    import lifecycle_io as io
    import order_lifecycle as lc
    import openpyxl
    import purchases
    from aoxiang_workflows import Workflows
    from aoxiang_rebuild_review import review_selection

    root.mkdir(exist_ok=False)
    work, _, sample = seed(root)
    with closing(work.connect()) as db, db:
        for n in range(30):
            model = copy.deepcopy(sample)
            store = f'QA{n+1:03d}'
            name = f'隔离测试店（{n+1:02d}店）'
            model['result'].update(store=store, store_name=name)
            db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',
                       (wr.today(), store, 'normal_model', store, f'BH-20261215-{store}-ZC', 1))
            db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',
                       (store, 1, no.fingerprint(model['result']), wr.now(), no.encode(model,db)))
    heads = sorted([h for h in purchases.targets(work.path) if h['store'].startswith('QA')],
                   key=lambda h:(h['store'],h['warehouse']))
    assert len(heads) == 60
    for stage in ('return', 'payment'):
        book = openpyxl.Workbook()
        sheet = book.active
        fields = io.fields(stage)
        sheet.append(fields)
        for n, h in enumerate(heads):
            if stage == 'payment' and n % 6 == 4:
                continue
            sku = '0001' if h['warehouse']=='河北仓' else '0002'
            values = {'补货单号':h['number'], '签发修订':1, '门店编码':h['store'], '供货仓':h['warehouse'],
                      '商品编码':sku, '商品名称':'合成商品', '数量单位':'库存单位',
                      io.QUANTITIES[stage]:6, io.DOCNUM[stage]:f'SYN-{stage}-{n}',
                      '实际金额':12, '币种':'CNY'}
            sheet.append([values.get(k) for k in fields])
        file = root/(stage+'.xlsx')
        book.save(file)
        book.close()
        info = io.inspect([file])[0]
        tab = info['sheets'][0]
        scan = io.scan(stage, [{**info,**tab,'mapping':{h:i for i,h in enumerate(tab['headers'])}}])
        available = lc.available(work.path, scan)
        bindings = {lc.binding_key(r):lc.matching(r,available)[0] for r in scan['rows']}
        lc.commit(work.path, lc.prepare(work.path, scan, bindings))

    store = Workflows(root/'settings/aoxiang',business_path=work.path)
    entries, evidence = [], []
    for n,h in enumerate(heads):
        pos, pid = n % 6, f'QA-LOCAL-{n:03d}'
        receipt = {'taskId':f'QA-TASK-{n:03d}'} if pos in (1,2) else {}
        binding = {'orderId':f'PO-QA-{n:03d}'} if pos==1 else {}
        error = {'code':'PURCHASE_TEMPLATE_STALE', 'message':'采购模板获取记录已变化，请重新获取并预览'}
        state = 'BOUND' if pos==1 else 'ACCEPTED' if pos==2 else 'FAILED_PRECHECK'
        obs = {'uploadAttempted':bool(receipt), 'state':state, **receipt, **binding}
        if pos!=5:
            ledger = dict(id=pid, state=state, uploadAttempted=bool(receipt),
                          intent={'basis':h}, receipt=receipt, binding=binding, error=error if not receipt else None)
            evidence.append((pid, json.dumps(ledger, ensure_ascii=False)))
        else:
            obs, error = {}, {'code':'SUBMISSION_UNKNOWN'}
        entries.append(dict(head=h, key=h['number'], package={'id':pid},
                            summary={'quantity':'6','amount':'12.00','sku_count':1},
                            purchase_observation=obs, state=state if receipt else 'REVIEW',
                            result={'binding':binding}, error=None if receipt else error))
    path = store.folder/'component-state/state.sqlite'
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('CREATE TABLE purchase_creates(id TEXT PRIMARY KEY, payload TEXT)')
        db.executemany('INSERT INTO purchase_creates VALUES(?,?)',evidence)
    with store.db(True) as db:
        job = store._new(db,'upload',entries)
        for item, entry in zip(job['items'], entries):
            item.update(entry)
        job['state'] = 'COMPLETED_WITH_ERRORS'
        job = store._save(db,job,'OFFLINE_FIXTURE')
    expected = ['可更新','已有采购单','待核原采购','可更新','付款待核','待核原采购'] * 10
    rows = review_selection(store, work.path, job['id'], job['sequence'], [i['key'] for i in entries])
    assert [i.decision for i in rows] == expected, [(r.decision, r.reason) for r in rows[:6]]
    return {'batch':job['id'], 'states':expected, 'keys':[i['key'] for i in entries]}
