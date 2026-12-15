"""Read only the exact saved revision. No fetches, current catalogue joins or recomputation."""
from joined_filter import Field
from joined_filter_ui import FilterBar
from joined_fields import cell_value


def records(name, owner, layout, table, fields, refresh):
    model = table.model()
    def kind(key, value_type):
        if key in ('sku','barcode'): return 'code'
        if key in ('category','type','warehouse','unit','qualified'): return 'enum'
        return 'number' if value_type == 'delta' else value_type
    specs = tuple(Field(k,t,kind(k,dtype),column=i)
                  for i,(k,t,_,dtype) in enumerate(fields))
    def project(i):
        row=model.rows[i]
        return {f.key:cell_value(f,row.get(f.key)) for f in specs if f.key in bar.plan.used}
    bar=FilterBar('trace.'+name,specs,owner,table=table,scope_note='本修订留存快照 · 只读',compact=True,
                  choices=lambda k:{str(x[k]) for x in model.rows if x.get(k) is not None})
    bar.indices=lambda candidates:bar.match(candidates,project)
    bar.changed.connect(refresh)
    layout.addWidget(bar)
    return bar

def archive(host, parent, layout):
    bar=FilterBar('trace.archive',(
        Field('day','业务日期','date',column=1), Field('name','门店名称',column=2),
        Field('store','门店编码','code'), Field('warehouse','仓','enum',column=3),
        Field('number','补货单号','code',column=4), Field('revision','原修订','number'),
        Field('amount','签发金额','money','元',column=6), Field('saved','确认时间',column=7),
        Field('source_status','原文件状态','enum',column=8)),
        parent, table=host.archive_table, scope_note='本次查询内 · 导出按全部勾选',compact=True,
        choices=lambda k:{r.get(k) for r in host.archive_all if r.get(k)})
    layout.insertWidget(layout.indexOf(host.archive_table),bar)
    bar.changed.connect(lambda:refine(host))
    return bar


def refine(host,*,render=True):
    from archive_batch import key
    if not hasattr(host,'archive_base'): return
    indices=[i for i,m in enumerate(host.archive_base) if m]
    def fact(i):
        row=host.archive_all[i]
        return dict(row,amount=row['summary'].get('amount'))
    hits=set(host.archive_joined.match(indices,fact))
    host.archive_visible_keys={key(host.archive_all[i]) for i in hits}
    host.archive_matches=[i in hits for i in range(len(host.archive_all))]
    host.archive_page=0
    if render:host.render_archive_page()
