"""One final list: exact pack editor, list fill, measured preview, scoped approval."""
import copy
from collections import Counter
from contextlib import ExitStack
from decimal import Decimal
from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,QPersistentModelIndex,QSortFilterProxyModel,QTimer,QSignalBlocker
from PySide6.QtGui import QValidator,QColor,QFont
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QTableView,QLineEdit,QComboBox,QCheckBox,
    QDialog,QInputDialog,QMessageBox,QAbstractSpinBox,QStyledItemDelegate,QTableWidget,QTableWidgetItem)
from ui_controls import button,label
from stocking_ui import AsyncDialog,StockingDialog
from runtime_support import checkpoint
from export_progress import RowProgress,prefixed
import daily_exclusions as exclusions
import preissue as rules
import result_semantics as sem
import work_repository as wr
from final_list_preparation import (
    ROLLUP_KEYS, change_rollup, positive_center_quantity, prepare_rows, result_token, review_groups,
)
from product_decision_paging import ProductPage
import review_filters as filters
import new_product_focus
from ui_review_filters import ReviewFilters
import final_list_filters as business_filters
import final_list_insights as insights
import product_holding as holding_policy
import product_stock_limits as stock_limits

HEADERS = (
    '勾选', '门店', '归属仓', '商品编码', '商品名称', '可用库存', '在途', '箱规 / 单位',
    '自动安排', '拟签发数量', '调整差额', '拟签发货值', '补后持有量', '调整原因', '缺货归因 / 风险与待核',
    '补后深度/天', '清单目标', '清单超目标量', '周销', '月销', '有效日均', '补前深度（天）',
    '目标深度（天）', '基本售价', '现货货值', '在途货值', '补后货值', '调整金额', '条码',
    '必采状态', '商品类目', '库存单位',
    *(heading for _, heading, _ in holding_policy.FINAL_COLUMNS),
    *(heading for _, heading, _ in stock_limits.AUDIT_FIELDS),
    *(heading for heading, _ in insights.INVENTORY_COLUMNS), '经营状态','基础商品池',
)
CHECK, STORE, WAREHOUSE, SKU, NAME, QUANTITY, REASON, RISK = 0, 1, 2, 3, 4, 9, 13, 14
ROW_FIELDS = {2: 'AU', 3: 'E', 4: 'D', 5: 'K', 6: 'L', 18: 'I', 19: 'J', 23: 'V', 28: 'F', 30: '_category', 31: 'G'}
STOCK_LIMIT_START = 32 + len(holding_policy.FINAL_COLUMNS)
INVENTORY_COLUMN = STOCK_LIMIT_START + len(stock_limits.AUDIT_FIELDS)
LIVE_COLUMNS = frozenset((9, 10, 11, 12, 13, 14, 15, 16, 17, 26, 27, INVENTORY_COLUMN-2,
                         INVENTORY_COLUMN-1, INVENTORY_COLUMN+1, INVENTORY_COLUMN+2))
LIVE_GROUPS = frozenset(('review_scope', 'planned', 'out_unplanned', 'inbound_covered', 'inbound_short',
                         'out_no_inbound', 'out_pending', 'stock_shortage', 'under', 'over', 'high_value', 'pack_over', 'must_gap', 'edited', 'risk', 'planned_clear', 'business_review', 'execution_blocked',
                         'product_holding_covered', 'product_holding_gap', 'product_limit_manual', 'budget_gap', 'unpriced'))


class PackInput(QAbstractSpinBox):
    """No implicit fixup: keyboard/paste and arrows share the exact pack contract."""
    def __init__(self,step,parent=None):
        super().__init__(parent);self.step=rules.decimal(step);self.setKeyboardTracking(False);self.setValue(0)
        self.setToolTip(f'每次{self.step:g}库存单位；只允许0、{self.step:g}、{2*self.step:g}……')
    def setValue(self,value):self.lineEdit().setText(str(value))
    def value(self):return rules.quantity(self.lineEdit().text(),self.step)
    def validate(self,text,pos):
        try:rules.quantity(text,self.step);state=QValidator.State.Acceptable
        except ValueError:state=QValidator.State.Intermediate
        return state,text,pos
    def fixup(self,text):return text
    def stepBy(self,steps):
        try:self.setValue(rules.scalar(max(Decimal(0),rules.decimal(self.value())+self.step*steps)))
        except ValueError:pass
    def stepEnabled(self):
        result=QAbstractSpinBox.StepEnabledFlag.StepUpEnabled
        try:
            if self.value()>0:result|=QAbstractSpinBox.StepEnabledFlag.StepDownEnabled
        except ValueError:pass
        return result


class PackDelegate(QStyledItemDelegate):
    def createEditor(self,parent,option,index):
        if isinstance(index.model(), ProductPage):
            index = index.model().mapToSource(index)
        source=index.model().mapToSource(index);model=source.model();editor=PackInput(model.entries[source.row()][1]['BD'],parent)
        editor.source_index=QPersistentModelIndex(source);return editor
    def setEditorData(self,editor,index):editor.setValue(index.data(Qt.ItemDataRole.EditRole))
    def setModelData(self,editor,proxy,index):
        # The editor owns a source identity, never a row number in a changing proxy.
        source=editor.source_index
        if source.isValid():source.model().setData(QModelIndex(source),editor.lineEdit().text(),Qt.ItemDataRole.EditRole)


