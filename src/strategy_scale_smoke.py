"""Offline-only checks of the actual 70,000-pair editor, confirmation and durable receipt."""
from contextlib import closing
import csv
import gzip
from time import perf_counter as clock

from PySide6.QtCore import QObject,QEvent,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from strategy_cycle_smoke import plain,trace
from strategy_job import ARCHIVE,drafts,unpack
from work_repository import read_connection


def details(ui,r,phase):
    cols=('wh','available','transit','position','step','box','price','sale','old_gap','gap','gap_cost',
          'old_cover','required','capacity','cover','missed','cover_delta','cover_value',
          'original','proposed','net','indirect','pending','unit')
    with gzip.open(ui.root/(ui.report['mode']+'-'+phase+'.csv.gz'),'wt',encoding='utf-8-sig',newline='',compresslevel=2) as f:
        out=csv.writer(f)
        out.writerow(('store','sku',*cols))
        for (s,k),entry in r['details'].items():
            out.writerow((s,k,*(entry.get(c) for c in cols)))


class Repaint(QObject):
    """First repaint after the expected visible state is committed, not return from mouseClick."""
    start=None
    elapsed=None
    def eventFilter(self,sender,event):
        if self.start is not None and event.type()==QEvent.Type.Paint and self.elapsed is None:
            self.elapsed=clock()-self.start
        return False


def foreground(ui,d):
    """Timestamp first paint and verified response while the real trial is running."""
    from strategy_increment_smoke import screen
    report=ui.report['foreground']=[]
    watch=Repaint(d)
    def act(title,control,dispatch,ok):
        QTest.qWait(70)
        assert d.trial_active and d.isVisible() and control.isVisible()
        control.installEventFilter(watch)
        try:
            watch.elapsed=None
            watch.start=clock()
            dispatch()
            sent=clock()-watch.start
            ui.wait(lambda:ok() and watch.elapsed is not None,'测算中 · '+title,10)
            report.append(dict(action=title,returned=sent,paint=watch.elapsed,confirmed=clock()-watch.start,
                               page=d.pages.number.value(),running=d.trial_active))
        finally:
            watch.start=None
            control.removeEventFilter(watch)
    ui.wait(lambda:d.pages.forward.isEnabled() and d.pages.isVisible(),'测算中分页就绪',15)
    rev=d.j.rev
    for store in ('QA41','QA42','QA43'):
        first=d.pages.number.value()
        table=d.pages.current()
        act('下一页',table.viewport(),lambda:ui.click(d.pages.forward),lambda:table.rows.page==first+1)
        act('上一页',table.viewport(),lambda:ui.click(d.pages.back),lambda:table.rows.page==first)
        act('键入门店',d.search,lambda:screen(ui,d,store),lambda:d.search.text()==store)
        act('清空筛选',d.search,lambda:screen(ui,d,''),lambda:not d.search.text())
    ui.check(all(r['running'] for r in report) and d.j.rev==rev,'精算时切页和筛选不改变作业修订')
    ui.shot('精算中-表格可操作',d)


