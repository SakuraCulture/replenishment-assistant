"""Desktop input, calculation and export service. No network or reference workbook."""
from __future__ import annotations
import copy,json,math,os,uuid,warnings
from pathlib import Path
from datetime import datetime
from collections import Counter
import openpyxl
import model
import input_adapter as adapter
from one_box_exception import apply_one_box_exception
import allocation
import mandatory_holding
import new_products
import store_consumables
from admission import default_exclusions
from quantity_contract import BLANK_OUTBOUND_NOTE, default_outbound_step

from version_info import VERSION,MODEL_VERSION,diagnostic
from runtime_support import Cancelled,checkpoint
from result_semantics import numeric,fmt,issue_text,exclusion_reason,order_quantity,order_amount,orderable,order_status,summarize,quantity,amount_value,coverage,explanation,routing
from display_fields import COLUMNS,IMPORT_HEADERS,import_audit_rows
from xlsx_exports import export_xlsx
from app_defaults import DEFAULT_WAREHOUSES,load_default_config
from data_contracts import InputBatch,CalculationResult,WarehouseCycles
def config():return load_default_config()
def category_of(d,m):
    if m['match']=='商品编码精确匹配':return '资料匹配'
    if m['match']=='资料未匹配' and not any('编码' in b or '重复' in b for b in m['blocking'] if b!='待补商品资料'):return '地采商品'
    return '匹配待核'
def sheet_name(path,kind):
    warnings.filterwarnings('ignore',message='Workbook contains no default style')
    book=openpyxl.load_workbook(path,read_only=True,data_only=True,keep_links=False)
    try:
        required={'商品编码','日销','周销','月销','仓库/门店编码'} if kind=='sales' else {'商品编码','基本售价','分类','出库箱规'}
        candidates=[]
        for ws in book.worksheets:
            ws.reset_dimensions();row=next(ws.iter_rows(values_only=True),())
            heads={str(x).strip() for x in row if x is not None}
            if required<=heads:candidates.append((ws.title,heads))
        if len(candidates)!=1:
            if not candidates:raise ValueError(('补货建议' if kind=='sales' else '商品资料')+'未找到唯一可用工作表。必需列：'+ '、'.join(sorted(required)))
            raise ValueError('发现多个可用工作表：'+ '、'.join(x[0] for x in candidates)+'；请保留本次要使用的一张表。')
        return candidates[0]
    finally:book.close()

def read_identified(path,kind,required,*,alternate=None,include=None):
    """Recognize and read using one open archive; callers retain both hashes."""
    warnings.filterwarnings('ignore',message='Workbook contains no default style')
    from portable_assets import resolve
    book=openpyxl.load_workbook(resolve(path),read_only=True,data_only=True,keep_links=False)
    try:
        required_sheet={'商品编码','日销','周销','月销','仓库/门店编码'} if kind=='sales' else {'商品编码','基本售价','分类','出库箱规'}
        candidates=[]
        for ws in book.worksheets:
            ws.reset_dimensions();it=ws.iter_rows(values_only=True);header=next(it,())
            heads={str(x).strip() for x in header if x is not None}
            if alternate and set(alternate)<=heads:candidates.append((ws.title,heads,header,it,alternate))
            elif required_sheet<=heads:candidates.append((ws.title,heads,header,it,required))
            elif hasattr(it,'close'):it.close()
        if not candidates:raise ValueError(('补货建议' if kind=='sales' else '商品资料')+'未找到唯一可用工作表。必需列：'+ '、'.join(sorted(required_sheet)))
        if len(candidates)!=1:raise ValueError('发现多个可用工作表：'+ '、'.join(x[0] for x in candidates)+'；请保留本次要使用的一张表。')
        sheet,heads,header,it,fields=candidates[0]
        rows,info=adapter.read_table(path,sheet,fields,_cells=(header,it),include=include)
        if alternate is not None:info['alternate']=fields is alternate
        return sheet,heads,rows,info
    finally:book.close()

