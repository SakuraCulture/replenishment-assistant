"""Read durable component evidence before ending a host purchase task."""
import json
from dataclasses import dataclass
from contextlib import closing, nullcontext
from pathlib import Path
import re
import sqlite3

from lifecycle_store import has_formal_document
import work_repository as wr


MESSAGE = '旧采购的上传、受理或收货事实尚未核清，请继续核对原采购。原收货待办已保留。'
UNSENT = frozenset(('RESERVED','PAUSED','FAILED_PRECHECK','CANCELLED_BEFORE_UPLOAD','SUPERSEDED'))


def _arrival(row):
    if not isinstance(row, dict):
        return True
    return bool(re.search('部分入库|部分收货|已入库|已收货|已完成', str(row.get('status') or ''))
                or any(row.get(k) not in (None, '') and not re.fullmatch(r'0+(?:\.0+)?', str(row[k]))
                       for k in ('receivedSkuCount', 'receivedQuantity', 'receivedAmount')))


def _legacy_receiving(db, component, tables, purchase_id, observed):
    """Match the native guard for pre-trail snapshots, without scanning other POs."""
    if not observed or observed.get('receiptTrailVersion') == 1:
        return False
    if 'purchase_receipt_events' not in tables:
        return True
    run = None
    root = component.parent/'receipt-observations'
    seen = snapshots = 0
    for sequence,raw in db.execute('SELECT sequence,payload FROM purchase_receipt_events WHERE id=? ORDER BY sequence', (purchase_id,)):
        seen += 1
        if sequence != seen:
            return True
        event = json.loads(raw)
        if event.get('kind') == 'RUN_ATTACHED':
            run = event.get('runId')
        if event.get('kind') != 'SNAPSHOT_SAVED':
            continue
        snapshots += 1
        if event.get('state') in ('VOIDED_REVIEW', 'SYNCED', 'READY'):
            return True
        if not isinstance(run, str) or not re.fullmatch(r'[-\w.]+', run, re.ASCII):
            return True
        try:
            file = root/(run+'-status-v2.json')
            if not file.is_file():
                file = root/(run+'.json')
            raw = file.read_bytes()
            manifest = observed.get('manifest') or {}
            if manifest.get('file') and Path(manifest['file']).name == file.name:
                import hashlib
                if hashlib.sha256(raw).hexdigest() != manifest.get('sha256'):
                    return True
            o = json.loads(raw)
            if (o['purchaseId'] != purchase_id or o['runId'] != run or o['orderId'] != observed['scope']['orderId']
                    or _arrival(o['main']) or not isinstance(o['rows'],list) or not o['rows'] or any(map(_arrival, o['rows']))):
                return True
        except (OSError, ValueError, KeyError, TypeError):
            return True
    return seen!=observed.get('sequence') or bool(observed.get('summary') and not snapshots)


def receiving_hold(db, component, tables, purchase_id, observed):
    """Check partial arrivals even if the platform cleared the latest quantities."""
    return bool(observed.get('receivingEvidence') or observed.get('state') == 'VOIDED_REVIEW'
                or observed.get('hostConflict') or observed.get('hostReceipt')
                or _arrival(observed.get('summary') or {})
                or _legacy_receiving(db,component,tables,purchase_id,observed))


