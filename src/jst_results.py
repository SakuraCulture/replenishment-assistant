"""Persistent generation results and frozen export scopes. No allocation writes.

The SQLite projection cache is disposable. Business snapshots and export code
remain the existing sources of truth; exporting only appends export events.
"""
import copy
import hashlib
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
import work_repository as wr
import lifecycle_home
from lifecycle_facts import legacy_return
from lifecycle_routes import demand_stage
from lifecycle_rules import basis_token
from lifecycle_stages import TITLES
from lifecycle_store import exists, latest_version
from warehouse_execution import validate_visibility
from jst_order_guards import allocation_gate
import jst_order_store as orders
import jst_exports
import jst_batch_store as batches
import jst_review as review
from history_read import identity
from runtime_support import checkpoint
from export_progress import RowProgress


def key(h):return (h['oid'],h['warehouse'])
def connect(path):return sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)


def project(p):
    m=review.metrics([(p['head'],r) for r in p['rows']]);flags={}
    requested, supplied = Decimal(0), Decimal(0)
    missing_quantity = known = 0
    pending_demand = Decimal(0)
    for r in p['rows']:
        want,q,price,amount=[review.number(r.get(k)) for k in ('demand','quantity','price','amount')]
        q=review.verified_quantity(r)
        bits=flags.setdefault(r['sku'],[False,False,False,False])
        bits[3] |= want is None or q is None
        bits[0] |= q is not None and q>0;bits[1] |= want is not None and q is not None and q<want
        bits[2] |= any(n is None for n in (want,q,price,amount))
        if want is None or q is None:
            missing_quantity += 1
            pending_demand += want or Decimal(0)
        else:
            known += 1
            requested += want
            supplied += q
    return {'quantities': None if missing_quantity and not known else [str(requested), str(supplied)],
            'pending_demand':str(pending_demand), 'pending_rows':missing_quantity,
            'amounts':{k:str(m[k]) for k in ('demand','allocated','reduced','increased')},'priced_rows':m['priced_rows'],'flags':flags,
            'position':p['position'],'saved':p['saved'],'bid':p['bid'],'head':p['head'],
            'return':p['basis']['dependencies'].get(p['basis']['stage']),'demand_stage':p['basis']['stage'],'signed_products':p.get('signed_products'),
            'batch_id':p.get('batch_id')}


def aggregate(records):
    amounts={k:Decimal(0) for k in ('demand','allocated','reduced','increased')};flags={};priced=0
    requested, supplied = Decimal(0), Decimal(0)
    known_quantity = missing_quantity = 0
    pending = Decimal(0)
    for r in records:
        p=r.get('projection')
        if not p:continue
        for k in amounts:amounts[k]+=Decimal(p['amounts'][k])
        priced+=p['priced_rows']
        values = p.get('quantities')
        pending += Decimal(p.get('pending_demand','0'))
        missing_quantity += p.get('pending_rows',int(values is None))
        if values is not None:
            requested += Decimal(values[0])
            supplied += Decimal(values[1])
            known_quantity += 1
        for sku,bits in p['flags'].items():
            current=flags.setdefault((r['head']['store'],sku),[False,False,False,False])
            for i,b in enumerate(bits):current[i] |= b
    return {**amounts,'quantities': (requested, supplied) if known_quantity else None,
            'quantity_missing': missing_quantity, 'pending_demand':pending, 'rate':amounts['allocated']/amounts['demand'] if amounts['demand'] else None,'priced_rows':priced,
            'sku':len(flags),'arranged':sum(b[0] for b in flags.values()),'reduced_sku':sum(b[1] for b in flags.values()),
            'unallocated':sum(not b[0] and not b[3] for b in flags.values()),'unknown':sum(b[2] for b in flags.values())}


def cached_projection(idx,source_id,gid,digest,loader):
    k=wr.dumps([6,source_id,gid,digest]);hit=idx.execute('SELECT payload,sha FROM jst_result_projection WHERE k=?',(k,)).fetchone()
    if hit and hashlib.sha256(hit[0].encode()).hexdigest()==hit[1]:return wr.loads(hit[0])
    p=loader();value=project(p);raw=wr.dumps(value)
    idx.execute('INSERT OR REPLACE INTO jst_result_projection VALUES(?,?,?)',(k,raw,hashlib.sha256(raw.encode()).hexdigest()));idx.commit()
    return value


