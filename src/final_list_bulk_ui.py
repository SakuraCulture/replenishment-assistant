"""Preview-only batch quantity changes on the final-list draft."""
import copy
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

from PySide6.QtCore import Qt, QAbstractTableModel, QModelIndex, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QTabBar, QTableView, QVBoxLayout, QWidget

import final_list_filters as old_rules
import final_list_insights as insights
import preissue
import work_repository as wr
from restock_policy import guard_new
from runtime_support import checkpoint
from export_progress import RowProgress
from stocking_ui import AsyncDialog
from ui_controls import button


MODES = {
    '数量': {
        'add': '增加最小出库单位', 'subtract': '减少最小出库单位',
        'add_units': '增加库存单位', 'subtract_units': '减少库存单位',
        'packs': '每款设为相同最小出库单位个数', 'quantity': '设置相同库存单位数量', 'zero': '清零',
    },
    '重新铺货': {'reintroduce':'仅未经营可选商品 · 每款补足指定出库单位数'},
    '比例': {'percent_up': '在当前拟签发量基础上增加', 'percent_down': '在当前拟签发量基础上减少',
           'percent_of': '调整至当前拟签发量的比例'},
    '深度': {'days_up': '增加指定天数的需求量', 'days_down': '减少指定天数的需求量',
           'depth_target': '补后目标深度', 'depth_min': '补后最低深度', 'depth_max': '补后最高深度'},
    '持有量': {'held_target': '补后目标持有量', 'held_min': '补后最低持有量', 'held_max': '补后最高持有量'},
}
ROUNDING = {'nearest': ('就近取整', ROUND_HALF_UP), 'up': ('向上取整', ROUND_CEILING), 'down': ('向下取整', ROUND_FLOOR)}
EXACT_MODES = frozenset(('add', 'subtract', 'packs', 'quantity', 'zero'))
ZERO = Decimal(0)


def adjusted(row, current, mode, amount, rounding):
    """Return theoretical and pack-valid quantities, plus an unmet constraint if any."""
    if current is None or current < 0:
        raise ValueError('当前拟签发数量待核')
    if mode=='reintroduce':
        if amount<=0:raise ValueError('请输入正整数箱数或出库单位数')
        q=max(current,preissue.decimal(old_rules.adjusted_quantity(row,current,'packs',amount)))
        return q,preissue.quantity(q,row['BD']),''
    if mode in EXACT_MODES:
        quantity = old_rules.adjusted_quantity(row, current, mode, amount)
        return preissue.decimal(quantity), quantity, ''

    step = preissue.decimal(row.get('BD'), '箱规')
    if step <= 0:
        raise ValueError('箱规必须大于0')
    daily = insights.effective_daily(row) if mode.startswith(('days_', 'depth_')) else None
    if mode.startswith(('days_', 'depth_')) and (daily is None or daily <= 0):
        if insights.confirmed_no_sales(row):
            raise ValueError('无动销，按天数调整不适用')
        raise ValueError('无正值有效日均需求，深度调整待核')
    target = None
    holding = None
    if mode.startswith(('depth_', 'held_')):
        holding = insights.holding(row)
        if holding is None:
            raise ValueError('可用库存或在途待核')
        target = amount * daily if daily is not None else amount
        raw = max(ZERO, target - holding)
        if mode.endswith('_min'):
            if current >= raw:
                return current, preissue.scalar(current), ''
            rounding = 'up'
        elif mode.endswith('_max'):
            if holding <= target and current <= raw:
                return current, preissue.scalar(current), ''
            rounding = 'down'
    elif mode.startswith('percent_'):
        ratio = amount / 100
        raw = current * {'percent_up': 1 + ratio, 'percent_down': 1 - ratio, 'percent_of': ratio}[mode]
    elif mode in ('add_units', 'subtract_units', 'days_up', 'days_down'):
        change = amount if daily is None else amount * daily
        raw = current - change if mode in ('subtract_units', 'days_down') else current + change
    else:
        raise ValueError('未知批量调整方式')
    raw = max(ZERO, raw)
    quantity = preissue.quantity((raw / step).to_integral_value(rounding=ROUNDING[rounding][1]) * step, step)
    problem = ''
    if target is not None:
        held = holding + preissue.decimal(quantity)
        if mode.endswith('_max') and holding > target:
            problem = '现货加在途已超过上限，补货清零后仍超出'
        elif mode.endswith('_target') and held != target:
            problem = '现货加在途已超过目标' if holding > target else '按箱规取整后无法正好达到目标'
    return raw, quantity, problem


