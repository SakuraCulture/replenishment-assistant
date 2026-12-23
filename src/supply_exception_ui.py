"""Explicit pair scope; applying a filter never expands a saved selection."""
from collections import Counter
from itertools import product
from pathlib import Path

from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QLineEdit, QMessageBox,
                               QTableView, QVBoxLayout, QWidget)
from app_defaults import WAREHOUSES
from business_ui import GridModel, run
from configuration_ui import SelectionModel
from daily_desk import row
from supply_exceptions import commit, history, records
from supply_preview import preview
from ui_controls import button, label

HEAD = ('门店编码','商品编码','门店','商品名称','原供货顺序','原禁供','拟禁供','原归属','预计归属','变化','判断原因')


def import_pairs(path, stores):
    import openpyxl
    from purchase_io import code
    book = openpyxl.load_workbook(path, read_only=True)
    try:
        rows = book.active.values
        first = next(rows, ())
        if first[:2] != HEAD[:2]:
            raise ValueError('前两列请用门店编码、商品编码。每行一个店品，编码请使用文本。')
        result = {}
        for i, values in enumerate(rows, 2):
            if not any(v is not None for v in values):
                continue
            if len(values)<2 or not all(isinstance(v,str) for v in values[:2]):
                raise ValueError(f'第{i}行请用文本格式填写两个编码')
            s,k = map(code, values[:2])
            if s not in stores:
                raise ValueError(f'第{i}行门店编码未找到')
            result[s,k] = None
        if not result:
            raise ValueError('没有店品记录')
        return tuple(result)
    finally:
        book.close()


def export(path, headers, values):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    book = openpyxl.Workbook(write_only=True)
    sheet = book.create_sheet('分仓禁供')
    sheet.append(headers)
    for values_row in values:
        cells = []
        for item in values_row:
            cell = WriteOnlyCell(sheet, value=str(item))
            cell.data_type = 's'
            cells.append(cell)
        sheet.append(cells)
    book.save(path)


