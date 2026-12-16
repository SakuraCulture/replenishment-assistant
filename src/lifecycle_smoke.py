"""Opt-in desktop acceptance of legacy warehouse documents on the current UI."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QTimer, QEventLoop, QMimeData, QUrl, QPointF, Qt
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QInputDialog, QDialog
import export_locations
import order_lifecycle as service
from version_info import diagnostic


def start_smoke(app,win,args):
    out=Path(args[0]).resolve()
    phase=args[1]
    marker=json.loads((out/'synthetic.json').read_text('utf8'))
    path=win.work_repository.path
    if (marker.get('synthetic') is not True or marker.get('live_platform') is not False
            or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=out/'settings'
            or path.resolve()!=out/'settings/workbench.sqlite3'):
        raise ValueError('Only a new isolated fixture may exercise document import')
    checks=[];shots=[];gaps=[];last=[time.perf_counter()];errors=[];prompts=[]
    def wait(fn,seconds=25):
        loop=QEventLoop();timer=QTimer();start=time.monotonic()
        timer.timeout.connect(lambda:loop.quit() if fn() or time.monotonic()-start>seconds else None)
        timer.start(20);loop.exec();timer.stop()
        if not fn():raise AssertionError('UI wait timed out')
    def shot(w,name):
        assert w.grab().save(str(out/name))
        shots.append(name)
    def automate():
        now=time.perf_counter();gaps.append(now-last[0]);last[0]=now
        d=QApplication.activeModalWidget()
        if not d:return
        if isinstance(d,QMessageBox):
            prompts.append([d.windowTitle(),d.text(),d.informativeText()])
            if d.windowTitle()=='核对导出范围':
                d.button(QMessageBox.StandardButton.Yes).click()
            elif d.windowTitle() in ('完整单据已保存','导出结果','模板已保存'):
                d.accept()
            else:
                errors.append(prompts[-1]);d.reject()
        elif isinstance(d,QDialog) and d.windowTitle()=='导出结果':
            d.accept()
    timer=QTimer(win);timer.setInterval(25);timer.timeout.connect(automate);timer.start()
    def finish(error=None):
        timer.stop()
        report=dict(passed=not error and not errors,error=error,checks=checks,screenshots=shots,version=diagnostic(),
                    prompts=prompts,unexpected=errors,phase=phase,ui_ticks=len(gaps),max_ui_gap_seconds=max(gaps,default=0))
        (out/('ui-'+phase+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        win.job_dirty=False;win._discard_close=True;win.close();app.exit(0 if report['passed'] else 1)
    def exercise():
        try:
            from lifecycle_ui import LifecycleDialog,Document,export_selected,template
            from lifecycle_batch_ui import BatchImport
            win.show_section(3)
            desk=win.fulfillment
            QTest.mouseClick(desk.nav[None],Qt.MouseButton.LeftButton)
            wait(lambda:desk.stage is None and desk.current is not None)
            page=desk.current
            page.status.setCurrentText('全部记录')
            page.layout_bridge.groups.setCurrentRow(0)
            def refresh():
                page.query()
                wait(lambda:not page.reader.active and not page.reader.pending and page.table.isEnabled())
                assert len(page.records)==2, [r['status'] for r in page.records]
                return [r['status'] for r in page.records]
            def facts():
                with closing(sqlite3.connect(path)) as db:
                    return {n:db.execute('SELECT * FROM '+n).fetchall() for n in ('normal_orders','normal_revisions','normal_work_revisions','source_files')}
            def documents():
                return [service.snapshot(path,h) for h in page.records]
            def check_versions():
                for v in documents():
                    assert [v['documents'][s]['version'] for s in service.STAGES]==[2,1,1]
                    quantities=[v['documents'][s]['payload']['rows'][0]['base_quantity'] for s in service.STAGES]
                    assert list(map(float,quantities))==[2,5,5],quantities
            def enter(stage,suffix='',cancel=False,invalid=False,stale=False):
                d=BatchImport(win,win,stage,list(page.records));d.show()
                try:
                    file=out/(stage+suffix+'.xlsx')
                    mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(str(file))])
                    event=QDropEvent(QPointF(20,20),Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
                    d.dropEvent(event)
                    assert d.paths==[str(file)] and event.isAccepted()
                    shot(d,'mapping-'+stage+suffix+'.png')
                    if invalid and (not d.read_ready or d.issues):
                        assert d.issues and not d.receipt
                        return
                    assert d.read_ready and len(d.documents)==2,(d.note.text(),d.issues)
                    QTest.mouseClick(d.preview_btn,Qt.MouseButton.LeftButton)
                    if stale:
                        assert not d.review and errors and '已更新' in errors[-1][-1],errors
                        errors.pop()
                        return
                    if invalid and not d.review:
                        assert errors and errors[-1][0]=='尚未进入核对页',prompts
                        errors.pop()
                        return
                    assert d.review and len(d.plan['plans'])==2,(d.note.text(),errors)
                    assert not d.review.save.isEnabled()
                    assert {p['head']['warehouse'] for p in d.plan['plans']}=={'山东仓','河北仓'}
                    shot(d,'preview-'+stage+suffix+('-取消' if cancel else '')+'.png')
                    if invalid:
                        assert all(p['payload']['pending'] for p in d.plan['plans'])
                        assert all(any(r.get('quantity_origin')=='blank' for r in p['payload']['rows'])
                                   for p in d.plan['plans'])
                        assert not d.review.save.isEnabled()
                        return
                    if cancel:return
                    d.review.complete.setChecked(True)
                    if d.review.extra_ack.isVisible():d.review.extra_ack.setChecked(True)
                    assert d.review.save.isEnabled()
                    QTest.mouseClick(d.review.save,Qt.MouseButton.LeftButton)
                    assert d.receipt and len(d.receipt)==2,(errors,d.note.text())
                    return d.receipt
                finally:
                    d.reject()
                    d.deleteLater()
            refresh();shot(win,'home-'+phase+'.png')
            checks.append('当前订单跟踪总览显示旧签发的两张独立仓单')
            if phase=='reopen':
                check_versions()
                checks.append('新进程读取两仓历史回传 V2、付款 V1、实收 V1，分别为 2、5、5')
                finish()
                return
            before=facts()
            enter('return',cancel=True)
            assert not any(service.history(path,h,'return') for h in page.records)
            checks.append('拖入双仓回传，逐仓识别核对，默认未确认，取消预览不落库')
            enter('payment')
            state=refresh()
            assert all(v['documents']['payment'] and not v['documents'].get('return') for v in documents())
            enter('return')
            checks.append('先付款后回传，已确认凭据保留，跟踪状态变化 '+str([state,refresh()]))
            enter('receipt','-invalid',invalid=True)
            assert not any(service.history(path,h,'receipt') for h in page.records)
            enter('receipt')
            checks.append('旧版模板空白实收在预览保留空白来源，未确认不入库，改用有效双仓收货资料后保存 '+str(refresh()))
            enter('return','-v2')
            enter('return','-v2',stale=True)
            checks.append('沿旧窗口的原选择再次准备会被拦截，提示刷新并重新核对本仓单')
            refresh()
            assert not any(i['changed'] for i in enter('return','-v2'))
            refresh()
            for h in page.records:
                assert [v['version'] for v in service.history(path,h,'return')]==[2,1]
            check_versions()
            assert facts()==before
            checks.append('更正替换不累加，相同内容复存不加版本，原签发和原始资料未改变')
            h=page.records[0]
            d=LifecycleDialog(win,win,h);d.show();shot(d,'lifecycle-comparison.png')
            with patch.object(QInputDialog,'getItem',return_value=('每仓一表多订单',True)),patch.object(
                    export_locations,'directory',return_value=str(out)):
                for kind in ('comparison','payment','receipt'):
                    result=export_selected(d,win,page.records,kind)
                    assert len(result['files'])==2 and not result['error'],result
            checks.append('对比、付款、实收分别按仓导出，每类 2 份')
            doc=Document(d,win,h,'return');doc.show();shot(doc,'document-versions.png')
            doc.versions.setCurrentIndex(1);source=doc.files.currentData();dest=out/'original-return-v1.xlsx'
            with patch.object(export_locations,'save_file',return_value=(str(dest),'Excel')):
                doc.download()
            assert hashlib.sha256(dest.read_bytes()).hexdigest()==source['sha']
            doc.reject();doc.deleteLater();d.reject();d.deleteLater()
            checks.append('原回传 V1 下载文件与入库摘要相符')
            for stage in service.STAGES:
                dest=out/('template-'+stage+'.xlsx')
                with patch.object(export_locations,'save_file',return_value=(str(dest),'Excel')):
                    template(win,stage)
                assert dest.is_file()
            checks.append('三套原始单据模板可下载')
            refresh();shot(win,'home-complete.png')
            assert facts()==before
            finish()
        except Exception:finish(traceback.format_exc())
    QTimer.singleShot(400,win,exercise)
