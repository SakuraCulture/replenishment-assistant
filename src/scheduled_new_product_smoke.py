"""Native Windows acceptance for schedule-specific first-fill sources."""
from datetime import datetime, time
import json
import os
from pathlib import Path
import sys
import time as elapsed
import traceback
from unittest.mock import patch

from PySide6.QtCore import QDate, QTime, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QPushButton

import new_product_focus
from new_product_sources import STATIC, DYNAMIC
import replenishment_plans
from result_semantics import order_quantity
from scheduled_smoke import SyntheticPlatforms
import scheduled_replenishment as sr
from version_info import diagnostic
import warehouse_catalog as wc
import work_repository as wr


SD, HB = '山东仓', '河北仓'
MIXED = {SD: STATIC, HB: DYNAMIC}
BOTH_STATIC = {SD: STATIC, HB: STATIC}
OTHER_MODES = {SD: DYNAMIC, HB: STATIC}
STORES = ('NS01', 'NS02')


def start_smoke(app, win, args):
    root, phase = Path(args[0]).resolve(), args[1]
    if (phase not in ('prepare', 'resume') or Path(app.data_root).resolve() != root/'settings'
            or win.work_repository.path.resolve() != root/'settings/workbench.sqlite3'
            or json.loads((root/'synthetic.json').read_text('utf8')) != {'synthetic':True,'live_platform':False}
            or os.environ.get('REPLENISHMENT_SCHEDULE_SOURCE_QA') != 'isolated-r32'):
        raise ValueError('定时新品验收需要隔离合成目录')

    inputs = root/'inputs'
    evidence = root/'evidence'
    evidence.mkdir(exist_ok=True)
    manifest = json.loads((inputs/'manifest.json').read_text('utf8'))
    day = QDate.fromString(manifest['day'], 'yyyy-MM-dd')
    if not day.isValid() or day.toString('yyyy-MM-dd') != wr.today():
        raise ValueError('定时验收样本必须对应当日')
    report = {'phase':phase, 'pid':os.getpid(), 'frozen_exe':bool(getattr(sys, 'frozen', False)),
              'checks':[], 'screenshots':[], 'calculations':{}, 'sales_requests':[], **diagnostic()}
    m = win.scheduled
    base_day = sr.stamp().date()
    clock = {'at': time(6, 0) if phase == 'prepare' else time(6, 31)}
    m.repo.clock = lambda: datetime.combine(base_day, clock['at'], sr.TZ)
    bindings = {'calls':[]}
    modals = {'seen':[], 'error':None, 'done':False}
    focus = new_product_focus.Repository(root/'settings')
    catalog = wc.Repository(root/'settings')

    class Backend(SyntheticPlatforms):
        def __init__(self, cancel):
            super().__init__(m.repo, catalog.catalogs(), manifest, cancel, bindings)
            self.run_id = None

        def sales(self, runner, basis):
            self.run_id = runner.rid
            report['sales_requests'].append(self.run_id)
            return super().sales(runner, basis)

        def commit_sample(self):
            held = (phase == 'prepare' and self.run_id
                    and any(s['state'] == 'READY' for s in m.repo.get(self.run_id)['stores']))
            limit = 16 * 1024**3
            return {'commit_limit_bytes':limit, 'commit_total_bytes':limit if held else 0}

    m.platform = Backend

    def check(condition, message):
        if not condition:
            raise AssertionError(message)
        report['checks'].append(message)

    def write(name, value):
        (evidence/name).write_text(json.dumps(value, ensure_ascii=False, indent=2), 'utf8')

    def shot(widget, name):
        file = phase+'-'+name+'.png'
        widget.repaint()
        if not widget.grab().save(str(evidence/file)):
            raise OSError(file)
        report['screenshots'].append(file)

    def button(parent, name):
        return next(b for b in parent.findChildren(QPushButton) if b.isVisible() and b.text() == name)

    def click(widget):
        if not widget.isVisible() or not widget.isEnabled():
            raise AssertionError('入口不可操作：'+widget.text())
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def wait(condition, description):
        deadline = elapsed.monotonic() + 80
        while not condition():
            if modals['error']:
                raise RuntimeError(modals['error'])
            if elapsed.monotonic() >= deadline:
                raise TimeoutError(description+' · '+m.status.text())
            app.processEvents()
            elapsed.sleep(.02)
        if modals['error']:
            raise RuntimeError(modals['error'])

    def handle_modal():
        if modals['done']:
            return
        QTimer.singleShot(60, handle_modal)
        dialog = app.activeModalWidget()
        if dialog is None or dialog in modals['seen']:
            return
        try:
            if dialog.objectName() == 'focusMapping':
                modals['seen'].append(dialog)
                click(button(dialog, '读取并预览'))
            elif dialog.objectName() == 'focusConfirm':
                modals['seen'].append(dialog)
                click(button(dialog, '确认采用静态清单'))
            elif isinstance(dialog, QMessageBox):
                modals['seen'].append(dialog)
                if dialog.windowTitle() == '确认更新并保存仓资料':
                    click(dialog.button(QMessageBox.StandardButton.Yes))
                else:
                    raise ValueError(dialog.windowTitle()+' · '+dialog.text())
        except Exception:
            modals['error'] = traceback.format_exc()
            dialog.reject()

    def import_focus(version):
        name = f'运营清单V{version}'
        click(win.top_nav[1])
        click(win.nav[0])
        with patch('import_ui.choose', return_value=[str(inputs/(name+'.xlsx'))]):
            click(win.focus_import_btn)
        wait(lambda: win.offered_focus and win.offered_focus['name'] == name and not win.worker, '导入静态清单')
        return focus.load()['revision']

    def open_schedule():
        click(win.top_nav[0])
        click(button(win, '定时补货'))
        wait(lambda: m.dialog and hasattr(m.dialog, 'ss') and not m.dialog.worker, '打开定时安排')
        return m.dialog

    def edit_schedule(dialog, name, modes, when, *, existing=False):
        dialog.tabs.setCurrentIndex(0)
        if existing:
            dialog.arrangements.selectRow(next(i for i, row in enumerate(dialog.ss) if row['name'] == name))
            click(button(dialog, '编辑所选安排'))
        else:
            click(button(dialog, '新增安排'))
        editor = dialog.editor
        editor.name.setText(name)
        editor.clock.setTime(QTime.fromString(when, 'HH:mm'))
        for check_box in editor.days:
            check_box.setChecked(True)
        editor.workers.setValue(1)
        editor.catalog_source.setCurrentIndex(editor.catalog_source.findData('default'))
        for warehouse, mode in modes.items():
            selector = editor.new_product_sources[warehouse]
            selector.setCurrentIndex(selector.findData(mode))
        return editor

    def save_editor(editor, dialog, enabled):
        click(editor.enable if enabled else editor.save_only)
        wait(lambda: dialog.editor is None and not dialog.worker, '保存定时安排')

    def select_run(dialog, rid):
        dialog.tabs.setCurrentIndex(1)
        dialog.refresh()
        wait(lambda: not dialog.worker and any(row['id'] == rid for row in dialog.records), '定位运行记录')
        dialog.runs.selectRow(next(i for i,row in enumerate(dialog.records) if row['id'] == rid))
        dialog.select()

    def snapshot(rid, name):
        run = m.repo.get(rid)
        basis = m.repo.value(rid, 'basis')
        bound = m.repo.value(rid, 'new-product-store-lists')
        digests = m.repo.digests(rid)
        contexts = {key: m.repo.value(rid, key) for key in set(bound.values())}
        results = {}
        for store in STORES:
            data = m.repo.value(rid, 'result:'+store)
            if data:
                results[store] = {
                    'digest':digests['result:'+store], 'context':data['effective_settings']['monthly_first_fill'],
                    'rows':{row['E']:{'warehouse':row['AU'], 'quantity':order_quantity(row),
                                      'source':row['_meta']['new_product_source']}
                            for row in data['rows']}}
        value = {'run':run, 'modes':basis['new_product_modes'], 'static_revision':basis['new_focus']['revision'],
                 'digests':digests, 'bindings':bound, 'contexts':contexts, 'results':results}
        report['calculations'][name] = value
        write(name+'.json', value)
        return value

    def prepare():
        for warehouse in (SD, HB):
            catalog.save(wc.import_catalog(inputs/(warehouse+'全商品档案V1.xlsx'), warehouse))
        win.catalogs = catalog.catalogs()
        win.refresh_catalog_labels()
        import store_parameter_import as spi
        records = {}
        for code, warehouse in zip(STORES, (SD, HB)):
            record = spi.base()
            record['ui'].update(mode=1, primary=warehouse, secondary=None)
            records[code] = record
        win.work_repository.save_stores(records)
        replenishment_plans.Repository(m.repo.path).save({
            'name':'合成定时新品', 'stores':[{'code':s,'name':'验收'+s} for s in STORES],
            'config':spi.base()['preset']['config'], 'parameter_fields':[]})
        dialog = open_schedule()
        editor = edit_schedule(dialog, '分仓定时验收', MIXED, '06:30')
        click(editor.enable)
        wait(lambda: not editor.worker, '核对缺静态清单提示')
        check('山东仓采用静态清单' in editor.note.text() and not m.repo.schedules() and not bindings['calls'],
              '缺静态清单时启用被拦截，指出山东仓和准备数据入口')
        shot(editor, '缺清单提示')
        editor.reject()
        dialog.accept()
        v1 = import_focus(1)

        dialog = open_schedule()
        editor = edit_schedule(dialog, '另一安排', OTHER_MODES, '08:00')
        save_editor(editor, dialog, False)
        editor = edit_schedule(dialog, '分仓定时验收', MIXED, '06:30')
        shot(editor, '山东静态河北动态')
        save_editor(editor, dialog, True)
        stored = {s['name']:s for s in m.repo.schedules()}
        check(stored['分仓定时验收']['new_product_modes'] == MIXED
              and stored['另一安排']['new_product_modes'] == OTHER_MODES, '两个安排分别保存各仓模式')

        clock['at'] = time(6, 30)
        wait(lambda: bool(m.repo.list()['items']), '等待06:30自动触发')
        rid = m.repo.list()['items'][0]['id']
        wait(lambda: [s['state'] for s in m.repo.get(rid)['stores']] == ['READY','WAITING_MEMORY'],
             '山东已保存，河北排队')
        select_run(dialog, rid)
        click(dialog.run_actions['暂停本次'])
        wait(lambda: m.worker is None and m.repo.get(rid)['state'] == 'PAUSED', '原任务安全暂停')
        old = snapshot(rid, '原轮暂停')
        check(old['run']['trigger'] == 'timer' and old['modes'] == MIXED and old['static_revision'] == v1
              and old['results']['NS01']['rows']['SAME']['quantity'] == 12 and 'NS02' not in old['results'],
              '定时触发原轮，山东静态首铺12件后暂停')
        select_run(dialog, rid)
        shot(dialog, '原轮暂停')

        editor = edit_schedule(dialog, '分仓定时验收', BOTH_STATIC, '07:00', existing=True)
        shot(editor, '下一轮改为双仓静态')
        save_editor(editor, dialog, True)
        dialog.accept()
        v2 = import_focus(2)
        original_hb = catalog.catalogs()[HB]['revision']
        with patch('import_ui.choose', return_value=[str(inputs/'河北仓全商品档案V2.xlsx')]):
            click(win.catalog_buttons[HB])
        wait(lambda: not win.worker and catalog.catalogs()[HB]['revision'] != original_hb, '更新河北默认仓资料')
        check(v1 != v2 and m.repo.digests(rid)['basis'] == old['digests']['basis'],
              '改安排、运营清单和默认仓档，已暂停任务的依据保持原摘要')
        write('跨进程凭据.json', {'id':rid, 'old_focus':v1, 'new_focus':v2, 'old_hb':original_hb,
                                  'new_hb':catalog.catalogs()[HB]['revision'], 'old_pid':os.getpid()})

    def resume():
        proof = json.loads((evidence/'跨进程凭据.json').read_text('utf8'))
        old = json.loads((evidence/'原轮暂停.json').read_text('utf8'))
        rid = proof['id']
        check(proof['old_pid'] != os.getpid() and m.repo.get(rid)['state'] == 'PAUSED',
              '退出后由不同的EXE进程打开原暂停任务')
        dialog = open_schedule()
        stored = {s['name']:s for s in m.repo.schedules()}
        check(stored['分仓定时验收']['new_product_modes'] == BOTH_STATIC
              and stored['另一安排']['new_product_modes'] == OTHER_MODES, '重启后两个安排分别读回')
        select_run(dialog, rid)
        click(dialog.run_actions['继续原任务'])
        wait(lambda: m.worker is None and m.repo.get(rid)['state'] == 'COMPLETE', '关闭重开后续作原任务')
        resumed = snapshot(rid, '重启续作')
        hb = resumed['results']['NS02']
        check(resumed['modes'] == MIXED and resumed['static_revision'] == proof['old_focus']
              and resumed['results']['NS01']['digest'] == old['results']['NS01']['digest']
              and resumed['digests']['basis'] == old['digests']['basis']
              and resumed['contexts'] == old['contexts'] and resumed['bindings'] == old['bindings'],
              '同一任务用原冻结模式、清单和已完成结果')
        check(hb['context']['warehouses'][HB]['revision'] == proof['old_hb']
              and (hb['rows']['DAY0']['quantity'],hb['rows']['DAY45']['quantity'],hb['rows']['DAY46']['quantity']) == (30,30,0)
              and hb['rows']['NODATE']['source']['state'] == '待核' and report['sales_requests'] == [],
              '河北沿旧仓档动态首铺30件，原采集文件没有重复获取')
        select_run(dialog, rid)
        shot(dialog, '原轮续作完成')

        clock['at'] = time(7, 0)
        wait(lambda: any(row['id'] != rid and row['state'] == 'COMPLETE' for row in m.repo.list()['items']),
             '等待07:00自动触发后完成')
        new_id, = [r['id'] for r in m.repo.list()['items'] if r['id'] != rid]
        next_round = snapshot(new_id, '下一轮')
        per_warehouse = next_round['results']['NS02']['context']['warehouses']
        check(next_round['run']['trigger'] == 'timer' and next_round['run']['schedule']['id'] == old['run']['schedule']['id']
              and next_round['modes'] == BOTH_STATIC and next_round['static_revision'] == proof['new_focus']
              and per_warehouse[SD]['revision'] == per_warehouse[HB]['revision'] == proof['new_focus']
              and per_warehouse[HB]['catalog_revision'] == proof['new_hb'],
              '同一安排下一轮才采用新模式、同版运营清单和新仓档')
        check(next_round['results']['NS01']['rows']['V2ONLY']['quantity'] == 12
              and next_round['results']['NS02']['rows']['V2ONLY']['quantity'] == 42
              and next_round['results']['NS02']['rows']['DAY45']['quantity'] == 0
              and report['sales_requests'] == [new_id], '两仓静态按实际仓首铺12、42件，仅新一轮取数一次')
        select_run(dialog, new_id)
        shot(dialog, '下一轮完成')
        dialog.accept()

    def run():
        QTimer.singleShot(50, handle_modal)
        try:
            win.jst_generator.timer.stop()
            win.aoxiang_workflows.timer.stop()
            check(m.owner, '隔离进程持有定时执行权')
            (prepare if phase == 'prepare' else resume)()
            report['passed'] = True
        except Exception:
            report.update(passed=False, error=traceback.format_exc())
            shot(m.dialog or win, '异常现场')
        finally:
            modals['done'] = True
            write(phase+'-report.json', report)
            if m.dialog:
                m.dialog.accept()
            win._discard_close = True
            win.close()
    QTimer.singleShot(350, run)
