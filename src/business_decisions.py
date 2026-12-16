"""Project outstanding human decisions from the existing business evidence."""
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal
import json
from pathlib import Path

from work_repository import read_connection


@dataclass(frozen=True)
class Decision:
    key: tuple
    title: str
    scope: str
    action: str
    route: object
    category: str = '需要我办'
    notice: bool = False
    search_values: tuple = ()
    risk: bool = False
    warehouse_refs: tuple = ()
    # Read-only projection. Never substitute a displayed subset for a route's original refs.
    filter_members: tuple = field(default=(),compare=False,repr=False)


CATEGORIES = ('需要我办', '机器执行中', '等外部', '已完成', '风险阻断')


def needs_person(head, stage):
    """A number on its own is no evidence of payment or physical receipt."""
    track = head.get('platform_tracking') or {}
    if (head.get('present') or {}).get(stage):
        return True
    if stage == 'payment':
        return bool(track.get('payment_positive') or head.get('cancelled_payment_hold'))
    if stage == 'receipt':
        return bool(track.get('receipt_needs_review') or head.get('retained_receipt'))
    return bool(head.get('received_return') or head.get('legacy_incomplete'))


def order_refs(heads):
    return tuple(sorted((row['oid'], row['warehouse'], row['revision'],
                         row.get('snapshot_digest') or row.get('digest') or '') for row in heads))


def read_platform(path, ax_path):
    from jst_auto_order_store import exists, manual_successors

    jst = []
    if Path(path).is_file():
        with closing(read_connection(path, timeout=.25)) as db:
            if exists(db):
                jst = [dict(online=online, ref=(oid, warehouse), gid=gid, stage=stage,
                            sequence=version, internal=internal, reason=reason)
                       for online, oid, warehouse, gid, stage, version, internal, reason in db.execute(
                           """SELECT online,oid,warehouse,gid,stage,sequence,internal,reason
                           FROM jst_auto_orders WHERE stage NOT IN ('WITHDRAWN','CANCELLED')
                           ORDER BY updated DESC""")]
                handoffs = manual_successors(db)
                if exists(db, 'jst_generation_batches'):
                    batches = {gid:(batch, pos) for gid, batch, pos in db.execute(
                        """SELECT b.gid,b.batch_id,b.position FROM jst_auto_orders o
                           JOIN jst_generation_batches b ON b.gid=o.gid
                           WHERE o.stage NOT IN ('WITHDRAWN','CANCELLED')""")}
                    for record in jst:
                        record['batch'],record['position'] = batches.get(record['gid'], ('',0))
                for record in jst:
                    if record['online'] in handoffs:
                        record['stage']='MANUAL_HANDOFF'
                if exists(db,'jst_fulfillment_checks'):
                    states=dict(db.execute('SELECT online,state FROM jst_fulfillment_checks'))
                    for record in jst:
                        record['payment_state']=states.get(record['online'])
    ax = []
    if Path(ax_path).is_file():
        with closing(read_connection(ax_path, timeout=.25)) as db:
            if exists(db, 'ax_workflows'):
                ax = [json.loads(raw) for (raw,) in db.execute("""SELECT payload FROM ax_workflows
                    WHERE (state NOT IN ('CANCELLED','COMPLETED') OR json_extract(payload,'$.prepared_id') IN (
                        SELECT id FROM ax_workflows WHERE state IN ('READY','COMPLETED_WITH_ERRORS','PAUSED')))
                    AND json_extract(payload,'$.kind') IN ('prepare','upload','receipt')
                    ORDER BY rowid DESC""")]
    return jst, ax


def allocation_groups(records):
    """Keep current allocation batches separate, preserving their original order."""
    grouped = {}
    for record in records:
        grouped.setdefault(record.get('batch') or '', []).append(record)
    for batch in grouped.values():
        yield sorted(batch, key=lambda r:r.get('position', 0))


def jst_decisions(records, heads):
    replies = []
    active = {(h['oid'], h['warehouse']): h for h in heads}
    for record in records:
        head = active.get(record['ref'])
        if not head:
            continue
        stage = record['stage']
        if stage in ('IMPORT_UNKNOWN', 'AUDIT_UNKNOWN'):
            slot = 'original'
        elif record['gid'] != head.get('gid'):
            # Superseded local previews are replaced through the new allocation.
            continue
        elif stage == 'PREPARED' and not record['internal'] and head.get('generation_current',True):
            slot = 'preview'
        elif stage == 'PREVIEWED' and not record['internal']:
            if not head.get('generation_current', True):
                continue
            slot = 'submit'
        elif stage in ('REVIEW', 'IMPORT_FAILED', 'MANUAL_HANDOFF'):
            slot = 'review'
        else:
            continue
        replies.append((slot, record))
    return replies


