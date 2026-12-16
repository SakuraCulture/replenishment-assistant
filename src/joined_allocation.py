"""Read allocation summaries only. An unavailable or historical value must not become zero."""
from joined_filter import Field
from joined_filter_ui import FilterBar
from jst_results import aggregate, key


def exposed(record):
    head=record['head']
    old=bool(record.get('hold_token'))
    row=dict(name=' '.join(v for v in (head.get('name'),head.get('store'),head['number']) if v),
             shop=head.get('store'),number=head['number'],warehouse=head['warehouse'],
             state=record['reason'],batch=record.get('batch_id'),last_export=record.get('last_export'),
             generated=bool(record.get('gid')),linked=bool(record.get('auto_internal')),
             exportable=record['state']=='ready',old=old)
    if not old and record.get('projection'):
        m=aggregate([record])
        row.update(pending=m['unknown'],unallocated=m['unallocated'],reduced_sku=m['reduced_sku'])
        if not m['unknown']:
            row.update(demand=m['demand'],allocated=m['allocated'],reduced=m['reduced'],
                       rate=m['rate']*100 if m['rate'] is not None else None)
        if not m['quantity_missing'] and m['quantities'] is not None:
            row['requested'],row['supplied']=m['quantities']
    return row


def attach(page,layout):
    definitions=(
        ('name','门店或仓单','text'),('state','执行状态及原因','text'),('demand','需求货值','money'),
        ('allocated','分配货值','money'),('reduced','减少金额','money'),('reduced_sku','减量款数','number'),
        ('last_export','最近导出','text'),('batch','分配批次','code'),('rate','金额满足率 %','number'),
        ('unallocated','未安排款数','number'),('linked','已关联聚水潭内部单','flag'),
        ('shop','门店编码','code'),('number','补货单号','code'),('warehouse','供货仓','enum'),
        ('pending','金额待核款数','number'),('old','旧分配受保护','flag'),('generated','已生成','flag'),
        ('exportable','可导出','flag'),('requested','需求数量','number'),('supplied','已分配数量','number'))
    fields=tuple(Field(k,t,f,column=i if i<11 else None,choices=('山东仓','河北仓') if k=='warehouse' else ())
                 for i,(k,t,f) in enumerate(definitions))
    bar=FilterBar('orders.allocation',fields,page,table=page.table,compact=True,
                  pins=('warehouse','reduced_sku','pending'),scope_note='查仓单 · 旧分配不计本次数值 · 保留筛选外勾选')
    bar.changed.connect(page.filter_changed)
    page.joined=bar
    layout.addWidget(bar)


def filtered(page,rows):
    if not getattr(page,'joined',None):return rows
    return page.joined.match(rows,exposed,lambda record:key(record['head']))
