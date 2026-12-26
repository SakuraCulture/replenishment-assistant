"""Drive the real preparation controls on a validated local synthetic Walk only."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton
from daily_continuity_smoke import visible,require


def watch(w,view):
    table=view.table
    model=table.model()
    w.shot(view,'本地资料')
    total=model.rowCount()
    require(total==w.sample['stores'],('经营资料范围',total))
    w.press(visible(view,'勾选筛选内'))
    require(len(view.chosen())==total,'可见勾选范围')
    if total>1:
        QTest.keyClicks(view.query,'QA87001')
        require(model.rowCount()==1 and len(view.chosen())==1,'筛选外范围保护')
        w.shot(view,'筛选外保护')
        QTest.keyClick(view.query,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(view.query,Qt.Key.Key_Backspace)
        require(model.rowCount()==total and len(view.chosen())==total,'清除后恢复勾选')
    w.press(visible(view,'刷新列表'))
    require(len(view.chosen())==total,'本地刷新不丢勾选')
    w.shot(view,'核对资料与范围')
    w.mark('经营资料预览',states=[(r['scope'],r['state'],r['command'],r['task']) for r in view.rows],
           text=view.title.text(),next=view.scope_note.text(),summary=view.warehouse.text())
    w.press(view.take,decision=True)


def lanes(w):
    import time
    value=w.spec['manual_probe']
    h=w.win
    w.press(h.nav[1])
    spin=w.wait(lambda:h.concurrency if h.concurrency.isVisible() else None,'并发门店可设')
    if value=='auto':
        if not h.automatic_lanes.isChecked():w.press(h.automatic_lanes)
    else:
        require(value in (1,2,4),'隔离并发档位')
        if h.automatic_lanes.isChecked():w.press(h.automatic_lanes)
        require(spin.isEnabled(),'并发设置不可用')
        spin.setFocus()
        for i in range(abs(spin.value()-value)):
            before=time.perf_counter_ns()
            QTest.keyClick(spin,Qt.Key.Key_Up if spin.value()<value else Qt.Key.Key_Down)
            w.result.setdefault('key_events',[]).append([before,time.perf_counter_ns()])
    w.mark('本轮计算档位',spin.value()==(4 if value=='auto' else value),limit=spin.value(),automatic=h.automatic_lanes.isChecked())
    w.shot(h,'本轮并发档位')
    w.press(h.nav[0])
    w.result['calculate_ns']=time.perf_counter_ns()


def observe(w):
    import time
    h=w.win
    if w.spec.get('prep_fault') in ('exit-worker','stop-read','stop-core'):
        from prep_fault_smoke import through_failure
        through_failure(w)
    probes=w.result['switches']=[]
    deadline=time.monotonic()+2300
    target=time.monotonic()+.25
    while h.worker:
        w.pump(30)
        w.check_running()
        if w.modal_error:raise AssertionError(w.modal_error)
        if time.monotonic()>deadline:raise TimeoutError(h.status.text())
        if len(probes)<30 and h.worker and time.monotonic()>target:
            dest=3 if h.pages.currentIndex()==2 else 2
            button=h.nav[dest]
            if button.isEnabled() and button.isVisible():
                start=time.perf_counter_ns()
                w.press(button)
                w.wait(lambda:h.pages.currentIndex()==dest and h.pages.currentWidget().isVisible(),'切换计算页面',10)
                probes.append([start,time.perf_counter_ns()])
                if len(probes)==4:w.shot(h,'计算中切页')
            target=time.monotonic()+.85
    w.result['visible_ns']=time.perf_counter_ns()
    require(len(h.results)==w.sample['stores'] and all(st['state']=='已完成' for st in h.states.values()),
            [(k,s['error']) for k,s in h.states.items() if s['state']!='已完成'][:5])
    if h.pages.currentIndex()!=2:w.press(h.nav[2])
