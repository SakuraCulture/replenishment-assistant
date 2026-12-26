"""Business-labelled projections of exact historical snapshots. No live config lookup."""
from contextlib import closing, nullcontext
from pathlib import Path
import storage_chunks as chunks
import source_archive
import parameter_schema
import result_semantics as sem
import normal_exports
from runtime_support import checkpoint

LABELS=dict(zip('A B C D E F G H I J K L M N O S U V'.split(),['门店名称','门店编码','供应商编码','商品名称','商品编码','条码','库存单位','14天日均销量','近7天销量','近30天销量','可用库存','在途库存','在途库存天数','原始缺货天数','原始箱规','商品状态','权重分类','基本售价']))
LABELS.update({'AS':'原计算建议量','_base_qty':'例外前建议量','_candidate_qty':'预算前候选量','_execution_qty':'签发执行量','_execution_amount':'签发金额','_budget_gap':'预算未满足量','_meta':'来源与校验','_audit':'一箱例外审计','effective_settings':'实际生效设置','parameter_config':'完整参数方案','parameters':'模型参数','weight_profiles':'分类权重','category_profiles':'分类映射','warehouses':'仓周期','exception':'一箱例外','budget':'门店预算','supply_route':'主从仓设置','primary':'主仓','secondary':'从仓','preset':'参数方案','config':'完整配置','sources':'输入来源','hashes':'文件校验值','new_focus':'关注清单','new_products':'首铺选择','BA':'有效缺货天数','AN':'基准预测日均','AM':'趋势系数','AL':'安全库存量','AG':'备货天数','AH':'到货天数','AR':'常规规整量','BQ':'最低持有量','BR':'约束前需求量','BU':'资金允许数量','BP':'断货恢复后数量','BI':'常规补货资格','BD':'有效箱规','AU':'需求归属仓','AW':'计算状态','BM':'模型解释','BB':'输入诊断','_must_sell':'是否必卖','_source':'资料匹配状态','alpha':'趋势敏感度','w1':'最近7天权重','w2':'此前7天权重','w3':'此前16天权重'})
LABELS.update({k:v[0] for k,v in parameter_schema.HELP.items()})
LABELS.update({'admission':'当时准入依据','product_tags':'商品标签原文','product_tags_known':'已提供标签字段','medical_sources':'医疗标签来源','requires_medical':'需要二类医疗资质','qualification':'门店资质','refusal':'门店拒收记录','reasons':'排除原因','checked_day':'核验日期','settings_revision':'准入记录校验值','tags_raw':'标签原文','tags':'完整标签','tag_field_known':'标签字段已提供','reviewer':'核验人','verified_on':'资质核验日期','expires':'到期日','active':'有效记录'})

def fields(value,prefix=''):
    if isinstance(value,dict):
        if not value:yield [prefix,'空记录','记录']
        for k,v in value.items():yield from fields(v,(prefix+' / ' if prefix else '')+LABELS.get(k,str(k)))
    elif isinstance(value,(list,tuple)):
        if not value:yield [prefix,'空清单','清单']
        for i,v in enumerate(value):yield from fields(v,prefix+f' / {i+1}')
    else:
        kind='缺失' if value is None else '开关' if isinstance(value,bool) else '数字' if isinstance(value,(int,float)) else '文字'
        text='未提供' if value is None else '空文本' if value=='' else '是' if value is True else '否' if value is False else str(value)
        yield [prefix,text,kind]

def work_parts(repo,order,paths,*,db=None):
    rev=order['payload'].get('work_revision')
    with (closing(repo.work.connect()) if db is None else nullcontext(db)) as db:
        row=db.execute('SELECT payload FROM normal_work_revisions WHERE revision=?',(rev,)).fetchone()
        if not row:return {}
        return chunks.load(row[0],db,paths=paths)