def load_inputs(sales,products,progress=lambda s:None,cancel=None) -> InputBatch:
    sales,products=Path(sales).resolve(),Path(products).resolve()
    if sales==products:raise ValueError('补货建议和商品资料必须选择两份不同的文件。')
    for p in [sales,products]:
        if not p.is_file() or p.suffix.lower()!='.xlsx':raise ValueError(f'请选择有效的 .xlsx 文件：{p.name}')
    before={str(p):adapter.digest(p) for p in [sales,products]};checkpoint(cancel)
    progress('正在识别工作表与字段…')
    ss,sh=sheet_name(sales,'sales');ps,ph=sheet_name(products,'products')
    cfg=_input_config(ss,ps,sh)
    progress('正在读取商品资料…');checkpoint(cancel)
    pr,_=adapter.read_table(products,ps,['商品编码','分类','基本售价','出库箱规'])
    warehouses,profile_overrides=_master_config(cfg,pr)
    progress('正在按商品编码匹配销量与资料…');checkpoint(cancel)
    norm,info=adapter.prepare(sales,products,cfg)
    norm,stores=_decorate_inputs(norm,warehouses,profile_overrides)
    checkpoint(cancel)
    if any(adapter.digest(p)!=h for p,h in before.items()):raise ValueError('读取期间源文件发生变化，请保存Excel后重新导入。')
    return {'normalized':norm,'config':cfg,'info':info,'hashes':before,'sales':str(sales),'products':str(products),'stores':stores,
            'warehouses':sorted({d['AU'] for d,m in norm if d['_source']=='资料匹配'}),'loaded_at':datetime.now().isoformat(timespec='seconds')}

def _input_config(ss,ps,sh):
    cfg=config();cfg['interface'].update(sales_sheet=ss,product_sheet=ps,blank_outbound_unit='one')
    cfg['sales_fields']['unit_type']='基础单位' if '基础单位' in sh else '库存单位' if '库存单位' in sh else '单位类型'
    cfg['weight_profiles']['无分类']=copy.deepcopy(cfg['weight_profiles']['快销'])
    return cfg


def _master_config(cfg,pr):
    warehouses={};categories=set();profile_overrides={}
    for r in pr:
        k,err=adapter.identifier(r.get('商品编码'))
        if not err:
            warehouses[k]=str(r.get('仓归属') or '未填写仓归属').strip()
            profile_overrides[k]=r.get('补货模型分类')
        categories.add(str(r.get('分类')))
    for c in categories:
        if c not in cfg['category_profiles']:cfg['category_profiles'][c]='无分类'
    return warehouses,profile_overrides


def _decorate_inputs(norm,warehouses,profile_overrides):
    stores={}
    for d,m in norm:
        m['profile_override']=profile_overrides.get(d['E'])
        d['_source']=category_of(d,m)
        if m['match']=='商品编码精确匹配':d['AU']=warehouses.get(d['E'],'未填写仓归属')
        elif d['_source']=='地采商品':d['AU']='地采'
        else:d['AU']='待核'
        if d.get('O')=='/':d['O']=1
        stores.setdefault(d['B'],d['A'] or d['B'])
    return norm,stores


def load_records(sales_table,product_table,*,sales_ref,product_ref,progress=lambda s:None,cancel=None) -> InputBatch:
    """Internal tables already read from Excel or explicitly bridge-projected.

    File entry keeps its file validation/hash checks. Batch callers retain original
    source hash checks and provenance before/after calling this adapter.
    """
    from table_records import require_headers
    sr,sinfo=sales_table;pr,pinfo=product_table
    checkpoint(cancel);progress('正在识别工作表与字段…')
    # Same single-sheet recognition performed by load_inputs on generated workbooks.
    for info,kind in [(sinfo,'sales'),(pinfo,'products')]:
        required={'商品编码','日销','周销','月销','仓库/门店编码'} if kind=='sales' else {'商品编码','基本售价','分类','出库箱规'}
        if not required<=set(info['headers']):raise ValueError(('补货建议' if kind=='sales' else '商品资料')+'未找到唯一可用工作表。必需列：'+ '、'.join(sorted(required)))
    cfg=_input_config(sinfo['sheet'],pinfo['sheet'],set(sinfo['headers']))
    progress('正在读取商品资料…');checkpoint(cancel)
    require_headers(pinfo,['商品编码','分类','基本售价','出库箱规'])
    warehouses,profile_overrides=_master_config(cfg,pr)
    progress('正在按商品编码匹配销量与资料…');checkpoint(cancel)
    norm,info=adapter.prepare_records(sr,sinfo,pr,pinfo,cfg)
    norm,stores=_decorate_inputs(norm,warehouses,profile_overrides);checkpoint(cancel)
    return {'normalized':norm,'config':cfg,'info':info,'hashes':{},'sales':sales_ref,'products':product_ref,'stores':stores,
            'warehouses':sorted({d['AU'] for d,m in norm if d['_source']=='资料匹配'}),'loaded_at':datetime.now().isoformat(timespec='seconds')}

