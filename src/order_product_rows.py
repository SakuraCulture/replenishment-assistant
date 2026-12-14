"""Project one retained warehouse order and its in-memory product edits."""
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from product_decision_table import decimal_value, number_text, signed_difference

R = Qt.ItemDataRole
F = Qt.ItemFlag


class ProductRows(QAbstractTableModel):
    def __init__(self, stage, snapshot, parent):
        super().__init__(parent)
        self.stage, self.snapshot = stage, snapshot
        self.original = {row['sku']: row for row in snapshot['rows']}
        self.signed, self.basis = snapshot.get('signed', {}), snapshot.get('basis', {})
        self.edits = {}
        self.codes = list(dict.fromkeys((*self.basis, *self.original))) if stage == 'operations' else list(self.original)
        self.locations = {sku: i for i, sku in enumerate(self.codes)}
        self.headers = ['商品编码', '商品名称']
        if stage == 'operations':
            self.headers += ['正式签发数', '门店回传数', '门店砍量', '原运营数', '拟运营确认数',
                             '运营增减', '拟确认货值', '货值变化']
            self.quantity = 6
        elif stage == 'allocation':
            self.headers += ['确认需求', '当时该仓可供', '原分配量', '拟分配量', '供应差额', '箱规', '拟分配货值']
            self.quantity = 5
        else:
            self.headers += ['原数量', '更正数量', '数量差异', '拟更正实付金额' if stage == 'payment' else '原单金额']
            self.quantity = 3
        self.headers += ['更正状态']
        self.amount = 5 if stage == 'payment' else None
        self.rows = [self.project(code) for code in self.codes]
        self.numeric = {str(i): (title, i) for i, title in enumerate(self.headers) if 2 <= i < len(self.headers)-1}
        self.numeric_indices = frozenset(pos for _, pos in self.numeric.values())

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=R.DisplayRole):
        if role == R.DisplayRole:
            return self.headers[section] if orientation == Qt.Orientation.Horizontal else section+1

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() in (self.quantity, self.amount):
            return flags | F.ItemIsEditable
        return flags

    def data(self, index, role=R.DisplayRole):
        if not index.isValid():
            return None
        value = self.rows[index.row()][index.column()]
        if index.column() in self.numeric_indices and isinstance(value, str) and 'e' in value.lower():
            number = decimal_value(value)
            if number is not None and abs(number.adjusted()) < 100:
                value = number
        if role in (R.DisplayRole, R.ToolTipRole):
            return number_text(value)
        if role == R.EditRole:
            return '' if value is None else number_text(value)
        if role == R.TextAlignmentRole and index.column() in self.numeric_indices:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def setData(self, index, value, role=R.EditRole):
        if role != R.EditRole or not index.isValid() or index.column() not in (self.quantity, self.amount):
            return False
        sku = self.codes[index.row()]
        field = 'quantity' if index.column() == self.quantity else 'amount'
        values = {**self.edits.get(sku, {})}
        values.setdefault('quantity', self.original.get(sku, {}).get('base_quantity', ''))
        values.update(action='set', sku=sku)
        values[field] = str(value).strip()
        self.update_edits({sku: values})
        return True

    def project(self, sku):
        original, signed, upstream = (source.get(sku, {}) for source in (self.original, self.signed, self.basis))
        edit = self.edits.get(sku)
        before = original.get('base_quantity')
        after = before
        status = '原单'
        if edit:
            removed = edit['action'] == 'delete'
            after = '0' if removed else edit['quantity']
            status = '待移除' if removed else '待更正' if original else '待新增'
        elif not original:
            status = '原单未采用' if upstream else '待填写'
        name = (edit or {}).get('name') or original.get('name') or upstream.get('name') or signed.get('name')
        prefix = [sku, name]
        if self.stage == 'operations':
            returned, signed_qty = upstream.get('quantity'), signed.get('quantity')
            pricing = decimal_value(signed.get('price'))
            quantity, difference = decimal_value(after), signed_difference(after, returned)
            value = pricing * quantity if pricing is not None and quantity is not None else None
            value_change = pricing * difference if pricing is not None and difference is not None else None
            drop = signed_difference(signed_qty, returned)
            archived = None if self.snapshot.get('draft_operations') else before
            return prefix + [signed_qty, returned, max(drop, 0) if drop is not None else None, archived, after,
                             difference, value, value_change, status]
        if self.stage == 'allocation':
            demand, quantity, price = map(decimal_value, (original.get('demand'), after, original.get('price')))
            missing = max(demand - quantity, 0) if demand is not None and quantity is not None else None
            value = price * quantity if price is not None and quantity is not None else None
            return prefix + [demand, original.get('before'), before, after, missing, original.get('step'), value, status]
        amount = (edit or {}).get('amount') if self.stage == 'payment' and edit else original.get('amount')
        return prefix + [before, after, signed_difference(after, before), amount, status]

    def quick(self, i):
        sku, *_, status = self.rows[i]
        original = self.original.get(sku, {})
        if sku in self.edits:
            yield 'edited'
        if self.stage == 'operations':
            if signed_difference(self.rows[i][6], self.rows[i][3]) not in (None, 0):
                yield 'different'
            if status == '原单未采用' or (sku in self.original and self.rows[i][6] in (None, '')):
                yield 'pending'
        if self.stage == 'allocation':
            if (self.rows[i][6] or 0) > 0:
                yield 'different'
            if original.get('issue') or self.rows[i][5] in (None, ''):
                yield 'pending'
        if self.stage == 'receipt' and signed_difference(self.rows[i][3], self.basis.get(sku, {}).get('quantity')) not in (None, 0):
            yield 'different'

    def detail(self, i):
        sku = self.codes[i]
        original = self.original.get(sku, {})
        fields = list(zip(self.headers, self.rows[i]))
        sections = [('商品与本环节数量', fields)]
        if self.stage == 'allocation':
            sections.append(('原分配依据', [('占用记录', self.snapshot.get('stock_basis')),
                                         ('仓库存', original.get('stock')), ('原分配后可供', original.get('after')),
                                         ('原分配说明', original.get('reason'))]))
        elif self.stage == 'operations':
            sections.append(('原签发时的商品资料', list(self.snapshot.get('product_details', {}).get(sku, {}).items())))
        elif original:
            sections.append(('原单凭据', [('外部单号', original.get('document_number')),
                                         ('原单金额', original.get('amount')), ('原单备注', original.get('note'))]))
        return sections

    def update_edits(self, changes):
        if any(value is None and sku not in self.original and sku not in self.basis for sku, value in changes.items()):
            self.beginResetModel()
            for sku, value in changes.items():
                if value is None:
                    self.edits.pop(sku, None)
                else:
                    self.edits[sku] = value
            self.codes = list(dict.fromkeys((*(sku for sku in self.codes if
                                               sku in self.original or sku in self.basis or sku in self.edits),
                                              *self.edits)))
            self.locations = {sku: i for i, sku in enumerate(self.codes)}
            self.rows = [self.project(sku) for sku in self.codes]
            self.endResetModel()
            return
        affected, added = [], []
        for sku, value in changes.items():
            if value is None:
                self.edits.pop(sku, None)
            else:
                self.edits[sku] = value
            if sku in self.locations:
                i = self.locations[sku]
                self.rows[i] = self.project(sku)
                affected.append(i)
            elif value is not None:
                added.append(sku)
        if added:
            first = len(self.rows)
            self.beginInsertRows(QModelIndex(), first, first+len(added)-1)
            for sku in added:
                self.locations[sku] = len(self.rows)
                self.codes.append(sku)
                self.rows.append(self.project(sku))
            self.endInsertRows()
        if affected:
            self.dataChanged.emit(self.index(min(affected), 0), self.index(max(affected), len(self.headers)-1))
