"""A single operator attests one external fact. Never invokes a platform write."""
from contextlib import closing
import re
import json
import os
from pathlib import Path

import jst_auto_order_store as tasks
import jst_order_store as stock
import jst_cancellation as cancellation
import work_repository as wr
from daily_order_rounds import daily, hold
from lifecycle_store import has_formal_document
from platform_import_files import author
from runtime_support import checkpoint
from sqlite_write import begin, commit

CANCEL = '人工确认取消'
ABSENT = '人工确认未成单'
CONFLICT = '人工处置后原单回执冲突'
PROOFS = {CANCEL: ('平台取消记录','平台取消凭证'),
          ABSENT: ('整单导入最终失败','确认文件未上传且无在途导入','平台工单明确未建单')}


def principal():
    # Use the actual Windows logon, never the editable attribution field.
    if os.name=='nt':
        import ctypes
        size=ctypes.c_ulong(514)
        value=ctypes.create_unicode_buffer(size.value)
        if not ctypes.windll.secur32.GetUserNameExW(2,value,ctypes.byref(size)):
            raise PermissionError('无法读取 Windows 登录身份')
        return value.value
    import getpass
    return getpass.getuser()


def permission_file():
    # A per-process environment change must not grant production permissions.
    if os.name=='nt':
        import ctypes
        value=ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None,0x23,None,0,value)!=0 or not value.value:
            raise PermissionError('无法读取本机公用资料目录')
        folder=Path(value.value)
    else:
        folder=Path('/etc')
    return folder/'YoutuanTools'/'补货助手'/'日常单经办权限.json'


def allowed(warehouse):
    try:
        rules=json.loads(permission_file().read_text('utf-8-sig'))
        account=principal().casefold()
        if not isinstance(rules,dict):
            return set()
        return {mode for mode in PROOFS if isinstance(rules.get(mode),dict)
                and isinstance(rules[mode].get(warehouse),list)
                and account in {name.casefold() for name in rules[mode][warehouse] if isinstance(name,str)}}
    except (OSError,ValueError):
        return set()


def check_risk(db,head):
    if stock.exists(db) and db.execute(
            'SELECT 1 FROM jst_events WHERE day=? AND oid=? AND warehouse=? AND action=? LIMIT 1',
            (head['day'],head['oid'],head['warehouse'],CONFLICT)).fetchone():
        raise wr.Conflict('人工处置后收到冲突回执，请先按历史线上号核对原单，暂停本仓新提交')


def late(db,order,proof,stage,internal):
    fact=(order.get('proof') or {}).get('operator_fact')
    if not fact:
        return False
    receipt=(proof or {}).get('import_receipt')
    if not internal and not receipt:
        return True
    conflict = (bool(internal) and not (fact['decision']==CANCEL and stage=='CANCELLED'
                and order['internal']==internal)) or (fact['decision']==ABSENT and
                bool(receipt and receipt.get('success_count')))
    event={'online':order['online'],'gid':order['gid'],'internal':internal,
           'stage':stage,'receipt':receipt,'decision':fact['decision']}
    stock.event(db,order['payload']['head'],CONFLICT if conflict else '人工处置后原任务回执',event)
    return True


