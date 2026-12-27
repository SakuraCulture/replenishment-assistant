"""Exercise the sealed one-store QA87 fixture at real Windows process boundaries."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from threading import Event
import time
import traceback
from unittest.mock import patch
from types import SimpleNamespace

from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox,QTableWidget,QMessageBox,QToolButton
from aoxiang_directory import atomic_json,file_hash
from daily_continuity_smoke import visible,require,stamp


def load(path):
    return json.loads(path.read_text('utf8'))


def counts(w):
    with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        require(db.execute('PRAGMA quick_check').fetchall()==[('ok',)],'隔离库完整性')
        tables={x[0] for x in db.execute("select name from sqlite_master where type='table'")}
        stages=['return','operations','payment','receipt']
        counts={}
        for tab in ('normal_revisions','normal_events','warehouse_execution_heads'):
            counts[tab]=db.execute('select count(*) from '+tab).fetchone()[0] if tab in tables else 0
        if 'normal_events' in tables:
            counts.update(db.execute('select action,count(*) from normal_events group by action'))
        for stage in stages:
            counts[stage]=list(db.execute('select warehouse,stage,version,digest from lifecycle_versions where stage=? order by warehouse',(stage,))) if 'lifecycle_versions' in tables else []
            counts[stage+'_events']=db.execute("select count(*) from lifecycle_events where stage=? and action='确认完整单据'",(stage,)).fetchone()[0] if 'lifecycle_events' in tables else 0
        return counts


def install(w,stack):
    import lifecycle_recovery as recovery
    import lifecycle_store as ledger
    phase,side=w.spec['io_point'].split('-')
    require(w.spec['frozen_sha256']=='e100437f91ee9477b38c051025aa6ab52550e2442f0315ddaf7ccb4927a27afc'
            and w.n==2 and w.spec['mode']=='scheduled' and not w.spec['live_platform'],'限签名隔离样本')
    if phase=='sign':
        require(side in ('before','after','partial','temporary'),'中断位置')
        return
    require(phase in ('return','operations','payment') and side in ('before','after'),'中断位置')
    def pause(op):
        require(op['state']=='prepared' and len(op['entries'])==w.n and
                all(e['stage']==phase for e in op['entries']),'原操作回执')
        atomic_json(w.root/'exercise-result.json',{**w.result,'interrupted':True, 'interrupted_at':stamp(),
                    'origin':op['id']})
        atomic_json(w.root/'ready-kill.json',dict(pid=os.getpid(),stage=phase,side=side,
                    at=stamp(),identity=op['id'],entries=op['entries']))
        # The isolated supervisor terminates only the process it launched.
        Event().wait(50)
        raise TimeoutError('外部中断测试未在限时内接管')
    if side=='before':
        original=ledger.insert_version
        def insert(db,head,stage,*args,**kwargs):
            result=original(db,head,stage,*args,**kwargs)
            if stage==phase:
                require(db.in_transaction and db.execute('select count(*) from lifecycle_versions where stage=?',
                                                        (stage,)).fetchone()==(1,),'事务内一张')
                [op]=[i for i in map(load,recovery.directory(w.path).glob('*.json'))
                      if i['state']=='prepared' and i['entries'][0]['stage']==phase]
                pause(op)
            return result
        stack.enter_context(patch.object(ledger,'insert_version',insert))
    else:
        publish=recovery._publish
        def after(path,value):
            if value['state']=='completed' and value['entries'][0]['stage']==phase:
                pause(load(recovery.directory(w.path)/(value['id']+'.json')))
            return publish(path,value)
        stack.enter_context(patch.object(recovery,'_publish',after))


def replay(w,stack):
    import lifecycle_recovery as recovery
    import export_recovery
    from lifecycle_recovery_ui import RecoveryDialog
    note=load(w.root/'ready-kill.json')
    phase,side=w.spec['io_point'].split('-')
    old=load(w.root/'exercise-result.json')
    require(note['pid']!=os.getpid() and old['interrupted'] and
            old['exe_sha256']==w.result['exe_sha256'] and w.n==2,'新进程核对原操作')
    identity=note['identity']
    w.stage='中断重开'
    before=counts(w)
    w.mark('原编号重启',original=identity,pid=os.getpid(),before=before,cut=note)
    if phase=='sign' and side=='before':
        require(not before['normal_revisions'] and not before['warehouse_execution_heads'],'不能有半份签发')
        review=export_recovery.inspect(w.path,identity)
        require(all(r['action']=='blocked' for r in review['items']),review)
        w.stage='准备与签发'
        mm=w.win.scheduled
        mm.poll()
        w.press(w.wait(lambda:visible(w.board,'审核本批'),'接手原计算，不重算',35))
        w.wait(lambda:getattr(w.win,'scheduled_source_run',None)==old['schedule_id']
               and w.win.daily_desk.review.sign.isEnabled(),'重开原计算',80)
        w.shot(w.win,'原批未签发可重开')
        w.press(w.win.daily_desk.review.sign)
        w.wait(lambda:w.win.signing_footer.import_returns.isVisible(),'按原计算重新确认')
        result=counts(w)
        w.mark('无半单，同批原计算签发一次',result['normal_revisions']==1 and result['确认归档']==1
               and result['带号导出']==2 and result['warehouse_execution_heads']==2,post=result)
        w.shot(w.win,'原计算签发结果')
        return
    stack.enter_context(patch('catalog_session_ui.manager',lambda *_: SimpleNamespace(session=w.jst)))
    files={x.name:(file_hash(x),x.stat().st_mtime_ns) for x in w.export.glob('*.xlsx') if not x.name.startswith('.')}
    if phase=='sign':
        review=export_recovery.inspect(w.path,identity)
        expected=['keep','export'] if side=='partial' else ['export','export']
        require([r['action'] for r in review['items']]==expected,review['items'])
        require(before['normal_revisions']==1 and before['确认归档']==1 and
                before['warehouse_execution_heads']==2 and len(files)==expected.count('keep'),before)
    else:
        action='completed' if side=='after' else 'retry'
        state=recovery.inspect(w.path,identity)
        require(state['action']==action,(state['action'],state['message']))
        require(len(before[phase])==before[phase+'_events']==(w.n if side=='after' else 0),before)
    w.press(w.win.navigation.buttons['tracking'])
    page=w.wait(lambda:w.desk.current if w.desk.isVisible() and w.desk.stage is None
                and w.desk.current and hasattr(w.desk.current,'count') and w.desk.current.table.isEnabled()
                else None,'进入订单跟踪总览',25)
    w.wait(lambda:page.reader.active is None and page.reader.pending is None,'恢复入口就绪')
    w.shot(w.win,'中断重启总览')
    steps=[]
    errors=[]
    stopped=False
    seen=set()
    deadline=time.monotonic()+65
    def tick():
        if stopped:return
        QTimer.singleShot(100,page,tick)
        d=w.app.activeModalWidget()
        if not d:return
        try:
            if errors:
                d.reject()
                return
            if time.monotonic()>deadline:raise TimeoutError((d.windowTitle(),steps))
            if d in seen:return
            if isinstance(d,QMessageBox):
                raise AssertionError(d.text())
            if isinstance(d,RecoveryDialog):
                if d.busy:return
                seen.add(d)
                if phase=='sign':
                    try:
                        w.press(d.export)
                    finally:
                        d.accept()
                    return
                idx=d.choices.findData(identity)
                require(idx>=0,'找不到原操作')
                d.choices.setCurrentIndex(idx)
                require(d.review and d.review['action']==action and d.go.isEnabled(),d.note.text())
                w.shot(d,'恢复原保存回执')
                steps.append(d.go.text())
                w.press(d.go,decision=True)
                w.wait(lambda:d.receipt and d.go.isEnabled(),'确认恢复完整回执',25)
                require(len(d.receipt)==w.n,d.note.text())
                w.shot(d,'原编号恢复核实')
                steps.append(d.go.text())
                w.press(d.go)
            elif d.windowTitle()=='导出任务与恢复':
                seen.add(d)
                box=d.findChild(QComboBox)
                idx=box.findData(identity)
                require(idx>=0,'恢复记录查不到')
                box.setCurrentIndex(idx)
                w.press(visible(d,'核对所选任务'))
                table=d.findChild(QTableWidget)
                choices=[table.item(i,0).checkState()==Qt.CheckState.Checked for i in range(table.rowCount())]
                require(choices==[r=='export' for r in expected],choices)
                steps.append(choices)
                w.shot(d,'核实已完成并勾选未完成')
                with patch('export_locations.directory',return_value=str(w.root)):
                    w.press(visible(d,'按勾选项恢复'),decision=True)
                d.accept()
            elif d.windowTitle().startswith('恢复结果'):
                seen.add(d)
                steps.append('恢复结果')
                w.shot(d,'签发副本补齐')
                QTest.keyClick(d,Qt.Key.Key_Escape)
        except Exception:
            errors.append(traceback.format_exc())
            d.reject()
    tool=next(x for x in page.findChildren(QToolButton) if x.text()=='作业' and x.isVisible())
    menu=tool.menu()
    menu.popup(tool.mapToGlobal(tool.rect().bottomLeft()))
    w.wait(menu.isVisible,'作业菜单')
    action_button=next(a for a in menu.actions() if a.text()=='恢复并继续原操作')
    require(action_button.isEnabled(),'原操作不可恢复')
    w.shot(menu,'作业菜单')
    QTimer.singleShot(100,page,tick)
    try:
        QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(action_button).center())
    finally:
        stopped=True
    require(not errors,errors)
    after=counts(w)
    if phase=='sign':
        reviewed=export_recovery.inspect(w.path,identity)
        w.mark('只补缺失仓单导出，不重复签发',len(steps)==2 and steps[-1]=='恢复结果'
               and all(r['action']=='keep' for r in reviewed['items']) and
               before['确认归档']==after['确认归档']==1 and after['带号导出']==2
               and all((file_hash(w.export/k),(w.export/k).stat().st_mtime_ns)==v for k,v in files.items()),
               result=after,steps=steps,outputs=[r['path'] for r in reviewed['items']])
    else:
        actual=sorted((e['head']['warehouse'],phase,e['version'],e['digest'])
                      for e in note['entries'])
        w.mark('原任务一次保存，重开无重复回传、签发或实付',len(steps)==2 and after[phase]==actual
               and after[phase+'_events']==w.n and recovery.inspect(w.path,identity)['action']=='completed'
               and (side!='after' or before==after),steps=steps,post=after)
        if phase=='payment':
            w.wait(lambda:any(j['kind']=='prepare' and j['state']=='READY' for j in w.manager.store.list()),
                   '只沿原实付自动接续预览',80)
            w.mark('恢复实付不代替上传授权',not w.ax.state['uploads'])
    w.shot(w.win,'恢复工作台')
