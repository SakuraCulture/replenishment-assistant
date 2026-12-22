"""Exercise the real one-click and payment windows with an isolated platform fixture."""
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback
from types import SimpleNamespace

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QPushButton, QTableView


def start_smoke(app, win, args):
    out = Path(args[0]).resolve()
    phase = args[1]
    spec = json.loads((out/'synthetic.json').read_text(encoding='utf-8'))
    path = win.work_repository.path
    review = spec.get('case')=='jst-review'
    if ((not review and (phase not in ('exercise', 'reopen', 'redo') or spec.get('case') != 'jst-one-click'))
            or spec.get('synthetic') is not True or spec.get('live_platform') is not False
            or Path(os.environ.get('REPLENISHMENT_DATA_DIR', '')).resolve() != out/'settings'
            or Path(os.environ.get('LOCALAPPDATA', '')).resolve() != out/'test-appdata'
            or path.resolve() != out/'settings/workbench.sqlite3'):
        raise ValueError('需要专用隔离验收资料目录')

    import catalog_session_ui
    from catalog_sync_client import Client
    import jst_auto_order_store as tasks
    import jst_batches as batches
    import jst_fulfillment as payment
    import jst_fulfillment_store as sources
    import jst_one_click_fixture as fixture
    import jst_order_store as generations
    from lifecycle_home_ui import StageDialog
    import order_lifecycle as lifecycle
    from version_info import diagnostic
    import work_repository as wr

    win.jst_generator.stopped = True
    win.aoxiang_workflows.stopping = True
    win.browser_status.paused = True
    win.browser_status.initial.stop()
    for job in (win.jst_generator, win.aoxiang_workflows, win.browser_status, win.jst_fulfillment_runner, win.scheduled):
        job.timer.stop()

    if review:
        from jst_preview_review_smoke import exercise
        return exercise(app,win,out,phase,spec)

    expected = {row['warehouse']: row for row in spec['orders']}
    port = fixture.Component(out/'fixture-component')
    port.stock = {wh: row['stock'] for wh, row in expected.items()}
    result_rows = {}
    checks = []
    allocation_warnings = []

    def button(widget, label, *, direct=False):
        return next(b for b in widget.findChildren(QPushButton)
                    if (not direct or b.parentWidget() is widget) and label in (b.text(), b.accessibleName()))

    def snapshot(widget, label):
        assert widget.grab().save(str(out/(phase+'-'+label+'.png')))

    def wait(condition):
        for _ in range(600):
            if condition():
                return
            QTest.qWait(25)
        raise TimeoutError('软件入口读取超时')

    def allocate_page(page):
        from jst_auto_order_ui import Profiles

        wait(lambda: page.data is not None and not page.reading)
        assert not page.one_click_btn.isEnabled()
        assert {r['head']['number'] for r in page.records} == {r['number'] for r in expected.values()}
        assert all(r['gid'] is None for r in page.records)
        page.select_visible()
        assert page.one_click_btn.isEnabled() and '2单' in page.one_click_btn.text()
        page.auto_prepare_btn.click()
        assert len(allocation_warnings) == 1 and not port.calls
        checks.append('无已保存生成单时提示首次分配、续原批及核对原单入口')

        head = next(r['head'] for r in page.records if r['head']['warehouse'] == '河北仓')
        key = head['store'], head['warehouse']
        saved = []
        profile_timer = QTimer(page)

        def save_pasted_name():
            dialog = app.activeModalWidget()
            if not isinstance(dialog, Profiles):
                return
            profile_timer.stop()
            try:
                dialog.scope.setCurrentIndex(dialog.keys.index(key))
                field = dialog.fields['recipient']
                name = field.text()
                assert name
                field.setText(name + '\r\n')
                assert field.text() == name + '\r\n'
                button(dialog, '保存本仓收货资料').click()
                saved.append('已保存' in dialog.status.text() and field.text() == name)
            finally:
                dialog.reject()

        profile_timer.timeout.connect(save_pasted_name)
        profile_timer.start(25)
        try:
            page.auto_profiles_btn.click()
        finally:
            profile_timer.stop()
        assert saved == [True] and not port.calls
        checks.append('从买家和收货资料保存带末尾换行的姓名，重读为单行')
        wait(lambda: page.data is not None and not page.reading)
        page.one_click_btn.click()
        assert set(result_rows) == expected.keys()

    def payment_page(page):
        wait(lambda: getattr(page, 'applied_request', None) is not None and bool(page.records))
        assert page.status.currentText() in ('待处理','本环节全部'),page.status.currentText()
        found = {r['warehouse']: (i, r) for i, r in enumerate(page.records)}
        assert set(found) == expected.keys()
        for wh, (i, row) in found.items():
            assert row['number'] == expected[wh]['number'] and row['status'] == '待付款'
            if getattr(page,'layout_bridge',None):
                assert '核对聚水潭付款资料' in page.layout_bridge.buttons
            else:
                assert page.table.cellWidget(i, 2).text() == '核对聚水潭付款资料'
        snapshot(page, '付款待办')
        checks.append('默认付款核对待办可见两仓原单')

    def order_filters_page(page):
        from jst_auto_order_ui import Orders

        wait(lambda: page.data is not None and not page.reading)
        tested = []
        timer = QTimer(page)

        def check_filters():
            dialog = next((v for v in win.production_tasks.views.values()
                           if isinstance(v,Orders) and v.isVisible()),app.activeModalWidget())
            if not isinstance(dialog, Orders):
                return
            timer.stop()
            try:
                assert dialog.visible_count == 4  # Two imported orders and two earlier previews.
                button(dialog, '勾选当前列表').click()
                dialog.warehouse_filter.setCurrentText('山东仓')
                dialog.status_filter.setCurrentText('已导入')
                dialog.search.setText(expected['山东仓']['number'].lower())
                assert [row['number'] for row in dialog.selected()] == [expected['山东仓']['number']]
                assert len(dialog.selected(visible_only=False)) == 4
                assert dialog.buttons['recover'].isEnabled()
                snapshot(dialog, '聚水潭下单筛选')
                dialog.status_filter.setCurrentText('原单已取消（当前）')
                assert dialog.visible_count == 0 and not dialog.buttons['recover'].isEnabled()
                dialog.status_filter.setCurrentText('已导入')
                button(dialog, '刷新任务').click()
                assert len(dialog.selected()) == 1 and dialog.search.text() == expected['山东仓']['number'].lower()
                tested.append(True)
            except BaseException:
                tested.append(traceback.format_exc())
            finally:
                dialog.reject()

        timer.timeout.connect(check_filters)
        timer.start(25)
        try:
            # The allocation page scopes its button to the current orders.
            # Only the all-tasks entry includes the two older previews.
            if getattr(page,'desk',None) is not None:
                page.desk.open_tasks()
                center = page.desk.task_dialog
                button(center,'全部自动下单任务').click()
                button(center,'关闭').click()
            else:
                page.auto_tasks_btn.click()
            if not tested:wait(lambda:bool(tested))
        finally:
            timer.stop()
        assert tested == [True], tested
        checks.append('自动下单任务可叠加筛选仓库、状态和单号，筛选外勾选不参与当前操作，刷新保留条件')

    def allocate_with_busy_commit():
        from workbench_writer import Writer

        original_commit = Writer.commit
        busy_writer = None
        native_errors = []
        same_transaction_committed = False

        def commit_with_reader(writer):
            nonlocal busy_writer, same_transaction_committed
            operation = getattr(writer, '_workbench_timing', {}).get('operation')
            if operation == 'jst.allocation' and busy_writer is None:
                busy_writer = writer
                with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as reader:
                    reader.execute('BEGIN')
                    reader.execute('SELECT count(*) FROM jst_batch_members').fetchone()
                    try:
                        return original_commit(writer)
                    except sqlite3.OperationalError as exc:
                        assert writer.in_transaction
                        native_errors.append(exc.sqlite_errorcode)
                        raise
            result = original_commit(writer)
            if writer is busy_writer:
                same_transaction_committed = True
            return result

        Writer.commit = commit_with_reader
        try:
            enter('聚水潭导入单', 'jst', allocate_page)
        finally:
            Writer.commit = original_commit
        assert native_errors == [sqlite3.SQLITE_BUSY] and same_transaction_committed
        checks.append('真实 SQLite 读事务挡住分配提交。读锁释放后在原事务提交，双仓分配各保存一次')
        return {'native_error_codes':native_errors, 'same_transaction_committed':same_transaction_committed}

    def enter(label, stage, handle):
        errors = []
        entered = False
        timer = QTimer(win)

        def process(dialog):
            try:
                handle(dialog.panel)
            except BaseException:
                errors.append(traceback.format_exc())
            finally:
                dialog.reject()

        def tick():
            nonlocal entered
            dialog = app.activeModalWidget()
            try:
                if isinstance(dialog, QMessageBox):
                    message = dialog.text()
                    if stage == 'jst' and '需要当前有效的已保存生成单' in message and not allocation_warnings:
                        assert all(action in message for action in ('准备新分配批次', '继续原批', '自动下单任务'))
                        allocation_warnings.append(message)
                        snapshot(dialog, '等待生成提示')
                    else:
                        errors.append(message)
                    dialog.reject()
                elif isinstance(dialog, StageDialog) and not entered:
                    assert dialog.stage == stage
                    entered = True
                    QTimer.singleShot(0, lambda: process(dialog))
                elif dialog and dialog.windowTitle() == '确认一键分配下单':
                    rows = dialog.findChild(QTableView).model().rows
                    assert len(rows) == 2 and {r[2] for r in rows} == {r['number'] for r in expected.values()}
                    assert all('刷新本仓库存后分配并导入' == r[4] for r in rows)
                    assert not port.calls
                    snapshot(dialog, '一次确认')
                    button(dialog, '确认本次作业').click()
                    checks.append('只确认一次，提交范围是勾选的两张新仓单')
                elif dialog and dialog.windowTitle() == '一键作业结果':
                    rows = dialog.findChild(QTableView).model().rows
                    assert len(rows) == 2 and all(r[4] == '待人工确认付款' for r in rows), rows
                    result_rows.update((r[1], r) for r in rows)
                    snapshot(dialog, '双仓结果')
                    button(dialog, '关闭').click()
            except BaseException:
                errors.append(traceback.format_exc())
                if dialog:
                    dialog.reject()

        timer.timeout.connect(tick)
        timer.start(25)
        try:
            if hasattr(win,'fulfillment') and stage in win.fulfillment.nav:
                win.fulfillment.nav[stage].click()
                entered = True
                handle(win.fulfillment.current)
            else:
                target = win.followup.cards[label] if label in win.followup.cards else button(win.followup, label, direct=True)
                assert target.isEnabled(), label
                target.click()
        finally:
            timer.stop()
        assert entered and not errors, errors

    def evidence():
        keys = payment_jobs.waiting_review(path)
        assert len(keys) == 2
        _, candidates = payment.prepare_review(path, keys)
        items = []
        with closing(wr.read_connection(path)) as db:
            for candidate in candidates:
                head = candidate['head']
                wh = head['warehouse']
                expect = expected[wh]
                saved = tasks.read_warehouse_order(db, head)
                generation, _ = generations.read_generation(db, saved['gid'])
                assert generation['head']['number'] == expect['number'] and candidate['head']['number'] == expect['number']
                batch = batches.context(db, generation['batch_id'])
                adopted = batch['stocks'][wh]['catalog']
                assert adopted['warehouse'] == wh and adopted['revision'] != expect['old_revision']
                assert adopted['items'][expect['sku']]['可用数'] == expect['stock']
                row, = generation['rows']
                count = str(expect['stock'])
                assert (row['sku'], row['demand'], row['stock'], row['before'], row['quantity']) == (expect['sku'], '40', count, count, count)
                assert saved['stage'] == 'IMPORTED' and saved['platform_status'] == 'awaiting'
                assert saved['internal'] and candidate['internal'] == saved['internal']
                if result_rows:
                    assert result_rows[wh][3] == saved['internal']
                state = sources.current(db, saved['online'])
                assert len(sources.history(db, saved['online'])) == 1 and state['state'] == 'READY'
                detail, = candidate['rows']
                assert candidate['source'] == '聚水潭原订单明细' and candidate['quantity'] == count
                assert (detail['sku'], detail['quantity'], Decimal(detail['price']), Decimal(detail['amount'])) == (
                    expect['sku'], count, Decimal(2), Decimal(count)*2)
                assert lifecycle.current(db, head, 'payment') is None
                items.append(dict(warehouse=wh, number=head['number'], sku=expect['sku'], old_stock=expect['old_stock'],
                                  stock=expect['stock'], before=row['before'], demand=row['demand'], quantity=row['quantity'],
                                  batch=batch['batch_id'], stock_revision=adopted['revision'], stock_sha=adopted['source_sha256'],
                                  online=saved['online'], internal=saved['internal'], platform_status='已付款待审核',
                                  detail_count=len(candidate['rows']), source=candidate['source'], amount=candidate['totals']['payable'],
                                  payment_candidate=state['digest'], payment_confirmed=False, state='待人工确认付款'))
        assert len({r['internal'] for r in items}) == 2 and len({r['batch'] for r in items}) == 1
        return sorted(items, key=lambda r: r['warehouse'])

    def retained_redo_page(page):
        from jst_auto_order_ui import Orders
        from jst_cancellation import read as cancellation
        from jst_one_click import catalog_sync

        wait(lambda: page.data is not None and not page.reading)
        heads = [r['head'] for r in page.records]
        assert {h['warehouse'] for h in heads} == expected.keys()
        with closing(wr.read_connection(path)) as db:
            originals = {h['warehouse']: tasks.read_warehouse_order(db,h) for h in heads}
        old_keys = {task['online'] for task in originals.values()}
        unrelated = {row['online']:row for row in tasks.list_orders(path) if row['online'] not in old_keys}
        assert len(unrelated) == 2
        for wh, task in originals.items():
            port.orders[task['online']] = {'binding':task['proof']['binding'], 'online':task['online'],
                                           'internal':task['internal'], 'buyer_check':'unavailable',
                                           'native_status':'已取消', 'status':'review'}
            port.stock[wh] -= 1
        port.start()
        try:
            for wh in expected:
                catalog_sync.run_sync(port,path.parent,path,[wh],'allocation_baseline')
        finally:
            port.close(timeout=1)
        saved = batches.execute(path,batches.preview_new(path,heads,replace_allocations=True))
        assert len(saved['generated']) == 2 and not saved['errors'], saved
        with closing(wr.read_connection(path)) as db:
            retained = {h['warehouse']:generations.read_generation(db,generations.active(db,h)) for h in heads}
        port.calls.clear()
        page.refresh()
        wait(lambda: not page.reading)

        def operate(trigger, run_orders, confirm_dialog):
            errors = []
            started = False
            finished = []
            timer = QTimer(page)

            def run_orders_dialog(dialog):
                try:
                    run_orders(dialog)
                except BaseException:
                    errors.append(traceback.format_exc())
                finally:
                    finished.append(True)
                    if dialog.isVisible():
                        dialog.reject()

            def on_dialog():
                nonlocal started
                dialog = app.activeModalWidget()
                if not started and not dialog:
                    dialog = next((v for v in win.production_tasks.views.values()
                                   if isinstance(v,Orders) and v.isVisible()),None)
                try:
                    if isinstance(dialog, Orders) and not started:
                        started = True
                        QTimer.singleShot(0,lambda: run_orders_dialog(dialog))
                    elif isinstance(dialog, QMessageBox):
                        errors.append(dialog.text())
                        dialog.reject()
                    elif dialog and dialog.isVisible():
                        confirm_dialog(dialog)
                except BaseException:
                    errors.append(traceback.format_exc())
                    dialog.reject()

            timer.timeout.connect(on_dialog)
            timer.start(25)
            try:
                trigger.click()
                if trigger is page.auto_prepare_btn:
                    def prepared():
                        return next((i for i in win.production_tasks.items
                                     if i.title=='按所选仓单制表' and i.state=='COMPLETE'),None)
                    wait(prepared)
                    prepared().route()
                wait(lambda: finished or errors)
            finally:
                timer.stop()
            assert started and not errors, errors

        reviewed = []

        def register(dialog):
            dialog.status_filter.setCurrentText('本机生成版本已变化')
            button(dialog,'勾选当前列表').click()
            rows = dialog.selected()
            assert {r['online'] for r in rows} == old_keys
            assert all(r['stage_label']=='新分配已保存，旧单待核' for r in rows)
            assert dialog.redo_control.isEnabled() and not dialog.buttons['submit'].isEnabled()
            snapshot(dialog,'旧单待核')
            QTest.mouseClick(dialog.redo_control, Qt.MouseButton.LeftButton)
            wait(lambda: len(dialog.batch_redo_targets)==2)

        def confirm_registration(dialog):
            if dialog.windowTitle() != '批量登记重做 · 核对结果':
                return
            rows = dialog.findChild(QTableView).model().rows
            assert {r[5] for r in rows} == old_keys
            assert all(r[2]=='可登记' and '可沿用已保存的新分配' in r[3] for r in rows), rows
            assert {r[0] for r in rows} == expected.keys()
            reviewed.extend(rows)
            snapshot(dialog,'批量登记重做')
            button(dialog,'确认登记 2 张').click()

        operate(page.auto_tasks_btn,register,confirm_registration)
        assert len(reviewed) == 2 and {call[2] for call in port.calls} == old_keys
        assert [call[0] for call in port.calls] == ['order.lookup']*2, port.calls
        wait(lambda: not page.reading and page.auto_prepare_btn.isEnabled())
        assert '2 张已有可用分配' in page.status.text(), page.status.text()
        snapshot(page,'沿用新分配')
        with closing(wr.read_connection(path)) as db:
            cases = {h['warehouse']:cancellation(db,h) for h in heads}
            for wh, case in cases.items():
                assert (case['online'],case['internal'],case['gid']) == tuple(
                    originals[wh][k] for k in ('online','internal','gid'))
                release = wr.loads(case['release'])
                assert release['released'] == {} and case['successor'] != case['online']
                assert tasks.read(db,case['online'])['historical']
        successors = {case['successor'] for case in cases.values()}
        assert len(successors) == 2

        def order_again(dialog):
            assert {r['online'] for r in dialog.selected()} == successors
            dialog.buttons['preview'].click()
            wait(lambda:len(dialog.selected())==2 and all(r['stage']=='PREVIEWED' for r in dialog.selected()))
            rows = dialog.selected()
            assert all(r['stage']=='PREVIEWED' and Decimal(r['amount'])==Decimal(r['preview_amount'])
                       and int(r['quantity'])==port.stock[r['warehouse']] for r in rows), rows
            snapshot(dialog,'新号已预览')
            assert {r['online'] for r in dialog.eligible(dialog.selected(),'submit')}==successors
            assert '可提交 2 张' in dialog.authorization.text()
            dialog.buttons['submit'].click()
            wait(lambda:len(dialog.selected())==2 and all(r['stage']=='IMPORTED' for r in dialog.selected()))
            assert not dialog.buttons['submit'].isEnabled()
            dialog.buttons['submit'].click()
            snapshot(dialog,'新号已导入')

        def confirm_import(dialog):
            raise AssertionError('unexpected modal during explicit submit: '+dialog.windowTitle())

        operate(page.auto_prepare_btn,order_again,confirm_import)
        assert {r['online']:r for r in tasks.list_orders(path) if r['online'] in unrelated} == unrelated
        imports = [call[2] for call in port.calls if call[0] == 'order.import']
        assert len(imports) == 2 and set(imports) == successors, port.calls
        results = []
        with closing(wr.read_connection(path)) as db:
            for head in heads:
                wh = head['warehouse']
                original, case = originals[wh], cases[wh]
                new_gid = generations.active(db,head)
                assert generations.read_generation(db,new_gid) == retained[wh]
                current = tasks.read_warehouse_order(db,head)
                sku, qty, price = current['payload']['lines'][0]
                assert [sku,qty,price] == [expected[wh]['sku'],str(port.stock[wh]),'2']
                assert current['gid'] == new_gid and current['online'] == case['successor']
                assert current['internal'] != original['internal'] and lifecycle.current(db,head,'payment') is None
                results.append({'warehouse':wh,'number':head['number'],'old_online':original['online'],
                                'old_internal':original['internal'],'old_gid':original['gid'],
                                'new_online':current['online'],'new_internal':current['internal'],'retained_gid':new_gid,
                                'sku':sku,'quantity':qty,'amount':str(Decimal(qty)*Decimal(price))})
        return results

    import jst_fulfillment_jobs as payment_jobs

    def run():
        report = {'passed': False, 'phase': phase, 'frozen_exe': bool(getattr(sys, 'frozen', False)),
                  'synthetic': True, 'live_platform': False, 'build': diagnostic(), 'calls': port.calls, 'checks': checks}
        original = catalog_session_ui.manager
        try:
            catalog_session_ui.manager = lambda _: SimpleNamespace(session=port)
            button(win, '订单跟踪').click()
            win.followup.start.setText(spec['day'])
            win.followup.end.setText(spec['day'])
            if phase == 'exercise':
                client = Client(out/'packaged-component-probe')
                try:
                    client.start()
                    assert client.request('order.capabilities')['payment_detail'] is True
                    report['packaged_component_started'] = True
                finally:
                    assert client.close()
                report['allocation_busy_commit'] = allocate_with_busy_commit()
                enter('聚水潭导入单', 'jst', order_filters_page)
                refreshes = [call[1][0] for call in port.calls if call[0] == 'sync.start']
                assert sorted(refreshes) == sorted(expected)
                for wh in expected:
                    actions = [call[0] for call in port.calls if call[0].startswith('order.') and call[1] == wh]
                    assert actions == ['order.preview', 'order.stage_import', 'order.import', 'order.lookup', 'order.payment_detail']
                checks.append('每仓刷新一次，预览后只导入一次，再按原单取明细')
            if phase == 'redo':
                # Use the original app's normal task and import windows on an isolated legacy database.
                retained_orders = []
                enter('聚水潭导入单','jst',lambda page: retained_orders.extend(retained_redo_page(page)))
                report['retained_redo'] = retained_orders
                checks.append('批量登记两张已取消的旧单，原分配留档，保留新分配及新号，每仓只发一次')
            else:
                enter('待付款', 'payment', payment_page)
                report['orders'] = evidence()
                checks.append('核对冻结库存、分配明细、内部单号、付款候选及原业务付款状态')
            report['passed'] = True
        except BaseException:
            report['error'] = traceback.format_exc()
        finally:
            catalog_session_ui.manager = original

        with (out/(phase+'-report.json')).open('x', encoding='utf-8') as report_file:
            json.dump(report, report_file, ensure_ascii=False, indent=2)
        win.job_dirty = False
        win._discard_close = True
        if report['passed']:
            win.close()
        else:
            app.exit(1)

    QTimer.singleShot(0, run)
