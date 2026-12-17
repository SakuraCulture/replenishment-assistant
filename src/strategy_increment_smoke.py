"""Isolated desktop acceptance of incremental actions, restoration and authorization."""
from time import perf_counter as clock

from PySide6.QtWidgets import QMessageBox
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt,QTimer

from strategy_impact_smoke import measure,write
from strategy_tables import Table


def more(ui,d,prefix):
    # Let the previous popup finish its hide/release before clicking the same button again.
    QTest.qWait(160)
    picked=[]
    def choose():
        menu=d.actions.menu()
        if picked or not menu.isVisible():
            return
        picked.append(True)
        action=next(x for x in menu.actions() if x.text().startswith(prefix) and x.isVisible())
        ui.event(action.text())
        QTest.mouseClick(menu,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,menu.actionGeometry(action).center())
    menu=d.actions.menu()
    def opened():
        QTimer.singleShot(80,menu,choose)
    menu.aboutToShow.connect(opened)
    try:
        ui.click(d.actions)
        if not picked:
            if not menu.isVisible():
                ui.event('键盘展开更多操作')
                QTest.keyClick(d.actions,Qt.Key.Key_Space)
            ui.wait(lambda:bool(picked),'已展开操作清单',4)
    finally:
        menu.aboutToShow.disconnect(opened)


def screen(ui,d,s):
    ui.typed(d.search,s,'只看 '+(s or '全范围'))
    ui.wait(lambda:not d.filter_wait.isActive() and d.filtered and
        (all(d.index[n][0]==s for n in d.filtered) if s else len(d.filtered)==len(d.j.active)),s+' 选中范围核对',8)


def paste(ui,d,count,qty):
    ids=d.table.rows.identities[:count]
    assert len(ids)==count and d.table.rows.page==1
    prior=d.j.rev
    d.table.setCurrentIndex(d.table.rows.index(0,6))
    ui.event(f'从首格粘贴 {count} 行','粘贴',0)
    start=clock()
    if count==1:
        ui.direct(d.table,0,6,qty)
    else:
        ui.modal(lambda:d.table.paste('\n'.join([str(qty)]*count)),'核对批量范围',
                 lambda box:ui.click(box.button(QMessageBox.StandardButton.Yes),'确认本次批量范围'))
    ui.wait(lambda:d.j.rev==prior+1,'一次改动一个修订',5)
    elapsed=clock()-start
    ui.check(all(str(d.j.row(n)['minimum'])==str(qty) for n in ids),'复核粘贴目标 '+str(count)+' 行')
    return set(ids),elapsed


def check_increment(ui,d,title,shops):
    before=ui.ready(d,'变更后可用结果 '+title)
    assert set(before['complete'])==set(d.j.stores)-set(shops),(before['complete'],shops,d.note.original)
    ui.all_written(d)
    r=measure(ui,d,title)
    invoked={s:row['calls'] for s,row in r['audit'].items() if row['calls']}
    assert set(invoked)==set(shops),invoked
    assert all([(v['side'],v['lines']) for v in calls]==[('future',20000)] for calls in invoked.values())
    assert set(r['complete'])==set(d.j.stores) and not r['model_errors']
    ui.check(all(r['audit'][s]['mode']=='reused' for s in set(d.j.stores)-set(shops)),
             title+' 仅拟方案每店一次，其他门店全部复用')
    assert r['summary']['net']==r['summary']['purchase_after']-r['summary']['purchase_before']
    return r


def increments(ui,d,r,short=False):
    ui.report['changes']={}
    initial={k:row['proposed'] for k,row in r['audit'].items()}
    screen(ui,d,'QA41')
    assert len(d.filtered)==583
    for n,v in ((1,20),(500,16),(583,13)):
        old=d.j.edits.copy()
        ids,elapsed=paste(ui,d,n,v)
        ui.check({k for k,a in d.j.edits.items() if a!=old[k]}==ids,'实际修改 '+str(n)+' 行，筛选外未变')
        ui.report['changes'][str(n)]=dict(seconds=elapsed,groups=len(ids),shop='QA41',minimum=v,
                                         skus=[d.index[i][1] for i in sorted(ids)])
        r=check_increment(ui,d,'one-'+str(n),['QA41'])
        assert {s for s,a in r['audit'].items() if a['proposed']!=initial[s]}=={'QA41'}
        if short:
            return
    ui.shot('增量-01-单店583款',d)
    screen(ui,d,'')
    for n,v in ((3,15),(10,21)):
        order=d.table.rows.identities
        chosen=list(dict.fromkeys(d.index[i][0] for i in order))[:n]
        cells=[i for i in order if d.index[i][0] in chosen]
        assert cells==list(order[:len(cells)])
        ids,elapsed=paste(ui,d,len(cells),v)
        ui.report['changes'][str(n)+'店']=dict(seconds=elapsed,groups=len(ids),shops=chosen,minimum=v)
        r=check_increment(ui,d,str(n)+'stores',chosen)
    ui.shot('增量-02-十店',d)

    def mark(stores):
        if d.marked:
            ui.click(d.cancel_marks)
        for s in stores:
            screen(ui,d,s)
            ui.click(d.check_results)
        screen(ui,d,'')
        assert set(d.marked)=={i for i in d.j.active if d.index[i][0] in stores}
    def remove(stores):
        mark(stores)
        prior=d.j.rev
        more(ui,d,'移出筛选内')
        ui.wait(lambda:d.j.rev>prior,'移出已选店品')
        assert all(s not in d.j.stores for s in stores)
        result=ui.ready(d,'移出后重验 '+str(len(stores)))
        assert not any(v['calls'] for v in result['audit'].values())
        assert set(result['complete'])==set(d.j.stores)
        return result

    added=['QA66','QA67','QA68','QA69','QA70']
    mark(added)
    ui.typed(d.lo,14,'调整五店原有草稿')
    ui.click(d.apply)
    reduced=remove(added)
    assert len(reduced['complete'])==115
    def add_back(x):
        t=x.findChild(Table)
        assert len(t.rows.identities)==2915
        ui.enter(x,'勾选全部移出项')
        ui.enter(x,'重新纳入勾选组合')
    ui.modal(lambda:more(ui,d,'查看范围外'),'移出的组合 · 勾选后才重新纳入',add_back)
    ui.report['changes']['增5店']=dict(shops=added,minimum=14)
    r=check_increment(ui,d,'add5',added)
    final=remove(added[-2:])
    assert len(final['complete'])==118
    for k in ('purchase_before','purchase_after','net'):
        assert r['summary'][k]-sum(r['stores'][s][k] for s in added[-2:])==final['summary'][k]
    ui.report['changes']['移2店']=dict(shops=added[-2:],total=len(final['complete']),outside=len(d.j.pending(outside=True)))
    write(ui.root/'remove2-per-shop.json',final['audit'])
    ui.shot('增量-03-移出两店',d)
    ui.check(True,'移出整店不调用模型，原额、拟额和增减净额准确扣回')