def plan(model, indices, mode, amount, reason, rounding='nearest', *, allow_skips=False, cancel=None, progress=None):
    reason = reason.strip()
    if not 1 <= len(reason) <= 200:
        raise ValueError('请填写1～200字调整原因')
    if not indices:
        raise ValueError('请先勾选商品')
    if model.invalid:
        raise ValueError('仍有非法数量，请先修正或恢复')
    if rounding not in ROUNDING:
        raise ValueError('未知箱规取整方式')
    amount = preissue.decimal(amount, '调整值')
    if amount < 0:
        raise ValueError('调整值不能为负数')
    if mode in ('add', 'subtract', 'packs','reintroduce') and amount != amount.to_integral_value():
        raise ValueError('最小出库单位个数须为非负整数')

    updates = {}
    rows, changed_keys, risky, skipped = [], [], set(), set()
    before_units = after_units = before_amount = after_amount = ZERO
    unknown_units = unknown_amount = increased = decreased = zeros = 0
    sequence, now = model.sequence, wr.now()
    store_deltas, changed_rows = {}, {}
    for position, i in enumerate(indices):
        if position % 128 == 0:
            checkpoint(cancel)
            if progress and position % 512 == 0:
                progress(RowProgress('正在核对批量补货调整', position, len(indices)))
        store, row = model.entries[i]
        basis = model.basis[i]
        sku, warehouse = row['E'], row.get('AU', '')
        before = model.qty(i)
        next_qty, raw, change, problem = before, None, ZERO, ''
        before_number = insights.numeric(before)
        old = model.edits[store].get(sku, {})
        try:
            if old.get('batch_skip'):
                raise ValueError('本批不补，请先解除排除')
            if model.blocks[i] and not (basis.signing_block and mode == 'zero'):
                raise ValueError(model.blocks[i])
            if basis.signing_block:
                raw, next_qty, problem = ZERO, 0, '商品阻断，签发量已为 0 · '+basis.signing_block
            else:
                raw, next_qty, problem = adjusted(row, before_number, mode, amount, rounding)
                if row.get('_product_limit'):
                    from product_stock_limits import cap_quantity
                    legal = cap_quantity(row,next_qty)
                    if legal < preissue.decimal(next_qty):
                        next_qty = preissue.quantity(legal,row['BD'])
                        problem = '按指定最高持有量及箱规调整'
                from business_pool import guard
                guard(row,next_qty,mode=mode)
                guard_new(model.results[store], row, 'manual', next_qty)
                if model.lists[store].get(old.get('list_revision'), {}).get('kind') == 'new':
                    guard_new(model.results[store], row, 'new', next_qty)
                change = (preissue.decimal(next_qty) - before_number) * preissue.decimal(row['V'])
        except (ValueError, DecimalException) as exc:
            if not allow_skips:
                raise ValueError(f'{sku}：{exc}') from exc
            prefix = '商品阻断，签发量保持 0' if basis.signing_block else '未调整'
            problem, next_qty = f'{prefix} · {exc}', before
            skipped.add(position)
        else:
            if next_qty != before:
                if store not in updates:
                    updates[store] = copy.deepcopy(model.edits[store])
                change_qty = preissue.decimal(next_qty) - before_number
                increased += change_qty > 0
                decreased += change_qty < 0
                zeros += next_qty == 0
                updates[store][sku] = {
                    **old, 'quantity': next_qty, 'kind': 'manual', 'reason': reason,
                    'warehouse': warehouse, 'sequence': sequence, 'edited_at': now,
                    'batch_adjustment': {'mode': mode, 'theoretical': str(raw)},
                }
                updates[store][sku].pop('stock_limit_override',None)
                sequence += 1
                changed_keys.append((store, sku))
                changed_rows.setdefault(store, []).append(position)
                store_deltas[store] = store_deltas.get(store, ZERO) + change
            decision = insights.decision(basis, row, next_qty, updates.get(store, {}).get(sku, old), '')
            messages = decision.risks
            if next_qty != before:
                original = model.money.rows[store, sku]
                messages += tuple(risk['text'] for risk in preissue.row_risks(model.money.base[store], original, next_qty, 'batch-preview'))
            problem = '；'.join(dict.fromkeys(filter(None, (problem, *messages))))
        held, daily = basis.holding, basis.daily
        next_number = insights.numeric(next_qty)
        qty_delta = next_number - before_number if next_number is not None and before_number is not None else None
        old_value, next_value = (insights.planned_amount(row, q) for q in (before_number, next_number))
        if qty_delta is None:
            unknown_units += 1
        else:
            before_units += before_number
            after_units += next_number
        if old_value is None or next_value is None:
            unknown_amount += 1
        else:
            before_amount += old_value
            after_amount += next_value
        if problem:
            risky.add(position)
        rows.append([
            f'{model.results[store]["store_name"]} / {store}', warehouse, sku, row.get('D', ''),
            before, next_qty, qty_delta, change if next_value is not None else None, row.get('J'), daily,
            row.get('K'), row.get('L'), row.get('BD'), row.get('V'), raw,
            insights.depth_display(held + before_number, daily, basis.no_sales) if held is not None and before_number is not None else None,
            insights.depth_display(held + next_number, daily, basis.no_sales) if held is not None and next_number is not None else None,
            problem, row.get('G'),
        ])
    checkpoint(cancel)
    for store, positions in changed_rows.items():
        budget = model.results[store]['budget']
        if not budget.get('enabled'):
            continue
        spent = model.money.totals[store]['total'] + store_deltas[store]
        over = spent - preissue.decimal(budget['limit'])
        if over > 0:
            warning = f'调整后整店超目标预算 {over:,.2f} 元，须核对'
            for i in positions:
                rows[i][17] = '；'.join(filter(None, (rows[i][17], warning)))
                risky.add(i)
    if progress:
        progress(RowProgress('批量调整预览完成', len(indices), len(indices)))
    return {
        'edits': updates, 'rows': rows, 'sequence': sequence,
        'amount_delta': str(after_amount - before_amount), 'changed': len(changed_keys), 'keys': changed_keys,
        'stores': len({model.entries[i][0] for i in indices}),
        'increase': increased, 'decrease': decreased, 'zero': zeros, 'risky': risky, 'skipped': skipped,
        'before_amount': before_amount, 'after_amount': after_amount, 'unknown_amount': unknown_amount,
        'before_units': before_units, 'after_units': after_units, 'unknown_units': unknown_units,
    }


