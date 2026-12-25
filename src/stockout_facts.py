"""Bounded native-file projection. No calculation, price filters, or business writes."""
from contextlib import contextmanager
import re
import sqlite3
from stockout_common import exclusion
from stockout_common import (identifier, digest, file_hash, number, date_of, encoded, now, resource_check,
                            WAREHOUSES, VIEWS, VERSION, TAG_VERSION)
from runtime_support import checkpoint
from priority_list import is_catalog_profile
from warehouse_routing import (select_warehouse, select_demand_warehouse, MATCHED, UNMATCHED,
                               DEMAND_ROUTING_VERSION, disabled_obstacle)
from supply_exceptions import checked, filtered
from virtual_categories import RETIRED
from stockout_tags import tokens as virtual_tokens, assessment as is_assessment

CATALOG_FIELDS=('商品编码','商品名称','商品状态','可用数','分类','供应商名称','虚拟分类','基本售价','出库箱规')
ARCHIVE_HEADERS={'商品名':'商品名称','产品分类':'分类','启用':'商品状态','供应商':'供应商名称'}
STORE_FIELDS=('仓库/门店编码','商品编码','商品名称','月销','可用库存','在途库存','分类','补货状态')


@contextmanager
def table(path, required, cancel=None, *, used=(), warehouse_master=False):
    import openpyxl
    from table_records import table_records
    from openpyxl.utils import get_column_letter
    from operating_data.analysis import Version,Workbook
    book = (Workbook(path,cancel) if isinstance(path,Version) else
            openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False))
    try:
        choices=[]
        for sheet in book:
            sheet.reset_dimensions()
            for index, row in enumerate(sheet.iter_rows(values_only=True),1):
                checkpoint(cancel)
                if index>50:
                    break
                heads=[str(v).strip() if v is not None else '' for v in row]
                if set(required)<=set(heads):
                    if warehouse_master and {'商品名','产品分类','启用','商品创建日期'}<=set(heads):
                        heads=[ARCHIVE_HEADERS.get(h,h) for h in heads]
                    needed=set(required)|set(used)
                    # Same boundary as replenishment: duplicate unused native
                    # columns (e.g. the three 毛利 columns) are not ambiguous inputs.
                    # Validate optional fields too whenever analysis consumes them.
                    try:table_records(heads,(),sheet.title,[h for h in dict.fromkeys(heads) if h in needed])
                    except ValueError:
                        ambiguous=[h for h in dict.fromkeys(heads) if h in needed and heads.count(h)>1]
                        detail='、'.join(h+'（'+ '、'.join(get_column_letter(i+1) for i,v in enumerate(heads) if v==h)+'列）' for h in ambiguous)
                        raise ValueError(f'分析使用的表头重复：{detail}；工作表“{sheet.title}”第{index}行。无法确定应使用哪列，请核对导出格式；原文件未改动。') from None
                    choices.append((sheet,index,heads))
                    break
        if len(choices)!=1:
            raise ValueError('原件需要且只能有一张含这些表头的数据表：'+'、'.join(required))
        sheet,start,heads=choices[0]
        positions=[(i,h) for i,h in enumerate(heads) if h in set(required)|set(used)]
        def rows():
            iterator=sheet.iter_rows(min_row=start+1,values_only=True)
            try:
                for line,values in enumerate(iterator,start+1):
                    checkpoint(cancel)
                    if not any(v is not None and v!='' for v in values):
                        continue
                    if any(isinstance(v,str) and len(v)>65536 for v in values):
                        raise ValueError(f'第{line}行字段异常过长，请核对原件')
                    yield line,{h:values[i] if i<len(values) else None for i,h in positions}
            finally:iterator.close()
        records=rows()
        try:yield heads,records
        finally:records.close()
    finally:
        book.close()


def verified_rows(rows, quarantine):
    remaining = dict(quarantine or {})
    for line, row in rows:
        sku = identifier(row.get('商品编码'))
        pending = remaining.pop(sku, None)
        if pending is not None and pending['_row'] != line:
            raise ValueError('待核商品与原件行号不一致')
        yield line, row, sku, pending
    if remaining:
        raise ValueError('仓原件缺少校验回执中的待核商品')


