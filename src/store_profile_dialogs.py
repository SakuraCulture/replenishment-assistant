"""Editors and historical detail for the independent store profile workspace."""
import getpass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QScrollArea, QVBoxLayout, QWidget,
)

from business_ui import grid, run
from interaction_ui import show_rows
from runtime_support import Cancelled
from store_profile_xlsx import CLEAR
from configuration_data import budget, shown, supply
from configuration_ui import fit_dialog, heading
from daily_desk import Brief
from store_profiles import FIELDS, STATUSES, TARGETS, TEMPLATE_FIELDS, missing, prepare, template_adoption
from ui_controls import button, label


KEEP = '@keep'


def field(form, title, widget):
    title_widget = label(title)
    title_widget.setBuddy(widget)
    widget.setAccessibleName(title)
    form.addRow(title_widget, widget)
    return widget


def as_text(value):
    if value is None:
        return '未设置'
    if isinstance(value, bool):
        return '启用' if value else '停用'
    if isinstance(value, dict):
        if 'reference' in value:
            return f"{value['name']} · V{value['revision']:03d}"
        return '、'.join(f'{TARGETS[key][0]} · {origin_caption(item)}' for key, item in value.items()) or '未设置'
    return str(value) or '—'


def origin_caption(item):
    return item['kind'] if 'kind' in item else f"采用 {item['name']} V{item['revision']:03d}"


def history(parent, repo, identity, *, template=False):
    values = repo.history(identity, template=template)
    headers = ('版本', '维护人', '保存时间', '字段', '原值', '新值')
    rows = []
    fields = TEMPLATE_FIELDS if template else FIELDS
    for event in values:
        old, current = event['before'] or {}, event['after']
        for key, title in fields.items():
            rows.append((current['revision'], current['operator'], current['saved'], title,
                         as_text(old.get(key)), as_text(current.get(key))))
    show_rows(parent, '模板历史' if template else '档案历史', headers, rows,
              '按版本查看保存时的字段、模板及参考值。')


def _template_box(snapshot, current=None, *, batch=False):
    box = QComboBox()
    if batch:
        box.addItem('沿用当前模板', KEEP)
    box.addItem('清空模板引用' if batch else '未关联', None)
    for template in sorted(snapshot['templates'].values(), key=lambda t: t['name']):
        if template['enabled']:
            box.addItem(as_text(template), {'id': template['id'], 'revision': template['revision']})
    if current:
        link = {'id': current['id'], 'revision': current['revision']}
        index = next((i for i in range(box.count()) if box.itemData(i) == link), -1)
        if index < 0:
            box.addItem(as_text(current) + '（当前引用）', link)
            index = box.count() - 1
        box.setCurrentIndex(index)
    return box


def _controls(dialog, form, action, callback):
    row = QHBoxLayout()
    row.addStretch()
    row.addWidget(button('取消', dialog.reject))
    row.addWidget(button(action, callback, True))
    form.addRow(row)


