"""Windows acceptance for store profiles and exact replenishment parity."""
from contextlib import closing
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from time import monotonic
import traceback
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QInputDialog, QPushButton, QTableView, QToolButton

from version_info import diagnostic


STORES = ('QA_A', 'QA_B')
WAREHOUSES = ('河北仓', '山东仓')
ACTOR = '档案实机验收'


def press(parent, caption):
    control = next((button for button in parent.findChildren(QPushButton)
                    if button.isVisible() and caption in (button.text(), button.accessibleName())), None)
    if control is not None:
        assert control.isEnabled(), caption
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        return
    for tool in parent.findChildren(QToolButton):
        menu = tool.menu()
        if tool.isVisible() and menu:
            menu.aboutToShow.emit()
            for action in menu.actions():
                if action.text() == caption:
                    assert action.isEnabled(), caption
                    action.trigger()
                    return
    raise AssertionError(caption)


def wait(predicate, what, seconds=45):
    until = monotonic() + seconds
    while not predicate():
        if monotonic() >= until:
            raise TimeoutError(what() if callable(what) else what)
        QTest.qWait(25)


def modal(app, action, name, handle):
    result = []
    deadline = monotonic() + 5

    def inspect():
        dialog = app.activeModalWidget()
        if dialog is None or dialog.objectName() != name:
            if monotonic() < deadline:
                QTimer.singleShot(25, inspect)
                return
            result.append(f'未出现预期对话框 {name}')
            if dialog is not None:
                dialog.reject()
            return
        try:
            handle(dialog)
            result.append(None)
        except Exception:
            result.append(traceback.format_exc())
            dialog.reject()

    QTimer.singleShot(30, inspect)
    action()
    assert result == [None], result


def shot(out, widget, name):
    assert widget.grab().save(str(out/(name+'.png'))), name


