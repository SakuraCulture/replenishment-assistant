"""Business-level expressions inside the existing snapshot boundary.

Each predicate is bound once per query/connection. Neither business values nor
user-entered field names are SQL. Computed expressions below are a closed list.
"""
from __future__ import annotations

import json
import re

from joined_filter import Field,Plan,Rule,FilterError,unpack,walk

SITES=('山东仓','河北仓')
NOTE='原档未区分空值与缺列时按资料待核'
COMMON=(
    Field('day','观测日期','date'),Field('sku','商品编码','code'),Field('name','商品名称'),
    Field('stock','可用库存','number'),Field('supplier','供应商名称','text',aliases='上游供货商'),
    Field('category','商品分类','enum',aliases='类目'),Field('bad','指标待核','flag'),
)
STORES=(*COMMON,
    Field('store','门店编码','code'),Field('shop','门店名称'),
    Field('warehouse','供货仓','enum',choices=(*SITES,'地采')),
    Field('source','供货来源','enum',choices=('中心仓','地采')),
    Field('mandatory','必采属性','flag',aliases='必卖'),Field('product_status','仓商品状态','enum'),
    Field('replen_status','翱象补货状态','enum'),Field('inbound_status','在途情况','enum'),
    Field('inbound','在途数量','number'),Field('month','月销量','number'),
    Field('tag_status','标签依据','enum',choices=('标签已取得','标签待核')),
    Field('tags','虚拟分类','tags'),Field('retired','淘汰品','flag'),Field('assessment','淘便考核','flag'),
    Field('zero','有销缺货','flag'),Field('eligible','有销','flag'))
WAREHOUSES=(*COMMON,
    Field('warehouse','供货仓','enum',choices=SITES),Field('supplier_code','供应商编码','code'),
    Field('category1','一级分类','enum',hint=NOTE),Field('category2','二级分类','enum',hint=NOTE),
    Field('category3','三级分类','enum',hint=NOTE),Field('status','商品状态','enum'),
    Field('virtual_tags','虚拟分类','tags'),Field('product_tags','商品标签','tags'),
    Field('excluded','已剔除','flag'),Field('reason','剔除或待核原因'))
FACT_ONLY={'sku','name','stock','inbound','month','zero','eligible','bad'}


def compile_filter(query,warehouse=False):
    tree=unpack(query['joined_filter'])
    counts={}
    for _,node in walk(tree):
        if isinstance(node,Rule):
            counts.setdefault(node.key,set()).update(node.values)
    if any(len(v)>1000 for v in counts.values()):
        raise FilterError('缺货分析每个维度最多 1000 项，未截断，请拆分后查询')
    if len(json.dumps(query,ensure_ascii=False).encode('utf8'))>1024*1024:
        raise FilterError('缺货分析筛选内容超过 1 MiB，请精简后查询')
    return Plan(WAREHOUSES if warehouse else STORES,tree,as_of=query.get('joined_date') or query['end'])


def required_facts(query):
    return bool(query.get('joined_filter') and compile_filter(query).used.intersection(FACT_ONLY))


def statement(query, db, warehouse=False):
    if not query.get('joined_filter'):
        return '',()
    if db is None: raise ValueError('必须在本次分析连接内应用组合条件')
    from stockout_tags import tokens
    plan=compile_filter(query,warehouse)
    # Category and supplier text in older imports is empty for a missing
    # column as well as for a blank cell. Do not invent a confirmed absence.
    mapping={f.key:'f.'+f.key for f in plan.fields.values()}
    for k in ('category','category1','category2','category3','supplier','supplier_code','name','status','product_status'):
        if k in mapping:mapping[k]="nullif(f."+k+",'')"
    mapping.update(day='s.day',store='s.store',shop='s.name')
    if warehouse:
        mapping['warehouse']='s.warehouse'
        for key,label in (('virtual_tags','虚拟分类'),('product_tags','商品标签')):
            mapping[key]=("CASE WHEN instr(f.reason,'缺少字段')>0 AND instr(f.reason,'"+label+"')>0 "
                          "THEN NULL ELSE f."+key+" END")
    else:
        from stockout_metrics import DIMENSIONS
        mapping.update(warehouse=DIMENSIONS['warehouse'][0],tag_status=DIMENSIONS['tag_status'][0],
                       source="CASE f.source WHEN 'center' THEN '中心仓' WHEN 'local' THEN '地采' END",
                       zero='CASE WHEN NOT f.bad THEN f.zero END',
                       eligible='CASE WHEN NOT f.bad THEN f.eligible END')
    for _,node in walk(plan.tree):
        if isinstance(node,Rule) and plan.fields[node.key].kind=='tags':
            check=plan.tests[node.uid]
            plan.tests[node.uid]=lambda raw,fn=check:fn(tokens(raw))
    sql,args=plan.sql(db,{key:key for key in plan.used})
    sql=re.sub(r'"([a-z0-9_]+)"',lambda m:'('+mapping[m[1]]+')',sql)
    return sql,args


def as_text(query,warehouse=False):
    if query.get('joined_filter'):
        return compile_filter(query,warehouse).describe()
    return ''

def counts(repo,query,*,warehouse=False,cancel=None):
    """Count matched and indeterminate product-days, separate from the weighted base."""
    basic={k:v for k,v in query.items() if k!='joined_filter'}
    if warehouse:
        import warehouse_stockout as service
        source=service.LINK
        weight='1'
    else:
        import stockout_metrics as service
        table=service.fact_source(service.validate(query))
        source=f' FROM {service.LINKS} JOIN {table} f ON f.snapshot=s.id '
        weight='1' if table=='facts' else 'f.rows'
    condition,args=service.where(basic)
    with repo.connect() as db:
        if cancel:db.set_progress_handler(lambda:int(cancel.is_set()),1000)
        sql,params=statement(query,db,warehouse)
        rows=dict(db.execute(f'SELECT ({sql}) matched,sum({weight})'+source+' WHERE '+condition+' GROUP BY matched',
                             [*params,*args]))
    return dict(total=sum(rows.values()),hits=rows.get(1,0),pending=rows.get(None,0))


def terms(text,mode):
    if mode not in ('phrase','words','some'):raise FilterError('请重新选择关键词关系')
    if not isinstance(text,str) or len(text)>200:raise FilterError('筛选搜索最多200字')
    return tuple(dict.fromkeys(text.split())) if mode!='phrase' else (text.strip(),) if text.strip() else ()


def keyword_sql(columns,text,mode):
    """Both inputs for SQL expressions and joins are fixed by the report schema."""
    sql='('+' OR '.join(c+" LIKE ? ESCAPE '!'" for c in columns)+')'
    values=terms(text,mode)
    join=' OR ' if mode=='some' else ' AND '
    return ('('+join.join(sql for _ in values)+')' if values else '1=1',
            ['%'+v.replace('!','!!').replace('%','!%').replace('_','!_')+'%' for v in values for _ in columns])


def matches_text(value,text,mode):
    items=terms(text,mode)
    select=any if mode=='some' else all
    return not items or select(t.casefold() in value.casefold() for t in items)
