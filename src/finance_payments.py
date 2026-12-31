"""Human financial confirmation, persistent intake and atomic purchase hand-off.

Business lines are saved by the regular lifecycle writer. The intake table is
only a draft. It cannot mark an order paid. The receipt table is committed in
the very same transaction as the payment version, audit and preview request.
"""
from io_stages import timed
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3

import finance_files
import finance_matching as matching
import jst_auto_order_store as orders
import lifecycle_store as store
import lifecycle_rules as rules
import order_lifecycle as lifecycle
import payment_correction as effects
import work_repository as wr
from runtime_support import checkpoint
from workbench_writer import transaction


def digest(data):
    return sha256(wr.dumps(data).encode()).hexdigest()


def header(head):
    return {k:head[k] for k in ('oid','revision','warehouse','number','digest','visibility_token','execution_epoch')
            if k in head}


def _schema(db):
    store.schema(db)
    db.execute("""CREATE TABLE IF NOT EXISTS daily_finance_reviews(
        oid TEXT, warehouse TEXT, online TEXT, gid TEXT, revision INTEGER, base TEXT,
        review_id TEXT, sources TEXT, issue TEXT, saved TEXT, PRIMARY KEY(oid,warehouse))""")
    db.execute("""CREATE TABLE IF NOT EXISTS daily_finance_receipts(
        operation TEXT PRIMARY KEY,oid TEXT,warehouse TEXT,review_id TEXT,receipt TEXT,
        saved TEXT,approval TEXT)""")


def _version(db,h):
    return rules.basis_token(lifecycle.current(db,h,'payment',include_superseded=True))


def _key(item):
    doc=item.get('finance',{})
    return digest([header(item['head']),item['online'],item['base'],item['gid'],
                   doc.get('signature'),doc.get('actual_version'),item['file_keys'],item.get('issue')])


def _mark(item,reason):
    item['issue']=reason
    item.pop('plan',None)


@timed
def _prepare(db,item):
    online=item['online']
    order=matching.identity(db,online)
    head=matching.current_head(db,order)
    if header(head)!=header(item['head']):
        raise wr.Conflict('原仓单或签发版本已变化，请按原单核对')
    h = dict(head)
    item.update(head=h,gid=order['gid'],base=_version(db,h),internal=order['internal'])
    item['file_keys']=sorted({r['file']['sha'] for r in item['lines']})
    if item.get('issue'):
        return
    actual=lifecycle.current(db,h,rules.JST_ORDER)
    if actual and actual['payload'].get('reference',{}).get('online')!=online:
        raise ValueError('平台原单明细属于其他执行版本，请先核对原单')
    doc=matching.summarize(item,order,actual)
    # Consume the delegated lifecycle rules, including item admission,
    # stage dependencies, allocation fences and old payment version.
    files=[item['lines'][0]['file']]
    if 'products' not in h:
        h['products']={sku:dict(sku=sku,quantity=qty,price=price) for sku,qty,price in order['payload']['lines']}
    plan=lifecycle.make_plan(db,h,'payment',item['raw_rows'],files,finance=doc)
    if plan['payload']['pending']:
        raise ValueError('上游依据或付款数量尚未核准，请先核实仓单')
    from aoxiang_payment_preflight import payment_row_status
    issue,why=payment_row_status(plan)
    if issue=='PAYMENT_PENDING':
        raise ValueError(why)
    if issue=='PAYMENT_ZERO_QUANTITY':
        item['hold']='本单全部明确未付款，无需生成采购'
    if lifecycle.current(db,h,'receipt',include_superseded=True):
        item['hold']='已留存实收，仅核对原采购和差额，不自动重建'
    item['plan']=plan
    item['duplicate']=not plan['changed']
    item['correcting']=bool(plan['expected'] and plan['changed'])
    item['needs_extra']=bool(plan['payload']['extra'] or any(
        '新增商品' in r['reasons'] for r in doc['differences']))


def _impact(path,items,cancel):
    impacts=effects.collect(path,[r['plan'] for r in items if r.get('plan')],cancel=cancel)
    lookup={item['head'].get('number'):item for item in items}
    for effect in impacts:
        item=lookup[effect['head']['number']]
        info=effect['values']
        item.setdefault('impacts',[]).append(info)
        if info[-1]!=effects.PREVIEW:
            item['hold']=str(info[3])+' · '+info[-1]


