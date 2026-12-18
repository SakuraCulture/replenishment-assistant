"""Assertions for closed daily continuity fixtures. Never activate features here."""
from __future__ import annotations

from operating_data.identity import Access
from operating_data.store import Center


def verify_absent(root,spec,sample,name,digest):
    file=sample/name
    ref=spec['odc']['versions'][name]
    if (not file.resolve().is_relative_to(sample) or file.exists() or ref['source_sha']!=digest
            or ('ax' if name.startswith('sales/') else 'jst')!=ref['access']['platform']):
        raise ValueError('无原件样本路径、来源或摘要不符')
    Center(root/'settings').verify(ref,Access(**ref['access']),'history')


def verify_adoption(walk):
    loaded=walk.win.loaded
    cfg=walk.spec['odc']
    expected=[v for k,v in cfg['versions'].items() if k.startswith('sales/')]
    actual=[f.get('operating',{}).get('ref') for f in loaded['intake']['files']]
    if cfg['mode']=='shadow':
        ok=not any(actual) and bool(getattr(loaded,'secondary',None))
    else:
        ok=(len(actual)==len(expected)>0 and all(expected.count(v)==1 for v in actual)
            and len(set(v['dataset'] for v in actual))==len(actual))
    walk.mark('采用清单逐店核对原采集版本',ok,expected=len(expected),
              mode=cfg['mode'],actual=[v['dataset'] if v else None for v in actual])


def update(driver,before,old):
    import json
    from unittest.mock import patch
    from aoxiang_jobs import Jobs
    from store_resume_smoke import TT
    from store_resume_cases import ready,no_change,verify_difference,save_draft
    from store_resume_evidence import documents,save
    d=driver
    h=d.h
    cfg=json.loads((d.root/'odc.json').read_text('utf-8'))
    missing=d.case=='odcMissing'
    if missing:
        d.require(len(before)==25 and TT not in before and d.v.counts['资料就绪']==25,
                  '25 家已有结果，只有目标门店待补',counts=d.v.counts)
    if d.case=='odcForty':
        d.require(len(before)==40 and any(set(x.get('verified_stores',{}))=={TT,'D03'}
                  for x in h.loaded['intake']['files']),'40 家中两店原来共用一份资料')
    with patch.object(Jobs,'dispatch',side_effect=AssertionError('禁止额外派发导出')) as send:
        d.click(d.v.version_button)
        d.settled()
        reports=h.loaded['intake']['files']
        refs=[x['operating'] for x in reports if x.get('operating')]
        d.require(len(refs)==1 and refs[0]==dict(mode='active',use='update',ref=cfg['ref'])
                  and len(d.report['reads'])==1 and len(d.report['reads'][0])==1,
                  '只读取并采用所选原采集版本',actual=refs)
        ready(d,before)
        after=d.observe('after')
        no_change(d,before,after,[TT])
        if not missing:
            verify_difference(d,before,after)
        d.require(send.call_count==0,'本地采用没有派发新导出',dispatches=send.call_count)
        save_draft(d)
    afterdocs=documents(h.work_repository.path)
    save(d.out/'documents-after.json',afterdocs)
    d.require(old==afterdocs,'原单、付款、采购及履约版本保持原值')


def scheduled_inputs(walk,catalogs):
    from aoxiang_jobs import Jobs
    from aoxiang_acquisition import manifest
    cfg=walk.spec['odc']
    folder=walk.path.parent/'aoxiang'
    job=Jobs(folder/'jobs.sqlite3').get(cfg.get('command','qa-frozen-ax'))
    value=manifest(job,folder/'component-state',use='scheduled')
    refs=[f['operating']['ref'] for f in value['files']]
    expected=[r for k,r in cfg['versions'].items() if k.startswith('sales/')]
    walk.mark('定时本轮采用原采集号和逐店版本',refs==expected and len(refs)>0,
              ids=[v['dataset'] for v in refs])
    return {k:(dict(v,operating=dict(v['operating'],use='scheduled'))
               if v.get('operating') else v) for k,v in catalogs.items()},value


def scheduled_result(walk,run):
    from operating_data.schedules import check
    check(walk.win.scheduled.repo,run)
    plan=walk.spec['odc']
    actual=run.get('operating',{})
    if plan['mode']=='active':
        expected={'sales'}
        for key,ref in plan['versions'].items():
            code=ref['access']['scope']
            if key.startswith('sales/'):
                expected.update(['input:'+code,'result:'+code])
            elif key.startswith('catalogs/'):
                expected.add('catalog:'+code)
        walk.mark('定时逐店验收、输入、结果的采用回执完整',set(actual)==expected,receipts=actual)
    else:
        walk.mark('对照侧无定时采用回执',not actual)