class FinalModel(QAbstractTableModel):
    def __init__(self, results, drafts, changed, parent=None, *, focused=(), focus_known=False, data=None):
        super().__init__(parent)
        data = data if data is not None else prepare_rows(results, drafts, focused=focused, focus_known=focus_known)
        self.results, self.entries = data.results, data.entries
        self.edits, self.lists = data.edits, data.lists
        self.changed = changed
        self.checked, self.confirmed = set(), set()
        self.invalid, self.risks = {}, {}
        self.reviewed, self.reason = False, ''
        self.sequence = 1 + max((e.get('sequence', 0) for edits in self.edits.values() for e in edits.values()), default=0)
        self.searches, self.blocks = data.searches, data.blocks
        self.automatic_values, self.positions, self.money = data.automatic_values, data.positions, data.money
        self.basis, self.decisions, self.rollups = data.basis, data.decisions, data.rollups
        self.planned_by_store = data.planned_by_store
        self.base_groups, self.group_counts = data.groups, data.group_counts
        self.warehouses = data.warehouses
        self.categories = data.categories
        self.changed_keys, self.revised = set(), set()

    def key(self, i):
        store, row = self.entries[i]
        return store, row['E']

    def edit_for(self, i):
        store, sku = self.key(i)
        return self.edits[store].get(sku, {})

    def excluded(self, i):
        return not self.basis[i].work or bool(self.edit_for(i).get('batch_skip'))

    def qty(self, i):
        if self.excluded(i):
            return 0
        return 0 if self.basis[i].signing_block else self.edit_for(i).get('quantity', self.automatic(i))

    def automatic(self, i):
        return self.automatic_values[i]

    def make_decision(self, i):
        key = self.key(i)
        return insights.decision(self.basis[i], self.entries[i][1], self.qty(i), self.edit_for(i),
                                 self.blocks[i], self.invalid.get(key, ''))

    def decision_at(self, i):
        return self.decisions[i]

    def update_row(self, key, *, money=True):
        i = self.positions.get(key)
        if i is None:
            return
        if money:
            self.money.update(key)
        original = self.decisions[i]
        final = self.make_decision(i)
        totals = self.rollups[key[0]]
        change_rollup(totals, self.basis[i], original, self.blocks[i], -1)
        change_rollup(totals, self.basis[i], final, self.blocks[i], 1)
        was_planned = positive_center_quantity(self.basis[i], original)
        is_planned = positive_center_quantity(self.basis[i], final)
        if is_planned and not was_planned:
            self.planned_by_store[key[0]][key[1]] = self.entries[i][1].get('AU')
        elif was_planned and not is_planned:
            self.planned_by_store[key[0]].pop(key[1], None)
        self.decisions[i] = final
        previous = self.base_groups[i]
        groups = review_groups(final, self.entries[i][1], self.basis[i], self.blocks[i], invalid=key in self.invalid)
        if previous != groups:
            self.group_counts[key[0]].subtract(previous - groups)
            self.group_counts[key[0]].update(groups - previous)
            self.base_groups[i] = groups
        self.changed_keys.add(key)
        self.revised.add(key)

    def planned_counts(self, stores):
        codes, warehouse_codes = set(), set()
        for store in stores:
            planned = self.planned_by_store[store]
            codes.update(planned)
            warehouse_codes.update((warehouse, sku) for sku, warehouse in planned.items() if warehouse)
        return len(codes), len(warehouse_codes)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, n, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[n] if orientation == Qt.Orientation.Horizontal else n + 1

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if getattr(self, 'read_only', False) or self.excluded(index.row()):
            return flags
        if index.column() == CHECK:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        if index.column() in (QUANTITY, REASON) and not self.blocks[index.row()]:
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def risk_text(self, i):
        key = self.key(i)
        if self.excluded(i):
            return self.blocks[i] or self.edit_for(i).get('reason', '本批不补')
        formal = self.risks.get(key)
        note = ('已确认：' if key in self.confirmed else '待确认：') + formal if formal else ''
        edit = self.edit_for(i)
        reason = '请填写调整原因' if edit and not edit.get('reason') else ''
        block = self.basis[i].signing_block
        issue = ('本次签发量 0 · '+block) if block else self.blocks[i]
        supply = self.decisions[i].supply
        return '；'.join(dict.fromkeys(filter(None, (
            self.invalid.get(key) or issue, *(v for v in self.decisions[i].risks if v != block), note, reason,
            supply.text if supply.group == 'inbound_covered' else ''))))

    def column_value(self, i, column):
        store, row = self.entries[i]
        if column>=len(HEADERS)-2:
            return row.get('_business_pool',{}).get(('state','group')[column-(len(HEADERS)-2)],'未留存')
        if column in ROW_FIELDS:
            return row.get(ROW_FIELDS[column])
        if column == INVENTORY_COLUMN:
            return self.basis[i].inventory_target
        if column == INVENTORY_COLUMN + 1:
            return self.decisions[i].stock_shortage
        if column == INVENTORY_COLUMN + 2:
            return self.decisions[i].supply.position
        if column >= STOCK_LIMIT_START:
            key = stock_limits.AUDIT_FIELDS[column-STOCK_LIMIT_START][0]
            if key == 'lower' and not row.get('_product_limit'):
                return row.get('_product_holding',{}).get('minimum')
            return stock_limits.value(row,key,self.qty(i))
        if column >= 32:
            key = holding_policy.FINAL_COLUMNS[column-32][0]
            info = row.get('_product_holding', {})
            if key in ('gap','unmet'):
                gap, reason = holding_policy.gap_info(row, self.qty(i))
                edit = self.edit_for(i)
                if key == 'gap':
                    return gap
                if gap and edit and sem.numeric(self.automatic(i)) and self.qty(i) < self.automatic(i):
                    return '人工减量 · '+(edit.get('reason') or '待填写调整原因')
                return reason
            return info.get(key)
        if column == STORE:
            return self.results[store]['store_name']
        if column == 7:
            return f'{sem.fmt(row.get("BD"))} / {row.get("G","")}'
        if column == 8:
            return self.automatic(i)
        if column == QUANTITY:
            return self.qty(i)
        if column == REASON:
            return self.edit_for(i).get('reason', '')
        if column == RISK:
            return self.risk_text(i)
        if column == 29:
            return {True: '必采', False: '非必采'}.get(row.get('_must_sell'), '待核')
        basis, choice = self.basis[i], self.decisions[i]
        if column == 10:
            return choice.quantity - basis.automatic if choice.quantity is not None and basis.automatic is not None else None
        if column == 11:
            return choice.amount
        if column == 12:
            return choice.held
        if column == 15:
            return insights.depth_display(choice.held, basis.daily, basis.no_sales)
        if column in (16, 17):
            edit = self.edit_for(i)
            target = insights.numeric(edit.get('target')) if edit.get('strategy') == 'target' else None
            if column == 16:
                return target
            return max(0, choice.held - target) if choice.held is not None and target is not None else None
        if column == 20:
            return basis.daily
        if column == 21:
            return insights.depth_display(basis.holding, basis.daily, basis.no_sales)
        if column == 22:
            return basis.target
        if column == 24:
            return max(0, basis.available) * basis.price if basis.available is not None and basis.price is not None else None
        if column == 25:
            return max(0, basis.inbound) * basis.price if basis.inbound is not None and basis.price is not None else None
        if column == 26:
            return choice.held * basis.price if choice.held is not None and basis.price is not None else None
        if column == 27 and choice.amount is not None:
            automatic_amount = insights.planned_amount(row, basis.automatic)
            return choice.amount - automatic_amount if automatic_amount is not None else None
        return None

    def sort_value(self, i, column):
        value = self.column_value(i, column)
        if column in (15, 21) and value == insights.NO_SALES:
            return None
        return float(value) if isinstance(value, Decimal) else value

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        i, column = index.row(), index.column()
        if column == CHECK:
            if role == Qt.ItemDataRole.CheckStateRole and not self.excluded(i):
                return Qt.CheckState.Checked if self.key(i) in self.checked else Qt.CheckState.Unchecked
            return None
        numeric_columns = (5,6,8,9,10,11,12,15,16,17,18,19,20,21,22,23,24,25,26,27)
        if role == Qt.ItemDataRole.TextAlignmentRole and (column in numeric_columns or 32 <= column < INVENTORY_COLUMN - 1
                                                         or column >= INVENTORY_COLUMN):
            return int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        if role == Qt.ItemDataRole.ForegroundRole:
            choice = self.decisions[i]
            if column == RISK and (choice.risks or self.key(i) in self.risks or self.blocks[i]):
                return QColor('#9B4A19')
            if column == 5 and 'out' in choice.flags:
                return QColor('#9B4A19')
            if column == 15 and choice.flags.intersection(('under', 'over')):
                return QColor('#9B4A19')
            if column in (QUANTITY, 10, 27) and self.edit_for(i):
                delta = self.column_value(i, 10)
                if self.key(i) in self.invalid or choice.quantity == 0 or delta is not None and delta < 0:
                    return QColor('#A04432')
                if delta is not None and delta > 0:
                    return QColor('#176C63')
        if role == Qt.ItemDataRole.FontRole and column == QUANTITY:
            font = QFont()
            font.setWeight(QFont.Weight.DemiBold)
            return font
        if role == Qt.ItemDataRole.BackgroundRole and column == QUANTITY and self.edit_for(i):
            return QColor('#E8F4EF')
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.EditRole, Qt.ItemDataRole.UserRole):
            return None
        if role == Qt.ItemDataRole.UserRole:
            return self.sort_value(i, column)
        value = self.column_value(i, column)
        if role == Qt.ItemDataRole.EditRole:
            return value
        if column in (10, 27) and value:
            return ('+' if value > 0 else '') + insights.number_text(value)
        if value is None and column in (20, 21, 22, 15):
            return '待核'
        if value is None and column >= INVENTORY_COLUMN and self.basis[i].center:
            return '待核'
        if column == INVENTORY_COLUMN + 1 and value is not None:
            return insights.gap_text(value)
        return '—' if value is None or value == '' else insights.number_text(value)

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if getattr(self, 'read_only', False):
            return False
        if not index.isValid():
            return False
        i, column = index.row(), index.column()
        if self.excluded(i):
            return False
        store, row = self.entries[i]
        key = store, row['E']
        if column == CHECK and role == Qt.ItemDataRole.CheckStateRole:
            if value in (Qt.CheckState.Checked, Qt.CheckState.Checked.value):
                self.checked.add(key)
            else:
                self.checked.discard(key)
            self.changed_keys.add(key)
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
            self.changed(False)
            return True
        if role != Qt.ItemDataRole.EditRole or self.blocks[i] or column not in (QUANTITY, REASON):
            return False
        try:
            quantity = rules.quantity(value, row['BD']) if column == QUANTITY else self.qty(i)
            from restock_policy import guard_new
            from business_pool import guard
            guard(row,quantity)
            guard_new(self.results[store], row, 'manual', quantity)
            old = self.edit_for(i)
            from product_stock_limits import manual_excess
            excess = manual_excess(row,quantity)
            if excess and excess['problem']:
                raise ValueError(excess['problem'])
            if self.lists[store].get(old.get('list_revision'), {}).get('kind') == 'new':
                guard_new(self.results[store], row, 'new', quantity)
        except ValueError as exc:
            self.invalid[key] = str(exc)
            self.update_row(key, money=False)
            self.notify(QUANTITY, RISK, [i])
            self.changed(True)
            return False
        reason = str(value).strip() if column == REASON else old.get('reason') or self.reason
        adjustment = {**old, 'quantity': quantity, 'kind': 'manual', 'reason': reason, 'warehouse': row['AU'],
                      'sequence': self.sequence, 'edited_at': wr.now()}
        if column == QUANTITY:
            adjustment.pop('batch_adjustment',None)
            adjustment.pop('stock_limit_override',None)
            if excess:
                adjustment['stock_limit_override'] = True
                if old.get('list_revision'):
                    for field in ('list_revision','target','strategy','source'):
                        adjustment.pop(field,None)
                    adjustment['reason'] = self.reason
        self.edits[store][row['E']] = adjustment
        self.sequence += 1
        self.invalid.pop(key, None)
        self.update_row(key)
        self.notify(QUANTITY, None, [i])
        self.changed(True)
        return True

    def replace_edits(self, updates, lists=None, cleared=(), *, release=False):
        keys = set(cleared)
        for key in keys:
            self.invalid.pop(key, None)
        for store, edits in updates.items():
            before = self.edits[store]
            if not release:
                edits = {**edits, **{k:v for k,v in before.items() if v.get('batch_skip') and (store,k) in self.positions}}
            keys.update((store, sku) for sku in before.keys() | edits.keys() if before.get(sku) != edits.get(sku))
            self.edits[store] = copy.deepcopy(edits)
        for store, listings in (lists or {}).items():
            if listings != self.lists[store]:
                self.lists[store] = copy.deepcopy(listings)
                keys.update((store, sku) for sku in self.edits[store])
        for key in keys:
            if key in self.positions and self.excluded(self.positions[key]):
                self.checked.discard(key)
            self.update_row(key)
        self.notify(QUANTITY, None, (self.positions[key] for key in keys if key in self.positions))
        self.changed(True)

    def notify(self, first=0, last=None, rows=None):
        if not self.entries:
            return
        if rows is None:
            start, end = 0, len(self.entries) - 1
        else:
            rows = tuple(rows)
            if not rows:
                return
            start, end = min(rows), max(rows)
        self.dataChanged.emit(self.index(start, first), self.index(end, self.columnCount() - 1 if last is None else last))


