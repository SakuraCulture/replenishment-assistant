"""Frozen store targets and a revision index. Never creates a platform job."""
from collections import defaultdict
from decimal import Decimal
import json

import special_plans as plans
import result_semantics as sem
import policy_purchase as purchase
from daily_policy import dec, contribution
from work_repository import Conflict, dumps

TABLE = 'daily_policy_orders'


def signed(db, head):
    if not plans.exists(db,TABLE):return {}
    record=db.execute('SELECT body,sha FROM daily_policy_orders WHERE oid=? AND warehouse=? AND revision=?',
                      (head['oid'],head['warehouse'],head['revision'])).fetchone()
    if not record:return {}
    body=json.loads(record[0])
    if plans.digest(body)!=record[1]:raise Conflict('政策签发依据校验失败')
    return body


def stages(db,head,links=None):
    """A verified PO fixes this round's quantities. Receipts are separate facts."""
    import order_lifecycle as lc
    import jst_order_store as jst
    route,docs=lc.read_documents(db,head)
    view=lc.snapshot_state(head,route,docs,None)
    head['policy_received']=view['health'].get('receipt',False)
    head['policy_paid']=view['health'].get('payment',False)
    if links is None:links=purchase.bindings(db,[head])
    final=purchase.resolve(db,head,links.get(head['number']),docs.get('payment'),view['health'].get('payment'))
    if final:return final
    from lifecycle_rules import basis_token
    upstream=[k for k in ('return','operations') if k in route]
    tokens={k:basis_token(docs.get(k)) for k in upstream}
    for stage,title in (('payment','付款'),(lc.JST_ORDER,'下单'),
                        ('allocation','实配'),('operations','运营'),('return','回传')):
        if stage=='allocation':
            gid=jst.active(db,head)
            if gid:
                plan=jst.decode(db.execute('SELECT payload,digest FROM jst_generations WHERE gid=?',(gid,)).fetchone())
                if (plan and plan['head']['revision']==head['revision']
                    and all(view['health'].get(k) for k in upstream)
                    and plan['basis']['dependencies']==tokens):
                    return title,{r['sku']:r.get('quantity') if not r.get('issue') else None for r in plan['rows']}
            elif all(view['health'].get(k) for k in upstream):
                from daily_supply import saved_zero
                zero = saved_zero(db,head,tokens)
                if zero:
                    return '实配',{r['sku']:None if r.get('issue') else r['quantity'] for r in zero['rows']}
        elif view['health'].get(stage):
            return title,{r['sku']:r.get('base_quantity') for r in docs[stage]['payload']['rows']}
        elif stage=='operations' and view['health'].get('return'):
            continue
        elif docs.get(stage):
            return '依据待核',{}
    return '签发',None


def history_heads(db,store,skip_day=None,*,plan=None,version=None,latest=False):
    if not plans.exists(db,TABLE):return []
    stores=[store] if isinstance(store,str) else list(store)
    query="""SELECT l.oid,l.warehouse,l.revision,l.number,l.day,r.identity_digest,h.child_revision,l.store
        FROM daily_policy_orders l JOIN warehouse_execution_heads h
        ON h.oid=l.oid AND h.warehouse=l.warehouse AND h.source_revision=l.revision
        JOIN warehouse_execution_revisions r ON r.oid=l.oid AND r.warehouse=l.warehouse AND r.source_revision=l.revision
        WHERE l.store IN (SELECT value FROM json_each(?)) AND h.state='active'"""
    args=[json.dumps(stores)]
    if skip_day is not None:query+=' AND l.day<>?';args.append(skip_day)
    if plan is not None:
        query+=""" AND EXISTS(SELECT 1 FROM json_each(l.body) s, json_each(s.value,'$.targets') a
                  WHERE json_extract(a.value,'$.plan')=?"""
        args.append(plan)
        if version is not None:query+=" AND json_extract(a.value,'$.version')=?";args.append(version)
        query+=")"
    heads=[dict(zip(('oid','warehouse','revision','number','day','digest','child_revision','store'),r))
           for r in db.execute(query+' ORDER BY l.day,l.number',args)]
    if latest and heads:heads=[h for h in heads if h['day']==heads[-1]['day']]
    return heads


