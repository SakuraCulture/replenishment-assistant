"""Post-snapshot, pre-paging filters for order reporting. No accounting rules."""
from __future__ import annotations

from analytics_stage_totals import STAGES, STAGE_LABELS, display_index, quantity
from joined_filter import Field, Plan, unpack, FilterError
from runtime_support import checkpoint

LEVELS={'store':('门店',1),'warehouse':('门店分仓',2),'order':('仓单',3)}
IDENTITY=(Field('day','业务日期','date'),Field('store','门店编码','code'),Field('store_name','门店名称'),
          Field('warehouse','供货仓','enum',choices=('山东仓','河北仓')),Field('order','补货单号','code'))
DETAIL=(*IDENTITY,Field('sku','商品编码','code'),Field('name','商品名称'),Field('unit','库存单位','enum'),
        Field('group','必采属性','enum',choices=('必采','非必采','属性待核')),Field('price','签发单价','money'),
        Field('category','计算分类组','enum'),Field('order_status','进度'),Field('scope','准入状态','enum',choices=('纳入','排除','待核')),
        Field('stock','签发时可用库存','number'),Field('inbound','签发时在途','number'),
        Field('payment_amount','付款实际行金额','money'),
        *(Field(s,title,'number') for s,title in zip(STAGES,STAGE_LABELS)))
TREND=(*DETAIL,Field('upstream_supplier','上游供应商'),Field('product_category','商品类目','enum'),
       Field('allocation','分配量','number'))


def group_fields(level):
    if level not in LEVELS:raise FilterError('请选择按门店、门店分仓或仓单汇总')
    prefix=LEVELS[level][0]+' · '
    return (*IDENTITY[1:2+LEVELS[level][1]],
            *(Field(kind+'_'+s,prefix+t[:-1]+label,typ)
              for kind,label,typ in (('quantity','已知量','number'),('skus','正量款数','number'),
                                     ('value','已知货值','money'),('missing','数量待核款数','number'),
                                     ('missing_value','金额待核款数','number'))
              for s,t in zip(STAGES,STAGE_LABELS)))


def line(r,needed):
    out={k:r.get(k) for k in needed}
    for s in needed.intersection((*STAGES,'allocation')):out[s]=quantity(r,s)
    for field,letter in (('stock','K'),('inbound','L')):
        if field in needed:out[field]=r['observations'].get(letter)
    return out


def plans(spec):
    payload=spec.get('joined_filter',{})
    if not isinstance(payload,dict) or set(payload)-{'detail','level','summary'}:
        raise FilterError('分析组合条件格式有误，请重新选择')
    level=payload.get('level','order')
    fields=group_fields(level)
    return (Plan(DETAIL,unpack(payload['detail']),as_of=spec['to']) if payload.get('detail') else None,
            Plan(fields,unpack(payload['summary']),as_of=spec['to']) if payload.get('summary') else None,level)


def key(r):
    return r['store'],r['warehouse'],r['order']


def project(report,cancel=None,anchor=None):
    """The original digest covers ALL facts.

    Loading an existing overview's details cannot recalculate a store minimum
    using only the orders clicked for drill-down or the page being exported.
    """
    detail,summary,level=plans(report['query'])
    depth=LEVELS[level][1]
    rows=report['rows']
    if anchor is not None:
        if anchor['query'].get('joined_filter')!=report['query'].get('joined_filter'):
            raise FilterError('展开依据已不同，请重新查询')
        basis={(*key(r),r['sku']) for r in anchor['rows']}
        rows=[r for r in rows if (*key(r),r['sku']) in basis]
    else:
        if detail:
            chosen=detail.select(((i,line(row,detail.used)) for i,row in enumerate(rows)),
                                 checkpoint=lambda:checkpoint(cancel))
            report['joined_detail']=chosen
            rows=[rows[i] for i in chosen.hits]
        if summary:
            index=display_index(rows,cancel)
            seen={}
            for r in rows:
                k=key(r)[:depth]
                if k in seen:continue
                totals=index[k]['ALL']
                datum={f.key:r.get(f.key) for f in IDENTITY}
                for field in summary.used-datum.keys():
                    kind,s=field.rsplit('_',1)
                    datum[field]=getattr(totals,kind)[STAGES.index(s)]
                seen[k]=datum
            chosen=summary.select(seen.items(),checkpoint=lambda:checkpoint(cancel))
            report['joined_summary']=chosen
            allow=set(chosen.hits)
            rows=[r for r in rows if key(r)[:depth] in allow]
    numbers={r['order'] for r in rows}
    report['basis_heads']=report['heads']
    report['heads']=[r for r in report['heads'] if r['number'] in numbers]
    report['payments']=[r for r in report['payments'] if r['order'] in numbers]
    report['identifiers']=[r for r in report['identifiers'] if r['order'] in numbers]
    report['rows']=rows


def trend_rows(rows,options):
    if not options.get('joined_trend'):return rows
    plan=Plan(TREND,unpack(options['joined_trend']),as_of=options.get('joined_date'))
    return [r for r in rows if plan.test(line(r,plan.used)) is True]