class DirectoryPicker(QDialog):
    def __init__(self, parent, snapshot):
        super().__init__(parent)
        self.setObjectName('storeDirectoryPicker')
        self.setWindowTitle('从已有门店目录建档')
        self.snapshot, self.chosen = snapshot, None
        layout = QVBoxLayout(self)
        source = (snapshot['directory_file'] or {}).get('source', {})
        layout.addWidget(Brief('目录来源 · ' + source.get('name', '已保存翱象目录') if snapshot['directory']
                               else '尚无有效目录，关闭后可使用「同步门店目录」。'))
        self.search = QLineEdit(placeholderText='搜索门店名称、编码或地区', clearButtonEnabled=True)
        self.search.textChanged.connect(self.render)
        layout.addWidget(self.search)
        self.table, self.model = grid(self, ('门店名称', '门店编码', '地区', '档案状态'),
                                      preferred_widths=(290, 170, 200, 110))
        from joined_filter_ui import bind_cells
        self.joined=bind_cells('store.directory', self, layout, self.table, self.model.headers, self.render,
            scope='仅筛选当前目录 · 选中一店后带入建档', compact=True)
        self.table.doubleClicked.connect(lambda *_: self.choose())
        self.table.selectionModel().currentChanged.connect(self.state)
        layout.addWidget(self.table, 1)
        controls = QHBoxLayout()
        self.count = Brief()
        controls.addWidget(self.count, 1)
        controls.addWidget(button('取消', self.reject))
        self.confirm = button('带入建档', self.choose, True)
        controls.addWidget(self.confirm)
        layout.addLayout(controls)
        self.rows = []
        self.render()
        fit_dialog(self, 885, 570)

    def render(self, *_):
        terms = self.search.text().casefold().split()
        items = self.snapshot['directory_items']
        index=self.table.currentIndex().row()
        old=self.rows[index][1] if 0<=index<len(self.rows) else None
        self.rows = []
        for code, item in items.items():
            area = ' / '.join(item[key] for key in ('province', 'city', 'district') if item.get(key))
            if all(word in f"{item['name']} {code} {area}".casefold() for word in terms):
                self.rows.append((item['name'], code, area or '目录未提供',
                                  '已建档' if code in self.snapshot['profiles'] else '未建档'))
        self.rows=self.joined.match_cells(self.rows,lambda row:row,lambda row:row[1])
        self.model.replace(self.rows)
        at=next((i for i,r in enumerate(self.rows) if r[1]==old),None)
        if at is not None:
            self.table.selectRow(at)
        elif old is not None:
            self.joined.note('原门店不在当前结果内，请重新选择')
        elif self.rows and not self.joined.plan:
            self.table.selectRow(0)
        self.count.update_text(f'匹配 {len(self.rows)} 家 · 可定位已有档案')
        self.state()

    def state(self, *_):
        i = self.table.currentIndex().row()
        if not hasattr(self, 'confirm'):
            return
        self.confirm.setEnabled(0 <= i < len(self.rows))
        self.confirm.setText('打开已有档案' if 0 <= i < len(self.rows) and self.rows[i][-1] == '已建档'
                             else '带入建档')

    def choose(self):
        i = self.table.currentIndex().row()
        if 0 <= i < len(self.rows):
            self.chosen = self.rows[i][1]
            self.accept()


