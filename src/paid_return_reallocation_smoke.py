"""Exercise the paid-return correction through the real Windows workbench."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic
import traceback
from unittest.mock import patch

from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialogButtonBox,
                               QFileDialog, QInputDialog, QMessageBox, QToolButton)


def start_smoke(app, win, args):
    out = Path(args[0]).resolve()
    settings = out/'settings'
    marker = json.loads((out/'synthetic.json').read_text('utf-8'))
    if (Path(os.environ.get('REPLENISHMENT_DATA_DIR', '')).resolve()!=settings
            or not marker.get('synthetic') or marker.get('live_platform')):
        raise ValueError('Requires marked isolated settings')
    checks = []

    def require(condition, name):
        if not condition:
            raise AssertionError(name)
        checks.append(name)

    def wait_until(predicate, label):
        deadline = monotonic()+15
        while not predicate() and monotonic()<deadline:
            QTest.qWait(20)
        if not predicate():
            raise TimeoutError(label)

    def click(control):
        if not control.isVisible() or not control.isEnabled():
            raise AssertionError(f'无法操作 {control.text()}')
        point = QPoint(7, control.height()//2) if isinstance(control, QCheckBox) else control.rect().center()
        QTest.mouseClick(control, Qt.MouseButton.LeftButton, pos=point)

    def screenshot(widget, filename):
        QTest.qWait(120)
        if not widget.grab().save(str(out/filename)):
            raise OSError('未能保留本次界面截图：'+filename)

    def allocation_page(heads):
        win.fulfillment.open_handoff('jst', heads)
        page = win.fulfillment.current
        page.timer.stop()
        wait_until(lambda: page.data is not None and not page.reading, '订单跟踪的库存分配读取超时')
        return page

    def expect_block(page, reason, filename):
        observed = []

        def acknowledge():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, QMessageBox) and not observed:
                observed.append(dialog.text())
                screenshot(dialog, filename)
                click(dialog.button(QMessageBox.StandardButton.Ok))

        timer = QTimer(page)
        timer.timeout.connect(acknowledge)
        timer.start(40)
        try:
            click(page.reallocate_btn)
        finally:
            timer.stop()
        if not observed:
            observed.append(page.status.text())
            screenshot(page, filename)
        require(len(observed)==1 and reason in observed[0], reason+'的仓单在页面被明确拦截 '+str(observed))

    def choose_original_batch(page, batch_id=None):
        observed = []

        def select():
            dialog = QApplication.activeModalWidget()
            if observed:
                return
            if isinstance(dialog, QMessageBox):
                observed.append(dialog.text())
                dialog.accept()
                return
            if not isinstance(dialog, QInputDialog):
                return
            observed.append(dialog.windowTitle())
            buttons = dialog.findChild(QDialogButtonBox)
            if batch_id is None:
                screenshot(dialog, '03-跨原批选择与取消.png')
                click(buttons.button(QDialogButtonBox.StandardButton.Cancel))
                return
            combo = dialog.findChild(QComboBox)
            choices = [i for i in range(combo.count()) if batch_id[:8] in combo.itemText(i)]
            if len(choices)!=1:
                observed.append('原批选择未找到目标批次')
                dialog.reject()
                return
            combo.setCurrentIndex(choices[0])
            click(buttons.button(QDialogButtonBox.StandardButton.Ok))

        timer = QTimer(page)
        timer.timeout.connect(select)
        timer.start(60)
        try:
            click(page.reallocate_btn if page.reallocate_btn.isVisible() else page.prepare_btn)
        finally:
            timer.stop()
        require(observed==['选择本次要更正的原批'], '跨多个原批时要求明确选择本次更正范围')

    def confirm_payment(page):
        from lifecycle_ui import Review

        tool, = [button for button in page.findChildren(QToolButton)
                 if button.isVisible() and button.text()=='环节工具']
        menu = tool.menu()
        handled = set()
        errors = []

        def operate():
            if menu.isVisible() and 'menu' not in handled:
                action, = [a for a in menu.actions() if a.text().startswith('按勾选核对付款')]
                handled.add('menu')
                point = menu.actionGeometry(action).center()
                QTimer.singleShot(0, menu, lambda: QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point))
                return
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, Review) and 'review' not in handled:
                handled.add('review')
                screenshot(dialog, '09-重新核对实际付款.png')
                click(dialog.complete)
                click(dialog.save)
            elif isinstance(dialog, QMessageBox):
                errors.append(dialog.text())
                dialog.accept()

        timer = QTimer(page)
        timer.timeout.connect(operate)
        timer.start(60)
        try:
            click(tool)
            wait_until(lambda: handled=={'menu','review'} or bool(errors), '付款核对窗口没有完成')
        finally:
            timer.stop()
        require(not errors and bool(page.payment_receipt), '经人工确认的新付款核对已保存')

    from catalog_sync_ui import collect_scoped as scoped_sync

    def reject_online(*args, **kwargs):
        raise AssertionError('原批更正错误地触发了在线刷新或平台预览')

    def exercise():
        from jst_ui import GenerationDialog
        from lifecycle_batch_ui import BatchImport
        from version_info import diagnostic
        import jst_orders as orders
        import jst_batches as batches
        import order_lifecycle as lifecycle
        import openpyxl

        fixture = json.loads((out/'fixture.json').read_text('utf-8'))
        heads, peer = fixture['heads'], fixture['peer']
        path = win.work_repository.path
        require(path.resolve()==settings/fixture['db_name'], '仅访问标记的隔离订单库')
        win.jst_generator.stopped = True
        win.jst_generator.timer.stop()
        center = win.production_tasks

        def generation_window():
            return next((view for view in center.views.values() if isinstance(view, GenerationDialog)), None)

        revised = [*heads, fixture['zero']]
        page = allocation_page(heads)
        expect_block(page, '已有付款记录', '01-有效付款保护.png')
        with closing(sqlite3.connect(path)) as db:
            require(all(orders.active(db,h)==fixture['old_ids'][h['warehouse']] for h in heads),
                    '尝试重分配有效付款单后，原分配保持有效')

        win.fulfillment.open_handoff('return', revised)
        returns = win.fulfillment.current
        wait_until(lambda: returns.primary_actions[0].isEnabled(), '新版回传导入入口未就绪')
        click(returns.primary_actions[0])
        importer, = [v for v in center.views.values() if isinstance(v, BatchImport)]
        choose, = [b for b in importer.findChildren(type(returns.primary_actions[0]))
                   if b.isVisible() and b.text()=='选择文件']
        with patch.object(QFileDialog, 'getOpenFileNames', return_value=([fixture['return_file']], 'Excel (*.xlsx)')):
            click(choose)
        wait_until(lambda: importer.review is not None and importer.review.isVisible(), '新版回传尚未进入核对')
        screenshot(importer, '02-导入新版回传并核对.png')
        click(importer.review.complete)
        click(importer.review.save)
        require(all(len(lifecycle.history(path,h,'return'))==2 for h in heads)
                and len(lifecycle.history(path,fixture['zero'],'return'))==3,
                '通过实际界面保存同店两仓及原零分配仓单的新版回传')

        pending = fixture['pending']
        page = allocation_page([heads[0], pending])
        require(len(page.chosen)==2 and '新分配' in page.prepare_btn.text() and '原批更正' in page.reallocate_btn.text(),
                '混选保留两张勾选，明确新单和原批更正各自范围')
        screenshot(page,'04-新分配与旧款并列.png')
        from types import SimpleNamespace
        from daily_continuity_fixture import Jst
        portal=Jst(out,'clean',2,'exercise')
        portal.stock['河北仓']=15
        portal.catalog_items={'河北仓':{'0001':'2.00'}}
        with (patch('catalog_session_ui.manager',return_value=SimpleNamespace(session=portal)),
              patch('catalog_sync_ui.collect_scoped',scoped_sync)):
            for step,button,caption in (
                    (1,page.prepare_btn,'04a-只预览新单.png'),
                    (2,page.reallocate_btn,'04b-只预览原批更正.png'),
                    (3,page.prepare_btn,'04c-原分配与待分配.png')):
                if step==3:
                    page=allocation_page([peer,pending])
                wait_until(lambda:not page.reading and button.isEnabled(),'等待独立入口')
                click(button)
                try:
                    wait_until(lambda:generation_window() and generation_window().plan,'独立预览未完成 '+caption)
                except TimeoutError:
                    failed=generation_window()
                    screenshot(failed or page,'待核现场-'+caption)
                    raise AssertionError((page.status.text(),str(portal.calls),failed and failed.status.text(),
                                          [(r['state'],r.get('locked'),r.get('reason'),r.get('replacement_blocker')) for r in page.records])) from None
                dialog=generation_window()
                one,=dialog.plan['payload']['plans']
                require(len(page.chosen)==2 and portal.calls==[('sync.start',('河北仓',))],
                        '保留两张勾选，只有待分配范围刷新库存 '+str(portal.calls))
                if step==1:
                    original=(dialog.plan['digest'],one['gid'],one['summary'])
                elif step==3:
                    require(dialog.plan.get('resumed') and original==(dialog.plan['digest'],one['gid'],one['summary']),
                            '同一待分配范围再次打开，预览摘要、生成号、数量及金额不变，未重新取库存')
                if step==2:
                    require(one['head']['number']==heads[0]['number'] and dialog.batch_id==fixture['batch_id']
                            and one['summary']['quantity']=='30','仅沿旧付款河北仓单原批预览30件 '+str((one['head']['number'],one['summary'])))
                else:
                    require(one['head']['number']==pending['number'] and not dialog.batch_id,'仅预览待分配单')
                with closing(sqlite3.connect(path)) as db:
                    require(orders.active(db,peer)==fixture['peer_gid'] and not orders.active(db,pending),
                            '有效分配沿用原生成号，未办只预览，未写占用或导入')
                screenshot(dialog,caption)
                dialog.reject()
            (out/'平台调用.json').write_text(json.dumps(portal.calls,ensure_ascii=False),encoding='utf8')

        # Both must have historical payment facts. The already effective
        # unpaid example belongs to an explicit recalculation selection.
        other = fixture['zero']
        page = allocation_page([heads[0], other])
        choose_original_batch(page)
        require(len(page.chosen)==2 and generation_window() is None, '取消跨批选择后未开始分配且保留勾选')
        wait_until(lambda: not page.reading and page.reallocate_btn.isEnabled(), '取消后仓单列表未刷新')
        choose_original_batch(page, fixture['zero_batch'])
        wait_until(lambda: generation_window() and generation_window().plan, '选择原批后未生成预览')
        selected = generation_window()
        require(selected.batch_id==fixture['zero_batch'] and len(selected.plan['payload']['plans'])==1
                and selected.plan['payload']['plans'][0]['head']['number']==other['number']
                and len(page.chosen)==2, '跨批仅预览明确选中的原批，并保留其他勾选')
        selected.reject()

        page = allocation_page([fixture['zero']])
        click(page.prepare_btn)
        wait_until(lambda: generation_window() and generation_window().plan, '原零分配的新版需求没有得到预览')
        zero = generation_window()
        require(zero.batch_id==fixture['zero_batch'] and zero.plan['payload']['plans'][0]['summary']['quantity']=='25',
                '原零分配仓单再次有需求时，计算入口沿用原批并预览25件')
        screenshot(zero, '05-零分配恢复原批预览.png')
        zero.reject()

        page = allocation_page(heads)
        require(page.batch_id is None and page.data['counts']['stale']==2 and not page.all_btn.isEnabled(),
                '日期总览准确标记两仓旧分配失效')
        require(all(r['paid_correction'] for r in page.records) and '按原批更正' in page.prepare_btn.text(),
                '日期总览直接提供按原批更正入口')
        screenshot(page, '06-两仓旧分配及原批更正入口.png')
        with patch('catalog_sync_ui.collect_scoped', side_effect=reject_online) as online, \
                patch.object(page, 'queue_platform', side_effect=reject_online) as platform:
            click(page.prepare_btn)
            wait_until(lambda: generation_window() and generation_window().plan, '实际原批更正预览未生成')
            generation = generation_window()
            require(generation.batch_id==fixture['batch_id'] and generation.correction_mode,
                    '旧付款更正使用原批身份及冻结库存')
            payload = generation.plan['payload']
            require({p['head']['warehouse']: p['summary']['quantity'] for p in payload['plans']}==fixture['expected'],
                    '可分配量来自原批，河北30件、山东15件')
            require(all(p.get('previous_payment') for p in payload['plans'])
                    and '旧付款事实保留' in generation.status.text(),
                    '预览核对旧付款版本，窗底提示重新核对实际付款')
            screenshot(generation, '07-原批分配及付款提示.png')
            click(generation.auto_export)
            click(generation.generate_btn)
            wait_until(lambda: generation.receipt and not generation.worker and not generation.export_worker,
                       '原批更正尚未保存和导出')
            receipt = generation.receipt
            require(not receipt['errors'] and len(receipt['generated'])==2
                    and receipt['recheck_payment'] and not receipt.get('prepare_platform'),
                    '确认两仓更正后保留付款待核，后续停在本地')
            require(not online.called and not platform.called, '原批更正无在线采集或下单预览')
            screenshot(generation, '08-已保存分配及待重新核对付款.png')
            generation.reject()

        wait_until(lambda: page.data['counts']['ready']==2 and not page.reading, '更正完成后结果页尚未更新')
        require(page.batch_id is None and len(page.chosen)==2, '日期范围与两仓勾选在保存后保留')
        with closing(sqlite3.connect(path)) as db:
            require(all(lifecycle.current(db,h,'payment')==fixture['old_payments'][h['warehouse']]
                        for h in heads), '两仓原付款事实仍完整保留')
            require(orders.active(db,peer)==fixture['peer_gid']
                    and batches.reservations(db,fixture['batch_id'],'河北仓')['0001']==90,
                    '未选门店保留60件，河北原批占用合计90件')
            actual = {h['warehouse']: orders.active(db,h) for h in heads}
        require(all(actual[w]!=old and orders.get(path,old)==fixture['old_generations'][w]
                    for w,old in fixture['old_ids'].items()), '两仓新旧生成各自留存')

        files = list((out/'exports').glob('*.xlsx'))
        require(len(files)==2, '导出仅包括两张已更正的仓单')
        seen = {}
        for file in files:
            book = openpyxl.load_workbook(file, read_only=True)
            try:
                row = list(book.active.values)[1]
                seen[row[3]] = str(row[2])
            finally:
                book.close()
        require(seen=={h['number']:fixture['expected'][h['warehouse']] for h in heads},
                '真实导出的单号及件数与分配预览一致')
        require(all(lifecycle.snapshot(path,h)['status']=='待付款' for h in heads),
                '重新核对前，两仓显示待付款')
        confirm_payment(page)
        require(all(lifecycle.snapshot(path,h)['status']=='待收货'
                    and lifecycle.history(path,h,'payment')[-1]==fixture['old_payments'][h['warehouse']]
                    for h in heads), '重新确认后回到待收货，并保留原付款版本')

        page = allocation_page([peer])
        expect_block(page, '已有收货记录', '10-实收事实保护.png')
        require(orders.get(path,fixture['peer_gid'])==fixture['peer_generation']
                and lifecycle.snapshot(path,peer)['status']=='已收齐', '已收货仓单及其分配仍可追溯')

    def run():
        from version_info import diagnostic

        report = {'passed':False, 'checks':checks, 'frozen_exe':bool(getattr(sys,'frozen',False)),
                  'synthetic':True, 'live_platform':False, **diagnostic()}
        try:
            with patch('catalog_sync_ui.collect_scoped', side_effect=reject_online):
                exercise()
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
        finally:
            (out/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n',encoding='utf-8')
            win._discard_close = True
            win.close()
            if not report['passed']:
                QTimer.singleShot(0, lambda: app.exit(1))

    QTimer.singleShot(200, run)