def json_file(out, name, value):
    (out/name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')


def make_directory(folder):
    from aoxiang_directory import atomic_json, directory_version
    items = [{'code': STORES[0], 'name': '合成门店'+STORES[0], 'source_rows': [2]},
             {'code': 'QA_PROFILE', 'name': '仅门店目录', 'source_rows': [3]}]
    atomic_json(folder/'aoxiang/store-directory.json', {
        'schema': 1, 'items': items, 'version': directory_version(items)})


def make_configs(win):
    from replenishment_plans import Repository
    from store_parameter_import import base
    configs = {}
    for index, code in enumerate(STORES):
        row = base()
        row['name'] = '合成门店'+code
        row['ui'].update(mode=2, amount='2000', primary=WAREHOUSES[index],
                         secondary=WAREHOUSES[1-index])
        configs[code] = row
    win.work_repository.save_stores(configs)
    return Repository(win.work_repository.path).save({
        'name': '原双仓预案', 'stores': [{'code': code, 'name': configs[code]['name']} for code in STORES],
        'config': base()['preset']['config'], 'parameter_fields': []})


def exercise_profiles(app, win, out, checks):
    from openpyxl import Workbook, load_workbook
    from store_profile_xlsx import CLEAR
    make_directory(win.work_repository.path.parent)
    press(win, '门店档案')
    page = win.store_profile_scene
    assert win.sections.currentWidget() is page and page.model.rowCount() == 0
    assert [row['code'] for row in page.snapshot['pending']] == [STORES[1]]

    def confirm_preview(action, count):
        modal(app, action, 'interactionReview',
              lambda d: press(d, f'确认保存 {count} 家有效变更'))

    with patch.object(QInputDialog, 'getText', return_value=(ACTOR, True)):
        confirm_preview(lambda: press(page, '批量初始化'), 2)
    assert page.model.rowCount() == 2
    assert page.snapshot['profiles'][STORES[0]]['target'] is None
    checks.append('原门店编码批量建档，目录外预案门店留在待核列表')

    def save_template(dialog, reference):
        dialog.inputs['name'].setText('MINI 参考')
        dialog.inputs['store_type'].setText('MINI')
        dialog.inputs['reference'].setText(str(reference))
        dialog.actor.setText(ACTOR)
        press(dialog, '保存模板')

    def template_dialog(dialog, reference, first):
        if not first:
            dialog.table.selectRow(0)
        modal(app, lambda: press(dialog, '新增参考模板' if first else '编辑所选模板'),
              'storeReferenceTemplateEditor', lambda d: save_template(d, reference))
        assert len(dialog.templates) == 1
        shot(out, dialog, '02-门店参考模板')
        dialog.accept()

    def revise_template(reference, first):
        modal(app, lambda: press(page, '门店模板管理'), 'storeReferenceTemplateList',
              lambda d: template_dialog(d, reference, first))

    def select_store(code):
        if hasattr(page, 'board'):
            page.board.clear()
            assert page.board.focus(code)
            model = page.board.model
            assert model.setData(model.index(model.keys.index(code), 0), Qt.CheckState.Checked,
                                 Qt.ItemDataRole.CheckStateRole)
        else:
            page.table.selectRow(next(i for i, item in enumerate(page.visible) if item['code'] == code))

    def edit_fields(dialog):
        for key, value in {'province': '河北省', 'city': '石家庄市', 'district': '示例区',
                           'store_type': '标准店'}.items():
            dialog.inputs[key].setText(value)
        dialog.inputs['status'].setCurrentText('营业中')
        dialog.inputs['template'].setCurrentIndex(1)
        dialog.actor.setText(ACTOR)
        press(dialog, '保存档案')

    revise_template(900, True)
    select_store(STORES[0])
    modal(app, lambda: press(page, '编辑门店档案'), 'storeProfileEditor', edit_fields)
    pinned = page.snapshot['profiles'][STORES[0]]
    assert (pinned['template']['reference'], pinned['target'], pinned['store_type']) == (900, None, '标准店')
    checks.append('模板参考值与单店未设目标独立，档案类型独立于模板适用类型')
    select_store(STORES[0])
    with patch.object(QInputDialog, 'getText', return_value=(ACTOR, True)):
        confirm_preview(lambda: press(page, '批量采用参考值'), 1)
    revise_template(750, False)
    pinned = page.snapshot['profiles'][STORES[0]]
    assert (pinned['template']['revision'], pinned['template']['reference'], pinned['target']) == (1, 900, 900)
    checks.append('明确采用参考值后保存，模板换版保留原引用和目标')
    select_store(STORES[0])

    def edit_batch(dialog):
        dialog.inputs['store_type'].setText('MINI')
        dialog.actor.setText(ACTOR)
        press(dialog, '核对差异')
        QTimer.singleShot(30, confirm_batch)

    def confirm_batch():
        dialog = app.activeModalWidget()
        if dialog is not None and dialog.objectName() == 'interactionReview':
            press(dialog, '确认保存 1 家有效变更')

    modal(app, lambda: press(page, '批量设置'), 'storeProfileBatchEditor', edit_batch)
    assert page.snapshot['profiles'][STORES[0]]['store_type'] == 'MINI'

    file = out/'门店维护输入.xlsx'
    with closing(Workbook()) as book:
        sheet = book.active
        sheet.title = '门店档案'
        sheet.append(('门店编码', '实际经营省份', '实际经营区县', '单店目标SKU数'))
        sheet.append((STORES[0], None, CLEAR, 0))
        sheet.append(('QA_PROFILE', '山东省', None, -1))
        book.save(file)

    def review(dialog):
        model = dialog.findChild(QTableView).model()
        assert ('示例区', '—', '可保存') in {tuple(row[3:6]) for row in model.rows}
        assert any(row[1] == 'QA_PROFILE' and '非负整数' in row[-1] for row in model.rows)
        shot(out, dialog, '03-批量导入差异')
        press(dialog, '确认保存 1 家有效变更')

    with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(file), 'Excel')), \
         patch.object(QInputDialog, 'getText', return_value=(ACTOR, True)):
        modal(app, lambda: press(page, '批量导入'), 'interactionReview', review)
    current = page.snapshot['profiles'][STORES[0]]
    assert (current['province'], current['district'], current['target']) == ('河北省', '', 0)
    assert page.snapshot['profiles']['QA_PROFILE']['province'] == ''
    history = page.repo.history(STORES[0])
    assert history[0]['before']['target'] == 900 and history[0]['after']['target'] == 0
    checks.append('Excel 界面核对原值、新值与异常，空白保留、明确清空、无效行独立提示')

    page.filters['province'].setCurrentIndex(page.filters['province'].findData('河北省'))
    page.filters['store_type'].setCurrentIndex(page.filters['store_type'].findData('MINI'))
    page.filters['target_min'].setText('0')
    page.filters['target_max'].setText('0')
    assert [row['code'] for row in page.visible] == [STORES[0]]
    shot(out, win, '01-门店档案组合筛选')
    listing = out/'筛选名单.xlsx'
    with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(listing), 'Excel')):
        press(page, '导出筛选名单')
    with closing(load_workbook(listing, read_only=True, data_only=True)) as book:
        assert book['门店清单']['A2'].value == STORES[0]
        filters = dict(book['筛选依据'].iter_rows(min_row=2, values_only=True))
        assert filters['经营省份'] == '河北省' and filters['命中门店数量'] == 1
    page.filters['target_min'].clear()
    page.filters['target_max'].clear()
    page.filters['province'].setCurrentIndex(0)
    page.filters['store_type'].setCurrentIndex(0)
    page.filters['unset'].setChecked(True)
    assert [row['code'] for row in page.visible] == ['QA_PROFILE']
    checks.append('组合筛选与目标未设置筛选，导出静态编码清单及条件')

    def confirm_pending(dialog):
        table = dialog.findChild(QTableView)
        assert table.model().rows[0][0] == STORES[1]
        shot(out, dialog, '04-目录外待核')
        table.selectRow(0)
        modal(app, lambda: press(dialog, '确认补档'), 'storeProfileEditor', finalize_pending)

    def finalize_pending(editor):
        assert editor.code.isReadOnly() and editor.code.text() == STORES[1]
        editor.actor.setText(ACTOR)
        press(editor, '保存档案')

    modal(app, lambda: press(page, '待核门店'), 'pendingStoreProfiles', confirm_pending)
    pending = page.snapshot['pending']
    assert len(pending) == 1 and pending[0]['code'] == STORES[1] and pending[0]['archived']
    assert STORES[1] in page.snapshot['profiles']
    checks.append('待核门店由作业员按原编码确认补档')




