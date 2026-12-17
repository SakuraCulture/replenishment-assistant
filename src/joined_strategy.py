"""Projection-only strategy filters. No mutation of jobs, policies or projections."""
from __future__ import annotations
from decimal import Decimal
from dataclasses import replace

from joined_filter import Field, Group, Plan, FilterError
from joined_filter_ui import Surfaces
from joined_fields import columns
from strategy_tables import title, product, SUMMARY, METRICS, DETAIL, FACTS


def strategy_fields(name,local_axis=0):
    from strategy_projection import HEADERS,LOCAL
    if name in ('1','2'):
        store=name=='1'
        return (Field('name','门店名称' if store else '商品名称',column=0),
                Field('code','门店编码' if store else '商品编码','code',column=1),
                *(Field(k,label,'money' if k in ('cost','saving','net','gap_cost','target','ceiling','cover_before','cover_after','cover_add','cover_cut','cover_value')
                        else 'number',column=i) for i,(label,k) in enumerate(zip(SUMMARY,METRICS),2)))
    if name=='3':
        original=('shop_name','product','sku','old','new',*FACTS,'context','pending')
        order=(*original[:2],'minimum','maximum','cost','old','new','sku',*original[5:20],*original[21:])
        labels=dict(zip(original,DETAIL),minimum='拟定下限',maximum='拟定上限')
        fields=[Field('store','门店编码','code')]
        for i,k in enumerate(order):
            dtype=('code' if k in ('sku','revision') else 'date' if k=='date' else
                   'enum' if k=='wh' else 'text' if k in ('shop_name','product','old','new','why_price','context','pending','inbound','risk','source','step_basis')
                   else 'money' if k in ('price','cost','saving','target','ceiling','gap_cost','sale','cover_value') else 'number')
            fields.append(Field(k,labels[k],dtype,column=i))
        return tuple(fields)
    local=name.startswith('local')
    by_col={i:c+1 for c,i in enumerate(LOCAL if local else range(len(HEADERS)))}
    spec=[('shop_name','门店名称','text',None), ('product','商品名称','text',None),
          ('store','门店编码','code',19), ('sku','商品编码','code',None if local and local_axis else 1),
          ('title','店品','text',0), ('old_low','原下限','number',3), ('old_high','原上限','number',4),
          ('minimum','新下限','number',5),('maximum','新上限','number',6),('issue','待核或修正','text',7),
          ('position','库存位置','number',9),('transit','有效在途','number',10),('gap','理论缺口','number',11),
          ('cost','预计增购金额','money',12),('reason','经营原因','text',14),
          ('start','生效日','date',15), ('end','截止日','date',16),('operation','操作','enum',17),
          ('source','源行','number',18),('month','月销','number',20),('available','可用库存','number',21),
          ('wh','供货仓','enum',None),('changed','待改','flag',None),
          ('step','出库步长','number',22),('old_cover','原保障量','number',23),('cover','拟保障量','number',24),
          ('cover_delta','保障量变化','number',25),('cover_value','保障货值变化','money',26),
          ('risk','保障说明','text',27),('missed','仍差下限','number',28),('fact_source','资料来源','enum',29),
          ('proposal_change','建议量变化','number',30)]
    if local and local_axis: spec.append(('local_store','局部门店编码','code',1))
    return tuple(Field(k,label,kind,column=by_col.get(pos)) for k,label,kind,pos in spec)


