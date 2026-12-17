"""Join the local AX ledger with the matching observation, never query AX here."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from collections import defaultdict
from contextlib import closing
import json
import re
import sqlite3

import receipt_progress as rp
from purchase_facts import active, number

BAD = (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError, ArithmeticError)


def _token(v):
    return sha256(json.dumps(v,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def _manifest(base, record):
    manifest=record.get('manifest')
    if not manifest:
        return None,()
    file=Path(manifest['file'])
    if not file.is_absolute() or file.drive.startswith('\\') or file.suffix.lower()!='.json':
        raise ValueError('观察文件位置异常')
    file=file.resolve()
    allowed=(base/'receipt-observations').resolve()
    if not file.is_relative_to(allowed):
        raise ValueError('观察文件已不在当前资料目录')
    stamp=file.stat()
    if not re.fullmatch(r'[0-9a-f]{64}',manifest['sha256']):
        raise ValueError('观察文件摘要异常')
    return file,(str(file),manifest['sha256'],stamp.st_size,stamp.st_mtime_ns,stamp.st_ctime_ns)


def _load_observation(file, sha):
    from aoxiang_receipts import checked_json
    return checked_json(file,sha)


def _authorized(record,binding):
    return record.get('scope',{}).get('orderId',binding.get('orderId'))==binding.get('orderId')


# Cache only compact results. Do not retain the full purchase, manifest or SKU rows.
# A failed or replaced observation gets a new token and cannot reuse the previous result.
class ProjectionCache:
    def __init__(self):
        from threading import Lock
        from collections import OrderedDict
        self.guard=Lock()
        self.data=OrderedDict()

    def get(self,key):
        with self.guard:
            if key in self.data:
                self.data.move_to_end(key)
                return dict(self.data[key])

    def put(self,key,value):
        with self.guard:
            self.data[key]=dict(value)
            if len(self.data)>512:
                self.data.popitem(last=False)


CACHE=ProjectionCache()


def project_local(base, intent, binding, record, *, details=False):
    po=binding.get('orderId')
    if not po or not _authorized(record,binding) or record.get('sourceDeleted'):
        return rp.empty(po,'关联待核','收货观察与原采购关联不一致')
    try:
        file,stamp=_manifest(base,record)
        token=_token((intent,binding,record,stamp))
        # Validate originals for a not-yet-posted terminal observation.
        # SYNCED already verified the source hashes under the archive guard.
        pending_close=bool(record.get('terminal') and record.get('state')!='SYNCED')
        if not details and not pending_close:
            prior=CACHE.get(token)
            if prior:
                return prior
        observation=_load_observation(file,stamp[1]) if file else None
        value=rp.project(intent,binding,record,observation)
        if value.get('final') and not (record.get('state')=='SYNCED' and record.get('hostReceipt')):
            from aoxiang_directory import file_hash
            try:
                for raw in observation['files']:
                    candidate=Path(raw['file'])
                    if (not candidate.is_absolute() or candidate.drive.startswith('\\')
                            or candidate.suffix.lower()!='.xlsx' or file_hash(candidate)!=raw['sha256']):
                        raise ValueError('原件变化')
            except BAD:
                value.update(final=False,full=False,short=False,shortage=None,remaining=None,status='已完成·原件待核')
                rp.warning(value,'收货原件缺失或变化，最终少收待核')
        if observation and not value.get('observed_at') and value['review']:
            return value
        value.update(token=token,purchase_id=intent['id'],basis_token=_token(intent['basis']),
                     run_id=(observation or {}).get('runId'),
                     observation_sha=(record.get('manifest') or {}).get('sha256'))
        if not details:
            value.pop('lines',None)
            if not pending_close:
                CACHE.put(token,value)
        return value
    except BAD:
        value=rp.project(intent,binding,record)
        value.update(status='资料待核',purchase_id=intent.get('id'))
        return rp.warning(value,'本地观察文件缺失或摘要异常，请沿原采购同步')


def schedule_warning(value,schedule):
    """The host can lose its connection before the component receives the request."""
    error=schedule.get('last_error')
    summary=schedule.get('summary') or {}
    if (not error or schedule.get('retired') or schedule.get('last_state') in ('SYNCED','VOIDED','VOIDED_REVIEW')
            or schedule.get('id')!=value.get('purchase_id') or schedule.get('order_id')!=value.get('po')
            or _token(schedule.get('basis'))!=value.get('basis_token')
            or summary.get('observedAt')!=value.get('observed_at')
            or summary.get('runId')!=value.get('run_id')):
        return value
    if isinstance(error,dict) and error.get('code') in ('RECEIPT_PAYMENT_REVIEW','RECEIPT_SOURCE_RETIRED'):
        return value
    # The projection cache belongs to the component snapshot. Host failures
    # clear independently on the next successful query and must not stick.
    return rp.sync_failure(dict(value),error)


def observe_failures(path,observed):
    """Read only the relevant local schedules once, never the browser or the platform."""
    file=Path(path).parent/'aoxiang/workflows.sqlite3'
    if not observed or not file.is_file():
        return
    try:
        with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ax_schedules'").fetchone():
                return
            query='SELECT id,payload FROM ax_schedules WHERE id IN (SELECT value FROM json_each(?))'
            for key,raw in db.execute(query,(json.dumps(list(observed)),)):
                try:
                    observed[key]=schedule_warning(observed[key],json.loads(raw))
                except BAD:
                    observed[key]=rp.warning(dict(observed[key]),'同步记录异常，最近查询结果待核',stale=True)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='ax_workflows'").fetchone():
                from receipt_continuity import mark_activity
                for raw, in db.execute("""SELECT payload FROM ax_workflows
                        WHERE state IN ('QUEUED','RUNNING','YIELDED') AND json_extract(payload,'$.kind')='receipt'"""):
                    job=json.loads(raw)
                    scope=job.get('dispatch_keys')
                    for item in job['items']:
                        k=item.get('purchase_id')
                        if k not in observed or scope is not None and k not in scope:continue
                        value=observed[k]
                        if (value.get('purchase_id')==k and item.get('order_id')==value.get('po')
                                and value.get('basis_token')==_token(item.get('basis'))):
                            observed[k]=mark_activity(value,item,job['state'])
    except (OSError,sqlite3.Error):
        for key,item in observed.items():
            if not item.get('final'):
                observed[key]=rp.warning(dict(item),'未读到最近同步状态，显示上次进度',stale=True)


def ledger_record(db, tables, base, head, purchase_id, binding, *, details=False):
    try:
        # Re-read with the same transaction used to select this binding.
        record={}
        if 'purchase_receipts' in tables:
            row=db.execute('SELECT payload FROM purchase_receipts WHERE id=?',(purchase_id,)).fetchone()
            record=json.loads(row[0]) if row else {}
        raw=db.execute("SELECT json_extract(payload,'$.intent') FROM purchase_creates WHERE id=?",(purchase_id,)).fetchone()
        intent=json.loads(raw[0])
        basis=intent['basis']
        if (intent['id']!=purchase_id or
                any(basis.get(k) is not None and basis[k]!=head.get(field,0)
                    for k,field in (('executionEpoch','execution_epoch'),('visibilityToken','visibility_token')))):
            return rp.empty(binding.get('orderId'),'版本待核','采购依据与当前仓单执行版本不符')
        group=intent.get('openingGroup')
        value=project_local(base,intent,binding,record,details=details or bool(group))
        if group:
            value['group']=group
        return value
    except BAD:
        return rp.empty(binding.get('orderId'),'资料待核','当前采购明细或本地收货观察记录不完整')


def split(progress, frozen):
    """Split a verified opening group by its frozen order/SKU ownership.

    The same SKU across owners cannot be attributed on partial delivery. Do
    not distribute that receipt pro rata, or repeat the entire PO per member.
    """
    actual={r['sku']:r for r in progress.get('lines',())}
    expected={r['sku']:r for r in frozen['rows']}
    if set(actual)!=set(expected) or len(expected)!=len(frozen['rows']):
        raise ValueError('合并采购商品不一致')
    owners={v['oid']:v for v in frozen['inputs']}
    items=defaultdict(list)
    for sku,line in expected.items():
        refs=defaultdict(Decimal)
        value=actual[sku]
        for source in line['sources']:
            member=owners[source['oid']]
            if (source['gid']!=member['gid'] or source['sku']!=sku or source['online']!=member['online']
                    or source['payment']!=member['payment'] or source['internal']!=member['internal']):
                raise ValueError('采购来源不一致')
            refs[source['oid']]+=number(source['quantity'])
        if not refs or sum(refs.values())!=number(line['quantity']) or number(value['quantity'])!=number(line['quantity']):
            raise ValueError('采购来源数量待核')
        if value['unit'] and value['unit']!=line['unit']:
            raise ValueError('采购计量单位不同')
        received,amount=number(value.get('received')),number(value.get('amount'))
        if progress.get('quantity_conflict'):
            received=None
        if progress.get('amount_conflict'):
            amount=None
        for oid,q in refs.items():
            r,m,reason=received,amount,value['reason']
            if len(refs)>1:
                if received==number(line['quantity']):
                    r=q
                    unit_price=number(line.get('unit_price'))
                    m=(q*unit_price if unit_price is not None and amount==unit_price*number(line['quantity'])
                       and all((each*unit_price)%Decimal('.01')==0 for each in refs.values()) else None)
                elif received==0:
                    m=rp.ZERO if amount==0 else None
                else:
                    r=m=None
                if r is None or m is None:
                    reason='合并采购同款分属多张仓单，实收份额待核'
            if progress.get('quantity_conflict') or progress.get('amount_conflict'):
                reason=progress['reason'] or '原采购主单与明细待核'
            items[oid].append({**value,'quantity':rp.text(q),'received':rp.text(r),'amount':rp.text(m),
                               'difference':rp.text(r-q) if r is not None else None,'reason':reason})
    result={}
    for oid,rows in items.items():
        qty=rp.known([number(v['quantity']) for v in rows])
        rq=rp.known([number(v['received']) for v in rows])
        amount=rp.known([number(v['amount']) for v in rows])
        gaps=[Decimal(v['difference']) for v in rows if v['difference'] is not None]
        over=sum((max(v,rp.ZERO) for v in gaps),rp.ZERO) if rq is not None else None
        left=sum((max(-v,rp.ZERO) for v in gaps),rp.ZERO) if rq is not None else None
        final=bool(progress['final'] and left is not None and amount is not None)
        closed=progress['final'] or progress.get('platform_complete')
        partial=bool(not closed and rq and progress.get('observed_at'))
        short=bool(final and left)
        status=('已完成·有少收' if short else '已完成·有多收' if final and over else
                '已全部入库' if final else '已完成·依据待核' if closed else '部分入库·未最终结算' if partial else
                '尚未收货' if rq==0 else '分摊待核' if progress.get('observed_at') else '尚未同步')
        part={**progress,'lines':rows,'quantity':rp.text(qty),'received':rp.text(rq),'amount':rp.text(amount),
              'pending':sum(v['received'] is None for v in rows),'amount_pending':sum(v['amount'] is None for v in rows),
              'known_received':None,'known_amount':None,'status':status,'short':short,'over':rp.text(over),
              'remaining':rp.text(rp.ZERO if final else left if not closed else None),
              'percent':rp.text(rq*100/qty) if qty and rq is not None else None,
              'full':bool(final and not left and not over),'shortage':rp.text(left) if final else None,
              'extra':bool(over),'final':final,'missing':rq==0 and not closed,'partial':partial,
              'source':'合并采购 · 本仓单份额','token':_token((progress.get('token'),oid,frozen['id']))}
        if progress.get('observed_at') and (rq is None or amount is None):
            rp.warning(part,'合并采购逐款归属待核，未按比例估算')
        result[oid]=part
    return result


def with_anchors(db, heads):
    """A filter may have hidden the opening group's PO-owning anchor."""
    result=list(heads)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='special_groups'").fetchone():
        return result
    from special_settlement import group_for_oid,head,package
    seen={h['oid'] for h in heads}
    for oid, in db.execute("SELECT oid FROM special_packages WHERE oid IN (SELECT value FROM json_each(?))",
                           (json.dumps(list(seen)),)):
        try:
            group=group_for_oid(db,oid)
            if not group:
                continue
            row=db.execute('SELECT anchor FROM special_groups WHERE id=?',(group,)).fetchone()
            if row and row[0] not in seen:
                result.append(head(db,package(db,row[0])))
                seen.add(row[0])
        except BAD:
            continue
    return result