def stage_catalog(repo, source, warehouse, *, expected=None, expected_rows=None, observed=None,
                  cancel=None, progress=lambda _:None, quarantine=None,operating=None,source_run=None):
    if warehouse not in WAREHOUSES:
        raise ValueError('请明确选择山东仓或河北仓')
    sha=expected or file_hash(source)
    from operating_data.analysis import retained,original_hash
    path=retained(repo,source,sha,cancel,run=source_run,platform='jst',scope=warehouse,
                  observed=observed,choice=operating,quarantine=quarantine,expected_rows=expected_rows)
    with repo.connect() as db:
        prior=db.execute('SELECT rows FROM catalogs WHERE sha=? LIMIT 1',(sha,)).fetchone()
        if prior and expected_rows is not None and prior[0]!=expected_rows-len(quarantine or {}):
            raise ValueError('仓原件条数与平台回执不一致')
        projected=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_route'").fetchone()
        ready=prior and projected and db.execute('SELECT COUNT(*) FROM catalog_route WHERE sha=?',(sha,)).fetchone()[0]==prior[0]+len(quarantine or {})
    if ready:
        return sha,warehouse,prior[0],observed or now()
    count=0
    with table(path,['商品编码'],cancel,used=CATALOG_FIELDS,warehouse_master=True) as (heads,rows):
        # The metadata row controls visibility. An interrupted staging write is
        # replaced only while no finalized catalog references these bytes.
        with repo.connect(write=True) as db:
            # Preserve the original projection when enriching a pre-upgrade catalog.
            db.execute('''CREATE TABLE IF NOT EXISTS catalog_route(
                sha TEXT, sku TEXT, status TEXT, category TEXT, supplier TEXT,
                price REAL, step REAL, PRIMARY KEY(sha,sku))''')
            if not prior:
                db.execute('DELETE FROM catalog_items WHERE sha=?',(sha,))
                db.execute('DELETE FROM catalog_route WHERE sha=?',(sha,))
        # A historical catalog may already be referenced. Enrich only after full
        # validation, in one transaction. Never delete a published projection.
        enrichment=[]
        batch=[];batch_bytes=0
        for line,row,sku,pending in verified_rows(rows,quarantine):
            tags=str(row.get('虚拟分类') or '') if '虚拟分类' in heads else None
            status='资料待核' if pending else str(row.get('商品状态') or '').strip()
            stock=None if pending else number(row.get('可用数'))
            step=row.get('出库箱规')
            unit=1 if step is None or str(step).strip() in ('','/') else number(step)
            batch.append((sha,sku,str(row.get('商品名称') or ''),status,stock,
                          str(row.get('分类') or ''),str(row.get('供应商名称') or ''),tags,line,number(row.get('基本售价')),unit))
            count+=1
            batch_bytes+=len(encoded(batch[-1]).encode('utf-8'))
            if prior:
                r=batch.pop()
                enrichment.append((r[0],r[1],r[3],r[5],r[6],r[9],r[10]))
            elif len(batch)>=1000 or batch_bytes>=4*1024*1024:
                _catalog_batch(repo,batch);batch=[];batch_bytes=0;progress(f'{warehouse}已读取{count}款资料')
        if batch:
            _catalog_batch(repo,batch)
    if count<1 or (expected_rows is not None and count!=expected_rows) or original_hash(path)!=sha:
        raise ValueError('仓原件为空、条数不符或读取期间变化')
    if prior:
        if count!=prior[0]+len(quarantine or {}):
            raise ValueError('仓原件与历史商品条数不一致')
        checkpoint(cancel)
        with repo.connect(write=True) as db:
            db.executemany('INSERT OR IGNORE INTO catalog_route VALUES(?,?,?,?,?,?,?)',enrichment)
    return sha,warehouse,count-len(quarantine or {}),observed or now()


def adopt_catalog(repo, staged):
    with repo.connect(write=True,timeout=.05) as db:
        db.execute('INSERT OR IGNORE INTO catalogs VALUES(?,?,?,?)',staged)
        prior=db.execute('SELECT rows FROM catalogs WHERE sha=? AND warehouse=?',staged[:2]).fetchone()
        if prior[0]!=staged[2]:
            raise ValueError('原仓资料采用凭据与本次校验不一致')
    return staged[0]


