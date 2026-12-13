"""Native Windows workflow checks. Restricted to isolated, synthetic test fixtures."""
from contextlib import closing
import json
import os
from pathlib import Path
import sys
from time import monotonic, time
import traceback

from PySide6.QtCore import Qt, QTimer, QEventLoop
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QPushButton, QDialog, QComboBox, QTableWidget,
                               QLineEdit, QCheckBox, QFileDialog, QMessageBox)


def start_smoke(app,win,args):
    out=Path(args[0]).resolve()
    case=args[1]
    spec=json.loads((out/'synthetic.json').read_text(encoding='utf-8'))
    path=Path(win.work_repository.path).resolve()
    if (not spec.get('synthetic') or spec.get('live_platform') is not False
            or case not in ('zero','reopen','manual','manual_reopen','hold','load')
            or spec['case']!={'reopen':'zero','manual_reopen':'manual'}.get(case,case)
            or path.parent!=out/'settings'
            or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=out/'settings'):
        raise ValueError('Requires an isolated daily flow fixture')
    for task in (win.jst_generator,win.aoxiang_workflows,win.browser_status,win.scheduled,win.jst_fulfillment_runner):
        task.timer.stop()
    win.jst_generator.stopped=True
    win.aoxiang_workflows.stopping=True
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    if case in ('manual','manual_reopen'):
        import jst_manual_outcome
        jst_manual_outcome.permission_file=lambda:out/'program-data'/'日常单经办权限.json'
    import catalog_sync_ui
    report=dict(frozen=bool(getattr(sys,'frozen',False)),case=case,passed=False,log=[],screens=[],
                simulated_reads=[],live_platform=False)
    def save():
        (out/(case+'-result.json')).write_text(json.dumps(report,ensure_ascii=False,default=str,indent=2),'utf8')

    def record(name,**fields):
        report['log'].append(dict(step=name,t=time(),**fields))
        save()

    def fail_read(owner,folder,path,warehouses,purpose,resume,scope,progress,cancel,**options):
        report['simulated_reads'].extend(warehouses)
        return {'batch':{'purpose':purpose,'items':[
            {'account':{'warehouse':wh},'error':{'code':'CONTROL_NOT_READY','message':'离线验证，模拟库存未连接'}}
            for wh in warehouses]},'stopped':False}

    catalog_sync_ui.collect_scoped=fail_read

    def shot(widget,title):
        app.processEvents()
        name=case+'-'+title+'.png'
        assert widget.grab().save(str(out/name)),name
        report['screens'].append(name)
        save()

    def wait(test,title,seconds=22):
        end=monotonic()+seconds
        while not test():
            if monotonic()>end:
                raise TimeoutError(title+' '+win.status.text())
            loop = QEventLoop()
            QTimer.singleShot(35, loop.quit)
            loop.exec()

    def click(widget):
        assert widget.isEnabled() and widget.isVisible(),widget.text()
        start=monotonic()
        QTest.mouseClick(widget,Qt.MouseButton.LeftButton)
        app.processEvents()
        return round(1000*(monotonic()-start),1)

    def button(widget,title):
        return next(b for b in widget.findChildren(QPushButton) if b.text()==title)

    def calculation_wait(expected):
        """Constrain the reported headroom only. Use the real pool and task window."""
        from threading import Event
        from unittest.mock import patch
        from performance_counters import Counters
        import batch_service
        release=Event()
        system=Counters().system
        execute=batch_service.run
        samples=[]
        def headroom():
            actual=system()
            room=actual['commit_limit_bytes']-actual['commit_total_bytes']
            reported=min(room,1054*1024**2) if samples and not release.is_set() else room
            samples.append(dict(time=time(),real=room,reported=reported))
            return {**actual,'commit_limit_bytes':actual['commit_total_bytes']+reported}
        def injected(*args,**kwargs):
            return execute(*args,**kwargs,system=headroom)
        center=win.production_tasks
        win.concurrency.setValue(1)
        with patch.object(batch_service,'run',injected):
            try:
                win.start_calculation(list(expected),background=True)
                assert win.worker
                item,=[i for i in center.items if i.worker is win.worker]
                center.open()
                view=center.window
                wait(lambda:item.state=='WAITING' and item.progress=='1/3' and item.elapsed()[0]>1,'后台等待资源',90)
                view.refresh()
                note=view.note.text()
                assert view.item() is item and '已完成 1/3 家' in note and '等待内存' in note and '提交余量' in note
                assert '自动继续' in note and item.status()=='等待资源'
                assert sum(win.states[s]['state']=='已完成' for s in expected)==1
                first=next(s for s in expected if win.states[s]['state']=='已完成')
                saved=win.results[first]
                shot(view,'后台等待内存')
                record('等待资源',id=item.id,state=item.status(),note=note,progress=item.progress,
                       times=item.times(),first=first,samples=samples.copy())
            finally:
                release.set()
            wait(lambda:win.worker is None and item.worker is None,'资源恢复自动继续',120)
        view.refresh()
        assert item.state=='COMPLETE' and item.progress=='3/3' and item.waited>=.9
        assert item.id==next(v['id'] for v in report['log'] if v['step']=='等待资源')
        assert all(win.states[s]['state']=='已完成' for s in expected) and win.results[first] is saved
        assert '等待内存' not in item.message
        shot(view,'后台恢复完成')
        record('原任务自动完成',id=item.id,state=item.status(),note=item.message,progress=item.progress,
               times=item.times(),wait_seconds=item.waited,stores=sorted(expected),first_result_preserved=True,
               samples=samples)
        view.hide()

    def load():
        from jst_auto_order_ui import Profiles, delivery
        files=spec['files']
        expected=spec['orders']
        win.show_section(1)
        win.navigate(0)
        win.sales.add_paths(files)
        win.auto_check.stop()
        start=monotonic()
        record('补货出单·准备数据',files=len(files),source_rows=sum(expected.values()))
        if not win.worker:
            win.start_load()
        wait(lambda:win.worker is None and win.loaded,'文件检查',1200)
        record('文件检查完成',seconds=monotonic()-start,stores=len(win.loaded['stores']),note=win.import_note.text())
        assert set(win.loaded['stores'])==set(expected)
        shot(win,'01-准备数据')
        if win.loaded['intake']['conflicts']:
            def choices():
                dialog=QApplication.activeModalWidget()
                if not dialog or '处理重复冲突' not in dialog.windowTitle():
                    QTimer.singleShot(75,win,choices)
                    return
                table=dialog.findChild(QTableWidget)
                for i in range(table.rowCount()):
                    table.cellWidget(i,2).setCurrentIndex(1)
                shot(dialog,'冲突按冻结样本采用首条')
                button(dialog,'应用选择并重新检查').click()
            QTimer.singleShot(120,win,choices)
            win.resolve_conflicts()
            wait(lambda:win.worker is None,'重新检查',600)
            record('冲突核对',choices=[c['choice'] for c in win.loaded['intake']['conflicts']])
        win.navigate(1)
        for code in expected:
            win.store_widgets[code]['mode'].setCurrentIndex(1)
        if spec.get('memory_wait'):
            assert len(expected)==3
            return calculation_wait(expected)
        win.concurrency.setValue(2)
        start=monotonic()
        win.start_calculation(list(expected),background=True)
        record('开始计算',active=bool(win.worker),time_ms=round(1000*(monotonic()-start),1))
        assert win.worker
        tick=monotonic()
        win.show_section(3)
        app.processEvents()
        record('切换订单跟踪',ms=round(1000*(monotonic()-tick),1),during=bool(win.worker))
        known={'ZZQA':'独立门店'}
        tick=monotonic()
        data=delivery.directory(path,known)
        dlg=Profiles(win,win,known,data,('ZZQA','河北仓'))
        dlg.show()
        app.processEvents()
        record('独立门店资料',ms=round(1000*(monotonic()-tick),1),during=bool(win.worker))
        prior=dlg.fields['buyer'].text()
        dlg.fields['buyer'].setFocus()
        dlg.fields['buyer'].setText('独立测试买家85')
        QTest.qWait(320)
        shot(dlg,'02-后台计算中编辑')
        if not win.worker:
            record('提前退出',states=[(s,win.states[s].get('state'),win.states[s].get('error')) for s in expected])
        assert win.worker and dlg.fields['buyer'].text()=='独立测试买家85'
        elapsed=click(button(dlg,'保存本仓收货资料'))
        saved=delivery.directory(path,known)['records'][('ZZQA','河北仓')]
        record('保存并另读独立门店',before=prior,after=saved['values']['buyer'],
               elapsed=elapsed,version=saved['version'],during=bool(win.worker))
        assert saved['values']['buyer']=='独立测试买家85' and win.worker
        shot(dlg,'03-已保存')
        dlg.fields['buyer'].setText('未保存编辑应保留')
        dlg.fields['buyer'].setFocus()
        wait(lambda:win.worker is None,'完整计算',1800)
        record('计算完成',elapsed=monotonic()-start,orders={s:dict(status=win.states[s]['state'],
               output=len(win.results.get(s,{}).get('rows',[])),source=expected[s],
               error=win.states[s].get('error')) for s in expected},
               unsaved=dlg.fields['buyer'].text(),focused=dlg.fields['buyer'].hasFocus(),active=dlg.isActiveWindow())
        shot(dlg,'04-计算完成保留编辑')
        assert dlg.fields['buyer'].text()=='未保存编辑应保留'
        dlg.reject()
        assert all(win.states[s]['state']=='已完成' for s in expected)
        tick=monotonic()
        win.show_section(1)
        win.navigate(3)
        win.refresh_tables()
        app.processEvents()
        shot(win,'05-计算完成')
        from preissue_ui import FinalListDialog
        tick=monotonic()
        win.open_product_decision(['F01'],group='all',caption='首店明细')
        def editor():
            return next((x for x in app.topLevelWidgets() if isinstance(x,FinalListDialog) and x.isVisible()),None)
        wait(editor,'商品决策工作台',80)
        desk=editor()
        app.processEvents()
        record('大单明细',ms=round(1000*(monotonic()-tick),1),rows=desk.model.rowCount(),
               matches=desk.proxy.rowCount(),visible=desk.display.rowCount())
        assert desk.model.rowCount()==14994 and desk.display.rowCount()
        shot(desk,'06-大单明细')
        tick=monotonic()
        desk.table.sortByColumn(1,Qt.SortOrder.DescendingOrder)
        app.processEvents()
        record('商品排序',ms=round(1000*(monotonic()-tick),1),rows=desk.proxy.rowCount())
        tick=monotonic()
        desk.search.setText('P00001')
        wait(lambda:desk.proxy.rowCount()==1,'商品搜索',30)
        record('商品筛选',ms=round(1000*(monotonic()-tick),1),rows=desk.proxy.rowCount())
        shot(desk,'07-查单品')
        desk.reject()
        import result_semantics as sem
        import csv
        with (out/'计算结果.csv').open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.writer(f)
            writer.writerow(['store','sku','warehouse','qty','amount','reason'])
            for store in expected:
                for r in win.results[store]['rows']:
                    writer.writerow([store,r['E'],r['AU'],sem.order_quantity(r),sem.order_amount(r),sem.issue_text(r)])

    def replay_export(dlg, head, early):
        import hashlib
        import xlrd
        import work_repository as wr
        import jst_auto_order_store as tasks
        with closing(wr.read_connection(path)) as db:
            current=tasks.read_warehouse_order(db,head)
        key=current['online']
        assert tasks.cancelled_file(current) and current['proof']['manual_handoff']['prior']==spec['online']['河北仓']
        dlg.select(False)
        index=next(i for i,r in enumerate(dlg.records) if r['online']==key)
        dlg.table.item(index,0).setCheckState(Qt.CheckState.Checked)
        visible=dlg.records[index]
        assert visible['stage']=='MANUAL_HANDOFF' and visible['cancel_export']
        assert not dlg.buttons['preview'].isEnabled() and not dlg.buttons['submit'].isEnabled()
        assert dlg.export.isEnabled() and dlg.manual_btn.isEnabled()
        record('人工制表保留原任务',online=key,prior=current['proof']['manual_handoff']['prior'],sha256=current['file_sha'],
               stage=visible['stage_label'],automatic_submission=False,display=dlg.authorization.text())
        shot(dlg,'手工待回绑')
        def message():
            box=app.activeModalWidget()
            if isinstance(box,QMessageBox):
                record('本地导出提示',message=box.text(),details=box.detailedText())
                box.accept()
        notify=QTimer(dlg)
        notify.setInterval(70)
        notify.timeout.connect(message)
        notify.start()
        select=QFileDialog.getSaveFileName
        try:
            for name in (['故障对照','合成单-禁止上传','合成单-禁止上传','同号重导'] if early else ['重启后重导']):
                target=out/(name+'.xls')
                if name=='故障对照':
                    target.write_bytes(b'keep existing bytes')
                QFileDialog.getSaveFileName=lambda *a,**kw:(str(target),'*.xls')
                dlg.export.trigger()
                if name=='故障对照':
                    assert target.read_bytes()==b'keep existing bytes'
                    target.unlink()
                    record('目标冲突未覆盖',online=key)
                    continue
                digest=hashlib.sha256(target.read_bytes()).hexdigest()
                assert digest==current['file_sha']
                book=xlrd.open_workbook(str(target))
                sh=book.sheet_by_index(0)
                assert sh.cell_value(1,0)==key and '00000*60' in sh.cell_value(1,20)
                record('原件读回',online=key,path=target.name,sha256=digest,items=sh.cell_value(1,20),
                       stage=visible['stage_label'],lines=current['payload']['lines'])
        finally:
            QFileDialog.getSaveFileName=select
            notify.stop()
        if early:
            return

        # Only the transport replies are simulated. Drive the actual read,
        # confirmation and re-read dialogs opened from the selected task.
        import catalog_session_ui
        from types import SimpleNamespace
        from platform_import_manual_fixture import JstManual
        from unittest.mock import patch
        portal=JstManual(out)
        attempts=[]
        original=portal.order
        def observe(action, request, args):
            attempts.append((action,request.get('online')))
            if action not in ('order.probe','order.lookup','order.payment_detail') or request.get('online')!=key:
                raise AssertionError('隔离回查不可换单或提交')
            return original(action,request,args)
        portal.order=observe
        errors=[]
        def interact():
            modal=app.activeModalWidget()
            title=modal.windowTitle() if modal else ''
            if title=='核对已有聚水潭订单':
                fields=modal.findChildren(QLineEdit)
                for w,text in zip(fields,['60001','隔离核实','人工上传后按原线上号核对']):
                    w.setText(text)
                click(button(modal,'继续'))
            elif title=='核对聚水潭实际商品':
                shot(modal,'核对新号商品')
                modal.close()
            elif isinstance(modal,QMessageBox):
                record('回查确认或提示',title=title,text=modal.text(),detail=modal.detailedText())
                if title=='确认关联聚水潭原单':
                    click(modal.button(QMessageBox.StandardButton.Yes))
                else:
                    modal.accept()
        def operate():
            panel=app.activeModalWidget()
            guard=QTimer(dlg)
            guard.setInterval(100)
            guard.timeout.connect(interact)
            guard.start()
            try:
                for problem in ('未查到新号','仓库不符','店铺不符','商品不符','真实明细一致的模拟回执'):
                    if problem!='未查到新号':
                        portal.accepted(current,'60001',changes=problem=='商品不符')
                        if problem=='仓库不符':
                            portal.orders[key]['binding']['warehouse']='山东仓'
                        if problem=='店铺不符':
                            portal.orders[key]['binding']['shop']='其他门店'
                    n=len(attempts)
                    click(panel.lookup)
                    with closing(wr.read_connection(path)) as db:
                        kept=tasks.read_warehouse_order(db,head)
                    assert kept['online']==key and not kept['internal'] and len(attempts)>n
                    allowed=problem=='真实明细一致的模拟回执'
                    assert bool(kept['proof'].get('manual_proposal'))==panel.bind.isEnabled()==allowed
                    record(problem,online=key,can_bind=panel.bind.isEnabled(),reads=attempts[n:],submit=0)
                click(panel.bind)
                with closing(wr.read_connection(path)) as db:
                    linked=tasks.read_warehouse_order(db,head)
                assert linked['online']==key and linked['internal']=='60001' and linked['proof']['manual_binding']
                assert not panel.bind.isEnabled()
                record('按新号二次核对后回绑',online=key,internal=linked['internal'],attempts=attempts,submit=0)
                shot(panel,'回绑本仓')
            except Exception:
                errors.append(traceback.format_exc())
            finally:
                guard.stop()
                if panel:
                    panel.close()
        with patch.object(catalog_session_ui,'manager',return_value=SimpleNamespace(session=portal)):
            QTimer.singleShot(150,win,operate)
            dlg.manual_btn.trigger()
        assert not errors,errors
        assert attempts

    def orders():
        import daily_batch
        import order_lifecycle
        import jst_orders
        import jst_batches
        import jst_auto_order_store as tasks
        import policy_progress
        import workflow_analysis
        import work_repository as wr
        from jst_ui import GenerationDialog
        from jst_auto_order_ui import Orders
        from jst_manual_outcome import CANCEL,ABSENT
        tick=monotonic()
        win.show_section(3)
        click(win.fulfillment.nav['jst'])
        page=win.fulfillment.current
        wait(lambda:page.data is not None and not page.reading,'分配页')
        def rowset():
            return [(r['head']['warehouse'],r['state'],r['reason']) for r in page.records]
        record('打开库存分配',ms=round((monotonic()-tick)*1000,1),rows=rowset())
        if len(page.records)!=2:
            win.fulfillment.open_handoff('jst',list(spec['heads'].values()))
            wait(lambda:len(page.records)==2 and not page.reading,'样本仓单')
        shot(win,'01-仓单列表')
        center=win.production_tasks
        h=spec['heads']['河北仓']
        other=spec['heads']['山东仓']
        if case in ('manual','manual_reopen'):
            assert page.auto_tasks_btn.isEnabled()
            page.auto_tasks_btn.click()
            wait(lambda:any(isinstance(w,Orders) for w in center.views.values()),'聚水潭自动下单')
            dlg=next(w for w in center.views.values() if isinstance(w,Orders))
            shot(dlg,'02-原任务')
            if case=='manual_reopen':
                replay_export(dlg,h,False)
                dlg.reject()
                return
            for wh,mode in [('河北仓',CANCEL),('山东仓',ABSENT)]:
                old=spec['online'][wh]
                dlg.select(False)
                index=next(i for i,r in enumerate(dlg.records) if r['online']==old)
                dlg.table.item(index,0).setCheckState(Qt.CheckState.Checked)
                assert dlg.fact_btn.isEnabled() and len(dlg.selected())==1
                errors=[]
                def fill():
                    modal=app.activeModalWidget()
                    try:
                        assert modal and '核实聚水潭原单' in modal.windowTitle()
                        combo=modal.findChildren(QComboBox)[0]
                        assert not combo.model().item(3 if mode==CANCEL else 2).isEnabled()
                        combo.setCurrentText(mode)
                        fields=modal.findChildren(QLineEdit)
                        if mode==CANCEL:
                            fields[0].setText('481574')
                        fields[-2].setText('隔离演示核实')
                        modal.findChild(QCheckBox).setChecked(True)
                        assert not button(modal,'确认取消并导出' if mode==CANCEL else '确认未成单并恢复资格').isEnabled()
                        fields[-1].setText('合成平台记录-1212')
                        shot(modal,'填写-'+mode)
                        click(button(modal,'确认取消并导出' if mode==CANCEL else '确认未成单并恢复资格'))
                    except Exception:
                        errors.append(traceback.format_exc())
                        if modal:
                            modal.reject()
                def dismiss():
                    modal=app.activeModalWidget()
                    if isinstance(modal,QMessageBox):
                        record('原单处置回执',message=modal.text())
                        modal.accept()
                poll=QTimer(win)
                poll.setInterval(120)
                poll.timeout.connect(dismiss)
                poll.start()
                dest=out/'合成单-禁止上传.xls'
                save_dialog=QFileDialog.getSaveFileName
                try:
                    def dismiss_save(*a,**kw):
                        record('取消首次保存',suggestion=a[2])
                        return '',''
                    QFileDialog.getSaveFileName=dismiss_save
                    QTimer.singleShot(160,win,fill)
                    dlg.fact_btn.trigger()
                finally:
                    QFileDialog.getSaveFileName=save_dialog
                    poll.stop()
                assert not errors,errors
                app.processEvents()
                with closing(wr.read_connection(path)) as db:
                    oldrow=tasks.read(db,old)
                    current=tasks.read_warehouse_order(db,spec['heads'][wh])
                    record(mode,warehouse=wh,old=old,archived=oldrow['historical'],
                           fact=(oldrow['proof'] or {}).get('operator_fact',{}).get('decision'),
                           current=current['online'] if current else None,
                           state=current['stage'] if current else None)
                    assert oldrow['historical'] and oldrow['proof']['operator_fact']['decision']==mode
                    if mode==CANCEL:
                        assert current and tasks.manual_pending(current) and current['online']!=old
                        assert not dest.exists() and any(r['step']=='取消首次保存' for r in report['log'])
                    else:
                        assert not current
                shot(dlg,'完成-'+mode)
                if mode==CANCEL:
                    replay_export(dlg,h,True)
            dlg.reject()
            return

        if case!='reopen':
            page.select_visible()
            assert len(page.chosen)==2,page.chosen
            t=monotonic()
            page.warehouse.setCurrentText('河北仓')
            app.processEvents()
            ms=round(1000*(monotonic()-t),1)
            record('双仓勾选后筛河北',ms=ms,chosen=len(page.chosen),effective=list(page.effective_keys()),
                   button=page.prepare_btn.text(),payment=page.payment_selected_btn.text(),
                   auto=page.auto_prepare_btn.text(),one_click=page.one_click_btn.text(),
                   export=page.selected_btn.text())
            assert page.effective_keys()=={(h['oid'],'河北仓')} and len(page.chosen)==2
            shot(win,'02-筛选外保留不办理')
            before={}
            with closing(wr.read_connection(path)) as db:
                for wh,head in spec['heads'].items():
                    before[wh]=jst_orders.active(db,head)
            elapsed=click(page.prepare_btn)
            wait(lambda:any(isinstance(v,GenerationDialog) and not v.previewing for v in center.views.values())
                 and report['simulated_reads'],'模拟断线')
            dlg=next(v for v in center.views.values() if isinstance(v,GenerationDialog))
            record('刷新故障',ms=elapsed,raw=dlg.status.text(),expected=['河北仓'])
            assert report['simulated_reads']==['河北仓'] and not dlg.plan and not dlg.generate_btn.isEnabled()
            shot(dlg,'03-未取到资料不置零')
            click(dlg.cached_btn)
            wait(lambda:dlg.plan and dlg.generate_btn.isEnabled(),'本机预览')
            plan,=dlg.plan['payload']['plans']
            record('已核明本机库存',scope=plan['head']['number'],summary=plan['summary'],
                   rows=[{k:r.get(k) for k in ('sku','stock','before','demand','quantity','issue','missing')} for r in plan['rows']])
            assert plan['head']['number']==h['number']
            shot(dlg,'04-分配预览')
            click(dlg.generate_btn)
            wait(lambda:dlg.receipt and dlg.worker is None,'保存分配')
            record('库存确认',message=dlg.status.text(),generated=dlg.receipt['generated'],zero=dlg.receipt['zero'],
                   errors=dlg.receipt['errors'])
            shot(dlg,'05-确认回执')
            assert not dlg.receipt['errors']
            dlg.close()
            wait(lambda:not page.reading,'返回分配列表')
            page.warehouse.setCurrentIndex(0)
            page.refresh()
            wait(lambda:not page.reading,'按两仓重新读取')
            assert len(page.records)==2
        else:
            before={'山东仓':None}
        data=daily_batch.read(path,out/'decision.sqlite3',{'all_matched':True,'platform_tracking':True})
        view=order_lifecycle.snapshot(path,h,fulfillment=True)
        row=next(r for r in data['records'] if r['warehouse']=='河北仓')
        with closing(wr.read_connection(path)) as db:
            gid=jst_orders.active(db,h)
            assert jst_orders.active(db,other)==before['山东仓']
            allocation,stale=workflow_analysis.allocation_fact(db,h,view)
            actual=allocation['rows']['00000']['quantity'] if allocation else None
            stage=policy_progress.stages(db,dict(h),{})
            record('两仓重读',states=rowset(),status=row['status'],next=row['next'],note=row['note'],
                   detail=view['status'],allocated=actual,policy=str(stage),before=before,after=gid,
                   other=jst_orders.active(db,other),task=bool(tasks.read_warehouse_order(db,h)))
            assert str(actual)==('75' if case=='hold' else '0')
            if case=='hold':
                assert gid and gid!=before['河北仓']
                old=jst_orders.get(path,before['河北仓'])
                assert not jst_batches.reservations(db,old['batch_id'],'河北仓')
                assert jst_batches.reservations(db,jst_orders.get(path,gid)['batch_id'],'河北仓')=={'00000':75}
            else:
                assert not gid and not row['next'] and row['status']=='已结束'
                assert not tasks.read_warehouse_order(db,h) and '实配' in str(stage)
        shot(win,'06-库存结果')
        win.fulfillment.open_home(None)
        wait(lambda:win.fulfillment.current is not page,'订单跟踪')
        QTest.qWait(750)
        shot(win,'07-订单跟踪')
        win.show_section(0)
        win.home_tasks.refresh()
        wait(lambda:not win.home_tasks.busy,'首页回读')
        QTest.qWait(300)
        shot(win,'08-首页待办')
        if case in ('zero','hold'):
            import supply_statistics
            from order_analytics_exports import export
            from openpyxl import load_workbook
            win.show_section(3)
            w=win.analytics
            win.tracking_tabs.setCurrentWidget(w)
            w.start.setText(h['day'])
            w.end.setText(h['day'])
            w.lifecycle_range.setCurrentIndex(w.lifecycle_range.findData(''))
            click(w.query_btn)
            wait(lambda:w.worker is None and w.report is not None,'经营分析')
            w.tabs.setCurrentWidget(w.workflow)
            wait(lambda:w.worker is None and w.workflow.report is not None,'全流程')
            w.workflow.mode.setCurrentIndex(w.workflow.mode.findData('quantity'))
            QTest.qWait(250)
            shot(win,'09-仓库分配与履约')
            stats=supply_statistics.summary(w.workflow.rows())
            record('经营分析',values=stats,display=w.workflow.supply.text())
            # Frozen inputs: HB-only changes retain SD 100 / 60. If both
            # demands changed, SD 80 has no comparable allocation yet.
            scope = spec.get('hold_scope', 'both') if case == 'hold' else 'zero'
            expected = {'zero': (200, 100, 0, 100, 100),
                        'both': (160, 80, 75, 5, 80),
                        'hb_only': (180, 180, 135, 45, 0)}
            keys = ('demand', 'known', 'allocated', 'gap', 'pending')
            actual = tuple(stats['quantity'][k] for k in keys)
            assert actual == expected[scope], (scope, keys, actual, expected[scope])
            target=out/'仓库分配核验.xlsx'
            result=export(path,w.report,target,'analysis')
            with closing(load_workbook(target,read_only=True,data_only=True)) as book:
                values=list(book['仓库分配与履约'].values)
                index={r[0]:r[1] for r in values if len(r)>1}
                record('同快照导出服务读回',sheets=result['sheets'],qty=index)
                assert index['供应缺口']==stats['quantity']['gap'] and '大仓订单满足率' in index
            if case=='zero':
                # Arithmetic counterexamples kept separate from the real GUI query above.
                from decimal import Decimal
                from workflow_exports import append_supply
                from openpyxl import Workbook
                for name, amounts in [('箱规反例',[(10,12,2),(10,8,2)]),
                                      ('待核覆盖',[(100,0,2),(200,160,2),(100,None,None)])]:
                    rows=[dict(order='synthetic',sku=str(i),scope='纳入',
                               valid=dict(operations=True, allocation=a is not None),
                               quantities=dict(operations=Decimal(q),allocation=None if a is None else Decimal(a)),
                               price=price,unit='件') for i,(q,a,price) in enumerate(amounts)]
                    target=out/(name+'.xlsx')
                    book=Workbook(write_only=True)
                    append_supply(book,rows,None)
                    book.save(target)
                    stats=supply_statistics.summary(rows)
                    with closing(load_workbook(target,read_only=True,data_only=True)) as readback:
                        data={r[0]:r[1:4] for r in readback.active.values if len(r)>3}
                        record('EXE内统计反例 '+name,caption=supply_statistics.caption(stats,'quantity'),
                               inputs=amounts,exported=data)
                        if name=='箱规反例':
                            assert [data[k][0] for k in ('仓库分配数量比率','仓库需求满足率（可比）','供应缺口','超需求分配')]==[1,.9,2,2]
                        else:
                            assert data['已核需求覆盖率'][0]==.75 and data['待核需求'][0]==100
                            assert data['待核需求'][2]=='待核' and abs(data['仓库需求满足率（可比）'][0]-160/300)<1e-10



    def run():
        try:
            record('应用启动',title=win.windowTitle(),settings=path.name)
            win.resize(1410,910)
            if case=='load':
                load()
            else:
                orders()
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            shot(QApplication.activeModalWidget() or QApplication.activeWindow() or win,'失败现场')
        finally:
            save()
            win.job_dirty=False
            win._discard_close=True
            app.exit(0 if report['passed'] else 1)
    QTimer.singleShot(550,win,run)
