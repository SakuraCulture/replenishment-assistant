"""Store and product selection for an explicitly scoped stocking target."""
from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QDialog, QFormLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from configuration_ui import fit_dialog
from policy_editor_ui import Picker, field
from store_profiles import select
from table_readability import install
from ui_controls import button, label


class Editor(QDialog):
    def __init__(self, parent, stores, products, day, actor='', initial=None, *, edit=False, store_scope=()):
        super().__init__(parent)
        self.setObjectName('productStrategyEditor')
        self.setWindowTitle('编辑商品经营策略' if edit else '新建商品经营策略')
        self.stores, self.products, self.entry = stores, products, initial if edit else None
        self.saved_quantities = {initial['sku']: (initial['unit'], str(initial['minimum']))} if initial else {}
        self.requests, self.store_picker, self.product_picker = None, None, None
        self.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setSpacing(7)
        layout.addWidget(label('指定商品最低持有量', 'consoleHeading'))
        layout.addWidget(label('按当前库存与有效在途保障补后目标。最终安排由准入、箱规、供货及预算决定。', 'muted'))
        if edit:
            layout.addWidget(label(f"{stores.get(initial['store'], {}).get('name') or initial['store']} · "
                                   f"{initial['product']}（{initial['sku']}） · V{initial['revision']:03d}"))
            body = layout
        else:
            from configuration_ui import Tabs
            self.picks = Tabs(self, (
                ('选择门店', self.store_page),
                ('选择商品', self.product_page),
                ('目标与有效期', self.quantities_page),
            ))
            layout.addWidget(self.picks, 1)
            # Each page is populated once; the selection remains an explicit list.
            for page in ('选择门店','选择商品','目标与有效期'):
                self.picks.show_page(page)
            initial_stores = tuple(store_scope) or ((initial['store'],) if initial else ())
            self.store_picker.select(initial_stores)
            if initial:
                self.product_picker.select((initial['sku'],))
            self.picks.show_page('选择门店')
            body = self.value_layout
        if edit:
            self.quantities(body)
            self.fill_lines((initial['sku'],))
        form = QFormLayout()
        self.name = field(form, '策略名称', QLineEdit(initial['name'] if initial else ''))
        self.name.setMaxLength(100)
        self.start = field(form, '生效业务日期', self.date_editor(initial['start'] if initial else day))
        self.end = self.date_editor((initial or {}).get('end') or day)
        self.long_term = QCheckBox('长期有效')
        self.long_term.setChecked(not (initial or {}).get('end'))
        self.end.setEnabled(not self.long_term.isChecked())
        self.long_term.toggled.connect(self.end.setDisabled)
        expiry = QHBoxLayout()
        expiry.addWidget(self.end)
        expiry.addWidget(self.long_term)
        expiry.addStretch()
        form.addRow('失效日期（含当日）', expiry)
        self.reason = field(form, '经营原因', QLineEdit(initial['reason'] if initial else ''))
        self.reason.setPlaceholderText('例如：重点引流、门店要求、节假日保障')
        self.reason.setMaxLength(200)
        self.actor = field(form, '维护人', QLineEdit(actor))
        self.actor.setMaxLength(60)
        body.addLayout(form)
        self.feedback = QLabel()
        self.feedback.setObjectName('muted')
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        self.scope = label('', 'muted')
        actions.addWidget(self.scope, 1)
        if not edit:
            self.next = button('下一步', self.next_page)
            actions.addWidget(self.next)
            self.store_picker.selection_changed.connect(self.selection_changed)
            self.product_picker.selection_changed.connect(self.selection_changed)
            self.selection_changed()
        actions.addWidget(button('取消', self.reject))
        self.review_button = button('预览策略影响', self.validate, True)
        actions.addWidget(self.review_button)
        layout.addLayout(actions)
        fit_dialog(self, 1090 if not edit else 860, 700 if not edit else 550)

    @staticmethod
    def date_editor(value):
        editor = QDateEdit(QDate.fromString(value, Qt.DateFormat.ISODate))
        editor.setDisplayFormat('yyyy-MM-dd')
        editor.setCalendarPopup(True)
        return editor

    def store_page(self):
        picker = self.store_picker = Picker('门店', ('门店名称', '编码', '省份', '城市', '区县', '店型'), self)
        picker.set_rows(((c, (p['name'], c, p['province'], p['city'], p['district'], p['store_type']))
                         for c, p in self.stores.items()))
        controls = {}
        for key, title in (('province','全部省份'), ('city','全部城市'), ('store_type','全部店型')):
            choice = QComboBox()
            choice.addItem(title, '')
            for v in sorted({p[key] for p in self.stores.values() if p[key]}):
                choice.addItem(v, v)
            picker.filters.addWidget(choice)
            controls[key] = choice
        def filter_stores(*_):
            keys = {p['code'] for p in select(self.stores.values(),
                    {key: widget.currentData() for key, widget in controls.items()})}
            picker.predicate = keys.__contains__
            picker.rebuild()
        for choice in controls.values():
            choice.currentIndexChanged.connect(filter_stores)
        return picker

    def product_page(self):
        picker = self.product_picker = Picker('商品', ('商品名称','商品编码','条码','库存单位','来源／待核'), self)
        picker.search.setPlaceholderText('搜索商品编码、条码或名称')
        picker.set_rows((sku, (p['name'], sku, '、'.join(p['barcodes']), p['unit'],
                              p.get('issue') or ' / '.join(p['warehouses']) or '本批资料'))
                        for sku, p in self.products.items())
        return picker

    def quantities_page(self):
        widget = QWidget(self)
        self.value_layout = QVBoxLayout(widget)
        controls = QHBoxLayout()
        self.uniform = QLineEdit()
        self.uniform.setPlaceholderText('统一最低持有量')
        self.uniform.setMaximumWidth(175)
        controls.addWidget(self.uniform)
        controls.addWidget(button('填入所选商品', self.set_uniform))
        controls.addStretch()
        self.value_layout.addLayout(controls)
        self.quantities(self.value_layout)
        return widget

    def quantities(self, layout):
        self.table = QTableWidget(0, 4)
        self.table.setObjectName('productStrategyQuantities')
        self.table.setHorizontalHeaderLabels(('商品名称', '商品编码', '库存单位', '最低持有量'))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, width in ((1,145),(2,105),(3,125)):
            self.table.setColumnWidth(i, width)
        install(self.table)
        layout.addWidget(self.table, 1)

    def current_cells(self):
        return {self.table.item(row, 1).text(): (self.table.item(row, 2).text(), self.table.item(row, 3).text())
                for row in range(self.table.rowCount())}

    def fill_lines(self, keys):
        self.saved_quantities.update(self.current_cells())
        self.table.setRowCount(len(keys))
        for row, sku in enumerate(keys):
            product = self.products.get(sku, {})
            unit, count = self.saved_quantities.get(sku, ('', ''))
            unit = product.get('unit') or unit
            name = product.get('name') or (self.entry or {}).get('product') or sku
            for col, value in enumerate((name, sku, unit, count)):
                item = QTableWidgetItem(value)
                if col < 2 or col == 2 and product.get('unit'):
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, col, item)

    def selection_changed(self):
        keys = tuple(self.product_picker.checked)
        if self.table.rowCount() != len(keys) or tuple(self.current_cells()) != keys:
            self.fill_lines(keys)
        self.scope.setText(f'{len(self.store_picker.checked)} 家 × {len(keys)} 款')
        self.scope.setToolTip('最终范围按此处选定的门店编码保存')

    def next_page(self):
        current = self.picks.key
        self.picks.show_page({'选择门店':'选择商品','选择商品':'目标与有效期',
                              '目标与有效期':'选择门店'}[current])

    def set_uniform(self):
        for row in range(self.table.rowCount()):
            self.table.item(row, 3).setText(self.uniform.text())

    def validate(self):
        if self.entry:
            stores = (self.entry['store'],)
            identity = {'id': self.entry['id'], 'expected': self.entry['revision']}
        else:
            stores = tuple(self.store_picker.checked)
            identity = {}
        selected = self.current_cells()
        if not stores or not selected:
            self.feedback.setText('请至少勾选一家门店和一款商品。')
            return
        if not self.name.text().strip() or not self.reason.text().strip() or not self.actor.text().strip():
            if not self.entry:
                self.picks.show_page('目标与有效期')
            self.feedback.setText('请填写策略名称、经营原因及维护人。')
            return
        fields = {'name': self.name.text(), 'start': self.start.date().toString(Qt.DateFormat.ISODate),
                  'end': None if self.long_term.isChecked() else self.end.date().toString(Qt.DateFormat.ISODate),
                  'reason': self.reason.text()}
        self.requests = [{**fields, **identity, 'store': store, 'sku': sku, 'unit': unit, 'minimum': count}
                         for store in stores for sku, (unit, count) in selected.items()]
        self.accept()


