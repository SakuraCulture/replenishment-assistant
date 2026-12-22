"""Store strategies, parameter versions and global rules in the main workspace."""
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout, QWidget

import configuration_actions as actions
import configuration_data as data
import parameter_maintenance as maintenance
import parameter_presets
import parameter_schema
import store_defaults
from business_ui import grid
from configuration_history_ui import EventPage
from configuration_ui import Board, Tabs, heading
from daily_desk import Brief, menu_button
from fulfillment_widgets import Metrics
from interaction_ui import show_rows
from product_strategy_ui import ProductStrategies, TAB as PRODUCT_STRATEGIES
from replenishment_plans import Repository as PlanRepository
from settings_maintenance_ui import open_history
from store_profiles import Repository
from ui_controls import button, label


class StrategyPage(QWidget):
    configuration_route = 'parameters'

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        heading(layout, '补货策略中心', (button('刷新', self.refresh),))
        self.tabs = Tabs(self, (
            ('门店策略', lambda: StoreStrategies(host)),
            ('参数方案库', lambda: Presets(host)),
            (PRODUCT_STRATEGIES, lambda: ProductStrategies(host)),
            ('全局规则', lambda: GlobalRules(host)),
            ('变更记录', lambda: StrategyHistory(host)),
        ))
        layout.addWidget(self.tabs, 1)

    def entered(self):
        self.tabs.entered()

    def refresh(self):
        view = self.tabs.views.get(self.tabs.key)
        if view:
            if self.tabs.key==PRODUCT_STRATEGIES:
                view.reload()
                view.manager.schedule()
            else:view.entered()


