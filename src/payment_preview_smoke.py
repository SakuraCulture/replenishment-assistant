"""Exercise the payment work page and local AX preview using an isolated fixture."""

import json
import os
import sys
import time
import traceback
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QMessageBox, QPushButton


def start_smoke(app, win, args):
    from aoxiang_client import ProcessClient
    from aoxiang_preview_ui import PreviewScope
    from aoxiang_workflow_ui import QueueDialog
    from lifecycle_batch_ui import BatchImport
    from lifecycle_home_ui import StageDialog
    from daily_batch import PURCHASE_FILTER
    from version_info import diagnostic

    out, mode = Path(args[0]).resolve(), args[1]
    marker = json.loads((out/'synthetic.json').read_text('utf-8'))
    assert marker['synthetic'] is True and marker['live_platform'] is False
    assert Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve() == out/'settings'
    assert win.work_repository.path.resolve() == out/'settings/workbench.sqlite3'
    fixture = json.loads((out/'fixture.json').read_text('utf-8'))
    correction = fixture.get('cancelled_payment') if mode == 'cancel-recheck' else None
    if mode == 'cancel-recheck':
        assert correction
    win.auto_check.stop()
    win.jst_generator.stopped = True
    win.jst_generator.timer.stop()
    manager = win.aoxiang_workflows
    manager.timer.stop()
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    for task in (win.browser_status,win.scheduled,win.jst_fulfillment_runner):
        task.timer.stop()
    calls, checks, previews, images = [], [], [], []
    state = {'phase': '', 'error': None, 'confirmation': False}
    window = None

    class OfflineClient(ProcessClient):
        def request(self, action, **kw):
            calls.append(action)
            if action == 'setup.check_login':
                return {'id': 'isolated-login', 'state': 'VERIFIED'}
            if action == 'template.start':
                return {'id': 'isolated-template', 'state': 'RUNNING'}
            if action == 'template.status':
                return {'id': 'isolated-template', 'state': 'READY', 'receipt': fixture['template']}
            assert action in {'configuration','ping','shutdown','session.health','session.release',
                              'purchase.list','purchase.status','purchase.reserve'}, action
            return super().request(action, **kw)

    manager.client_factory = OfflineClient

    def shot(widget, name):
        filename = mode+'-'+name+'.png'
        assert widget.grab().save(str(out/filename)), filename
        images.append(filename)

    def wait(predicate, timeout=55):
        deadline = time.monotonic() + timeout
        while not predicate() and state['error'] is None and time.monotonic() < deadline:
            QTest.qWait(20)
        assert state['error'] is None, state['error']
        if not predicate():
            active = [(type(v).__name__, getattr(v,'busy',False), getattr(v,'note',None).text()[:190]
                       if hasattr(getattr(v,'note',None),'text') else '') for v in win.production_tasks.views.values()]
            raise AssertionError(('超时', state['phase'],active,manager.message,
                                  [(j['kind'],j['state']) for j in manager.store.list()]))

    def check_job(job, numbers):
        assert [item['key'] for item in job['items']] == numbers, job
        for item in job['items']:
            assert item['state'] == 'PREPARED'
            package = json.loads(Path(item['package']['package_file']).read_text('utf-8'))
            amount = correction['amount'] if correction else '15.00' if item['key'] == fixture['paid'] else '8.00'
            qty = correction['quantity'] if correction else '6' if item['key'] == fixture['paid'] else '4'
            assert package['supplierCode'] == '2078246'
            sku, = package['rows']
            assert sku['sku'] == '0001' and Decimal(sku['quantity']) == Decimal(qty)
            assert Decimal(sku['amount']) == Decimal(amount)
            version = correction['version'] if correction else 1
            assert package['basis']['paymentVersion'] == item['expected_payment']['version'] == version
            assert package['basis']['paymentDigest'] == item['expected_payment']['digest']
            if correction:
                assert package['basis']['paymentDigest'] == correction['digest']
                assert item['expected_payment']['cancellation_review']['review'] == state['review']['id']
            previews.append({'仓单':item['key'], 'SKU':sku['sku'], '数量':qty,'金额':amount,'付款版本':version})

    def click_original(dialog, button):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        dialog.reject()

    def confirm_then_cancel(dialog):
        try:
            if not dialog.checked_uploads():
                QTest.mouseClick(dialog.select_all_btn, Qt.MouseButton.LeftButton)
            assert dialog.upload_btn.isEnabled() and not dialog.upload_btn.autoDefault()
            assert dialog.upload_btn.text()=='确认创建待提交采购单'
            assert 'purchase.upload' not in calls
            shot(dialog, '仅预览不授权-'+state['phase'])
            QTest.mouseClick(dialog.clear_checks_btn, Qt.MouseButton.LeftButton)
            assert not dialog.upload_btn.isEnabled()
            state['closed_preview']=state['phase']
        except Exception:
            state['error'] = traceback.format_exc()
        finally:
            dialog.reject()

    def review_correction(dialog):
        try:
            choice, = dialog.findChildren(QComboBox)
            reviewer, basis = dialog.findChildren(QLineEdit)
            choice.setCurrentIndex(choice.findData('correct'))
            reviewer.setText('隔离验收核对人')
            basis.setText('隔离样本 · 核对已留存的实际付款')
            save = next(b for b in dialog.findChildren(QPushButton) if b.text() == '保存本轮人工核对')
            shot(dialog, state['phase']+'-核对已保存付款')
            QTest.mouseClick(save, Qt.MouseButton.LeftButton)
            if state['phase'] == 'cancel-incomplete':
                assert '0002' in state.get('warning', '') and '实付数量' in state['warning'], state
            else:
                assert not dialog.isVisible(), '有效付款未保存本轮人工核对'
        except Exception:
            state['error'] = traceback.format_exc()
        finally:
            if dialog.isVisible():
                dialog.reject()

    def handle_modal():
        modal = QApplication.activeModalWidget()
        if not modal:
            # Background imports and previews now use production-managed non-modal windows.
            views = [v for v in win.production_tasks.views.values() if v.isVisible()]
            modal = next((v for v in reversed(views) if isinstance(v,(BatchImport,PreviewScope,QueueDialog))), None)
        if state['error']:
            if modal and not getattr(modal, 'busy', False):
                modal.reject()
            return
        try:
            if (correction and modal and modal.windowTitle() == '原单取消付款重核'
                    and not getattr(modal, '_qa_clicked', False)):
                modal._qa_clicked = True
                QTimer.singleShot(0, lambda d=modal: review_correction(d))
            elif isinstance(modal, BatchImport) and not modal.busy and not getattr(modal,'_qa_saved',False):
                assert not correction, '重核已保存付款时打开了导入页'
                if not modal.paths:
                    modal.add_paths([str(out/'payment.xlsx')])
                elif modal.pages.currentIndex() == 0:
                    assert modal.read_ready and not modal.issues, modal.issues
                    QTest.mouseClick(modal.preview_btn, Qt.MouseButton.LeftButton)
                else:
                    modal.review.complete.setChecked(True)
                    modal.review.extra_ack.setChecked(True)
                    assert modal.review.save.isEnabled()
                    modal._qa_saved=True
                    QTest.mouseClick(modal.review.save, Qt.MouseButton.LeftButton)
            elif isinstance(modal, PreviewScope) and not modal.busy and modal.created_job and not getattr(modal, '_qa_opened', False):
                modal._qa_opened=True
                assert modal.continue_btn.isVisible()
                QTest.mouseClick(modal.continue_btn, Qt.MouseButton.LeftButton)
                modal.reject()
            elif isinstance(modal, PreviewScope) and not modal.busy and modal.table.rowCount() and not getattr(modal, '_qa_clicked', False):
                modal._qa_clicked = True
                if state['phase'] == 'import':
                    assert modal.saved and len(modal.ready_heads) == 1
                    assert modal.ready_heads[0]['number'] == fixture['paid']
                    assert modal.table.rowCount() == 2
                    assert '数量待核' in modal.table.item(1,4).text(), modal.table.item(1,4).text()
                    assert modal.prepare_btn.text() == '继续生成翱象采购预览（1 单）'
                    shot(modal, '付款保存一键继续')
                elif state['phase'] == 'bulk':
                    assert [h['number'] for h in modal.ready_heads] == fixture['bulk_selected']
                    shot(modal, '跨页所选范围')
                elif state['phase'] == 'cancel-preview':
                    assert [h['number'] for h in modal.ready_heads] == [fixture['paid']]
                    shot(modal, '更正付款可生成采购预览')
                else:
                    assert not modal.ready_heads and modal.table.rowCount() == 1
                    button = modal.table.cellWidget(0,5)
                    assert button and button.text() == '打开原批次'
                    shot(modal, '继续原批次')
                    QTimer.singleShot(0, lambda d=modal,b=button: click_original(d,b))
                    return
                QTest.mouseClick(modal.prepare_btn, Qt.MouseButton.LeftButton)
            elif isinstance(modal, QueueDialog):
                current = manager.store.get(modal.id)
                if current['state'] in ('COMPLETED_WITH_ERRORS','PAUSED'):
                    raise AssertionError(current)
                if current['state'] != 'READY' or manager.worker or getattr(modal, '_qa_clicked', False):
                    return
                modal._qa_clicked = True
                modal.refresh()
                if state['phase'] == 'cancel-preview':
                    check_job(current, [fixture['paid']])
                    shot(modal, '同仓单V002采购预览')
                elif state['phase'] in ('original', 'reopen'):
                    assert modal.id == (out/'original-batch.txt').read_text('utf-8')
                    assert len(current['items']) == 1 and current['items'][0]['key'] == fixture['paid']
                else:
                    check_job(current, [fixture['paid']] if state['phase'] == 'import' else fixture['bulk_selected'])
                    if state['phase'] == 'import':
                        (out/'original-batch.txt').write_text(modal.id,'utf-8')
                    shot(modal, '预览-'+state['phase'])
                    QTimer.singleShot(0, lambda d=modal: confirm_then_cancel(d))
                    return
                state['closed_preview']=state['phase']
                modal.reject()
            elif isinstance(modal, QMessageBox):
                if state['phase'] == 'cancel-incomplete' and modal.windowTitle() == '聚水潭自动下单':
                    state['warning'] = modal.text()
                    shot(modal, '缺实付数量')
                    modal.accept()
                    return
                raise AssertionError(('未预期的确认框',modal.windowTitle(),modal.text()))
        except Exception:
            state['error'] = traceback.format_exc()
            if modal:
                modal.reject()

    timer = QTimer(win)
    timer.timeout.connect(handle_modal)
    timer.start(30)

    def cancelled_payment(panel):
        from contextlib import closing
        import jst_auto_order_store
        import jst_cancellation
        import work_repository as wr

        choices = ((correction['incomplete'], 'cancel-incomplete'), (fixture['paid'], 'cancel-complete'))
        for number, phase in choices:
            panel.select_page(False)
            panel.search.setText(number)
            panel.query()
            wait(lambda: panel.table.isEnabled() and len(panel.records) == 1 and panel.records[0]['number'] == number)
            panel.table.item(0,0).setCheckState(Qt.CheckState.Checked)
            state['phase'] = phase
            review = next(b for b in panel.findChildren(QPushButton) if b.text() == '原单取消付款重核')
            QTest.mouseClick(review, Qt.MouseButton.LeftButton)
            assert state['error'] is None, state['error']
            with closing(wr.read_connection(win.work_repository.path)) as db:
                context = jst_cancellation.review_context(db, panel.records[0])
                if phase == 'cancel-complete':
                    successor = jst_auto_order_store.read_warehouse_order(db, panel.records[0])
                    assert (successor['online'], successor['stage'], successor['sequence']) == (
                        correction['successor'], correction['successor_stage'], correction['successor_sequence'])
            if phase == 'cancel-incomplete':
                assert context['review'] is None
                checks.append(state['warning'])
            else:
                saved = context['review']
                assert saved and saved['decision'] == 'correct'
                assert (saved['payment_version'], saved['payment_digest']) == (correction['version'], correction['digest'])
                assert (context['payment']['version'], context['payment']['digest']) == (correction['version'], correction['digest'])
                assert saved['execution_online'] == context['case']['successor'] == correction['successor']
                state['review'] = saved
                checks.append('后继聚水潭结果未核实，原仓单沿已保存付款 V002 完成人工核对')
        wait(lambda:panel.table.isEnabled() and len(panel.records)==1 and panel.records[0]['number']==fixture['paid'])
        assert panel.records[0]['status']=='待建采购', panel.records[0]['status']
        shot(window,'更正已核准待建采购')
        if not panel.action_heads():
            # A saved correction invalidates the old checked version. Select the refreshed row.
            panel.select_page(False)
            panel.table.item(0,0).setCheckState(Qt.CheckState.Checked)
        assert [h['number'] for h in panel.action_heads()]==[fixture['paid']]
        state['phase'] = 'cancel-preview'
        preview = next(b for b in panel.findChildren(QPushButton) if b.text() == '勾选单批量生成翱象采购预览')
        QTest.mouseClick(preview, Qt.MouseButton.LeftButton)
        assert state['error'] is None, state['error']
        wait(lambda:state.get('closed_preview')=='cancel-preview')
        assert len(previews) == 1 and 'purchase.reserve' in calls
        assert not any(job['kind'] == 'upload' for job in manager.store.list())
        checks.append('同一仓单按已保存的付款版本和实付明细生成翱象采购预览')

    def exercise():
        nonlocal window
        error = None
        try:
            win.show_section(3)
            window = StageDialog(win.followup, 'payment')
            window.show()
            panel = window.panel
            wait(lambda: getattr(panel, 'applied_request', None) is not None)
            if correction:
                cancelled_payment(panel)
                return
            if mode != 'reopen':
                state['phase'] = 'import'
                button, = panel.primary_actions
                assert button.text() == '导入门店付款单'
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                wait(lambda: (out/'original-batch.txt').exists() and state.get('closed_preview')=='import')
                checks.append('河北仓只确认实际付款，直接生成采购预览；同店山东原付款数量为空，保留待核')
                state['phase'] = 'bulk'
                panel.status.setCurrentText(PURCHASE_FILTER)
                wait(lambda: panel.purchase_count == 190)
                QTest.mouseClick(panel.purchase_selection_btn, Qt.MouseButton.LeftButton)
                assert len(panel.checked) == 190 and panel.table.rowCount() == 50
                shot(window, '跨四页勾选190单')
                panel.turn(3)
                wait(lambda: panel.page == 3 and panel.purchase_count == 190)
                assert panel.table.rowCount() == 40
                panel.table.item(0,0).setCheckState(Qt.CheckState.Unchecked)
                assert len(panel.checked) == 189
                panel.select_page(False)
                panel.table.item(39,0).setCheckState(Qt.CheckState.Checked)
                panel.turn(-3)
                wait(lambda: panel.page == 0 and panel.purchase_count == 190)
                panel.table.item(0,0).setCheckState(Qt.CheckState.Checked)
                assert len(panel.checked) == 2
                QTest.mouseClick(next(b for b in panel.findChildren(QPushButton)
                    if b.text() == '勾选单批量生成翱象采购预览'), Qt.MouseButton.LeftButton)
                assert state['error'] is None, state['error']
                wait(lambda:state.get('closed_preview')=='bulk')
                assert len(previews) == 3
                checks.append('同一筛选跨四页勾选190单，可取消个别仓单，按最终跨页勾选生成且顺序一致')
                checks.append('三个实际采购文件逐单核对SKU、数量、金额、供应商、付款版本和摘要。取消勾选并收起，没有授权上传')
            state['phase'] = 'reopen' if mode == 'reopen' else 'original'
            panel.select_page(False)
            panel.search.setText(fixture['paid'])
            panel.status.setCurrentText('本环节全部')
            panel.query()
            wait(lambda: len(panel.records)==1 and panel.records[0]['number']==fixture['paid'])
            panel.table.item(0,0).setCheckState(Qt.CheckState.Checked)
            before = manager.store.list()
            panel.aoxiang_prepare()
            wait(lambda:state.get('closed_preview')==state['phase'])
            assert state['error'] is None, state['error']
            assert manager.store.list() == before
            assert not any(j['kind']=='upload' for j in before)
            checks.append('从付款核对按原仓单打开已有采购批次，队列无重复预览和上传任务')
            assert ('purchase.reserve' in calls) == (mode != 'reopen')
        except Exception:
            error = traceback.format_exc()
        finally:
            timer.stop()
            if window:
                window.reject()
                window.deleteLater()
            output = {'passed':error is None,'error':error,'checks':checks,'screenshots':images,
                      'preview_rows':previews,'component_actions':calls,'live_platform':False,
                      'frozen_exe':bool(getattr(sys,'frozen',False)),'version':diagnostic()}
            if correction:
                output['cancellation_review'] = state.get('review')
            (out/(mode+'-report.json')).write_text(json.dumps(output,ensure_ascii=False,indent=2),'utf-8')
            win._discard_close = True
            win.close()
            QTimer.singleShot(150, lambda: app.exit(1 if error else 0))

    QTimer.singleShot(250, exercise)
