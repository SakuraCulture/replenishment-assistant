"""Independent store-profile workspace. It only reads existing replenishment settings."""
import getpass
from collections import Counter

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout,
    QHBoxLayout, QInputDialog, QLineEdit, QMessageBox, QVBoxLayout, QWidget,
)

from business_ui import grid, run
from interaction_ui import review_rows, show_rows
from runtime_support import Cancelled
from store_profile_dialogs import (
    BatchEditor, ProfileEditor, TemplateList, as_text, history,
)
from store_profile_xlsx import read_edits, write
from store_profiles import FIELDS, REQUIRED, Repository, missing, prepare, select
from ui_controls import button, label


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
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.repo = Repository(host.work_repository.path)
        self.snapshot = None
        self.visible = []
        self.filters = {}
        self.active_filters = {}
        self.setObjectName('storeProfilePage')
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(label('门店档案', 'title'))
        top.addStretch()
        top.addWidget(button('刷新', lambda: self.call(self.refresh)))
        top.addWidget(button('查看门店分布', lambda: self.call(self.distribution)))
        top.addWidget(button('门店模板管理', lambda: self.call(self.templates)))
        layout.addLayout(top)
        self.summary = label('', 'section')
        layout.addWidget(self.summary)
        layout.addLayout(self.filter_controls())
        self.feedback = label('', 'muted')
        layout.addWidget(self.feedback)

        actions = QHBoxLayout()
        controls = (
            ('批量初始化', self.initialize), ('待核门店', self.pending),
            ('新增门店档案', self.add), ('查看门店详情', self.details),
            ('编辑门店档案', self.edit), ('查看档案历史', self.profile_history),
        )
        self.buttons = {}
        for caption, callback in controls:
            control = button(caption, lambda checked=False, f=callback: self.call(f),
                             caption == '新增门店档案')
            self.buttons[caption] = control
            actions.addWidget(control)
        layout.addLayout(actions)
        headers = ('门店编码', '门店名称', '省份', '城市', '区县', '门店类型', '参考模板名称',
                   '参考SKU数', '目标SKU数', '经营状态', '档案状态')
        self.table, self.model = grid(self, headers)
        self.table.setObjectName('storeProfileTable')
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.doubleClicked.connect(lambda *_: self.call(self.details))
        self.table.selectionModel().selectionChanged.connect(self.actions_state)
        layout.addWidget(self.table, 1)
        footer = QHBoxLayout()
        footer.addWidget(button('选择筛选结果', self.table.selectAll))
        footer.addWidget(button('清空选择', self.table.clearSelection))
        footer.addWidget(button('批量设置', lambda: self.call(self.batch)))
        footer.addWidget(button('批量采用参考值', lambda: self.call(self.adopt)))
        footer.addWidget(button('批量导入', lambda: self.call(self.import_book)))
        footer.addWidget(button('导出维护表', lambda: self.call(self.export_profiles)))
        footer.addWidget(button('导出筛选名单', lambda: self.call(self.export_scope), True))
        layout.addLayout(footer)

    def filter_controls(self):
        panel = QGridLayout()
        groups = (
            ('province', 'city', 'district', 'store_type', 'template', 'status', 'query'),
            ('completeness', 'missing', 'reference_min', 'reference_max', 'target_min', 'target_max', 'unset'),
        )
        for level, keys in enumerate(groups):
            for col, key in enumerate(keys):
                caption = FILTER_LABELS[key]
                if key == 'unset':
                    widget = QCheckBox(caption)
                    widget.toggled.connect(self.filter)
                    panel.addWidget(widget, 2*level+1, col)
                else:
                    widget = QLineEdit() if '_min' in key or '_max' in key or key == 'query' else QComboBox()
                    if isinstance(widget, QLineEdit):
                        widget.textChanged.connect(self.filter)
                    else:
                        widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                        widget.setMinimumContentsLength(7)
                        widget.currentIndexChanged.connect(self.filter)
                    heading = label(caption, 'muted')
                    heading.setBuddy(widget)
                    panel.addWidget(heading, 2*level, col)
                    panel.addWidget(widget, 2*level+1, col)
                widget.setAccessibleName(caption)
                self.filters[key] = widget
        return panel

    def call(self, action):
        try:
            return action()
        except Cancelled:
            self.feedback.setText('已取消')
        except Exception as exc:
            QMessageBox.warning(self, '门店档案', str(exc))

    def refresh(self):
        self.snapshot = self.repo.snapshot()
        profiles = list(self.snapshot['profiles'].values())
        complete = sum(not missing(row) for row in profiles)
        rate = f'{complete/len(profiles):.0%}' if profiles else '—'
        targets = [row['target'] for row in profiles if row['target'] is not None]
        target_summary = f'{len(targets)} 家 · 合计 {sum(targets):,}' if targets else '暂无'
        self.summary.setText(
            f"目录门店 {len(self.snapshot['directory'])} · 已建档 {len(profiles)} · "
            f"档案完整 {complete}（{rate}） · 待完善 {len(profiles)-complete} · "
            f"目录外待核 {len(self.snapshot['pending'])} · 目标SKU {target_summary}")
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
            box.addItem('全部', '')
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
        try:
            self.visible = select(self.snapshot['profiles'].values(), values)
        except ValueError as exc:
            self.feedback.setText(str(exc))
            self.table.setEnabled(False)
            self.active_filters = None
            self.actions_state()
            return
        self.active_filters = values
        self.table.setEnabled(True)
        self.model.replace([self.table_row(row) for row in self.visible])
        self.feedback.setText(f'当前筛选 {len(self.visible)} 家。 ' + self.snapshot['directory_error'])
        self.actions_state()

    @staticmethod
    def table_row(row):
        template = row['template'] or {}
        return (row['code'], row['name'], row['province'], row['city'], row['district'], row['store_type'],
                f"{template['name']} · V{template['revision']}" if template else '未关联',
                as_text(template.get('reference')), as_text(row['target']),
                row['status'], '待完善' if missing(row) else '档案完整')

    def selected(self):
        if self.active_filters is None:
            return []
        return [self.visible[index.row()] for index in self.table.selectionModel().selectedRows()
                if 0 <= index.row() < len(self.visible)]

    def actions_state(self, *_):
        single = len(self.selected()) == 1
        for key in ('查看门店详情', '编辑门店档案', '查看档案历史'):
            self.buttons[key].setEnabled(single)
        self.buttons['批量初始化'].setEnabled(bool(self.snapshot and not self.snapshot['directory_error']))
        self.buttons['待核门店'].setEnabled(bool(self.snapshot and not self.snapshot['directory_error']))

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
            self.feedback.setText('当前档案已是所填值')
            return
        saved = run(self, self.repo.commit, (proposal, actor), '保存门店档案')
        self.refresh()
        self.feedback.setText(f'已保存 {len(saved)} 家门店档案')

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
        if not differences:
            self.feedback.setText('没有需保存的档案变更')
            return
        action = f'确认保存 {count} 家有效变更' if count else None
        note = f'{count} 家可保存 · {len(errors)} 条异常。确认范围以表内「可保存」为准。'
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
        self._editor(self.selected()[0])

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
        row = self.selected()[0]
        code = row['code']
        config = self.snapshot['configs'].get(code)
        ui = (config or {}).get('ui', {})
        plan_names = sorted({plan for plan, _ in self.snapshot['plans'].get(code, ())})
        budget = {1: '不限预算', 2: ui.get('amount')}.get(ui.get('mode'), '未明确')
        values = [('门店编码', code), *((title, as_text(row[key])) for key, title in FIELDS.items()),
                  ('模板参考SKU数', as_text((row['template'] or {}).get('reference'))),
                  ('档案状态', '待完善' if missing(row) else '档案完整'),
                  ('缺失字段', '、'.join(FIELDS[key] for key in missing(row))),
                  ('版本', row['revision']), ('生效时间', row['effective']),
                  ('维护人员', row['operator']), ('更新时间', row['saved']),
                  ('单店补货配置', '已保存' if config else '—'),
                  ('主仓 / 从仓', f"{as_text(ui.get('primary'))} / {as_text(ui.get('secondary'))}"),
                  ('门店预算', as_text(budget)),
                  ('补货参数方案', (config or {}).get('preset', {}).get('name', '—')),
                  ('关联补货预案', '、'.join(plan_names))]
        show_rows(self, '门店详情 · '+row['name'], ('项目', '值'), values)

    def profile_history(self):
        history(self, self.repo, self.selected()[0]['code'])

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
            self.feedback.setText(f'已导出 {len(profiles)} 家 · {result}')

    def export_profiles(self):
        self._export('门店档案维护.xlsx', list(self.snapshot['profiles'].values()))

    def export_scope(self):
        if self.active_filters is None:
            raise ValueError('请先修正筛选条件')
        filters = []
        for key, value in self.active_filters.items():
            widget = self.filters[key]
            shown = widget.currentText() if isinstance(widget, QComboBox) else '是' if value is True else value
            filters.append((FILTER_LABELS[key], shown))
        self._export('门店筛选名单.xlsx', list(self.visible), filters)