def resolve(path, online, sequence, decision, operator, reason, evidence_type, evidence,
            internal='', progress=lambda _:None, cancel=None):
    """Recheck the frozen version, original file, facts and permissions under the writer."""
    from jst_withdrawal import _local, _release_blocker
    from order_tracking_refs import read_purchases
    from jst_auto_order import _receipt_counts

    note=author(operator.strip(),reason.strip())
    evidence=evidence.strip()
    internal=internal.strip()
    if (evidence_type not in PROOFS.get(decision,()) or not 4<=len(evidence)<=500
            or re.sub(r'[\W_]+','',evidence).lower() in
            {'查询超时','查询无结果','未查到订单','未查到','没查到','无结果','查无此单','controlnotready','timeout'}):
        raise ValueError('请填写可追溯的终态记录或文件流转依据，查询超时或无结果不能解锁')
    with closing(tasks.connection(path)) as db, db:
        begin(db,cancel)
        order=tasks.read(db,online,workbook=True)
        if not order or order.get('historical') or sequence!=order['sequence']:
            raise wr.Conflict('原执行已发生变化，请刷新原任务')
        head=order['payload']['head']
        if decision not in allowed(head['warehouse']):
            raise PermissionError('当前 Windows 经办账号未开通本仓该项人工处置，原任务仍可核对')
        if not daily(db,head):
            raise wr.Conflict('仅适用日常补货的原仓单')
        check_risk(db,head)
        source,stamp=_local(db,head)
        if source['online']!=online or hold(db,order['gid']):
            raise wr.Conflict('分配已变化，需按原仓单核实，不能沿用旧分配制表')
        links,unknown=read_purchases(path,[head],cancel)
        if unknown or links.get(head['number']) or any(
                has_formal_document(db,head['oid'],head['warehouse'],s) for s in ('payment','receipt')):
            raise wr.Conflict('付款、采购或实收需先核对，不能在此解除保护')
        proof=order.get('proof') or {}
        if proof.get('manual_proposal'):
            raise wr.Conflict('已有待核对的原单明细，请先核对已有订单')
        receipt=proof.get('import_receipt')
        if decision==ABSENT:
            blocker=_release_blocker(db,head)
            if (blocker or internal or order['internal'] or order['platform_status']
                    or order['stage'] not in ('PREPARED','PREVIEWED','IMPORT_UNKNOWN','IMPORT_FAILED','MANUAL_HANDOFF')
                    or receipt and _receipt_counts(receipt)!=(0,1)):
                raise wr.Conflict(blocker or '存在平台订单或受理记录，请核对原单，不能直接认定未成单')
            if (order['stage']=='IMPORT_UNKNOWN' and not tasks.manual_pending(order)
                    and not proof.get('import_not_sent') and not receipt and evidence_type!='平台工单明确未建单'):
                raise wr.Conflict('提交结果不明，需平台明确的未建单终态依据')
        else:
            internal=internal or order['internal'] or ''
            observed = proof.get('original_exception')
            if observed and internal != observed['internal']:
                raise wr.Conflict('与平台已查到的原内部单号不符。请按原线上单号核实原单及合并去向。')
            if (not re.fullmatch(r'[1-9]\d{0,39}',internal) or order['internal'] not in (None,internal)
                    or order['stage']=='CANCELLED'):
                raise wr.Conflict('请核实唯一原内部单号，已核实取消时直接沿原单重做')
            if stock.locked(db,head) not in (None,order['gid']):
                raise wr.Conflict('存在其他下单标记，请核对原单')
            if tasks.exists(db,'jst_auto_orders') and db.execute(
                    'SELECT 1 FROM jst_auto_orders WHERE warehouse=? AND internal=? AND online<>?',
                    (head['warehouse'],internal,online)).fetchone():
                raise wr.Conflict('内部号已属于其他订单')
        fact={**note,'account':principal(),'decision':decision,'evidence_type':evidence_type,'evidence':evidence,
              'time':wr.now(),'online':online,'internal':internal,'sequence':sequence,'stamp':stamp,
              'shop':order['payload']['shop']['name'],'number':head['number'],'warehouse':head['warehouse'],
              'revision':head['revision'],'previous_stage':order['stage'],'receipt':receipt,
              'handoff':proof.get('manual_handoff')}
        checkpoint(cancel)
        proof={**proof,'operator_fact':fact}
        if decision==ABSENT:
            # Keep the allocation. The next preparation resolves the original
            # withdrawal chain to a stable online number, even after restart.
            tasks.archive_withdrawn(db,order,proof)
            successor=tasks.after_withdrawals(db,online)
        else:
            if proof.get('original_exception'):
                proof['prior_exception'] = proof.pop('original_exception')
            old=tasks.update(db,order,'CANCELLED',internal=internal,proof=proof,
                             reason='经办人核实旧单取消，人工依据已留存')
            cancellation.record(db,old)
            ctx=cancellation._redo_context(db,online,(old['sequence'],internal))
            successor=ctx['successor']
            if ctx['original']:
                db.execute("DELETE FROM lifecycle_mappings WHERE stage='payment' AND name=?",(ctx['reference'],))
            db.execute('UPDATE jst_locks SET locked=0,at=?,reason=? WHERE oid=? AND warehouse=? AND gid=?',
                       (wr.now(),decision,head['oid'],head['warehouse'],old['gid']))
            tasks.archive_cancelled(db,old)
            release={'head':head,'gid':old['gid'],'retained_allocation':old['gid'],'released':{},
                     'internal':internal,'reference':ctx['original'],'at':fact['time'],'source':decision}
            db.execute('UPDATE jst_cancellations SET successor=?,release=? WHERE online=?',
                       (successor,wr.dumps(release),online))
        stock.event(db,head,decision,{**fact,'successor':successor})
        commit(db,cancel)
    return {'online':successor,'prior':online,'head':head,'gid':order['gid'],'decision':decision}
