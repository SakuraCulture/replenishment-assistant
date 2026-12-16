"""Isolated Windows acceptance of returning from pending adjustments to signing."""
import json
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from version_info import diagnostic


def seed(host):
    import admission
    import result_semantics as sem

    store = 'QA-DRAFT'
    context = admission.snapshot(host.work_repository.path, store)
    rows = []
    edits = {}
    for serial in range(10828):
        sku = f'QA-{serial:05}'
        warehouse = '河北仓' if serial == 0 else '山东仓'
        price = None if serial >= 10823 else 2
        quantity = 12 if serial < 1599 or serial >= 10823 else 0
        meta = {'blocking':[], 'notes':[], 'product_tags_known':True}
        meta['admission'] = admission.check(context, sku, meta)
        rows.append(dict(B=store, E=sku, D='验收商品 '+sku, AU=warehouse, G='件', BD=12, V=price,
                         S='启用', H=1, I=14, J=60, K=0, L=0, N=0, U='快销', _category='验收饮料',
                         AN=2, AM=1, AP=36, AL=12, BH=10, BN=24, AS=quantity,
                         BV=quantity*price if price is not None else None,
                         _source='资料匹配', _meta=meta, _audit={}, _preview=False,
                         _candidate_qty=quantity, _must_sell=False))
        if serial < 1121:
            edits[sku] = {'quantity':24, 'kind':'manual', 'reason':'隔离验收调整', 'warehouse':warehouse}
    host.results = {store:{'rows':rows, 'store':store, 'store_name':'验收门店',
                           'config':{'parameters':{'cap_days':24}}, 'budget':{'enabled':False},
                           'summary':sem.summarize(rows), 'sources':{'fixture':'synthetic'},
                           'effective_settings':{'admission':context}}}
    host.states = {store:{'state':'已完成', 'name':'验收门店', 'error':None}}
    host.input_dirty = False
    host.current_store = store
    host.result = host.results[store]
    draft = {'edits':edits, 'lists':{}, 'status':'待核对', 'day':host.job_day}
    return store, draft