class ProfileEditor(QDialog):
    def __init__(self, parent, snapshot, profile=None, *, seed=None, mode='edit'):
        super().__init__(parent)
        self.setWindowTitle('新增门店档案' if not profile else '编辑门店档案')
        self.setObjectName('storeProfileEditor')
        self.snapshot, self.mode, self.proposal = snapshot, mode, None
        self.profile, self.existing_code = profile, None
        self.adopted, self.prefill = {}, {}
        values = profile or seed or {}
        layout = QVBoxLayout(self)
        layout.setSpacing(7)
        heading(layout, self.windowTitle())
        if not profile and mode == 'create':
            methods = QHBoxLayout()
            self.method = Brief('手动新建 · 使用已有正式门店编码')
            methods.addWidget(button('手动新建', self.manual))
            methods.addWidget(button('从已有目录建档', self.pick_directory))
            methods.addWidget(self.method, 1)
            layout.addLayout(methods)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(7)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        identity = QGroupBox('经营档案 · 基础身份')
        grouped = QHBoxLayout(identity)
        left, right = QFormLayout(), QFormLayout()
        grouped.addLayout(left, 1)
        grouped.addLayout(right, 1)
        self.code = QLineEdit(values.get('code', ''))
        self.code.setReadOnly(bool(values.get('code')))
        self.code.setPlaceholderText('正式门店编码')
        self.inputs = {}
        for key, form in (('name', left), ('province', left), ('city', left), ('district', left),
                          ('code', right), ('store_type', right), ('status', right), ('opened', right)):
            if key == 'code':
                field(form, '正式门店编码', self.code)
                continue
            if key == 'status':
                control = QComboBox()
                control.addItems(['', *STATUSES])
                control.setCurrentText(values.get(key, '筹备中' if mode == 'create' else ''))
            else:
                control = QLineEdit(values.get(key, ''))
                if key == 'opened':
                    control.setPlaceholderText('YYYY-MM-DD')
            self.inputs[key] = field(form, FIELDS[key], control)
        body.addWidget(identity)
        directory = snapshot['directory_items'].get(values.get('code'), {})
        if directory and profile:
            external = ' / '.join(directory[key] for key in ('name', 'province', 'city', 'district') if directory.get(key))
            body.addWidget(Brief('翱象目录 · ' + external))
            if directory['name'] != profile['name']:
                left.addRow(button('采用目录名称', lambda: self.inputs['name'].setText(directory['name'])))

        goals = QGroupBox('经营档案 · 经营目标')
        goal_grid = QGridLayout(goals)
        self.inputs['template'] = _template_box(snapshot, values.get('template'))
        self.inputs['template'].setAccessibleName('经营参考模板')
        goal_grid.addWidget(label('经营参考模板'), 0, 0)
        goal_grid.addWidget(self.inputs['template'], 0, 1, 1, 2)
        self.adopt_all = button('采用全部参考值', self.adopt)
        goal_grid.addWidget(self.adopt_all, 0, 3)
        for col, caption in enumerate(('经营指标', '当前模板参考', '门店实际目标')):
            goal_grid.addWidget(label(caption, 'muted'), 1, col)
        self.refs, self.adopt_buttons = {}, {}
        for i, (key, (title, _, unit)) in enumerate(TARGETS.items(), 2):
            self.refs[key] = label('未设置')
            goal_grid.addWidget(label(f'{title}（{unit}）'), i, 0)
            goal_grid.addWidget(self.refs[key], i, 1)
            actual = values.get(key)
            self.inputs[key] = QLineEdit('' if actual is None else str(actual))
            self.inputs[key].setAccessibleName(FIELDS[key])
            self.inputs[key].setPlaceholderText('未设置')
            self.inputs[key].textEdited.connect(lambda _, field=key: self.adopted.pop(field, None))
            goal_grid.addWidget(self.inputs[key], i, 2)
            self.adopt_buttons[key] = button('采用', lambda checked=False, field=key: self.adopt(field=field))
            goal_grid.addWidget(self.adopt_buttons[key], i, 3)
        self.reference_note = Brief()
        goal_grid.addWidget(self.reference_note, 6, 0, 1, 4)
        goal_grid.setColumnStretch(2, 1)
        self.inputs['template'].currentIndexChanged.connect(self.render_reference)
        body.addWidget(goals)

        related = QGroupBox('供应关系、补货配置与履约资料')
        related_layout = QVBoxLayout(related)
        self.related_note = Brief()
        related_layout.addWidget(self.related_note)
        self.related = button('展开维护入口', self.toggle_related)
        related_layout.addWidget(self.related, alignment=Qt.AlignmentFlag.AlignLeft)
        self.links = QWidget()
        links = QHBoxLayout(self.links)
        links.setContentsMargins(0, 0, 0, 0)
        for tab in ('供应关系', '补货配置', '履约资料'):
            links.addWidget(button(tab, lambda checked=False, name=tab: self.detail(name)))
        links.addStretch()
        related_layout.addWidget(self.links)
        self.links.hide()
        body.addWidget(related)
        body.addStretch()

        controls = QHBoxLayout()
        self.actor = QLineEdit(getpass.getuser())
        self.actor.setAccessibleName('维护人员')
        self.actor.setMaximumWidth(150)
        controls.addWidget(label('维护人员'))
        controls.addWidget(self.actor)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setObjectName('muted')
        controls.addWidget(self.notice, 1)
        controls.addWidget(button('取消', self.reject))
        confirm = button('保存档案', self.review, True)
        if not profile:
            confirm.setText('创建档案')
            confirm.setAccessibleName('保存档案')
        controls.addWidget(confirm)
        layout.addLayout(controls)
        self.render_reference()
        self.render_related()
        self.render_state()
        for key in ('name', 'province', 'city', 'store_type', 'target'):
            self.inputs[key].textChanged.connect(self.render_state)
        for key in ('template', 'status'):
            self.inputs[key].currentIndexChanged.connect(self.render_state)
        if not values.get('code'):
            self.code.editingFinished.connect(self.populate_name)
        fit_dialog(self, 910, 724)

    def toggle_related(self):
        show = self.links.isHidden()
        self.links.setVisible(show)
        self.related.setText('收起维护入口' if show else '展开维护入口')

    def detail(self, tab):
        if self.profile:
            self.parent().details(self.profile['code'], tab)
        else:
            self.notice.setText('先创建档案，再按正式门店编码维护供应与履约资料。')

    def render_related(self):
        code = self.code.text().strip()
        ui = (self.snapshot['configs'].get(code) or {}).get('ui', {})
        plans = '、'.join(name for name, _ in self.snapshot['plans'].get(code, ())) or '未关联'
        route = supply(ui) if ui.get('primary') else '供货待核'
        self.related_note.update_text(f'{route} · 默认补货预算 {budget(ui)} · 补货计划 {plans}')

    def render_state(self, *_):
        values = {key: (widget.currentData() if key == 'template' else widget.currentText() if key == 'status'
                        else widget.text().strip()) for key, widget in self.inputs.items()}
        state = '资料待完善' if missing(values) else '档案完整'
        status = self.inputs['status'].currentText() or '经营状态未设置'
        self.notice.setText(f'{status} · {state}')

    def manual(self):
        self.code.setReadOnly(False)
        self.method.update_text('手动新建 · 使用已有正式门店编码')
        self.code.setFocus()

    def pick_directory(self):
        dialog = DirectoryPicker(self, self.snapshot)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        code = dialog.chosen
        if code in self.snapshot['profiles']:
            self.existing_code = code
            self.accept()
            return
        item = self.snapshot['directory_items'][code]
        for key in ('name', 'province', 'city', 'district'):
            value = self.inputs[key].text().strip()
            if item.get(key) or value == self.prefill.get(key):
                self.inputs[key].setText(item.get(key, ''))
        self.prefill = item
        self.code.setText(code)
        self.code.setReadOnly(True)
        source = (self.snapshot['directory_file'] or {}).get('source', {}).get('name', '翱象目录')
        self.method.update_text(f'从目录建档 · {source} · 未建档')
        self.render_related()

    def populate_name(self):
        candidate = self.snapshot['directory_items'].get(self.code.text().strip(), {})
        for key in ('name', 'province', 'city', 'district'):
            value = self.inputs[key].text().strip()
            if not value or value == self.prefill.get(key):
                self.inputs[key].setText(candidate.get(key, ''))
        self.prefill = candidate
        self.render_related()

    def current_template(self):
        link = self.inputs['template'].currentData()
        if not link:
            return {}
        return self.snapshot['templates'].get(link['id'], {})

    def render_reference(self, *_):
        template = self.current_template()
        for key, (_, ref, _) in TARGETS.items():
            self.refs[key].setText(shown(template.get(ref)))
            self.adopt_buttons[key].setEnabled(bool(template.get('enabled') and template.get(ref) is not None))
        self.adopt_all.setEnabled(bool(template.get('enabled')))
        self.reference_note.update_text(
            f"当前参考 V{template['revision']:03d}" + (' · 模板已停用' if not template['enabled'] else ' · 可逐项或全部采用')
            if template else '选择模板后可查看参考值。')

    def adopt(self, checked=False, *, field=None):
        template = self.current_template()
        if not template.get('enabled'):
            return
        link = {key: template[key] for key in ('id', 'revision')}
        for key, value in template_adoption(self.snapshot, link, (field,) if field else TARGETS).items():
            self.inputs[key].setText(str(value))
            self.adopted[key] = link
        self.notice.setText(f"已填入模板 V{template['revision']:03d} 的参考值 · 保存后生效")

    def review(self):
        if not self.code.isReadOnly():
            self.populate_name()
        code = self.code.text().strip()
        if not self.profile and code in self.snapshot['profiles']:
            self.existing_code = code
            self.accept()
            return
        if not code:
            self.notice.setText('请输入已有正式门店编码。')
            return
        if not self.actor.text().strip():
            self.notice.setText('请填写维护人员')
            return
        values = {key: (edit.currentData() if key == 'template' else
                        edit.currentText() if key == 'status' else edit.text())
                  for key, edit in self.inputs.items()}
        edits = [{'code': code, 'values': values, 'adopt': self.adopted}]
        proposal = prepare(self.snapshot, edits, mode=self.mode)
        if proposal['errors']:
            self.notice.setText(proposal['errors'][0]['reason'])
            return
        self.proposal = proposal
        self.accept()


