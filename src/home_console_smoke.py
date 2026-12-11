"""Native Windows console acceptance. Requires isolated synthetic business evidence."""
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import time
import traceback

from PySide6.QtCore import QPoint, QRect, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QLabel, QMainWindow, QPushButton, QToolButton

from version_info import diagnostic


def start_smoke(app, win, args):
    out = Path(args[0]).resolve()
    if not json.loads((out / 'synthetic.json').read_text('utf-8')).get('synthetic'):
        raise ValueError('首页验收须使用隔离的合成资料')
    if Path(app.data_root).resolve() != (out / 'settings').resolve():
        raise ValueError('首页验收目录与应用资料目录不一致')
    name = args[1]
    initial = time.monotonic()
    app.setQuitOnLastWindowClosed(False)
    report = {'passed': False, 'synthetic': True, 'live_platform': False, **diagnostic(),
              'dpi': win.devicePixelRatioF(), 'checks': [], 'geometry': []}

    def require(condition, message):
        if not condition:
            raise AssertionError(message)
        report['checks'].append(message)

    def wait(predicate, seconds=16):
        end = time.monotonic() + seconds
        while not predicate() and time.monotonic() < end:
            QTest.qWait(15)
        if not predicate():
            raise TimeoutError('Windows 界面读取等待超时')

    def modal(button, title, *, scope=None):
        seen = []
        start = time.monotonic()
        previous = {w for w in app.topLevelWidgets() if w.isVisible()}
        pulse = QTimer(win)
        pulse.setInterval(30)

        def inspect():
            dialogs = [w for w in app.topLevelWidgets()
                       if w not in previous and w.isVisible() and isinstance(w, (QDialog, QMainWindow))]
            for dialog in dialogs:
                if title not in dialog.windowTitle():
                    if time.monotonic() - start > 3:
                        dialog.close()
                    continue
                if scope is not None:
                    if scope == 'batch':
                        seen.append(getattr(dialog.panel, 'batch_id', None))
                    else:
                        from lifecycle_home_ui import LifecycleWidget
                        panel = getattr(dialog, 'panel', None) or dialog.findChild(LifecycleWidget)
                        if getattr(panel, 'applied_request', None) is None or panel.reader.active:
                            if time.monotonic() - start >= 8:
                                seen.append((panel.fixed_scope, None))
                                dialog.close()
                            continue
                        keys = {(row['oid'], row['warehouse']) for row in panel.records}
                        seen.append((panel.fixed_scope, keys))
                else:
                    seen.append(dialog.windowTitle())
                dialog.close()

        pulse.timeout.connect(inspect)
        pulse.start()
        try:
            button.click()
            if not seen:
                wait(lambda: bool(seen), 6)
        finally:
            pulse.stop()
        return seen[0]

    def capture(label, width=None, height=None):
        console = win.home_console
        if width is None:
            win.showMaximized()
        else:
            win.showNormal()
            win.resize(width, height)
        QTest.qWait(140)
        console.verticalScrollBar().setValue(0)
        QTest.qWait(20)
        board = console.decisions
        require(all(control.width() >= control.fontMetrics().horizontalAdvance(control.text())
                    for control in board.filters.values()), f'{label} 业务待办四种状态完整显示')
        require(all(win.rect().contains(QRect(cell.mapTo(win, QPoint()), cell.size()))
                    for cell in win.browser_status.findChildren(QToolButton)),
                f'{label} 底栏状态及修复入口均在窗口内')
        require(console.horizontalScrollBar().maximum() == 0, f'{label} 首页无需横向滚动')
        view = console.viewport()
        for card, _, _ in console.kpis.values():
            bounds = QRect(card.mapTo(view, QPoint()), card.size())
            if bounds.left() < 0 or bounds.right() >= view.width():
                raise AssertionError(f'{label} 指标卡超出主体窗口 · {bounds}, {view.size()}')
        report['checks'].append(f'{label} 指标卡完整显示')
        nav = win.navigation
        require(all(entry.icon().isNull() and entry.text() == entry.accessibleName()
                    for entry in nav.buttons.values()), f'{label} 侧栏只显示完整入口名称')
        require(all(entry.width() >= entry.sizeHint().width() for entry in nav.buttons.values() if entry.isVisible()),
                f'{label} 侧栏名称宽度充足')
        report['geometry'].append({'mode': label, 'requested': [width,height] if width else 'maximized',
                                   'logical': [win.width(),win.height()], 'viewport': [view.width(),view.height()],
                                   'navigation': win.navigation.width(), 'todo_columns': len(board.filters),
                                   'vertical_scroll_limit': console.verticalScrollBar().maximum()})
        require(win.grab().save(str(out / (name + '-' + label + '.png'))), f'已截取 {label} 原生主窗口')

    def run():
        try:
            task = win.home_tasks
            console = win.home_console
            nav = win.navigation
            if name == 'reopen':
                require(nav.collapsed and 'planning' in nav.closed, '退出重进保持紧凑导航及已折叠分组')
                require(nav.buttons['daily'].text() == '日常补货' and nav.buttons['daily'].icon().isNull(),
                        '重启后紧凑导航仍显示完整入口名称')
                report['passed'] = True
                return
            if nav.collapsed:
                nav.collapse.click()
            if 'planning' in nav.closed:
                nav.groups['planning'][0].click()
            wait(lambda: task.data is not None and console.value_reader is None and console.meta_updated is not None)
            report['ready_seconds_after_display'] = round(time.monotonic() - initial, 3)
            wait(lambda: bool(win.scheduled.schedules))
            console.refresh_live()
            from business_flow import read_home
            from home_console_data import signed_value
            data = read_home(win.work_repository.path, out / 'comparison.sqlite3')
            require(data == task.data, '待办结果与原仓单投影逐单一致')
            report['counts'] = {key: len(rows) for key, rows in data['groups'].items()}
            report['counts'].update(unfinished=len(data['unfinished']), total=data['total'])
            require(report['counts']['attention'] > 0 and len(data['unfinished']) < sum(report['counts'][k] for k in task.TITLES),
                    '需重新核对的仓单与环节待办重叠，未完成单独统计')
            business_day = win.job_day
            heads = data['signed'][business_day]
            total, missing = signed_value(win.work_repository.path, heads)
            from warehouse_execution import get_order
            from normal_orders import read_repository
            repository = read_repository(win.work_repository.path)
            expected_amount = sum(Decimal(str(get_order(repository, head)['payload']['result']['summary']['amount'])) for head in heads)
            require(not missing and total == expected_amount > 0 and console.kpis['amount'][1].text() == f'¥{total:,.2f}',
                    '签发货值与两张原分仓归档数量按同一冻结汇总对证')
            require(console.kpis['stockout'][1].text() == '50.0%' and '+50.0 个百分点' in console.monitor['stockout'].text(),
                    '缺货率及与上一份日报差值来自实际发布的合成快照')
            dates = [r['at'] for r in console.plans.rows[0]]
            require(all(dates) and dates == sorted(dates) and any('合成工作日补货' in r['title'] for r in console.plans.rows[0]),
                    '现有定时工作台与聚水潭日程保留北京时间并排序')
            require(any(r['title'] == '平台受理待核' for r in console.exceptions.rows[0]), '异常中心读取已有采购待核记录')
            require(win.history_reader.generation == 0, '打开首页无决策复查全量归档查询')
            capture('常规', 1366, 880)
            console.readiness_btn.click()
            from production_readiness import PARTIAL, READY
            from production_readiness_ui import Readiness
            readiness = win.findChild(Readiness)
            wait(lambda: bool(readiness and readiness.rows) or bool(readiness and not readiness.busy))
            states = {row.name: row.state for row in readiness.rows}
            require(states and len(states) >= 14, f'生产就绪检查返回所需范围 · {readiness.summary.text()}')
            require(states['本地业务库'] == READY and states['翱象'] == PARTIAL,
                    '无在线会话时隔离的本地数据库仍可作业')
            require(readiness.action.isVisible() and readiness.action.isEnabled(), '未就绪项可以定位现有修复入口')
            if list(win.work_repository.path.parent.glob('workbench.before-*.sqlite3')):
                require(states['已有备份'] == READY, '已找到账套升级备份且可以独立读取')
            require(readiness.grab().save(str(out / (name + '-生产就绪检查.png'))), '已截取生产就绪检查原生窗口')
            readiness.reject()
            require(not readiness.isVisible(), '收起就绪检查后仍可继续作业')
            names = [decision.title for decision in console.decisions.decisions.values()]
            if names:
                board = console.decisions
                board.search.setText('验收无匹配待办')
                require(not board.more.isVisible() and all(button.text().endswith(' 0') for button in board.filters.values()),
                        '搜索只影响展示，各分类命中数随关键词变化')
                board.search.clear()
            job_panel = console.jobs.parentWidget()
            more = console.jobs.more_button
            refresh_jobs = next(b for b in job_panel.findChildren(QPushButton) if b.text() == '重新检查后台')
            grid = console.job_actions
            first, second, third, fourth = grid.widgets
            require(grid.columns == 2 and first.x() == third.x() and second.x() == fourth.x()
                    and first.width() == third.width() and second.width() == fourth.width()
                    and abs(first.width() - second.width()) <= 1
                    and first.y() == second.y() and third.y() == fourth.y(),
                    '后台作业入口等宽排列为两列两行')
            if len(console.jobs.rows[0]) > console.jobs.limit:
                require(more.isVisible() and more.y() < refresh_jobs.y() < console.jobs.y()
                        and more.x() == refresh_jobs.x() and more.width() == refresh_jobs.width(),
                        '全部记录与后台检查入口在任务列表上方等宽对齐')
                require(bool(modal(more, '后台作业中心')), '查看全部打开统一后台作业中心')
            console.ensureWidgetVisible(grid)
            QTest.qWait(20)
            require(job_panel.grab().save(str(out / (name + '-后台作业中心.png'))), '已截取后台作业中心')
            if name == 'normal':
                win.loaded = {'intake': {}, 'test_ready_workbench': True}
                original_loaded = win.loaded
                snapshot = win.snapshot()
                win.show_section(1)
                win.navigate(0)
                nav.buttons['home'].click()
                nav.buttons['daily'].click()
                require(win.loaded is original_loaded and win.snapshot() == snapshot, '往返首页保留当前已加载补货作业')
                win.loaded = None
                nav.buttons['tracking'].click()
                wait(lambda: getattr(win.followup, 'applied_request', None) is not None)
                filters = win.followup
                filters.search.setText('按当前页面保留的独立条件')
                filters.warehouse_filter.setCurrentText('山东仓')
                nav.buttons['analytics'].click()
                require(win.tracking_tabs.currentIndex() == 1 and nav.active == 'analytics', '经营分析打开原经营分析子页')
                nav.buttons['tracking'].click()
                require(win.tracking_tabs.currentIndex() == 0 and nav.active == 'tracking', '订单跟踪返回原流程页')
                filters_before = (filters.search.text(), filters.warehouse_filter.currentText())
                analytics = win.analytics
                nav.buttons['analytics'].click()
                analytics.start.setText('2026-11-01')
                analytics.end.setText(win.job_day)
                analytics.query_btn.click()
                wait(lambda: analytics.report is not None and analytics.worker is None)
                require('fulfilment' in console.monitor_snapshots, '经营分析正式查询为首页提供六阶段摘要')
                console.fulfilment_metric.setCurrentIndex(2)
                require('签发' in console.monitor['fulfilment'].text(), '首页可切换显示正式漏斗货值')
                console.open_monitor('inventory')
                inventory = win.inventory
                inventory.start.setText(win.job_day)
                inventory.end.setText(win.job_day)
                inventory.stores.setText('S000')
                inventory.query_btn.click()
                wait(lambda: inventory.report is not None and inventory.worker is None)
                require('stock' in console.monitor_snapshots.get('inventory', {}), '货盘正式查询为首页提供现货货值')
                win.followup.search.setText(filters_before[0])
                win.followup.warehouse_filter.setCurrentText(filters_before[1])
                nav.buttons['home'].click()
                for stage in task.TITLES:
                    expected = task.data['groups'][stage]
                    require(bool(expected), '合成资料覆盖 ' + task.TITLES[stage])
                    prefix = '需重新核对' if stage == 'attention' else {
                        'return':'回传处理', 'operations':'运营签发', 'payment':'付款核对', 'receipt':'收货核对'}[stage]
                    selected, shown = modal(task.buttons[stage], prefix, scope='heads')
                    check_keys = {(row['oid'], row['warehouse']) for row in expected}
                    require(selected == expected and shown == check_keys, task.TITLES[stage] + ' 原环节查询返回同一组仓单')
                    wait(lambda: not task.busy)
                require((filters.search.text(), filters.warehouse_filter.currentText()) == filters_before, '首页按卡片操作后总览筛选保持原值')
                require(modal(task.batch_btn, '聚水潭导入单', scope='batch') == data['latest_batch']['batch_id'],
                        '最近未完成分配入口精确带入原批次编号')
                wait(lambda: not task.busy)
                selected, shown = modal(task.unfinished_btn, '全部未完成', scope='heads')
                require(selected == data['unfinished'] and shown == {(r['oid'], r['warehouse']) for r in selected},
                        '全部未完成入口查询返回原仓单范围')
                wait(lambda: not task.busy)
                for route, title in (('policy','政策'), ('opening','开业'), ('material','物料'),
                                     ('ai','AI 协助'), ('playbooks','AI 常用业务'), ('exports','导出设'), ('maintenance','数据与任务维护'),
                                     ('timed','定时工作台')):
                    require(bool(modal(nav.buttons[route], title)), '原入口可打开 ' + title)
                require(nav.buttons['help'].menu() is not None and len(nav.buttons['help'].menu().actions()) > 4, '导航保留原显示和帮助菜单')
                schedule = next(b for b in console.plans.findChildren(QPushButton)
                                if '合成工作日补货' in b.accessibleName() and not b.isHidden())
                require(bool(modal(schedule, '定时工作台')), '计划日程查看入口打开原定时工作台')
                ax = next(b for b in console.exceptions.findChildren(QPushButton)
                          if '平台受理待核' in b.accessibleName() and not b.isHidden())
                require(bool(modal(ax, '翱象批次作业')), '异常中心打开原翱象作业')
                footer = win.browser_status
                footer.set_state('山东仓', 'CONNECTED')
                require('待核验' in footer.labels['山东仓'].text(), '浏览器传输连接单独显示，业务登录仍待核验')
                nav.buttons['decisions'].click()
                require(win.sections.currentIndex() == 2 and nav.active == 'decisions', '决策复查打开原归档页')
                nav.buttons['parameters'].click()
                require(win.sections.currentIndex() == 4 and nav.active == 'parameters', '参数设置打开原参数页')
                nav.buttons['stores'].click()
                require(nav.active == 'stores' and win.sections.currentWidget() is win.store_profile_scene, '门店档案打开原档案页')
                nav.buttons['stockout'].click()
                require(nav.active == 'stockout' and win.stockout_hub.page is not None, '缺货率治理打开原缺货率工作页')
                child = win.stockout
                wait(lambda: child.worker is None and not child.queued)
                child.page.sku.setText('QA-保留商品筛选')
                child.page.exclude_stopped.setChecked(False)
                nav.buttons['home'].click()
                nav.buttons['stockout'].click()
                require(child.page.sku.text() == 'QA-保留商品筛选' and not child.page.exclude_stopped.isChecked(),
                        '全局导航往返缺货率保留日期和筛选输入')
                nav.buttons['home'].click()

                # Timers that belong to executors are not part of the refresh benchmark.
                # The business tables and scheduler registration are compared before/after.
                def facts():
                    from work_repository import read_connection
                    with closing(read_connection(win.work_repository.path)) as db:
                        return [tuple(db.execute(sql).fetchall()) for sql in (
                            'SELECT oid,day,current FROM normal_orders ORDER BY oid',
                            'SELECT oid,revision,warehouse,stage,version FROM lifecycle_versions ORDER BY rowid')]
                before = facts()
                generation = task.reader.generation
                tick = QTimer(win)
                tick.setInterval(15)
                beats = []
                tick.timeout.connect(lambda: beats.append(time.monotonic()))
                tick.start()
                start = time.monotonic()
                console.refresh_btn.click()
                console.refresh()
                wait(lambda: not task.busy and console.summary_reader is None and console.value_reader is None)
                report['warm_refresh_seconds'] = round(time.monotonic() - start, 3)
                report['ui_max_timer_gap_ms'] = round(max([b-a for a,b in zip(beats, beats[1:])] or [0])*1000, 1)
                report['ui_timer_ticks'] = len(beats)
                tick.stop()
                require(facts() == before and task.reader.generation == generation + 1,
                        '连续刷新合并成一次后台读取，原签发和生命周期事实保持不变')
            nav.groups['planning'][0].click()
            require('planning' in nav.closed and not nav.groups['planning'][1].isVisible(), '业务分组可以在导航内独立折叠')
            nav.collapse.click()
            require(nav.collapsed and nav.buttons['daily'].isVisible() and nav.buttons['daily'].text() == '日常补货',
                    '紧凑导航保留原入口和文字')
            capture('窄窗纯文字', 1080, 740)
            nav.collapse.click()
            nav.groups['planning'][0].click()
            capture('最大化')
            if name == 'hidpi':
                from display_settings import apply
                apply({'font': 12, 'density': 'roomy'})
                capture('大字缩放', 1280, 850)
                apply({'font': 10, 'density': 'standard'})
            if name == 'normal':
                nav.groups['planning'][0].click()
                nav.collapse.click()
            if getattr(win, 'archive_query_pending', False):
                wait(lambda: not win.archive_query_pending)
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
            win.grab().save(str(out / (name + '-failure.png')))
        finally:
            def save_report():
                (out / (name + '-report.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            save_report()
            win.job_dirty = False
            win._discard_close = True
            from application_runtime import current
            from application_exit import running_threads, retained_sessions
            runtime = current()
            deadline = time.monotonic() + 25
            def drained():
                busy = win.isVisible() or running_threads(runtime) or retained_sessions(runtime)
                if busy and time.monotonic() < deadline:
                    QTimer.singleShot(50, drained)
                    return
                if busy:
                    report.update(passed=False, error='退出仍在等待后台作业安全结束')
                    save_report()
                app.exit(0 if report['passed'] else 1)
            win.close()
            QTimer.singleShot(0, drained)

    QTimer.singleShot(350, run)
