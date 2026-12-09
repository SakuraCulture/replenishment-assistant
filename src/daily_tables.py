"""Models for the daily workbench. Store editors are created only on edit."""
from dataclasses import dataclass
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QComboBox, QLineEdit, QStyledItemDelegate, QTableView

DISPLAY = Qt.ItemDataRole.DisplayRole
SORT = Qt.ItemDataRole.UserRole
EDIT = Qt.ItemDataRole.EditRole
CHECK = Qt.ItemDataRole.CheckStateRole
TONES = {'ready': '#176c63', 'review': '#875811', 'blocked': '#a73333', 'active': '#245d83', 'muted': '#667b80'}
EMPTY = '—'


class CheckValue(QObject):
    toggled = Signal(bool)

    def __init__(self, value=False, enabled=True):
        super().__init__()
        self.value, self.enabled = bool(value), bool(enabled)

    def isChecked(self):
        return self.value

    def setChecked(self, value):
        value = bool(value)
        if self.value != value:
            self.value = value
            self.toggled.emit(value)

    def isEnabled(self):
        return self.enabled

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)


class ChoiceValue(QObject):
    currentIndexChanged = Signal(int)

    def __init__(self, choices):
        super().__init__()
        self.choices = tuple(choices)
        self.index, self.enabled = 0, True

    def currentIndex(self):
        return self.index

    def currentData(self):
        return self.choices[self.index][1]

    def currentText(self):
        return self.choices[self.index][0]

    def setCurrentIndex(self, index):
        if 0 <= index < len(self.choices) and index != self.index:
            self.index = index
            self.currentIndexChanged.emit(index)

    def findData(self, value):
        return next((index for index, (_, key) in enumerate(self.choices) if key == value), -1)

    def setCurrentText(self, text):
        index = next((index for index, (title, _) in enumerate(self.choices) if title == text), -1)
        self.setCurrentIndex(index)

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)

    def isEnabled(self):
        return self.enabled


class TextValue(QObject):
    textChanged = Signal(str)

    def __init__(self, text=''):
        super().__init__()
        self.value, self.tip, self.enabled = str(text), '', True

    def text(self):
        return self.value

    def setText(self, text):
        text = str(text)
        if self.value != text:
            self.value = text
            self.textChanged.emit(text)

    def toolTip(self):
        return self.tip

    def setToolTip(self, text):
        self.tip = str(text)

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)

    def isEnabled(self):
        return self.enabled


@dataclass(frozen=True)
class Cell:
    text: str
    sort: object = None
    tip: str = ''
    tone: str = ''


class Rows(QAbstractTableModel):
    """Stable business keys, exact sort values and incremental cell repaint."""

    def __init__(self, headers, parent=None):
        super().__init__(parent)
        self.headers = tuple(headers)
        self.keys = []
        self.indices = {}
        self.values = {}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.keys)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=DISPLAY):
        if orientation == Qt.Orientation.Horizontal and role == DISPLAY:
            return self.headers[section]

    def data(self, index, role=DISPLAY):
        if not index.isValid():
            return None
        value = self.values[self.keys[index.row()]][index.column()]
        if not isinstance(value, Cell):
            return value if role in (DISPLAY, SORT) else None
        if role == DISPLAY:
            return value.text
        if role == SORT:
            return value.text if value.sort is None else value.sort
        if role == Qt.ItemDataRole.ToolTipRole:
            return value.tip or value.text
        if role == Qt.ItemDataRole.ForegroundRole and value.tone:
            return QColor(TONES[value.tone])

    def replace(self, values):
        ordered = list(values)
        if ordered != self.keys:
            self.beginResetModel()
            self.keys = ordered
            self.indices = {key: index for index, key in enumerate(ordered)}
            self.values = values
            self.endResetModel()
        else:
            before, self.values = self.values, values
            for row, key in enumerate(ordered):
                if before[key] != values[key]:
                    self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.headers)-1))