def preview(loaded,store):
    rows=[]
    for d,m in loaded['normalized']:
        if d['B']!=store:continue
        x=copy.deepcopy(d);x['_meta']=copy.deepcopy(m);x.update(AS=None,BV=None,_base_qty=None,_base_amount=None,_audit={},_preview=True)
        rows.append(x)
    return rows

_SCALARS={str,int,float,bool,bytes,type(None)}


def _trial_pair(pair):
    """Copy mutable data including nested evidence. The two row dictionaries use scalar keys."""
    a,b=pair
    if (type(a) is not dict or type(b) is not dict or a is b):
        return copy.deepcopy(pair)
    own_a,own_b=a.copy(),b.copy()
    seen={id(a):own_a,id(b):own_b}
    for items,owned in ((a,own_a),(b,own_b)):
        for k,value in items.items():
            if type(value) not in _SCALARS:
                owned[k]=copy.deepcopy(value,seen)
    return own_a,own_b


def run_calculation(loaded:InputBatch,store:str,warehouses:WarehouseCycles,enabled:bool,budget=None,profile=None,progress=lambda s:None,cancel=None,*,monthly_first_fill=None,warehouse_new_day=None,holiday_scenes=None,
                    holding_policies=None, _trial_rows_only=False) -> CalculationResult:
    from restock_policy import values
    extreme_restore=values(loaded['config'])['extreme_restore']
    clone=_trial_pair if _trial_rows_only else copy.deepcopy
    rows=[clone(x) for x in loaded['normalized'] if x[0]['B']==store]
    statistics=model.trial_statistics() if _trial_rows_only else None
    if not rows:raise ValueError('所选门店没有商品。')
    p=model.Rules(**loaded['config']['parameters']);result=[];baseline=[]
    profile_parameters=loaded['config'].get('profile_parameters',{})
    profile_rules={name:model.Rules(**{**loaded['config']['parameters'],**values}) for name,values in profile_parameters.items()}
    from new_product_sources import is_source_context, member_sets, classify
    selected_sources = is_source_context(monthly_first_fill)
    members = member_sets(monthly_first_fill) if selected_sources else None
    # Only an actual daily run has store admission evidence. Legacy previews
    # without this evidence retain their frozen semantics and cannot sign.
    daily_scope=bool(warehouse_new_day and (loaded.get('admission_checked') or
                     any(m.get('admission') for _,m in rows)))
    for i,(d,m) in enumerate(rows):
        checkpoint(cancel)
        if i%300==0:progress(f'正在计算 {i:,} / {len(rows):,} 件商品…')
        if d['_source']=='资料匹配':
            outbound = default_outbound_step(d.get('O'))
            if outbound != d.get('O'):
                d['O'] = outbound
                m.setdefault('notes', []).append(BLANK_OUTBOUND_NOTE)
            depth,lead=warehouses.get(d['AU'],(-1,-1))
            if depth<0 or lead<0 or depth+lead<=0:m['blocking'].append('所属仓的备货/到货天数未配置')
            else:d.update(AG=depth,AH=lead)
        inbound=m.pop('first_inbound_source',None)
        if warehouse_new_day and inbound and inbound['warehouse']==d['AU'] and d['_source']=='资料匹配':
            from warehouse_newness import decide
            m['warehouse_newness']=decide(inbound,warehouse_new_day)
        if selected_sources:
            classify(d, m, monthly_first_fill, members)
        name='快销' if d.get('U')=='无分类' else d.get('U')
        row_rules=profile_rules.get(name,p) if d['_source']=='资料匹配' else p
        d.update(AI=row_rules.moq_days, AJ=row_rules.moq_price)
        exclusions=default_exclusions(m)
        if store_consumables.is_row(d, m):
            exclusions.append(store_consumables.REASON)
        if exclusions:m['execution_exclusions']=exclusions
        else:m.pop('execution_exclusions',None)
        if d['_source']=='资料匹配' and 'probability' in profile_parameters.get(name,{}):d['_effective_probability']=row_rules.probability
        try:
            if _trial_rows_only:
                b=adapter.execute_one(d,m,row_rules,extreme_restore=extreme_restore,_trial_statistics=statistics)
            else:
                b=adapter.execute_one(d,m,row_rules,extreme_restore=extreme_restore)
        except Exception as exc:
            raise RuntimeError(f"商品 {d.get('E')} / {d.get('D')}；来源 {m.get('export_file','')} / {m.get('export_sheet','')} / 行 {m.get('export_row','')}：{exc}") from exc
        x,a=apply_one_box_exception(b,m,enabled=enabled)
        if not _trial_rows_only:baseline.append(b)
        if not a['applied'] and b!=x:raise RuntimeError('隔离检查失败：非例外商品发生变化')
        if a['applied']:
            if not (b['AS']==0 and x['AS']==b['BD'] and all(b.get(k)==x.get(k) for k in set(b)|set(x) if k not in {'AS','BV','BM','BW'})):
                raise RuntimeError('隔离检查失败：一箱例外改动超出允许范围')
        # Applied exception owns a deep copy already; otherwise copy once to
        # keep baseline and mutable execution/budget results independent.
        # The trial already owns a deep copy of this input row. It never retains a
        # second, interactive copy for manual baseline restoration or signing.
        if x is b and not _trial_rows_only:x=copy.deepcopy(x)
        x.update(_audit=a,_base_qty=b['AS'],_base_amount=b['BV'],_preview=False)
        if daily_scope and m.get('routing'):
            import business_pool
            business_pool.freeze(x,warehouse_new_day)
        result.append(x)
    checkpoint(cancel);progress('正在核对数量、金额与例外隔离…')
    checks=adapter.business_checks(result,p,extreme_restore=extreme_restore)
    if checks['failures']:raise RuntimeError('结果核验失败：'+str(checks['failures'][:3]))
    if not any(numeric(d['AS']) for d in result) and not loaded.get('catalogs'):raise ValueError('没有可计算商品，请检查商品资料与仓参数。')
    report={'rows':result,'baseline':baseline,'store':store,'store_name':loaded['stores'][store],
        'warehouses':warehouses,'enabled':enabled,'config':loaded['config'],'sources':loaded['hashes'],
        'created':datetime.now().isoformat(timespec='seconds'),'checks':checks,'summary':None if _trial_rows_only else summarize(result)}
    if loaded.get('supply_route'):
        report['supply_route']=loaded['supply_route']
    return apply_budget(report,budget,profile,progress,cancel,monthly_first_fill=monthly_first_fill,
                        holiday_scenes=holiday_scenes,holding_policies=holding_policies,_trial_rows_only=_trial_rows_only)