def _share(db, value, owner, by_oid):
    from special_settlement import effect_for,group_for_oid,sp
    group=value['group']
    gid=group['id']
    if gid!=group_for_oid(db,owner['oid']):
        raise ValueError('合并采购与当前仓单组不一致')
    effect=effect_for(db,gid)
    if (not effect or effect['token']!=value.get('purchase_id') or effect['sha']!=group['sha']
            or effect.get('original') not in (None,value.get('po')) or effect['body']['version']!=group['version']):
        raise ValueError('合并采购单号或关联版本待核')
    # The execution effect gets its PO copy at formal posting. Until then,
    # the BOUND ledger entry for that exact task is the verified PO.
    proof=sp.latest(db,gid,'采购预览',group['version'])
    if not proof or proof['sha']!=group['sha'] or sp.digest(proof['body'])!=group['sha']:
        raise ValueError('原采购分组依据待核')
    frozen=proof['body']
    parts=split(value,frozen)
    formal=sp.latest(db,gid,'正式实收')
    if (formal and formal['body']['task']==value.get('purchase_id')
            and formal['body']['original']==value.get('po') and formal['body']['evidence']==value.get('observation_sha')):
        for part in parts.values():
            part['group_posted']=True
            part['token']=_token((part['token'],formal['sha']))
    if len(parts)!=len(frozen['inputs']) or owner['oid'] not in parts:
        raise ValueError('合并采购的仓单来源待核')
    for member in frozen['inputs']:
        oid=member['oid']
        if oid in by_oid:
            h=by_oid[oid]
            if (member['number']!=h['number'] or (h.get('gid') and member['gid']!=h['gid'])
                    or gid!=group_for_oid(db,oid)):
                parts[oid]=rp.empty(value['po'],'归属待核','合并采购来源仓单已变化')
    return parts


