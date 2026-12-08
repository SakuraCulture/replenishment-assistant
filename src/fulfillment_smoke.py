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
            win.resize(1366, 900)
            win.show_section(3)
            overview = win.followup
            desk = getattr(win, 'fulfillment', None)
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

            if mode == 'load':
                report['passed'] = True
                return

            detail_start = clock()
            def detail(dialog):
                if getattr(dialog, 'tabs', None) is None or getattr(dialog, 'selected', None) is None or 1 not in getattr(dialog, 'children_views', {}):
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
            overview.cards['待回传'].click()
            return_view = desk.current
            wait(lambda: settled(return_view), '进入主工作台门店回传')
            require(return_view is not overview and return_view.warehouse_filter.currentText() == '河北仓', '继承总览仓库')
            return_view.warehouse_filter.setCurrentText('山东仓')
            wait(lambda: settled(return_view), '环节局部筛选完成')
            require(overview.warehouse_filter.currentText() == '河北仓', '环节局部仓筛选未反向更新总览')
            overview.warehouse_filter.setCurrentIndex(0)
            desk.overview()
            wait(lambda: settled(overview), '返回总览恢复条件')
            for code, filename in (('return', '02-门店回传'), ('operations', '03-运营签发'),
                                  ('jst', '04-库存分配'), ('payment', '05-付款采购'), ('receipt', '06-收货核对')):
                desk.switch(code)
                page = desk.current
                if code == 'jst':
                    page.timer.stop()
                    wait(lambda: page.data is not None and not page.reading, '读取分配日期范围和冻结结果')
                    require(page.batch_id is None, '业务日期范围不自动切换到分配批次')
                    if len(page.records) and page.table.topLevelItemCount():
                        page.table.setCurrentItem(page.table.topLevelItem(0))
                        page.select_visible()
                        chosen = set(page.chosen)
                        page.search.setText('找不到此样本')
                        require(page.chosen == chosen and '筛选外' in page.selection.text(),
                                '分配局部筛选保留原勾选及筛选外提示')
                        page.search.clear()
                        page.clear_selection()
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
            require(desk.pref['columns']['overview']['widths']['1'] == 195, '履约主表记住列宽')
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
                    buttons = (page.all_btn, page.prepare_btn)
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