def _record(path,items,files,restored,cancel,progress):
    raw={}
    if restored is None:
        for file in files:
            checkpoint(cancel)
            content=Path(file['path']).read_bytes()
            if sha256(content).hexdigest()!=file['sha']:
                raise ValueError(file['name']+' 读取时发生变化，未更新付款范围')
            raw[file['sha']]=content
    with transaction(path,cancel,operation='finance.review',progress=progress) as db:
        _schema(db)
        retained=set()
        for item in items:
            if not item.get('gid') or item.get('outside'):
                continue
            checkpoint(cancel)
            h=item['head']
            if _version(db,h)!=item['base']:
                _mark(item,'付款版本已变化，刷新后再核对原单')
                continue
            refs=[{k:f[k] for k in ('name','sha')} for f in files if f['sha'] in item['file_keys']]
            token=item['review_id']=_key(item)
            item['operation']=digest([token,(item.get('plan') or {}).get('digest')])
            if restored is not None:
                if token!=restored.get(item['online']):
                    _mark(item,'原草稿、原单明细或付款依据已变化，请重新导入并核对')
                continue
            for file in refs:
                if file['sha'] not in retained:
                    store.retain_file(db,file,raw[file['sha']])
                    retained.add(file['sha'])
            if item.get('duplicate'):
                evidence=item['plan'].get('source_evidence')
                if evidence:
                    version=item['base']['version']
                    detail=wr.dumps(evidence)
                    if not store.event_exists(db,h,'payment',version,'业务未变化，留存新原件',detail):
                        store.insert_event(db,wr.now(),h,'payment',version,'业务未变化，留存新原件',detail)
                continue
            db.execute("""INSERT INTO daily_finance_reviews VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(oid,warehouse) DO UPDATE SET online=excluded.online,gid=excluded.gid,
                revision=excluded.revision,base=excluded.base,review_id=excluded.review_id,
                sources=excluded.sources,issue=excluded.issue,saved=excluded.saved""",
                (h['oid'],h['warehouse'],item['online'],item['gid'],h['revision'],wr.dumps(item['base']),
                 token,wr.dumps(refs),item.get('issue',''),wr.now()))


@timed
def prepare(path,paths,heads=None,progress=lambda _:None,cancel=None,*,retained=None,restored=None):
    from work_progress import report
    from lifecycle_read_proofs import payment_item
    from fulfillment_io_policy import current as io_options
    reuse=io_options(path).imports
    files,lines=finance_files.read(paths,progress,cancel,retained=retained,database=path)
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        items=matching.classify(db,lines,heads,cancel)
        report('done',current=0,total=len(items),label='已核对',rows=len(lines),unit='项')
        for n,item in enumerate(items,1):
            checkpoint(cancel)
            if not item.get('online') or item.get('outside'):
                report('done',current=n,total=len(items),label='已核对',unit='项')
                continue
            progress(f"按原单核实财务凭据 {n}/{len(items)} · {item['head']['number']}")
            try:
                with payment_item(db,reuse):
                    _prepare(db,item)
            except (ValueError,ArithmeticError) as exc:
                _mark(item,str(exc))
            report('done',current=n,total=len(items),label='已核对',unit='项')
    _impact(path,items,cancel)
    _record(path,items,files,restored,cancel,progress)
    targets={(r['head']['oid'],r['head']['warehouse']) for r in items if r.get('head')}
    for h in heads or ():
        if (h['oid'],h['warehouse']) not in targets:
            items.append(dict(head=h,online='',lines=[],absent=True,issue='本次未导入整张单，保留原状态'))
    for i,item in enumerate(items):
        item['index']=i
    return dict(items=items,files=files,rows=len(lines),requested=len(heads or ()),retained=retained is not None)


def pending(db,heads):
    if not orders.exists(db,'daily_finance_reviews'):
        return {}
    by_key={(h['oid'],h['warehouse']):h for h in heads}
    result={}
    for oid,wh,online,gid,version,base,token,files,issue,saved in db.execute("""
        SELECT r.* FROM daily_finance_reviews r JOIN jst_auto_orders j ON j.online=r.online AND j.gid=r.gid
        AND j.oid=r.oid AND j.warehouse=r.warehouse"""):
        h=by_key.get((oid,wh))
        if h and h['revision']==version and _version(db,h)==wr.loads(base):
            result[oid,wh]=dict(online=online,issue=issue,review_id=token,saved=saved,files=wr.loads(files))
    return result