def _payment_notice(db,head,ref,value):
    """A current PO is still observable after a payment correction. Do not imply settlement."""
    paid=(head.get('platform_tracking') or {}).get('payment_basis')
    if paid is None or head.get('kind','normal_model')!='normal_model':
        return value
    original=(ref.get('payment_version'),ref.get('payment_digest'))
    if tuple(paid)==original and all(original):
        return value
    if (head.get('health',{}).get('receipt') and not head.get('retained_receipt')
            and value.get('final') and value.get('observation_sha') and all(original) and all(paid)):
        from lifecycle_facts import current
        try:
            saved=current(db,head,'receipt')
            approval=(saved or {}).get('payload',{}).get('aoxiang_payment_review') or {}
            if (approval.get('purchase_id')==ref['purchase_id'] and approval.get('order_id')==ref['number']
                    and approval.get('observation_sha')==value['observation_sha']
                    and approval.get('original')==dict(zip(('version','digest'),original))
                    and approval.get('current')==dict(zip(('version','digest'),paid))
                    and approval.get('reviewer') and approval.get('basis')):
                return value
        except BAD+(sqlite3.Error,):
            pass
    # Leave the cached PO and other warehouses untouched. A change in the
    # working payment version must also invalidate an already open detail.
    row=dict(value)
    if row.get('token'):
        row['token']=_token((row['token'],original,paid))
    if '付款待核' not in row['status']:
        row['status']='付款待核 · '+row['status']
    return rp.warning(row,'原采购与当前付款依据不一致，请核对原采购及实付差额。入库进度仅按此采购单展示。')


