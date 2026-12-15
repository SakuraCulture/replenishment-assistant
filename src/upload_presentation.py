"""Short-lived display evidence from a confirmed upload. Never a submission basis."""

from collections import Counter
from dataclasses import dataclass

from order_keys import execution_reference

LIVE = ('QUEUED', 'RUNNING', 'YIELDED')


@dataclass(frozen=True)
class Line:
    job: str
    signed: tuple
    payment: tuple
    number: str
    stage: str
    po: str

    def matches(self, head):
        tracking = head.get('platform_tracking') or {}
        if (not head.get('revision') or self.signed != stamp(head) or
                head.get('number') != self.number or head.get('execution_conflict') or
                head.get('current_revision',head['revision'])!=head['revision'] or
                head.get('cancelled_payment_hold') or head.get('retained_receipt') or
                head.get('purchase_history') or head.get('health', {}).get('receipt') or
                tracking.get('void_numbers') or tracking.get('native_cancelled') or
                tracking.get('purchase_basis_changed') or tracking.get('receipt_needs_review')):
            return False
        if self.payment and tuple(tracking.get('payment_basis') or ()) != self.payment:
            return False
        if tracking.get('linked_purchase'):
            return bool(self.po and tracking.get('ax_numbers') == [self.po])
        return True

    @property
    def actor(self):
        if self.stage=='已关联采购':
            return 'external'
        if self.stage in ('需要人工处理','已结束或跳过'):
            return 'human'
        return 'system'

    @property
    def status(self):
        return {'未上传':'采购已授权，等待上传', '正在办理，尚无发送凭据':'采购办理中，发送待核',
                '已发出待核':'采购已发出待核', '需要人工处理':'采购需人工处理'}.get(self.stage, self.stage)

    @property
    def reason(self):
        if self.stage == '已关联采购':
            return '已关联采购' + (f' {self.po}' if self.po else '') + '。收货以实际入库为准。'
        if self.stage in ('需要人工处理','已结束或跳过'):
            return '查看原上传批次的原因及下一步，请勿重复上传。'
        return self.status + '。按原任务继续，无需再次授权。'


def stamp(h):
    return (*execution_reference(h)[:5], h.get('visibility_token', 0))


@dataclass(frozen=True)
class Upload:
    ident: str
    preview: str
    sequence: int
    lines: dict


def capture(job):
    """Copy only identity, phase and receipt. The worker can reuse its payload."""
    if job.get('kind')!='upload' or not job.get('prepared_id'):
        return None
    from aoxiang_workflow_state import upload_phase
    lines = {}
    for i in job['items']:
        head=i.get('head') or {}
        if (not head.get('oid') or not head.get('warehouse') or not head.get('revision')
                or not head.get('digest') or not head.get('number') or i.get('source_deleted')
                or i.get('rebuild_to') or i.get('ended_locally')):
            continue
        ref = head['oid'], head['warehouse']
        if ref in lines:
            # Never guess which of two conflicting sources the operator is seeing.
            return None
        token = i.get('expected_payment') or {}
        payment = (token.get('version'),token.get('digest')) if token else ()
        stage=upload_phase(job,i)
        binding=(i.get('result') or {}).get('binding') or {}
        lines[ref] = Line(job['id'], stamp(head), payment, head['number'], stage,
                          (binding.get('orderId') or '') if stage=='已关联采购' else '')
    if lines:
        return Upload(job['id'],job['prepared_id'],job['sequence'],lines)


def active(host):
    return getattr(getattr(host,'aoxiang_workflows',None),'live_uploads',{})


def line_for(host, head):
    if not head:
        return None
    key = head.get('oid'), head.get('warehouse')
    matches = [u.lines[key] for u in active(host).values() if key in u.lines and u.lines[key].matches(head)]
    return matches[0] if len(matches)==1 else None


def summary(lines):
    counts=Counter(l.stage for l in lines)
    done=counts.pop('已关联采购',0)
    rest=' · '.join(f'{k} {n}' for k,n in counts.items())
    return f'已关联采购 {done}/{len(lines)} 张' + (' · ' + rest if rest else '')


def snapshot(row):
    """Small cross-page counter basis. No package, guest info or business source rows."""
    from payment_facts import owner
    track = row.get('platform_tracking') or {}
    if (not row.get('health',{}).get('payment') or row.get('execution_conflict') or not row.get('revision')
            or row.get('current_revision',row['revision'])!=row['revision']
            or row.get('cancelled_payment_hold') or row.get('retained_receipt')
            or row.get('purchase_history') or track.get('void_numbers') or track.get('native_cancelled')
            or track.get('purchase_basis_changed') or track.get('receipt_needs_review')):
        return None
    if row.get('next') not in ('payment','receipt') or not track.get('payment_basis'):
        return None
    return (stamp(row),row['number'],tuple(track['payment_basis']),owner(row),
            row.get('status')=='采购待核对' and not row.get('upload_running'),
            tuple(track.get('ax_numbers') or ()) if track.get('linked_purchase') else ())


def project(uploads,bases,counts):
    """Move each confirmed member out of the original group exactly once, never by delta on delta."""
    adjusted=dict(counts)
    lines={}
    for batch in uploads.values():
        for key,line in batch.lines.items():
            basis=bases.get(key)
            if not basis:
                continue
            signed,number,payment,actor,review,linked=basis
            if (tuple(signed)!=line.signed or number!=line.number or tuple(payment)!=line.payment
                    or linked and tuple(linked)!=(line.po,)):
                continue
            lines[key]=None if key in lines else line
    for ref,line in lines.items():
        if not line:
            continue
        old,review=bases[ref][3:5]
        if old!=line.actor:
            adjusted[old]-=1
            adjusted[line.actor]+=1
        if review and line.actor!='human' and 'purchase_review' in adjusted:
            adjusted['purchase_review']-=1
    return [line for line in lines.values() if line],adjusted