@timed
def reopen(path,heads,progress=lambda _:None,cancel=None):
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        active=pending(db,heads)
        refs={f['sha']:f for row in active.values() for f in row['files']}
        expected={r['online']:r['review_id'] for r in active.values()}
        retained={}
        for key in refs:
            content=store.file_row(db,key)
            if not content or sha256(content[0]).hexdigest()!=key:
                raise ValueError('付款草稿原件无法核实，请重新导入原表')
            retained[key]=content[0]
    if not refs:
        raise ValueError('未找到当前版本的付款草稿，请先批量导入财务付款单')
    scope=[h for h in heads if (h['oid'],h['warehouse']) in active]
    return prepare(path,list(refs.values()),scope,progress,cancel,retained=retained,restored=expected)


def eligible(item):
    return bool(item.get('review_id') and item.get('plan') and item['plan']['changed'] and not item.get('issue'))


def scope(entries, *, complete, additions, no_fee, operator):
    """Produce the exact immutable human selection. Never infer it from the open view."""
    if not entries or not complete or not str(operator).strip():
        raise ValueError('请核对实际付款事实及所选完整单据范围')
    identities=set()
    result=[]
    for item in entries:
        if not eligible(item):
            raise wr.Conflict('范围含未确认或无需重复保存的单据')
        if item.get('needs_extra') and not additions:
            raise ValueError('需逐项核对新增商品及归属')
        if item['finance']['fee_unlisted'] and not no_fee:
            raise ValueError('文件未列运费，需核实本单无需另付运费或补充原件')
        if item['online'] in identities:
            raise ValueError('同一张原单不能重复保存')
        identities.add(item['online'])
        result.append(dict(online=item['online'],number=item['head']['number'],review_id=item['review_id'],
                           operation=item['operation'],target=item['plan']['digest'],hold=item.get('hold','')))
    return dict(complete=True,additions=bool(additions),no_fee=bool(no_fee),
                operator=str(operator).strip(),entries=result)


def validate_approval(db,plan):
    confirmation=plan.get('finance_approval',{})
    entries=confirmation.get('entries',())
    if (not confirmation.get('operator') or confirmation.get('complete') is not True
            or len(entries)!=len(plan['plans']) or not plan.get('continue_purchase')):
        raise wr.Conflict('缺少完整财务单的本次确认范围，请重新核对')
    for item,entry in zip(plan['plans'],entries):
        h=item['head']
        doc=item['payload'].get('finance_document')
        if (item['stage']!='payment' or not doc or not item['changed'] or item['payload']['pending']
                or h['number']!=entry['number'] or item['digest']!=entry['target']
                or digest([entry['review_id'],item['digest']])!=entry['operation']):
            raise wr.Conflict('实际付款内容或仓单范围已变化，请重新核对')
        original=matching.identity(db,entry['online'])
        if doc['identity']!=matching.basis(original) or header(h)!=header(matching.current_head(db,original)):
            raise wr.Conflict('原仓单、内部订单号或分配已变化，未覆盖原款')
        if rules.basis_token(lifecycle.current(db,h,rules.JST_ORDER))!=doc['actual_version']:
            raise wr.Conflict('平台商品明细已变化，请按原单重新核对差异')
        current=db.execute('''SELECT review_id,issue FROM daily_finance_reviews
            WHERE oid=? AND warehouse=? AND online=? AND gid=?''',
            (h['oid'],h['warehouse'],entry['online'],original['gid'])).fetchone()
        if not current or current[0]!=entry['review_id'] or current[1]:
            raise wr.Conflict('已另行导入或办理此单，请核对最新付款凭据')
        if doc.get('fee_unlisted') and not confirmation.get('no_fee'):
            raise wr.Conflict('运费未核实')
        if (item['payload']['extra'] or any('新增商品' in r['reasons'] for r in doc['differences'])) and not confirmation.get('additions'):
            raise wr.Conflict('新增商品归属未核实')
        from aoxiang_payment_preflight import payment_row_status
        code,message=payment_row_status(item)
        if code=='PAYMENT_PENDING':
            raise wr.Conflict(message)
        if item['expected'] and not entry['hold'] and orders.exists(db,'warehouse_actions'):
            sent=db.execute("""SELECT count(*) FROM warehouse_actions WHERE oid=? AND warehouse=?
                     AND platform='purchase' AND historical=0 AND status NOT IN
                     ('PREPARED','NOT_SENT','CANCELLED_BEFORE_UPLOAD','SUPERSEDED')""",
                     (h['oid'],h['warehouse'])).fetchone()[0]
            if sent:
                raise wr.Conflict('核对期间原采购已进入上传阶段，请重新核实付款更正影响')


