"""One financial document per active warehouse order. Goods never select the order."""
from io_stages import timed
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256

import jst_auto_order_store as orders
import jst_fulfillment as jst
import lifecycle_facts as lifecycle
import lifecycle_rules as rules
import work_repository as wr
from finance_files import IDENTITY
from payment_facts import RULE
from runtime_support import checkpoint


@timed
def candidates(db, rows, cancel=None):
    """Filter indexed identity columns first. Never deserialize every historical workbook."""
    if not orders.exists(db):
        return {}
    wanted={field:{row['identity'][field] for row in rows if row['identity'][field]}
            for field in ('online','internal','number')}
    result={}
    # No restriction to the visible list here. A UI selection cannot resolve
    # an ambiguous internal ID shared by two different warehouses.
    for online, internal, wh, oid, data, shop, shop_id in db.execute("""
        SELECT online,internal,warehouse,oid,json_extract(payload,'$.head'),json_extract(payload,'$.shop.name'),
               json_extract(proof,'$.binding.shop_id') FROM jst_auto_orders"""):
        checkpoint(cancel)
        head=wr.loads(data)
        if online not in wanted['online'] and internal not in wanted['internal'] and head['number'] not in wanted['number']:
            continue
        result[online]=dict(online=online, internal=internal, warehouse=wh, shop=shop, shop_id=shop_id,
                            number=head['number'], store=head['store'], revision=str(head['revision']), head=head)
    return result


@timed
def classify(db, rows, heads=None, cancel=None):
    targets=candidates(db,rows,cancel)
    index=defaultdict(set)
    for online,candidate in targets.items():
        for field in IDENTITY:
            if candidate.get(field):
                index[field,str(candidate[field])].add(online)
    requested=None if heads is None else {(h['oid'],h['warehouse']):h for h in heads}
    import archive_orders
    visibility=archive_orders.states(db)
    affected=set()
    groups=defaultdict(list)
    rejected={}
    for row in rows:
        checkpoint(cancel)
        values=row['identity']
        primary=[index[field,values[field]] for field in ('internal','online','number') if values[field]]
        possible=set.union(*primary)
        matched=set.intersection(*primary)
        for field in IDENTITY:
            if values[field]:
                matched.intersection_update(index[field,values[field]])
        if len(matched)!=1:
            options=sorted({targets[k]['number'] for k in possible})
            hint=('对应多张仓单，请补齐供货仓、店铺或单号' if len(matched)>1 else
                  '订单标识、供货仓或店铺不一致' if possible else '未找到原仓单，请核实订单号及回绑状态')
            rejected.setdefault(tuple(values.items()),dict(why=hint,candidates=options,identity=values,rows=[]))['rows'].append(row)
            # A conflicting row may belong to an otherwise valid document.
            # Never treat it as an omitted SKU in that document.
            affected.update(matched or possible)
            continue
        online, = matched
        groups[online].append(row)
    result=[]
    for online,lines in groups.items():
        item=targets[online]
        h=item['head']
        key=(h['oid'],h['warehouse'])
        # Generation heads omit the archive token. The UI supplies the
        # visibility of the current warehouse, checked again at commit.
        h=dict(h,visibility_token=visibility.get(key,{}).get('token',0))
        issue=''
        if requested is not None and key not in requested:
            issue='不在本次勾选仓单范围，请另行核对'
        elif requested is not None:
            selected=requested[key]
            if (any(selected.get(k,h.get(k))!=h.get(k) for k in ('revision','digest','number','execution_epoch','visibility_token'))
                    or selected.get('gid') and selected['gid']!=orders.read(db,online)['gid']):
                issue='勾选后签发版本已变化，请刷新原仓单'
        if online in affected:
            issue='文件中另有身份不一致的商品行，不能把它当作未付款'
        result.append(dict(target=item,head=h,online=online,lines=lines,issue=issue,
                           outside=bool(requested is not None and key not in requested)))
    for group in rejected.values():
        label=' / '.join(v for k,v in group['identity'].items() if k in ('internal','online','number') and v)
        result.append(dict(online='',head={},lines=group['rows'],label=label,issue=group['why'],
                           candidates=group['candidates']))
    return result


def current_head(db,order):
    import archive_orders
    h=order['payload']['head']
    key=h['oid'],h['warehouse']
    state=archive_orders.states(db,oid=key[0],warehouse=key[1]).get(key,{})
    return dict(h,visibility_token=state.get('token',0))


def identity(db,online):
    order=jst._order(db,online,check_current_basis=True)
    if not order.get('_daily'):
        raise ValueError('仅办理普通日常补货仓单，其余请从原作业核对')
    if order['stage'] not in ('IMPORTED','AUDITED','AUDIT_UNKNOWN'):
        raise ValueError('原单状态待核，请从聚水潭原单核对')
    return order


def basis(order):
    return {k:order[k] for k in ('online','internal','gid','digest')}


def _unique(rows,key,label):
    values={r.get(key) for r in rows if r.get(key) not in (None,'')}
    if len(values)>1:
        raise ValueError('同一仓单出现多个'+label+'，不自动拼单')
    return next(iter(values),None)