class FinalFilter(QSortFilterProxyModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.needle = ()
        self.store = self.warehouse = ''
        self.mode, self.quick = '全部', 'all'
        self.joined_rows = None
        self.facets, self.business = {}, {}
        self.focused, self.focus_known = set(), False
        # Re-evaluate edits after the delegate releases its source identity.
        self.setDynamicSortFilter(False)

    def sort(self,column,order=Qt.SortOrder.AscendingOrder):
        # Reuse each value only during this synchronous sort. Never keep an
        # editable quantity cached between filters, draft changes or saves.
        model=self.sourceModel()
        self._keys=None
        if model and self.rowCount()>1000 and column>0:
            values=[model.sort_value(i,column) for i in range(model.rowCount())]
            if (all(type(x) in (float,int) for x in values)
                    or all(isinstance(x,str) for x in values)):
                self._keys=values
        try:
            super().sort(column,order)
        finally:
            self._keys=None

    def lessThan(self,left,right):
        values=getattr(self,'_keys',None)
        if values is None:
            return super().lessThan(left,right)
        return values[left.row()]<values[right.row()]

    def quick_groups(self, i):
        model = self.sourceModel()
        key = model.key(i)
        view = model.decision_at(i)
        base = model.base_groups[i]
        if model.excluded(i):
            return base
        if key in model.risks or key in model.confirmed:
            base = review_groups(view, model.entries[i][1], model.basis[i], model.blocks[i],
                                 invalid=key in model.invalid, formal=key in model.risks, confirmed=key in model.confirmed)
        if (self.mode not in ('不可安排', '全部记录（含排除）') and key not in model.checked
                and self.business.get('high_value_threshold') is None):
            return base
        flags = set(base)
        if self.mode in ('不可安排', '全部记录（含排除）'):
            flags.add('all')
        if key in model.checked:
            flags.add('checked')
        threshold = self.business.get('high_value_threshold')
        if threshold is not None and view.amount is not None and view.amount > 0 and view.amount >= threshold:
            flags.add('high_value')
        return flags

    def filterAcceptsRow(self, i, parent, ignore_facets=False, ignore_quick=False, outer_only=False):
        if self.joined_rows is not None and not (ignore_facets or ignore_quick):
            return i in self.joined_rows
        model = self.sourceModel()
        store, row = model.entries[i]
        if ((self.store and store != self.store) or (self.warehouse and row.get('AU') != self.warehouse)
                or any(word not in model.searches[i] for word in self.needle)):
            return False
        key = store, row['E']
        choice = model.decision_at(i)
        excluded = model.excluded(i)
        if not ignore_quick and self.quick!='review_scope' and (self.quick in exclusions.VIEWS) != excluded:
            return False
        if not ignore_quick and excluded and self.quick not in self.quick_groups(i):
            return False
        mode = '全部' if excluded else self.mode
        if mode != '全部':
            if mode == '可调整' and model.blocks[i]:
                return False
            if mode == '已修改' and row['E'] not in model.edits[store]:
                return False
            if mode == '拟签发大于0' and 'planned' not in choice.flags:
                return False
            if mode == '拟签发为0' and choice.quantity != 0:
                return False
            if mode == '资料待核' and not (model.blocks[i] and model.basis[i].work and row.get('_source') != '地采商品'):
                return False
            if mode == '不可安排' and model.basis[i].work and row.get('_source') != '地采商品':
                return False
            if mode == '未核对修改' and (model.reviewed or row['E'] not in model.edits[store]):
                return False
            if mode == '风险已确认' and key not in model.confirmed:
                return False
            if mode == '风险待确认' and (key not in model.risks or key in model.confirmed):
                return False
            if mode == '已勾选' and key not in model.checked:
                return False
        if self.business and not business_filters.accepts(row, choice.quantity, self.business, view=choice,
                                                          basis=model.basis[i], risk=bool(choice.risks or key in model.risks),
                                                          groups=self.quick_groups(i) if self.business.get('groups') else ()):
            return False
        if not ignore_facets and self.facets and not filters.accepts(model.money.views[key], self.facets,
                                                                    self.focused, self.focus_known):
            return False
        if ignore_quick or outer_only:
            return True
        if self.quick == 'all':
            return model.basis[i].work or mode in ('不可安排', '全部记录（含排除）')
        return self.quick in self.quick_groups(i)



def preview_batch(results,edits,lists,day,progress=lambda _:None,cancel=None):
    out={};count=len(results)
    for i,(s,r) in enumerate(results.items(),1):
        checkpoint(cancel);progress(RowProgress(f'核对门店 {i}/{count}：{r["store_name"]}',i-1,count))
        out[s]=rules.preview(r,edits[s],day,lists=lists[s],cancel=cancel,progress=prefixed(progress,f'{i}/{count}店'))
    progress(RowProgress('全部门店核对完成',count,count));return out


def finalize_batch(prepared,confirmations,results,progress=lambda _:None,cancel=None):
    out={}
    for i,(s,p) in enumerate(prepared.items(),1):
        checkpoint(cancel);progress(RowProgress(f'应用前核对 {i}/{len(prepared)}',i-1,len(prepared)))
        out[s]=rules.finalize(p,confirmations,current=results[s]);rules.validate_result(out[s],p['result'].get('preissue',{}).get('day',''),cancel=cancel)
    checkpoint(cancel);return out


def fill_batch(results,edits,lists,listing,replace,sequence,progress=lambda _:None,cancel=None):
    out={};pending=[];skipped=[];new_lists=copy.deepcopy(lists);defaults=listing['defaults']
    for i,(s,r) in enumerate(results.items(),1):
        checkpoint(cancel);progress(RowProgress(f'清单补足 {i}/{len(results)}：{r["store_name"]}',i-1,len(results)))
        plan=rules.list_edits(r,listing,defaults['strategy'],defaults.get('target'),defaults['scopes'],replace_manual=replace,sequence=sequence,edits=edits[s])
        out[s]=plan['edits'];new_lists[s].update(plan['lists'])
        pending.extend({'store':s,**x} for x in plan['pending']);skipped.extend({'store':s,**x} for x in plan['skipped'])
    return {'edits':out,'lists':new_lists,'pending':pending,'skipped':skipped}


class FinalListDialog(AsyncDialog):
    def __init__(self, host, codes, listing=None, *, data=None, group='all', scope_label='所选门店',
                 expected=None, job=None, editable=True, expected_drafts=None):
        super().__init__(host)
        self.host = host
        self.codes = list(codes)
        self.results = data.results if data is not None else {s: host.results[s] for s in self.codes}
        self.editable = editable
        self.scope_label = scope_label
        self.start_group = group
        self.job_day = host.job_day
        self.expected = expected if expected is not None else {s: result_token(host.results, s) for s in self.codes}
        self.expected_drafts = (expected_drafts if expected_drafts is not None else
                                {s: host.preissue_drafts.get(s) for s in self.codes})
        self.prepared = self.outcome = None
        self.dirty = False
        self.signing_continuation = False
        self.pending_review = any(rules.draft_needs_review(self.results[s], self.expected_drafts.get(s)) for s in self.codes)
        from normal_delivery import job_head
        self.job_head = job if expected is not None else job_head(host.work_repository, host.job_day)
        self.setObjectName('finalListDialog')
        self.setWindowTitle('商品决策工作台 · 日常补货审核')
        focused = new_product_focus.members(getattr(host, 'new_focus', None))
        known = getattr(host, 'new_focus', None) is not None
        self.model = FinalModel(self.results, getattr(host, 'preissue_drafts', {}), self.changed, self,
                                focused=focused, focus_known=known, data=data)
        self.model.read_only = not editable
        self.proxy = FinalFilter(self)
        self.proxy.focused, self.proxy.focus_known = focused, known
        self.proxy.quick = group
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.display = self.proxy
        if self.model.rowCount() > 6000:
            self.display = ProductPage(self.proxy, self)

        self.facets = ReviewFilters(self)
        self.facets.hide()
        self.scope = QComboBox(self)
        self.scope.addItems(['全部', '可调整', '已修改', '拟签发大于0', '拟签发为0', '资料待核', '不可安排',
                             '未核对修改', '风险待确认', '风险已确认', '已勾选', '全部记录（含排除）'])
        self.scope.hide()
        self.business_spec = {}
        self.visible_keys = self.quick_hits = None
        self.quick_counts = Counter()
        self.proxy_dirty = False
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self.refresh_after_edit)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(220)
        self.timer.timeout.connect(self.filter)
        self.detail_token = None
        from final_list_layout import apply_columns, assemble, field_menu
        assemble(self, PackDelegate)
        from joined_daily import bind
        bind(self,HEADERS)
        self.column_view.currentIndexChanged.connect(lambda *_: apply_columns(self))
        self.field_menu.aboutToShow.connect(lambda: field_menu(self))
        apply_columns(self)
        self.search.textChanged.connect(lambda: self.timer.start())
        for widget in (self.stores, self.warehouses, self.scope):
            widget.currentIndexChanged.connect(self.filter)
        self.quick_list.selected.connect(self.quick_changed)
        self.facets.changed.connect(self.filter)
        self.selection_scope.currentIndexChanged.connect(lambda *_: self.update_metrics())
        self.confirm_all.toggled.connect(self.check_risks)
        self.review.itemChanged.connect(self.risk_checked)
        self.table.selectionModel().currentChanged.connect(self.refresh_detail)
        self.filter()
        if self.display.rowCount():
            self.table.setCurrentIndex(self.display.index(0, NAME))
        if listing:
            QTimer.singleShot(0, lambda: self.use_list(listing))

    def status(self, text):
        self.message.setText(text)
        self.message.setToolTip(text)

    def run(self, fn, args, callback):
        super().run(fn, args, callback)
        if self.task:
            self.commit_controls.setEnabled(False)
            self.task.finished.connect(self.refresh_commit_controls)

    def refresh_commit_controls(self):
        self.commit_controls.setEnabled(not self.task)
        self.update_state()

    def open_review_group(self, group):
        self.quick_list.select(group)
        if group in ('business_review', 'execution_blocked', 'inbound_risk', 'unpriced', 'admission', 'strategy_risk'):
            self.column_view.setCurrentText('风险核对')
        if self.display.rowCount():
            self.table.setCurrentIndex(self.display.index(0, NAME))

    def quick_changed(self, key):
        self.proxy.quick = key
        self.proxy_dirty = True
        self.apply_proxy()
        self.update_filter_summary()
        self.update_metrics()
        if key in ('stock_shortage', 'out_unplanned', 'inbound_covered', 'inbound_short', 'out_no_inbound', 'out_pending'):
            self.column_view.setCurrentText('库存数量')
        elif key == insights.CONSUMABLES:
            self.status(insights.CONSUMABLE_REASON)
        elif key == 'high_value' and not self.proxy.business.get('high_value_threshold'):
            self.status('在「高级筛选」填写高货值门槛后可查看命中商品。')
        elif self.message.text() == insights.CONSUMABLE_REASON:
            self.status('')

    def filter(self, *_):
        self._edit_filter_pending = False
        self.timer.stop()
        self.proxy.needle = tuple(self.search.text().lower().split())
        self.proxy.store, self.proxy.warehouse = self.stores.currentData(), self.warehouses.currentData()
        self.proxy.mode = self.scope.currentText()
        self.proxy.facets = {key: combo.currentText() for key, combo in self.facets.fields.items() if combo.currentIndex()}
        self.quick_hits = None
        self.proxy_dirty = True
        self.apply_proxy()
        self.update_money()
        self.update_filter_summary()
        self.update_metrics()
        self.refresh_timer.start(0)

    def apply_proxy(self):
        if self.proxy_dirty and self.table.state() != QTableView.State.EditingState:
            current = self.current_product_index()
            from joined_daily import evaluate
            evaluate(self)
            self.proxy.invalidate()
            index = self.proxy.mapFromSource(current)
            moved = current.isValid() and not index.isValid() and bool(self.joined.plan)
            if self.display is not self.proxy:
                # Preserve the page for an edited SKU leaving the view. A new
                # query with no matching current row starts on its first page.
                fallback = self.display.page if moved and getattr(self, '_edit_filter_pending', False) else 0
                self.display.show_page(index.row()//self.display.size if index.isValid() else fallback)
                if not moved:
                    shown = self.display.mapFromSource(index) if index.isValid() else self.display.index(0, NAME)
                    self.table.setCurrentIndex(shown)
            self._edit_filter_pending = False
            if moved:
                self.table.setCurrentIndex(QModelIndex())
                self.joined.note('原定位商品已移出筛选范围 · '+str(self.model.key(current.row())[1]))
            self.visible_keys = None
            self.proxy_dirty = False
            self.refresh_detail()

    def current_product_index(self):
        index = self.table.currentIndex()
        if self.display is not self.proxy:
            index = self.display.mapToSource(index)
        return self.proxy.mapToSource(index)

    def change_page(self, delta):
        self.display.show_page(self.display.page + delta)
        self.table.setCurrentIndex(self.display.index(0, NAME))
        self.table.scrollToTop()

    def reset_filters(self):
        from PySide6.QtCore import QSignalBlocker
        with ExitStack() as locks:
            for widget in (self.stores, self.warehouses, self.scope, self.search, self.facets, self.quick_list):
                locks.enter_context(QSignalBlocker(widget))
            self.search.clear()
            self.stores.setCurrentIndex(0)
            self.warehouses.setCurrentIndex(0)
            self.scope.setCurrentIndex(0)
            self.facets.reset()
            self.quick_list.select(self.start_group)
            self.proxy.quick = self.start_group
        if self.joined.plan: self.joined.clear()
        self.set_business_filters({})

    def edit_business_filters(self):
        from final_list_filter_ui import FilterDialog
        dialog = FilterDialog((), self.business_spec, self, fields=self.facets.fields, scope=self.scope,
                              category_values=self.model.categories)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            from PySide6.QtCore import QSignalBlocker
            with QSignalBlocker(self.scope), QSignalBlocker(self.facets):
                for key, combo in dialog.legacy.items():
                    original = self.scope if key == 'scope' else self.facets.fields['must' if key == 'must_legacy' else key]
                    original.setCurrentIndex(combo.currentIndex())
            self.set_business_filters(dialog.spec)
        dialog.deleteLater()

    def set_business_filters(self, spec):
        self.business_spec = copy.deepcopy(business_filters.validate(spec))
        self.proxy.business = business_filters.compile_spec(self.business_spec) if spec else {}
        self.filter()

    def update_filter_summary(self):
        parts = []
        if self.proxy.store:
            parts.append(self.results[self.proxy.store]['store_name'])
        if self.proxy.warehouse:
            parts.append(self.proxy.warehouse)
        if self.proxy.mode != '全部':
            parts.append(self.proxy.mode)
        parts.append(insights.GROUPS.get(self.proxy.quick, ''))
        parts.extend(self.proxy.facets.values())
        conditions = business_filters.description(self.business_spec)
        if conditions:
            parts.append(conditions)
        text = ' 且 '.join(filter(None, parts))
        self.business_summary.setText(text)
        self.business_summary.setToolTip(text)
        total=(len(business_filters.conditions(self.business_spec))+self.joined.rule_count()
               +sum(c.currentIndex()>0 for c in self.facets.fields.values())
               +int(bool(self.search.text().strip()))+int(self.proxy.mode!='全部'))
        self.condition_button.setText(f'筛选条件（{total}）')
        self.condition_button.setToolTip(text+(' · '+self.joined.plan.describe() if self.joined.plan else ''))

    def filter_menu(self):
        menu = self.condition_menu
        menu.clear()
        self.joined.add_to_menu(menu)
        for kind, key, caption in business_filters.conditions(self.business_spec):
            menu.addAction('移除 ' + caption, lambda checked=False, k=kind, v=key: self.remove_condition(k, v))
        for combo in self.facets.fields.values():
            if combo.currentIndex():
                menu.addAction('移除 ' + combo.currentText(), lambda checked=False, field=combo: field.setCurrentIndex(0))
        if self.search.text():
            menu.addAction('移除商品搜索', self.search.clear)
        if self.proxy.mode != '全部':
            menu.addAction('移除查看范围条件', lambda: self.scope.setCurrentIndex(0))
        menu.addAction('清除全部筛选', self.reset_filters)
        menu.addSeparator()
        menu.addAction('保存为常用组合', self.save_filter)
        for name, value in self.layout_preferences.get('filters', {}).items():
            menu.addAction('采用 ' + name, lambda checked=False, saved=value: self.load_filter(saved))

    def remove_condition(self, kind, key):
        spec = copy.deepcopy(self.business_spec)
        if kind == 'numbers':
            spec[kind].pop(key, None)
        elif kind == 'groups':
            spec[kind].remove(key)
        else:
            spec.pop(kind, None)
        self.set_business_filters(spec)

    def save_filter(self):
        if self.joined.plan:
            self.joined.save_view()
            return
        name, accepted = QInputDialog.getText(self, '保存常用组合', '组合名称')
        if not accepted or not name.strip():
            return
        self.layout_preferences.setdefault('filters', {})[name.strip()] = {
            'business': copy.deepcopy(self.business_spec), 'quick': self.proxy.quick,
            'query': self.search.text(), 'mode': self.scope.currentText(),
            'facets': {k: c.currentText() for k,c in self.facets.fields.items() if c.currentIndex()},
        }
        from final_list_layout import save_layout
        save_layout(self)

    def load_filter(self, saved):
        try:
            if self.joined.session.draft is not None:
                raise ValueError('请先处理当前筛选草稿')
            if not isinstance(saved,dict) or set(saved)-{'business','quick','query','mode','facets'}:
                raise ValueError('视图字段不再可用')
            spec=saved.get('business',{})
            if not isinstance(spec,dict) or set(spec)-{'categories','profiles','tags','numbers','groups','high_value_threshold',*business_filters.STATES}:
                raise ValueError('高级条件已失效')
            business_filters.validate(spec)
            if saved.get('quick',self.start_group) not in self.quick_items or self.scope.findText(saved.get('mode','全部'))<0:
                raise ValueError('原有分组或范围已失效')
            for key,value in saved.get('facets',{}).items():
                if key not in self.facets.fields or self.facets.fields[key].findText(value)<0:
                    raise ValueError('原选项已失效 '+str(value))
        except (KeyError,TypeError,ValueError,AttributeError) as exc:
            self.joined.note('视图未应用，原条件保留 · '+str(exc))
            return
        if self.joined.plan: self.joined.clear()
        with ExitStack() as locks:
            for widget in (self.quick_list, self.search, self.scope, self.facets):
                locks.enter_context(QSignalBlocker(widget))
            self.proxy.quick = saved.get('quick') if saved.get('quick') in self.quick_items else self.start_group
            self.quick_list.select(self.proxy.quick)
            self.search.setText(saved.get('query', ''))
            self.scope.setCurrentIndex(max(0, self.scope.findText(saved.get('mode', '全部'))))
            for key, combo in self.facets.fields.items():
                combo.setCurrentIndex(max(0, combo.findText(saved.get('facets', {}).get(key, ''))))
        self.set_business_filters(saved.get('business', {}))

    def show_special_group(self, key):
        # Keep the selected store and warehouse when opening an exact problem.
        with ExitStack() as locks:
            for widget in (self.quick_list, self.search, self.scope, self.facets):
                locks.enter_context(QSignalBlocker(widget))
            self.quick_list.select(key)
            self.proxy.quick = key
            self.search.clear()
            self.scope.setCurrentIndex(0)
            self.facets.reset()
        if self.joined.plan: self.joined.clear()
        self.set_business_filters({})
        self.open_review_group(key)

    def current_store(self):
        store = self.stores.currentData()
        if store or len(self.codes) == 1:
            return store or self.codes[0]
        index = self.current_product_index()
        if index.isValid():
            return self.model.key(index.row())[0]
        self.status('请先选择一家门店或一条商品。')
        return None

    def special(self, action):
        if self.task or not self.editable or not (store := self.current_store()):
            return
        if self.dirty:
            self.status('当前有未提交改量。请应用最终数量或保存草稿后再执行专项操作。')
            return
        try:
            self.current_guard()
        except ValueError as exc:
            self.status(str(exc))
            return
        self.outcome = {'action': 'special', 'kind': action, 'store': store}
        self.accept()

    def export_internal(self, filtered):
        if self.task or not (store := self.current_store()):
            return
        if self.timer.isActive():
            self.filter()
        result = self.results[store]
        if filtered:
            keys = self.shown()
            rows = [row for row in result['rows'] if (store, row['E']) in keys
                    and not insights.is_consumable(row) and sem.work_eligible(row)]
        else:
            rows = [row for row in sem.working_rows(result['rows']) if not insights.is_consumable(row)]
        if not rows:
            self.status('当前门店没有可导出商品。')
            return
        from datetime import datetime
        from functools import partial
        import export_locations
        from xlsx_exports import export_xlsx
        filename = f'补货结果_{store}_{datetime.now():%Y%m%d_%H%M%S}.xlsx'
        path, _ = export_locations.save_file(self, f'导出本店内部明细 · {len(rows):,} 行', filename, 'Excel 工作簿 (*.xlsx)')
        if not path:
            return
        path = path if path.lower().endswith('.xlsx') else path + '.xlsx'
        scope = '本次全部结果' if not filtered else ('当前筛选 ' + self.business_summary.text()
                                                    + ' · 搜索 ' + self.search.text() + f' · {len(rows):,} 行')
        # Decisions are immutable. Do not let the background export read live widgets or re-plan.
        review = {row['E']: self.model.decisions[self.model.positions[(store, row['E'])]] for row in rows}
        write = partial(export_xlsx, review=review, model_version=getattr(self.host, 'saved_job_model_version', None))
        self.run(write, (result, path, rows, scope), lambda saved: self.status(f'内部明细已导出 · {saved}'))

    def changed(self, edited=True):
        if edited:
            had_review = self.prepared is not None or self.model.reviewed
            old_risks = set(self.model.risks)
            self.dirty, self.prepared = True, None
            self.apply_btn.setEnabled(False)
            self.review.setRowCount(0)
            self.review_toggle.setChecked(False)
            self.review_toggle.hide()
            self.review_panel.hide()
            from PySide6.QtCore import QSignalBlocker
            with QSignalBlocker(self.confirm_all):
                self.confirm_all.setChecked(False)
            self.model.risks.clear()
            self.model.confirmed.clear()
            self.model.reviewed = False
            self.model.changed_keys.update(key for key in old_risks if key in self.model.positions)
            if old_risks:
                self.model.notify(RISK, RISK, (self.model.positions[key] for key in old_risks if key in self.model.positions))
            self._edit_filter_pending = bool(self.joined.plan)
            numeric_conditions = self.proxy.business.get('numbers', {})
            self.proxy_dirty |= (
                bool(self.joined.plan) or self.proxy.quick in LIVE_GROUPS or self.proxy.mode not in ('全部', '可调整', '资料待核', '不可安排', '已勾选')
                or self.proxy.sortColumn() in LIVE_COLUMNS or bool(self.proxy.facets)
                or bool(self.proxy.business.get('risk'))
                or any(key in numeric_conditions for key in ('amount', 'held', 'after_depth', 'stock_shortage'))
            )
            if had_review:
                self.status('数量或原因已变动，请重新核对。')
            self.update_money()
        elif self.proxy.quick == 'checked' or self.proxy.mode == '已勾选' or 'quick.checked' in self.joined.plan.used:
            self.proxy_dirty = True
        self.update_metrics()
        if self.model.revised:
            self.refresh_detail()
        self.refresh_timer.start(0)

    def refresh_after_edit(self):
        if self.table.state() == QTableView.State.EditingState:
            self.refresh_timer.start(45)
            return
        self.apply_proxy()
        self.update_metrics()
        simple = (self.proxy.mode == '全部' and not (self.proxy.needle or self.proxy.warehouse
                  or self.proxy.facets or self.proxy.business or self.model.risks or self.model.checked))
        if simple:
            self.quick_hits = None
            self.quick_counts.clear()
            stores = (self.proxy.store,) if self.proxy.store else self.codes
            for store in stores:
                self.quick_counts.update(self.model.group_counts[store])
            keys = ()
        elif self.quick_hits is None:
            self.quick_hits = {}
            self.quick_counts.clear()
            keys = self.model.positions
        else:
            keys = self.model.changed_keys
        for key in keys:
            i = self.model.positions[key]
            prior = self.quick_hits.pop(key, ())
            self.quick_counts.subtract(prior)
            if self.proxy.filterAcceptsRow(i, QModelIndex(), ignore_quick=True):
                groups = self.proxy.quick_groups(i)
                self.quick_counts.update(groups)
                self.quick_hits[key] = groups
        group_counts = dict(self.quick_counts)
        if not self.proxy.business.get('high_value_threshold'):
            group_counts['high_value'] = '未设置'
        self.quick_list.update_counts(group_counts)
        if self.joined.plan:
            for k,btn in self.quick_items.items():
                btn.setToolTip(insights.GROUP_HELP.get(k,'') + ' · 数量按原范围统计，未叠加组合筛选。')
        for key, control in self.review_buttons.items():
            caption = {'all': '全部商品', 'review_scope': '审核范围'}.get(key, insights.GROUPS[key])
            control.setText(f'{caption} {self.quick_counts[key]:,}')
            control.setToolTip(insights.GROUP_HELP.get(key, caption) + (' · 原范围统计，未叠加组合筛选。' if self.joined.plan else ' · 按当前门店、仓及筛选统计。'))
        self.model.changed_keys.clear()
        self.model.revised.clear()

    def shown(self):
        if self.proxy.rowCount() == len(self.model.entries):
            return self.model.positions.keys()
        if self.visible_keys is None:
            self.visible_keys = {self.model.key(self.proxy.mapToSource(self.proxy.index(i, CHECK)).row())
                                 for i in range(self.proxy.rowCount())}
        return self.visible_keys

    def update_metrics(self):
        checked = self.model.checked
        visible_count = len(checked & self.shown()) if checked else 0
        outside = len(checked) - visible_count
        count = len(checked) if self.selection_scope.currentIndex() else visible_count
        consumables = self.proxy.quick in exclusions.VIEWS
        if consumables:
            count = 0
        self.selection_status.setText(f'命中 {self.proxy.rowCount():,} · 筛选内 {visible_count:,} · 筛选外 {outside:,}')
        self.selection_status.setToolTip(f'按门店商品记录计数。命中 {self.proxy.rowCount():,} 条，'
                                         f'筛选内已勾选 {visible_count:,} 条，全部已勾选 {len(checked):,} 条')
        self.bulk_btn.setText(f'批量调整 {count:,}' if count else '批量调整')
        self.bulk_btn.setMinimumWidth(self.bulk_btn.fontMetrics().horizontalAdvance(self.bulk_btn.text()) + 24)
        self.restore_btn.setEnabled(bool(count))
        self.bulk_btn.setEnabled(bool(count))
        self.clear_btn.setEnabled(bool(checked))
        self.select_btn.setEnabled(not consumables and self.proxy.rowCount() > 0)
        self.use_listing.setEnabled(not consumables)
        scope = self.results[self.proxy.store]['store_name'] if self.proxy.store else f'所选{len(self.codes)}店'
        stores = (self.proxy.store,) if self.proxy.store else self.codes
        from daily_exclusions_ui import update_caption
        update_caption(self, stores)
        edits = sum(len(self.model.edits[s]) for s in stores)
        invalid = len(self.model.invalid)
        risk = self.risk_count(stores)
        totals = self.model.money.summary(self.proxy.store)
        delta = totals['delta_all']
        text = (f'{scope} · 命中 {self.proxy.rowCount():,} 条 · 已勾选 {len(checked):,} 条（筛选外 {outside:,} 条）'
                f' · 调整{edits:,} · 非法{invalid:,} · 风险{risk:,} · ¥{totals["total"]:,.2f}（{delta:+,.2f}）')
        self.metrics.setText(text)
        self.metrics.setToolTip(text + ' · 货值与风险汇总按所选门店的全仓记录。')
        self.update_state()

    def update_state(self):
        if self.model.invalid:
            text = '有非法数量待修正'
        elif self.apply_btn.isEnabled() and self.prepared is not None:
            text = '已核对 · 可应用'
        elif self.prepared is not None:
            text = '已核对 · 有待处理项'
        elif self.dirty:
            text = '编辑中 · 待核对'
        elif self.pending_review:
            text = '草稿 · 待核对修改与预算'
        elif not self.editable:
            text = '只读 · 原作业记录'
        else:
            text = '可编辑'
        self.state_label.setText(text)
        if self.apply_btn.isEnabled():
            tip = ('应用最终数量并打开原范围的签发确认。' if self.signing_continuation
                   else '应用本批最终数量，保存后从审核页签发。')
        elif self.model.invalid:
            tip = '修正非法数量后重新核对。'
        elif self.prepared is not None:
            tip = '请先处理核对结果中的阻断和例外。'
        else:
            tip = '请先核对修改与预算。'
        self.apply_btn.setToolTip(tip)

    def guide_signing(self):
        if not self.editable:
            return
        self.signing_continuation = True
        self.apply_btn.setText('应用并继续签发')
        self.update_state()
        if not self.task and self.prepared is None:
            self.preview()

    def risk_count(self, stores):
        count = sum(self.model.rollups[s]['risk'] for s in stores)
        for key in self.model.risks:
            if key[0] in stores and (key not in self.model.positions or not self.model.decisions[self.model.positions[key]].risks):
                count += 1
        return count

    def update_money(self):
        current = self.stores.currentData()
        stores = [current] if current else self.codes
        self.money_table.setRowCount(len(stores))
        total = self.model.money.summary(current)
        remaining = excess = Decimal(0)
        limited = 0
        limited_unknown = 0
        for i, s in enumerate(stores):
            result = self.results[s]
            summary = self.model.money.summary(s)
            limit = result['budget'].get('limit') if result['budget'].get('enabled') else None
            if limit is not None:
                rest = rules.decimal(limit) - summary['total']
                remaining += max(0, rest)
                excess += max(0, -rest)
                limited += 1
                limited_unknown += summary['total_unknown']
            def amount(key, unknown):
                return f'{summary[key]:,.2f}' + (f'（{summary[unknown]}款待核）' if summary[unknown] else '')
            values = [result['store_name'], amount('total', 'total_unknown'), amount('manual_amount', 'manual_unknown'),
                      f"{summary['delta_all']:+,.2f}", amount('new_amount', 'new_unknown'),
                      f"{summary['new_delta']:+,.2f}", insights.budget_text(result, summary['total'], summary['total_unknown'])]
            for j, value in enumerate(values):
                item = self.money_table.item(i, j)
                if not item:
                    self.money_table.setItem(i, j, QTableWidgetItem(value))
                elif item.text() != value:
                    item.setText(value)
        sums = {key: sum(self.model.rollups[s][key] for s in stores) for key in ROLLUP_KEYS}
        delta = total['delta_all']
        o = self.overview
        o.text('total', insights.amount_text(total['total'], total['total_unknown']))
        o.text('delta', f'¥{delta:+,.2f}', f'已计价项目较原自动安排；{total["delta_all_unknown"]:,} 款差额待核。')
        o.text('units', f"{sums['items']:,} 条 / {insights.number_text(sums['units'])}",
               '正拟签发数量的门店商品记录数及库存单位数量合计。')
        skipped = sum(self.model.group_counts[s][exclusions.MANUAL] for s in stores)
        note = f' · 含不补 {skipped:,}' if skipped else ''
        o.text('edited', f"{total['manual_count']:,}款" + note, '手动排除计入人工调整，左侧已人工调整仅列仍可操作的商品。')
        o.text('new', insights.amount_text(total['new_amount'], total['new_unknown']))
        coverage = sums['coverage_value'] / sums['coverage_daily'] if sums['coverage_daily'] else None
        text = f'{coverage:,.1f}天' if coverage is not None else '待核'
        if coverage is None and 0 < sums['coverage_no_sales'] == sums['coverage_rows']:
            text = insights.NO_SALES
        o.text('coverage', text, f'{insights.COVERAGE_HELP} 本范围可核 {sums["covered"]:,} 款。')
        budget = '不限预算' if not limited else f'余 ¥{remaining:,.2f}'
        if excess:
            budget = (budget + ' / ' if remaining else '') + f'超 ¥{excess:,.2f}'
        o.text('budget', budget, f'{budget}。{limited} 店有限预算；{limited_unknown:,} 款金额待核。')
        o.text('risk', f'{self.risk_count(stores):,}条', '按门店商品记录计数，涵盖待处理与建议核对。库存深度等查询指标单独分组。')
        name = self.results[current]['store_name'] if current else f'{len(stores)} 家门店'
        when = self.results[current or self.codes[0]].get('created')
        versions = f'计算 {when}' if when and (current or len(stores) == 1) else '各门店采用本批有效计算'
        saved = self.job_head.get('saved') if self.job_head else None
        context = f'{self.job_day} · {self.scope_label}（{len(self.codes)} 家） · {name} · {versions}'
        if saved:
            context += f' · 草稿保存 {saved}'
        self.context.setText(context)
        self.context.setToolTip(context)
        selected_count = sum(len(self.model.edits[s]) for s in stores)
        nav = f"{insights.amount_text(total['total'])} · 调整 {selected_count:,} · 风险 {self.risk_count(stores):,}"
        self.nav_store.setText(nav)
        self.nav_store.setToolTip(f'{name} · {nav}')
        self.stores.setItemData(0, f'共 {len(self.codes)} 家门店', Qt.ItemDataRole.ToolTipRole)
        for item, s in enumerate(self.codes, 1):
            row_summary = self.model.money.summary(s)
            tip = f"{self.results[s]['store_name']} · {insights.amount_text(row_summary['total'])} · 调整 {len(self.model.edits[s]):,} · 风险 {self.risk_count((s,)):,}"
            self.stores.setItemData(item, tip, Qt.ItemDataRole.ToolTipRole)

    def show_money_details(self):
        self.update_money()
        current = self.stores.currentData()
        stores = (current,) if current else self.codes
        scope = self.results[current]['store_name'] if current else f'{len(stores)} 家门店'
        skus, warehouse_skus = self.model.planned_counts(stores)
        rows = sum(self.model.rollups[s]['items'] for s in stores)
        units = sum(self.model.rollups[s]['units'] for s in stores)
        self.budget_note.setText(f'{scope} · 全部供货仓 · 整店预算与金额汇总')
        self.money_grain.setText(
            f'拟签发 {rows:,} 条门店商品记录 · 去重 SKU {skus:,} 款 · {warehouse_skus:,} 仓款'
            f' · 库存单位数量合计 {insights.number_text(units)}\n'
            f'主表筛选命中 {self.proxy.rowCount():,} 条 · 当前已勾选 {len(self.model.checked):,} 条'
            ' · 仓款按供货仓和商品编码去重。'
        )
        self.money_dialog.open()

    def toggle_column(self, column, visible):
        key = self.column_view.currentText()
        self.layout_preferences.setdefault('columns', {}).setdefault(key, {})[str(column)] = visible
        self.table.setColumnHidden(column, not visible)
        self.table.update_frozen()

    def reset_columns(self):
        from final_list_layout import apply_columns
        self.layout_preferences.get('columns', {}).pop(self.column_view.currentText(), None)
        apply_columns(self)

    def refresh_detail(self, *_):
        index = self.current_product_index()
        if not index.isValid():
            self.detail_token = None
            self.detail_text.setPlainText('选择商品查看本次决策依据。')
            self.restore_current_btn.setEnabled(False)
            return
        i = index.row()
        key = self.model.key(i)
        edit = self.model.edit_for(i)
        token = (key, self.model.qty(i), edit.get('reason'), self.model.risk_text(i))
        self.restore_current_btn.setEnabled(not self.model.excluded(i) and (bool(edit) or key in self.model.invalid))
        if token == self.detail_token:
            return
        from final_list_layout import detail_html
        scroll = self.detail_text.verticalScrollBar()
        last = scroll.value() if self.detail_token and self.detail_token[0] == key else 0
        self.detail_text.setHtml(detail_html(self.model, i))
        scroll.setValue(last)
        self.detail_token = token

    def check_visible(self, on):
        shown = set(self.shown())
        if on and self.proxy.quick in exclusions.VIEWS:
            return
        changed = shown - self.model.checked if on else shown & self.model.checked
        if on:
            self.model.checked.update(changed)
        else:
            self.model.checked.difference_update(changed)
        self.model.changed_keys.update(changed)
        self.model.notify(CHECK, CHECK, (self.model.positions[key] for key in changed))
        self.changed(False)

    def clear_checks(self):
        checked = self.model.checked
        changed = set(checked)
        checked.clear()
        self.model.changed_keys.update(changed)
        self.model.notify(CHECK, CHECK, (self.model.positions[key] for key in changed))
        self.changed(False)

    def chosen(self):
        if self.proxy.quick in exclusions.VIEWS or not self.model.checked:
            return []
        keys = self.model.checked if self.selection_scope.currentIndex() else self.model.checked & self.shown()
        return sorted(self.model.positions[key] for key in keys if not self.model.excluded(self.model.positions[key]))

    def edit_reason(self):
        from PySide6.QtWidgets import QLineEdit
        dialog = QDialog(self)
        dialog.setWindowTitle('设置改量原因')
        layout = QVBoxLayout(dialog)
        reason = QLineEdit(self.model.reason)
        reason.setMaxLength(200)
        reason.setPlaceholderText('可输入活动备货、陈列需要、经营判断等原因')
        layout.addWidget(reason)
        actions = QHBoxLayout()
        actions.addWidget(button('取消', dialog.reject))
        fill = button('设为默认并填入勾选的已修改行', lambda: self.save_reason(reason.text(), dialog, True))
        fill.setEnabled(any(self.model.edit_for(i) for i in self.chosen()))
        actions.addWidget(fill)
        actions.addWidget(button('设为后续改量默认原因', lambda: self.save_reason(reason.text(), dialog)))
        layout.addLayout(actions)
        dialog.exec()
        dialog.deleteLater()

    def save_reason(self, reason, dialog, assign=False):
        self.model.reason = reason.strip()
        if assign:
            self.assign_reason()
        dialog.accept()

    def assign_reason(self):
        if not self.model.reason:
            self.status('请先填写调整原因。')
            return
        indices = []
        for i in self.chosen():
            edit = self.model.edit_for(i)
            if edit:
                edit.update(reason=self.model.reason, edited_at=wr.now())
                self.model.update_row(self.model.key(i))
                indices.append(i)
        if indices:
            self.model.notify(REASON, RISK, indices)
            self.changed(True)

    def bulk(self):
        self.table.clearFocus()
        self.filter()
        indices = self.chosen()
        if not indices:
            self.status('请先勾选需要调整的商品。')
            return
        from final_list_bulk_ui import BulkDialog
        dialog = BulkDialog(self.model, indices, self.selection_scope.currentText(), self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.prepared is not None:
            self.model.sequence = dialog.prepared['sequence']
            self.model.replace_edits(dialog.prepared['edits'], cleared=dialog.prepared['keys'])
            self.status(f"已填入 {dialog.prepared['changed']:,} 款调整，等待核对修改与预算。")
        dialog.deleteLater()

    def restore(self):
        self.restore_rows(self.chosen(), self.selection_scope.currentText())

    def restore_current(self):
        source = self.current_product_index()
        if source.isValid():
            self.restore_rows([source.row()], '当前商品')

    def restore_rows(self, indices, scope):
        indices = [i for i in indices if not self.model.excluded(i)]
        if not indices:
            self.status('请勾选要恢复的商品。')
            return
        stores = {self.model.key(i)[0] for i in indices}
        prompt = f'{scope} · {len(stores)} 店。\n恢复 {len(indices):,} 行原自动数量并清除这些行的清单或人工调整？'
        if QMessageBox.question(self, '恢复自动数量', prompt,
                                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                                QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Ok:
            return
        updates = {s: dict(self.model.edits[s]) for s in stores}
        keys = [self.model.key(i) for i in indices]
        for store, sku in keys:
            updates[store].pop(sku, None)
        self.model.replace_edits(updates, cleared=keys)


    def restore_all(self):
        if QMessageBox.question(self,'放弃所选门店全部调整',f'将清除本窗口{len(self.codes)}店的全部清单、人工和待核对调整（包括已不在结果中的商品），恢复自动数量。本批不补保持有效。核对并应用后生效。',QMessageBox.StandardButton.Ok|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)!=QMessageBox.StandardButton.Ok:return
        self.model.replace_edits({s:{} for s in self.codes},{s:{} for s in self.codes},cleared=list(self.model.invalid))
    def preview(self):
        self.table.clearFocus()
        if self.model.invalid:self.message.setText('仍有非法数量，请修正或恢复对应行');return
        self.run(preview_batch,(self.results,copy.deepcopy(self.model.edits),copy.deepcopy(self.model.lists),self.host.job_day),self.preview_ready)
    def preview_ready(self, value):
        self.prepared = value
        self.model.reviewed = True
        self.model.confirmed.clear()
        self.model.risks.clear()
        rows = []
        risks_by_row = {}
        descriptions = {}
        for store, prepared in value.items():
            for risk in prepared['risks']:
                key = store, risk['sku']
                risks_by_row.setdefault(key, set()).add(risk['id'])
                descriptions.setdefault(key, []).append(risk['text'])
                rows.append((store, risk))
            for error in prepared['errors']:
                rows.append((store, {'kind': '禁止签发', 'text': error}))
        self.model.risks.update({key: '；'.join(messages) for key, messages in descriptions.items()})
        self.risks_by_row = risks_by_row
        with QSignalBlocker(self.review), QSignalBlocker(self.confirm_all):
            self.confirm_all.setChecked(False)
            self.review.setRowCount(len(rows))
            for i, (store, risk) in enumerate(rows):
                cell = QTableWidgetItem()
                flags = Qt.ItemFlag.ItemIsEnabled
                if risk.get('id'):
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                    cell.setCheckState(Qt.CheckState.Unchecked)
                cell.setFlags(flags)
                cell.setData(Qt.ItemDataRole.UserRole, risk.get('id'))
                cell.setData(Qt.ItemDataRole.UserRole+1, risk['kind'])
                if risk['kind']=='product_upper':
                    cell.setToolTip('请逐项核对上限、拟签发和原因，再勾选此人工例外。')
                self.review.setItem(i, 0, cell)
                kind = {'zero': '人工不补', 'cap': '超库存额度', 'unknown': '无法评估',
                        'budget': '有限超支', 'mandatory_holding': '必采持有不足',
                        'product_upper': '人工突破库存上限'}.get(risk['kind'], risk['kind'])
                data = (self.results[store]['store_name'] + ' / ' + risk.get('sku', '整店'), kind, risk['text'])
                for column, text in enumerate(data, 1):
                    self.review.setItem(i, column, QTableWidgetItem(text))
                if risk['kind']=='product_upper':
                    self.review.setRowHeight(i,max(self.review.rowHeight(i),3*self.review.fontMetrics().height()+6))
        self.review_toggle.setVisible(bool(rows))
        self.review_toggle.setText(f'风险明细 {len(rows):,}' if rows else '风险明细')
        self.review_toggle.setChecked(bool(rows) and self.height() >= 620)
        count = sum(r['kind']=='product_upper' for _,r in rows)
        blocked = sum(len(p['result'].get('preissue', {}).get('product_blocks', {})) for p in value.values())
        hint = f' · {blocked:,} 款商品阻断已按 0 处理' if blocked else ''
        if count:
            hint += f' · {count:,} 项人工上限例外请逐项勾选'
        self.confirm_all.setText('确认其余例外' if count else '确认本次全部例外')
        self.status(f'已核对 {len(value)} 家门店 · {len(rows):,} 项需处理{hint}。' if rows
                    else f'已核对 {len(value)} 家门店{hint}，可以应用最终数量。')
        self.risk_checked()

    def check_risks(self, on):
        with QSignalBlocker(self.review):
            for i in range(self.review.rowCount()):
                cell = self.review.item(i, 0)
                if cell.data(Qt.ItemDataRole.UserRole) and (not on or cell.data(Qt.ItemDataRole.UserRole+1)!='product_upper'):
                    cell.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.risk_checked()

    def risk_tokens(self):
        return {cell.data(Qt.ItemDataRole.UserRole) for i in range(self.review.rowCount())
                if (cell := self.review.item(i, 0)).checkState() == Qt.CheckState.Checked
                and cell.data(Qt.ItemDataRole.UserRole)}

    def risk_checked(self, *_):
        if not self.prepared:
            return
        tokens = self.risk_tokens()
        self.model.confirmed = {key for key, ids in self.risks_by_row.items() if ids <= tokens}
        allowed = not any(p['errors'] for p in self.prepared.values()) and len(self.model.confirmed) == len(self.risks_by_row)
        self.apply_btn.setEnabled(allowed)
        with QSignalBlocker(self.confirm_all):
            self.confirm_all.setChecked(bool(self.risks_by_row) and len(self.model.confirmed) == len(self.risks_by_row))
        keys = set(self.model.risks) & self.model.positions.keys()
        self.model.notify(RISK, RISK, (self.model.positions[key] for key in keys))
        self.model.changed_keys.update(keys)
        self.proxy_dirty = True
        self.quick_hits = None
        self.update_money()
        self.update_metrics()
        self.refresh_detail()
        self.refresh_timer.start(0)


    def current_guard(self):
        from normal_delivery import job_head
        if not self.editable or self.host.readonly or self.host.input_dirty or self.host.job_day != self.job_day or self.job_day != wr.today():
            raise ValueError('作业已失效或不是今日可编辑作业')
        if any(result_token(self.host.results, s) != token or self.host.states.get(s, {}).get('state') != '已完成'
               for s, token in self.expected.items()):
            raise ValueError('结果已变化，请重新打开商品决策工作台')
        if any(self.host.preissue_drafts.get(s) is not self.expected_drafts.get(s) for s in self.codes):
            raise ValueError('待核对草稿已更新，请重新打开商品决策工作台')
        if job_head(self.host.work_repository,self.host.job_day)!=self.job_head:raise ValueError('当天草稿已被其他窗口更新，请重新读取核对')
    def apply(self):
        if not self.prepared:return
        try:self.current_guard()
        except Exception as exc:self.message.setText(str(exc));return
        tokens = sorted(self.risk_tokens())
        self.run(finalize_batch,(self.prepared,tokens,self.results),self.applied)
    def applied(self,results):
        try:self.current_guard()
        except Exception as exc:self.message.setText(str(exc));return
        self.outcome={'action':'apply','results':results};self.dirty=False;self.accept()
    def keep_draft(self):
        if self.model.invalid:self.message.setText('非法数量不能保存；请修正或恢复对应行');return
        try:self.current_guard()
        except Exception as exc:self.message.setText(str(exc));return
        self.outcome={'action':'draft','drafts':{s:{'edits':copy.deepcopy(self.model.edits[s]),'lists':copy.deepcopy(self.model.lists[s]),'day':self.host.job_day,'status':'待核对'} for s in self.codes}}
        self.dirty=False;self.accept()
    def choose_list(self):
        if self.proxy.quick in exclusions.VIEWS:
            return
        if self.model.invalid:self.message.setText('请先修正当前非法数量');return
        d=StockingDialog(self.host,codes=self.codes)
        if d.exec()==QDialog.DialogCode.Accepted:self.use_list(d.selected)
        d.deleteLater()
    def use_list(self,listing):
        replace=False
        if any(e.get('kind')=='manual' and not e.get('batch_skip') for values in self.model.edits.values() for e in values.values()):
            box=QMessageBox(self);box.setWindowTitle('清单遇到已人工修改商品');box.setText('默认保留已人工修改行（包括人工0）。如选择覆盖，仅覆盖本清单且符合本次库存状态的行。');keep=box.addButton('保留人工修改',QMessageBox.ButtonRole.AcceptRole);over=box.addButton('预览覆盖清单内人工修改',QMessageBox.ButtonRole.ActionRole);cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);box.setDefaultButton(keep);box.exec()
            if box.clickedButton() is cancel:return
            replace=box.clickedButton() is over
        self.model.sequence+=1;self.run(fill_batch,(self.results,copy.deepcopy(self.model.edits),copy.deepcopy(self.model.lists),listing,replace,self.model.sequence),self.filled)
    def filled(self,value):
        if value['pending'] or value['skipped']:
            d=AsyncDialog(self);d.setWindowTitle('清单匹配范围核对');v=QVBoxLayout(d);d.body=QWidget();v.addWidget(d.body);content=QVBoxLayout(d.body);content.addWidget(label(f'待处理{len(value["pending"])}行，按明确条件保留/跳过{len(value["skipped"])}行。缺数据不当作0。'))
            table=QTableWidget(0,3);table.setHorizontalHeaderLabels(['门店','商品编码','未应用原因']);records=value['pending']+value['skipped'];table.setRowCount(len(records));table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            for i,row in enumerate(records):
                for j,k in enumerate(['store','sku','reason']):table.setItem(i,j,QTableWidgetItem(row[k]))
            content.addWidget(table)
            def export_gaps():
                import export_locations,business_excel
                path,_=export_locations.save_file(d,'导出清单未应用明细','铺货清单未应用明细.xlsx','Excel (*.xlsx)')
                if path:d.run(business_excel.write,(path,[('未应用明细',['门店','商品编码','原因'],[[r[k] for k in ('store','sku','reason')] for r in records])]),lambda p:d.message.setText('已导出：'+p))
            content.addWidget(button('导出全部未应用明细',export_gaps));content.addWidget(button('仅填入本次有效匹配范围',d.accept,True));d.setup_async(v);v.addWidget(button('取消整次清单操作',d.reject));d.resize(760,500)
            if d.exec()!=QDialog.DialogCode.Accepted:return
        self.model.replace_edits(value['edits'],value['lists']);self.message.setText('清单已填入当前编辑表；尚未应用到作业。请核对修改与预算。')
    def reject(self):
        if self.task:return super().reject()
        if self.dirty and QMessageBox.question(self,'放弃本次编辑？','已保存的作业和原结果不变。放弃本次未应用修改？',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)!=QMessageBox.StandardButton.Yes:return
        super().reject()

    def done(self, result):
        # Detach both views while the proxies and their shared selection are still alive.
        self.timer.stop()
        self.refresh_timer.stop()
        self.table.frozen.setModel(None)
        self.table.setModel(None)
        super().done(result)