def confirm(db,plan,receipts):
    import jst_cancellation
    approval=plan['finance_approval']
    for entry,part,receipt in zip(approval['entries'],plan['plans'],receipts,strict=True):
        h=part['head']
        record=lifecycle.staged_document(part)
        block,authorization=jst_cancellation.payment_state(db,h,record)
        if block or entry['hold']:
            receipt['hold_purchase']=block or entry['hold']
        receipt['finance_operation']=entry['operation']
        proof={k:v for k,v in approval.items() if k!='entries'}
        proof.update(entry)
        db.execute('INSERT INTO daily_finance_receipts VALUES(?,?,?,?,?,?,?)',
            (entry['operation'],h['oid'],h['warehouse'],entry['review_id'],wr.dumps(receipt),wr.now(),wr.dumps(proof)))
        db.execute('DELETE FROM daily_finance_reviews WHERE oid=? AND warehouse=? AND review_id=?',
                   (h['oid'],h['warehouse'],entry['review_id']))
        store.insert_event(db,wr.now(),h,'payment',receipt['version'],'确认财务实付及完整范围',wr.dumps(proof))


def lookup(db,entry):
    if not orders.exists(db,'daily_finance_receipts'):
        return
    row=db.execute('SELECT receipt FROM daily_finance_receipts WHERE operation=?',(entry['operation'],)).fetchone()
    if row:
        result=wr.loads(row[0])
        if (result.get('payment_digest')!=entry['target'] or result.get('finance_operation')!=entry['operation']
                or result['number']!=entry['number']):
            raise wr.Conflict('付款回执与原授权不符，请核对付款版本')
        return result


def _plan(entries,approval):
    parts=[item['plan'] for item,entry in entries]
    refs={f['sha']:f for part in parts for f in part['payload']['files']}
    return dict(plans=parts,files=list(refs.values()),archived_sources=True,continue_purchase=True,
                finance_approval={**approval,'entries':[entry for item,entry in entries]})


@timed
def commit(path,items,approval,progress=lambda _:None,cancel=None):
    """On a known validation conflict isolate the offending order(s).
    Unknown outcomes are never replayed. Only recover committed receipts.
    """
    pairs=list(zip(items,approval['entries'],strict=True))
    from work_progress import report
    saved=[]
    blocked=[]
    original=[]
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        ready=[]
        for item,entry in pairs:
            receipt=lookup(db,entry)
            if receipt:
                original.append(receipt)
            else:
                ready.append((item,entry))

    def update_scope():
        done=len(original)+len(saved)
        report('done',current=done,total=len(pairs),label='已核实保存实付',
               text=f'已核实保存实付 {done}/{len(pairs)} 张 · 待核 {len(blocked)} 张 · 剩余 {len(pairs)-done-len(blocked)} 张')

    def write(rows):
        checkpoint(cancel)
        if not rows:
            return
        try:
            batch=lifecycle.commit(path,_plan(rows,approval),progress,cancel)
        except Exception as exc:
            # In particular, a crash/fault after COMMIT cannot trigger a
            # second approval or outbox insertion under a different ID.
            with closing(wr.read_connection(path)) as db:
                db.execute('BEGIN')
                observed=[lookup(db,entry) for _,entry in rows]
            if all(observed):
                original.extend(observed)
                update_scope()
                return
            if any(observed) or not isinstance(exc,ValueError):
                raise
            # ValueError from a pre-commit guard is a known rollback.
            if len(rows)==1:
                blocked.append({'number':rows[0][1]['number'],'message':str(exc)})
                return
            pivot=len(rows)//2
            write(rows[:pivot])
            write(rows[pivot:])
        else:
            saved.extend(batch)
            update_scope()

    update_scope()
    if ready:
        write(ready)
    update_scope()
    return dict(saved=saved,recovered=original,blocked=blocked)