def primary_jst(candidates, occupied):
    """Keep a single next step. An uncertain import outranks a new local preview."""
    priority = {'checking': 0, 'original': 1, 'review': 2, 'submit': 3, 'preview': 4}
    best = {}
    for slot, record in candidates:
        ref = record['ref']
        if ref in occupied:
            continue
        if ref not in best or priority[slot] < priority[best[ref][0]]:
            best[ref] = (slot, record)
    return list(best.values())


def ax_ref(item):
    source = item.get('head') or item.get('basis') or {}
    if source.get('oid') and source.get('warehouse'):
        return source['oid'], source['warehouse']
    return ('ax', item['key'])


def ax_decisions(jobs, heads, occupied=(), *, just_authorized=()):
    from aoxiang_workflow_state import ACTIVE, original_pending
    from aoxiang_purchase_messages import waiting

    current = {(row['oid'], row['warehouse']): row for row in heads}
    authorized = {(job['prepared_id'], item['key']) for job in jobs if job.get('prepared_id')
                  for item in job['items']}
    authorized.update(just_authorized)
    claimed = set(occupied)
    for job in jobs:  # newest first, from read_platform
        if job.get('successor') or job['state'] in ('CANCELLED','COMPLETED'):
            continue
        groups = {'ready': [], 'review': [], 'waiting': [], 'active': []}
        for item in job['items']:
            head = item.get('head') or item.get('basis') or {}
            if item.get('source_deleted') or item.get('rebuild_to') or item.get('ended_locally'):
                continue
            original = job['kind'] == 'upload' and original_pending(item)
            ref = (head.get('oid'), head.get('warehouse'))
            active = current.get(ref, {})
            if not original and ref[0] and active.get('revision') != head.get('revision'):
                continue
            state = item['state']
            if job['kind'] == 'prepare' and (job['id'], item['key']) in authorized:
                continue
            if job['kind'] == 'prepare' and state == 'PREPARED' and item.get('package') and job['state'] not in ACTIVE:
                payment = (active.get('platform_tracking') or {}).get('payment_basis')
                expected = item.get('expected_payment')
                if expected and (not active.get('health', {}).get('payment')
                                 or tuple(payment or ()) != (expected.get('version'), expected.get('digest'))):
                    groups['review'].append(item)
                else:
                    groups['ready'].append(item)
            elif state in ('PENDING', 'RUNNING') and job['state'] in ('QUEUED', 'RUNNING', 'YIELDED'):
                groups['active'].append(item)
            elif state == 'ACCEPTED' or waiting(item, job['kind']):
                groups['waiting'].append(item)
            elif state in ('FAILED', 'REVIEW') or state == 'PENDING' and job['state'] == 'PAUSED':
                groups['review'].append(item)
        # The same PO can appear in several background jobs. Preserve the
        # original job in the queue, but count only its current work up front.
        for slot in ('active','review','waiting','ready'):
            exposed = []
            for item in groups[slot]:
                ref = ax_ref(item)
                if ref not in claimed:
                    claimed.add(ref)
                    exposed.append(item)
            groups[slot] = exposed
        if groups['ready']:
            groups['ready_amount'] = sum((Decimal(str(item.get('summary', {}).get('amount') or 0))
                                          for item in groups['ready']), Decimal(0))
        yield job, groups


def policy_revision_drafts(path):
    import special_plans as plans

    with plans.connection(path) as db:
        if not plans.exists(db) or not plans.exists(db, 'special_records'):
            return []
        rows = db.execute("""SELECT p.plan,p.title,p.version,r.sha,r.at FROM special_plans p
              JOIN special_records r ON r.object=p.plan AND r.stage=?
               AND r.version=(SELECT max(d.version) FROM special_records d WHERE d.object=r.object AND d.stage=r.stage)
              WHERE p.kind='policy' AND json_extract(r.body,'$.base_version')=p.version
              ORDER BY r.at DESC""", (plans.POLICY_DRAFT,)).fetchall()
        return [row for row in rows if not plans.is_deleted(db, row[0])]
