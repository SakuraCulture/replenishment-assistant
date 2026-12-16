"""Read-only review of a frozen warehouse selection. Never runs a platform command."""
from contextlib import closing
from dataclasses import dataclass
import sqlite3

from aoxiang_rebuild import current_heads
from aoxiang_rebuild_guard import rebuild_proofs
from aoxiang_workflows import _purchase_id, _scope, rebuild_references
from runtime_support import checkpoint


@dataclass(frozen=True)
class Review:
    item: dict
    decision: str
    reason: str
    task: str
    order: str
    head: dict | None = None
    related: tuple = ()

    @property
    def eligible(self):
        return self.head is not None


def _classify(item, kind, head, problem, refs, running, proofs, by_scope, related):
    key = _scope(item)
    own = _purchase_id(item)
    known = proofs.get(own)
    observed = item.get('purchase_observation') or {}
    binding = (item.get('result') or {}).get('binding') or {}
    task = observed.get('taskId') or (known and known.task) or ''
    order = binding.get('orderId') or item.get('order_id') or observed.get('orderId') or (known and known.order) or ''

    def hold(label, reason):
        return Review(item, label, reason, task, order)

    if item.get('rebuild_to'):
        return hold('已有新预览', '从原批次查看后继预览，不再重复更新。')
    if key in running:
        return hold('原任务运行中', '等待原动作安全结束后再核对。')
    if item.get('source_deleted'):
        return hold('仓单待核', '原仓单已移除，不能重建。')
    linked = related.get(key, ())
    for _, other_kind, other in linked:
        previous = _purchase_id(other)
        proof = proofs.get(previous)
        if ((other.get('submission_unresolved') and not (proof and proof.order))
                or (other_kind == 'upload' and not previous)):
            return hold('待核原采购', '同一仓单还有未核清的上传任务，请核对原批次。')
    # The original batch and the durable ledger may lag one another. Never
    # infer that nothing was sent from an empty task/PO column in the UI.
    for proof in by_scope.get(key, ()):
        if proof.problem:
            order = proof.order or order
            task = proof.task or task
            return hold('已有采购单' if order else '待核原采购',
                        proof.hint or '沿原任务核对采购结果，勿重新上传。')
    if refs[key] - proofs.keys() or any(proofs[pid].scope != key for pid in refs[key]):
        return hold('已有采购单' if order else '待核原采购', '原任务登记缺失或归属不符，请继续核对原采购。')
    if known and ((order and order != known.order) or (task and task != known.task)):
        return hold('待核原采购', '回执与原任务记录不一致，请继续核对原采购。')
    if not (known and known.order):
        # A verification made after a failed pre-check can report no task ID.
        # Only the durable pre-check failure can explain that missing ID.
        stale = (known and known.state == 'FAILED_PRECHECK'
                 and known.error_code == 'PURCHASE_TEMPLATE_STALE')
        if (task or order or item.get('submission_unresolved') or observed.get('uploadAttempted')
                or observed.get('additionalTaskIds') or observed.get('candidateOrderId')
                or observed.get('confirmedImportRequests') or observed.get('importResult')
                or item.get('state') in ('BOUND', 'ACCEPTED')
                or ((item.get('error') or {}).get('code') == 'SUBMISSION_UNKNOWN' and not stale)
                or (not own and (kind == 'upload' or item.get('submission_started')))):
            return hold('已有采购单' if order else '待核原采购', '上传结果尚未核清，请继续核对原采购。')
    if problem or not head:
        return hold('付款待核' if '付款' in problem else '仓单待核', problem or '未找到当前有效仓单。')
    reason = ('原采购已核实作废，无实收待办。' if known and known.order
              else '已证实未上传。' if known else '仅本地准备，未上传。')
    return Review(item, '可更新', reason, task, order, head, tuple(linked))


def review_selection(store, path, batch_id, sequence, keys, progress=lambda _: None, cancel=None):
    """One read per ledger for the whole selection, independent decisions per (oid, warehouse)."""
    checkpoint(cancel)
    with closing(sqlite3.connect(store.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as db:
        db.execute('BEGIN')
        job = store._get(db, batch_id)
        if job['sequence'] != sequence or job['kind'] not in ('prepare', 'upload') or job['state'] == 'RUNNING':
            raise ValueError('原任务状态已变化，请刷新后重新核对。')
        wanted = set(keys)
        items = [i for i in job['items'] if i['key'] in wanted]
        if not items or len(wanted) != len(keys) or [i['key'] for i in items] != list(keys):
            raise ValueError('仓单范围或顺序已变化，未更新预览。')
        refs, running, jobs = rebuild_references(db, batch_id, items)
        related = {}
        for other, matching in jobs:
            for item in matching:
                related.setdefault(_scope(item), []).append((other['id'],other['kind'],item))
    issues = {}
    heads = current_heads(path, items, progress, cancel, problems=issues, check_payment=True)
    fresh = {(h['oid'], h['warehouse']): h for h in heads}
    proofs = rebuild_proofs(store.folder, path, set().union(*refs.values()), set(refs), current_heads=fresh)
    by_scope = {}
    for proof in proofs.values():
        by_scope.setdefault(proof.scope, []).append(proof)
    checkpoint(cancel)
    return [_classify(i, job['kind'], fresh.get(_scope(i)), issues.get(i['key'], ''),
                      refs, running, proofs, by_scope, related) for i in items]


def verified_heads(store, path, batch_id, sequence, approved, progress=lambda _: None, cancel=None):
    """Don't expand or silently replace the user's reviewed subset during a modal wait."""
    keys = [r.item['key'] for r in approved]
    fresh = review_selection(store, path, batch_id, sequence, keys, progress, cancel)
    if fresh != approved or not all(r.eligible for r in fresh):
        raise ValueError('原采购、签发或付款依据已变化，未更新预览。请重新核对范围。')
    return [r.head for r in fresh]
