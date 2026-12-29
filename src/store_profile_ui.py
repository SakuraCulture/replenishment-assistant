"""Independent store-profile workspace. It only reads existing replenishment settings."""
import getpass
from collections import Counter
from sqlite3 import Error as SQLiteError

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLineEdit, QMessageBox, QScrollArea, QVBoxLayout, QWidget,
)

from business_ui import grid, run
from interaction_ui import review_rows, show_rows
from runtime_support import Cancelled
from store_profile_dialogs import (
    BatchEditor, ProfileEditor, TemplateList, as_text, history,
)
from store_profile_xlsx import read_edits, write
from store_profiles import FIELDS, REQUIRED, STATUSES, Repository, missing, prepare, template_adoption
from store_profile_query import query, roster, schedule_scopes
from ui_controls import button, label
from configuration_data import budget, preset_caption, store_context, supply
from configuration_ui import Board, SelectionModel, fit_dialog, heading
from daily_desk import Brief, menu_button
from fulfillment_widgets import Metrics
from store_directory_ui import DirectorySync, recent_failure, show_history, time_text


PRIMARY_CAPTIONS = {'province': '全部省份', 'store_type': '全部店型', 'status': '全部状态',
                    'primary': '全部主供仓'}


FILTER_LABELS = {
    'query': '编码或名称',
    'province': '经营省份', 'city': '经营城市', 'district': '经营区县',
    'store_type': '门店类型', 'template': '参考模板', 'status': '经营状态',
    'primary': '主供仓', 'supply_state': '供货关系', 'frequency': '定时执行频次',
    'preset_name': '参数方案', 'plan': '补货计划', 'strategy': '当前生效商品策略',
    'completeness': '档案状态', 'missing': '缺失字段',
    'reference_min': '参考SKU最小', 'reference_max': '参考SKU最大',
    'target_min': '目标SKU最小', 'target_max': '目标SKU最大',
    'funds_min': '库存资金最小（元）', 'funds_max': '库存资金最大（元）',
    'goal_state': '经营目标设置情况', 'unset': '单店目标SKU未设置',
}


class ProfileRows(SelectionModel):
    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role == Qt.ItemDataRole.UserRole and self.headers[index.column()] == '资金目标':
            value = self.rows[index.row()][index.column()]
            return -1.0 if value == '未设置' else float(value)
        return super().data(index, role)


def open_page(host, code=None):
    page = getattr(host, 'store_profile_scene', None)
    if page is None:
        page = Page(host)
        host.store_profile_scene = page
        host.sections.addWidget(page)
    host.show_section(host.sections.indexOf(page))
    page.call(page.refresh)
    if code:
        page.focus(code)
    return page


