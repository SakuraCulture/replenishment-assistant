"""Business-triggered local lookups. No platform APIs and no policy mutations."""
from dataclasses import dataclass, replace
from pathlib import Path

from runtime_support import checkpoint
from .audit import ReviewRequired, token
from .availability import AVAILABLE, MISSING, snapshot
from .effective import permitted
from .eligibility import check_receipt,local_authority,no_conflict,observation
from .receipts import ax_event
from .store import Center, CODEC, PARSER


class Closing:
    def __init__(self, requested):
        self.is_set=requested

    def wait(self, seconds):
        import time
        if not self.is_set():
            time.sleep(seconds)
        return self.is_set()


@dataclass(frozen=True)
class Local:
    value: dict
    codes: tuple


def verify_ax(authority,job,index,day):
    item=job['record']['items'][index]
    code=item['warehouse_code']
    authority.check(job,code)
    check_receipt(job,item,day,code)
    if not observation(day,item.get('result'))[0]:
        raise ReviewRequired(code+' · 原回执缺可靠库存观察时刻，不能自动用作本日库存')
    return ax_event(job,index)


def _missing(center,event):
    with center.reader() as db:
        no_conflict(db,event.id)
        prior=db.execute('SELECT identity_sha FROM intake_event WHERE id=?',(event.id,)).fetchone()
        state=db.execute('SELECT state FROM dataset WHERE id=?',(event.dataset_id(CODEC,PARSER),)).fetchone()
    if prior and prior[0]!=event.fingerprint:
        center.incident(event.id,'CONFLICT',event.fingerprint)
        raise ReviewRequired('同一采集任务的身份、时点或回执冲突，请先核对原任务')
    return not state or state[0] in ('WAITING','WRITING','CHECKING')


def _originals(center,auth,day,codes,use,cancel):
    """Only approved, same-day originals in this action. Never scan folders."""
    from store_originals import _records
    from .readers import check_ax_path
    seen=set()
    for job in _records(center.root/'aoxiang',day):
        checkpoint(cancel)
        if (job['state'] in ('ENDED','CANCELLED')
                or token(job['command'].get('account_binding'))!=auth.account):
            continue
        original=job['command']['scope']['warehouse_codes']
        relevant=codes.intersection(original).difference(job['context'].get('local_ended_codes',()))
        if not relevant:
            continue
        items=job['record'].get('items',())
        for index,code in enumerate(original):
            if code not in relevant:
                continue
            if index<len(items) and items[index].get('state') in ('CANCELLED','ENDED'):
                continue
            if len(items)!=len(original) or items[index].get('state')!='SUCCEEDED':
                raise ReviewRequired(code+' · 已有采集仍待核实，请沿原任务继续，未再次取数')
            event=verify_ax(auth,job,index,day)
            if event.access.scope!=code or event.access.purpose!='replenishment':
                raise ReviewRequired('采集用途或门店已经变更')
            if event.id in seen or not _missing(center,event):
                continue
            if not permitted(center,event.access,use,existing=True):
                continue
            seen.add(event.id)
            path=check_ax_path(center,event,items[index]['result']['file'])
            yield event,path,job,index


def _recover(center,auth,day,codes,use,progress,cancel):
    """One original at a time under the existing optional resource budget.

    Each published version and block checkpoint outlives this request. An
    interrupted read is resumed only when this scope is requested again.
    """
    from .bridge import background
    from .activity import record
    for n,(event,path,job,index) in enumerate(_originals(center,auth,day,codes,use,cancel),1):
        checkpoint(cancel)
        progress(f'核对本次所需原件 {n} · {event.access.scope} · 沿原任务补建，不重新取数')
        with background(event.size,cancel,progress):
            if not permitted(center,event.access,use,existing=True):
                raise ReviewRequired('经营资料许可已变化，请刷新核对')
            if verify_ax(local_authority(center.root),job,index,day)!=event:
                raise ReviewRequired('门店或原任务已变化，停止补建')
            if _missing(center,event):
                record('demand_intake',root=center.root,ref=event.dataset_id(CODEC,PARSER),use=use)
                center.capture(replace(event,origin='history'),path,cancel=cancel)


def preferred(root,day,codes,configuration,progress,cancel,*,use='daily',prepare_missing=False):
    """An exact, single-command local selection or an explicit safe fallback."""
    from .availability import _policy
    from .picker import confirm
    if use not in ('daily','update') or not codes or len(set(codes))!=len(codes):
        raise ReviewRequired('采用范围或入口不明确')
    center=Center.optional(Path(root))
    if not center or not configuration or configuration.get('enabled') is not True:
        return None
    account=token(configuration.get('account_binding'))
    with center.reader() as db:
        flags,_,_,_=_policy(db,account,use)
    approved={s for s in codes if use in flags[s]}
    if not approved:
        progress('本入口无本地读取许可或正使用兼容模式，沿原采集流程办理')
        return None
    auth=local_authority(root)
    if account!=auth.account or not approved.issubset(auth.targets):
        raise ReviewRequired('当前账号或门店目录与申请范围不同，请核对原记录')
    progress(f'核对 {len(approved)} 家门店当日原任务和已许可的版本')
    _recover(center,auth,day,approved,use,progress,cancel)
    rows=snapshot(root,day,use,[s for s in codes if s in approved],progress,cancel)
    issues=[r for r in rows if r['state'] not in (AVAILABLE,MISSING)]
    if issues:
        x=issues[0]
        raise ReviewRequired(f"{len(issues)} 家资料待核 · {x['scope']} {x['reason']}。未发起新采集，请查看原任务。")
    choices=[r['version'] for r in rows if r['state']==AVAILABLE]
    if not choices:
        if prepare_missing and len(approved)==len(codes):
            from .scope import Request, FILL
            return Request.preview(root,day,use,FILL,rows)
        return None
    if len(choices)!=len(codes) or len({v['command'] for v in choices})!=1:
        raise ReviewRequired(f'本次有 {len(choices)} 家已有合格资料，所选范围不能合为同一原任务。'
                             '请在准备数据的“经营资料复用”按原批采用或仅补取缺失资料，未重复取数。')
    value=confirm(root,day,use,choices,progress,cancel,automatic=True)
    return Local(value,tuple(codes))
