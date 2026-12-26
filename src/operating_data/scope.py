"""One dated preview for local reading or a user-requested AX refresh.

The preview is not an order. Only Jobs.register persists a dispatch intent.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json

from .audit import ReviewRequired, token
from .availability import AVAILABLE, MISSING, snapshot
from .eligibility import local_authority, observation
from .receipts import SHANGHAI

REUSE = '使用可用资料'
FILL = '仅补取缺失资料'
UPDATE = '更新勾选门店'


def format_time(stamp, *, now=None):
    if not stamp:
        return '观测时间未知'
    value = datetime.fromisoformat(stamp)
    diff = ((now or datetime.now(SHANGHAI)) - value).total_seconds()
    age = '时钟待核' if diff < -60 else (f'{int(diff/3600)} 小时前' if diff >= 3600
                                       else f'{max(0,int(diff/60))} 分钟前')
    return f'{value:%m-%d %H:%M:%S} · {age}'


def frozen_reports(loaded):
    """Snapshot descriptors only. A store with several files is never one new input."""
    result = {}
    intake = (loaded or {}).get('intake', {})
    for f in intake.get('files', ()):
        if f.get('error'):
            continue
        choice = f.get('operating') or {}
        proof = choice.get('ref', {})
        for code in (f.get('verified_stores') or f.get('rows_by_store') or {}):
            doc = result.setdefault(code, dict(proof=proof, files=[], observed=f.get('observed_at','')))
            doc['files'].append(intake.get('hashes', {}).get(f['path'], ''))
            if len(doc['files']) > 1:
                doc.update(proof={}, observed='')
    for code in (loaded or {}).get('stores', {}):
        result.setdefault(code, dict(proof={}, files=[], observed=''))
    return result


def same_evidence(prior, incoming, digest, root, cancel):
    """A second task is a new receipt, not necessarily a changed input.

    Do not elide a switch of account, use scope, decoder, logical store,
    manual/verified mode or business day. Identity is checked by the reader
    before this function and the prior input must be independently owned.
    """
    from store_inputs import owners
    codes = owners(incoming)
    choice = incoming.get('operating') or {}
    proof = choice.get('ref')
    if not proof or choice.get('mode')!='active' or len(codes)!=1:
        return False
    old = [f for f in prior.get('files',()) if not f.get('error') and owners(f) & codes]
    if len(old)!=1 or owners(old[0])!=codes or prior['hashes'].get(old[0]['path'])!=digest:
        return False
    previous = old[0].get('operating') or {}
    anchor = previous.get('ref', {})
    if previous.get('mode')!='active' or previous.get('use') not in ('daily','update'):
        return False
    if choice.get('use')!='update' or not anchor.get('dataset'):
        return False
    if any(not proof.get(k) or proof[k]!=anchor.get(k) for k in ('owner','source_sha','access','day')):
        return False
    if proof['source_sha']!=digest or proof['access'].get('scope') not in codes:
        return False
    # An earlier version may have become unusable since the batch was loaded.
    from .readers import _scope
    _scope(choice,root,'ax',digest)
    center,ref,access,use,_=_scope(previous,root,'ax',digest)
    center.verify(ref,access,use,cancel=cancel)
    return True


def eligible(rows, action):
    if action == FILL:
        return [r for r in rows if r['state']==MISSING and not r['pending']]
    if action == UPDATE:
        return [r for r in rows if not r['pending'] and not r['issues']]
    if action == REUSE:
        return [r for r in rows if r.get('version') and (
            r['state']==AVAILABLE or r.get('frozen') and r['frozen'].get('proof')!=r['version']['proof'])]
    raise ReviewRequired('未知办理方式')


def _guard(row):
    return token(row['scope'],row['sources'],row['pending'],row['issues'])


@dataclass(frozen=True)
class Request:
    day: str
    use: str
    action: str
    account: str
    keys: tuple
    mapping: str

    @property
    def codes(self):
        return tuple(x for x,_ in self.keys)

    @property
    def policy(self):
        return 'refresh' if self.action==UPDATE else 'reuse'

    @classmethod
    def preview(cls, root, day, use, action, selected):
        from work_repository import today
        if day!=today():
            raise ReviewRequired('只可为今天补取或更新。历史任务请查看原凭据')
        if action not in (FILL,UPDATE) or not selected or eligible(selected,action)!=selected:
            raise ReviewRequired('没有符合条件的范围，待核项目先查原任务')
        keys=tuple((r['scope'],_guard(r)) for r in selected)
        if len(dict(keys))!=len(keys):
            raise ReviewRequired('本次门店重复')
        auth=local_authority(root)
        return cls(day,use,action,auth.account,keys,token([auth.targets[c] for c,_ in keys]))

    def register(self, jobs, configuration, codes, policy):
        from aoxiang_acquisition import export_intent
        from work_repository import today
        if (self.day!=today() or self.codes!=tuple(codes) or policy!=self.policy
                or token(configuration.get('account_binding'))!=self.account):
            raise ReviewRequired('本次日期、范围、企业或登录已变，请返回刷新本地清单')
        root=jobs.path.parent.parent
        command,context=export_intent(jobs,configuration,codes,policy,day=self.day)
        def validate(db):
            # This check runs immediately before registration under the existing
            # AX jobs writer. A concurrent window cannot reserve the same scope.
            auth=local_authority(root)
            if (self.day!=today() or auth.account!=self.account or
                    token([auth.targets.get(c) for c in codes])!=self.mapping):
                raise ReviewRequired('门店、账号或业务日已变化，请刷新后再办理')
            for code in codes:
                auth.check(dict(command=command,context=context),code)
            for raw,ctx,rec in db.execute("""SELECT command, context, record FROM ax_jobs
                    WHERE state NOT IN ('SUCCEEDED','COMPLETED_WITH_ERRORS','CANCELLED','ENDED')"""):
                old, prior=json.loads(raw),json.loads(ctx)
                if (old.get('operation')!='replenishment.export'
                        or prior.get('purpose','replenishment')!='replenishment'
                        or old['account_binding']['merchant_code']!=configuration['account_binding']['merchant_code']):
                    continue
                done=set(prior.get('local_ended_codes',()))
                done.update(x['warehouse_code'] for x in json.loads(rec or '{}').get('items',())
                            if x.get('state') in ('SUCCEEDED','CANCELLED','ENDED'))
                if set(codes).intersection(old['scope']['warehouse_codes'])-done:
                    raise ReviewRequired('所选门店已有原任务，请先核对 '+old['command_id'])
            current=snapshot(root,self.day,self.use,codes)
            if (tuple((r['scope'],_guard(r)) for r in current)!=self.keys
                    or eligible(current,self.action)!=current):
                raise ReviewRequired('有新资料、待核任务或权限变化。本次未派发，请返回刷新')
        return jobs.register(command,dict(context,reuse_action=self.action),validate=validate)


def catalog_impact(codes, routes, adopted, current):
    """Include both configured warehouses, even when that SKU currently falls to the other one."""
    changed={}
    for wh, before in adopted.items():
        after=current.get(wh,{})
        if any(before.get(k)!=after.get(k) for k in ('revision','source_sha256')):
            changed[wh]=(before.get('revision') or '待核',after.get('revision') or '待核')
    impacted={}
    unknown=[]
    for code in codes:
        route=routes.get(code) or {}
        if not route.get('primary'):
            unknown.append(code)
            continue
        match=[wh for wh in (route['primary'],route.get('secondary')) if wh and wh in changed]
        if match:
            impacted[code]=match
    return changed, impacted, unknown


def scheduled_rows(repo, run):
    """Read a frozen scheduled manifest. Never consult the active version selector here."""
    doc=repo.value(run['id'],'sales',{}) or {}
    files={}
    for entry in doc.get('files',()):
        files.setdefault(entry['warehouse_code'],[]).append(entry)
    rows=[]
    for store in run['stores']:
        code=store['code']
        for f in files.get(code,[{}]):
            op=f.get('operating') or {}
            proof=op.get('ref',{})
            stamp,reason=observation(run['day'],f)
            rows.append([store.get('name',code),code,run['day'],
                         ('已冻结' if f else '查原任务' if run.get('external',{}).get('ax') else '待取数'),
                         ('正式读取' if op.get('mode')=='active' else '原件双路核对' if op else '原件' if f else '—'),
                         format_time(stamp) if stamp else reason, f.get('rows','—'),
                         proof.get('dataset') or f.get('sha256','—'),f.get('task_id','—'),
                         doc.get('command_id') or run.get('external',{}).get('ax','—'),
                         proof.get('access',{}).get('account','')[:10],store.get('message','')])
    return rows