def _require_current(db,head):
    """Validate just the selected warehouse before opening details or exporting a stale list."""
    info=head.get('platform_tracking') or {}
    if head.get('kind','normal_model')!='normal_model' or 'payment_basis' not in info:
        return
    from warehouse_execution import validate_visibility
    from lifecycle_store import latest_version
    validate_visibility(db,head)
    for stage in ('payment','receipt'):
        known=info.get(stage+'_basis')
        if known is None:
            continue
        if not all(known) and not db.execute("SELECT 1 FROM sqlite_master WHERE name='lifecycle_versions'").fetchone():
            continue
        actual=latest_version(db,head,stage,effective=True)
        if tuple(known)!=tuple(actual or (None,None)):
            raise ValueError('付款或收货依据已更新，请刷新收货清单后再查看或导出 '+head['number'])


def enrich(db, heads, links, observed, *, details=False):
    by_oid={h['oid']:h for h in heads if h.get('kind')=='opening'}
    def key(h):
        return h['oid'],h['warehouse']
    candidates=defaultdict(list)
    inactive=set()
    owners=defaultdict(set)
    for h in heads:
        references=links.get(h['number'],())
        valid=active(references)
        if len(valid)>1:
            candidates[key(h)].append(rp.empty('','关联待核','多张采购单有效，请先确认最终采购单'))
            continue
        if not valid:
            if any(ref.get('number') and (ref.get('state')=='SUPERSEDED'
                    or ref.get('status') in rp.RETIRED
                    or ref.get('receipt_state') in ('VOIDED','VOIDED_REVIEW')) for ref in references):
                inactive.add(key(h))
            continue
        ref=valid[0]
        value=observed.get(ref.get('purchase_id'))
        if not value:
            continue
        owners[value['po']].add(key(h))
        if value.get('group'):
            try:
                parts=_share(db,value,h,by_oid)
            except BAD+(sqlite3.Error,):
                parts={h['oid']:rp.empty(value['po'],'归属待核','合并采购份额或原关联待核，未重复计入整单')}
            for oid,part in parts.items():
                if oid in by_oid:
                    candidates[key(by_oid[oid])].append(part)
                elif oid==h['oid']:
                    candidates[key(h)].append(part)
        else:
            candidates[key(h)].append(_payment_notice(db,h,ref,value))
    for h in heads:
        values=candidates.get(key(h))
        if not values:
            # Apply after resolving the group: another anchor may already
            # have supplied this warehouse's share of a replacement PO.
            if key(h) in inactive:
                h['receipt_progress']=rp.empty('','原采购已失效','请核对当前有效采购关联')
            continue
        value=values[0].copy()
        if len(values)>1 or len(owners[value['po']])>1:
            value=rp.empty(value['po'],'归属待核','无法确定多张仓单的入库份额')
        if not details:
            value.pop('lines',None)
        h['receipt_progress']=value