def return_token(db,h,p=None):
    stage=demand_stage(db,h)
    if exists(db):
        row=latest_version(db, h, stage)
        if row:return {'version':row[0],'digest':row[1]}
    if p and p.get('signed_products'):
        legacy=legacy_return(db,h,p['signed_products'])
        if legacy and legacy['complete']:return basis_token(legacy)
    return None


def generation_basis(db, head, gid, projection, healthy):
    lock = orders.locked(db, head) == gid
    current = (batches.state(db, projection['batch_id'], head['warehouse']) if projection.get('batch_id')
               else orders.state(db, head['warehouse']))
    token = return_token(db, head, projection)
    valid = head['revision'] == projection['head']['revision'] and token == projection['return'] and healthy
    stock_same = current and current[0] == projection['bid']
    return lock, current, token, valid, stock_same


def read(path,cache,day,scope=None,progress=lambda _:None,cancel=None,batch_id=None,date_end=None,*,platform_tracking=False,order_kind='normal_model',batch_details=False,scope_refs=None):
    date.fromisoformat(day);checkpoint(cancel)
    cache=Path(cache);cache.parent.mkdir(parents=True,exist_ok=True)
    def home_progress(p):progress(RowProgress('读取本批订单',p['done'],p['total']))
    batch_members=None
    if batch_id:
        with closing(connect(path)) as db:batch_context=batches.context(db,batch_id,load_stock=False)
        batch_members={key(m['head']):m for m in batch_context['members']}
        days=[m['head']['day'] for m in batch_context['members']];day=min(days);date_end=max(days)
    date_end=date_end or day;date.fromisoformat(date_end)
    base=lifecycle_home.read(path,cache,{'from':day,'to':date_end,'all_records':True,'_with_tokens':batch_details,'platform_tracking':platform_tracking,'order_kind':order_kind},cancel,home_progress)
    selected={tuple(k) for k in scope} if scope is not None else None
    from order_keys import selected_reference
    refs = {tuple(ref) for ref in scope_refs} if scope_refs is not None else None
    heads=[h for h in base['records'] if (selected is None or key(h) in selected)
           and (batch_members is None or key(h) in batch_members) and selected_reference(h, refs)]
    source_id=identity(path);records=[]
    with closing(connect(path)) as db,closing(sqlite3.connect(cache)) as idx:
        db.execute('BEGIN')
        idx.execute('CREATE TABLE IF NOT EXISTS jst_result_projection(k TEXT PRIMARY KEY,payload TEXT,sha TEXT)')
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tasks={};events={};last_export={};active={};other_batch=set()
        automatic={}
        if 'jst_auto_orders' in tables:
            for h in heads:
                row=db.execute("""SELECT internal,online,gid,stage,
                    CASE WHEN stage='PREVIEWED' THEN json_extract(proof,'$.one_click_review')=sequence END
                    FROM jst_auto_orders WHERE oid=? AND warehouse=?""",key(h)).fetchone()
                if row:automatic[key(h)]=row
        if 'jst_tasks' in tables:
            for raw,token,status,message in db.execute('SELECT head,token,status,message FROM jst_tasks ORDER BY created,rowid'):
                h=wr.loads(raw)
                if day<=h['day']<=date_end:tasks[key(h)]={'token':wr.loads(token),'status':status,'message':message}
        if orders.exists(db):
            for oid,wh,gid,digest,seq in db.execute('SELECT a.oid,a.warehouse,a.gid,g.digest,g.rowid FROM jst_active a JOIN jst_generations g ON a.gid=g.gid WHERE g.day BETWEEN ? AND ? ORDER BY g.rowid',(day,date_end)):
                if batch_id and (oid,wh) not in batch_members:continue
                if batch_id and batches.generation_batch(db,gid)!=batch_id:
                    other_batch.add((oid,wh));continue
                active[(oid,wh)]=(gid,digest,seq)
            legacy_runs={}
            for eid,at,oid,wh,action,raw in db.execute('SELECT id,at,oid,warehouse,action,detail FROM jst_events WHERE day BETWEEN ? AND ? ORDER BY id',(day,date_end)):
                if action=='导出聚水潭订单':
                    detail=wr.loads(raw);last_export[detail['gid']]=at
                elif action in ('生成聚水潭订单','库存不足未生成','手动确认为零分配','撤销未下单生成单'):
                    if batch_id:
                        member=batch_members.get((oid,wh))
                        if (not member or member['status']!='done' or member['message']!=batches.ZERO_OUTCOME
                                or action not in ('库存不足未生成','手动确认为零分配')):
                            continue
                        detail=wr.loads(raw);owner=detail.get('batch_id')
                        if 'batch_id' not in detail:
                            runid=detail['runid']
                            if runid not in legacy_runs:
                                row=db.execute("SELECT json_extract(payload,'$.batch_id') FROM jst_runs WHERE runid=?",(runid,)).fetchone()
                                legacy_runs[runid]=row[0] if row else None
                            owner=legacy_runs[runid]
                        if owner!=batch_id:continue
                    events[(oid,wh)]=(eid,action,raw)
        from allocation_visit import stamp
        for n,h in enumerate(heads):
            checkpoint(cancel);validate_visibility(db,h)
            item={'head':h,'gid':None,'projection':None,'state':'pending','reason':'等待生成','locked':False,'last_export':'—','sequence':None}
            item['allocation_stamp'] = stamp(db, h)
            if key(h) in automatic:
                internal,online,gid,stage,pending_review=automatic[key(h)]
                if internal is not None:item['auto_internal']=internal
                item['automatic_order']={'online':online,'gid':gid,'stage':stage}
            token=return_token(db,h);task=tasks.get(key(h));hit=active.get(key(h))
            if batch_details:
                member = batch_members.get(key(h)) if batch_members else None
                item['assignment_task'] = {'status': member['status'], 'message': member['message']} if member else task
            demand=demand_stage(db,h)
            if not h['present'].get(demand):
                if not h['present'].get('return') and not h.get('legacy_return'):
                    item.update(state='waiting', reason='待门店回传，收到完整回传后到「回传处理」确认')
                else:
                    item.update(state='waiting',reason='尚未确认'+TITLES[demand]+'，请先处理该环节')
            elif not h['health'].get(demand):
                item.update(state='stale',reason=TITLES[demand]+'依据已变化，请重新核对')
            elif task and task['token']==token:
                item['reason']=task['message']
                if task['status'] in ('waiting','cancelled'):item['state']='waiting'
            if hit:
                gid,digest,seq=hit
                def loader(g=gid):
                    return orders.decode(db.execute('SELECT payload,digest FROM jst_generations WHERE gid=?',(g,)).fetchone())
                p=cached_projection(idx,source_id,gid,digest,loader)
                lock,current,token,valid,stock_same=generation_basis(db,h,gid,p,h['health'].get(demand))
                item.update(gid=gid,generation_digest=digest,projection=p,locked=lock,sequence=seq,
                            state='ready' if valid and (stock_same or lock) else 'stale',
                            reason='可导出' if valid and (stock_same or lock) else '仓资料已更新，请核对当时分配' if valid else '回传或签发依据已变化，请重新核对',
                            last_export=last_export.get(gid,'未导出'),return_token=token,current_bid=current[0] if current else None,batch_id=p.get('batch_id'))
                if item['state']=='stale' and h['health'].get(demand) and h['revision']==p['head']['revision']:
                    item['reason']='旧分配依据已变化，请勾选后重新分配'
            elif key(h) in events and events[key(h)][1] in ('库存不足未生成','手动确认为零分配'):
                eid,_,raw=events[key(h)];event=wr.loads(raw)
                run=orders.decode(db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?',(event['runid'],)).fetchone())
                p=next((p for p in run['plans'] if key(p['head'])==key(h)),None) if run else None
                if p and batch_id and p.get('batch_id')!=batch_id:p=None
                if p and key(h) in other_batch:
                    pr=cached_projection(idx,source_id,'zero:'+str(eid),orders.digest(p),lambda:p)
                    pending=any(r.get('issue') for r in p['rows'])
                    reason=('原批有待核资料' if pending else '原批分配为0')+'，本单已有其他批次生成结果'
                    item.update(state='zero',reason=reason,projection=pr,batch_id=batch_id)
                    if pending and item.get('assignment_task'):
                        item['assignment_task']['message']=reason
                elif p and p.get('batch_id') and (not batch_id or p['batch_id']==batch_id) and h['revision']==p['head']['revision']:
                    item.update(batch_id=p['batch_id'],original_zero=True)
                    if h['health'].get(demand) and p['basis']['dependencies'].get(p['basis']['stage'])!=return_token(db,h,p):
                        item.update(state='stale',reason='回传已更新，上次为零分配，请勾选后重新分配')
                if p and key(h) not in other_batch and h['health'].get(demand) and p['head']['revision']==h['revision'] and p['basis']['dependencies'].get(p['basis']['stage'])==return_token(db,h,p):
                    pr=cached_projection(idx,source_id,'zero:'+str(eid),orders.digest(p),lambda:p)
                    current=batches.state(db,p['batch_id'],h['warehouse']) if p.get('batch_id') else orders.state(db,h['warehouse']);valid=current and current[0]==p['bid']
                    if order_kind == 'normal_model':
                        from daily_supply import review_zero,external
                        reason=review_zero(db,h,p['rows'],manual=events[key(h)][1]=='手动确认为零分配')
                        item.update(state='stale' if reason and not external(db,h) else 'zero',
                                    reason=reason or '本轮无可供，缺口已留存',
                                    projection=pr,batch_id=p.get('batch_id'))
                        if reason and item.get('assignment_task'):
                            item['assignment_task']['message']=reason
                    else:
                        item.update(state='zero' if valid else 'stale',reason='分配为0，无下单商品' if valid else '上次分配为0，仓资料已更新，请重新核对',projection=pr,batch_id=p.get('batch_id'))
            if not hit and key(h) in events and events[key(h)][1]=='撤销未下单生成单' and item['state'] in ('pending','waiting'):
                item.update(state='pending',reason='旧分配已撤销，可准备新分配批次',withdrawn=True)
            if not hit and h['present']['return'] and h['next'] is None and not h['present']['payment']:
                item.update(state='zero',reason='运营已确认无要货，无需分配' if demand=='operations' and h['health'].get(demand) else '回传无要货，无需生成')
            if h['present'].get('payment') or h['present'].get('receipt'):
                try:
                    blocker, previous = allocation_gate(db, h, item['gid'], correction=True)
                except (ValueError, KeyError, TypeError):
                    blocker, previous = '付款或实收依据待核，请查看原单', None
                if previous and not previous.get('redo'):
                    if item['state'] in ('ready', 'zero'):
                        item['replacement_blocker'] = '本次分配已保存，请重新核对实际付款'
                        item['reason'] = item['replacement_blocker']
                    else:
                        item['paid_correction'] = True
                        item['reason'] = ('旧付款保留。请按原批重新分配，再核对实际付款。' if item.get('batch_id')
                                          else '旧付款保留，原分配批次缺失。请先核对原付款与分配依据。')
                elif blocker:
                    item['replacement_blocker'] = blocker
                    if item['state']=='stale':
                        item['reason'] = blocker
            if item['gid']:
                from daily_order_rounds import hold, hold_note
                if protected:=hold(db,item['gid']):
                    item.update(state='stale', hold_since=protected['hold_since'],held_quantity=protected['summary']['quantity'],
                                hold_token=protected.get('hold_token',protected['hold_since']),
                                reason=hold_note(protected)+' '+(item.get('replacement_blocker') or ''))
            if (item.get('automatic_order') and pending_review and not item.get('auto_internal')
                    and item['state']=='ready' and item['automatic_order']['gid']==item['gid']):
                item['one_click_pending']=True
            records.append(item);progress(RowProgress('汇总门店结果',n+1,len(heads)))
    # Actual generation insertion order preserves run/position order across grouped stores.
    if batch_id:
        positions={key(m['head']):m['position'] for m in batch_context['members']}
        records.sort(key=lambda r:positions[key(r['head'])])
    else:records.sort(key=lambda r:(r['sequence'] is None,r['sequence'] or r['head']['list_position']))
    grouped={}
    for r in records:
        h=r['head'];g=grouped.setdefault(h['store'],{'store':h['store'],'name':h['name'],'records':[]});g['records'].append(r)
    for g in grouped.values():g['metrics']=aggregate([r for r in g['records'] if r['state'] in ('ready','zero')])
    display = {}
    if batch_details:
        from daily_batch import project_headers
        projection = {**base, 'records':[dict(h) for h in base['records']]}
        navigation = project_headers(path, projection, cancel, track_platform=platform_tracking)
        display['navigation'] = [{k:h[k] for k in ('warehouse','store','name','number','next','platform_tracking')
                                  if k in h} for h in navigation]
        display['batch_headers'] = batches.listing(path, cancel=cancel)
        if batch_id:
            display['batch_stock_keys'] = {wh: values[0] for wh, values in batch_context['states'].items()}
    return {'day':day,'date_end':date_end,'batch_id':batch_id,'batch_label':batch_context['label'] if batch_id else None,
            **display,
            'batch_pending':sum(m['status'] in ('pending','failed') for m in batch_context['members']) if batch_id else 0,
            'scope':scope,'records':records,'groups':list(grouped.values()),
            'metrics':aggregate([r for r in records if r['state'] in ('ready','zero')]),
            'counts':{s:sum(r['state']==s for r in records) for s in ('ready','zero','pending','waiting','stale')}}


def export_plan(data,chosen=None,allow_old=False):
    wanted={tuple(k) for k in chosen} if chosen is not None else None
    rows=[r for r in data['records'] if r['gid'] and (r['state']=='ready' or allow_old and r['state']=='stale') and (wanted is None or key(r['head']) in wanted)]
    return {'day':data['day'],'entries':copy.deepcopy(rows),'allow_old':allow_old}


def validate_export(db,plan,cancel=None):
    if not plan['entries']:raise ValueError('没有可导出的已保存结果')
    for r in plan['entries']:
        checkpoint(cancel);h=r['head'];validate_visibility(db,h)
        current=batches.state(db,r['batch_id'],h['warehouse']) if r.get('batch_id') else orders.state(db,h['warehouse'])
        digest=db.execute('SELECT digest FROM jst_generations WHERE gid=?',(r['gid'],)).fetchone()
        if (orders.active(db,h)!=r['gid'] or digest!=(r['generation_digest'],)
                or return_token(db,h,r['projection'])!=r['return_token']
                or (orders.locked(db,h)==r['gid'])!=r['locked']
                or (current[0] if current else None)!=r['current_bid']):
            raise wr.Conflict('结果或依据已更新，请刷新后再导出：'+h['number'])
        if r['state']!='ready' and not plan['allow_old']:raise ValueError('需核对的结果不能混入普通导出')


def export(path,plan,folder,progress=lambda _:None,cancel=None):
    checkpoint(cancel)
    with closing(connect(path)) as db:
        db.execute('BEGIN');validate_export(db,plan,cancel)
    gids=[r['gid'] for r in plan['entries']]
    receipt=jst_exports.export(path,gids,folder,progress,cancel,historical=plan['allow_old'])
    done={f['gid'] for f in receipt['files']};receipt['remaining']=[g for g in gids if g not in done]
    receipt['total']=len(gids);return receipt


def detail(path,gids,progress=lambda _:None,cancel=None):
    out=[]
    for i,g in enumerate(gids):
        checkpoint(cancel);out.append(orders.get(path,g,cancel=cancel));progress(RowProgress('读取本店商品',i+1,len(gids)))
    return out
