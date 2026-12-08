"""Compact display controls shared by the fulfillment workspaces."""
from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QTableView, QVBoxLayout, QWidget

from daily_desk import Brief
from ui_controls import label


class Metrics(QFrame):
    def __init__(self, captions, scope):
        super().__init__()
        self.setObjectName('fulfillmentMetrics')
        self.values = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.setToolTip(scope)
        for name in captions:
            item = QFrame()
            item.setObjectName('fulfillmentMetric')
            box = QVBoxLayout(item)
            box.setContentsMargins(11, 5, 11, 5)
            box.setSpacing(2)
            caption = Brief(name)
            caption.setObjectName('fulfillmentCaption')
            value = Brief('—')
            value.setObjectName('fulfillmentNumber')
            box.addWidget(caption)
            box.addWidget(value)
            self.values[name] = value
            layout.addWidget(item, 1)

    def set(self, values, alerts=()):
        for key, value in values.items():
            metric = self.values[key]
            metric.update_text(str(value))
            metric.setToolTip(str(value) + '\n' + self.toolTip())
            active = key in alerts
            if metric.property('warning') != active:
                metric.setProperty('warning', active)
                metric.style().unpolish(metric)
                metric.style().polish(metric)


def compact_table(table):
    table.setObjectName('fulfillmentOrders')
    table.setAlternatingRowColors(True)
    if isinstance(table, QTableView):
        table.setWordWrap(False)
    else:
        table.setUniformRowHeights(True)
    # At small window sizes the user can reclaim both sidebars.
    table.setMinimumWidth(260)


def compact_query(bar, search):
    bar.setObjectName('fulfillmentQuery')
    search.setMinimumWidth(116)
    search.setClearButtonEnabled(True)


def date_caption(start, end):
    if not (start or end):
        return '不限日期'
    if start == end:
        return start
    text = ' ～ '.join((start[5:] if start else '不限起日', end[5:] if end else '不限止日'))
    return text


def date_edit(text, placeholder):
    editor = QLineEdit(text)
    editor.setPlaceholderText(placeholder)
    editor.setMaxLength(10)
    return editor


def read_dates(first, last):
    start = date.fromisoformat(first.strip()).isoformat() if first.strip() else ''
    end = date.fromisoformat(last.strip()).isoformat() if last.strip() else ''
    if start and end and start > end:
        raise ValueError('起始日期晚于截止日期')
    return start, end


def empty_panel():
    pane = QWidget()
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(12, 14, 12, 14)
    layout.setSpacing(7)
    layout.addStretch(1)
    caption = label('', 'consoleHeading')
    caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
    note = label('', 'consoleNote')
    note.setAlignment(Qt.AlignmentFlag.AlignCenter)
    layout.addWidget(caption)
    layout.addWidget(note)
    layout.addStretch(2)
    return pane, caption, note
