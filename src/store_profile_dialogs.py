"""Editors and historical detail for the independent store profile workspace."""
import getpass

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLineEdit,
    QMessageBox, QVBoxLayout,
)

from business_ui import grid, run
from interaction_ui import show_rows
from runtime_support import Cancelled
from store_profile_xlsx import CLEAR
from store_profiles import FIELDS, STATUSES, prepare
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
        return f"{value['name']} · V{value['revision']} · 参考 {value['reference']} 款"
    return str(value) or '—'


def history(parent, repo, identity, *, template=False):
    values = repo.history(identity, template=template)
    headers = ('版本', '维护人', '保存时间', '字段', '原值', '新值')
    rows = []
    fields = {'name': '模板名称', 'store_type': '适用门店类型', 'reference': '参考SKU数',
              'notes': '模板说明', 'enabled': '启用状态'} if template else FIELDS
    for event in values:
        old, current = event['before'] or {}, event['after']
        for key, title in fields.items():
            rows.append((current['revision'], current['operator'], current['saved'], title,
                         as_text(old.get(key)), as_text(current[key])))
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


class ProfileEditor(QDialog):
    def __init__(self, parent, snapshot, profile=None, *, seed=None, mode='edit'):
        super().__init__(parent)
        self.setWindowTitle('新增门店档案' if not profile else '编辑门店档案')
        self.setObjectName('storeProfileEditor')
        from configuration_ui import fit_dialog
        fit_dialog(self, 660, 535)
        self.snapshot, self.mode, self.proposal = snapshot, mode, None
        values = profile or seed or {}
        form = QFormLayout(self)
        self.code = field(form, '门店编码', QLineEdit(values.get('code', '')))
        self.code.setReadOnly(bool(values.get('code')))
        self.code.setPlaceholderText('填写已有门店编码')
        self.inputs = {}
        for key, caption in FIELDS.items():
            if key == 'template':
                control = _template_box(snapshot, values.get(key))
            elif key == 'status':
                control = QComboBox()
                control.addItems(['', *STATUSES])
                control.setCurrentText(values.get(key, ''))
            else:
                current = values.get(key)
                control = QLineEdit('' if current is None else str(current))
                if key == 'opened':
                    control.setPlaceholderText('YYYY-MM-DD')
            self.inputs[key] = field(form, caption, control)
        directory = snapshot['directory'].get(values.get('code'))
        if directory and profile and directory != profile['name']:
            form.addRow('目录名称', button(f'采用目录名称 · {directory}',
                                         lambda: self.inputs['name'].setText(directory)))
        form.addRow(button('采用模板参考值', self.adopt))
        self.actor = field(form, '维护人员', QLineEdit(getpass.getuser()))
        self.notice = label('', 'muted')
        form.addRow(self.notice)
        _controls(self, form, '保存档案', self.review)
        if not values.get('code'):
            self.code.editingFinished.connect(self.populate_name)

    def populate_name(self):
        candidate = self.snapshot['directory'].get(self.code.text().strip())
        if candidate and not self.inputs['name'].text().strip():
            self.inputs['name'].setText(candidate)

    def adopt(self):
        link = self.inputs['template'].currentData()
        if link is None:
            self.notice.setText('请选择参考门店模板')
            return
        version = self.snapshot['template_versions'][(link['id'], link['revision'])]
        self.inputs['target'].setText(str(version['reference']))
        self.notice.setText('参考值已填入单店目标，保存后生效。')

    def review(self):
        self.populate_name()
        if not self.actor.text().strip():
            self.notice.setText('请填写维护人员')
            return
        values = {key: (edit.currentData() if key == 'template' else
                        edit.currentText() if key == 'status' else edit.text())
                  for key, edit in self.inputs.items()}
        edits = [{'code': self.code.text().strip(), 'values': values}]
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
        self.resize(620, 460)
        form = QFormLayout(self)
        form.addRow(label(f'已选 {count} 家门店 · 空白沿用当前值，填写 {CLEAR} 清空对应字段。'))
        self.inputs = {}
        for key in ('province', 'city', 'district', 'store_type', 'target', 'status', 'opened'):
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
        self.resize(620, 350)
        self.repo, self.previous = repo, previous
        fields = previous or {}
        form = QFormLayout(self)
        self.inputs = {}
        for key, caption in (('name', '模板名称'), ('store_type', '适用门店类型'),
                             ('reference', '模板参考SKU数'), ('notes', '模板说明')):
            self.inputs[key] = field(form, caption, QLineEdit(str(fields.get(key, ''))))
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
        self.table, self.model = grid(self, ('模板名称', '适用门店类型', '参考SKU数',
                                            '版本', '引用门店', '状态', '说明', '维护人员', '更新时间'))
        v.addWidget(self.table, 1)
        self.table.doubleClicked.connect(lambda *_: self.edit())
        v.addWidget(button('关闭', self.reject))
        self.refresh()

    def refresh(self):
        from collections import Counter
        snapshot = self.repo.snapshot()
        linked = Counter(row['template']['id'] for row in snapshot['profiles'].values() if row['template'])
        self.templates = list(snapshot['templates'].values())
        self.model.replace([(row['name'], row['store_type'], row['reference'], row['revision'], linked[row['id']],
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