def exact_orders(results):
    from result_semantics import order_amount, order_quantity, orderable
    rows = []
    for store, result in results.items():
        for row in result['rows']:
            if orderable(row):
                rows.append((store, row['E'], row['AU'],
                             Decimal(str(order_quantity(row))), Decimal(str(order_amount(row)))))
    assert rows and {row[2] for row in rows} == set(WAREHOUSES), rows
    assert len({row[:3] for row in rows}) == len(rows)
    return {'rows': [[*row[:3], *[str(value.normalize()) for value in row[3:]]] for row in sorted(rows)],
            'quantity': str(sum(row[3] for row in rows).normalize()),
            'amount': str(sum(row[4] for row in rows).normalize())}


def seed_archive(win, *, change=False):
    if not any(button.accessibleName() == '门店档案' or button.text() == '门店档案'
               for button in win.findChildren(QPushButton)):
        return
    from store_profiles import Repository, missing, prepare
    repo = Repository(win.work_repository.path)
    if not change:
        make_directory(repo.path.parent)
        repo.commit(repo.initialize_plan(), ACTOR)
    snapshot = repo.snapshot()
    assert missing(snapshot['profiles'][STORES[0]]) and STORES[1] not in snapshot['profiles']
    assert [row['code'] for row in snapshot['pending']] == [STORES[1]]
    proposal = prepare(snapshot, [{'code': STORES[0], 'values': {
        'store_type': '标准店' if not change else 'MINI', 'target': 0 if not change else 777}}])
    saved, = repo.commit(proposal, ACTOR)
    assert saved['store_type'] == ('MINI' if change else '标准店')


