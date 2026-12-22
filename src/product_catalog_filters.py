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
import product_catalog_price as pricing
from ui_controls import button, label

COVERAGE = (('全部供货仓', ''), *((wh+'有资料', wh) for wh in WAREHOUSES),
            ('两仓均有资料', '双仓'), *((f'仅{wh}', '仅'+wh) for wh in WAREHOUSES))
ATTRIBUTES = (('全部经营属性', ''), ('必卖', '必卖'), ('非必卖', '非必卖'), ('动态新品', '动态新品'),
              ('运营静态新品', '静态新品'), ('已有指定策略', '已配置'), ('无指定策略', '未配置'),
              ('已配置下限', '已配置下限'), ('已配置上限', '已配置上限'), ('资料待核', '待核'))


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
        self.add(form, 'outbound_mode', '出库方式', [('全部',''), ('单件（含空白按1）','单件'),
            ('箱规品（整数大于1）','箱规品'), ('小数步长','小数步长'), ('空白按1','空白按1'),
            ('非法出库量（待核）','非法出库量')], spec.outbound_mode)
        self.ranges = {}
        for key, title in (('box','标准装箱数量区间'), ('outbound','最小出库量区间')):
            low, high = (QLineEdit('' if n is None else str(n)) for n in getattr(spec, key))
            low.setPlaceholderText('最低')
            high.setPlaceholderText('最高')
            form.addRow(title, row_widget(low, label('至'), high))
            self.ranges[key] = low, high
        self.note = Brief('价格、箱规、类目和标签由同一仓记录满足；跨仓使用所选命中范围。')
        layout.addWidget(self.note)
        layout.addLayout(row(None, button('取消', self.reject), button('应用筛选', self.apply, True)))
        fit_dialog(self, 600, 555)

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
        self.scope.setMinimumContentsLength(8)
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

    def __init__(self, parent=None, *, compact=False, actual_prices=False, price_basis='sale'):
        super().__init__(parent)
        self.data = None
        self.batch = None
        self.tag_values = {}
        self.advanced_values = {}
        self.custom_price = (None,None)
        self.price_error = ''
        self.price_basis = price_basis
        self.price_title = '采购价' if price_basis == 'purchase' else '基本售价'
        title = self.price_title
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
            body.addLayout(row(self.category,self.tags_button,self.coverage,self.attribute,self.extra,None))
        else:
            body.addLayout(row(self.search, self.exact, self.category, self.tags_button,
                               self.coverage, self.attribute, self.extra, self.reset_button))
        self.price_range = combo((('全部'+title,''),('自定义区间','custom'),
                            *((title,f'band{index}') for index,(title,_,_) in enumerate(pricing.RANGES)),
                            (title+'缺失','missing'),(title+'待核','pending')))
        self.price_range.setObjectName('catalogBasicSalePriceRange')
        self.price_range.setMinimumContentsLength(9)
        self.price_scope = combo((('任一仓'+title,pricing.ANY), *((w+title,w) for w in WAREHOUSES),
                                  ('两仓价格均命中',pricing.BOTH),
                                  *((('本批实际供货仓',pricing.ACTUAL),) if actual_prices else ())))
        self.price_scope.setObjectName('catalogBasicSalePriceWarehouse')
        self.price_scope.setMinimumContentsLength(10)
        self.price_order = combo((('默认排序',''),(title+'升序','asc'),(title+'降序','desc')))
        self.price_order.setMinimumContentsLength(8)
        self.price_order.setToolTip(f'任一仓或双仓价格排序取命中仓中最低的有效{title}，待核及缺价列在最后。')
        self.price_edits = QLineEdit(),QLineEdit()
        for value,placeholder in zip(self.price_edits,('最低价','最高价')):
            value.setPlaceholderText(placeholder)
            value.setFixedWidth(73)
            value.editingFinished.connect(self.price_changed)
        low,high = self.price_edits
        self.price_to = label('至')
        self.price_units = label('元')
        price_label = label(title)
        price_label.setToolTip('读取可核验的库存单位采购价。' if price_basis == 'purchase'
                               else '读取各供货仓商品资料中给门店的基本售价。')
        body.addLayout(row(price_label,self.price_range,self.price_scope,self.price_order,None,
                           low,self.price_to,high,self.price_units))
        self.price_hint = Brief()
        self.price_hint.hide()
        body.addWidget(self.price_hint)
        self.price_range.currentIndexChanged.connect(self.price_changed)
        self.price_scope.currentIndexChanged.connect(self.price_changed)
        self.price_order.currentIndexChanged.connect(self.notify)
        self.price_controls()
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

    def price_controls(self):
        mode = self.price_range.currentData()
        for widget in (*self.price_edits,self.price_to,self.price_units):
            widget.setVisible(mode=='custom')
        if mode == 'custom':
            self.price_hint.update_text(self.price_error or '自定义区间含最低和最高，空白端表示不限。')
        elif mode and mode.startswith('band'):
            self.price_hint.update_text('快捷价格段含最低价，最高价归到下一段。')
        elif self.price_scope.currentData()==pricing.ACTUAL:
            self.price_hint.update_text('先列出任一仓候选；实际目标以已选门店的本批留存供货仓逐组合核对。')
        self.price_hint.setVisible(mode=='custom' or bool(mode and mode.startswith('band'))
                                   or self.price_scope.currentData()==pricing.ACTUAL)

    def price_changed(self, *_):
        self.price_error = ''
        if self.price_range.currentData()=='custom':
            try:
                bounds = tuple(pricing.number(edit.text()) if edit.text().strip() else None for edit in self.price_edits)
                if any(value is None and edit.text().strip() for value,edit in zip(bounds,self.price_edits)):
                    raise ValueError(f'请填写非负{self.price_title}。')
                if all(v is not None for v in bounds) and bounds[0]>bounds[1]:
                    raise ValueError('最低价格须小于或等于最高价格。')
                self.custom_price = bounds
            except ValueError as exc:
                self.price_error = str(exc)
        self.price_controls()
        self.notify()

    def price_query(self):
        mode = self.price_range.currentData()
        scope = self.price_scope.currentData()
        if mode in ('pending','missing'):
            return {'price_scope':scope,'price_state':mode}
        if mode=='custom':
            return {'price_scope':scope,'price':self.custom_price}
        if mode and mode.startswith('band'):
            _,low,high = pricing.RANGES[int(mode[4:])]
            return {'price_scope':scope,'price':(low,high),'price_high_open':True}
        return {'price_scope':scope}

    def query(self):
        return Query(search=self.search.text(), exact=self.exact.isChecked(), category=tuple(self.category.currentData() or ()),
                     coverage=self.coverage.currentData() or '', attribute=self.attribute.currentData() or '',
                     batch=self.batch, price_order=self.price_order.currentData(), price_basis=self.price_basis,
                     **self.price_query(),
                     **self.tag_values, **self.advanced_values)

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
        keys = ('model', 'unit', 'state', 'packing', 'kind', 'outbound_mode')
        text.extend(scopes[key] for key in keys if scopes.get(key))
        for key, title in (('box','装箱'), ('outbound','最小出库')):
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
        for editor in self.price_edits:
            editor.clear()
        self.custom_price = (None,None)
        for box in (self.coverage,self.category,self.attribute,self.price_range,self.price_scope,self.price_order):
            box.setCurrentIndex(0)
        self.price_changed()