class SupplyPage(QWidget):
    def __init__(self, parent, host):
        super().__init__(parent)
        self.host, self.path = host, host.work_repository.path
        self.stores = self.skus = self.pairs = ()
        self.names = {}
        self.pending = None
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        self.first = button('选门店', self.choose_store)
        self.second = button('选商品', self.choose_goods)
        box.addLayout(row(self.first, self.second, button('导入店品', self.load), button('清空范围', self.reset),
                          None, button('现有禁供', self.entered), button('变更记录', self.log), button('导出当前表', self.output)))
        self.mode = QComboBox()
        self.mode.addItems(['禁止供货','解除禁供'])
        self.checks = {w: QCheckBox(w) for w in WAREHOUSES}
        self.mode.currentIndexChanged.connect(self.invalidate)
        for check in self.checks.values():
            check.toggled.connect(self.invalidate)
        self.operator, self.reason = QLineEdit(), QLineEdit()
        self.operator.setPlaceholderText('经办人')
        self.operator.setMaximumWidth(140)
        self.reason.setPlaceholderText('填写变更原因')
        box.addLayout(row(self.mode, *self.checks.values(), self.operator, self.reason,
                          button('预览变化', self.review, True)))
        self.note = label('')
        self.note.setWordWrap(True)
        box.addWidget(self.note)
        self.view = QTableView()
        self.view.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        box.addWidget(self.view, 1)
        self.apply = button('确认保存', self.save, True)
        self.apply.setEnabled(False)
        self.summary = label('')
        self.summary.setWordWrap(True)
        box.addLayout(row(self.summary, None, self.apply))

    def show_table(self, headers, values, select=False):
        old = self.view.model()
        if select:
            self.grid = SelectionModel(('勾选', *headers), self)
            self.grid.set_rows([((v[0],v[1]), ('',*v)) for v in values])
            self.grid.changed.connect(self.from_current)
        else:
            self.grid = GridModel(headers, values, self)
        self.view.setModel(self.grid)
        self.view.horizontalHeader().setResizeContentsPrecision(80)
        self.view.resizeColumnsToContents()
        self.view.horizontalHeader().setStretchLastSection(True)
        if old is not None:
            old.deleteLater()

    def from_current(self):
        self.pairs = tuple(sorted(self.grid.checked))
        self.stores = self.skus = ()
        self.invalidate()

    def invalidate(self, *_):
        self.apply.setEnabled(False)
        if self.pending:
            self.show_table(HEAD, [])
        self.pending = None
        self.first.setText(f'选门店（{len(self.stores)}）')
        self.second.setText(f'选商品（{len(self.skus)}）')
        span = f'明确选定 {len(self.pairs)} 组' if self.pairs else f'{len(self.stores)} 店 × {len(self.skus)} 款'
        self.note.setText(span+' · 只修改本次勾选的仓。解除后按原供货关系判断。')
        self.summary.setText('请选择范围及仓，再预览。下次新计算生效。')

    def reset(self):
        self.stores = self.skus = self.pairs = ()
        if isinstance(self.view.model(), SelectionModel):
            self.grid.checked.clear()
            self.grid.selection_changed()
        self.invalidate()

    def entered(self):
        try:
            from product_strategy_ui import roster
            self.names = roster(self.path)
            data = records(self.path)
            self.reset()
            self.show_table(('门店编码','商品编码','门店','当前禁供仓','版本'),
                            [(s,k,self.names.get(s,{}).get('name',s),'、'.join(ws),head['version'])
                             for s,head in sorted(data.items()) for k,ws in sorted(head['items'].items())], True)
            self.summary.setText(f'现有禁供 {self.grid.rowCount()} 组 · 可直接勾选行办理，也可重新选店、选品。')
        except Exception as exc:
            self.invalidate()
            self.summary.setText('读取失败 · '+str(exc))

    def choose_store(self):
        from product_strategy_editor import StorePicker
        picker = StorePicker(self, self.names, preselected=self.stores)
        if picker.exec():
            if self.pairs:
                self.reset()
            self.stores = picker.result_values
            self.invalidate()

    def choose_goods(self):
        from product_catalog_picker import Picker
        picker = Picker(self, self.host, preselected=self.skus, allow_empty=True)
        if picker.exec():
            if self.pairs:
                self.reset()
            self.skus = tuple(picker.result_values)
            self.invalidate()

    def log(self):
        try:
            data = history(self.path)
            self.reset()
            self.show_table(('门店编码','商品编码','原禁供','新禁供','版本','时间','经办人','原因'), data)
            self.summary.setText(f'禁供变更明细 {len(data)} 条')
        except Exception as exc:
            self.summary.setText(str(exc))

    def output(self):
        path = QFileDialog.getSaveFileName(self,'导出当前表','分仓禁供.xlsx','Excel (*.xlsx)')[0]
        if path:
            try:
                i = int(isinstance(self.grid, SelectionModel))
                export(path,self.grid.headers[i:],(v[i:] for v in self.grid.rows))
                self.summary.setText('已导出 '+str(len(self.grid.rows))+' 行 · '+Path(path).name)
            except Exception as exc:
                QMessageBox.warning(self,'未导出',str(exc))

    def load(self):
        path = QFileDialog.getOpenFileName(self,'按前两列导入门店编码、商品编码','','Excel (*.xlsx)')[0]
        if path:
            try:
                pairs = import_pairs(path, self.names)
                self.reset()
                self.pairs = pairs
                self.invalidate()
            except Exception as exc:
                self.reset()
                QMessageBox.warning(self,'未导入',str(exc))

    def display(self, rows):
        self.show_table(HEAD, [(s,k,self.names.get(s,{}).get('name',s),*rest) for s,k,*rest in rows])

    def review(self):
        self.invalidate()
        pairs = self.pairs or tuple(product(self.stores,self.skus))
        sites = tuple(w for w,c in self.checks.items() if c.isChecked())
        if not pairs or not sites:
            self.summary.setText('请先选门店和商品，或勾选现有禁供行，再勾选要修改的仓。')
            return
        try:
            head, lines, rows = run(self, preview, (self.path,pairs,sites,self.mode.currentIndex()==1), '预览分仓禁供')
            self.display(rows)
            count = Counter(r[8] for r in rows)
            self.note.setText(f'{self.mode.currentText()} · {"、".join(sites)} · 共 {len(rows)} 组 · '+
                              ' · '.join(f'{k} {count[k]}' for k in ('转仓','转地采','无变化','待核')))
            self.pending = head, lines, rows
            self.summary.setText('依据本机资料预计，实际以新计算为准。待核不代表地采。')
            self.apply.setEnabled(True)
        except Exception as exc:
            self.summary.setText('预览未完成 · '+str(exc))

    def save(self):
        if not self.pending:
            return
        head, lines, rows = self.pending
        actor, why = self.operator.text().strip(), self.reason.text().strip()
        if not actor or not why:
            self.summary.setText('请填写经办人和变更原因。')
            return
        local = sum(r[7]=='地采' and r[6]!='地采' for r in rows)
        warn = f'其中 {local} 组将转地采，中心仓不再补货。' if local else ''
        if any(r[8]=='待核' for r in rows):
            warn += '部分归属待核，可能转地采。'
        if QMessageBox.question(self,'确认禁供范围',self.note.text()+'\n'+warn+'\n确认保存以上设置？',
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.apply.setEnabled(False)
        try:
            n = run(self, commit, (self.path, head, lines, actor, why), '保存分仓禁供', False)
            self.reset()
            self.display(rows)
            self.note.setText('本次保存回执 · 下次新计算生效，原作业不会追溯更新。')
            self.summary.setText(f'变更 {n} 组 · 未变 {len(lines)-n} 组 · 失败 0 组。下次计算生效，已算结果保持不变。')
        except Exception as exc:
            self.invalidate()
            self.summary.setText(f'本批 {len(lines)} 组未取得成功回执 · 请查变更记录并重新预览 · '+str(exc))