def load_catalog(repo, source, warehouse, **values):
    return adopt_catalog(repo,stage_catalog(repo,source,warehouse,**values))


def _catalog_batch(repo,batch):
    resource_check(repo.folder)
    try:
        with repo.connect(write=True) as db:
            db.executemany('INSERT INTO catalog_items VALUES(?,?,?,?,?,?,?,?,?)',(r[:9] for r in batch))
            db.executemany('INSERT INTO catalog_route VALUES(?,?,?,?,?,?,?)',
                           ((r[0],r[1],r[3],r[5],r[6],r[9],r[10]) for r in batch))
    except sqlite3.IntegrityError as exc:
        raise ValueError('仓商品编码重复，不能取第一条或重复扩行') from exc


def _route_pair(sku, item):
    if item is None:
        return {}, {'match':UNMATCHED}
    return ({'E':sku,'S':item['status'],'V':item['price'],'O':item['step'] or 0},
            {'match':MATCHED,'warehouse_available':item['stock']})


def classify(db,sku,route,catalogs,*,limits=None):
    pending=('pending','归属待核',None,'供货路线或所需仓资料缺失')
    if not route or route.get('primary') not in WAREHOUSES:
        return pending
    primary,secondary=route['primary'],route.get('secondary')
    if secondary not in (None,*WAREHOUSES) or secondary==primary:
        return pending
    # None denotes a task frozen before per-store restrictions were captured.
    if limits is not None:
        allowed=filtered(sku,primary,secondary,limits)
        if not allowed:
            return 'local','地采',None,'本店可供货仓均已禁供'
        restricted=len(allowed)<(2 if secondary else 1)
        primary,secondary=allowed[0],allowed[1] if len(allowed)>1 else None
    if any(w not in catalogs for w in (primary,secondary) if w):
        return pending
    query=('SELECT * FROM catalog_items WHERE sha=? AND sku=?' if limits is None else
           '''SELECT c.sha,c.sku,c.name,r.status,c.stock,r.category,r.supplier,c.tags,c.rownum,r.price,r.step
              FROM catalog_items c LEFT JOIN catalog_route r USING(sha,sku) WHERE c.sha=? AND c.sku=?''')
    selected={w:db.execute(query,(catalogs[w],sku)).fetchone() for w in (primary,secondary) if w}
    if any(row is not None and row['status'] in ('资料待核',None) for row in selected.values()):
        return 'pending','归属待核',None,'本次仓资料含待核商品，可用库存未知'
    p=selected[primary]
    state=('无该商品' if p is None else '禁用' if p['status']=='禁用' else
           '可用数待核' if p['stock'] is None else '有货' if p['stock']>0 else '无货')
    match=lambda r:'商品编码精确匹配' if r is not None else '资料未匹配'
    detail=''
    if limits is None:
        target,_=select_warehouse(primary,secondary,state,match(p),match(selected.get(secondary)))
    else:
        main=_route_pair(sku,p)
        other=_route_pair(sku,selected[secondary]) if secondary else None
        target=select_demand_warehouse(primary,secondary,main,other)
        obstacle=disabled_obstacle(main,other)
        if obstacle.endswith('待核'):
            return 'pending','归属待核',None,'主仓商品禁用，'+obstacle
        if restricted:
            detail='已排除禁供仓；'
        elif obstacle:
            detail=obstacle+'；'
    row=selected[target]
    if row is None:
        if not any(r is not None for r in selected.values()):
            return 'local','地采',None,'本次所选供货仓无该商品，按本次地采处理'
        return pending
    return 'center',target,row,detail+f'按已采用供货设置归属{target}；主仓{state}'