def pause_full(ui,d,root,abort=False):
    """Hold a dispatch at the specified count so a human-speed click can reach it."""
    from threading import Event
    from unittest.mock import patch
    import strategy_trial_queue as queue
    from strategy_trial_store import record,folder
    arrived=Event()
    release=Event()
    original=queue.wait
    def controlled(active,**kwargs):
        snap=d.trial.stats
        if (not arrived.is_set() and snap.get('done')==68 and len(active)==4
            and snap['counts'].get('running')==4):
            arrived.set()
            if not release.wait(30):
                raise RuntimeError('未收到隔离暂停操作')
        done,rest=original(active,**kwargs)
        if len(done)>1 and snap.get('done',0)<68:
            # Publish one ready item at a time so the exact target state can be observed.
            left={next(iter(done))}
            return left,set(active)-left
        return done,rest
    with patch.object(queue,'lanes',return_value=4),patch.object(queue,'wait',controlled):
        ui.click(d.measure,'四路运行，35 店已有完成凭据')
        trial=d.trial
        try:
            ui.wait(arrived.is_set,'暂停注入点',420)
            ui.wait(lambda:'68/120' in d.fin.original,'暂停前可见完成数',8)
            snap=trial.stats
            ui.report['when']=snap
            ui.shot('68家完成-含35复用-4运行-48排队',d)
            assert snap['counts']==dict(computed=33,reused=35,queued=48,running=4),snap['counts']
            write(root/'before-interruption.json',ui.report)
            if abort:
                # A separate QA controller terminates only this synthetic child process tree.
                (root/'controlled-interrupt.ready').write_text(str(__import__('os').getpid()),'utf8')
                ui.wait(lambda:False,'等待隔离控制端触发意外中断',23)
            ui.click(d.trial_stop,'主动暂停并安全收尾')
        finally:
            release.set()
        ui.wait(lambda:not d.trial_active,'停止派发后已在算门店安全完成',65)
        ui.report['paused']=record(folder(d.owner.repo),d.j.uid)
        ui.check(len(d.review['complete'])==72 and ui.report['paused']['state']=='paused',
                 '已派门店安全收尾，未派门店留待手动继续')
        ui.shot('暂停保持',d)
    ui.all_written(d)
    ui.click(d.quit_btn)


def resume_partial(ui,d,mode):
    from strategy_trial_store import record,folder
    r=ui.ready(d,'重启，重新校验原凭据',140)
    old=record(folder(d.owner.repo),d.j.uid)
    ui.report['restored']=dict(verified=sorted(r['complete']),record=old)
    QTest.qWait(1000)
    ui.check(not d.trial_active and old==record(folder(d.owner.repo),d.j.uid) and
             not any(v['calls'] for v in r['audit'].values()),'重启后先验明已完成门店，无隐式新调用')
    if 'repair' in mode:
        assert len(r['complete'])==119
    else:
        assert (68<=len(r['complete'])<=72) and old['state'] in ('paused','running','pausing')
    ui.shot('重启核对-继续前-'+mode,d)
    done=measure(ui,d,'resume')
    assert set(done['complete'])==set(d.j.stores)
    assert all(not done['audit'][s]['calls'] for s in r['complete'])
    expected=set(d.j.stores)-r['complete']
    calls={s:[c['side'] for c in v['calls']] for s,v in done['audit'].items() if v['calls']}
    assert all(v==['future'] for v in calls.values()) and calls.keys()<=expected
    ui.check(len(done['complete'])==120,'继续仅办剩余门店，完成合计无重复')
    return done
