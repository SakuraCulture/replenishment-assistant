"""The established editor for durable supply and budget defaults."""
import copy

from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout

from app_defaults import WAREHOUSES
import store_defaults
import work_repository as wr
from ui_controls import button, label


def edit_routes(parent, host, codes, saved):
    if not codes:
        return
    d = QDialog(parent)
    d.setWindowTitle('保存门店默认主从仓与预算')
    v = QVBoxLayout(d)
    v.addWidget(label(f'所选 {len(codes)} 家门店 · 仅修改勾选项 · 保存门店默认'))
    form = QFormLayout()
    primary, secondary = QComboBox(), QComboBox()
    primary.addItem('未指定', None)
    secondary.addItem('无从仓', None)
    for wh in WAREHOUSES:
        primary.addItem(wh, wh)
        secondary.addItem(wh, wh)
    routes = QCheckBox('修改默认主从仓')
    form.addRow(routes)
    form.addRow('默认主仓', primary)
    form.addRow('默认从仓', secondary)
    budget = QCheckBox('修改默认预算')
    mode = QComboBox()
    mode.addItems(['未指定', '不限预算', '限定预算'])
    amount = QLineEdit()
    first = saved.get(codes[0], {}).get('ui', {})
    primary.setCurrentIndex(max(0, primary.findData(first.get('primary'))))
    secondary.setCurrentIndex(max(0, secondary.findData(first.get('secondary'))))
    mode.setCurrentIndex(first.get('mode', 0))
    amount.setText(str(first.get('amount', '')))
    form.addRow(budget)
    form.addRow('默认预算方式', mode)
    form.addRow('默认预算金额', amount)
    v.addLayout(form)
    row = QHBoxLayout()
    row.addWidget(button('取消', d.reject))
    row.addWidget(button('核对并保存默认', d.accept, True))
    v.addLayout(row)
    if d.exec() != QDialog.DialogCode.Accepted or not (routes.isChecked() or budget.isChecked()):
        return
    try:
        old = host.work_repository.stores()
        if any(old.get(s) != saved.get(s) for s in codes):
            raise ValueError('门店默认已变化，请刷新后重新核对')
        if budget.isChecked() and mode.currentIndex() == 2:
            from decimal import Decimal
            number = Decimal(amount.text())
            if not number.is_finite() or number < 0:
                raise ValueError('预算须为非负有限数字')
        values = {}
        differences = []
        for code in codes:
            before = old.get(code, {}).get('ui') or (host.store_ui(code) if code in host.store_widgets else {})
            ui = copy.deepcopy(before)
            if routes.isChecked():
                ui.update(primary=primary.currentData(), secondary=secondary.currentData())
            if budget.isChecked():
                ui.update(mode=mode.currentIndex(), amount=amount.text().strip())
            p = copy.deepcopy((saved.get(code) or {}).get('preset') or host.preset_for(code))
            values[code] = store_defaults.record(p, p['config'], ui, old.get(code), include_budget=budget.isChecked(), saved=wr.now(),preserve_implicit=True)
            for k in ('primary', 'secondary', 'mode', 'amount'):
                if before.get(k) != values[code]['ui'].get(k):
                    differences.append([code, {'primary':'主仓','secondary':'从仓','mode':'预算方式（0未指定/1不限/2限额）','amount':'预算金额'}[k], before.get(k), values[code]['ui'].get(k)])
        from interaction_ui import review_rows
        if not review_rows(parent, '核对门店默认变化', ['门店', '项目', '原值', '新值'], differences,
                           '仅保存以后使用的默认；当前作业和历史签发不变。', '保存门店默认'):
            return
        host.work_repository.save_stores(values,expected={s:old.get(s) for s in codes})
        host.saved_store_defaults = {**old, **values}
        return True
    except Exception as exc:
        QMessageBox.warning(parent, '未保存', str(exc))
