"""Read current local AX bindings. Never create, submit, or sync a receipt."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from jst_allocation import number

DONE = '分配完毕'
REVIEW = '依据待核'
VALID = ('待提交','待入库','部分入库','已完成')
METHODS = ('known_import_task_and_exact_native_rows','known_import_task_and_purchase_list',
           'operator_confirmed_exact_native_rows')


def bindings(db, heads):
    """One read snapshot for the selected orders, including manually verified PO rows."""
    from analytics_identifiers import source_basis
    if not heads:return {}
    path=next(r[2] for r in db.execute('PRAGMA database_list') if r[1]=='main')
    file=Path(path).parent/'aoxiang/component-state/state.sqlite'
    if not file.is_file():return {}
    lookup={h['number']:h for h in heads}
    result={}
    try:
        with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',uri=True,timeout=.3)) as ax:
            ax.execute('PRAGMA query_only=ON')
            ax.execute('BEGIN')
            tables={r[0] for r in ax.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'purchase_creates' not in tables:return {}
            receipts='purchase_receipts' in tables
            sql="""SELECT p.id,p.state,p.platform_order,json_extract(p.payload,'$.intent.basis'),
                   json_extract(p.payload,'$.binding'),""" + (
                "json_extract(r.payload,'$.state'),json_extract(r.payload,'$.summary.status'),json_extract(r.payload,'$.terminalKind')"
                if receipts else 'NULL,NULL,NULL')+" FROM purchase_creates p "+(
                "LEFT JOIN purchase_receipts r ON r.id=p.id " if receipts else '')+"""
                WHERE p.state NOT IN ('CANCELLED_BEFORE_UPLOAD','SUPERSEDED')
                AND json_extract(p.payload,'$.intent.basis.number') IN (SELECT value FROM json_each(?))"""
            for key,state,po,raw,binding,rs,status,terminal in ax.execute(sql,(json.dumps(list(lookup)),)):
                basis=json.loads(raw)
                num=basis['number']
                head=lookup[num]
                try:
                    basis=source_basis(path,key,basis)
                    if not basis:raise ValueError('旧采购缺原仓单凭据')
                    if any(basis.get(k)!=head[f] for k,f in (('oid','oid'),('revision','revision'),
                            ('warehouse','warehouse'),('store','store'),('signedDigest','digest'))):
                        continue
                    if num in result:raise ValueError('原仓单有多笔采购记录')
                    if not po and state!='BOUND':
                        result[num]={'waiting':'待核原采购' if state in
                            ('ACCEPTED','VERIFYING','NEEDS_REVIEW','SUBMITTING') else '待关联 PO'}
                        continue
                    b=json.loads(binding or '{}')
                    if (state!='BOUND' or not po or b.get('orderId')!=po or not b.get('verifiedAt')
                            or b.get('method') not in METHODS):
                        raise ValueError('PO 关联凭据待核')
                    if (b.get('status')=='已作废' or status=='已作废' or terminal=='VOIDED'
                            or rs in ('VOIDED','VOIDED_REVIEW')):
                        raise ValueError('原 PO 已作废')
                    current=status or b.get('status')
                    if current not in VALID:raise ValueError('PO 状态待核')
                    revision=b.get('manualRevision')
                    if revision is not None:
                        rows=revision['rows']
                    else:
                        # BOUND references the verified upload. A manual rebind
                        # instead carries its own final, operator-approved lines.
                        value=ax.execute("SELECT json_extract(payload,'$.intent.rows') FROM purchase_creates WHERE id=?",(key,)).fetchone()
                        rows=json.loads(value[0])
                    quantities={}
                    for row in rows:
                        sku=row['sku']
                        if not isinstance(sku,str) or not sku or sku in quantities:
                            raise ValueError('原 PO 商品缺失或重复')
                        quantities[sku]=str(number(row['quantity'],'PO数量'))
                    if not quantities:raise ValueError('PO 明细缺失')
                    result[num]=dict(po=po,status=current,basis=basis,values=quantities)
                except (OSError,ValueError,TypeError,KeyError) as exc:
                    result[num]={'error':str(exc),'po':po}
    except (sqlite3.Error,ValueError,TypeError,KeyError):
        # Do not fall back to signing quantities when current evidence is unreadable.
        return {n:{'error':'翱象本地记录未能读取，请刷新'} for n in lookup}
    return result


def resolve(db,head,record,payment,paid_ok):
    """Match current source and payment. An amount-only correction retains the PO."""
    for k in ('policy_issue','policy_po','policy_platform'):head.pop(k,None)
    if not record or record.get('waiting'):
        head['policy_state']=(record or {}).get('waiting','待关联 PO')
        return None
    head['policy_po']=record.get('po')
    try:
        if record.get('error'):raise ValueError(record['error'])
        from warehouse_execution import validate_visibility
        basis=record['basis']
        owner=dict(head,visibility_token=basis.get('visibilityToken',0))
        if 'executionEpoch' in basis:owner['execution_epoch']=basis['executionEpoch']
        validate_visibility(db,owner)
        if not payment or not paid_ok:raise ValueError('原付款依据待核')
        original={'version':basis.get('paymentVersion'),'digest':basis.get('paymentDigest')}
        if not original['version'] or not original['digest']:raise ValueError('PO 缺付款版本')
        if original!={k:payment[k] for k in original}:
            from aoxiang_receipt_scope import amount_review
            if not amount_review(db,head,original):raise ValueError('付款明细已变化，原 PO 待核')
        head.update(policy_state=DONE,policy_platform=record['status'])
        return DONE,record['values']
    except (ValueError,KeyError) as exc:
        head.update(policy_state='待核原采购',policy_issue=str(exc))
        return REVIEW,{}
