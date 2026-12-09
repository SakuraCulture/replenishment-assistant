"""Reusable controls for the catalog, product locator, and selector."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QLineEdit, QListWidget,
    QListWidgetItem, QVBoxLayout, QWidget,
)

from app_defaults import WAREHOUSES
from configuration_ui import fit_dialog
from daily_desk import Brief, row
from preissue import decimal
from product_catalog import Query
from ui_controls import button, label

COVERAGE = (('全部供货仓', ''), *((wh+'有资料', wh) for wh in WAREHOUSES),
            ('两仓均有资料', '双仓'), *((f'仅{wh}', '仅'+wh) for wh in WAREHOUSES))
ATTRIBUTES = (('全部经营属性', ''), ('必卖', '必卖'), ('非必卖', '非必卖'), ('动态新品', '动态新品'),
              ('运营静态新品', '静态新品'), ('已有指定策略', '已配置'), ('无指定策略', '未配置'), ('资料待核', '待核'))


def combo(options=()):
    box = QComboBox()
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    for title, value in options:
        box.addItem(title, value)
    return box


def fill(box, options):
    previous = box.currentData()
    before = box.blockSignals(True)
    box.clear()
    for title, value in options:
        box.addItem(title, value)
    found = box.findData(previous)
    box.setCurrentIndex(max(0, found))
    box.blockSignals(before)


class Advanced(QDialog):
    def __init__(self, filters):
        super().__init__(filters)
        self.setWindowTitle('商品目录 · 详细筛选')
        self.filters = filters
        spec = filters.query()
        data = filters.data
        self.fields = {}
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        scopes = (('任一仓命中', ''), *((wh, wh) for wh in WAREHOUSES), ('两仓均命中', '两仓均命中'))
        self.add(form, 'warehouse', '仓资料命中范围', scopes, spec.warehouse)
        for key, title in (('model','模型分类'), ('unit','库存单位'), ('packing','整箱／拆零方式'), ('kind','商品类型')):
            values = sorted(data.choices[key]) if data else []
            self.add(form, key, title, [(('全部' if values else '本版本无可筛选字段'), ''), *((v, v) for v in values)],
                     getattr(spec, key))
        self.add(form, 'state', '平台商品状态', (('全部', ''), *((v, v) for v in ('启用','备用','禁用'))), spec.state)
        self.ranges = {}
        for key, title in (('price','采购单价区间'), ('box','标准装箱数量区间'), ('outbound','最小出库量区间')):
            low, high = (QLineEdit('' if n is None else str(n)) for n in getattr(spec, key))
            low.setPlaceholderText('最低')
            high.setPlaceholderText('最高')
            form.addRow(title, row_widget(low, label('至'), high))
            self.ranges[key] = low, high
        self.note = Brief('价格、箱规、类目和标签由同一仓记录满足；跨仓使用所选命中范围。')
        layout.addWidget(self.note)
        layout.addLayout(row(None, button('取消', self.reject), button('应用筛选', self.apply, True)))
        fit_dialog(self, 560, 490)

    def add(self, form, key, title, options, selected):
        box = combo(options)
        box.setCurrentIndex(max(0, box.findData(selected)))
        form.addRow(title, box)
        self.fields[key] = box

    def apply(self):
        chosen = {k: box.currentData() for k, box in self.fields.items()}
        try:
            for key, edits in self.ranges.items():
                values = tuple(float(decimal(edit.text())) if edit.text().strip() else None for edit in edits)
                low, high = values
                if any(v is not None and (v < 0 or v > 2**53-1) for v in values) or (
                        low is not None and high is not None and low > high):
                    raise ValueError('区间须为非负数字，最低值不得超过最高值。')
                chosen[key] = values
        except (ValueError, OverflowError) as exc:
            self.note.update_text(str(exc))
            return
        self.filters.advanced_values = chosen
        self.accept()


class Tags(QDialog):
    def __init__(self, filters):
        super().__init__(filters)
        self.setWindowTitle('商品标签组合筛选')
        self.filters = filters
        spec = filters.query()
        self.mode = combo((('满足任一所选标签', 'any'), ('满足全部所选标签', 'all'), ('只查明确无标签商品', 'none')))
        self.mode.setCurrentIndex(self.mode.findData(spec.tag_mode))
        layout = QVBoxLayout(self)
        layout.addWidget(self.mode)
        self.scope = combo((('任一仓命中', ''), *((w,w) for w in WAREHOUSES), ('两仓均命中','两仓均命中')))
        self.scope.setCurrentIndex(max(0, self.scope.findData(spec.warehouse)))
        layout.addLayout(row(label('标签范围'), self.scope, None))
        self.search = QLineEdit()
        self.search.setPlaceholderText('查找原始标签')
        layout.addWidget(self.search)
        self.include, self.exclude = QListWidget(), QListWidget()
        available = filters.data.choices['tags'] if filters.data else set()
        for tag in sorted(available | spec.tags | spec.excluded):
            for pane, selected in ((self.include, spec.tags), (self.exclude, spec.excluded)):
                item = QListWidgetItem(tag, pane)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if tag in selected else Qt.CheckState.Unchecked)
        lists = [self.pane(title, view) for title, view in (('匹配标签', self.include), ('排除标签', self.exclude))]
        layout.addLayout(row(*lists))
        layout.addLayout(row(button('清空标签', self.clear), None, button('取消', self.reject),
                             button('应用筛选', self.apply, True)))
        self.search.textChanged.connect(self.filter)
        self.mode.currentIndexChanged.connect(lambda: self.include.setEnabled(self.mode.currentData() != 'none'))
        self.include.setEnabled(spec.tag_mode != 'none')
        fit_dialog(self, 690, 540)

    @staticmethod
    def pane(title, view):
        widget = QWidget()
        body = QVBoxLayout(widget)
        body.setContentsMargins(0, 0, 0, 0)
        body.addWidget(label(title, 'consoleRowTitle'))
        body.addWidget(view)
        return widget

    def filter(self, value):
        for view in (self.include, self.exclude):
            for index in range(view.count()):
                item = view.item(index)
                item.setHidden(value.casefold() not in item.text().casefold())

    def clear(self):
        for view in (self.include, self.exclude):
            for index in range(view.count()):
                view.item(index).setCheckState(Qt.CheckState.Unchecked)
        self.mode.setCurrentIndex(0)

    def apply(self):
        def checked(view):
            return frozenset(view.item(i).text() for i in range(view.count())
                             if view.item(i).checkState() == Qt.CheckState.Checked)
        mode = self.mode.currentData()
        self.filters.tag_values = {'tag_mode': mode, 'tags': checked(self.include) if mode != 'none' else frozenset(),
                                   'excluded': checked(self.exclude)}
        self.filters.advanced_values['warehouse'] = self.scope.currentData()
        self.accept()


def row_widget(*items):
    widget = QWidget()
    body = row(*items)
    body.setContentsMargins(0, 0, 0, 0)
    widget.setLayout(body)
    return widget


class Filters(QWidget):
    changed = Signal()

    def __init__(self, parent=None, *, compact=False):
        super().__init__(parent)
        self.data = None
        self.batch = None
        self.tag_values = {}
        self.advanced_values = {}
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(4)
        self.search = QLineEdit()
        self.search.setPlaceholderText('名称 / 编码 / 条码')
        self.exact = QCheckBox('精确')
        self.category = combo((('全部类目', ()),))
        self.category.setMinimumContentsLength(6)
        self.tags_button = button('标签', self.show_tags)
        self.coverage = combo(COVERAGE)
        self.coverage.setMinimumContentsLength(7)
        self.attribute = combo(ATTRIBUTES)
        self.attribute.setMinimumContentsLength(8)
        self.extra = button('详细筛选', self.show_advanced)
        self.reset_button = button('清空筛选', self.reset)
        if compact:
            body.addLayout(row(self.search, self.exact, self.reset_button))
            body.addLayout(row(self.category, self.tags_button, self.attribute, self.extra, None))
            self.coverage.hide()
        else:
            body.addLayout(row(self.search, self.exact, self.category, self.tags_button,
                               self.coverage, self.attribute, self.extra, self.reset_button))
        self.caption = Brief()
        self.caption.hide()
        body.addWidget(self.caption)
        self.search.textChanged.connect(self.notify)
        self.exact.toggled.connect(self.notify)
        for box in (self.category, self.coverage, self.attribute):
            box.currentIndexChanged.connect(self.notify)

    def adopt(self, data):
        self.data = data
        levels = {category[:depth] for category in data.choices['category']
                  for depth in range(1, len(category)+1) if category[depth-1]}
        fill(self.category, [('全部类目', ()), *((' › '.join(part for part in path if part), path)
                                                  for path in sorted(levels))])
        # Qt may wrap a tuple as a list when it passes through a QVariant.
        self.caption_text()

    def query(self):
        return Query(search=self.search.text(), exact=self.exact.isChecked(), category=tuple(self.category.currentData() or ()),
                     coverage=self.coverage.currentData() or '', attribute=self.attribute.currentData() or '',
                     batch=self.batch, **self.tag_values, **self.advanced_values)

    def set_batch(self, codes):
        self.batch = frozenset(codes)
        self.notify()

    def caption_text(self):
        text = []
        if self.batch is not None:
            text.append(f'批量编码 {len(self.batch):,} 款')
        tags = self.tag_values
        if tags.get('tag_mode') == 'none':
            text.append('无标签')
        elif tags.get('tags'):
            text.append(('全部匹配' if tags.get('tag_mode') == 'all' else '任一匹配')+' · '+'、'.join(sorted(tags['tags'])))
        if tags.get('excluded'):
            text.append('排除 · '+'、'.join(sorted(tags['excluded'])))
        scopes = self.advanced_values
        if scopes.get('warehouse') or tags:
            text.append(scopes.get('warehouse') or '任一仓命中')
        keys = ('model', 'unit', 'state', 'packing', 'kind')
        text.extend(scopes[key] for key in keys if scopes.get(key))
        for key, title in (('price','采购价'), ('box','装箱'), ('outbound','最小出库')):
            if any(v is not None for v in scopes.get(key, ())):
                low, high = scopes[key]
                text.append(f'{title} {low if low is not None else "不限"}–{high if high is not None else "不限"}')
        self.caption.update_text(' · '.join(text))
        self.caption.setVisible(bool(text))
        self.tags_button.setText('标签（已筛）' if tags.get('tag_mode') == 'none' or tags.get('tags') or tags.get('excluded') else '标签')

    def notify(self, *_):
        self.caption_text()
        self.changed.emit()

    def show_tags(self):
        if Tags(self).exec() == QDialog.DialogCode.Accepted:
            self.notify()

    def show_advanced(self):
        if Advanced(self).exec() == QDialog.DialogCode.Accepted:
            self.notify()

    def reset(self):
        self.batch = None
        self.tag_values.clear()
        self.advanced_values.clear()
        self.search.clear()
        self.exact.setChecked(False)
        for box in (self.coverage, self.category, self.attribute):
            box.setCurrentIndex(0)
        self.notify()
