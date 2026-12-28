"""Explicit synthetic multi-window pressure exercise. No platform session or production directories."""
import os
import time
from functools import wraps
from unittest.mock import patch

from aoxiang_directory import atomic_json


def signal(root, name, **values):
    atomic_json(root/(name+'.json'), dict(pid=os.getpid(), ns=time.time_ns(), **values))


def await_start(root):
    start=time.monotonic()
    while not (root/'allow-overlap.json').is_file():
        if time.monotonic()-start>95:
            raise TimeoutError('等待两店与两份原版签发单就绪')
        time.sleep(.012)


def gated_calculation(root,*args):
    # Align the two workers after admission and input persistence. Waiting
    # belongs outside the measurement of either store's actual calculation.
    from prep_timing import timed_store
    if args[1] in ('QA87002','QA87003'):
        signal(root,'calculator-'+str(os.getpid()),store=args[1])
        await_start(root)
    return timed_store(*args)


def send(w, dialog):
    w.wait(lambda:dialog.selected is not None,'读取原修订')
    warehouse={'heavy-sd':'山东仓','heavy-hb':'河北仓'}[w.phase]
    h=dialog.selected
    w.mark('定位已签发的本仓版本',h['warehouse']==warehouse and h['revision']==1 and len(dialog.products)>=500,
           warehouse=warehouse,number=h['number'],count=len(dialog.products),digest=h['digest'])
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    tabs=dialog.tabs.tabBar()
    QTest.mouseClick(tabs,Qt.MouseButton.LeftButton,pos=tabs.tabRect(1).center())
    w.wait(lambda:dialog.export_btn.isVisible() and dialog.export_btn.isEnabled(),'签发明细页')
    w.shot(dialog,'导出原仓单')
    w.press(dialog.export_btn)
    w.wait(lambda:w.target.is_file() and not w.win.worker and '原归档' in w.win.status.text(),
           '导出结束且原修订保留')
    w.shot(dialog,'原单明细')
    dialog.reject()


def export(w,stack):
    from PySide6.QtWidgets import QFileDialog
    import normal_exports
    wh={'heavy-sd':'山东仓','heavy-hb':'河北仓'}[w.phase]
    h=w.win
    w.stage='大单补导'
    w.target=w.root/(w.phase+'.xlsx')
    assert not w.target.exists()
    stack.enter_context(patch.object(QFileDialog,'getSaveFileName',lambda *a,**k:(str(w.target),'Excel (*.xlsx)')))
    # Record the actual worksheet writing interval, after admission and grouping.
    original=normal_exports._write_workbook

    @wraps(original)
    def started(*args,**kwargs):
        assert 'export_start_ns' not in w.result
        signal(w.root,w.phase+'-waiting')
        await_start(w.root)
        w.result['export_start_ns']=time.time_ns()
        result=original(*args,**kwargs)
        w.result['export_end_ns']=time.time_ns()
        return result

    stack.enter_context(patch.object(normal_exports,'_write_workbook',started))
    h.show_section(2)
    w.wait(lambda:not h.archive_query_pending and h.archive_table.rowCount()==2,'历史仓单列表')
    i=next(i for i,v in enumerate(h.archive_orders) if v['warehouse']==wh)
    h.archive_table.scrollToItem(h.archive_table.item(i,3))
    w.pump(100)
    bar=h.archive_table.horizontalScrollBar()
    bar.setValue(bar.maximum())
    w.pump(100)
    w.shot(h,'原仓单选择')
    w.press(h.archive_table.cellWidget(i,h.archive_table.columnCount()-1))
    if w.modal_error:
        raise AssertionError(w.modal_error)
    w.mark('本仓按原版本补导一次',w.target.is_file() and 'export_end_ns' in w.result,receipt=h.status.text())
    w.shot(h,'补导成功')


