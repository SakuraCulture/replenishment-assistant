"""Windows acceptance and paired timings for the configuration workspaces."""
from datetime import date, timedelta
import json
import os
from pathlib import Path
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QToolButton, QWidget

from performance_counters import Counters
from version_info import diagnostic


def seed(win, size):
    import admission
    from aoxiang_directory import atomic_json, directory_version
    import jst_delivery_profiles
    from jst_auto_order_template import CONTACT
    import parameter_presets
    import parameter_schema
    import payment_shop_names
    from replenishment_plans import Repository as PlanRepo
    from store_parameter_import import base
    from store_profiles import Repository, prepare

    repo = win.work_repository
    path = repo.path
    codes = [f'QA{i+1:04}' for i in range(size)]
    names = {code: f'演示门店 {i+1:04}' for i, code in enumerate(codes)}
    directory = [{'code':code, 'name':name, 'source_rows':[i+2]} for i,(code,name) in enumerate(names.items())]
    atomic_json(path.parent/'aoxiang/store-directory.json',
                {'schema':1,'items':directory,'version':directory_version(directory)})
    fast = parameter_schema.standard()
    fast['warehouses']['河北仓'] = [6, 3]
    fast['parameters']['probability'] = .87
    preset = parameter_presets.save(repo, '演示 · 快周转', fast)
    fast['warehouses']['河北仓'] = [7, 3]
    preset = parameter_presets.save(repo, '演示 · 快周转', fast, preset['id'])
    other = parameter_presets.save(repo, '演示 · 标准门店', parameter_schema.standard())
    old = parameter_presets.save(repo, '演示 · 已停用', parameter_schema.standard())
    repo.archive_preset(old['id'], old['version'])
    rows = {}
    for index, code in enumerate(codes):
        value = base(parameter_presets.bound(preset) if index % 3 == 1 else None)
        value['name'] = names[code]
        value['ui'].update(primary='河北仓' if index % 2 else '山东仓', mode=2 if index % 3 == 0 else 1,
                           amount='0' if index % 3 == 0 else '', secondary='山东仓' if index % 2 else None)
        rows[code] = value
    repo.save_stores(rows)
    profiles = Repository(path)
    profiles.commit(profiles.initialize_plan(), '窗口验收')
    small = profiles.save_template({'name':'演示 · 小型门店','store_type':'MINI','reference':1800,
                                    'notes':'验收数据','enabled':True}, '窗口验收')
    large = profiles.save_template({'name':'演示 · 标准门店','store_type':'标准店','reference':5000,
                                    'notes':'验收数据','enabled':True}, '窗口验收')
    edits = [{'code':code, 'values':{'province':'山东省' if i%2 else '河北省',
              'city':'演示城区','district':'样本区','status':'营业中','store_type':'MINI' if i%2 else '标准店',
              'template':{'id': small['id'] if i%2 else large['id'], 'revision':1},
              'target': 1600+i if i%4 else 0}} for i,code in enumerate(codes) if i%5!=4]
    profiles.commit(prepare(profiles.snapshot(), edits), '窗口验收')
    first = codes[0]
    q = {'name':names[first], 'qualification':{'state':'已核验', 'reviewer':'演示核验员',
         'verified_on':admission.today(), 'expires':(date.fromisoformat(admission.today())+timedelta(days=90)).isoformat()},
         'refusals':{'000567':{'name':'演示商品','reason':'试验资料','active':True}}}
    admission.save(path, {first:q}, {first:{}})
    known = payment_shop_names.load(path, names)
    payment_shop_names.save(path, payment_shop_names.prepare(known, [
        {'store':first,'warehouse':wh,'value':f'演示店铺 {wh}'} for wh in payment_shop_names.WAREHOUSES
    ]))
    for wh in payment_shop_names.WAREHOUSES:
        value = {key: '00000000000' if key == 'phone' else '演示资料' for key in CONTACT}
        jst_delivery_profiles.save_profile(path, first, wh, value, None)
    plans = PlanRepo(path)
    plan = plans.save({'name':'演示 · 常规补货', 'config':fast, 'note':'演示执行顺序',
                       'parameter_mode':'per_store_presets',
                       'stores':[{'code':code,'name':names[code],'preset_id':preset['id'] if i%3 else None}
                                 for i,code in enumerate(codes[:min(42, size)])]})
    plans.save({**plan,'note':'演示更新'}, plan)
    plans.save({'name':'演示 · 旧补货计划','config':other['config'],
                'parameter_fields':[['warehouses','河北仓',0]], 'stores':[{'code':first,'name':names[first]}]})
    return codes, names