def load_store(repo,rid,store,source,*,observed,expected=None,expected_rows=None,cancel=None,progress=lambda _:None,operating=None):
    run=repo.run(rid)
    if run['state'] in {'COMPLETE','PARTIAL','ENDED'}:
        raise ValueError('已发布任务不可重新装载，请创建修订')
    basis=repo.settings(run['basis'])
    names={s['code']:s['name'] for s in basis['stores']}
    if store not in names:
        raise ValueError('原件门店不在本次明确选择范围')
    day=date_of(observed)
    sha=expected or file_hash(source)
    from operating_data.analysis import retained,original_hash
    path=retained(repo,source,sha,cancel,run=rid,platform='ax',scope=store,
                  observed=observed,choice=operating,expected_rows=expected_rows)
    identity=[store,day,observed,sha,run['basis'],run['catalogs'],VERSION,TAG_VERSION]
    limits=None
    if 'supply_limits' in run['external']:
        snapshot=run['external']['supply_limits'].get(store)
        limits=checked(store,snapshot)
        identity.extend([DEMAND_ROUTING_VERSION,snapshot])
    if operating and operating.get('mode')=='active':
        identity.append(operating['ref']['event'])
    if run['external'].get('recalculate'):identity.append(rid)
    sid=digest(identity)
    with repo.connect() as db:
        prior=db.execute('SELECT rows,state FROM store_snapshots WHERE id=?',(sid,)).fetchone()
        for warehouse,source_sha in run['catalogs'].items():
            if not db.execute('SELECT 1 FROM catalogs WHERE sha=? AND warehouse=?',(source_sha,warehouse)).fetchone():
                raise ValueError('仓资料投影尚未完整校验')
    if prior and prior['state']=='READY':
        if expected_rows is not None and prior['rows']!=expected_rows:
            raise ValueError('门店条数与原回执不符')
        repo.store_result(rid,store,sid)
        return sid
    with repo.connect(write=True) as db:
        db.execute('INSERT OR IGNORE INTO store_snapshots(id,store,name,day,observed,source_sha,basis,catalog_set,state) VALUES(?,?,?,?,?,?,?,?,?)',
                   (sid,store,names[store],day,observed,sha,run['basis'],encoded(run['catalogs']),'STAGING'))
        db.execute('DELETE FROM fact_records WHERE snapshot=?',(sid,))
        db.execute('DELETE FROM summaries WHERE snapshot=?',(sid,))
        db.execute('DELETE FROM dimension_summaries WHERE snapshot=?',(sid,))
    profile=basis.get('profile')
    scoped=is_catalog_profile(profile)
    mandatory={(item['warehouse'],item['sku']) if scoped else item['sku'] for item in profile['items']} if profile else None
    count=0;batch=[];batch_bytes=0
    with table(path,['仓库/门店编码','商品编码','月销','可用库存'],cancel,used=STORE_FIELDS) as (heads,rows), repo.connect() as reader:
        for line,row in rows:
            if identifier(row.get('仓库/门店编码'))!=store:
                raise ValueError(f'第{line}行出现其他门店，不能混入本店快照')
            sku=identifier(row.get('商品编码'))
            month,stock,inbound=(number(row.get(k)) for k in ('月销','可用库存','在途库存'))
            # Store stockouts use available stock floored at zero. Keep stock_raw
            # below exactly as supplied, including negatives, for traceability.
            if stock is not None:stock=max(0,stock)
            valid_month=month is not None and month>=0
            eligible=int(month>0) if valid_month else None
            bad=int(not valid_month or eligible==1 and stock is None)
            zero=int(eligible==1 and stock==0)
            source_type,warehouse,product,reason=classify(reader,sku,basis.get('routes',{}).get(store),run['catalogs'],limits=limits)
            tags=product['tags'] if product is not None else None
            if scoped:
                source=profile['warehouses'].get(warehouse)
                if (warehouse,sku) in mandatory:
                    is_must=1
                elif source_type=='local' or source and not source['missing_tag_fields']:
                    is_must=0
                else:
                    is_must=None
            else:
                is_must=int(sku in mandatory) if mandatory is not None else None
            tokens=virtual_tokens(tags)
            retired=int(bool(tokens & RETIRED)) if tokens is not None else None
            assessment=is_assessment(tags)
            category=(product['category'] if product is not None else str(row.get('分类') or '') if source_type=='local' else '') or '类目未提供'
            supplier=(warehouse+' · '+product['supplier'] if product is not None and product['supplier'] else '供货商未提供') if source_type=='center' else '不适用（地采）' if source_type=='local' else '供货商待核'
            errors=[reason]
            if assessment:errors.append('虚拟分类淘便考核（不计入基数）')
            if not valid_month:errors.append('月销缺失、非法或负数，有销基数待核')
            if stock is None:errors.append('门店可用库存缺失或非法，不能当作0')
            if tokens is None:errors.append('虚拟分类依据未取得，剔除视角仍保留此商品')
            fact=(sid,sku,str(row.get('商品名称') or ''),str(row.get('月销') if row.get('月销') is not None else ''),
                  str(row.get('可用库存') if row.get('可用库存') is not None else ''),str(row.get('在途库存') if row.get('在途库存') is not None else ''),
                  month,stock,inbound,eligible,bad,zero,source_type,warehouse,is_must,
                  category,supplier,retired,assessment,tags,'；'.join(errors),line,
                  (product['status'] or '商品状态未提供') if product is not None else '商品状态未提供',
                  str(row.get('补货状态') or '补货状态未提供'))
            batch.append(fact);count+=1;batch_bytes+=len(encoded(fact).encode('utf-8'))
            if len(batch)>=1000 or batch_bytes>=4*1024*1024:
                _facts_batch(repo,batch);batch=[];batch_bytes=0;progress(f'{names[store]}已处理{count}款')
        if batch:_facts_batch(repo,batch)
    checkpoint(cancel)
    if count<1 or expected_rows is not None and count!=expected_rows or original_hash(path)!=sha:
        raise ValueError('门店原件为空、条数与平台不符或读取期间变化，未发布')
    with repo.connect(write=True) as db:
        db.execute('''INSERT INTO dimension_summaries SELECT snapshot,dimension,replen_status,
          CASE WHEN inbound IS NULL OR inbound<0 THEN '在途待核' WHEN inbound>0 THEN '有在途' ELSE '无在途' END,
          count(*),coalesce(sum(eligible),0),sum(zero),sum(bad) FROM fact_records WHERE snapshot=?
          GROUP BY snapshot,dimension,replen_status,4''',(sid,))
        for view in VIEWS:
            ex=exclusion(view)
            db.execute(f'''INSERT INTO summaries SELECT ?,?,
              coalesce(sum(eligible=1 AND NOT ({ex})),0), coalesce(sum(zero=1 AND NOT ({ex})),0),
              coalesce(sum(bad=1 AND NOT ({ex})),0),
              coalesce(sum(eligible=1 AND (retired IS NULL OR assessment IS NULL) AND NOT ({ex})),0),
              coalesce(sum(zero=1 AND (retired IS NULL OR assessment IS NULL) AND NOT ({ex})),0),
              coalesce(sum(eligible=1 AND ({ex})),0), coalesce(sum(zero=1 AND ({ex})),0)
              FROM facts WHERE snapshot=?''',(sid,view,sid))
        db.execute("UPDATE store_snapshots SET state='READY',rows=? WHERE id=?",(count,sid))
    repo.store_result(rid,store,sid)
    return sid


def _facts_batch(repo,batch):
    resource_check(repo.folder)
    try:
        with repo.connect(write=True) as db:
            dimensions={};records=[]
            for fact in batch:
                values=(*fact[12:21],fact[22]);key=digest(values)
                if key not in dimensions:
                    db.execute('INSERT OR IGNORE INTO fact_dimensions(digest,source,warehouse,mandatory,category,supplier,retired,assessment,tags,error,product_status) VALUES('+','.join('?' for _ in range(11))+')',(key,*values))
                    dimensions[key]=db.execute('SELECT id FROM fact_dimensions WHERE digest=?',(key,)).fetchone()[0]
                records.append((*fact[:12],dimensions[key],fact[21],fact[23]))
            db.executemany('INSERT INTO fact_records VALUES('+','.join('?' for _ in range(15))+')',records)
    except sqlite3.IntegrityError as exc:
        raise ValueError('同店商品编码重复，未发布；请核对原件完整性') from exc
