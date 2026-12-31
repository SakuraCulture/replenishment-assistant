"""Select the best verified evidence per store without adopting any daily work."""
from collections import defaultdict, Counter
from contextlib import closing
from pathlib import Path
import sqlite3

from runtime_support import Cancelled, checkpoint
from scheduled_snapshots import Results, Reference, identity_for
from strategy_archives import Saved, collect_inputs, find
from strategy_stock import take
from strategy_trial_store import folder, signature, save, read
from strategy_trial_inputs import proof
from work_repository import read_connection

TITLES=('今日完整','仅今日库存','仅历史参考','无可用资料')
NAMES={'current':'当前日常','schedule':'定时作业','daily':'日常快照','ax':'已验收建议'}


def counts(report):
    return dict(Counter(group(v) for v in report.get('coverage',{}).values()))


def group(v):
    if v.get('full') and not v.get('missing'):
        return TITLES[0]
    if v.get('known'):
        return TITLES[1]
    if v.get('history'):
        return TITLES[2]
    return TITLES[3]


def descriptor(item):
    return {k:item[k] for k in ('id','day','sha','number','kind','label','at','full') if k in item}


def pick(items):
    for full in (True,False):
        for kind in NAMES:
            matches=[i for i in items if i['kind']==kind and bool(i['full'])==full]
            if not matches:
                continue
            if len({v['sha'] for v in matches})>1:
                return None
            return matches[0]


def preferences(home,uid,day):
    saved=read(home,'choice',signature(uid))
    return saved['items'] if saved and saved.get('day')==day and saved.get('job')==uid else {}


def choose(home,uid,day,changes):
    items=preferences(home,uid,day)
    for s,choice in changes.items():
        if choice:
            items[s]=choice
        else:
            items.pop(s,None)
    save(home,'choice',signature(uid),dict(job=uid,day=day,items=items))


class Sources(Results):
    """Each read job owns its own lazy result cursor, day and set of choices."""
    def __init__(self,repo,job,stores,current,loaded,profile,*,blocked=()):
        super().__init__({}, {})
        self.path,self.home=Path(repo.path),folder(repo)
        self.job,self.day,self.scope=job.uid,job.day,set(stores)
        self.current,self.loaded,self.profile=current,loaded,profile
        self.blocked=set(blocked)
        self.selected,self.history,self.problems={},{},{}
        self.options=defaultdict(list)
        self.local={}
        self.complete=False
        self.raw=None
        self.raw_for=set()

    def collect(self,cancel,*,all_options=False):
        if self.complete:
            return
        from strategy_reference import advice
        choices=preferences(self.home,self.job,self.day)
        other=set()
        for s in self.scope:
            source=identity_for(self.current,s) if s in self.current else None
            if source:
                pinned=isinstance(source,Reference)
                full=bool(self.loaded)
                if not pinned:
                    from product_strategy_impact import source_day
                    try:
                        # Both an in-progress manual run and a large reopened day
                        # may retain only the immutable receipt for this store.
                        data=source if isinstance(source,dict) else source.read()
                        if data.get('store',s)!=s:
                            raise ValueError('结果不属于当前门店')
                        full=bool(full and data.get('effective_settings',{}).get('warehouses'))
                        observed=source_day(data,s)
                        del data
                    except (OSError,ValueError,RuntimeError,KeyError,sqlite3.Error) as exc:
                        self.problems[s]='当前日常依据待核 · '+str(exc)[:110]
                        continue
                    if observed!=self.day:
                        other.add(s)
                        continue
                self.options[s].append(dict(id='current',label='定时作业' if pinned else '当前日常',
                         kind='current',day=self.day,number=source.run if pinned else '当前',
                         sha=getattr(source,'digest',''),full=full,ref=source))
                if full and s not in choices and not all_options:
                    continue
            other.add(s)
        if other:
            try:
                for s,items in find(self.path,self.day,other,cancel).items():
                    self.options[s].extend(items)
                for s,entry in advice(self.path,self.day,other,cancel).items():
                    self.options[s].extend(entry)
            except Cancelled:
                raise
            except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,RuntimeError) as exc:
                for s in other:
                    self.problems[s]='本地来源待核 · '+str(exc)[:110]
        for s in self.scope:
            checkpoint(cancel)
            available=self.options[s]
            if s in self.blocked:
                self.problems[s]='本店正在更新资料，完成后重新核对'
                continue
            if s in choices:
                prior=choices[s]
                one=next((v for v in available if v['id']==prior['id'] and
                          (not prior.get('sha') or v.get('sha')==prior['sha'])),None)
                if not one:
                    self.problems[s]='上次采用的资料已变化，请在资料与进度中重选'
                    continue
            else:
                one=pick(available)
            if not one:
                if available:
                    self.problems[s]='存在不同版本的同日资料，请选择依据'
                continue
            self.selected[s]=one
            if isinstance(one['ref'],dict):
                self.overrides[s]=one['ref']
            else:
                self.refs[s]=one['ref']
        missing=self.scope-self.selected.keys()
        if missing:
            try:
                # History is a locator only until the operator requests the separate comparison.
                for s,records in find(self.path,self.day,missing,cancel,before=True).items():
                    self.history[s]=sorted(records,key=lambda v:(v['day'],v['at']),reverse=True)
            except (OSError,sqlite3.Error,ValueError,KeyError,TypeError) as exc:
                for s in missing:
                    self.problems.setdefault(s,'历史库存待核 · '+str(exc)[:100])
        self.complete=True

    def describe(self,s,info):
        one=self.selected.get(s)
        summary=dict(info)
        if one:
            summary.update(source=one['label'],origin=descriptor(one))
            if not one['full']:
                summary.update(full=False,reason='已核库存，缺同版整店输入或参数')
        if s in self.history:
            summary.update(history=[descriptor(v) for v in self.history[s]])
            if not one:
                summary.update(source='历史可查 · 未计入今日')
        if s in self.problems:
            summary.update(full=False,reason=self.problems[s])
        return summary

    def strategy_inputs(self,wanted,cancel):
        self.collect(cancel)
        wanted=set(wanted)
        if not self.raw or not wanted<=self.raw_for:
            self.raw=collect_inputs(self,wanted,cancel)
            self.raw_for=wanted
        return self.raw

    def mapped(self,store):
        return self.selected.get(store,{}).get('kind') in ('daily','ax')


def prepare(inventory,cancel):
    if isinstance(inventory,Sources):
        from supply_trials import prepare_routes
        prepare_routes(inventory, cancel)


def capture_editor(editor,job,stores):
    host=editor.owner.host
    current=take(editor.inventory(),stores)
    loaded=host.loaded if host.job_day==job.day and not host.input_dirty else None
    updates=getattr(getattr(host,'production',None),'updates',None)
    busy=getattr(updates,'in_progress_codes',()) if getattr(updates,'busy',False) else ()
    return Sources(editor.owner.repo,job,stores,current,loaded,host.profile,blocked=busy)
