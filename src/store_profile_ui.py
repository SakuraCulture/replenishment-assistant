"""Independent store-profile workspace. It only reads existing replenishment settings."""
import getpass
from collections import Counter
from sqlite3 import Error as SQLiteError

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLineEdit, QMessageBox, QVBoxLayout, QWidget,
)

from business_ui import grid, run
from interaction_ui import review_rows, show_rows
from runtime_support import Cancelled
from store_profile_dialogs import (
    BatchEditor, ProfileEditor, TemplateList, as_text, history,
)
from store_profile_xlsx import read_edits, write
from store_profiles import FIELDS, REQUIRED, STATUSES, Repository, missing, prepare, select
from ui_controls import button, label
from configuration_data import budget, preset_caption, store_context, supply
from configuration_ui import Board, fit_dialog, heading
from daily_desk import Brief, menu_button
from fulfillment_widgets import Metrics


PRIMARY_CAPTIONS = {'province': '全部省份', 'store_type': '全部店型', 'status': '全部状态'}


FILTER_LABELS = {
    'province': '经营省份', 'city': '经营城市', 'district': '经营区县',
    'store_type': '门店类型', 'template': '参考模板', 'status': '经营状态',
    'completeness': '档案状态', 'missing': '缺失字段',
    'reference_min': '参考SKU最小', 'reference_max': '参考SKU最大',
    'target_min': '目标SKU最小', 'target_max': '目标SKU最大',
    'query': '编码或名称', 'unset': '目标未设置',
}