def press(parent, text):
    control = next((button for button in parent.findChildren(QPushButton)
                    if (button.text() == text or button.accessibleName() == text) and button.isVisible()), None)
    assert control and control.isEnabled(), text
    control.click()


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    if json.loads((root/'synthetic.json').read_text('utf-8')) != {'synthetic':True,'live_platform':False} or (
            app.data_root.resolve() != root/'settings' or Path(os.environ['LOCALAPPDATA']).resolve() != root/'local'):
        raise ValueError('配置工作台验收需要隔离合成资料目录')
    mode = args[1] if len(args)>1 else 'workflow'
    size = int(args[2]) if len(args)>2 else 200
    viewport = tuple(map(int,args[3].split('x'))) if len(args)>3 else None
    report = {**diagnostic(),'passed':False,'stores':size,'mode':mode,'checks':[],'timing':{},'images':[]}
    faults = []

    def measure(key, callback):
        start = time.perf_counter()
        result = callback()
        app.processEvents()
        report['timing'][key] = round(time.perf_counter()-start,4)
        return result

    def check(predicate, title):
        if not predicate:
            raise AssertionError(title)
        report['checks'].append(title)

    def shot(name, widget=win):
        app.processEvents()
        check(widget.grab().save(str(root/(name+'.png'))), '截图 '+name)
        report['images'].append(name+'.png')

    def layout_checks(view, title):
        collisions = []
        controls = (QPushButton, QToolButton, QLabel)
        for widget in [view, *view.findChildren(QWidget)]:
            if not widget.isVisibleTo(view) or (widget is not view and widget.isWindow()):
                continue
            layout = widget.layout()
            if not isinstance(layout, QHBoxLayout) or not layout.count():
                continue
            members = [layout.itemAt(i).widget() for i in range(layout.count())]
            members = [member for member in members if isinstance(member, controls) and member.isVisibleTo(view)]
            for i, item in enumerate(members):
                for other in members[i+1:]:
                    overlap = item.geometry().intersected(other.geometry())
                    if overlap.width() > 2 and overlap.height() > 2:
                        collisions.append((item.text(), other.text()))
        check(not collisions, f'{title} · 相邻控件互不重叠 {collisions}')

    def modal(action, callback, expected):
        start = time.monotonic()
        timer = QTimer()
        prior = app.activeModalWidget()
        timer.setInterval(18)
        matched = []
        def visit():
            dialog = app.activeModalWidget()
            if dialog is None or dialog is prior:
                return
            if expected not in dialog.windowTitle() and expected != dialog.objectName():
                if time.monotonic()-start < 7:
                    return
                faults.append(('unexpected modal',dialog.windowTitle(),expected))
                dialog.done(0)
                return
            timer.stop()
            matched.append(dialog.windowTitle())
            try:
                callback(dialog)
            except Exception:
                faults.append(traceback.format_exc())
                if dialog.isVisible():
                    dialog.done(0)
        timer.timeout.connect(visit)
        timer.start()
        try:
            action()
        finally:
            timer.stop()
        check(bool(matched) and not faults, f'{expected} · {faults}')

    def geometry(view, controls, title):
        app.processEvents()
        boxes = [(control.mapTo(view,control.rect().topLeft()), control.size())
                 for control in controls if control.isVisible()]
        check(bool(boxes) and all(p.x() >= -2 and p.y() >= -2 and p.x()+s.width() <= view.width()+2
                  and p.y()+s.height() <= view.height()+2 for p,s in boxes),
              f'{title} 控件在主窗口范围内 · {[ (p.x(),p.y(),s.width(),s.height()) for p,s in boxes ]}')

    def delivery_checks(dialog, code, *, blank=False):
        press(dialog, '商品经营与准入')
        admission = dialog.tabs.views['商品经营与准入']
        check([row[1] for row in admission.model.rows if row[2] == '当日生效商品经营策略'] == ['0 款'] * 5,
              '门店无生效策略时五项显示零，保留该页再维护履约资料')
        press(dialog, '履约资料')
        view = dialog.tabs.views['履约资料']
        actions = [b for b in view.findChildren(QPushButton) if b.isVisible()]
        check([b.text() for b in actions] == ['河北仓配送资料', '山东仓配送资料', '店铺名称维护']
              and all(b.isEnabled() and b.objectName() != 'primary' for b in actions),
              '三个入口均为可用的普通按钮')

        def expect(title, hb, sd, hb_name='已完善', sd_name='已完善'):
            app.processEvents()
            states = view.summary.states
            actual = [states[wh, field].text() for wh in ('河北仓', '山东仓')
                      for field in ('配送资料', '店铺名称')]
            check(actual == [hb, hb_name, sd, sd_name], f'{title} · 河北、山东各自配送与名称 {actual}')
            geometry(view, [*actions, *states.values()], title)
            layout_checks(view, title)
            shot(title, dialog)

        if blank:
            expect('06-未维护', '待补齐（未填写）', '待补齐（未填写）', '待补齐', '待补齐')

            def edit_names(editor):
                check(editor.search.text() == code and editor.table.currentRow() == editor.codes.index(code),
                      '店铺名称维护定位当前门店')
                editor.table.item(editor.codes.index(code), 3).setText('演示山东店铺')
                modal(lambda: press(editor, '预览并保存已编辑名称'),
                      lambda review: press(review, '确认保存名称'), '核对店铺名称变更')
                press(editor, '关闭')

            modal(lambda: press(view, '店铺名称维护'), edit_names, '聚水潭店铺名称维护')
            expect('07-只补山东名称', '待补齐（未填写）', '待补齐（未填写）', '待补齐', '已完善')
        else:
            def update(warehouse, phone):
                def edit(editor):
                    check(editor.key() == (code, warehouse), warehouse+'定位当前门店和本仓')
                    editor.fields['phone'].setText(phone)
                    press(editor, '保存本仓收货资料')
                    press(editor, '关闭')
                modal(lambda: press(view, warehouse+'配送资料'), edit, '聚水潭买家和收货资料')

            expect('02-两仓齐全', '已完善', '已完善')
            update('河北仓', '')
            expect('03-河北缺手机', '待补齐（缺手机）', '已完善')
            update('山东仓', '123')
            expect('04-山东手机待核', '待补齐（缺手机）', '待核（手机须为11位数字）')
            for warehouse in ('河北仓', '山东仓'):
                update(warehouse, '00000000000')
            expect('05-修正后刷新', '已完善', '已完善')
        dialog.reject()

    def workflow(codes):
        from configuration_home import open_view
        from store_profile_ui import open_page
        from store_parameter_ui import Preview, capture
        from parameter_maintenance import selection_data

        report['dpi'] = win.devicePixelRatioF()
        report['viewport_requested'] = viewport
        if mode == 'layout-text':
            from display_settings import apply
            apply({**app.reading_settings, 'font':12})
        report['font'] = 12 if mode == 'layout-text' else app.reading_settings.get('font',10)
        if viewport:
            win.resize(*(round(x/report['dpi']) for x in viewport))
        if mode == 'layout-max':
            win.showMaximized()
        app.processEvents()
        report['window_pixels'] = [round(win.width()*report['dpi']), round(win.height()*report['dpi'])]
        report['maximized'] = win.isMaximized()
        if viewport:
            check(all(abs(actual-expected) <= 3 for actual, expected in zip(report['window_pixels'], viewport)),
                  f'测试窗口的实际像素范围 {report["window_pixels"]}')
        layout_only = mode.startswith('layout')
        begin_mem = Counters().process()['working_bytes']
        measure('门店档案打开', lambda: open_page(win))
        page = win.store_profile_scene
        check(page.model.rowCount()==size and page.board.current() is not None, '目录与档案门店正确加载')
        check(page.board.focus(codes[0]), '按门店编码定位')
        shot('01-门店档案')
        geometry(page,(page.table,page.batch_button,page.export_button),'门店档案')
        layout_checks(page, '门店档案')
        if mode == 'delivery':
            for i, code in enumerate(codes[:2]):
                check(page.board.focus(code), '定位 '+code)
                modal(page.detail_button.click, lambda d: delivery_checks(d, code, blank=bool(i)), '单店完整档案')
            return
        clock = page.board.model
        if not layout_only:
            measure('门店搜索', lambda: page.filters['query'].setText(codes[0]))
            check(page.model.rowCount()==1, '门店编码搜索')
            page.board.check_filtered()
            page.filters['query'].setText(codes[1])
            page.board.check_filtered()
            check(clock.checked=={codes[0], codes[1]} and '筛选外 1' in page.scope_note.text(),
                  '跨筛选保留精确勾选并提示范围外数量')
            page.clear_filters()
            page.board.focus(codes[0])
            check(page.current_profile()['target']==0,'档案显式零保留')
        if mode == 'workflow' or layout_only:
            def inspect(d):
                check(d.width() <= win.width() and d.height() <= win.height(), '单店档案适合当前窗口')
                layout_checks(d, '单店完整档案')
                shot('02-单店完整档案', d)
                for name in ('供应关系','补货配置','商品经营与准入','履约资料','变更历史'):
                    d.tabs.show_page(name)
                    if name=='履约资料':
                        view=d.tabs.views[name]
                        check(any('聚水潭' in row[0] and '演示店铺' in row[1] for row in view.model.rows),
                              '分仓店铺名称及真实配送资料')
                        shot('02b-单店分仓履约资料',d)
                d.reject()
            modal(page.details, inspect, '单店完整档案')
            modal(page.templates, lambda d:(shot('03-经营模板',d),d.reject()), '门店模板管理')
        measure('补货策略打开',lambda:open_view(win,'parameters'))
        strategies=win.configuration_scenes['parameters']
        view=strategies.tabs.views['门店策略']
        check(view.board.model.rowCount()==size, '策略列表覆盖全量门店')
        geometry(strategies, (view.board.table,view.apply_button,view.batch_button), '补货策略中心')
        view.board.focus(codes[1])
        shot('04-补货策略中心')
        layout_checks(strategies, '补货策略中心')
        initial = view.board.summary.isHidden()
        view.board.toggle('summary')
        app.processEvents()
        check(view.board.summary.isHidden() != initial, '策略右栏可折叠')
        view.board.toggle('summary')
        if not layout_only:
            measure('策略筛选',lambda:view.search.setText(codes[0]))
            check(view.board.model.rowCount()==1,'策略按门店筛选')
            view.search.clear()
        def complete(d):
            d.tabs.setCurrentIndex(1)
            app.processEvents()
            check(d.width() <= win.width() and d.height() <= win.height(), '完整策略表单适合当前窗口')
            layout_checks(d, '完整策略编辑')
            rows = d.warehouses.verticalHeader()
            check(rows.sectionSize(0) >= d.fontMetrics().height()+10, '参数单元格高度随字号保留输入空间')
            shot('05-完整策略编辑',d)
            d.tabs.setCurrentIndex(5)
            shot('06-有效参数与覆盖关系',d)
            check(d.effective.rowCount()>20,'完整有效参数覆盖关系')
            d.reject()
        measure('有效策略打开关闭',lambda: modal(view.edit_focused,complete,'完整参数'))
        strategies.tabs.show_page('参数方案库')
        presets=strategies.tabs.views['参数方案库']
        check(len(presets.active)==2 and len(presets.entries)==4,'方案版本和停用状态真实读取')
        shot('07-参数方案库')
        strategies.tabs.show_page('全局规则')
        shot('08-全局规则')
        open_view(win,'admission')
        admission=win.configuration_scenes['admission']
        qual=admission.tabs.views['二类医疗资质']
        check(qual.model.rowCount()==size,'准入资料按原门店目录读取')
        shot('09-商品准入管理')
        layout_checks(admission, '商品准入管理')
        admission.tabs.show_page('门店拒收清单')
        check(admission.tabs.views['门店拒收清单'].model.rowCount()==1,'拒收视图保留原读取口径')
        open_view(win,'plans')
        plans=win.configuration_scenes['plans']
        library=plans.tabs.views['补货计划']
        check(len(library.plans)==2,'原补货规划可浏览')
        shot('10-补货计划库')
        layout_checks(plans, '补货计划库')
        for name in ('计划版本','历史记录'):
            events=plans.tabs.show_page(name)
            check(bool(events.identity), '计划'+name+'展示真实日志')
        library=plans.tabs.show_page('补货计划')
        modal(library.view_members, lambda d:(shot('10b-计划门店顺序',d),d.reject()), '计划门店清单')

        if not layout_only:
            selected = codes[:min(size,42)]
            payload = selection_data(selected, {('warehouses','河北仓',0):15})
            window = measure('批量预览', lambda: Preview(win,win,payload,capture(win,payload),'defaults',
                                                         available_only=True))
            check(window.scope.count()==1 and len(window.prepared['changed'])==len(selected),
                  '未载入作业时只展示默认范围，逐店预览 42 个真实字段变化')
            window.show()
            shot('11-批量差异预览',window)
            window.reject()
            open_view(win,'parameters','变更记录')
            shot('12-配置变更记录')
            from settings_maintenance_ui import open_history
            modal(lambda:open_history(win,win), lambda d:(shot('12b-撤销和恢复入口',d),d.reject()), '默认设置变更记录')
        report['memory_mib'] = round(Counters().process()['working_bytes']/1048576,2)
        report['memory_delta_mib'] = round((Counters().process()['working_bytes']-begin_mem)/1048576,2)

    def execute():
        try:
            for name in ('scheduled','aoxiang_workflows','jst_generator','timed_workbench'):
                getattr(win,name).timer.stop()
            win.scheduled.trigger_stop.set()
            if win.scheduled.trigger_thread:
                win.scheduled.trigger_thread.join(5)
                assert not win.scheduled.trigger_thread.is_alive()
            from store_profile_smoke import wait
            wait(lambda: not win.scheduled.reader and not getattr(win, 'archive_query_pending', False),
                 '等待隔离资料初始化')
            codes, _ = seed(win,size)
            workflow(codes)
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
        finally:
            (root/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2), 'utf-8')
            win.job_dirty=False
            win._discard_close=True
            if report['passed']:
                win.close()
            QTimer.singleShot(400,lambda: app.exit(0 if report['passed'] else 1))

    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(300,execute)
