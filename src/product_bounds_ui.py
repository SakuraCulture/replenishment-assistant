"""Shared controls for independently maintaining either stock bound."""
from PySide6.QtWidgets import QDialog, QFormLayout, QLineEdit, QMessageBox, QVBoxLayout, QWidget

from configuration_ui import fit_dialog
from daily_desk import Brief, row
from product_catalog_filters import combo
from product_strategies import nature
from preissue import decimal
from ui_controls import button

FIELDS = (('minimum', '最低持有量'), ('maximum', '最高持有量'))
TYPES = (('全部限制类型', ''), ('仅下限', 'lower'), ('仅上限', 'upper'), ('同时有上下限', 'both'),
         ('固定目标', 'fixed'), ('停止新增补货', 'stop'), ('上下限冲突', 'conflict'), ('资料待核', 'issue'))
NATURE_BY_FILTER = {'fixed': '固定目标', 'stop': '停止新增补货', 'conflict': '策略冲突'}


def matches_kind(bounds, kind, issue=False):
    lower, upper = bounds
    if kind == 'issue':
        return bool(issue)
    if kind == 'lower':
        return lower is not None and upper is None
    if kind == 'upper':
        return lower is None and upper is not None
    if kind == 'both':
        return lower is not None and upper is not None
    return not kind or nature(lower, upper) == NATURE_BY_FILTER.get(kind)


def edit_value(value, title):
    value = value.strip()
    if value == '清除':
        return None
    number = decimal(value, title)
    if not 0 <= number <= 2**53-1:
        raise ValueError(f'{title}须为可精确记录的非负数量')
    return value


def display(value):
    return '清除' if value is None else str(value)


class Bounds(QWidget):
    def __init__(self, parent=None, *, clear_upper=False):
        super().__init__(parent)
        self.controls = {}
        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        for key, title in FIELDS:
            choice = combo((('保持原值','keep'), ('设置数量','set'), ('清除限制','clear')))
            choice.setObjectName('productBoundMode_'+key)
            choice.setMinimumContentsLength(7)
            amount = QLineEdit()
            amount.setObjectName('productBoundAmount_'+key)
            amount.setPlaceholderText('按商品 SKU 数量填写，可填 0')
            amount.setEnabled(False)
            choice.currentIndexChanged.connect(lambda _, c=choice, a=amount: a.setEnabled(c.currentData() == 'set'))
            self.controls[key] = choice, amount
            form.addRow(title, row(choice, amount))
        if clear_upper:
            choice, _ = self.controls['maximum']
            choice.setCurrentIndex(choice.findData('clear'))

    def values(self):
        fields = {}
        for key, title in FIELDS:
            choice, amount = self.controls[key]
            mode = choice.currentData()
            if mode == 'set':
                if not amount.text().strip() or amount.text().strip() == '清除':
                    raise ValueError(f'请填写{title}，或选择清除限制')
                fields[key] = edit_value(amount.text(), title)
            elif mode == 'clear':
                fields[key] = None
        return fields


def batch_bounds(parent, count, *, clear_upper=False):
    dialog = QDialog(parent)
    dialog.setWindowTitle('清除指定上限' if clear_upper else '批量设置库存上下限')
    dialog.setObjectName('productBoundsBatch')
    layout = QVBoxLayout(dialog)
    layout.addWidget(Brief(f'已选 {count:,} 项 · 按商品 SKU 数量设置，单位名称可缺省'))
    bounds = Bounds(dialog, clear_upper=clear_upper)
    layout.addWidget(bounds)
    layout.addWidget(Brief('上限设为 0 会停止新增自动补货。清除上限后按其余有效策略计算。'))

    def proceed():
        try:
            dialog.changes = bounds.values()
        except ValueError as error:
            QMessageBox.warning(dialog, '库存上下限待核', str(error))
            return
        dialog.accept()

    layout.addLayout(row(None, button('取消',dialog.reject), button('应用到待修改清单',proceed,True)))
    fit_dialog(dialog, 560, 240)
    return dialog.changes if dialog.exec() == QDialog.DialogCode.Accepted else None