class Page(QWidget):
    configuration_route = 'stores'

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.repo = Repository(host.work_repository.path)
        self.snapshot = None
        self.visible = []
        self.filters = {}
        self.active_filters = {}
        self.contexts = {}
        self.schedules = {}
        self.directory_rows = {}
        self.active_strategy_codes = None
        self.summary_code = None
        self.setObjectName('storeProfilePage')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        self.buttons = {}
        for title, action in (
            ('批量初始化', self.initialize), ('待核门店', self.pending),
            ('编辑门店档案', self.edit), ('查看档案历史', self.profile_history),
        ):
            self.buttons[title] = button(title, lambda checked=False, fn=action: self.call(fn))
        tools = menu_button('维护工具', [
            ('继续自动建档', lambda: self.call(self.resume_association)),
            ('批量初始化', self.buttons['批量初始化']),
            ('待核门店', self.buttons['待核门店']),
            ('查看门店分布', lambda: self.call(self.distribution)),
            ('查看档案历史', self.buttons['查看档案历史']),
        ])
        for entry in ('批量初始化', '待核门店', '查看档案历史'):
            self.buttons[entry].setParent(self)
            self.buttons[entry].hide()
        new = button('新建档案', lambda: self.call(self.add), True)
        new.setAccessibleName('新增门店档案')
        heading(layout, '门店档案', (
            button('刷新本地', lambda: self.call(self.refresh)),
            button('门店模板管理', lambda: self.call(self.templates)),
            tools,
            button('同步门店目录', lambda: self.call(self.sync_directory)),
            new,
        ))
        status = QHBoxLayout()
        self.directory_note = Brief()
        status.addWidget(self.directory_note, 1)
        status.addWidget(button('查看关联结果', lambda: self.call(self.associations)))
        status.addWidget(button('查看同步记录', lambda: self.call(self.directory_history)))
        layout.addLayout(status)
        self.metrics = Metrics(('目录门店', '已建档', '营业中', '筹备中', '待完善', '目录外待核'), '门店档案覆盖与完善情况')
        layout.addWidget(self.metrics)
        self.summary = Brief('')
        self.summary.setObjectName('muted')
        layout.addWidget(self.summary)
        layout.addLayout(self.filter_controls())

        columns = (
            ('checked', '选', 30), ('name', '门店名称', 164), ('code', '门店编码', 85),
            ('store_type', '店型', 60), ('primary', '主供仓', 65), ('frequency', '定时频次', 76),
            ('target', '目标SKU', 68), ('funds', '资金目标', 70),
            ('status', '经营状态', 72), ('completeness', '档案状态', 80), ('city', '城市', 72),
            ('province', '省份', 85), ('district', '区县', 85), ('template', '参考模板', 136),
            ('reference', '参考SKU', 75),
            ('supply', '供货关系', 135), ('budget', '默认预算', 105), ('policy', '参数方案', 140),
            ('directory_name', '翱象目录名称', 190),
            ('identity', '门店身份', 108), ('parameters', '补货参数来源', 140),
            ('holding', '商品策略记录', 104), ('orders', '历史订单', 90),
        )
        views = {
            '经营档案': ('name', 'code', 'identity', 'completeness', 'parameters', 'holding',
                         'primary', 'city', 'store_type', 'status', 'frequency', 'target', 'funds'),
            '关联资料': ('name', 'code', 'identity', 'completeness', 'parameters', 'holding', 'orders',
                        'directory_name', 'supply', 'budget', 'policy'),
            '地理分布': ('name', 'code', 'province', 'city', 'district', 'store_type'),
            '经营目标': ('name', 'code', 'template', 'reference', 'target', 'funds', 'store_type'),
            '供应配置': ('name', 'code', 'supply', 'frequency', 'budget', 'policy'),
            '档案完整性': ('name', 'code', 'status', 'completeness', 'template', 'target'),
            '全部字段': tuple(col[0] for col in columns),
        }
        groups = (('all', '全部门店'), ('incomplete', '档案待完善'), ('unset', '目标未设置'),
                  *((status, status) for status in STATUSES), ('dual', '双仓供货'), ('route', '供货待核'),
                  ('pending', '目录外待核'), ('unbuilt', '目录内未建档'))
        self.board = Board(self, 'storeProfiles', '门店清单', columns, groups, details=True,
                           action=lambda: self.call(self.details), action_text='查看完整档案', field_views=views,
                           model_factory=ProfileRows, panel_thresholds=(745, 1140),
                           selection_actions=[('勾选本页', self.check_page),
                                              ('勾选全部筛选结果', lambda: self.board.check_filtered()),
                                              ('查看筛选外已选门店', self.outside_selection),
                                              ('清空勾选', lambda: self.board.clear())])
        if 'fields' not in self.board.pref:
            self.board.set_fields(views['经营档案'], save=False)
        self.table, self.model = self.board.table, self.board.model
        reading = self.table.reading_controller
        reading.initial_widths = tuple(width for _, _, width in columns)
        reading.headers = None
        reading.apply()
        self.table.doubleClicked.connect(lambda *_: self.call(self.details))
        self.board.focused.connect(self.actions_state)
        self.board.model.changed.connect(self.actions_state)
        self.board.grouped.connect(self.filter)
        self.board.toolbar.insertWidget(1, menu_button('导入 / 导出', [
            ('批量导入', lambda: self.call(self.import_book)),
            ('导出维护表', lambda: self.call(self.export_profiles)),
            ('导出筛选名单', lambda: self.call(self.export_scope)),
        ]))
        self.board.toolbar.insertWidget(2, menu_button('商品经营策略', [
            ('查看所选门店生效策略', lambda: self.call(self.product_strategy)),
            ('用筛选结果新建策略', lambda: self.call(lambda: self.product_strategy(for_filter=True))),
        ]))
        self.board.toolbar.insertWidget(3, menu_button('单店操作', [
            ('复制门店编码', lambda: self.call(self.copy_code)),
            ('查看补货配置', lambda: self.call(lambda: self.details(tab='补货配置'))),
            ('进入新店开业', lambda: self.call(self.open_opening)),
        ]))
        self.strategy_button = button('查看商品经营策略', lambda: self.call(self.product_strategy))
        self.board.summary.layout().addWidget(self.strategy_button)
        from joined_filter_ui import bind_cells, Field
        self.joined = bind_cells('store.profiles',self,layout,self.table,[label for _,label,_ in columns],
            self.filter,scope='在当前分组及档案范围内筛选 · 勾选跨筛选保留',detail=self.board.summary,
            rows=lambda:(self.table_row(r) for r in self.directory_rows.values()),
            mapping={3:Field('store_type','店型','enum'),4:Field('primary','主供仓','enum'),
                     7:Field('funds','资金目标','money','元'),9:Field('status','档案状态','enum'),
                     10:Field('city','城市','enum'),15:Field('supply','供货关系','enum')},
            pins=('city','primary','funds'),
            extra_fields=(Field('supply_state','供货类型','enum',choices=('单仓供货','双仓供货','供货待核')),
                          Field('secondary','次供仓','enum',choices=('山东仓','河北仓')),
                          Field('member_plans','所属补货计划','tags',aliases='门店分组 计划标签'),
                          Field('strategy','当前生效商品策略','enum',choices=('已配置','未配置')),
                          Field('goal_state','经营目标设置情况','enum',choices=('全部已设置','部分已设置','全部未设置')),
                          Field('missing','档案缺失字段','tags',choices=tuple(FIELDS[k] for k in REQUIRED)),
                          Field('stockout_target','目标缺货率','number','%'),
                          Field('turnover_target','目标周转天数','number','天')),
            extra_choices=lambda key:({p['name'] for p in (self.snapshot or {}).get('plan_records',{}).values()}
                                      if key=='member_plans' else ()))
        layout.addWidget(self.board, 1)

        self.feedback = Brief('')
        self.feedback.setObjectName('muted')
        layout.addWidget(self.feedback)
        self.scope_note = Brief('')
        self.scope_note.setObjectName('muted')
        self.batch_button = button('批量设置', lambda: self.call(self.batch), True)
        self.adopt_button = button('批量采用参考值', lambda: self.call(self.adopt))
        self.export_button = button('导出筛选名单', lambda: self.call(self.export_footer))
        self.detail_button = button('查看完整档案', lambda: self.call(self.selected_details))
        footer = QHBoxLayout()
        footer.addWidget(self.scope_note, 1)
        footer.addWidget(self.buttons['编辑门店档案'])
        for control in (self.detail_button, self.export_button, self.adopt_button, self.batch_button):
            footer.addWidget(control)
        layout.addLayout(footer)

    def filter_controls(self):
        query = QHBoxLayout()
        visible = ('query', 'province', 'store_type', 'status', 'primary')
        for key, caption in FILTER_LABELS.items():
            if key == 'unset':
                widget = QCheckBox(caption)
                widget.toggled.connect(self.filter)
            elif key == 'query' or key.endswith(('_min', '_max')):
                widget = QLineEdit()
                widget.setPlaceholderText('搜索名称 / 编码' if key == 'query' else '可留空')
                widget.textChanged.connect(self.filter)
                if key == 'query':
                    widget.setClearButtonEnabled(True)
            else:
                widget = QComboBox()
                widget.setToolTip(caption)
                widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                widget.setMinimumContentsLength(6)
                widget.currentIndexChanged.connect(self.filter)
            widget.setAccessibleName(caption)
            self.filters[key] = widget
            if key in visible:
                query.addWidget(widget, int(key == 'query'))
            else:
                widget.setParent(self)
                widget.hide()
        self.advanced = QDialog(self)
        self.advanced.setWindowTitle('门店档案 · 高级筛选')
        advanced_layout = QVBoxLayout(self.advanced)
        pane = QScrollArea()
        pane.setWidgetResizable(True)
        pane.setFrameShape(QScrollArea.Shape.NoFrame)
        advanced_layout.addWidget(pane, 1)
        content = QWidget()
        form = QFormLayout(content)
        pane.setWidget(content)
        for key, widget in self.filters.items():
            if key not in visible:
                form.addRow(FILTER_LABELS[key], widget)
                widget.show()
        advanced_layout.addWidget(button('完成', self.advanced.accept, True))
        query.addWidget(button('更多筛选', self.open_advanced))
        query.addWidget(button('清空筛选', self.clear_filters))
        return query

    def open_advanced(self):
        fit_dialog(self.advanced, 500, 560)
        self.advanced.exec()

    def clear_filters(self):
        if self.joined.plan: self.joined.clear()
        for widget in self.filters.values():
            with QSignalBlocker(widget):
                if isinstance(widget, QLineEdit):
                    widget.clear()
                elif isinstance(widget, QCheckBox):
                    widget.setChecked(False)
                else:
                    widget.setCurrentIndex(0)
        with QSignalBlocker(self.board.group_list):
            self.board.group_list.setCurrentRow(0)
        self.filter()

    def focus(self, code):
        if not self.board.focus(code):
            self.clear_filters()
            self.board.focus(code)
        self.actions_state()

    def sync_directory(self):
        self.refresh()
        DirectorySync(self).exec()

    def directory_history(self):
        self.refresh()
        show_history(self, self.snapshot['directory_file'], self.repo.path.parent)

    def check_page(self):
        table = self.table
        first = max(0, table.rowAt(0))
        last = table.rowAt(table.viewport().height() - 1)
        if last < 0:
            last = self.board.proxy.rowCount() - 1
        keys = {self.board.row_key(self.board.proxy.index(i, 0)) for i in range(first, last + 1)}
        self.model.checked.update(keys.intersection(self.snapshot['profiles']))
        self.model.selection_changed()

    def outside_selection(self):
        codes = sorted(self.model.checked.difference(self.model.keys))
        profiles = self.snapshot['profiles']
        show_rows(self, '筛选外已选门店', ('门店编码', '门店名称', '经营状态'),
                  [(code, profiles[code]['name'], profiles[code]['status'] or '未设置') for code in codes],
                  f'{len(codes)} 家筛选外门店仍在勾选范围。')

    def call(self, action):
        try:
            return action()
        except Cancelled:
            self.feedback.update_text('已取消')
        except Exception as exc:
            QMessageBox.warning(self, '门店档案', str(exc))

    def refresh(self):
        self.snapshot = self.repo.snapshot(linked=True)
        self.active_strategy_codes = None
        try:
            self.schedules = schedule_scopes(self.repo.path, self.snapshot['plan_records'])
            self.schedule_error = ''
        except (OSError, ValueError, RuntimeError, KeyError, SQLiteError) as exc:
            self.schedules, self.schedule_error = {}, f'定时频次待核 · {exc}'
        self.directory_rows = roster(self.snapshot, schedules=self.schedules)
        self.contexts.clear()
        self.summary_code = None
        profiles = list(self.snapshot['profiles'].values())
        complete = sum(not missing(row) for row in profiles)
        rate = f'{complete/len(profiles):.0%}' if profiles else '—'
        targets = [row['target'] for row in profiles if row['target'] is not None]
        target_summary = f'{len(targets)} 家 · 合计 {sum(targets):,}' if targets else '暂无'
        directory = self.snapshot['directory']
        covered = len(self.snapshot['profiles'].keys() & directory.keys())
        coverage = f'{covered/len(directory):.0%}' if directory else '—'
        self.metrics.set({'目录门店': len(directory) if directory else '—', '已建档': len(profiles),
                          '营业中': sum(row['status'] == '营业中' for row in profiles),
                          '筹备中': sum(row['status'] == '筹备中' for row in profiles),
                          '待完善': len(profiles)-complete, '目录外待核': len(self.snapshot['pending'])})
        local_count = sum(r.get('local_verified',False) for r in self.directory_rows.values())
        self.summary.update_text(f'目录建档覆盖 {coverage} · 本机历史核实 {local_count} 家 · 档案完整 {complete} 家（{rate}） · 目标SKU {target_summary}')
        manifest = self.snapshot['directory_file']
        if manifest:
            note = (f"翱象目录 · {manifest.get('source', {}).get('name', '已保存目录')} · "
                    f"最近成功 {time_text(manifest.get('saved_at'))} · 版本 {manifest['version'][:12]}")
        else:
            note = self.snapshot['directory_error']
        if recent_failure(self.repo.path.parent, manifest):
            note = '最近同步失败 · ' + note
        if manifest:
            from store_links import describe
            note = '目录内'+describe(self.snapshot['association']) + ' · ' + note
        self.directory_note.update_text(note)
        self.directory_note.setToolTip(note)
        options = {key: [(value, value) for value in sorted({row[key] for row in self.directory_rows.values() if row[key]})]
                   for key in ('province', 'city', 'district', 'store_type', 'status', 'primary',
                               'frequency', 'supply_state', 'preset_name')}
        options['strategy'] = [(value, value) for value in ('已配置', '未配置')]
        options['goal_state'] = [(value, value) for value in ('全部已设置', '部分已设置', '全部未设置')]
        options['plan'] = [(value, value) for value in sorted({p['name'] for p in self.snapshot['plan_records'].values()})]
        templates = {row['template']['id']: row['template']['name'] for row in profiles if row['template']}
        templates.update({tid: value['name'] for tid, value in self.snapshot['templates'].items()})
        options['template'] = sorted(((title, tid) for tid, title in templates.items()))
        options['missing'] = [(FIELDS[key], key) for key in REQUIRED]
        options['completeness'] = [(value, value) for value in ('档案完整', '待完善')]
        for key, values in options.items():
            box = self.filters[key]
            selected = box.currentData()
            block = QSignalBlocker(box)
            box.clear()
            box.addItem(PRIMARY_CAPTIONS.get(key, '全部'), '')
            for title, value in values:
                box.addItem(title, value)
            box.setCurrentIndex(max(0, box.findData(selected)))
            del block
        self.filter()

    def _filters(self):
        values = {}
        for key, widget in self.filters.items():
            value = (widget.isChecked() if isinstance(widget, QCheckBox) else
                     widget.currentData() if isinstance(widget, QComboBox) else widget.text().strip())
            if value:
                values[key] = value
        return values

    def filter(self, *_):
        if self.snapshot is None:
            return
        values = self._filters()
        group = self.board.group()
        if group == 'incomplete':
            values['completeness'] = '待完善'
        elif group == 'unset':
            values['unset'] = True
        elif group in STATUSES:
            values['status'] = group
        elif group == 'dual':
            values['supply_state'] = '双仓供货'
        elif group == 'route':
            values['supply_state'] = '供货待核'
        try:
            if (values.get('strategy') or 'strategy' in self.joined.plan.used) and self.active_strategy_codes is None:
                from product_strategies import Repository as Strategies
                from work_repository import today
                self.active_strategy_codes = Strategies(self.repo.path).active_stores(today())
                self.directory_rows = roster(self.snapshot, schedules=self.schedules,
                                             active_strategies=self.active_strategy_codes)
            pending = {item['code']: item for item in self.snapshot['pending']}
            if group == 'pending':
                all_rows = [self.directory_rows.get(code) or self._pending_row(item) for code, item in pending.items()]
            elif group == 'unbuilt':
                all_rows = [self.directory_rows[code] for code in self.snapshot['directory']
                            if code not in self.snapshot['profiles']]
            else:
                all_rows = [self.directory_rows[code] for code in
                            dict.fromkeys((*self.snapshot['profiles'], *self.snapshot['directory']))]
            matched = query(all_rows, values)
            matched = self.joined.match(matched,self.joined_record,lambda r:r['code'])
        except (ValueError, OSError, RuntimeError, SQLiteError) as exc:
            if self.joined.session.pending:
                self.joined.fail(str(exc))
            self.feedback.update_text(str(exc))
            self.table.setEnabled(False)
            self.active_filters = None
            self.actions_state()
            return
        self.active_filters = values
        self.table.setEnabled(True)
        self.visible = [self.snapshot['profiles'][row['code']] for row in matched if row['archived']]
        rows = [(row['code'], self.table_row(row)) for row in matched]
        self.board.replace(rows, self.snapshot['profiles'])
        if rows:
            note = self.schedule_error
        elif group == 'pending' and not self.snapshot['directory']:
            note = '尚无有效目录 · 可同步后核对目录外门店。'
        elif not self.snapshot['profiles'] and group == 'all' and not values:
            note = ('尚无档案 · 可从目录选店、批量初始化，或手动新建。' if self.snapshot['directory']
                    else '尚无档案 · 可同步已有目录，或使用正式编码手动新建。')
        else:
            note = '当前分组及条件无匹配门店 · 可清空筛选。'
        self.feedback.update_text(note)

    def joined_record(self,row):
        from store_profiles import TARGETS
        from joined_fields import fact
        facts=fact(self.joined.fields,self.table_row(row),needed=self.joined.plan.used)
        count=sum(row.get(k) is not None for k in TARGETS)
        facts.update(supply_state=row.get('supply_state'),secondary=row.get('secondary') or None,
                     member_plans=row.get('plan_names'),strategy=row.get('strategy') if self.active_strategy_codes is not None else None,
                     goal_state='全部已设置' if count==len(TARGETS) else '部分已设置' if count else '全部未设置',
                     missing=tuple(FIELDS[k] for k in missing(row)),
                     stockout_target=row.get('stockout_target'),turnover_target=row.get('turnover_target'))
        return facts

    def _pending_row(self, item):
        code = item['code']
        names = '／'.join(item['names']) or code
        return roster({**self.snapshot, 'directory': {}, 'profiles': {},
                       'configs': {code: {'name': names}}})[code] | {'outside': True}

    def table_row(self, row):
        template = row['current_template']
        config = self.snapshot['configs'].get(row['code']) or {}
        ui = config.get('ui', {})
        preset = config.get('preset', {})
        state = ('未建档' if not row['archived'] else
                 '待完善' if missing(row) else '档案完整')
        links = self.snapshot['linked'].get(row['code'],{})
        return ('', row['name'], row['code'], row['store_type'], row['primary'],
                row['frequency'] if not self.schedule_error else '待核',
                row['target'] if row['target'] is not None else '未设置',
                row['funds_target'] if row['funds_target'] is not None else '未设置',
                row['status'], state, row['city'], row['province'], row['district'],
                f"{template['name']} · V{template['revision']:03d}" if template else '未关联',
                template.get('reference', '未设置'),
                supply(ui), budget(ui), preset_caption(preset) if preset and not preset.get('implicit_default') else '未设置',
                row['directory_name'],row['identity_state'],self.parameter_state(row['code']),
                links.get('商品经营策略',0),links.get('历史订单',0))

    def parameter_state(self, code):
        config = self.snapshot['configs'].get(code)
        if config is None:
            return '沿用原默认规则' if code not in self.snapshot['configs'] else '配置待核'
        preset = config.get('preset') or {}
        if preset.get('implicit_default'):
            return '沿用原默认规则'
        if preset.get('id') and not preset.get('builtin'):
            return '采用方案 · '+preset.get('name','待核')
        return '独立补货配置'

    def resume_association(self):
        from store_reconcile import resume
        result = run(self,resume,(self.repo.path.parent,),'按原目录及可信历史继续自动建档')
        self.refresh()
        self.feedback.update_text(result or '请先同步完整目录')

    def associations(self):
        from store_links import describe
        data = self.snapshot
        rows = []
        for code, row in self.directory_rows.items():
            refs = data['linked'].get(code,{})
            rows.append((code,row['name'],row['identity_state'],'已建档' if row['archived'] else '未建档',
                         self.parameter_state(code),refs.get('商品经营策略',0),len(row['plan_names']),
                         refs.get('历史订单',0),row['identity_error'] or row.get('strategy_block') or '、'.join(row.get('local_sources') or refs)))
        for item in data['pending']:
            if item['code'] not in self.directory_rows:
                rows.append((item['code'],'／'.join(item['names']),'目录外待核','未建档','—','—','—','—',
                             data.get('continuity',{}).get(item['code'],{}).get('reason') or '、'.join(item['sources'])))
        directory = data['directory']
        linked = sum('商品经营策略' in data['linked'].get(s,{}) for s in directory)
        configured = len(data['configs'].keys() & directory.keys())
        note = (describe(data['association'])+f" · 目录内有策略记录 {linked} 家（含停用与到期） · "
                f"有独立配置 {configured} 家 · 沿用原选择机制 {len(directory)-configured} 家。"
                "自动关联只补档案，不写策略、补货参数或订单。")
        show_rows(self,'门店资料关联结果',('门店编码','本机名称','身份','经营档案','参数来源','策略记录',
                  '所属计划','历史订单','资料或待核原因'),rows,note)

    def selected(self):
        if self.active_filters is None:
            return []
        return [row for key, row in self.snapshot['profiles'].items()
                if key in self.board.model.checked]

    def current_profile(self):
        if self.snapshot is None or self.active_filters is None:
            return None
        return self.snapshot['profiles'].get(self.board.current())

    def active_profile(self):
        selected = self.selected() if self.snapshot else []
        return selected[0] if len(selected) == 1 else self.current_profile() if not selected else None

    def context(self, code):
        if code not in self.contexts:
            self.contexts[code] = store_context(self.repo.path, code)
        return self.contexts[code]

    def actions_state(self, *_):
        current = self.current_profile()
        self.strategy_button.setEnabled(bool(self.snapshot and self.board.current() in self.directory_rows))
        selected = self.selected() if self.snapshot else []
        single = self.active_profile()
        for key in ('编辑门店档案', '查看档案历史'):
            self.buttons[key].setEnabled(single is not None)
        self.buttons['编辑门店档案'].setVisible(single is not None and len(selected) < 2)
        self.detail_button.setVisible(len(selected)<2 and (single is not None or
                                      bool(self.board.current() and self.board.current() in self.directory_rows)))
        ready = bool(self.snapshot and not self.snapshot['directory_error'])
        self.buttons['批量初始化'].setEnabled(ready)
        self.buttons['待核门店'].setEnabled(ready)
        self.batch_button.setVisible(bool(selected))
        self.adopt_button.setVisible(bool(selected))
        self.export_button.setEnabled(self.active_filters is not None and bool(selected or self.visible))
        self.export_button.setText('导出所选名单' if selected else '导出筛选名单')
        self.scope_note.update_text(self.board.selection_caption())
        code = self.board.current() or ''
        if code == self.summary_code:
            return
        self.summary_code = code
        title, summary = '门店档案摘要', []
        if current:
            title = current['name'] + ' · 档案'
            row = self.directory_rows[code]
            summary = [('门店编码', code), ('经营状态', current['status']),
                       ('门店类型', current['store_type']), ('单店目标SKU', current['target']),
                       ('库存资金目标', current.get('funds_target')), ('主供仓', row['primary']),
                       ('定时频次', '待核' if self.schedule_error else row['frequency']),
                       ('档案状态', '待完善' if missing(current) else '档案完整'),
                       ('缺失字段', '、'.join(FIELDS[key] for key in missing(current)) or '已完善')]
            if row['outside']:
                summary.append(('平台目录', '当前目录未收录，外部操作仍需核验'))
            elif row['directory_name'] and row['directory_name'] != current['name']:
                summary.append(('翱象目录名称', row['directory_name']))
        elif code:
            title = self.directory_rows.get(code, {}).get('name') or code
            summary = [('门店编码', code), ('档案状态', '未建档')]
        if code in self.directory_rows:
            row = self.directory_rows[code]
            summary = [('门店身份', row['identity_error'] or row['identity_state']),
                       ('策略维护', row.get('strategy_block') or ('沿用本机身份' if row['local_verified'] else '按原店核对')),
                       ('参数来源',self.parameter_state(code)), *summary]
            refs = self.snapshot['linked'].get(code,{})
            summary.extend([('商品策略记录',str(refs.get('商品经营策略',0))+' 条（含历史）'),
                            ('所属计划',len(row['plan_names'])),('历史订单',refs.get('历史订单',0))])
        self.board.summary.action.setText('查看完整档案' if current or not code or code in self.directory_rows else '核对身份')
        self.board.summary.set_details(title, summary, bool(code))

    def distribution(self):
        profiles = self.snapshot['profiles'].values()
        area = Counter(row['province'] or '待补录' for row in profiles)
        cities = Counter(f"{row['province']} / {row['city']}" for row in profiles if row['province'] and row['city'])
        types = Counter(row['store_type'] or '待补录' for row in profiles)
        rows = [('省份', name, count) for name, count in area.most_common()]
        rows += [('城市', name, count) for name, count in cities.most_common()]
        rows += [('店型', name, count) for name, count in types.most_common()]
        show_rows(self, '门店分布', ('分布项目', '名称', '门店数'), rows)

    def templates(self):
        TemplateList(self, self.repo).exec()
        self.refresh()

    def _commit(self, proposal, actor):
        if not proposal['changes']:
            self.feedback.update_text('当前档案已是所填值')
            return
        saved = run(self, self.repo.commit, (proposal, actor), '保存门店档案')
        self.refresh()
        self.feedback.update_text(f'已保存 {len(saved)} 家门店档案')

    def preview(self, proposal, actor=None, read_errors=()):
        differences = []
        for change in proposal['changes']:
            for key, (before, after) in change['difference'].items():
                if change['before'] is None and (after is None or after == ''):
                    continue
                differences.append((change['row'] or '', change['code'], FIELDS[key],
                                    as_text(before), as_text(after), '可保存'))
        errors = [*read_errors, *proposal['errors']]
        differences.extend((error['row'] or '', error['code'], '—', '—', '—', error['reason'])
                           for error in errors)
        count = len(proposal['changes'])
        field_count = len(differences) - len(errors)
        if not differences:
            self.feedback.update_text('没有需保存的档案变更')
            return
        action = f'确认保存 {count} 家有效变更' if count else None
        note = f'{count} 家可保存 · {field_count} 项字段变化 · {len(errors)} 条异常 · 确认范围以表内「可保存」为准。'
        if any(change['before'] for change in proposal['changes']):
            note += ' 各店保留差异表未列出的字段。'
        if not review_rows(self, '核对门店档案变更', ('原表行', '门店编码', '变更字段', '原值',
                                                    '新值', '核对结果'), differences, note, action):
            return
        if actor is None:
            actor, accepted = QInputDialog.getText(self, '保存门店档案', '维护人员', text=getpass.getuser())
            if not accepted:
                return
        self._commit(proposal, actor)

    def initialize(self):
        self.preview(self.repo.initialize_plan())

    def _editor(self, profile=None, **kwargs):
        dialog = ProfileEditor(self, self.snapshot, profile, **kwargs)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.existing_code:
                self.focus(dialog.existing_code)
                self.details(dialog.existing_code)
            else:
                self._commit(dialog.proposal, dialog.actor.text())
                if dialog.proposal['changes']:
                    self.focus(dialog.proposal['changes'][0]['code'])

    def add(self):
        self._editor(mode='create')

    def edit(self):
        if row := self.active_profile():
            self._editor(row)

    def copy_code(self):
        if code := self.board.current():
            QApplication.clipboard().setText(code)
            self.feedback.update_text(f'已复制门店编码 {code}')

    def open_opening(self, code=None):
        if row := self.snapshot['profiles'].get(code or self.board.current()):
            from special_ui import open_desk
            return open_desk(self.host, 'opening', store=row['code'])

    def selected_details(self):
        if row := self.active_profile():
            self.details(row['code'])
        elif not self.selected():
            self.details()

    def pending(self):
        rows = self.snapshot['pending']
        dialog = QDialog(self)
        dialog.setObjectName('pendingStoreProfiles')
        dialog.setWindowTitle('目录外待核门店')
        dialog.resize(950, 520)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('比对原门店编码与最新目录。已有档案可直接核对身份及经营状态。'))
        headers = ('门店编码', '已知名称', '档案状态', '单店补货配置', '关联补货预案')
        table, _ = grid(dialog, headers, [(item['code'], '／'.join(item['names']),
                                           '已有档案' if item['archived'] else '待补建',
                                           '有' if item['configured'] else '—',
                                           '、'.join(item['plans'])) for item in rows])
        layout.addWidget(table, 1)
        def open_selected():
            index = table.currentIndex().row()
            if index < 0:
                return
            item = rows[index]
            dialog.accept()
            self.call(lambda: self.details(item['code']))
        actions = QHBoxLayout()
        confirm = button('核对并查看', open_selected, True)
        confirm.setAccessibleName('确认补档')
        confirm.setEnabled(bool(rows))
        actions.addWidget(confirm)
        actions.addWidget(button('关闭', dialog.reject))
        layout.addLayout(actions)
        dialog.exec()

    def details(self, code=None, tab=None):
        code = code or self.board.current()
        if not code:
            return
        if code in self.snapshot['profiles'] or code in self.snapshot['directory']:
            from configuration_store_detail import StoreDetail
            dialog = StoreDetail(self, code)
            if tab:
                dialog.tabs.show_page(tab)
            dialog.exec()
            self.refresh()
        elif item := next((value for value in self.snapshot['pending'] if value['code'] == code), None):
            seed = {'code': code, 'name': item['names'][0] if len(item['names']) == 1 else ''}
            self._editor(seed=seed, mode='confirm')

    def product_strategy(self, *, for_filter=False):
        from product_strategy_ui import open_for_store
        if for_filter:
            codes = tuple(self.board.model.keys)
            if not codes or self.board.group() == 'pending':
                raise ValueError('请选择有效的门店档案筛选结果')
            open_for_store(self.host, new_scope=codes)
        elif self.board.current() in self.directory_rows:
            open_for_store(self.host, self.board.current())

    def profile_history(self):
        if row := self.active_profile():
            history(self, self.repo, row['code'])

    def batch(self):
        selected = self.selected()
        if not selected:
            raise ValueError('请先选择要批量维护的门店')
        dialog = BatchEditor(self, self.snapshot, len(selected))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values()
        edits = [{'code': row['code'], 'values': values} for row in selected]
        self.preview(prepare(self.snapshot, edits), dialog.actor.text())

    def adopt(self):
        selected = self.selected()
        if not selected:
            raise ValueError('请先选择要采用模板参考值的门店')
        edits, errors = [], []
        for row in selected:
            current = self.snapshot['templates'].get((row['template'] or {}).get('id'))
            try:
                link = {key: current[key] for key in ('id', 'revision')} if current else None
                values = template_adoption(self.snapshot, link)
            except ValueError as exc:
                errors.append({'code': row['code'], 'row': None, 'reason': str(exc)})
                continue
            edits.append({'code': row['code'], 'values': values, 'adopt': dict.fromkeys(values, link)})
        self.preview(prepare(self.snapshot, edits), read_errors=errors)

    def import_book(self):
        source, _ = QFileDialog.getOpenFileName(self, '导入门店档案', '', 'Excel (*.xlsx)')
        if source:
            edits, errors = run(self, read_edits, (source, self.snapshot), '读取门店档案')
            self.preview(prepare(self.snapshot, edits), read_errors=errors)

    def _export(self, name, profiles, filters=None):
        target, _ = QFileDialog.getSaveFileName(self, '保存门店清单', name, 'Excel (*.xlsx)')
        if target:
            result = run(self, write, (target, profiles, filters), '导出门店资料')
            self.feedback.update_text(f'已导出 {len(profiles)} 家 · {result}')

    def export_profiles(self):
        self._export('门店档案维护.xlsx', list(self.snapshot['profiles'].values()))

    def export_footer(self):
        if selected := self.selected():
            self._export('所选门店名单.xlsx', selected, [('操作范围', '实际勾选门店，含筛选外')])
        else:
            self.export_scope()

    def export_scope(self):
        if self.active_filters is None:
            raise ValueError('请切换到有效的档案筛选范围')
        filters = [('门店分组', self.board.group_list.currentItem().text())]
        for key, value in self.active_filters.items():
            widget = self.filters[key]
            shown = widget.itemText(widget.findData(value)) if isinstance(widget, QComboBox) and widget.findData(value) >= 0 else '是' if value is True else value
            filters.append((FILTER_LABELS[key], shown))
        if self.joined.plan:
            filters.append(('组合筛选',self.joined.plan.describe()))
        self._export('门店筛选名单.xlsx', list(self.visible), filters)