def jst_redo_note(path, head):
    """A cancelled sales order never cancels its PO or undoes a delivery."""
    component = Path(path).parent/'aoxiang/component-state/state.sqlite'
    if not component.is_file():
        return ''
    notes = []
    with closing(sqlite3.connect(component.resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'purchase_creates' not in tables:
            return ''
        rows = db.execute("""SELECT id,payload FROM purchase_creates
            WHERE json_extract(payload,'$.intent.basis.warehouse')=?
              AND (json_extract(payload,'$.intent.basis.oid')=? OR
                  (json_extract(payload,'$.intent.basis.oid') IS NULL AND
                   json_extract(payload,'$.intent.basis.number')=?))""",(head['warehouse'],head['oid'],head['number']))
        for purchase_id, raw in rows:
            item = json.loads(raw)
            basis = item['intent']['basis']
            if not basis.get('oid'):
                from analytics_identifiers import source_basis
                owner=source_basis(path,purchase_id,basis)
                if not owner:
                    raise ValueError('旧版翱象采购与当前仓单的关联待核，请先核对原采购。')
                if owner.get('oid')!=head['oid']:
                    continue
            bound = item.get('binding') or {}
            number = bound.get('orderId')
            if not number:
                if item.get('uploadAttempted') or item.get('receipt') or item.get('manualHandoff'):
                    notes.append('翱象原任务待核，请按原任务查询，勿重复上传。')
                continue
            row = 'purchase_receipts' in tables and db.execute(
                'SELECT payload FROM purchase_receipts WHERE id=?',(purchase_id,)).fetchone()
            observation = json.loads(row[0]) if row else {}
            if receiving_hold(db,component,tables,purchase_id,observation) or _arrival(bound):
                raise ValueError(f'翱象 {number} 有入库记录或收货依据待核，请在收货核对核实原采购、退货和付款，暂不能重做。')
            if item.get('state')=='SUPERSEDED':
                continue
            if replaceable(item,observation):
                notes.append(f'翱象 {number} 已核实作废。付款重核后可在原上传批次更新采购预览。')
            else:
                notes.append(f'保留翱象原采购 {number}，未核实作废，不会重复建单。')
    return '\n'.join(dict.fromkeys(notes))


def replaceable(original, observed):
    if (original.get('state') in UNSENT and original.get('uploadAttempted') is False
            and not (original.get('verification') or {}).get('orderId')
            and not any(original.get(k) for k in ('taskId','receipt','binding','additionalTaskIds','manualHandoff',
                                                  'candidateOrderId','confirmedImportRequests','importResult'))):
        return True
    intent = original.get('intent') or {}
    expected, bound = intent.get('basis') or {}, original.get('binding') or {}
    observed = observed or {}
    scope, summary = observed.get('scope') or {}, observed.get('summary') or {}
    return bool(bound.get('orderId') and not original.get('additionalTaskIds')
                and not _arrival(bound)
                and observed.get('state') == 'VOIDED' and observed.get('terminalKind') == 'VOIDED'
                and observed.get('terminal') is True and observed.get('finalSync') == 'NOT_DUE'
                and summary.get('status') == '已作废' and summary.get('issueCount') == 0
                and not (observed.get('hostReceipt') or observed.get('hostConflict')
                         or observed.get('receivingEvidence') or _arrival(summary))
                and observed.get('id') == original.get('id')
                and scope.get('orderId') == bound['orderId'] and scope.get('store') == expected.get('store')
                and scope.get('supplier') == intent.get('supplierCode')
                and scope.get('identity') == intent.get('identity') and observed.get('basis') == expected)


@dataclass(frozen=True)
class RebuildProof:
    scope: tuple
    task: str
    order: str
    problem: str
    hint: str
    state: str
    error_code: str


def rebuild_proofs(folder, business_path, purchase_ids, scopes, *, current_heads=None):
    """Read the same durable evidence for the selection review and the final guard.

    An absent record is never proof of non-submission. Callers must compare the
    returned keys with every ID referenced by the selected and related tasks.
    """
    component = Path(folder)/'component-state/state.sqlite'
    purchase_ids = set(purchase_ids)
    if not component.is_file():
        return {}
    with closing(sqlite3.connect(component.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'purchase_creates' not in tables:
            return {}
        rows = db.execute('''SELECT id,payload FROM purchase_creates
            WHERE id IN (SELECT value FROM json_each(?))
               OR json_extract(payload,'$.intent.basis.oid') IN (SELECT value FROM json_each(?))''',
                          (json.dumps(sorted(purchase_ids)),json.dumps(sorted({oid for oid,_ in scopes if oid}))))
        proofs = {}
        with (closing(wr.read_connection(business_path)) if business_path else nullcontext()) as host:
            for id, raw in rows:
                item = json.loads(raw)
                basis = item['intent']['basis']
                key = basis.get('oid'),basis.get('warehouse')
                if id not in purchase_ids and key not in scopes:
                    continue
                binding = item.get('binding') or {}
                task = item.get('receipt') or {}
                order = binding.get('orderId') or ''
                task_id = task.get('taskId') or item.get('taskId') or ''
                problem = detail = ''
                observed = None
                if 'purchase_receipts' in tables and item.get('binding'):
                    observed = db.execute('SELECT payload FROM purchase_receipts WHERE id=?',(id,)).fetchone()
                observation = json.loads(observed[0]) if observed else {}
                arrival = ((observed and host and has_formal_document(host,*key,'receipt'))
                           or (observed and receiving_hold(db, component, tables, id, observation))
                           or _arrival(item.get('binding') or {}))
                if arrival or not replaceable(item,observation):
                    detail = ('有入库记录或历史收货依据待核，请核实收货、退货和付款。'
                              if arrival else '请在「本批收货同步」核对原单状态。'
                              if binding.get('orderId') else
                              '已转人工，请在原任务核对手工导入结果。' if item.get('manualHandoff') else '')
                    problem = MESSAGE+' '+str(order or task_id or id)+' '+detail
                elif host and item.get('binding') and key in scopes:
                    from jst_cancellation import payment_state, read
                    from lifecycle_facts import current
                    head=(current_heads or {}).get(key,basis)
                    if read(host,head):
                        hold,_ = payment_state(host,head,current(host,head,'payment'))
                        if hold:
                            detail = hold
                            problem = str(order)+' · '+hold
                proofs[id] = RebuildProof(key, task_id, order, problem, detail, item.get('state'),
                                          (item.get('error') or {}).get('code'))
        return proofs


def require_rebuildable(folder, business_path, purchase_ids, scopes, *, current_heads=None, references=None):
    purchase_ids = set(purchase_ids)
    proofs = rebuild_proofs(folder, business_path, purchase_ids, scopes, current_heads=current_heads)
    for proof in proofs.values():
        if proof.problem:
            raise ValueError(proof.problem)
    if not purchase_ids <= proofs.keys():
        raise ValueError(MESSAGE+' 缺少原任务登记。')
    if references and any(proofs[pid].scope != key for key, ids in references.items() for pid in ids):
        raise ValueError(MESSAGE+' 原采购任务与仓单归属不符。')
