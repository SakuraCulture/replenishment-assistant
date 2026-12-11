"""Bound the number of rows projected into the native and accessible table."""
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal


class ProductPage(QAbstractTableModel):
    changed = Signal()

    def __init__(self, source, parent, size=240):
        super().__init__(parent)
        self.source, self.size = source, size
        self.page, self.total = 0, 0
        self.sort_enabled = False
        source.dataChanged.connect(self.forward_change)

    @property
    def pages(self):
        return max(1, (self.total + self.size - 1) // self.size)

    def show_page(self, number=0):
        self.beginResetModel()
        self.total = self.source.rowCount()
        self.page = min(max(number, 0), self.pages - 1)
        self.endResetModel()
        self.changed.emit()

    def mapToSource(self, index):
        return self.source.index(self.page*self.size + index.row(), index.column()) if index.isValid() else QModelIndex()

    def mapFromSource(self, index):
        position = index.row() - self.page*self.size
        return self.index(position, index.column()) if index.isValid() and 0 <= position < self.rowCount() else QModelIndex()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else min(self.size, self.total - self.page*self.size)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.source.columnCount()

    def headerData(self, index, orientation, role=Qt.ItemDataRole.DisplayRole):
        offset = self.page*self.size if orientation == Qt.Orientation.Vertical else 0
        return self.source.headerData(offset + index, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        return self.source.data(self.mapToSource(index), role)

    def flags(self, index):
        return self.source.flags(self.mapToSource(index))

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        return self.source.setData(self.mapToSource(index), value, role)

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        if self.sort_enabled:
            self.source.sort(column, order)
            self.show_page()

    def forward_change(self, first, last, roles):
        offset = self.page*self.size
        low = max(first.row()-offset, 0)
        high = min(last.row()-offset, self.rowCount()-1)
        if low <= high:
            self.dataChanged.emit(self.index(low, first.column()), self.index(high, last.column()), roles)
