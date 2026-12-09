"""Small native layouts for the main window and its console."""
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QGridLayout, QStackedWidget, QWidget


class ResponsiveGrid(QWidget):
    """Keep each widget and its state while changing the grid's column count."""

    def __init__(self, widgets, max_columns, item_width, *, spacing=8):
        super().__init__()
        self.widgets = widgets
        self.max_columns = max_columns
        self.item_width = item_width
        self.columns = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(spacing)
        self.arrange(max_columns)

    def arrange(self, columns):
        if columns == self.columns:
            return
        for column in range(self.columns):
            self.grid.setColumnStretch(column, 0)
        for index, widget in enumerate(self.widgets):
            self.grid.removeWidget(widget)
            self.grid.addWidget(widget, index // columns, index % columns)
        for column in range(columns):
            self.grid.setColumnStretch(column, 1)
        self.columns = columns

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Scale the wrapping threshold with the app's user-selected font.
        item_width = max(self.item_width, max(w.minimumSizeHint().width() for w in self.widgets))
        gap = self.grid.spacing()
        columns = min(self.max_columns, max(1, (event.size().width() + gap) // (item_width + gap)))
        self.arrange(columns)

class WorkspaceStack(QStackedWidget):
    def __init__(self):
        super().__init__()
        self.currentChanged.connect(self.updateGeometry)

    def minimumSizeHint(self):
        current = self.currentWidget()
        return current.minimumSizeHint().expandedTo(current.minimumSize()) if current is not None else QSize()
