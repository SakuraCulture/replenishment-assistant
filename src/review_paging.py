"""Bound the visible cells in a whole-document review, preserving the full scope."""
from PySide6.QtCore import Qt, QModelIndex, QSignalBlocker
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QHBoxLayout, QSpinBox, QWidget

from business_ui import GridModel, grid
from ui_controls import button, label


class ReviewRows(GridModel):
    """Grid of formatted, read-only rows. Page only after applying every filter."""

    page_size = 200

    def replace(self, rows):
        self.offset = 0
        super().replace(rows)
        self._all_rows = self.rows
        self._all_tokens = self.tokens

    def select(self, positions, text):
        # The source display values are fixed for this review. Keep duplicate
        # positions distinct, including lines with identical SKUs and values.
        if positions is None:
            rows, tokens = self._all_rows, self._all_tokens
        else:
            rows, tokens = [], []
            for i in positions:
                rows.append(self._all_rows[i])
                tokens.append(self._all_tokens[i])
        indices = self.matching(tokens, text) if text.strip() else list(range(len(rows)))
        if getattr(self, 'refine', None):
            indices = self.refine(rows, indices)
        self.beginResetModel()
        self.rows, self.tokens, self.indices = rows, tokens, indices
        self.offset, self.query = 0, text
        self.endResetModel()

    def filter(self, text):
        self.offset = 0
        super().filter(text)

    @property
    def pages(self):
        return max(1, (len(self.indices) + self.page_size - 1) // self.page_size)

    @property
    def page(self):
        return self.offset // self.page_size + 1

    def show_page(self, number):
        offset = (max(1, min(self.pages, number)) - 1) * self.page_size
        if offset != self.offset:
            self.beginResetModel()
            self.offset = offset
            self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else min(self.page_size, len(self.indices) - self.offset)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= self.rowCount() or index.column() >= len(self.headers):
            return None
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            row = self.rows[self.indices[self.offset + index.row()]]
            value = row[index.column()]
            return '未确认' if value is None else str(value)
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Vertical:
            if not 0 <= section < self.rowCount():
                return None
            section += self.offset
        return super().headerData(section, orientation, role)


def review_grid(parent, headers, rows):
    return grid(parent, headers, rows, model_class=ReviewRows)


class PageJump(QSpinBox):
    def keyPressEvent(self, event):
        # Committing a page number must not invoke the enclosing dialog's
        # default Cancel or Save action.
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.interpretText()
            event.accept()
            return
        super().keyPressEvent(event)


class Paging(QWidget):
    def __init__(self, table, model):
        super().__init__(table.parentWidget())
        self.table, self.model = table, model
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        self.detail = label('', 'muted')
        self.previous = button('上一页', lambda: self.change(model.page - 1))
        self.next = button('下一页', lambda: self.change(model.page + 1))
        self.jump = PageJump()
        self.jump.setAccessibleName('跳到明细页')
        self.jump.setKeyboardTracking(False)
        self.jump.setPrefix('第 ')
        self.jump.valueChanged.connect(self.change)
        line.addWidget(self.detail, 1)
        for widget in (self.previous, self.jump, self.next):
            line.addWidget(widget)
        model.modelReset.connect(self.update_range)
        self.update_range()

    def change(self, number):
        self.model.show_page(number)
        self.table.scrollToTop()

    def update_range(self):
        model = self.model
        total = len(model.indices)
        # Qt infers a narrow header from the 200 visible rows. Reserve room
        # for the actual source position even when a search finds just one row.
        header = self.table.verticalHeader()
        font = header.font()
        font.setBold(True)
        digits = len(str(len(model.rows)))
        header.setMinimumWidth(QFontMetrics(font).horizontalAdvance('8' * digits) + 20)
        first = model.offset + 1 if total else 0
        self.detail.setText(f'第 {first:,}–{model.offset + model.rowCount():,} 行，共 {total:,} 行')
        self.previous.setEnabled(model.page > 1)
        self.next.setEnabled(model.page < model.pages)
        with QSignalBlocker(self.jump):
            self.jump.setRange(1, model.pages)
            self.jump.setSuffix(f' / {model.pages} 页')
            self.jump.setValue(model.page)
        self.setVisible(model.pages > 1)
