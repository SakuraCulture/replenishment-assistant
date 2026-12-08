"""Windows acceptance with an isolated order archive and no live platforms."""
import json
import os
import sys
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QPushButton

from performance_counters import Counters
from version_info import diagnostic


def start_smoke(app, win, args):
    out = Path(args[0]).resolve()
    tag = json.loads((out / 'synthetic.json').read_text('utf-8'))
    if tag.get('synthetic') is not True or tag.get('live_platform') is not False or Path(app.data_root).resolve() != out / 'settings':
        raise ValueError('需要隔离的订单履约验收资料')
    mode = args[1] if len(args) > 1 else 'workflows'
    report = {**diagnostic(), 'passed': False, 'synthetic': True, 'live_platform': False,
              'mode': mode, 'checks': [], 'queries': {}, 'screenshots': []}
    clock = time.perf_counter
    beats = []
    counter = Counters()
    peak = [0, 0]
    timer = QTimer(win)
    timer.setInterval(25)

    def tick():
        beats.append(clock())
        memory = counter.process().get('working_bytes', 0)
        peak[0] = max(peak[0], memory)
        reader = win.followup.reader
        proc = reader.proc
        if proc is not None and proc.is_alive():
            memory += counter.process(proc.pid, proc.sentinel).get('working_bytes', 0)
        peak[1] = max(peak[1], memory)

    timer.timeout.connect(tick)

    def require(condition, message):
        if not condition:
            raise AssertionError(message)
        report['checks'].append(message)

    def wait(condition, message, timeout=45):
        end = clock() + timeout
        while not condition() and clock() < end:
            QTest.qWait(20)
        require(condition(), message)

    def elapsed(name, trigger, condition):
        start = clock()
        before = len(beats)
        trigger()
        wait(condition, name)
        report['queries'][name] = {'seconds': round(clock() - start, 4),
                                   'worst_event_gap_ms': round(max(
                                       (b - a for a, b in zip(beats[before:], beats[before + 1:])), default=0) * 1000, 1)}

    def shot(name, widget=win):
        app.processEvents()
        require(widget.grab().save(str(out / (name + '.png'))), '保存界面 ' + name)
        report['screenshots'].append(name + '.png')

    def settled(page):
        return page.reader.active is None and page.reader.pending is None and getattr(page, 'applied_request', None) is not None

    def inspect_modal(invoke, title, accept):
        observed, errors = [], []
        pulse = QTimer(win)
        pulse.setInterval(30)
        started = clock()

        def inspect():
            dialog = app.activeModalWidget()
            if dialog is None or title not in dialog.windowTitle():
                if dialog is not None and clock() - started > 8:
                    errors.append(dialog.windowTitle())
                    dialog.reject()
                return
            try:
                if accept(dialog):
                    observed.append(True)
                    dialog.reject()
                elif clock() - started > 15:
                    errors.append(title + ' 加载超时')
                    dialog.reject()
            except Exception:
                errors.append(traceback.format_exc())
                dialog.reject()

        pulse.timeout.connect(inspect)
        pulse.start()
        try:
            invoke()
        finally:
            pulse.stop()
        require(observed and not errors, '实际打开 ' + title + (': '+str(errors) if errors else ''))

    def run():
        started = clock()
        try:
            generator = win.jst_generator
            generator.stopped = True
            generator.timer.stop()
            payment = win.jst_fulfillment_runner
            if hasattr(payment, 'timer'):
                payment.timer.stop()
            timer.start()
            dpi = win.devicePixelRatioF()
            report['dpi'] = dpi
            viewport = os.environ.get('YOUTUAN_QA_VIEWPORT')
            if viewport:
                width, height = (int(part) for part in viewport.split('x'))
                win.resize(round(width/dpi), round(height/dpi))
            else:
                win.resize(1366, 900)
            report['initial_window'] = [win.width(), win.height()]
            report['available_screen'] = [win.screen().size().width(), win.screen().size().height()]
            win.show_section(3)
            overview = win.followup
            desk = getattr(win, 'fulfillment', None)
            if desk:
                overview.layout_bridge.choose_group('all')
            with QSignalBlocker(overview.warehouse_filter):
                overview.start.clear()
                overview.end.clear()
                overview.search.clear()
                overview.warehouse_filter.setCurrentIndex(0)
            elapsed('无限日期查询', overview.query, lambda: settled(overview))
            report['orders'] = overview.count
            report['query_scope'] = overview.applied_request
            require(overview.count > 50, '合成档案覆盖至少两页')
            shot('01-履约总览' if desk else '01-原订单总览')
            if desk:
                require(not win.tracking_tabs.tabBar().drawBase(), '业务区页签关闭原生边框底线')
                if mode == 'workflows':
                    shot('18-业务区页签', win.tracking_tabs.tabBar())
            first = overview.records[0]
            overview.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
            elapsed('翻页', lambda: overview.turn(1), lambda: settled(overview) and overview.page == 1)
            overview.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
            require(len(overview.checked) == 2, '翻页保留两张仓单')
            overview.search.setText(first['store'])
            elapsed('筛选门店', overview.query, lambda: settled(overview) and overview.applied_request['search'] == first['store'])
            if desk:
                require(len(overview.checked) == 2 and '筛选外' in overview.selected_label.text(),
                        '门店筛选保留范围外勾选并提示')
            else:
                require(not overview.checked, '旧版筛选按原行为清空勾选')
            overview.search.clear()
            overview.select_page(False)
            def load_all():
                overview.query(reuse=True)
            elapsed('清除搜索', load_all, lambda: settled(overview) and overview.applied_request['search'] == '')

            if desk:
                elapsed('勾选当前全部筛选', overview.layout_bridge.select_all.click,
                        lambda: len(overview.checked) == overview.count)
                require(sum(h['warehouse'] == '河北仓' for h in overview.checked.values()) > 0
                        and sum(h['warehouse'] == '山东仓' for h in overview.checked.values()) > 0, '同一门店双仓单各自选择')
                overview.select_page(False)

            if viewport:
                layout = overview.layout_bridge
                require(layout.primary[-1].isVisible() and overview.table.height() >= 120,
                        '目标窗口的操作栏及主表可使用')
                report['actual_viewport'] = [round(win.width()*dpi), round(win.height()*dpi)]
                report['table_geometry'] = [layout.sections.width(), overview.table.width(), overview.table.height()]
                if mode == 'layout':
                    report['passed'] = True
                    return
            if mode == 'load':
                report['passed'] = True
                return

            detail_start = clock()
            def detail(dialog):
                if getattr(dialog, 'tabs', None) is None or getattr(dialog, 'selected', None) is None or 1 not in getattr(dialog, 'children_views', {}):
                    return False
                if not hasattr(dialog.children_views[1], 'view'):
                    return False
                report['queries']['首次订单详情'] = {'seconds': round(clock()-detail_start, 4)}
                shot('07-完整生命周期', dialog)
                lifecycle = dialog.children_views[1]
                if desk:
                    for index in (1, 2, 3):
                        lifecycle.view_picker.setCurrentIndex(index)
                        require(lifecycle.summary_model.rowCount() == 9 and
                                lifecycle.summary_model.rows[1][0:2] == ['正式签发', '已确认'],
                                '同一仓单的生命周期指标模式 ' + str(index))
                    shot('07b-环节货值与依据', dialog)
                return True
            inspect_modal(lambda: overview.open_comparison(overview.records[0]), '历史签发快照', detail)
            wait(lambda: settled(overview), '详情关闭后总览可用')
            if not desk or mode == 'load-detail':
                report['passed'] = True
                return

            overview.warehouse_filter.setCurrentText('河北仓')
            wait(lambda: settled(overview) and overview.applied_request['warehouse'] == '河北仓', '选定河北仓')
            desk.nav['return'].click()
            return_view = desk.current
            wait(lambda: settled(return_view), '进入主工作台门店回传')
            require(return_view is not overview and return_view.warehouse_filter.currentText() == '河北仓', '继承总览仓库')
            return_view.warehouse_filter.setCurrentText('山东仓')
            wait(lambda: settled(return_view), '环节局部筛选完成')
            require(overview.warehouse_filter.currentText() == '河北仓', '环节局部仓筛选未反向更新总览')
            overview.warehouse_filter.setCurrentIndex(0)
            desk.overview()
            wait(lambda: settled(overview), '返回总览恢复条件')
            bridge = overview.layout_bridge
            totals = {key: item.original for key, item in bridge.cards.values.items()}
            bridge.choose_group('backlog')
            overview.query(reuse=True)
            wait(lambda: settled(overview), '跨日积压分组')
            require(all(row['day'] < overview.applied_request['fulfillment_today'] and row['next'] for row in overview.records),
                    '跨日积压只取早于今日的未完成仓单')
            require(totals == {key: item.original for key, item in bridge.cards.values.items()},
                    '切换局部筛选不改变查询范围内的指标')
            bridge.choose_group('all')
            overview.query(reuse=True)
            wait(lambda: settled(overview), '恢复全部查询')
            require(len(desk.nav) == 7 and bridge.detail.tabs.count() == 3, '顶部七个环节及右侧三个详情页签')
            require(not bridge.detail.tabs.tabBar().drawBase(), '详情页签关闭原生边框底线')
            if bridge.detail.tabs.isVisible():
                shot('19-订单详情页签', bridge.detail.tabs.tabBar())
            require('分配' not in ' '.join(bridge.groups.item(i).text() for i in range(bridge.groups.count())),
                    '内部快捷筛选没有重复履约导航')
            for idx,name in enumerate(('12-业务摘要','13-生命周期','14-单据与依据')):
                bridge.detail.tabs.setCurrentIndex(idx)
                require(bridge.detail.head['number'] == overview.records[overview.table.currentRow()]['number'],
                        '详情与当前仓单关联')
                shot(name)
            bridge.detail.tabs.setCurrentIndex(0)
            from PySide6.QtWidgets import QLineEdit

            def apply_advanced(dialog):
                dates = dialog.findChildren(QLineEdit)
                dates[0].setText('2026-11-03')
                dates[1].setText('2026-11-04')
                next(b for b in dialog.findChildren(QPushButton) if b.text() == '应用').click()
                return True

            inspect_modal(bridge.query_bar.advanced, '高级筛选', apply_advanced)
            wait(lambda: settled(overview) and overview.applied_request['from'] == '2026-11-03'
                 and overview.applied_request['to'] == '2026-11-04', '高级日期范围准确生效')
            require(all('2026-11-03' <= h['day'] <= '2026-11-04' for h in overview.records),
                    '高级日期条件限制实际查询结果')
            bridge.query_bar.set_dates('', '')
            wait(lambda: settled(overview) and overview.applied_request['from'] == '', '取消日期范围可重新查全部')
            for code, filename in (('return', '02-门店回传'), ('operations', '03-运营签发'),
                                  ('jst', '04-库存分配'), ('payment', '05-付款采购'), ('receipt', '06-收货核对')):
                desk.switch(code)
                page = desk.current
                if code == 'jst':
                    page.timer.stop()
                    wait(lambda: page.data is not None and not page.reading, '读取分配日期范围和冻结结果')
                    require(page.batch_id is None, '业务日期范围不自动切换到分配批次')
                    require(page.desk_layout.batch_list.count() >= 1, '库存分配展示真实原批次')
                    if len(page.records) and page.table.topLevelItemCount():
                        page.table.setCurrentItem(page.table.topLevelItem(0))
                        page.select_visible()
                        chosen = set(page.chosen)
                        page.search.setText('找不到此样本')
                        require(page.chosen == chosen and '筛选外' in page.selection.text(),
                                '分配局部筛选保留原勾选及筛选外提示')
                        page.search.clear()
                        page.clear_selection()
                        group = page.table.topLevelItem(0)
                        group.setExpanded(True)
                        page.table.setCurrentItem(group.child(0))
                else:
                    wait(lambda: settled(page), '内嵌工作区 ' + code)
                    require(any(b.isVisible() for b in page.layout_bridge.primary), '环节主要操作可见 ' + code)
                shot(filename)
                if code != 'jst' and page.records:
                    page.select_page(False)
                    order = page.records[0]
                    page.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                    from lifecycle_io import TITLES
                    import_stage = '导入' + TITLES[code]
                    inspect_modal(page.primary_actions[0].click, '批量导入单据',
                                  lambda d: d.stage == code and len(d.scope) == 1 and
                                  (d.scope[0]['oid'], d.scope[0]['warehouse']) == (order['oid'], order['warehouse']))
                    page.select_page(False)

            desk.nav['history'].click()
            history = desk.current
            wait(lambda: settled(history), '独立已结束订单查询')
            require(history.view == 'history' and history.count > 0 and all(
                head['next'] is None for head in history.records), '已结束订单按已留存终态分组')
            require(history.layout_bridge.primary[0].text() == '查看完整生命周期', '历史主要操作为查看依据')
            shot('15-已结束订单')
            history.layout_bridge.choose_group('all')
            history.query(reuse=True)
            wait(lambda: settled(history) and history.count == report['orders'], '历史页面可查询全部仓单')
            desk.overview()
            wait(lambda: settled(overview), '返回总览')
            overview.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
            inspect_modal(overview.layout_bridge.open_maintenance, '订单维护', lambda dialog: (
                shot('08-订单维护', dialog) or True))
            overview.select_page(False)

            wait(lambda: win.home_tasks.data is not None, '首页真实分组就绪')
            win.show_section(0)
            for key in ('return', 'operations', 'payment', 'receipt', 'attention'):
                heads = win.home_tasks.data['groups'][key]
                if not heads:
                    continue
                win.home_tasks.open_group(key)
                page = desk.current
                wait(lambda: settled(page), '首页进入履约环节 ' + key)
                require(desk.stage == (None if key == 'attention' else key)
                        and {(h['oid'], h['warehouse']) for h in page.fixed_scope} == {(h['oid'], h['warehouse']) for h in heads},
                        '首页精确带入所列仓单 ' + key)
                win.show_section(0)
            batch = win.home_tasks.data['latest_batch']
            if batch:
                win.home_tasks.open_batch()
                page = desk.current
                page.timer.stop()
                wait(lambda: page.data is not None and not page.reading, '首页进入原分配批次')
                require(page.batch_id == batch['batch_id'], '首页保留准确的原分配批次编号')
                if page.table.topLevelItemCount():
                    store = page.table.topLevelItem(0)
                    store.setExpanded(True)
                    page.table.setCurrentItem(store.child(0))
                shot('17-原分配批次')
                page.clear_batch()
                wait(lambda: page.data is not None and not page.reading and page.batch_id is None, '明确返回日期查询模式')
                offered = next(page.desk_layout.batch_list.item(i) for i in range(page.desk_layout.batch_list.count())
                               if page.desk_layout.batch_list.item(i).data(Qt.ItemDataRole.UserRole) == batch['batch_id'])
                page.desk_layout.activate(offered)
                wait(lambda: page.data is not None and not page.reading and page.batch_id == batch['batch_id'],
                     '左栏进入指定原批次')
            from business_scenes import open_tracking
            open_tracking(win, pending=True, all_warehouses=True)
            wait(lambda: settled(overview) and overview.applied_request['status'] == '全部未完成', '恢复全部未完成查询')
            win.tracking_tabs.setCurrentIndex(1)
            require(win.tracking_tabs.currentWidget() is win.analytics, '原经营分析视图可访问')
            win.tracking_tabs.setCurrentIndex(2)
            require(win.tracking_tabs.currentWidget() is win.inventory, '原货盘结构视图可访问')
            win.tracking_tabs.setCurrentIndex(0)
            win.showMaximized()
            QTest.qWait(140)
            require(win.isMaximized() and overview.table.isVisible(), '最大化后履约工作台可用')
            shot('10-最大化')
            from daily_desk import Sections
            sections = overview.findChild(Sections, 'dailySectionsoverview')
            for side in ('left', 'right'):
                control = sections.buttons[side]
                if not control.isChecked():
                    control.click()
                control.click()
                require(sections.panes[side].isHidden() and side in desk.pref['overview']['hidden'],
                        '侧栏可收起并记录偏好 ' + side)
                control.click()
                require(not sections.panes[side].isHidden(), '侧栏可重新展开 ' + side)
            header = overview.table.horizontalHeader()
            header.resizeSection(1, 195)
            require(desk.pref['columns']['overview']['field_widths']['store'] == 195, '履约主表按字段记住列宽')
            initial_width = overview.table.width()
            for side in ('left', 'right'):
                if sections.buttons[side].isChecked():
                    sections.buttons[side].click()
            QTest.qWait(70)
            require(overview.table.width() > initial_width, '收起两栏后空间交给主表')
            shot('16-展开主表')
            win.showNormal()
            win.resize(1080, 740)
            QTest.qWait(110)
            require(win.height() >= 720 and overview.table.height() >= 175, '小窗口主表仍可见')
            require(all(b.isVisible() for b in overview.layout_bridge.primary), '小窗口固定操作栏可见')
            shot('09-小窗口')
            for code in ('return', 'operations', 'jst', 'payment', 'receipt'):
                desk.switch(code)
                page = desk.current
                if code == 'jst':
                    wait(lambda: page.data is not None and not page.reading, '小窗口分配查询完成')
                    buttons = (page.prepare_btn, page.continue_btn)
                else:
                    wait(lambda: settled(page), '小窗口查询完成 ' + code)
                    buttons = page.layout_bridge.primary
                require(page.table.height() >= 175 and any(b.isVisible() for b in buttons),
                        '小窗口环节列表及操作可见 ' + code)
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
            win.grab().save(str(out/'failed.png'))
        finally:
            timer.stop()
            report.update(window=[win.width(),win.height()], elapsed=round(clock()-started, 4),
                          peak_main_rss_mib=round(peak[0]/2**20, 2), peak_main_and_reader_rss_mib=round(peak[1]/2**20, 2), beats=len(beats))
            (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), 'utf-8')
            win.job_dirty = False
            win._discard_close = True
            win.close()
            QTimer.singleShot(200, lambda: app.exit(0 if report['passed'] else 1))

    QTimer.singleShot(180, run)