def interaction(ui,d):
    from strategy_job import pair_of
    replies=ui.report['paint']=[]
    field=d.table.rows
    assert len(field.identities)==70000 and not d.marked
    assert '下限' in field.headers[6],field.headers
    watch=Repaint(d)
    def visible(control,label,func):
        QTest.qWait(20)
        control.installEventFilter(watch)
        try:
            watch.elapsed=None
            watch.start=clock()
            func()
            done=clock()-watch.start
            ui.wait(lambda:watch.elapsed is not None,label+'重绘',8)
            replies.append(dict(name=label,returned=done,visible=watch.elapsed))
        finally:
            watch.start=None
            control.removeEventFilter(watch)
    for i in range(15):
        visible(d.table.viewport(),'勾选全部',lambda:ui.click(d.check_results))
        assert d.marked==d.j.active
        visible(d.table.viewport(),'清空勾选',lambda:ui.click(d.cancel_marks))
        assert not d.marked
    keys=tuple(field.identities)
    a,b=keys[199:201]
    before=dict(d.j.edits)
    i=next(i for i,n in enumerate(keys[:100]) if pair_of(d.j.row(n))[0]=='QA01')
    first=keys[i]
    before_single=clock()
    ui.direct(d.table,i,6,11)
    ui.report['single_automation']=clock()-before_single
    t=clock()
    ui.wait(lambda:str(d.j.row(first).get('minimum'))=='11','单行生效',5)
    single=ui.report['single_after_return']=clock()-t
    assert {k for k in d.changes() if d.j.edits[k]!=before[k]}=={first}
    ui.report['single_visible_upper_bound']=single+ui.report['single_automation']
    d.table.setCurrentIndex(field.index(199,6))
    ui.modal(lambda:d.table.paste('5\n7'),'核对批量范围',
             lambda b:ui.click(b.button(QMessageBox.StandardButton.Yes),'跨页两行粘贴'))
    assert tuple(str(d.j.row(k)['minimum']) for k in (a,b))==('5','7')
    touched={k for k in d.changes() if d.j.edits[k]!=before[k]}
    ui.check(touched=={a,b,first},'单改和跨页粘贴仅触及 1+2 个目标')
    ui.tick(d.table,199)
    assert d.marked=={a}
    ui.click(d.undo_btn)
    ui.wait(lambda:a not in d.changes(),'恢复指定行')
    ui.check(d.changes()==d.j.active-{a} and str(d.j.row(b)['minimum'])=='7' and not d.marked,
             '撤销一行没有撤销相邻页、范围外或单改行')
    ui.ready(d,'局部编辑最终核对')
    ui.check(not d.review.get('audit'),'连续设置、粘贴和筛选未执行整店测算')
    ui.shot('大规模编辑-局部撤销',d)


def submit(ui,d,r):
    from work_admission import shared
    ui.typed(d.who,'QA-SAVE','填写本次经办人')
    ui.all_written(d)
    ui.wait(lambda:d.save.isEnabled(),'核对全部',30)
    timing=ui.report['commit']=dict(size=len(d.j.active),phase=r['phase'],measured=sorted(r['complete']))
    def confirm(x):
        timing['preview_seconds']=clock()-timing['begin']
        rows=x.tabs.widget(0).rows
        assert len(rows.identities)==timing['size']
        timing['pages']=rows.pages
        ui.shot(ui.report['mode']+'-确认页',x)
        timing['clicked']=clock()
        ui.click(x.save)
    timing['begin']=clock()
    ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
    timing['returned']=clock()-timing['clicked']
    assert d.owner.receipt and d.closed,(d.note.original,d.owner.receipt)
    timing['receipt']=d.owner.receipt
    timing['writes']=plain(list(shared.writes))
    trace(ui.root,'确认后回执 '+str(timing['returned']))


def saved(ui,m,repo):
    timing=ui.report['commit']
    n=timing['size']
    ui.wait(lambda:m.ready and len(m.ledger)==n and len(m.records)==n+1,'保存后管理台刷新',240)
    timing['ledger']=clock()-timing['clicked']
    ui.shot(ui.report['mode']+'-管理台回执',m)
    rules=repo.list()
    new=[z for z in rules if z['minimum']==18 and z['maximum']==24]
    assert len(rules)==n+1 and len(new)==n and not drafts(repo)
    with closing(read_connection(repo.path)) as db:
        rows=list(db.execute('SELECT token,job,operator,details FROM '+ARCHIVE))
    assert len(rows)==1
    token,uid,account,data=rows[0]
    info=unpack(data)
    assert uid==ui.report['job'] and account=='QA-SAVE' and token[:10] in timing['receipt']
    assert len(info['submitted'])==len(set(info['submitted']))==len(info['saved'])==n
    assert {i for _,i,_,_ in info['saved']}=={r['id'] for r in new}
    assert {row for row,*_ in info['saved']}==set(info['submitted'])
    assert info['measured']==timing['measured'] and info['impact']['count']==n
    with gzip.open(ui.root/'saved.csv.gz','wt',encoding='utf-8-sig',newline='') as f:
        out=csv.writer(f)
        out.writerow(('store','sku','min','max','id','revision'))
        for z in new:
            out.writerow(tuple(z[k] for k in ('store','sku','minimum','maximum','id','revision')))
    timing.update(token=token,submitted=len(info['submitted']),coverage=info['coverage'],impact=info['impact'])
    ui.check(len({(a['store'],a['sku']) for a in new})==n,'提交范围逐行相符，无重复，一份回执，原策略仍保留')
