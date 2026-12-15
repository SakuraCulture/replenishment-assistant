"""Additional frozen input profiles for the daily UI validation. Synthetic only."""
import json
from decimal import Decimal
from pathlib import Path

import openpyxl
from daily_continuity_sample import fixture, digest


def lines(wh, profile, index):
    sku = '0001' if wh=='河北仓' else '0002'
    if profile in ('hundred','hundred-admitted'):
        yield from ((sku+str(i).zfill(4), 5, '2.00') for i in range(100))
    elif profile=='latency-v2' and wh=='山东仓' and index in (0,2):
        sku += str(index)
        n,q,money=(193,1379,'4582.32') if not index else (251,2153,'6353.06')
        # Most items have the same price, a single one-unit line carries the residual cents.
        price = Decimal('3.32') if not index else Decimal('2.95')
        units,extra=divmod(q-1,n-1)
        for i in range(n-1):
            yield sku+str(i).zfill(4),units+int(i<extra),str(price)
        yield sku+str(n-1).zfill(4),1,str(Decimal(money)-(q-1)*price)
    elif profile=='independent':
        yield sku+str(index+1).zfill(4),12+index%11+(3 if wh=='山东仓' else 0),'2.00'
    elif profile=='connected':
        rows=[(('1',8),),(('1',6),('2',3)),(('2',4),('3',3)),(('3',7),),(('4',7),)]
        for code,qty in rows[index] if wh=='河北仓' else [(str(index+1),6)]:
            yield sku+code,qty,'2.00'
    elif profile=='progress':
        yield sku+'A',600,'5.00'
        yield sku+'B',400,'5.00'
    else:
        yield sku,12+index%11+(3 if wh=='山东仓' else 0),'2.00'


def extended(path:Path,count,profile):
    fixture(path,count)
    data=json.loads((path/'frozen.json').read_text('utf8'))
    data['profile']=profile
    stock={}
    for n in range(count):
        code=f'QA87{n+1:03d}'
        file=path/'sales'/(code+'.xlsx')
        book=openpyxl.load_workbook(file)
        sh=book.active
        sh.delete_rows(2,sh.max_row)
        for wh in ('河北仓','山东仓'):
            order=data['orders'].get(code+'|'+wh)
            if not order:continue
            detail={}
            for sku,q,price in lines(wh,profile,n):
                assert Decimal(price)>0
                detail[sku]=dict(qty=q,price=price,amount=str(Decimal(price)*q))
                stock.setdefault(wh,{})[sku]=price
                sh.append([order['name'],code,sku,'合成商品'+sku,'件',5,35,150,2,0,0,'正常'])
            quantity=sum(r['qty'] for r in detail.values())
            order.update(sku=next(iter(detail)),lines=detail,allocated=quantity,requested=quantity,
                         amount=str(sum(Decimal(r['amount']) for r in detail.values())))
        book.save(file)
        book.close()
    if profile=='connected':
        item=data['orders']['QA87002|河北仓']
        item.update(allocated=5,amount='10.00')
        item['lines']['00011']['allocated']=2
    # A new finance-only item must be known in the supplying warehouse.
    # It has no sales row and no allocation or original order line.
    if profile=='hundred-admitted':
        stock['山东仓']['99000001']='3.00'
    for wh,source in stock.items():
        file=path/'catalogs'/(wh+'.xlsx')
        book=openpyxl.load_workbook(file)
        sh=book.active
        sh.delete_rows(2,sh.max_row)
        for sku,price in source.items():
            sh.append([sku,'测试',float(price),1,'启用',20000,'','合成商品'+sku])
        book.save(file)
        book.close()
    data['catalog_items']=stock
    data['hashes']={p.relative_to(path).as_posix():digest(p) for p in sorted(path.rglob('*.xlsx'))}
    (path/'frozen.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf8')


def verified_history(root):
    """Seed only a dated QA preview with the actual XLS producer and the test portal.

    This separate older day provides user-configured store/shop evidence for
    one-click. The subsequent daily calculation still starts on an empty day.
    """
    from contextlib import closing
    from datetime import date,timedelta
    import copy
    import os
    import sqlite3
    import test_lifecycle
    import test_archive_orders
    import work_repository as wr
    import normal_orders as no
    import jst_batches as batches
    import jst_auto_order as automatic
    from daily_continuity_fixture import Jst
    import warehouse_catalog as wc
    import purchases
    from aoxiang_directory import atomic_json
    from jst_one_click_fixture import WAREHOUSES
    assert Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()==(root/'settings').resolve()
    file=root/'qa-daily-87.json'
    spec=json.loads(file.read_text('utf8'))
    assert spec['synthetic'] is True and spec['live_platform'] is False
    sample=json.loads((root/'sample/frozen.json').read_text('utf8'))
    assert sample['profile']=='independent'
    work=wr.Repository(root/'settings')
    no.Repository(work)
    prefix=root/'qa-history'
    prefix.mkdir()
    _,_,template=test_archive_orders.seed(prefix)
    source=test_lifecycle.LifecycleTests()
    source.path=work.path
    source.root=prefix
    source.count=0
    previous=(date.fromisoformat(wr.today())-timedelta(days=1)).isoformat()
    with closing(work.connect()) as db,db:
        assert db.execute('SELECT count(*) FROM normal_orders').fetchone()[0]==0
        for i in range(sample['stores']):
            code='QA87'+str(i+1).zfill(3)
            obj=copy.deepcopy(template)
            oid='qa-profile-'+code
            business=obj['result']
            business.update(store=code,store_name='历史'+code)
            for row,wh in zip(business['rows'],WAREHOUSES):
                row['E']=next(iter(sample['catalog_items'][wh]))
            db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',(previous,code,'normal_model',oid,'BH-PREV-'+code+'-ZC',1))
            db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,no.fingerprint(business),wr.now(),no.encode(obj,db)))
        db.execute('INSERT INTO normal_work_revisions VALUES(?,?,?)',('frozen',previous,no.encode({'catalogs':{}},db)))
    source.heads=prior=[h for h in purchases.targets(work.path) if h['store']+'|'+h['warehouse'] in sample['orders']]
    assert len(prior)==len(sample['orders'])
    source.h=prior[0]
    rows=[{'补货单号':h['number'],'门店编码':h['store'],'供货仓':h['warehouse'],
           '商品编码':next(iter(sample['catalog_items'][h['warehouse']])),'门店确认数量':1} for h in prior]
    source.save('return',rows)
    source.save('operations',rows)
    plan=batches.preview_new(work.path,prior)
    result=batches.execute(work.path,plan)
    assert not result['errors'] and len(result['generated'])==len(prior),str(result)[:480]
    selected=[dict(head=p['head'],gid=p['gid']) for p in plan['payload']['plans']]
    tables=automatic.prepare(work.path,selected)
    assert not tables['failed'],str(tables['failed'])[:500]
    portal=Jst(root,'clean',sample['stores'],'exercise')
    with automatic.browser_session(portal,lambda _:None,None) as browser:
        checked=automatic.process(work.path,tables['ready'],browser,'preview')
    assert len(checked)==len(prior) and all(r['ok'] for r in checked),checked[:2]
    assert not portal.orders and all(c[0]=='order.preview' for c in portal.calls)
    history=prefix/'verified.json'
    atomic_json(history,dict(day=previous,calls=portal.calls,batch=result['batch_id'],ids=tables['ready']))
    atomic_json(file,{**spec,'prior_sha256':digest(history)})
