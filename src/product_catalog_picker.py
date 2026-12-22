"""Stable cross-filter product selection with optional business-specific row edits."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFrame, QInputDialog, QTableView, QVBoxLayout,
)

from business_ui import grid
from configuration_ui import Board, SelectionModel, fit_dialog, heading
from daily_desk import Brief, row
from preissue import decimal
from product_catalog_ui import Browser, Pager, summary_row
from product_strategy_identity import SKU_UNIT
from ui_controls import button, label
import product_catalog_price as pricing


class EditableRows(SelectionModel):
    edited = Signal(object, object)
    field_edited = Signal(object, int, object)

    def __init__(self, headers, parent, selectable=True):
        super().__init__(headers, parent, selectable)
        self.amount_columns = ()
        self.editable = set()

    def can_edit(self, index):
        return index.isValid() and index.column() in self.amount_columns and self.keys[index.row()] in self.editable

    def flags(self, index):
        flags = super().flags(index)
        if self.can_edit(index):
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.EditRole and self.can_edit(index):
            return str(self.rows[index.row()][index.column()])
        return super().data(index, role)

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if role == Qt.ItemDataRole.EditRole and self.can_edit(index):
            key, value = self.keys[index.row()], str(value).strip()
            values = list(self.rows[index.row()])
            values[index.column()] = value
            self.rows[index.row()] = values
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole])
            self.edited.emit(key, value)
            self.field_edited.emit(key, index.column(), value)
            return True
        return super().setData(index, value, role)


def amount_dialog(parent):
    value, ok = QInputDialog.getText(parent, '批量设量', '最低持有量（按商品 SKU 数量填写）')
    if not ok:
        return None
    try:
        amount = decimal(value, '最低持有量')
        if amount < 0 or amount > 2**53-1:
            raise ValueError('最低持有量须为可精确记录的非负数量')
    except (ValueError, OverflowError) as exc:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(parent, '数量待核', str(exc))
        return None
    return value.strip()


def valid_amount(value):
    if str(value).strip() == '':
        return True
    try:
        return 0 <= decimal(value, '最低持有量') <= 2**53-1
    except (ValueError, OverflowError):
        return False


def configure_edits(board, *columns):
    board.model.amount_columns = columns
    board.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                               QAbstractItemView.EditTrigger.SelectedClicked |
                               QAbstractItemView.EditTrigger.EditKeyPressed)


class Picker(QDialog):
    def __init__(self, parent, host, *, single=False, current=None, quantities=None, store=None,
                 preselected=(), actual_prices=False, choice_specs=None, allow_empty=False, price_basis='sale',
                 excluded_skus=()):
        super().__init__(parent)
        self.setWindowTitle('选择商品')
        self.setObjectName('sharedProductPicker')
        self.current = current
        self.quantities = dict(quantities or {})
        self.keys = ()
        self.single = single
        self.allow_empty = allow_empty
        self.result_values = None
        self.result_specs = {}
        layout = QVBoxLayout(self)
        self.browser = Browser(host, self, picker=True, single=single, store=store, actual_prices=actual_prices,
                               price_basis=price_basis, excluded_skus=excluded_skus)
        self.browser.choice_specs.update(choice_specs or {})
        heading(layout, '选择商品', (button('核对单位／条码', self.browser.observations),
                                   button('查看完整资料', self.browser.details)))
        layout.addWidget(self.browser, 1)
        if not single:
            self.selected_panel = self.selection_panel()
            split = self.browser.board.split
            split.addWidget(self.selected_panel)
            sizes = split.sizes()[:-1]
            split.setStretchFactor(split.count()-1, 0)
            split.setSizes([*sizes, 375])
            self.browser.board.model.changed.connect(self.show_selection)
            self.browser.results_changed.connect(self.show_selection)
            self.browser.checked.update(set(preselected).union(self.quantities) - self.browser.excluded_skus)
            self.show_selection()
        self.choose = button('确认选择', self.apply, True)
        self.note = Brief()
        layout.addLayout(summary_row(self.note, button('取消', self.reject), self.choose))
        self.browser.focused.connect(self.update_choose)
        self.browser.added.connect(self.choose_one)
        self.update_choose()
        fit_dialog(self, 1380 if not single else 1160, 760)
        self.browser.start()

    def selection_panel(self):
        panel = QFrame()
        panel.setObjectName('consolePanel')
        panel.setMinimumWidth(342)
        panel.setMaximumWidth(490)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(7, 6, 7, 6)
        title = '已选商品及最低持有量' if self.current is not None else '已选商品'
        layout.addWidget(label(title, 'consoleHeading'))
        self.outside = button('筛选外已选', self.toggle_outside)
        self.outside.setCheckable(True)
        layout.addLayout(row(self.outside, None))
        headings = ['商品名称','商品编码','库存单位']
        self.selection_amounts = self.current is not None
        if self.selection_amounts:
            headings.extend(('当前下限','新下限','资料检查'))
        self.selected_table, _ = grid(panel, headings)
        self.selected_table.setObjectName('selectedProductQuantities' if self.selection_amounts else 'selectedProducts')
        self.selected_table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.selection = EditableRows(headings, panel, False)
        self.selected_table.setModel(self.selection)
        self.selected_table.verticalHeader().hide()
        self.selected_table.horizontalHeader().setStretchLastSection(False)
        self.selected_table.horizontalHeader().setMinimumSectionSize(46)
        reading = self.selected_table.reading_controller
        reading.apply()
        saved = getattr(QApplication.instance(),'reading_settings',{}).get('tables',{})
        if reading.key not in saved:
            for col,width in enumerate((120,87,60,61,73,122)[:len(headings)]):
                self.selected_table.setColumnWidth(col,width)
        if self.selection_amounts:
            self.selected_table.setColumnHidden(1, True)
            self.selected_table.setColumnHidden(5, True)
            self.selection.amount_columns = (4,)
            self.selection.edited.connect(self.change_amount)
            self.selected_table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                                QAbstractItemView.EditTrigger.SelectedClicked |
                                                QAbstractItemView.EditTrigger.EditKeyPressed)
        layout.addWidget(self.selected_table, 1)
        controls = [button('移除选中', self.remove)]
        if self.selection_amounts:
            controls.insert(0, button('批量设量', self.uniform))
            controls.append(button('字段', self.toggle_fields))
        layout.addLayout(row(*controls, None))
        self.selection_pages = Pager()
        self.selection_pages.moved.connect(self.show_selection)
        layout.addWidget(self.selection_pages)
        return panel

    def toggle_fields(self):
        hidden = self.selected_table.isColumnHidden(1)
        for column in (1, 5):
            self.selected_table.setColumnHidden(column, not hidden)

    def toggle_outside(self):
        self.selection_pages.index = 0
        self.show_selection()

    def show_selection(self):
        data = self.browser.data
        keys = self.browser.checked - self.browser.in_scope if self.outside.isChecked() else self.browser.checked
        ordered = sorted(keys)
        self.selection_pages.total(len(ordered))
        rows, editable = [], set()
        for sku in self.selection_pages.subset(ordered):
            product = data.products.get(sku) if data else None
            name, unit = self.browser.known.get(sku, (sku, ''))
            if product:
                name, unit = product.name, product.unit
                issue = product.identity_issue
            else:
                issue = '已选商品当前资料缺失'
            row_data = (name, sku, unit or ('待核' if issue else SKU_UNIT))
            if self.selection_amounts:
                amount = self.quantities.get(sku, '')
                if product and not issue:
                    editable.add(sku)
                row_data += (self.current.get(sku, '未设置'), amount or ('待核' if issue else ''), issue or ('已核对' if valid_amount(amount) else '数量待核'))
            rows.append((sku, row_data))
        self.selection.editable = editable
        current = self.selected_table.currentIndex()
        remember = self.selection.keys[current.row()] if current.isValid() and current.row() < len(self.selection.keys) else None
        self.selection.set_rows(rows)
        if remember in self.selection.keys:
            self.selected_table.setCurrentIndex(self.selection.index(self.selection.keys.index(remember), 0))
        self.update_choose()

    def update_choose(self, *_):
        if not hasattr(self, 'choose'):
            return
        if self.single:
            self.choose.setEnabled(bool(self.browser.board.current()) and not self.browser.query_pending)
            self.note.update_text('选定一款商品')
        else:
            checked = self.browser.checked
            resolving_actual = (self.browser.query_pending and
                                (self.browser.actual_scope or self.browser.filters.price_scope.currentData()==pricing.ACTUAL))
            self.choose.setEnabled(bool(checked or self.allow_empty) and not self.browser.filters.price_error
                                   and not resolving_actual and not self.browser.joined.session.error)
            suffix = ' · 出库条件将在确认后按门店实际仓复核' if self.browser.actual_scope and self.browser.choice_specs else ''
            self.note.update_text(f'已选 {len(checked):,} 款 · 筛选外 {len(checked - self.browser.in_scope):,} 款'+suffix)

    def change_amount(self, key, value):
        self.quantities[key] = value
        self.update_choose()

    def uniform(self):
        if (value := amount_dialog(self)) is None:
            return
        picked = self.selected_keys()
        keys = picked or (self.browser.checked-self.browser.in_scope if self.outside.isChecked() else self.browser.checked)
        data = self.browser.data
        available = {sku for sku in keys if data and sku in data.products
                     and not data.products[sku].identity_issue}
        self.quantities.update(dict.fromkeys(available, value))
        self.show_selection()

    def selected_keys(self):
        return {self.selection.keys[index.row()] for index in self.selected_table.selectionModel().selectedRows()}

    def remove(self):
        keys = self.selected_keys()
        self.browser.checked.difference_update(keys)
        for key in keys:
            self.quantities.pop(key, None)
        self.browser.board.model.selection_changed()

    def choose_one(self, key):
        if not self.browser.query_pending:
            self.result_values = key
            self.accept()

    def apply(self):
        if self.single:
            self.choose_one(self.browser.board.current())
            return
        if self.browser.filters.price_error or not self.choose.isEnabled():
            return
        self.result_specs = dict(self.browser.choice_specs)
        self.result_values = {sku: self.quantities.get(sku, '') for sku in sorted(self.browser.checked)}
        self.accept()

    def done(self, result):
        self.browser.trigger.stop()
        self.browser.loader.stop()
        super().done(result)
