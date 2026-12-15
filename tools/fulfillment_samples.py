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