def catalog_membership(row, item_key, warehouses, members):
    if row.get('_source') == '地采商品':
        return False
    warehouse, sku = item_key
    snapshot = warehouses.get(warehouse)
    if row.get('_source') != '资料匹配' or not snapshot:
        return None
    meta = row.get('_meta', {})
    revision = meta.get('product_revision')
    if revision and revision != snapshot['catalog_revision']:
        raise ValueError(f'{warehouse}商品 {sku} 的必卖清单与实际供货资料版本不同，请重新检查')
    if item_key in members:
        return True
    if not snapshot['missing_tag_fields'] or revision and meta.get('product_tags_known'):
        return False
    return None


def apply_budget(result,budget=None,profile=None,progress=lambda s:None,cancel=None,*,monthly_first_fill=None,
                 holiday_scenes=None,holding_policies=None,_trial_rows_only=False):
    import priority_list
    if profile is not None:priority_list.validate_calculation_profile(profile)
    if budget is not None and profile is None:raise ValueError('启用预算前请先同步供货仓商品资料')
    by_warehouse=priority_list.is_catalog_profile(profile)
    if by_warehouse:
        route=result.get('supply_route')
        scope=route.values() if route else result['warehouses']
        warehouses={w:source for w,source in profile['warehouses'].items() if w in scope}
        members={(item['warehouse'],item['sku']):item for item in profile['items'] if item['warehouse'] in warehouses}
    else:
        members={item['sku']:item for item in profile['items']} if profile else {}

    def row_key(row):
        return (row.get('AU'),row.get('E')) if by_warehouse else row.get('E')

    minimum=result['config'].get('parameters',{}).get('minimum_reference_units',model.Rules().minimum_reference_units)
    for i,d in enumerate(result['rows']):
        if i%200==0:checkpoint(cancel)
        for k in list(d):
            if k.startswith(('_budget_','_allocated_','_holding_','_candidate_','_must_','_mandatory_')):d.pop(k)
        key=row_key(d)
        d['_must_sell']=catalog_membership(d,key,warehouses,members) if by_warehouse else key in members
        excluded=exclusion_reason(d)
        if by_warehouse and d['_source']=='资料匹配' and d['_must_sell'] is None and not excluded:
            raise ValueError(f"{d['AU']}商品 {d['E']} 的必卖标签待核，请刷新本仓商品资料后重新检查")
        d['_candidate_qty']=0 if excluded else quantity(d)
        d['_candidate_amount']=0 if excluded else amount_value(d)
        import business_pool
        if not business_pool.prepare(d):
            mandatory_holding.apply(d,minimum)
    new_products.seed_monthly(result,monthly_first_fill,cancel,budget=budget)
    if holiday_scenes:
        from holiday_supply import apply as apply_scene
        apply_scene(result,holiday_scenes,cancel)
    if holding_policies:
        from product_stock_limits import limit_candidates
        from strategy_plan import resolve_batch
        resolve_batch(result,holding_policies)
        limit_candidates(result,holding_policies,cancel=cancel)
    progress('正在按门店预算分配必卖与其他商品…' if budget is not None else '正在标记必卖清单…')
    result['budget']=allocation.apply(result['rows'],budget,lambda:checkpoint(cancel)) if budget is not None else {'enabled':False}
    by_code={row_key(d):d for d in result['rows']}
    present={d['E']:d['AU'] for d in result['rows']} if by_warehouse else {}
    audit=[]
    for key,item in members.items():
        d=by_code.get(key)
        if d is None:
            actual_warehouse=present.get(item['sku'])
            state=f'本次归属{actual_warehouse}' if actual_warehouse else '未出现在本次门店导出'
        else:
            state='已排除：'+exclusion_reason(d) if exclusion_reason(d) else ('地采，'+d['_meta']['routing']['reason'] if d.get('_meta',{}).get('routing',{}).get('blocked') else '地采，资料未匹配') if d['_source']=='地采商品' else '数据待核' if issue_text(d) or d.get('_mandatory_holding',{}).get('state')=='待核' else '有补货需求' if numeric(d.get('_candidate_qty')) and d['_candidate_qty']>0 else '已满足最低持有，无需补货'
        entry={'sku':item['sku'],'name':item.get('name',''),'state':state}
        if by_warehouse:entry['warehouse']=item['warehouse']
        audit.append(entry)
    result['must_list']={'name':profile['name'],'revision':profile['revision'],'source_sha256':profile.get('source_sha256',''),'total':len(members),
        'matched':sum(d['_must_sell'] is True for d in result['rows']),'missing':sum(x['state']=='未出现在本次门店导出' for x in audit)} if profile else None
    if by_warehouse:result['must_list'].update(source=profile['source'],warehouses=warehouses)
    result['must_list_audit']=audit
    if not _trial_rows_only:result['summary']=summarize(result['rows'])
    return result