def head_events(db,h,links,*,plan=None,version=None):
    status,values=stages(db,h,links)
    for sku,info in signed(db,h).items():
        value=info['signed'] if values is None else values.get(sku, None if status=='依据待核' else 0)
        for a in info['targets']:
            if plan is not None and a['plan']!=plan:continue
            if version is not None and a['version']!=version:continue
            amount=None
            if value is not None:
                amount=dec(value)
                if a['kind']=='extra':
                    amount=min(max(0,amount-dec(info['daily'])),dec(info['increment']))
                amount=min(amount,dec(a['remaining']))
            yield h,sku,a,status,value,amount,info


def history(db,store,skip_day=None,*,plan=None,version=None,latest=False):
    heads=history_heads(db,store,skip_day,plan=plan,version=version,latest=latest)
    links=purchase.bindings(db,heads)
    for h in heads:
        yield from head_events(db,h,links,plan=plan,version=version)


def freeze(db,stores,day,*,include_basis=True):
    if not plans.enabled(db,'policy'):return {}
    from policy_calculation import current_bodies
    from policy_revision import credit_issue
    at=plans.instant(plans.now())
    selected=set(stores)
    result=defaultdict(list)
    for body in current_bodies(db):
        if body.get('execution')!='daily' or not plans.in_window(body,{},at):continue
        if not (body['start'][:10]<=day<=body['end'][:10]):continue
        basis={}
        if include_basis:
            published=db.execute('SELECT reason FROM special_versions WHERE plan=? AND version=?',
                                 (body['plan'],body['version'])).fetchone()
            if published and published[0] and published[0].strip() not in ('','首次发布'):
                basis['version_reason']=published[0].strip()
        replies={}
        for store,seq,data,sha in db.execute('SELECT store,seq,body,sha FROM special_confirmations WHERE plan=? AND version=? ORDER BY seq',
                                          (body['plan'],body['version'])):
            values=json.loads(data)
            if plans.digest(values)!=sha:raise Conflict('政策门店回复校验失败')
            replies[store]=(seq,values)
        for line in body['lines']:
            s=line['store']
            if s not in selected or not plans.in_window(body,line,at) or not dec(line['target']):continue
            reply=replies.get(s)
            chosen=reply[1].get(line['id'],'0') if reply else line['target']
            if not dec(chosen):continue
            per_line=body['mode']==plans.LINE_PLAN
            kind=(plans.LINE_KINDS[line['goal_type']] if per_line else
                  'holding' if body['mode'] in ('持有下限','任选款') else
                  'extra' if body.get('additional') else 'increment')
            fields=('id','sku','warehouse','unit','source_row','strict','round_up','kit','auto_warehouse')
            result[s].append({**{k:line[k] for k in fields if k in line},
                **({'quantity_basis':body['quantity_basis']} if 'quantity_basis' in body else {}),
                **{k:body[k] for k in ('plan','title','mode','version','k','maintain','start','end')},
                **({'mode':'持有下限' if kind=='holding' else '固定新增',
                    'maintain':kind=='holding','goal_type':line['goal_type'],
                    'store_name':line.get('store_name',''),'name':line.get('name','')} if per_line else {}),
                **({'policy_reason':line['reason'].strip()} if include_basis and
                   isinstance(line.get('reason'),str) and line['reason'].strip() else {}),
                **basis,'kind':kind,'chosen':chosen,'reply':reply[0] if reply else 0,
                'binding':[line[k] for k in ('merchant','account','shop','supplier','currency','settlement')],
                'hold':'等待门店确认' if body['require_confirmation'] and not reply else '',
                'used':'0','pending':False,'reached':False})
    groups=defaultdict(list)
    for store,targets in result.items():
        for a in targets:groups[store,a['sku']].append(a)
    for h,sku,old,status,value,amount,_ in history(db,result):
        for a in groups.get((h['store'],sku),()):
            if h['day']==day and not (h['policy_paid'] or h['policy_received'] or status==purchase.DONE):
                # A same-day unsigned correction replaces its own eligible warehouse head.
                # A revised type or route must still resolve the older in-flight original.
                if (old['plan']==a['plan'] and old['id']==a['id'] and old['version']!=a['version']
                        and amount!=0 and (issue := credit_issue(a,old,None))):
                    a['hold']=issue
                continue
            # An outstanding order may already be counted in the new stock sample.
            # Guard double ordering independently of the previous round's PO credit.
            if a['kind']=='holding' and not h['policy_received'] and (value is None or dec(value)>0):
                a['pending']=True
            if old['plan']!=a['plan'] or old['id']!=a['id']:continue
            if issue := credit_issue(a,old,None):
                if amount != 0:
                    a['hold']=issue
            elif amount is None:
                a['hold']='原单 '+h['number']+' 依据待核'
            elif a['kind']=='holding':
                if old.get('observed') is not None:
                    held=dec(old['observed'])+(amount if status==purchase.DONE else 0)
                    if held>=dec(a['chosen']):a['reached']=True
            else:
                a['used']=str(dec(a['used'])+amount)
    for items in groups.values():
        if len({x['warehouse'] for x in items if not x.get('auto_warehouse')})>1:
            for x in items:x['hold']='同店同款指定仓冲突'
    return dict(result)