class PreviewModel(QAbstractTableModel):
    headers = ['门店 / 编码', '归属仓', '商品编码', '商品名称', '原拟签发', '箱规后数量', '数量变化', '资金变化（元）',
               '月销', '有效日均', '可用库存', '在途', '箱规', '基本售价', '理论调整量', '调整前补后深度',
               '调整后补后深度', '风险或未调整原因', '库存单位']

    def __init__(self, rows, parent=None):
        super().__init__(parent)
        self.rows = rows
        self.visible = range(len(rows))

    def show_rows(self, visible):
        self.beginResetModel()
        self.visible = visible
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, i, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            return self.headers[i] if orientation == Qt.Orientation.Horizontal else i + 1

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[self.visible[index.row()]]
        column = index.column()
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return insights.number_text(row[column])
        if role == Qt.ItemDataRole.ForegroundRole and column in (5, 6, 7, 17):
            if column == 17 and row[17]:
                return QColor('#9B4A19')
            if row[6]:
                return QColor('#176C63' if row[6] > 0 else '#9B4A19')


class BulkDialog(AsyncDialog):
    def __init__(self, model, indices, scope, parent=None):
        super().__init__(parent)
        self.setWindowTitle('批量补货调整')
        self.source, self.indices = model, indices
        self.prepared = None
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        layout.addWidget(self.body, 1)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        self.scope_label = QLabel(f'{scope} · {len(indices):,} 款')
        body.addWidget(self.scope_label)
        self.types = QTabBar()
        self.types.setExpanding(False)
        for kind in MODES:
            self.types.addTab(kind)
        body.addWidget(self.types)
        form = QGridLayout()
        self.mode, self.rounding = QComboBox(), QComboBox()
        self.amount = QLineEdit('1')
        self.amount_label = QLabel('库存单位')
        self.amount.setMaximumWidth(130)
        for key, (title, _) in ROUNDING.items():
            self.rounding.addItem(title, key)
        self.reason = QLineEdit(model.reason)
        self.reason.setPlaceholderText('写入实际变化的商品，必填')
        self.reason.setMaxLength(200)
        form.addWidget(QLabel('方式'), 0, 0)
        form.addWidget(self.mode, 0, 1)
        form.addWidget(self.amount_label, 0, 2)
        form.addWidget(self.amount, 0, 3)
        form.addWidget(QLabel('箱规'), 0, 4)
        form.addWidget(self.rounding, 0, 5)
        form.addWidget(QLabel('调整原因'), 1, 0)
        form.addWidget(self.reason, 1, 1, 1, 4)
        form.addWidget(button('立即预览', self.preview), 1, 5)
        form.setColumnStretch(1, 1)
        body.addLayout(form)
        self.values = QLabel()
        self.values.setWordWrap(True)
        self.values.setStyleSheet('font-weight:600;color:#176C63;')
        body.addWidget(self.values)
        line = QHBoxLayout()
        self.note = QLabel()
        self.note.setWordWrap(True)
        line.addWidget(self.note, 1)
        self.preview_scope = QComboBox()
        self.preview_scope.addItems(['全部预览商品', '仅变化', '仅风险或待核'])
        line.addWidget(self.preview_scope)
        body.addLayout(line)
        self.table = QTableView()
        self.table.setAlternatingRowColors(True)
        self.preview_model = PreviewModel([], self.table)
        self.table.setModel(self.preview_model)
        header = self.table.horizontalHeader()
        for idx, col in enumerate((3, 4, 14, 5, 6, 7, 15, 16, 17, 0, 1, 2, 8, 9, 10, 11, 12, 13, 18)):
            header.moveSection(header.visualIndex(col), idx)
        body.addWidget(self.table, 1)
        self.setup_async(layout)
        controls = QHBoxLayout()
        controls.addStretch()
        controls.addWidget(button('取消', self.reject))
        self.fill = button('填入工作台', self.accept, True)
        self.fill.setEnabled(False)
        controls.addWidget(self.fill)
        layout.addLayout(controls)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(320)
        self.timer.timeout.connect(self.preview)
        self.types.currentChanged.connect(self.change_type)
        self.mode.currentIndexChanged.connect(self.change_mode)
        self.preview_scope.currentIndexChanged.connect(self.show_rows)
        for widget in (self.amount, self.reason):
            widget.textChanged.connect(self.invalidate)
        self.rounding.currentIndexChanged.connect(self.invalidate)
        self.change_type(0)
        from table_readability import fit_window, install
        install(self.table)
        fit_window(self, 1290, 680)

    def change_type(self, index):
        self.mode.blockSignals(True)
        self.mode.clear()
        for code, title in MODES[self.types.tabText(index)].items():
            self.mode.addItem(title, code)
        self.mode.blockSignals(False)
        self.change_mode()

    def change_mode(self, *_):
        mode = self.mode.currentData() or ''
        unit = '%' if mode.startswith('percent_') else '天' if mode.startswith(('days_', 'depth_')) else '库存单位'
        if mode in ('add', 'subtract', 'packs','reintroduce'):
            unit = '出库单位'
        self.amount_label.setText(unit)
        self.amount.setEnabled(mode != 'zero')
        self.rounding.setEnabled(mode!='reintroduce' and mode not in EXACT_MODES and not mode.endswith(('_min', '_max')))
        if mode.endswith(('_min', '_max')):
            self.rounding.setCurrentIndex(1 if mode.endswith('_min') else 2)
        self.rounding.setToolTip('下限向上取整，上限向下取整。数量按每款的实际供货仓箱规处理。')
        self.invalidate()

    def invalidate(self, *_):
        self.prepared = None
        self.fill.setEnabled(False)
        self.preview_model.rows = []
        self.preview_model.show_rows(range(0))
        self.values.clear()
        self.note.setText('请填写调整原因以预览' if not self.reason.text().strip() else '计算预览中…')
        self.timer.stop()
        if self.reason.text().strip():
            self.timer.start()

    def preview(self):
        self.timer.stop()
        if self.task:
            return
        mode = self.mode.currentData()
        args = (self.source, self.indices, mode, '0' if mode == 'zero' else self.amount.text(),
                self.reason.text(), self.rounding.currentData())
        self.prepared = None
        self.fill.setEnabled(False)
        if len(self.indices) >= 2000:
            self.run(worker_plan, args, self.ready)
            return
        try:
            self.ready(plan(*args, allow_skips=True))
        except ValueError as exc:
            self.note.setText(str(exc))

    def ready(self, plan_result):
        self.prepared = plan_result
        self.preview_model.rows = plan_result['rows']
        self.show_rows()
        p = plan_result
        self.values.setText(
            f"货值 {insights.amount_text(p['before_amount'])} → {insights.amount_text(p['after_amount'])}"
            f"    资金变化 ¥{Decimal(p['amount_delta']):+,.2f}"
            f"    数量 {insights.number_text(p['before_units'])} → {insights.number_text(p['after_units'])}"
            + (f"    {p['unknown_amount']:,} 款金额待核" if p['unknown_amount'] else '')
            + (f"    {p['unknown_units']:,} 款数量待核" if p['unknown_units'] else ''))
        self.note.setText(
            f"{p['stores']} 店 · 变化 {p['changed']:,} 款（增 {p['increase']:,} / 减 {p['decrease']:,} / 清零 {p['zero']:,}）"
            f" · 风险及待核 {len(p['risky']):,} 款 · 未调整 {len(p['skipped']):,} 款")
        self.fill.setEnabled(p['changed'] > 0)

    def show_rows(self, *_):
        if self.prepared is None:
            return
        rows = self.prepared['rows']
        mode = self.preview_scope.currentIndex()
        visible = range(len(rows))
        if mode == 1:
            visible = [i for i, row in enumerate(rows) if row[6]]
        elif mode == 2:
            visible = sorted(self.prepared['risky'])
        self.preview_model.show_rows(visible)

    def accept(self):
        if self.prepared is not None and self.prepared['changed']:
            super().accept()


def worker_plan(*args, progress, cancel):
    return plan(*args, allow_skips=True, cancel=cancel, progress=progress)