class BatchEditor(QDialog):
    def __init__(self, parent, snapshot, count):
        super().__init__(parent)
        self.setWindowTitle('批量设置门店属性')
        self.setObjectName('storeProfileBatchEditor')
        fit_dialog(self, 670, 552)
        form = QFormLayout(self)
        form.addRow(Brief(f'已选 {count} 家门店 · 空白保留原值 · 0 按实际值保存 · {CLEAR} 清除字段'))
        self.inputs = {}
        for key in ('province', 'city', 'district', 'store_type', *TARGETS, 'status', 'opened'):
            self.inputs[key] = field(form, FIELDS[key], QLineEdit())
        self.inputs['status'].setPlaceholderText('、'.join(STATUSES))
        self.inputs['opened'].setPlaceholderText('YYYY-MM-DD')
        self.template = field(form, FIELDS['template'], _template_box(snapshot, batch=True))
        self.actor = field(form, '维护人员', QLineEdit(getpass.getuser()))
        _controls(self, form, '核对差异', self.accept)

    def values(self):
        values = {key: None if edit.text().strip() == CLEAR else edit.text().strip()
                  for key, edit in self.inputs.items() if edit.text().strip()}
        link = self.template.currentData()
        if link != KEEP:
            values['template'] = link
        return values


class TemplateEditor(QDialog):
    def __init__(self, parent, repo, previous=None):
        super().__init__(parent)
        self.setWindowTitle('编辑参考模板' if previous else '新增参考模板')
        self.setObjectName('storeReferenceTemplateEditor')
        fit_dialog(self, 620, 455)
        self.repo, self.previous = repo, previous
        fields = previous or {}
        form = QFormLayout(self)
        self.inputs = {}
        for key, caption in TEMPLATE_FIELDS.items():
            if key == 'enabled':
                continue
            value = fields.get(key)
            self.inputs[key] = field(form, caption, QLineEdit('' if value is None else str(value)))
        self.enabled = field(form, '启用状态', QCheckBox('启用'))
        self.enabled.setChecked(fields.get('enabled', True))
        self.actor = field(form, '维护人员', QLineEdit(getpass.getuser()))
        _controls(self, form, '保存模板', self.save)

    def save(self):
        values = {key: widget.text() for key, widget in self.inputs.items()}
        values['enabled'] = self.enabled.isChecked()
        try:
            run(self, self.repo.save_template, (values, self.actor.text(), self.previous),
                '保存门店参考模板')
        except Cancelled:
            return
        except Exception as exc:
            QMessageBox.warning(self, '参考模板', str(exc))
            return
        self.accept()


