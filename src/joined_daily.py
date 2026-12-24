"""Read-only projection of the actual draft. No additional calculation of business decisions."""
from PySide6.QtCore import QModelIndex, QSignalBlocker
from joined_filter import Field, Rule, Outcome
from joined_filter_ui import FilterBar
from joined_fields import columns, cell_value
import daily_exclusions as exclusions
import final_list_insights as insight


def strategy_columns(row):
    a=row.get('_strategy_origin') or {}
    limit=row.get('_product_limit') or {}
    legacy='沿用原规则' if limit or row.get('_product_holding') else '按日常模型'
    return dict(plan_owner=a.get('group',legacy),plan_execution=a.get('executing',legacy),
                plan_reason=limit.get('problem') or limit.get('reason') or (row.get('_product_holding') or {}).get('reason'))


def bind(d,headers):
    from preissue_ui import INVENTORY_COLUMN
    names={1:'shop_name',2:'warehouse',3:'sku',4:'name',5:'available',6:'inbound',
           8:'auto',9:'qty',10:'difference',11:'amount',12:'held',13:'reason',
           14:'risk',15:'after_depth',16:'target',17:'over_target',18:'week',19:'month',20:'daily',
           21:'before_depth',22:'target_depth',23:'price',24:'stock_amount',25:'transit_amount',
           26:'held_amount',27:'adjust_amount',28:'barcode',29:'must',30:'category',31:'unit',
           INVENTORY_COLUMN:'inventory_goal',INVENTORY_COLUMN+1:'shortage',INVENTORY_COLUMN+2:'position'}
    kinds={1:'text',2:'enum',3:'code',4:'text',13:'text',14:'text',28:'code',29:'enum',30:'enum',31:'enum'}
    money={11,23,24,25,26,27}
    metric={i:Field(key,headers[i],kinds.get(i,'money' if i in money else 'number'),
                    hint='缺值按待核，零按已知量' if i not in kinds else '')
            for i,key in names.items()}
    choices={k:'quick.'+k for k in d.quick_items if k != 'all' and k not in exclusions.VIEWS}
    fields=(*columns(headers,skip=(0,),mapping=metric),
            Field('tags','商品标签','tags',hint='采用本批归属仓的商品标签，未取得标签资料时待核'),
            Field('store','门店编码','code'),Field('no_sales','无销量','flag'),
            Field('plan_owner','常态归属','enum'),Field('plan_execution','当前执行策略','enum'),
            Field('plan_reason','经营限制原因','text'),
            *(Field(key,insight.GROUPS[k],'flag',hint=insight.GROUP_HELP.get(k,'')) for k,key in choices.items()))
    def options(key):
        f=d.joined.by_key[key]
        if key=='tags':return {v for v in d.model.categories['tags'] if v}
        if key in ('plan_owner','plan_execution'):return {strategy_columns(x)[key] for _,x in d.model.entries}
        if f.column is None: return ()
        return {str(v) for i in range(len(d.model.entries))
                if (v:=d.model.column_value(i,f.column)) is not None}
    bar=FilterBar('daily.final',fields,d,table=d.table,detail=d.right,anchor=d.body,
                  as_of=lambda:d.job_day,scope_note='当前审核范围 · 数量与货值按全部拟签发统计',
                  pins=('warehouse','inbound','qty','category'),choices=options,compact=True)
    d.joined=bar
    bar.attach(d.table.frozen,{f.column:f.key for f in fields if f.column in d.table.pinned})
    body=d.body.layout()
    body.insertWidget(body.indexOf(d.splitter),bar)
    bar.changed.connect(d.filter)
    def click(key):
        if bar.session.draft is not None:
            bar.open_tree()
            return
        with QSignalBlocker(d.quick_list):
            d.quick_list.select(key if key not in choices else 'all')
        d.proxy.quick=d.quick_list.current_key
        if key not in choices:
            if bar.plan: bar.clear()
            else: d.filter()
        else:
            bar.toggle(Rule(choices[key],'yes'))
        if key in ('stock_shortage','out_unplanned','inbound_covered','inbound_short','out_no_inbound','out_pending'):
            d.column_view.setCurrentText('库存数量')
        elif key==insight.CONSUMABLES:
            d.status(insight.CONSUMABLE_REASON)
        elif key=='high_value' and not d.proxy.business.get('high_value_threshold'):
            d.status('在「高级筛选」填写高货值门槛后可查看命中商品。')
        elif d.message.text()==insight.CONSUMABLE_REASON:
            d.status('')
    d.quick_list.combine=click
    d.joined_quick=choices


def evaluate(d):
    """Evaluate on the source keys after fixed constraints, before the page proxy."""
    bar,model,proxy=d.joined,d.model,d.proxy
    plan=bar.plan
    previous=proxy.joined_rows
    proxy.joined_rows=None
    quick={k:v for k,v in d.joined_quick.items() if v in plan.used}
    d.quick_list.mark_combined(set(quick))
    if not plan:
        bar.accept(None)
        return
    values=[f for f in bar.fields if f.column is not None and f.key in plan.used]
    hits,pending,allowed=[],[],set()
    total=0
    parent=QModelIndex()
    for i,(store,row) in enumerate(model.entries):
        if not proxy.filterAcceptsRow(i,parent,outer_only=bool(quick) and proxy.quick=='all'):
            continue
        total+=1
        value={f.key:cell_value(f,model.column_value(i,f.column)) for f in values}
        if any(k.startswith('plan_') for k in plan.used):value.update(strategy_columns(row))
        if 'tags' in plan.used:value['tags']=exclusions.tags(row)
        value['store']=store
        value['no_sales']=model.basis[i].no_sales
        if quick:
            flags=proxy.quick_groups(i)
            for k,key in quick.items(): value[key]=k in flags
        ok=plan.test(value)
        if ok is True:
            hits.append(model.key(i))
            allowed.add(i)
        elif ok is None: pending.append(model.key(i))
    proxy.joined_rows=allowed
    bar.accept(Outcome(tuple(hits),tuple(pending),total))
    if previous is not None and model.changed_keys:
        removed={model.key(i) for i in previous-allowed} & model.changed_keys
        added={model.key(i) for i in allowed-previous} & model.changed_keys
        if removed or added:
            d.status(f'改量已保留 · 移出当前筛选 {len(removed)} 款，新增命中 {len(added)} 款 · 清除筛选可回看')


def result_bar(owner,layout,proxy,table,slot,*,excluded=False):
    from display_fields import COLUMNS
    from joined_filter_ui import bind_cells
    titles=[name for name,_ in COLUMNS]
    mapping={i:Field('number.'+title,title,'number') for i,title in enumerate(titles)
             if title in ('执行补货','箱规','计算建议','预算前执行量')}
    return bind_cells('daily.excluded' if excluded else 'daily.results',owner,layout,table,titles,
        slot,scope='已排除 · 只读' if excluded else '当前门店 · 全单导出保留全部商品',
        mapping=mapping,compact=True,index=layout.indexOf(table) if excluded else None)


def result_rows(bar,model,proxy):
    from display_fields import COLUMNS
    getters=[(f,COLUMNS[f.column][1]) for f in bar.fields if f.key in bar.plan.used]
    def source(i):return {f.key:cell_value(f,fn(model.rows[i])) for f,fn in getters}
    ids=[i for i,row in enumerate(model.rows) if proxy.accepts(row)]
    return set(bar.match(ids,source,lambda i:i))