def exercise_replenishment(app, win, out, fixture, phase, report):
    from input_adapter import digest
    import scheduled_replenishment as sr
    from scheduled_smoke import SyntheticPlatforms
    from warehouse_catalog import import_catalog

    report['input_sha256'] = {name: digest(fixture/name)
                              for name in ('sales.xlsx', *[code+'.xlsx' for code in STORES],
                                           *[wh+'.xlsx' for wh in WAREHOUSES])}
    manager = win.scheduled
    assert manager.owner
    repo = manager.repo
    restore = phase == 'resume'
    ready = []
    sales_calls = []
    when = datetime.combine(sr.stamp().date(), time(6, 29), sr.TZ)
    clock = [when if not restore else when+timedelta(minutes=2)]
    repo.clock = manager.dispatch.clock = manager.dispatch.plans.clock = lambda: clock[0]

    if not restore:
        plan = make_configs(win)
        for wh in WAREHOUSES:
            catalog = import_catalog(fixture/(wh+'.xlsx'), wh)
            win.catalog_repository.save(catalog)
            win.current_warehouse_adopted(catalog)
        route_settings = win.work_repository.stores()
        seed_archive(win)
        assert win.work_repository.stores() == route_settings
        press(win, '日常补货')
        win.sales.add_paths([str(fixture/'sales.xlsx')])
        win.start_load()
        wait(lambda: win.worker is None, '人工读取资料')
        assert win.loaded and set(win.loaded['stores']) == set(STORES)
        win.navigate(1)
        assert win.calculate_btn.isEnabled(), [win.selected_settings(code) for code in STORES]
        QTest.mouseClick(win.calculate_btn, Qt.MouseButton.LeftButton)
        wait(lambda: win.worker is None and set(win.results) == set(STORES), '人工补货计算')
        assert all(row['state'] == '已完成' for row in win.states.values()), win.states
        report['manual'] = exact_orders(win.results)
        report['inputs'] = {code: {'route': win.selected_settings(code)['supply_route'],
                                   'budget': win.selected_settings(code)['budget'],
                                   'parameters': win.selected_settings(code)['parameter_config']}
                            for code in STORES}
        day = win.job_day
        win.work_repository.save_job(day, win.snapshot())
        held = win.work_repository.get_job(day)
        assert exact_orders(held['payload']['results']) == report['manual']
        win.navigate(3)
        shot(out, win, '05-手动双仓核对')
        win.job_dirty = False
        repo.ensure()
        schedule = repo.save_schedule({
            'name': '双仓定时回归', 'plan_id': plan['id'], 'stores': plan['stores'],
            'kind': 'once', 'date': when.date().isoformat(), 'time': '06:30',
            'enabled': True, 'reuse_verified_bindings': True, 'workers': 1,
            'catalog_source': 'default'})
        wait(lambda: not manager.reader, '定时工作台完成当前读取')
        report['checks'].append('实际双仓手动页面计算，逐 SKU 结果可保存并从原草稿回读')
    else:
        previous = json.loads((out/'prepare.json').read_text(encoding='utf-8'))
        assert previous['passed'] and previous['pid'] != os.getpid()
        run = repo.get(previous['run_id'])
        assert run['state'] == 'PAUSED', run
        assert exact_orders(win.work_repository.get_job(run['day'])['payload']['results']) == previous['manual']
        seed_archive(win, change=True)

    class Backend(SyntheticPlatforms):
        def __init__(self, cancel):
            from warehouse_catalog import Repository
            catalogs = Repository(win.work_repository.path.parent).catalogs()
            files = [{'file': str(fixture/(code+'.xlsx')), 'warehouse_code': code,
                      'sha256': report['input_sha256'][code+'.xlsx']} for code in STORES]
            super().__init__(repo, catalogs, {'files': files}, cancel, {'calls': []})
            read_status = self.catalog_owner.read_status
            self.catalog_owner.read_status = lambda **options: read_status()

        def sales(self, runner, basis):
            sales_calls.append(runner.rid)
            return super().sales(runner, basis)

        def commit_sample(self):
            # Single worker and a full synthetic system commit after the first saved store.
            rid = manager.running_id
            if not restore and rid:
                saved = [item['code'] for item in repo.get(rid)['stores'] if item['state']=='READY']
                if saved:
                    ready[:] = saved
            limit = 16*1024**3
            return {'commit_limit_bytes': limit, 'commit_total_bytes': limit if ready else 0}

    manager.platform = Backend
    if not restore:
        clock[0] = when+timedelta(minutes=1)
        assert repo.register_due() == 1
        manager.poll()
        wait(lambda: bool(repo.list()['items']), lambda: manager.status.text(), 60)
        run = repo.list()['items'][0]
        rid = run['id']
        assert run['trigger'] == 'timer' and run['schedule']['id'] == schedule['id']
        wait(lambda: ready and any(item['state']=='WAITING_MEMORY' for item in repo.get(rid)['stores']),
             lambda: repo.get(rid)['message'], 90)
        manager.pause(rid)
        wait(lambda: manager.worker is None and repo.get(rid)['state']=='PAUSED',
             lambda: repo.get(rid)['message'])
        assert ready == [STORES[0]] and sales_calls == [rid], (ready, sales_calls)
        report.update(run_id=rid, first_store=ready[0], digests=repo.digests(rid),
                      manual_job_day=day, sales_calls=sales_calls,
                      schedule_stores=repo.get(rid)['schedule']['stores'])
        report['checks'].append('按原安排自动触发，首店已保存后安全暂停，原运行和依据落库')
    else:
        rid = run['id']
        wait(lambda: not manager.reader, '恢复时等待运行记录读取')
        manager.open_history()
        dialog = manager.dialog
        dialog.tabs.setCurrentIndex(1)
        wait(lambda: not dialog.worker and any(item['id']==rid for item in dialog.records),
             '查找原暂停记录')
        dialog.runs.selectRow(next(i for i, item in enumerate(dialog.records) if item['id']==rid))
        dialog.select()
        shot(out, dialog, '06-原定时任务续跑前')
        QTest.mouseClick(dialog.run_actions['继续原任务'], Qt.MouseButton.LeftButton)
        wait(lambda: manager.worker is None and repo.get(rid)['state']=='COMPLETE',
             lambda: repo.get(rid)['message'], 90)
        assert not sales_calls and len(repo.list()['items']) == 1
        digests = repo.digests(rid)
        for key in ('basis', 'sales', 'result:'+previous['first_store']):
            assert digests[key] == previous['digests'][key], key
        report.update(run_id=rid, schedule_stores=repo.get(rid)['schedule']['stores'],
                      scheduled=exact_orders({code: repo.value(rid, 'result:'+code) for code in STORES}),
                      digests=digests, sales_calls=sales_calls)
        dialog.refresh()
        wait(lambda: not dialog.worker, '读取定时续跑后结果')
        shot(out, dialog, '07-原定时任务续跑完成')
        dialog.accept()
        report['checks'].append('新进程点击继续原任务，依据与已完成店摘要一致，沿用原取数完成第二店')