def form(repo,order,scope,sku,cancel=None):
    p=order['payload'];r=p['result']
    version=sem.saved_model_version(r,p.get('model_version'))
    model_basis={'模型版本':version or '未留存','泊松均值依据':sem.poisson_mean_label(version),
                 '安全库存公式':sem.safety_stock_formula(version)}
    wh=order.get('warehouse')
    if wh:
        import archive_orders as ao
        r={**r,'rows':[d for d in r['rows'] if ao.warehouse(d)==wh]};r['summary']=sem.summarize(r['rows']);order={**order,'number':ao.number(order['number'],wh)}
    if scope=='单据概况':
        data={'补货单号':order['number'],'业务日期':order['day'],'门店编码':order['store'],'门店名称':r['store_name'],'签发修订':order['revision'],'归档时间':order['saved'],'签发金额':r['summary']['amount'],'签发款数':r['summary']['positive'],'说明':'原签发建议只读；门店回传独立保存'}
        data.update(model_basis)
    elif scope=='当时参数':data={**model_basis,'实际生效设置':r.get('effective_settings'),'当时完整参数方案':p.get('preset'),'模型实际配置':r.get('config'),'关注清单':p.get('new_focus'),'首铺选择':r.get('new_products'),'输入来源':r.get('sources')}
    elif scope=='签发前调整':
        d=next((x for x in r['rows'] if x['E']==sku),None)
        if d is None:return [['商品','请选择本单商品','提示']]
        a=d.get('_preissue')
        if not a:data={'签发前调整':'当时没有签发前调整记录','原模型建议':d.get('AS'),'最终签发量':sem.order_quantity(d)}
        else:
            before=a['original_fields'];state=r.get('preissue',{})
            data={'商品编码':sku,'商品名称':d.get('D'),'归属仓':d.get('AU'),'原模型建议':d.get('AS'),
                  '自动预算前候选':before.get('_candidate_qty',{}).get('value'),'原自动安排量':a['automatic_quantity'],
                  '原自动安排金额':a['automatic_amount'],'最终签发量':a['quantity'],'最终签发金额':a['amount'],'数量差额':a['delta'],
                  '调整方式':{'manual':'人工改量','new':'新品补足','plan':'计划补足','promotion':'活动补足'}.get(a['kind'],a['kind']),
                  '经营原因':a['reason'],'当时可用':d.get('K'),'当时在途':d.get('L'),'有效箱规':d.get('BD'),'当时基本售价':d.get('V'),
                  '目标持有量':a.get('target'),'清单来源':a.get('source'),'已确认风险':[x['text'] for x in state.get('risks',[]) if x.get('sku')==sku and x['id'] in state.get('confirmed',[])],
                  '业务日期':a['day'],'调整时间':a.get('edited_at'),'证据边界':'原模型及自动安排独立保留；该行最终量由签发前明确调整形成。'}
            listing=state.get('lists',{}).get(state.get('edits',{}).get(sku,{}).get('list_revision'),{})
            item=next((x for x in listing.get('items',[]) if x['sku']==sku),{})
            if item.get('selection_sources'):data.update(选品方式='搜索选商品',选品时商品资料依据=item['selection_sources'])
    elif scope=='决策总览':
        d=next((x for x in r['rows'] if x['E']==sku),None)
        if d is None:return [['商品','请选择本单商品','提示']]
        import order_lifecycle
        downstream=order_lifecycle.snapshot(repo.work.path,order,cancel=cancel) if wh else None
        later=next((x for x in downstream['rows'] if x[0]==sku),None) if downstream else None
        data={'签发事实':{'商品编码':sku,'商品名称':d.get('D'),'供货仓':d.get('AU'),'签发数量':sem.order_quantity(d),'签发金额':sem.order_amount(d),'已记录核心理由':normal_exports.visible_decision(d)},
              '当时销量库存':{LABELS[k]:d.get(k,'历史未留存此项') for k in ('H','I','J','K','L','N','BA')},
              '实际参数与供货':{LABELS[k]:d.get(k,'历史未留存此项') for k in ('AG','AH','AN','AL','BD','V','U')},
              '数量变化':{LABELS[k]:d.get(k,'历史未留存此项') for k in ('AR','BQ','AS','_base_qty','_candidate_qty','_budget_gap')},
              '已有审计':{k:d[k] for k in ('_audit','_inbound_cap','_budget_overrun') if k in d},
              '后续事实':dict(zip(order_lifecycle.HEADERS[3:],later[3:])) if later else '尚无此商品的后续资料',
              '后续资料有效性':{'当前进度':downstream['status'],'提示':downstream['note'],'各环节已有效核对':downstream['health']} if downstream else '未分仓历史，仅能查原快照',
              '证据边界':'上述为原签发快照和已保存后续单据；保底中间值不等于实际增量，历史未留存的归因不补写。'}
        if d.get('_preissue'):data['签发前调整']={'原自动安排':d['_preissue']['automatic_quantity'],'最终量':d['_preissue']['quantity'],'差额':d['_preissue']['delta'],'原因':d['_preissue']['reason'],'查看方式':'选择“签发前调整”查看完整清单与风险依据'}
        data.update(model_basis,净需求依据=sem.net_demand_reason(d))
    elif scope in ('商品建议与销量库存','商品完整计算依据'):
        d=next((x for x in r['rows'] if x['E']==sku),None)
        if d is None:return [['商品','请输入本单内的精确商品编码','提示']]
        if scope=='商品完整计算依据':
            data={**model_basis,'净需求依据':sem.net_demand_reason(d),**d}
        else:
            data={k:d.get(k) for k in 'A B D E G H I J K L N BA BD V AU AS _base_qty _candidate_qty _execution_qty _execution_amount _budget_gap'.split()}
            if d.get('_budget_overrun'):
                extra=d['_budget_overrun'];data['末尾补足与有限超支']={'追加库存单位数':extra['quantity'],'这一个出库单位金额':extra['unit_cost'],'全店实际超支':extra['overspend'],'设定预算':extra['budget'],'允许金额上限':extra['ceiling'],'规则':extra['rule']}
            # Execution is budget/status-aware; _execution_* alone is only a
            # pre-budget first-fill override, absent on ordinary moving goods.
            data['_execution_qty']=sem.order_quantity(d);data['_execution_amount']=sem.order_amount(d)
            data.update(核心理由=normal_exports.visible_decision(d),当时资料与来源=d.get('_meta'),一箱例外=d.get('_audit'))
            if d.get('_inbound_cap'):data['在途保底限制']=d['_inbound_cap']
            risk=sem.inbound_risk(d)
            if risk:data['需人工复核']=risk['text']
    elif scope=='当时商品资料快照':
        parts=work_parts(repo,order,[('catalogs',),('loaded','intake','products_snapshot')]);catalogs=parts.get(('catalogs',),{});data={}
        for catalog_wh,c in catalogs.items():
            if wh and catalog_wh!=wh:continue
            wh_key=catalog_wh
            row=c.get('items',{}).get(sku)
            data[wh_key]={'当时资料版本':c.get('revision'),'原文件':c.get('source_path'),'工作表':c.get('sheet'),'当时选取字段':row or '本仓未匹配该商品'}
            with closing(repo.work.connect()) as db:stored=source_archive.read(db,c.get('source_sha256'))
            verified=False
            if row and (stored or c.get('operating')):
                from operating_data.frozen_catalog import fields as frozen
                with frozen(Path(repo.work.path).parent,c,wh_key,stored,cancel) as it:
                    if it is None:it=iter(())
                    headers=next(it,())
                    for line,values in enumerate(it,2):
                        checkpoint(cancel)
                        if line==row['_row']:
                            verified=True
                            data[wh_key]['原表全部列']={f'{i+1}列 · {h}':values[i] if i<len(values) else None for i,h in enumerate(headers)};break
            data[wh_key]['原文件留存']=('完整原文件已留存，可下载' if stored else
                                   '原件未留存，已按当时经营版本核验原行' if verified else '历史原文件未留存；已有字段快照可查')
        if not catalogs:
            raw=parts.get(('loaded','intake','products_snapshot'),[]) or []
            data={'旧版混合资料':next((x for x in raw if str(x.get('商品编码'))==sku),None),'提示':'仅展示签发时保存的字段；不使用当前商品资料补填'}
    else:raise ValueError('未知业务表单')
    return list(fields(data))