def attach(path,jobs,day):
    with plans.connection(path) as db:
        attach_on(db,jobs,day)


def attach_on(db,jobs,day):
    frozen=freeze(db,jobs,day)
    from holiday_scenes import freeze as freeze_scenes
    for settings in jobs.values():
        settings.pop('holiday_scenes',None)
    freeze_scenes(db,jobs,day)
    from product_strategies import attach as attach_product_holding
    attach_product_holding(db, jobs, day)
    from supply_exceptions import attach as attach_supply
    attach_supply(db, jobs)
    for store,settings in jobs.items():
        settings.pop('daily_policies',None)
        if store in frozen:settings['daily_policies']=frozen[store]


def publish(db,result,children,day):
    saved=result.get('effective_settings',{}).get('daily_policies')
    if not saved:return
    store=result['store']
    # Older frozen tasks did not carry the publication text. Never backfill
    # it from a later version. All original identity/progress checks still apply.
    latest=freeze(db,(store,),day,include_basis=any('version_reason' in a or 'policy_reason' in a for a in saved)).get(store,[])
    for head in children:
        wh=head['warehouse']
        selected={d['E'] for d in result['rows'] if d.get('AU')==wh}
        def relevant(lines):
            return [a for a in lines if (a['sku'] in selected if a.get('auto_warehouse') else a['warehouse']==wh) or a['mode']=='任选款']
        if relevant(saved)!=relevant(latest):
            raise Conflict('本店政策版本、时段、回复或原单进度已变化，请重新计算再签发')
        body={}
        for d in result['rows']:
            info=d.get('_daily_policy')
            if d.get('AU')!=wh or not info:continue
            sku=d['E']
            if sku in body:raise Conflict('重复签发政策商品 '+sku)
            body[sku]={k:info[k] for k in ('daily','base','goal','leader','targets')}
            body[sku].update(signed=sem.order_quantity(d),increment=str(contribution(d)))
        if not body:continue
        db.execute("""CREATE TABLE IF NOT EXISTS daily_policy_orders(
            oid TEXT, warehouse TEXT,revision INTEGER,store TEXT,day TEXT,number TEXT,sha TEXT,body TEXT,
            PRIMARY KEY(oid,warehouse,revision))""")
        db.execute('CREATE INDEX IF NOT EXISTS daily_policy_store ON daily_policy_orders(store,day)')
        existing=signed(db,head)
        if existing:
            if body!=existing:raise Conflict('同一签发版本已有不同政策依据')
            continue
        db.execute('INSERT INTO daily_policy_orders VALUES(?,?,?,?,?,?,?,?)',
                   (head['oid'],wh,head['revision'],store,day,head['number'],plans.digest(body),dumps(body)))