class Filtered(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.accepted = None
        self.setSortRole(SORT)

    def filterAcceptsRow(self, row, parent):
        return self.accepted is None or self.sourceModel().keys[row] in self.accepted

    def filter_keys(self, keys):
        if keys != self.accepted:
            if hasattr(self, 'beginFilterChange') and hasattr(self, 'endFilterChange'):
                self.beginFilterChange()
                self.accepted = keys
                self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
            else:
                self.accepted = keys
                self.invalidateFilter()

    def lessThan(self, left, right):
        a, b = left.data(SORT), right.data(SORT)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return a < b
        return str(a or '').casefold() < str(b or '').casefold()


class Grid(QTableView):
    def __init__(self, model, parent=None):
        super().__init__(parent)
        self.source = model
        self.proxy = Filtered(self)
        self.proxy.setSourceModel(model)
        self.setModel(self.proxy)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(31)
        self.setWordWrap(False)
        self.setSortingEnabled(True)
        self.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.horizontalHeader().setSectionsMovable(True)

    def key(self, index=None):
        selected = index if index is not None else self.currentIndex()
        source = self.proxy.mapToSource(selected)
        return self.source.keys[source.row()] if source.isValid() else None

    def focus_key(self, key):
        if key in self.source.indices:
            i = self.proxy.mapFromSource(self.source.index(self.source.indices[key], 0))
            if i.isValid():
                self.setCurrentIndex(i)
                return

    def visible_keys(self):
        return [self.key(self.proxy.index(row, 0)) for row in range(self.proxy.rowCount())]

    def rowCount(self):
        return self.proxy.rowCount()

    def setRowCount(self, count):
        if count == 0:
            self.source.replace({})
        else:
            raise ValueError('请按门店编码更新表格记录')


STORE_FIELDS = ('选择', '门店', '商品行', '主仓', '从仓', '预算方式', '本次预算', '方案', '状态',
                '编码', '地采行', '供货方式', '参数来源', '人工调整')
EDIT_FIELDS = {3: 'primary', 4: 'secondary', 5: 'mode', 6: 'amount'}


class Stores(Rows):
    def __init__(self, host):
        super().__init__(STORE_FIELDS, host)
        self.host = host

    def field(self, index):
        if index.column() in EDIT_FIELDS:
            return self.host.store_widgets[self.keys[index.row()]][EDIT_FIELDS[index.column()]]

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = super().flags(index)
        state = self.host.store_widgets[self.keys[index.row()]]
        if self.host.worker or getattr(self.host, 'readonly', False):
            return base
        if index.column() == 0 and state['check'].isEnabled():
            return base | Qt.ItemFlag.ItemIsUserCheckable
        field = self.field(index)
        return base | Qt.ItemFlag.ItemIsEditable if field and field.isEnabled() else base

    def data(self, index, role=DISPLAY):
        if index.isValid():
            if role == CHECK and index.column() == 0:
                value = self.host.store_widgets[self.keys[index.row()]]['check']
                return Qt.CheckState.Checked if value.isChecked() else Qt.CheckState.Unchecked
            if role == EDIT:
                field = self.field(index)
                if field:
                    return field.currentIndex() if isinstance(field, ChoiceValue) else field.text()
        return super().data(index, role)

    def setData(self, index, value, role=EDIT):
        if not index.isValid():
            return False
        state = self.host.store_widgets[self.keys[index.row()]]
        flags = self.flags(index)
        if role == CHECK and flags & Qt.ItemFlag.ItemIsUserCheckable:
            checked = value == Qt.CheckState.Checked or value == Qt.CheckState.Checked.value
            state['check'].setChecked(checked)
            return True
        if role == EDIT and flags & Qt.ItemFlag.ItemIsEditable:
            field = self.field(index)
            if isinstance(field, ChoiceValue):
                field.setCurrentIndex(int(value))
            else:
                field.setText(value)
            return True
        return False


class StoreEditor(QStyledItemDelegate):
    def createEditor(self, parent, option, proxy_index):
        proxy = proxy_index.model()
        field = proxy.sourceModel().field(proxy.mapToSource(proxy_index))
        if isinstance(field, ChoiceValue):
            editor = QComboBox(parent)
            for title, data in field.choices:
                editor.addItem(title, data)
            editor.activated.connect(lambda _: self.commitData.emit(editor))
            return editor
        if isinstance(field, TextValue):
            return QLineEdit(parent)
        return None

    def setEditorData(self, editor, index):
        value = index.data(EDIT)
        if isinstance(editor, QComboBox):
            editor.setCurrentIndex(value)
        else:
            editor.setText(value)

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentIndex() if isinstance(editor, QComboBox) else editor.text(), EDIT)


class StoreGrid(Grid):
    def __init__(self, host, parent=None):
        super().__init__(Stores(host), parent)
        self.setItemDelegate(StoreEditor(self))
        self.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)

    def refresh(self, rows):
        self.source.replace(rows)