def start_smoke(app, win, args):
    out, phase = Path(args[0]).resolve(), args[1]
    marker = json.loads((out/'synthetic.json').read_text(encoding='utf-8'))
    if (marker != {'synthetic': True, 'live_platform': False, 'case': 'store-profile-windows'}
            or Path(app.data_root).resolve() != out/'settings'
            or Path(os.environ['LOCALAPPDATA']).resolve() != out/'local'):
        raise ValueError('门店档案验收需要隔离合成资料目录')

    def run():
        result = {**diagnostic(), 'pid': os.getpid(), 'frozen': bool(getattr(sys, 'frozen', False)),
                  'phase': phase, 'passed': False, 'checks': []}
        try:
            win.jst_generator.timer.stop()
            win.aoxiang_workflows.timer.stop()
            win.timed_workbench.timer.stop()
            manager = win.scheduled
            manager.timer.stop()
            manager.trigger_stop.set()
            if manager.trigger_thread:
                manager.trigger_thread.join(5)
                assert not manager.trigger_thread.is_alive()
            wait(lambda: not manager.reader and not getattr(win, 'archive_query_pending', False), '等待启动读取')
            if phase == 'profiles':
                make_configs(win)
                exercise_profiles(app, win, out, result['checks'])
            elif phase in ('prepare', 'resume'):
                exercise_replenishment(app, win, out, Path(args[2]).resolve(), phase, result)
            else:
                raise ValueError('未知门店档案验收阶段')
            result['passed'] = True
        except Exception:
            result['error'] = traceback.format_exc()
            shot(out, app.activeModalWidget() or win, '失败-'+phase)
        finally:
            json_file(out, phase+'.json', result)
            win.job_dirty = False
            win._discard_close = True
            win.close()
            QTimer.singleShot(550, lambda: app.exit(0 if result['passed'] else 1))

    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(350, run)