def detail(path, head, progress=lambda _:None, cancel=None):
    """Resolve on demand. Never substitute a new revision behind an open row."""
    import work_repository as wr
    from analytics_identifiers import external
    before=head.get('receipt_progress') or {}
    if not before.get('token'):
        raise ValueError(before.get('reason') or '尚无可核实的采购明细，请按原采购继续核对')
    current={k:v for k,v in head.items() if k!='receipt_progress'}
    observed={}
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        _require_current(db,current)
        scope=with_anchors(db,[current])
        links=external(path,scope,cancel,tracking=True,progress=observed,sku_rows=True)
        enrich(db,scope,links,observed,details=True)
    value=current.get('receipt_progress',{})
    if before['token']!=value.get('token'):
        raise ValueError('收货进度或原采购关联已更新，请刷新列表后查看')
    return value


def export_table(path,heads,cancel=None):
    """Recheck the PO and observation selected by the UI. No network I/O."""
    import work_repository as wr
    from analytics_identifiers import external
    from fulfillment_detail import stamp
    from runtime_support import checkpoint
    rows=[]
    expected={}
    for h in heads:
        expected[h['oid'],h['warehouse']]=h
    selected=[{k:v for k,v in h.items() if k!='receipt_progress'} for h in expected.values()]
    observed={}
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        for h in selected:
            checkpoint(cancel)
            _require_current(db,h)
        scope=with_anchors(db,selected)
        links=external(path,scope,cancel,tracking=True,progress=observed)
        enrich(db,scope,links,observed)
    for h in selected:
        checkpoint(cancel)
        old=expected[h['oid'],h['warehouse']].get('receipt_progress')
        if old!=h.get('receipt_progress'):
            raise ValueError('原采购关联或收货进度有更新，请刷新后再导出 '+h['number'])
        p=rp.view(h)
        if p:
            shown=rp.fields(p,stamp)
        else:
            from fulfillment_layout import display_values
            shown=display_values(h,'receipt')
        cells=[]
        for key,_,_ in rp.COLUMNS:
            cell=shown.get(key) or '—'
            if p and key in rp.METRICS and key not in ('receipt_sync','receipt_rate') and '款' not in cell:
                numeric=number(p.get(rp.METRICS[key]))
                if numeric is not None:
                    cell=numeric
            cells.append(cell)
        rows.append([h['name'],h['warehouse'],h['day'],h['number'],(p or {}).get('po') or '—',*cells,
                     '已归档' if h.get('health',{}).get('receipt') or (p or {}).get('group_posted') else '未归档',
                     (p or {}).get('source',''),(p or {}).get('reason','')])
    return ('收货进度',['门店','仓','业务日期','补货单号','翱象采购单号',*[name for _,name,_ in rp.COLUMNS],
                       '正式实收','依据','风险及待核'],rows)