def start_smoke(app, win, args):
    from contextlib import closing

    import result_semantics as sem
    import warehouse_execution
    from daily_review import STATE
    from preissue_ui import FinalListDialog
    from signing_review_ui import SigningReview

    out = Path(args[0])
    out.mkdir(parents=True, exist_ok=True)
    export = out/'本轮签发'
    export.mkdir()
    checks = []

    def require(value, detail):
        if not value:
            raise AssertionError(detail)
        checks.append(detail)

    def wait(predicate, detail, seconds=30):
        deadline = time.monotonic()+seconds
        while not predicate() and time.monotonic()<deadline:
            QTest.qWait(20)
        require(predicate(), detail)

    def shown_editor():
        for request in getattr(win, '_daily_product_reviews', {}).values():
            if isinstance(request.get('dialog'), FinalListDialog):
                return request['dialog']

    def exercise():
        try:
            store, draft = seed(win)
            # Establish a previously signed order in the isolated fixture.
            before, = win.orders.confirm(win.snapshot(),[store],None,{store:None})
            win.preissue_drafts = {store:draft}
            saved = win.work_repository.get_job(win.job_day)
            win.work_repository.save_job(win.job_day,win.snapshot(),saved['revision'])
            win.show_section(1)
            win.navigate(3)
            page = win.daily_desk.review
            page.invalidate()
            win.refresh_tables()
            win.update_controls()
            wait(lambda: 'signed' in page.flags.get(store,()), '审核页显示该门店已经有历史签发')
            index = win.overview_codes.index(store)
            page.table.setCurrentCell(index,0)
            require(page.table.item(index,STATE).text()=='调整待核对'
                    and 'blocking' not in page.flags[store], '保存的 1121 条人工改量显示为调整待核对')
            require('执行阻断 0 家' in page.operating.text() and page.open_store.text()=='核对待应用调整',
                    '整店没有执行阻断，审核栏可直达待应用调整')
            QTest.qWait(30)
            win.grab().save(str(out/'01-门店调整待核对.png'))

            def open_pending():
                errors = []
                def pick():
                    dialog = app.activeModalWidget()
                    if not isinstance(dialog, SigningReview) or not dialog.pending:
                        return
                    timer.stop()
                    try:
                        for code, wh, box, enabled in dialog.items:
                            box.setCheckState(Qt.CheckState.Checked if enabled and code==store and wh=='山东仓'
                                              else Qt.CheckState.Unchecked)
                        dialog.destination.setText(str(export))
                        dialog.refresh_btn.click()
                        require(dialog.pending==[store] and not dialog.ok.isEnabled(), '应用前正式签发按钮未放行')
                        QTest.mouseClick(dialog.edit_pending, Qt.MouseButton.LeftButton)
                    except BaseException:
                        errors.append(traceback.format_exc())
                        dialog.reject()
                timer = QTimer(win)
                timer.timeout.connect(pick)
                timer.start(20)
                try:
                    QTest.mouseClick(page.sign, Qt.MouseButton.LeftButton)
                finally:
                    timer.stop()
                require(not errors, '从审核并签发打开待核对调整 '+''.join(errors))
                wait(lambda: shown_editor() is not None and shown_editor().prepared is not None,
                     '商品工作台打开并自动核对保存后的数量与预算')
                return shown_editor()

            dialog = open_pending()
            require(len(dialog.model.edits[store])==1121, '重新打开后 1121 条人工数量和原因完整加载')
            blocked = [i for i,(_, row) in enumerate(dialog.model.entries) if row['V'] is None]
            require(len(blocked)==5 and all(dialog.model.qty(i)==0 for i in blocked),
                    '五款商品资料异常在审核中保持拟签发量 0')
            dialog.grab().save(str(out/'02-核对后应用并继续签发.png'))
            dialog.reject()
            require(win.preissue_drafts.get(store) is draft and win.orders.head(win.job_day,store)['revision']==before['revision'],
                    '取消核对后保存草稿和原签发修订完整保留')

            dialog = open_pending()
            if dialog.confirm_all.isVisible():
                dialog.confirm_all.setChecked(True)
            require(dialog.apply_btn.text()=='应用并继续签发' and dialog.apply_btn.isEnabled(),
                    '完成核对后可应用并继续签发')
            errors = []
            confirmed = False
            def finish():
                nonlocal confirmed
                modal = app.activeModalWidget()
                if isinstance(modal, QMessageBox) and modal.windowTitle()=='签发导出未完成':
                    errors.append(modal.text())
                    modal.reject()
                if confirmed or not isinstance(modal, SigningReview) or modal.preview is None:
                    return
                confirmed = True
                try:
                    require(store not in win.preissue_drafts, '应用后原待核对标记已清除')
                    require(modal.warehouses()=={store:['山东仓']} and modal.destination.text()==str(export),
                            '回到原来选中的山东仓及导出目录')
                    require(win.orders.head(win.job_day,store)['revision']==before['revision'],
                            '应用调整后仍需在签发页确认')
                    modal.grab().save(str(out/'03-原范围签发确认.png'))
                    QTest.mouseClick(modal.ok, Qt.MouseButton.LeftButton)
                except BaseException:
                    errors.append(traceback.format_exc())
                    modal.reject()
            timer = QTimer(win)
            timer.timeout.connect(finish)
            timer.start(20)
            try:
                QTest.mouseClick(dialog.apply_btn, Qt.MouseButton.LeftButton)
                wait(lambda: bool(list(export.glob('*.xlsx'))) or bool(errors), '用户确认后写出实际签发单')
            finally:
                timer.stop()
            require(not errors, '签发执行没有异常 '+''.join(errors))
            require(len(list(export.glob('*.xlsx')))==1, '只导出原选择的山东仓签发单')
            with closing(win.work_repository.connect()) as db:
                heads = {head['warehouse']:head for head in warehouse_execution.heads(db)}
            require(heads['山东仓']['revision']>before['revision'] and
                    heads['河北仓']['revision']==before['revision'], '河北仓保留原签发，山东仓生成新修订')
            archived = win.orders.get(win.job_day,store)['payload']['result']
            require(all(sem.order_quantity(r)==0 for r in archived['rows'] if r['V'] is None),
                    '新签发修订把五款资料异常商品留档为 0')
            report = {'passed':True, **diagnostic(), 'checks':checks, 'synthetic':True, 'live_platform':False}
        except BaseException:
            report = {'passed':False, **diagnostic(), 'checks':checks, 'error':traceback.format_exc()}
        (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        win.job_dirty = False
        win._discard_close = True
        win.close()
        app.exit(0 if report['passed'] else 1)

    QTimer.singleShot(150, exercise)
