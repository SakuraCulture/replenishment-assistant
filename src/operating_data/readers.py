"""Explicit file-or-version boundary. No lookup by newest date or file name."""
from __future__ import annotations

from functools import partial
from pathlib import Path

from runtime_support import Cancelled
from .audit import ReviewRequired,token
from .bridge import selected,warn
from .identity import Access
from .receipts import ax_access,ax_event
from .store import Center


class Selection(list):
    """Picklable transport only. Job snapshots persist ordinary dict receipts."""
    def __init__(self,paths,choices):
        super().__init__(paths)
        self.choices=choices


def paths_for(value,paths=None,*,use=None):
    sources=value['files']
    rows=[str(Path(p).resolve()) for p in (paths if paths is not None else [f['file'] for f in sources])]
    choices={}
    for f in sources:
        if f.get('operating'):
            c=f['operating']
            ref=c['ref']
            access=ax_access(value['request'],value['context'],f['warehouse_code'])
            if (ref['access']!=dict(zip(('platform','account','scope','purpose'),access.key))
                    or ref['source_sha']!=f['sha256'] or ref['day']!=value['context']['day']
                    or ref['event']!=token('ax',value['command_id'],str(f['index']))
                    or use and c['use']!=use):
                raise ReviewRequired('采用资料与原任务、门店或业务日不符')
            key=str(Path(f['file']).resolve())
            if key in choices or key not in rows:
                raise ReviewRequired('采用资料未与本次门店一一对应')
            choices[key]=c
    return Selection(rows,choices) if choices else rows


def choose_ax(root,job,index,actual,use,*,progress=lambda _:None,cancel=None,allow_new=None):
    if not use:
        return None
    center=Center.optional(root)
    if not center:
        return None
    code=job['command']['scope']['warehouse_codes'][index]
    access=ax_access(job['command'],job['context'],code)
    flags=center.features(access)
    if use not in flags and 'shadow' not in flags:
        return None
    try:
        from .eligibility import check_receipt, local_authority
        local_authority(root).check(job,code)
        check_receipt(job,job['record']['items'][index],job['context']['day'],code)
        event=ax_event(job,index)
        return selected(center,event,actual,use,progress=progress,cancel=cancel,job=job,
                        allow_new=(use!='strategy' if allow_new is None else allow_new))
    except Cancelled:
        raise
    except Exception as exc:
        if use in flags:
            raise
        warn(exc,progress)
        return None


def _scope(choice,root,platform,expected=None):
    if root is None:
        from data_location import root as location
        root=location()
    center=Center(root)
    ref=choice['ref']
    use=choice['use']
    access=Access(**ref['access'])
    event,d=center.inspect_ref(ref,access,use)
    if access.platform!=platform or expected and expected!=event.source_sha:
        raise ReviewRequired('来源、用途或摘要与预计不符')
    mode=choice['mode']
    from .compatibility import permits
    if (mode not in ('active','shadow') or mode=='active' and not permits(center,access,use,ref)
            or mode=='shadow' and 'shadow' not in center.features(access)):
        raise ReviewRequired('所选入口已关闭，保留原作业。请先核实读取许可和兼容办理条件')
    return center,ref,access,use,event


def check_ax_path(center,event,path):
    from .catalog import mapped
    base=center.root/'aoxiang/component-state/command-files'
    source=mapped(center.root,path)
    expected=base/event.operation/f'{event.item}-{event.source_sha}.xlsx'
    if (expected.parent.parent!=base or source!=expected or not source.is_relative_to(base)):
        raise ReviewRequired('采用路径与原回执标识不一致')
    return source


def sales(choice,root,required,include,cancel,expected,path,*,verified=None):
    center,ref,a,use,event=_scope(choice,root,'ax',expected)
    check_ax_path(center,event,path)
    data=center.read_table(ref,a,use,required,include=include,cancel=cancel,shadow=choice.get('mode')=='shadow',
                           **({'verified':verified} if verified is not None else {}))
    return event.source_sha,data


def checked(index,path,*,sources,root=None,cancel=None,**kw):
    """Work spawned per file, never return a second adoptable output."""
    from file_intake import check_file
    choice=sources.get(path)
    if not choice:
        return check_file(index,path,cancel=cancel,**kw)
    if choice['mode']=='active':
        return check_file(index,path,cancel=cancel,operating=choice,root=root,**kw)
    from .activity import record
    record('shadow_parse',root=root,ref=choice['ref']['dataset'],use=choice['use'])
    old=check_file(index,path,cancel=cancel,**kw)
    try:
        new=check_file(index,path,cancel=cancel,operating=choice,root=root,**kw)
        from .compare import intake
        proof=intake(old,new)
        old['_shadow']=dict(value=new,proof=proof,ref=choice['ref'])
    except Cancelled:
        raise
    except Exception as exc:
        old['_shadow_error']=str(exc)[:160]
    return old


def files(paths,progress,cancel,choices,root=None):
    from file_intake import checked_files
    if not choices:
        yield from checked_files(paths,progress,cancel)
        return
    fn=partial(checked,sources=choices,root=root)
    for item in checked_files(paths,progress,cancel,task=fn):
        if item.get('_shadow_error'):
            warn(ReviewRequired(item['_shadow_error']),progress)
        elif item.get('_shadow'):
            progress(f"经营资料双路核对 · {item['_shadow']['proof']['rows']} 行输入一致")
        yield item


def version_files(data):
    """Recheck supplied proofs, not the latest event. A frozen draft may be
    inspected offline. Re-entering the formal path has a separate write fence.
    """
    versions={}
    for r in data.get('files',()):
        choice=r.get('operating')
        if not choice:
            continue
        path=r['path']
        expected=data['hashes'].get(path)
        if (choice['mode']!='active' or not expected or path in versions or r.get('error')
                or expected!=choice['ref']['source_sha']):
            raise ReviewRequired('经营资料版本与原采用摘要不一致')
        if not data.get('frozen'):
            center,_,_,_,event=_scope(choice,None,'ax',expected)
            check_ax_path(center,event,path)
            center.locate(event.month)
            if set(r['verified_stores'])!={event.access.scope}:
                raise ReviewRequired('已读明细与版本范围不一致')
        versions[path]=expected
    return versions


def retain(dbpath,path,expected,report,progress,cancel):
    from source_archive import capture
    choice=(report or {}).get('operating')
    if choice and choice['mode']=='active':
        center,ref,a,use,event=_scope(choice,Path(dbpath).parent,'ax',expected)
        source=check_ax_path(center,event,path)
        from .retention import skip_duplicate
        if source.exists() and skip_duplicate(center,event,ref,source):
            center.verify(ref,a,use,cancel=cancel)
            progress('新自动建议已按批准范围核验，保留受管暂存原件，未追加二进制副本')
            return
        if not source.exists():
            center.verify(ref,a,use,cancel=cancel)
            progress('原件缺席，沿用本次核验的完整经营版本。复原表不可替代原始凭据。')
            return
    capture(dbpath,path,expected,progress,cancel)