def attachments(repo,order):
    parts=work_parts(repo,order,[('catalogs',),('loaded','intake','hashes')]);out=[]
    for wh,c in parts.get(('catalogs',),{}).items():
        if not order.get('warehouse') or wh==order['warehouse']:out.append([wh,c['source_path'],c['source_sha256']])
    for path,sha in parts.get(('loaded','intake','hashes'),{}).items():out.append(['销售 / 混合资料',path,sha])
    profile=order['payload'].get('new_focus') or {}
    if profile.get('source_sha256'):out.append(['关注清单',profile['source_path'],profile['source_sha256']])
    seen=set()
    for listing in order['payload']['result'].get('preissue',{}).get('lists',{}).values():
        for source in listing.get('sources',[]):
            if source['sha256'] not in seen:out.append(['铺货清单',source['path'],source['sha256']]);seen.add(source['sha256'])
    with closing(repo.work.connect()) as db:
        for row in out:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='source_files'").fetchone()
            found=exists and db.execute('SELECT 1 FROM source_files WHERE sha=?',(row[2],)).fetchone()
            row.append('已留存' if found else '历史原文件未留存')
    return out

def event_rows(records,heads):
    rows=[]
    for r in records:
        head=heads.get(r['oid'],{});detail=r['detail']
        rows.append([r['at'],r.get('child_number',head.get('number',detail.get('number',''))),head.get('store',detail.get('store','')),r['revision'],r['action'],'；'.join(k+'：'+v for k,v,t in fields(detail))])
    return rows

def events(path,oid,warehouse=None,progress=lambda _:None,cancel=None):
    from history_read import repository
    repo=repository(path);progress('读取日志并关联补货单号…');records=repo.events(oid);checkpoint(cancel);heads={h['oid']:h for h in repo.headers()}
    from archive_orders import number
    expanded=[];scope_cache={}
    for record in records:
        checkpoint(cancel);h=heads.get(record['oid']);detail=record['detail']
        if not h:continue
        whs=[detail['warehouse']] if detail.get('warehouse') else list(detail.get('warehouses',{}))
        if not whs:
            key=(h['oid'],record['revision'])
            if key not in scope_cache:
                from archive_orders import scopes
                order=repo.get(h['day'],h['store'],record['revision'],view='export');scope_cache[key]=scopes(order['payload']['result']['rows'])
            whs=scope_cache[key]
        for wh in whs:
            if warehouse and wh!=warehouse:continue
            expanded.append({**record,'warehouse':wh,'child_number':number(h['number'],wh)})
    return {'records':expanded,'rows':event_rows(expanded,heads)}