class StoreStrategies(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.repo = Repository(host.work_repository.path)
        self.records = {}
        self.mapping = None
        self.focused_code = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.metrics = Metrics(('已保存配置', '引用方案', '门店独立策略', '参数待核'), '长期门店补货配置')
        layout.addWidget(self.metrics)
        query = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索门店名称或编码')
        self.search.setClearButtonEnabled(True)
        query.addWidget(self.search, 1)
        self.scheme = QComboBox()
        self.scheme.setAccessibleName('参数方案筛选')
        self.scheme.setMinimumContentsLength(6)
        query.addWidget(self.scheme)
        self.warehouse = QComboBox()
        self.warehouse.setAccessibleName('默认主仓筛选')
        self.warehouse.addItems(('所有主仓', '河北仓', '山东仓', '未设置主仓'))
        query.addWidget(self.warehouse)
        self.store_type = QComboBox()
        self.store_type.setAccessibleName('门店类型筛选')
        query.addWidget(self.store_type)
        query.addWidget(button('清空筛选', self.clear_filters))
        layout.addLayout(query)
        columns = (
            ('check', '选', 38), ('name', '门店名称', 172), ('code', '门店编码', 112),
            ('scheme', '参数方案', 140), ('primary', '主仓', 67), ('hb', '河北周期', 96),
            ('sd', '山东周期', 96), ('probability', '目标概率', 82), ('source', '参数来源', 116),
            ('secondary', '从仓', 69), ('budget', '默认预算', 96),
            ('exception', '一箱例外', 78), ('stockout', '缺货恢复', 77), ('new', '新品铺设', 76),
            ('status', '配置状态', 83), ('store_type', '店型', 78),
        )
        views = {
            '门店策略': ('name','code','scheme','primary','hb','sd','probability','source','status'),
            '供货与预算': ('name','code','primary','secondary','budget','hb','sd'),
            '策略开关': ('name','code','exception','stockout','new','source'),
            '全部字段': tuple(column[0] for column in columns),
        }
        groups = (('all', '全部门店'), ('configured', '已保存配置'), ('reference', '引用参数方案'),
                  ('custom', '门店独立策略'), ('dual', '双仓供货'), ('review', '参数待核'),
                  ('current', '本次作业门店'))
        self.board = Board(self, 'storeStrategies', '门店策略清单', columns, groups, details=True,
                           action=self.edit_focused, action_text='编辑完整策略', field_views=views)
        if 'fields' not in self.board.pref:
            self.board.set_fields(views['门店策略'], save=False)
        self.board.toolbar.insertWidget(1, menu_button('导入 / 导出',
            actions.parameter_files(self, host, self.selected, self.apply)))
        operations = menu_button('更多操作', [
            ('设置所选门店补货参数', lambda: self.patch_fields('store')),
            ('设置所选门店通用参数', lambda: self.patch_fields('common')),
            ('调整补货策略开关', self.switches),
            ('设置主从仓与预算', self.edit_supply),
            ('查看保存的有效参数', lambda: self.edit_focused(readonly=True)),
            ('编辑本次作业参数', self.edit_current),
            ('将单店默认另存参数方案', self.copy_focused),
            (None, None),
            ('删除所选门店配置', self.remove),
        ])
        menu = operations.menu()
        current_action = next(action for action in menu.actions() if action.text() == '编辑本次作业参数')
        menu.aboutToShow.connect(lambda: self.configure_current_action(current_action))
        self.board.toolbar.insertWidget(2, operations)
        from joined_filter_ui import bind_cells,Field
        self.original_rows=[]
        self.joined = bind_cells('config.store',self,layout,self.board.table,[c[1] for c in columns],
                                self.filter,scope='保留全部勾选门店',compact=True,rows=lambda:self.original_rows,
                                mapping={10:Field('budget','默认预算','money','元')})
        layout.addWidget(self.board, 1)
        self.note = Brief('')
        self.note.setObjectName('muted')
        footer = QHBoxLayout()
        footer.addWidget(self.note, 1)
        self.apply_button = button('应用参数方案', self.choose_preset)
        self.batch_button = button('批量调整策略', self.quick, True)
        footer.addWidget(self.apply_button)
        footer.addWidget(self.batch_button)
        layout.addLayout(footer)
        self.board.grouped.connect(self.filter)
        self.board.focused.connect(self.update_summary)
        self.board.model.changed.connect(self.update_scope)
        self.board.table.doubleClicked.connect(lambda *_: self.edit_focused(readonly=True))
        self.search.textChanged.connect(self.filter)
        for control in (self.scheme, self.warehouse, self.store_type):
            control.currentIndexChanged.connect(self.filter)

    def entered(self):
        try:
            self.snapshot = self.repo.snapshot()
            configs = self.snapshot['configs']
            keys = sorted(configs.keys() | self.snapshot['profiles'].keys() |
                          self.snapshot['directory'].keys() | self.host.states.keys())
            self.records = {}
            for code in keys:
                record = configs.get(code)
                preset = (record or {}).get('preset') or store_defaults.fallback_preset()
                ui = (record or {}).get('ui', {})
                self.records[code] = (data.store_name(self.snapshot, code, self.host.states),
                                      ui, preset, self.snapshot['profiles'].get(code, {}).get('store_type', ''),
                                      bool(record), store_defaults.has_parameters(record))
            self.mapping = None
            self.focused_code = None
            linked = sum(bool(p.get('default_binding')) for _, _, p, _, _, _ in self.records.values())
            custom = sum(valid and not p.get('default_binding') for _, _, p, _, _, valid in self.records.values())
            self.metrics.set({'已保存配置': len(configs), '引用方案': linked, '门店独立策略': custom,
                              '参数待核': sum(not valid for *_, valid in self.records.values())})
            self.update_choices(self.scheme, '全部参数方案', {p['name'] for _,_,p,_,_,valid in self.records.values() if valid})
            self.update_choices(self.store_type,'全部店型',{t for _,_,_,t,_,_ in self.records.values() if t})
            self.filter()
        except Exception as exc:
            self.records = {}
            self.board.replace([], ())
            self.note.update_text('门店策略读取失败 · ' + str(exc))

    @staticmethod
    def update_choices(combo, title, values):
        current = combo.currentData()
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem(title, None)
            for value in sorted(values):
                combo.addItem(value, value)
            combo.setCurrentIndex(max(0, combo.findData(current)))

    def clear_filters(self):
        for control in (self.search, self.scheme, self.warehouse, self.store_type, self.board.group_list):
            with QSignalBlocker(control):
                if control is self.search:
                    self.search.clear()
                elif control is self.board.group_list:
                    control.setCurrentRow(0)
                else:
                    control.setCurrentIndex(0)
        if self.joined.plan:self.joined.clear()
        else:self.filter()

    def filter(self, *_):
        words = self.search.text().lower().split()
        group, warehouse = self.board.group(), self.warehouse.currentIndex()
        scheme, store_type = self.scheme.currentData(), self.store_type.currentData()
        rows = []
        for code, (name, ui, p, kind, saved, valid) in self.records.items():
            if group == 'configured' and not saved or group == 'current' and code not in self.host.store_widgets:
                continue
            if group == 'reference' and not p.get('default_binding') or group == 'custom' and (
                    not valid or p.get('default_binding')):
                continue
            if group == 'dual' and not ui.get('secondary') or group == 'review' and valid:
                continue
            if any(word not in (code+' '+name).lower() for word in words) or scheme and (not valid or p['name'] != scheme):
                continue
            if store_type and kind != store_type:
                continue
            if warehouse and (ui.get('primary') or None) != ('河北仓','山东仓',None)[warehouse-1]:
                continue
            config = p['config']
            rows.append((code, ('', name, code, data.preset_caption(p) if valid else '未保存参数',
                                data.shown(ui.get('primary')), data.cycle(config, '河北仓'),
                                data.cycle(config, '山东仓'), data.fmt_probability(config['parameters']['probability']),
                                data.source(p), ui.get('secondary') or '无从仓', data.budget(ui),
                                '开启' if config['exception'] else '关闭', *self.switch_labels(config),
                                '已设置' if valid else '参数待核', kind)))
        self.original_rows=[cells for _,cells in rows]
        rows = self.joined.match_cells(rows,lambda r:r[1],lambda r:r[0])
        self.board.replace(rows, self.records)

    @staticmethod
    def switch_labels(config):
        from restock_policy import values
        return tuple('开启' if on else '关闭' for on in values(config).values())

    def update_scope(self):
        self.note.update_text(self.board.selection_caption()+' · 编辑默认参数需明确保存')
        chosen = bool(self.selected())
        self.apply_button.setEnabled(chosen)
        self.batch_button.setEnabled(chosen)

    def update_summary(self):
        code = self.board.current()
        if self.focused_code == code and self.records:
            return
        self.focused_code = code
        if code not in self.records:
            self.board.summary.set_details('有效策略摘要', (), False)
            return
        name, ui, p, _, _, valid = self.records[code]
        fields = [('门店编码', code), ('参数方案', data.preset_caption(p)), ('参数来源', data.source(p)),
                  ('默认供货', data.supply(ui)), ('默认预算', data.budget(ui))]
        try:
            if self.mapping is None:
                self.mapping = maintenance.mapping_snapshot(self.host.work_repository.path)
            effective = data.effective(p, self.mapping)
            fields.extend(data.strategy_summary(effective['config']))
        except Exception as exc:
            fields.append(('有效参数待核', str(exc)))
        if code in self.host.store_widgets:
            fields.append(('本次采用方案', data.preset_caption(self.host.preset_for(code))))
        self.board.summary.set_details(name + ' · 长期策略', fields)

    def selected(self):
        return [code for code in self.records if code in self.board.model.checked]

    def require(self):
        codes = self.selected()
        if not codes:
            raise ValueError('请先勾选要处理的门店')
        return codes

    def apply(self, action):
        try:
            action()
            self.entered()
        except Exception as exc:
            QMessageBox.warning(self, '补货策略中心', str(exc))

    def choose_preset(self):
        from parameter_preset_ui import choose_preset
        self.apply(lambda: choose_preset(self, self.host, self.require(), 'defaults'))

    def quick(self):
        from parameter_quick_ui import open_quick
        self.apply(lambda: open_quick(self, self.host, self.require(), available_only=True))

    def patch_fields(self, section, scope='defaults'):
        from parameter_maintenance_ui import edit_stores
        self.apply(lambda: edit_stores(self, self.host, self.require(), section, scope, available_only=True))

    def switches(self):
        from restock_policy_ui import open_policy
        self.apply(lambda: open_policy(self, self.host, self.require(), scope='defaults', available_only=True))

    def configure_current_action(self, action):
        eligible = bool(self.host.store_widgets) and not self.host.readonly and not self.host.worker
        action.setVisible(eligible)
        codes = self.selected()
        action.setEnabled(bool(eligible and codes and all(code in self.host.store_widgets for code in codes)))

    def edit_current(self):
        self.patch_fields('store', 'current')

    def edit_focused(self, readonly=False):
        code = self.board.current()
        if code:
            self.apply(lambda: actions.full_strategy(self, self.host, code, readonly=readonly))

    def edit_supply(self):
        from store_supply_ui import edit_routes
        self.apply(lambda: edit_routes(self, self.host, self.require(), self.snapshot['configs']))

    def copy_focused(self):
        if code := self.board.current():
            self.apply(lambda: actions.copy_store_strategy(self, self.host, code))

    def remove(self):
        from parameter_preset_ui import delete_configurations
        self.apply(lambda: delete_configurations(self, self.host, self.require()))


class Presets(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.path = host, host.work_repository.path
        self.entries, self.active, self.default_links, self.plan_links = {}, {}, {}, {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.metrics = Metrics(('有效方案', '引用门店', '引用计划', '停用版本'), '当前引用来自门店默认和补货计划')
        layout.addWidget(self.metrics)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索方案名称或版本')
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        columns = (('name','方案名称',195), ('version','版本',84), ('stores','引用门店',85),
                   ('plans','引用计划',85), ('status','状态',110), ('last','最近变更',130))
        groups = (('active','有效方案'), ('archived','停用版本'), ('history','全部历史版本'))
        self.board = Board(self, 'parameterLibrary', '参数方案', columns, groups, selectable=False,
                           details=True, action=self.view, action_text='查看完整参数')
        self.board.toolbar.insertWidget(1, menu_button('维护', [
            ('编辑选中方案', lambda: self.manage('edit')),
            ('将选中方案应用到门店', self.apply_to_stores),
            ('查看引用关系', self.references),
            (None,None),
            ('停用选中方案版本', self.archive),
            ('恢复选中方案版本', self.restore),
            ('删除当前方案及替换引用', lambda: self.manage('remove')),
        ]))
        from joined_filter_ui import bind_cells, Field
        self.joined = bind_cells('config.presets',self,layout,self.board.table,[c[1] for c in columns],
                                self.filter,scope='当前分组内的参数版本',compact=True,
                                mapping={1:Field('version','版本','code'),2:Field('refs','引用门店','number'),
                                         3:Field('plans','引用计划','number')})
        layout.addWidget(self.board, 1)
        footer = QHBoxLayout()
        self.note = Brief('')
        footer.addWidget(self.note, 1)
        self.copy = button('复制选中方案', lambda: self.manage('copy'))
        footer.addWidget(self.copy)
        footer.addWidget(button('新建参数方案', lambda: self.manage('create'), True))
        layout.addLayout(footer)
        self.search.textChanged.connect(self.filter)
        self.board.grouped.connect(self.filter)
        self.board.focused.connect(self.summary)
        self.board.table.doubleClicked.connect(lambda *_: self.view())

    def entered(self):
        self.snapshot = Repository(self.path).snapshot()
        plans = PlanRepository(self.path).list()
        entries, self.active, self.plan_links, self.default_links = data.preset_catalog(self.path, self.snapshot, plans)
        self.entries = {(p['id'],p['version']):p for p in entries}
        self.metrics.set({'有效方案':len(self.active), '停用版本':sum(p['archived'] for p in entries),
                          '引用门店':len({s for links in self.default_links.values() for s in links}),
                          '引用计划':len({p for links in self.plan_links.values() for p,_ in links})})
        self.filter()

    def active_item(self, key):
        return self.active.get(key[0]) == key[1]

    def filter(self, *_):
        group = self.board.group()
        rows = []
        for key, p in self.entries.items():
            active = self.active_item(key)
            if group == 'active' and not active or group == 'archived' and not p['archived']:
                continue
            status = '停用' if p['archived'] else '有效' if active else '历史版本'
            version = f"V{p['version']:03d}"
            if self.search.text().lower() not in (p['name'] + ' '+version).lower():
                continue
            links = self.plan_links.get(p['id'], ()) if active else ()
            rows.append((key, (p['name'], version, len(self.default_links.get(key, ())),
                               len({name for name,_ in links}), status, '未留存')))
        rows = self.joined.match_cells(rows,lambda r:r[1],lambda r:r[0])
        self.board.replace(rows)
        self.note.update_text(f'当前显示 {len(rows)} 个版本')

    def summary(self):
        key = self.board.current()
        p = self.entries.get(key)
        self.copy.setEnabled(bool(p))
        if not p:
            self.board.summary.set_details('参数方案摘要', (), False)
            return
        stores, plans = self.references_of(key)
        fields = [('引用门店', len(stores)), ('引用计划', len(set(plans))),
                  ('版本状态', '停用' if p['archived'] else '有效' if self.active_item(key) else '历史版本')]
        try:
            config = data.load_preset(self.path, p)['config']
            fields.extend(data.strategy_summary(config))
        except Exception as exc:
            fields.append(('参数待核', str(exc)))
        self.board.summary.set_details(data.preset_caption(p), fields)

    def references_of(self, key):
        return ([data.store_name(self.snapshot, code) for code in self.default_links.get(key, ())],
                [plan for plan, _ in self.plan_links.get(key[0], ())] if self.active_item(key) else [])

    def operate(self, fn):
        try:
            fn()
        except Exception as exc:
            QMessageBox.warning(self, '参数方案库', str(exc))

    def view(self):
        if item := self.entries.get(self.board.current()):
            self.operate(lambda: actions.view_preset(self.host, data.load_preset(self.path, item),
                                                     historical=not self.active_item((item['id'],item['version']))))

    def manage(self, action):
        key = self.board.current()
        if action == 'create' or key and self.active_item(key):
            self.operate(lambda: actions.preset_action(self.host, action, self.entries.get(key) if action!='create' else None))
            self.operate(self.entered)
        elif key and action == 'copy':
            def copy_version():
                from parameter_preset_ui import PresetLibrary
                dialog = PresetLibrary(self.host, reorganized=True)
                try:
                    dialog.edit(True, preset=data.load_preset(self.path, self.entries[key]))
                finally:
                    dialog.deleteLater()
            self.operate(copy_version)
            self.operate(self.entered)
        else:
            QMessageBox.information(self, '请选择有效方案', '在有效方案视图选择要维护的当前版本。')

    def references(self):
        if key := self.board.current():
            stores, plans = self.references_of(key)
            show_rows(self, '当前引用关系', ('引用类型', '名称'),
                      [('门店默认', name) for name in stores] + [('补货计划', name) for name in sorted(set(plans))])

    def archive(self):
        if key := self.board.current():
            if not self.entries[key]['archived']:
                self.operate(lambda: actions.archive_version(self, self.host, self.entries[key], self.references_of(key)))
                self.operate(self.entered)

    def restore(self):
        if key := self.board.current():
            if self.entries[key]['archived']:
                self.operate(lambda: actions.restore_version(self, self.host, self.entries[key]))
                self.operate(self.entered)

    def apply_to_stores(self):
        key = self.board.current()
        if not key or not self.active_item(key):
            QMessageBox.information(self, '请选择有效方案', '只有当前有效方案可用于新的门店默认。')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('勾选采用方案的门店')
        layout = QVBoxLayout(dialog)
        layout.addWidget(label(data.preset_caption(self.entries[key])+' · 保存门店默认', 'section'))
        grid = Board(dialog, 'assignPresetStores', '门店范围',
                     (('check','选',42), ('name','门店',245), ('code','门店编码',150)))
        names = {code: data.store_name(self.snapshot, code, self.host.states) for code in
                 self.snapshot['profiles'].keys() | self.snapshot['configs'].keys() |
                 self.snapshot['directory'].keys() | self.host.states.keys()}
        grid.replace([(code, ('', name, code)) for code,name in names.items()])
        layout.addWidget(grid, 1)
        row = QHBoxLayout()
        row.addWidget(button('取消', dialog.reject))
        go = button('核对采用范围', dialog.accept, True)
        row.addWidget(go)
        layout.addLayout(row)
        go.setEnabled(False)
        grid.model.changed.connect(lambda: go.setEnabled(bool(grid.model.checked)))
        from table_readability import fit_window
        fit_window(dialog, 760, 560)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            from parameter_preset_ui import choose_preset
            self.operate(lambda: choose_preset(self, self.host, [c for c in names if c in grid.model.checked],
                                              'defaults', preset_id=key[0]))
            self.operate(self.entered)


class GlobalRules(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(button('维护全局分类映射', self.edit, True))
        row.addWidget(button('查看系统标准与固定规则', self.standard))
        row.addStretch()
        layout.addLayout(row)
        self.note = label('', 'muted')
        layout.addWidget(self.note)
        self.table, self.model = grid(self, ('商品分类', '目标分类组', '来源'))
        layout.addWidget(self.table, 1)

    def entered(self):
        snap = maintenance.mapping_snapshot(self.host.work_repository.path)
        current, mapping = snap['current'], snap['mapping']
        if mapping is None:
            origin = '旧门店映射待统一'
        elif current:
            origin = f"全局映射 V{current['revision']:03d} · {current['saved']}"
        elif snap['variants']:
            origin = '沿用一致的旧门店映射'
        else:
            origin = '系统标准映射'
        groups = '、'.join(parameter_schema.standard()['weight_profiles'])
        self.note.setText(f'{origin} · 系统标准包含分类组 {groups}')
        self.model.replace([(k, v, origin) for k, v in (mapping or {}).items()])

    def edit(self):
        from parameter_maintenance_ui import open_mapping
        open_mapping(self, self.host)
        self.entered()

    def standard(self):
        actions.view_preset(self.host, parameter_presets.resolve({'presets': []}, 'standard'))


class StrategyHistory(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(button('门店默认变更 / 撤销 / 恢复', lambda: open_history(self, self.host), True))
        row.addWidget(button('查看参数方案版本', lambda: host.configuration_scenes['parameters'].tabs.show_page('参数方案库')))
        row.addStretch()
        layout.addLayout(row)
        layout.addWidget(label('分类映射变更', 'consoleHeading'))
        self.events = EventPage(self, host.work_repository.path, 'mapping')
        layout.addWidget(self.events, 1)

    def entered(self):
        self.events.entered()