def compute(w,stack):
    from threading import Thread
    import batch_service, warehouse_catalog as wc
    from scheduled_smoke import SyntheticPlatforms
    from performance_counters import Counters
    from operating_acceptance import scheduled_inputs
    from workbench_writer import transaction
    from work_admission import shared

    manager=w.win.scheduled
    w.stage='定时补货并行'
    w.wait(lambda:not manager.reader,'等待前台状态稳定')
    assert manager.worker is None
    w.spec['odc']=w.spec['extra']
    catalogs,manifest=scheduled_inputs(w,wc.Repository(w.path.parent).catalogs())
    calls=w.result['schedule_reads']={'calls':[]}
    trace=w.result['transitions']=[]
    readings=w.result['commit_samples']=[]
    from functools import partial
    import prep_timing
    stack.enter_context(patch.object(prep_timing,'timed_store',partial(gated_calculation,w.root)))

    old_run=batch_service.run
    def timed(loaded,jobs,profile,workers,notify,cancel,**kw):
        def save(store,status,result,error):
            start=time.time_ns()
            notify(store,status,result,error)
            persisted=time.time_ns()
            from prep_payload import ScheduledView
            if isinstance(result,ScheduledView):
                assert result.store==store
                result=manager.repo.value(rid,'result:'+store,expected=result.digest)
                assert result['store']==store
            trace.append(dict(store=store,status=status,begin=start,persisted=persisted,
                              task=result.get('task') if result else None))
        return old_run(loaded,jobs,profile,workers,save,cancel,**kw)
    stack.enter_context(patch.object(batch_service,'run',timed))
    def sample():
        real=Counters().system()
        low=(w.root/'allow-overlap.json').exists() and not (w.root/'lift-pressure.json').exists()
        readings.append(dict(ns=time.time_ns(),low=low,actual=real))
        if low:
            return dict(commit_limit_bytes=1<<30,commit_total_bytes=1<<30)
        return real
    def platform(cancel):
        backend=SyntheticPlatforms(manager.repo,catalogs,manifest,cancel,calls)
        backend.commit_sample=sample
        return backend
    manager.platform=platform
    schedule=w.spec['extra_schedule']
    codes=[s['code'] for s in schedule['stores']]
    assert codes==['QA87002','QA87003','QA87004'] and schedule['workers']==2
    slow=w.result['slow_commits']=[]
    def inject():
        await_start(w.root)
        for n in range(3):
            with transaction(w.path,operation='qa.pressure.'+str(n)) as db:
                assert db.execute('SELECT COUNT(*) FROM normal_orders').fetchone()[0]==1
                start=time.time_ns()
                if n==0:db.execute('CREATE TABLE qa_pressure(seq INTEGER PRIMARY KEY,queued INTEGER NOT NULL)')
                db.execute('INSERT INTO qa_pressure VALUES(?,?)',(n,start))
                time.sleep(.43)
            slow.append([start,time.time_ns()])
        w.result['congested']=shared.congested_until>shared.clock()
    task=manager.repo.manual(schedule)
    rid=w.result['schedule_id']=task['id']
    signal(w.root,'schedule-active',rid=rid)
    writer=Thread(target=inject,daemon=True)
    writer.start()
    manager.poll()
    manager.open_history()
    ui=manager.dialog
    ui.tabs.setCurrentIndex(1)
    def blocked():
        if not trace or trace[-1]['status']!='等待内存' or writer.is_alive():return
        r=manager.repo.get(rid)
        if [s['state'] for s in r['stores']]==['READY','READY','WAITING_MEMORY']:
            return r
    checkpoint=w.wait(blocked,'两笔结果先提交，第三店等待内存',140)
    before=manager.repo.digests(rid)
    results=['result:'+s for s in codes]
    w.result['midpoint']=dict(ns=time.time_ns(),stores=checkpoint['stores'],digests=before,epoch=checkpoint['epoch'])
    w.mark('压力期已落两笔且未放行第三店',all(k in before for k in results[:2]) and results[-1] not in before)
    w.wait(lambda:not ui.worker and any(v['id']==rid and v['stores'][-1:][0].get('state')=='WAITING_MEMORY'
                                         for v in ui.records if v.get('stores')),'前台显示压力等待',12)
    w.shot(ui,'已保存两家等待第三家')
    signal(w.root,'lift-pressure',rid=rid)
    w.wait(lambda:not manager.worker and manager.repo.get(rid)['state']=='COMPLETE','原号续算完成',100)
    after=manager.repo.digests(rid)
    r=manager.repo.get(rid)
    w.result['end']=dict(ns=time.time_ns(),stores=r['stores'],digests=after,epoch=r['epoch'])
    for state in ('计算中','已完成'):
        actual=[s['store'] for s in trace if s['status']==state]
        w.mark(state+'各店一次',sorted(actual)==codes and actual[-1]==codes[-1],sequence=actual)
    w.mark('原号原次，前两家固化摘要保持，第三家只补一次',
           checkpoint['epoch']==r['epoch'] and all(after[k]==before[k] for k in results[:2]) and results[2] in after)
    w.mark('连续三次慢提交',w.result['congested'] and len(slow)==3 and all(b-a>=400_000_000 for a,b in slow))
    w.wait(lambda:not ui.worker and any(v['id']==rid and v['state']=='COMPLETE' for v in ui.records),'完成在界面可见',15)
    w.shot(ui,'原号续算三家完成')
    ui.reject()
    w.wait(lambda:not manager.worker and not manager.publisher,'原仓版本更新结束')


def exercise(w,stack):
    if w.phase=='compute':
        return compute(w,stack)
    return export(w,stack)
