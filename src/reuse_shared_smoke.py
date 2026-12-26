"""A synthetic second publisher writes the new warehouse *while* the first desk is open."""
from __future__ import annotations

import json
from daily_continuity_smoke import require,visible
from reuse_ui_smoke import press,modal


def frozen_results(results):
    """Verify the pinned receipt AND the full result, even after an LRU eviction."""
    import hashlib
    from manual_checkpoint import Reference
    from scheduled_snapshots import identity_for
    from snapshot_json import dumps
    current={}
    for code in results:
        ident=identity_for(results,code)
        value=results[code]
        signature=hashlib.sha256(dumps(value).encode('utf8')).hexdigest()
        if isinstance(ident,Reference):
            require(ident.name=='result:'+code and ident.digest==signature,'门店计算回执与结果不一致')
        current[code]=(id(ident),value.get('task'),signature)
    return current


def exercise(a,show,update):
    from preparation_smoke import lanes,observe
    from operating_data.scope import frozen_reports
    h=a.win
    require(a.sample['stores']==4 and str(a.spec['manual_probe'])=='2','合成四店')
    show(True)
    a.wait(lambda:h.loaded and not h.worker and visible(h,'获取资料并计算'),'取得原批')
    lanes(a)
    a.press(visible(h,'获取资料并计算'))
    observe(a)
    first=frozen_reports(h.loaded)
    from copy import deepcopy
    old=deepcopy(h.loaded['catalogs'])
    results=frozen_results(h.results)
    a.shot(h,'明确计算后')
    a.press(h.save_job_btn)
    a.wait(lambda:not h.job_dirty and h.saved_time,'草稿保存回执')
    a.mark('本轮已保存',tasks=results,day=h.job_day,refs=first,
           catalogs={w:r['revision'] for w,r in old.items()})
    if update:return
    a.press(h.nav[0])
    ready=a.root/'change-request.json'
    require(not ready.exists(),'已登记')
    def desk(view):
        require(not view.changed,'原仓已不一致')
        a.shot(view,'同步发布前')
        ready.write_text(json.dumps(dict(wh='山东仓',old=old['山东仓']['revision'])),'utf8')
        a.wait(lambda:(a.root/'catalog-ready.json').is_file(),'隔离新回执落盘',100)
        press(a,view,'刷新列表')
        a.shot(view,'同窗仓变化')
        def affected(box):
            a.shot(box,'明确仓和规则范围')
            a.mark('变更提示和原依据',set(view.changed)=={'山东仓'} and set(view.impacted)==
                   {'QA87001','QA87002','QA87004'},rows=view.impact_rows(set()),routes=view.routes,
                   changed=view.changed,impacted=view.impacted,other=view.dependencies)
            press(a,box,'关闭')
        modal(a,lambda:press(a,view,'版本变化与影响'),affected,lambda d:d.objectName()=='interactionReview')
        press(a,view,'返回')
    modal(a,lambda:press(a,h,'经营资料复用'),desk,lambda d:d.objectName()=='reusableSources')
    after=frozen_reports(h.loaded)
    actual=frozen_results(h.results)
    a.mark('不动原批',not h.worker and first==after and old==h.loaded['catalogs'] and
           results==actual,first=first,tasks=results,after=after,actual=actual,
           same_catalogs=old==h.loaded['catalogs'],idle=not h.worker)