class TemplateList(QDialog):
    def __init__(self, parent, repo):
        super().__init__(parent)
        self.setWindowTitle('门店模板管理')
        self.setObjectName('storeReferenceTemplateList')
        from configuration_ui import fit_dialog
        fit_dialog(self, 1060, 560)
        self.repo = repo
        v = QVBoxLayout(self)
        line = QHBoxLayout()
        line.addWidget(button('新增参考模板', lambda: self.edit(True), True))
        line.addWidget(button('编辑所选模板', self.edit))
        line.addWidget(button('查看模板历史', self.history))
        line.addStretch()
        v.addLayout(line)
        self.table, self.model = grid(self, ('模板名称', '适用门店类型', '参考SKU数', '参考资金（元）',
                                            '参考缺货率（%）', '参考周转（天）', '版本', '引用门店',
                                            '状态', '说明', '维护人员', '更新时间'))
        v.addWidget(self.table, 1)
        self.table.doubleClicked.connect(lambda *_: self.edit())
        v.addWidget(button('关闭', self.reject))
        self.refresh()

    def refresh(self):
        from collections import Counter
        snapshot = self.repo.snapshot()
        linked = Counter(row['template']['id'] for row in snapshot['profiles'].values() if row['template'])
        self.templates = list(snapshot['templates'].values())
        self.model.replace([(row['name'], row['store_type'], row['reference'], shown(row.get('funds_reference')),
                             shown(row.get('stockout_reference')), shown(row.get('turnover_reference')),
                             f"V{row['revision']:03d}", linked[row['id']],
                             '启用' if row['enabled'] else '停用', row['notes'],
                             row['operator'], row['saved']) for row in self.templates])

    def selected(self):
        i = self.table.currentIndex().row()
        return self.templates[i] if i >= 0 else None

    def edit(self, new=False):
        current = self.selected() if not new else None
        if not new and not current:
            return
        if TemplateEditor(self, self.repo, current).exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def history(self):
        template = self.selected()
        if template:
            history(self, self.repo, template['id'], template=True)