def open_page(host):
    page = getattr(host, 'store_profile_scene', None)
    if page is None:
        page = Page(host)
        host.store_profile_scene = page
        host.sections.addWidget(page)
    host.show_section(host.sections.indexOf(page))
    page.call(page.refresh)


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
        self.summary_code = None
        self.setObjectName('storeProfilePage')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        self.buttons = {}
        for title, action in (
            ('批量初始化', self.initialize), ('待核门店', self.pending),
            ('新增门店档案', self.add),
            ('编辑门店档案', self.edit), ('查看档案历史', self.profile_history),
        ):
            self.buttons[title] = button(title, lambda checked=False, fn=action: self.call(fn))
        tools = menu_button('维护工具', [
            ('批量初始化', self.buttons['批量初始化']),
            ('待核门店', self.buttons['待核门店']),
            ('新增门店档案', self.buttons['新增门店档案']),
            ('查看门店分布', lambda: self.call(self.distribution)),
            ('查看档案历史', self.buttons['查看档案历史']),
        ])
        for entry in ('批量初始化', '待核门店', '新增门店档案', '查看档案历史'):
            self.buttons[entry].setParent(self)
            self.buttons[entry].hide()
        heading(layout, '门店档案', (
            button('刷新', lambda: self.call(self.refresh)),
            button('门店模板管理', lambda: self.call(self.templates)),
            tools,
        ))
        self.metrics = Metrics(('目录门店', '已建档', '待完善', '目录外待核'), '门店档案覆盖与完善情况')
        layout.addWidget(self.metrics)
        self.summary = Brief('')
        self.summary.setObjectName('muted')
        layout.addWidget(self.summary)
        layout.addLayout(self.filter_controls())

        columns = (
            ('checked', '选', 38), ('name', '门店名称', 180), ('code', '门店编码', 119),
            ('province', '省份', 85), ('city', '城市', 87), ('district', '区县', 85),
            ('store_type', '店型', 83), ('template', '参考模板', 136),
            ('reference', '参考SKU', 75), ('target', '目标SKU', 78),
            ('status', '经营状态', 87), ('completeness', '档案状态', 93),
            ('supply', '供货关系', 135), ('budget', '默认预算', 105), ('policy', '参数方案', 140),
        )
        views = {
            '经营档案': ('name', 'code', 'city', 'store_type', 'target', 'status', 'completeness'),
            '地理分布': ('name', 'code', 'province', 'city', 'district', 'store_type'),
            '经营目标': ('name', 'code', 'template', 'reference', 'target', 'store_type'),
            '供应配置': ('name', 'code', 'supply', 'budget', 'policy'),
            '档案完整性': ('name', 'code', 'status', 'completeness', 'template', 'target'),
            '全部字段': tuple(col[0] for col in columns),
        }
        groups = (('all', '全部门店'), ('incomplete', '档案待完善'), ('pending', '目录外待核'),
                  *((status, status) for status in STATUSES), ('unset', '目标未设置'))
        self.board = Board(self, 'storeProfiles', '门店清单', columns, groups, details=True,
                           action=self.details, action_text='查看完整档案', field_views=views)
        if 'fields' not in self.board.pref:
            self.board.set_fields(views['经营档案'], save=False)
        self.table, self.model = self.board.table, self.board.model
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
        layout.addWidget(self.board, 1)

        self.feedback = Brief('')
        self.feedback.setObjectName('muted')
        layout.addWidget(self.feedback)
        self.scope_note = Brief('')
        self.scope_note.setObjectName('muted')
        self.batch_button = button('批量设置', lambda: self.call(self.batch))
        self.adopt_button = button('批量采用参考值', lambda: self.call(self.adopt))
        self.export_button = button('导出筛选名单', lambda: self.call(self.export_scope), True)
        footer = QHBoxLayout()
        footer.addWidget(self.scope_note, 1)
        footer.addWidget(self.buttons['编辑门店档案'])
        for control in (self.batch_button, self.adopt_button, self.export_button):
            footer.addWidget(control)
        layout.addLayout(footer)

    def filter_controls(self):
        query = QHBoxLayout()
        visible = ('query', 'province', 'store_type', 'status')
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
        form = QFormLayout(self.advanced)
        for key, widget in self.filters.items():
            if key not in visible:
                form.addRow(FILTER_LABELS[key], widget)
                widget.show()
        form.addRow(button('完成', self.advanced.accept))
        query.addWidget(button('更多筛选', self.open_advanced))
        query.addWidget(button('清空筛选', self.clear_filters))
        return query

    def open_advanced(self):
        fit_dialog(self.advanced, 500, 560)
        self.advanced.exec()

    def clear_filters(self):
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

    def call(self, action):
        try:
            return action()
        except Cancelled:
            self.feedback.update_text('已取消')
        except Exception as exc:
            QMessageBox.warning(self, '门店档案', str(exc))

    def refresh(self):
        self.snapshot = self.repo.snapshot()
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
        self.metrics.set({'目录门店': len(directory), '已建档': len(profiles),
                          '待完善': len(profiles)-complete, '目录外待核': len(self.snapshot['pending'])})
        self.summary.update_text(f'目录建档覆盖 {coverage} · 档案完整 {complete} 家（{rate}） · 目标SKU {target_summary}')
        options = {key: [(value, value) for value in sorted({row[key] for row in profiles if row[key]})]
                   for key in ('province', 'city', 'district', 'store_type', 'status')}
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
        try:
            self.visible = select(self.snapshot['profiles'].values(), values)
        except ValueError as exc:
            self.feedback.update_text(str(exc))
            self.table.setEnabled(False)
            self.active_filters = None
            self.actions_state()
            return
        self.active_filters = values
        pending = group == 'pending'
        self.table.setEnabled(True)
        if pending:
            self.visible = []
            words = values.get('query', '').lower().split()
            rows = [(item['code'], ('', '／'.join(item['names']) or item['code'], item['code'],
                                  '', '', '', '', '', '', '', '', '目录外待核', '', '', ''))
                    for item in self.snapshot['pending']
                    if all(word in (' '.join(item['names']) + ' ' + item['code']).lower() for word in words)]
        else:
            rows = [(row['code'], self.table_row(row)) for row in self.visible]
        self.board.replace(rows, self.snapshot['profiles'])
        self.feedback.update_text(('在维护工具中核对原编码并补档。' if pending else '') + self.snapshot['directory_error'])

    def table_row(self, row):
        template = row['template'] or {}
        config = self.snapshot['configs'].get(row['code']) or {}
        ui = config.get('ui', {})
        preset = config.get('preset', {})
        return ('', row['name'], row['code'], row['province'], row['city'], row['district'], row['store_type'],
                f"{template['name']} · V{template['revision']:03d}" if template else '未关联',
                template.get('reference', '未设置'),
                row['target'] if row['target'] is not None else '未设置',
                row['status'], '待完善' if missing(row) else '档案完整',
                supply(ui), budget(ui), preset_caption(preset) if preset and not preset.get('implicit_default') else '未设置')

    def selected(self):
        if self.active_filters is None or self.board.group() == 'pending':
            return []
        return [row for key, row in self.snapshot['profiles'].items()
                if key in self.board.model.checked]

    def current_profile(self):
        if self.snapshot is None or self.active_filters is None or self.board.group() == 'pending':
            return None
        return self.snapshot['profiles'].get(self.board.current())

    def context(self, code):
        if code not in self.contexts:
            self.contexts[code] = store_context(self.repo.path, code)
        return self.contexts[code]

    def actions_state(self, *_):
        current = self.current_profile()
        for key in ('编辑门店档案', '查看档案历史'):
            self.buttons[key].setEnabled(current is not None)
        ready = bool(self.snapshot and not self.snapshot['directory_error'])
        self.buttons['批量初始化'].setEnabled(ready)
        self.buttons['待核门店'].setEnabled(ready)
        selected = bool(self.selected()) if self.snapshot else False
        self.batch_button.setEnabled(selected)
        self.adopt_button.setEnabled(selected)
        self.export_button.setEnabled(self.active_filters is not None and self.board.group() != 'pending')
        self.scope_note.update_text(self.board.selection_caption())
        code = current['code'] if current else ''
        if code == self.summary_code:
            return
        self.summary_code = code
        title, summary = '门店档案摘要', []
        if current:
            title = current['name'] + ' · 档案'
            ui = (self.snapshot['configs'].get(code) or {}).get('ui', {})
            preset = (self.snapshot['configs'].get(code) or {}).get('preset', {})
            template = current.get('template') or {}
            summary = [('门店编码', code), ('经营状态', current['status']),
                       ('门店类型', current['store_type']), ('参考模板', as_text(current['template'])),
                       ('模板参考SKU', template.get('reference')), ('单店目标SKU', current['target']),
                       ('缺失字段', '、'.join(FIELDS[key] for key in missing(current)) or '已完善'),
                       ('供货关系', supply(ui)), ('默认补货预算', budget(ui)),
                       ('参数方案', preset_caption(preset) if preset and not preset.get('implicit_default') else '未设置')]
            try:
                details = self.context(code)
                summary.extend((('二类医疗资质', details['qualification_state']),
                                ('有效拒收', f"{details['refusals']} 款"),
                                ('配送资料', f"已维护 {sum(bool(v) for v in details['shipping'].values())} / 2 仓")))
            except (OSError, ValueError, RuntimeError, SQLiteError) as exc:
                summary.append(('准入及配送资料', str(exc)))
        self.board.summary.set_details(title, summary, current is not None)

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
            self._commit(dialog.proposal, dialog.actor.text())

    def add(self):
        self._editor(mode='create')

    def edit(self):
        if row := self.current_profile():
            self._editor(row)

    def pending(self):
        rows = self.snapshot['pending']
        dialog = QDialog(self)
        dialog.setObjectName('pendingStoreProfiles')
        dialog.setWindowTitle('目录外待核门店')
        dialog.resize(950, 520)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('核对旧配置和预案的原门店编码，确认后补建档案。'))
        headers = ('门店编码', '已知名称', '单店补货配置', '关联补货预案')
        table, _ = grid(dialog, headers, [(item['code'], '／'.join(item['names']),
                                           '有' if item['configured'] else '—',
                                           '、'.join(item['plans'])) for item in rows])
        layout.addWidget(table, 1)
        def open_selected():
            index = table.currentIndex().row()
            if index < 0:
                return
            item = rows[index]
            dialog.accept()
            seed = {'code': item['code'], 'name': item['names'][0] if len(item['names']) == 1 else ''}
            self.call(lambda: self._editor(seed=seed, mode='confirm'))
        actions = QHBoxLayout()
        confirm = button('确认补档', open_selected, True)
        confirm.setEnabled(bool(rows))
        actions.addWidget(confirm)
        actions.addWidget(button('关闭', dialog.reject))
        layout.addLayout(actions)
        dialog.exec()

    def details(self):
        if row := self.current_profile():
            from configuration_store_detail import StoreDetail
            StoreDetail(self, row['code']).exec()
            self.refresh()

    def product_strategy(self, *, for_filter=False):
        from product_strategy_ui import open_for_store
        if for_filter:
            codes = tuple(self.board.model.keys)
            if not codes or self.board.group() == 'pending':
                raise ValueError('请选择有效的门店档案筛选结果')
            open_for_store(self.host, new_scope=codes)
        elif current := self.current_profile():
            open_for_store(self.host, current['code'])

    def profile_history(self):
        if row := self.current_profile():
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
            if row['template']:
                edits.append({'code': row['code'], 'values': {'target': row['template']['reference']}})
            else:
                errors.append({'code': row['code'], 'row': None, 'reason': '请先选择参考模板'})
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

    def export_scope(self):
        if self.active_filters is None or self.board.group() == 'pending':
            raise ValueError('请切换到有效的档案筛选范围')
        filters = []
        for key, value in self.active_filters.items():
            widget = self.filters[key]
            shown = widget.itemText(widget.findData(value)) if isinstance(widget, QComboBox) and widget.findData(value) >= 0 else '是' if value is True else value
            filters.append((FILTER_LABELS[key], shown))
        self._export('门店筛选名单.xlsx', list(self.visible), filters)