def configure_filter(editor):
    name=editor.where()
    axis=editor.drill[0] if editor.drill else 0
    if name=='local': name+=str(axis)
    def refresh():
        editor.change_filter(restore=True)
    if not hasattr(editor,'joined'):
        editor.joined=Surfaces(editor,editor.body,'strategy.edit',refresh)
        editor.joined.at=editor.body.indexOf(editor.stack)
    caption={0:'当前配置店品 · 批改按筛选内勾选，保存另核范围',
             1:'按门店合计 · 全局测算，缺价单列',2:'按商品合计 · 全局测算，缺价单列',
             3:'单店单款影响 · 仅在可编辑的原范围改量'}[editor._view]
    pins=('cost','gap') if editor._view else ('minimum','cost')
    create=name not in editor.joined.bars
    if create:
        fields=strategy_fields(name,axis)
    else: fields=editor.joined.bars[name].fields
    bar=editor.joined.show(name,fields,editor.matrix if editor._view else editor.table,
                           caption,pins=pins,as_of=editor.j.day)
    if create and (saved:=editor.j.context.get('filter_v2',{}).get(name)):
        from joined_filter import unpack
        try:
            tree=unpack(saved)
            bar.plan=bar.compile(tree)
            bar.session.applied=tree
        except (ValueError,TypeError,KeyError):
            bar.note('原组合含失效条件，已保留原定义。请重新核对筛选范围。')
            bar.invalid_tree=saved
        bar.update_strip()
    return bar


def edit_facts(editor,n,details):
    from product_strategies import active_range
    j=editor.j
    s,k,_=editor.index[n]
    row=j.row(n)
    detail=details.get((s,k),{})
    store_name=title(editor.owner.stores,s)
    sku_name=product(editor.catalog,k)
    result=dict(detail,store=s,sku=k,shop_name=store_name,product=sku_name,local_store=s,
                title=store_name+' / '+sku_name,source=n,minimum=row.get('minimum'),maximum=row.get('maximum'),
                fact_source=detail.get('source'),
                proposal_change=detail['proposed']-detail['original'] if 'proposed' in detail else None,
                issue=editor.issues.get(n),operation=row.get('operation',j.kind),start=row.get('start',j.start),
                end=row.get('end',j.end),reason=row.get('reason',j.reason),changed=j.dirty(n))
    if editor.joined.active.plan.used.intersection(('old_low','old_high')):
        original=j.original(n)
        base=j.basis.get((s,k),())
        result['old_low'],result['old_high']=((original.get('minimum'),original.get('maximum'))
            if original else active_range(base,j.day) if base else (None,None))
    return result


def summary_facts(editor,mode,key,values):
    if mode in (0,1):
        name=title(editor.owner.stores,key) if not mode else product(editor.catalog,key)
        return dict(values,name=name,code=key)
    s,k=key
    lo,hi=editor.proposed(key)
    from product_strategies import range_text
    return dict(values,shop_name=title(editor.owner.stores,s),store=s,product=product(editor.catalog,k),
                sku=k,minimum=lo,maximum=hi,context=('同源模型对照' if 'original' in values else '仅理论测算'),
                old=range_text(*values['old']),new=range_text(*values['new']))


def management_filter(owner,heads,keys,values,axis):
    mark=int(owner.mode!=2)+int(bool(axis))
    name=str(owner.mode)
    mapping={}
    for index,title_text in enumerate(heads,mark):
        if title_text in ('可用库存','有效在途','库存位置','保障缺口','超上限','版本'):
            mapping[index]=Field('metric'+title_text,title_text,'number')
        elif title_text in ('临时规则','冲突'):
            mapping[index]=Field('state'+title_text,title_text,'enum')
        elif title_text in ('创建时间','更新时间','生效日','截止日'):
            mapping[index]=Field('date'+title_text,title_text,'date')
    fields=columns(heads,offset=mark,mapping=mapping)
    bar=owner.joined.show(name,fields,owner.table,
                          '按当前有效店品筛选' if owner.mode==0 else '按原策略及其版本筛选',
                          detail=owner.side,as_of=owner.day)
    # Group display changes column offsets, not field identities.
    if fields!=bar.fields:
        bar.fields=fields
        bar.by_key={f.key:f for f in fields}
        bar.heads[0].pairs={f.column:f.key for f in fields}
        bar.update_strip()
    return bar.match_cells(keys,values,lambda k:k,offset=mark)
