"""Expose one page of the filtered rows through Qt's native table mapping."""
from PySide6.QtCore import QSortFilterProxyModel, Qt, Signal


class ProductPage(QSortFilterProxyModel):
    changed = Signal()

    def __init__(self, source, parent, size=240):
        super().__init__(parent)
        self.size = size
        self.page, self.total = 0, 0
        self.first, self.limit = 0, 0
        self.sort_enabled = False
        self.setDynamicSortFilter(False)
        self.setSourceModel(source)

    @property
    def pages(self):
        return max(1, (self.total + self.size - 1) // self.size)

    def show_page(self, number=0):
        self.beginFilterChange()
        self.total = self.sourceModel().rowCount()
        self.page = min(max(number, 0), self.pages - 1)
        self.first = self.page * self.size
        self.limit = self.first + self.size
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        self.changed.emit()

    def filterAcceptsRow(self, row, parent):
        return not parent.isValid() and self.first <= row < self.limit

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        if self.sort_enabled:
            self.sourceModel().sort(column, order)
            self.show_page()