def _line(order,r):
    h=order['payload']['head']
    ref=dict(zip(('内部订单号','线上订单号','店铺名称'),
                 (r['identity']['internal'],r['identity']['online'],r['identity']['shop'])))
    return dict(sku=r['sku'],name=r['name'],signed_number=h['number'],revision=h['revision'],store=h['store'],
                warehouse=h['warehouse'],document_number=r['document'] or order['internal'], document_date=r['date'] or None,
                quantity=r['quantity'],base_quantity=r['quantity'],unit='库存单位',factor=None,conversion_basis=None,
                amount=r['amount'],currency='CNY',note=r['note'],raw_headers=r['headers'],raw_values=r['cells'],
                quantity_origin='value' if Decimal(r['quantity']) else 'zero',
                sources=[dict(sha=r['file']['sha'],file=r['file']['name'],sheet=r['sheet'],row=r['line'])],
                adapter='finance',source_order=ref)


def _price(qty,amount):
    return format(Decimal(amount)/Decimal(qty),'f') if qty and Decimal(qty) and amount is not None else None


def summarize(item,order,actual):
    rows=item['lines']
    if any(r.get('error') for r in rows):
        bad=next(r for r in rows if r.get('error'))
        raise ValueError(f"{bad['sheet']} 第 {bad['line']} 行 · {bad.get('sku','')} · {bad['error']}")
    if len({r['file']['sha'] for r in rows})!=1 or len({r['sheet'] for r in rows})!=1:
        raise ValueError('同一仓单跨文件或工作表，需核实完整单据，不能自动拼单')
    if len(rows)!=len({r['sku'] for r in rows}):
        raise ValueError('同一付款单含重复商品，请核对整单后重新导入')
    count=_unique(rows,'count','明细行数')
    if count is not None and Decimal(count)!=len(rows):
        raise ValueError('明细行数与声明不符，文件可能未读全')
    _unique(rows,'document','付款单号')
    _unique(rows,'date','付款日期')
    goods=sum((Decimal(r['amount'] or '0') for r in rows),Decimal(0))
    freight=_unique(rows,'freight','整单运费')
    total=_unique(rows,'total','整单应付')
    if freight is None and total is not None:
        if Decimal(total)!=goods:
            raise ValueError('商品合计与应付不同，需核实并填写运费')
        freight='0'
    payable=goods+Decimal(freight or '0')
    if total is not None and Decimal(total)!=payable:
        raise ValueError('商品金额与运费合计不等于整单应付，请核对原件')
    lines=[_line(order,r) for r in rows]
    paid={r['sku']:r for r in lines}
    reference={}
    if actual and not actual['payload']['pending']:
        origin='聚水潭实际下单'
        for r in actual['payload']['rows']:
            reference[r['sku']]=(r['base_quantity'],r.get('price'),r.get('amount'),r.get('name'))
    else:
        origin='本轮分配（平台明细未留存）'
        for sku,qty,price in order['payload']['lines']:
            reference[sku]=(qty,price,None if price is None else format(Decimal(qty)*Decimal(price),'f'),'')
    diffs=[]
    details=[]
    for sku in dict.fromkeys([*reference,*paid]):
        before,price,amount,title=reference.get(sku,(None,None,None,''))
        row=paid.get(sku)
        qty=row['base_quantity'] if row else '0'
        money=row['amount'] if row else None
        new_price=_price(qty,money)
        reasons=[]
        if not row:reasons.append('完整单据缺行，未付款')
        elif not Decimal(qty):reasons.append('明确填0，未付款')
        elif before is None:reasons.append('新增商品')
        else:
            if Decimal(qty)!=Decimal(before):
                reasons.append('增量' if Decimal(qty)>Decimal(before) else '减量')
            if price is not None and new_price is not None and Decimal(price)*Decimal(qty)!=Decimal(money):
                reasons.append('调价')
        delta=None if amount is None else format(Decimal(money or '0')-Decimal(amount),'.2f')
        entry=dict(sku=sku,name=(row or {}).get('name') or title,original=before,price=price,amount=amount,
                   qty=qty,paid=money,unit_price=new_price,delta=delta,reasons=reasons)
        details.append(entry)
        if reasons:diffs.append(entry)
    # Prices are derived from the actual payable lines. Identical named files,
    # row reordering and decimal formatting do not affect the business version.
    comparable=sorted((r['sku'],format(Decimal(r['base_quantity']).normalize(),'f'),
                       format(Decimal(r['amount'] or '0'),'.2f')) for r in lines if Decimal(r['base_quantity']))
    signature=sha256(wr.dumps([basis(order),comparable,format(payable,'.2f')]).encode()).hexdigest()
    doc=dict(rule=RULE,identity=basis(order),compare_to=origin,actual_version=rules.basis_token(actual),
             goods=format(goods,'.2f'),freight=format(Decimal(freight or 0),'.2f'),fee_unlisted=freight is None,
             payable=format(payable,'.2f'),signature=signature,differences=diffs,
             quantity=format(sum(Decimal(r['quantity']) for r in rows),'f'))
    item.update(finance=doc,details=details,raw_rows=lines)
    return doc