class BatchEditor(QDialog):
    def __init__(self, parent, rows, actor):
        super().__init__(parent)
        self.rows = rows
        self.setObjectName('productStrategyBatch')
        self.setWindowTitle('批量调整商品经营策略')
        layout = QVBoxLayout(self)
        layout.addWidget(label(f'调整 {len(rows):,} 条所选策略', 'consoleHeading'))
        layout.addWidget(label('空白字段沿用保存值。最低持有量可填 0。', 'muted'))
        form = QFormLayout()
        self.count = field(form, '统一最低持有量', QLineEdit())
        self.start = field(form, '生效业务日期', QLineEdit())
        self.end = field(form, '失效日期', QLineEdit())
        self.start.setPlaceholderText('YYYY-MM-DD')
        self.end.setPlaceholderText('YYYY-MM-DD 或 长期有效')
        self.reason = field(form, '经营原因', QLineEdit())
        self.actor = field(form, '维护人', QLineEdit(actor))
        layout.addLayout(form)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('取消', self.reject))
        actions.addWidget(button('预览变更', self.accept, True))
        layout.addLayout(actions)
        fit_dialog(self, 670, 390)

    def requests(self):
        fields = {k: widget.text().strip() for k, widget in (('minimum', self.count), ('start', self.start),
                  ('end', self.end), ('reason', self.reason)) if widget.text().strip()}
        if fields.get('end') == '长期有效':
            fields['end'] = None
        return [{**fields, 'id': p['id'], 'expected': p['revision']} for p in self.rows]
