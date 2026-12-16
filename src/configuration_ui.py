"""Native layout and explicit selection shared by configuration workspaces."""
from PySide6.QtCore import QSignalBlocker, QSortFilterProxyModel, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QListWidget, QPushButton,
    QScrollArea, QSizePolicy, QSplitter, QTableView, QVBoxLayout, QWidget,
)

import display_settings
from business_ui import GridModel
from console_layout import ResponsiveGrid, WorkspaceStack
from daily_desk import Brief, menu_button
from table_readability import fit_window, install
from ui_controls import button, label


def preferences(key):
    settings = QApplication.instance().reading_settings
    if not isinstance(settings.get('configuration_layout'), dict):
        settings['configuration_layout'] = {}
    layout = settings['configuration_layout']
    if not isinstance(layout.get(key), dict):
        layout[key] = {}
    return layout[key]


def remember():
    try:
        display_settings.save()
    except OSError:
        window = QApplication.activeWindow()
        if window and hasattr(window, 'statusBar'):
            window.statusBar().showMessage('配置界面布局暂未保存', 4000)


def fit_dialog(dialog, width, height):
    parent = dialog.parentWidget()
    if parent and parent.window().isVisible():
        window = parent.window()
        width = min(width, max(460, window.width() - 28))
        height = min(height, max(320, window.height() - 38))
    fit_window(dialog, width, height)


def panel(margins=(9, 8, 9, 8)):
    widget = QFrame()
    widget.setObjectName('consolePanel')
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(*margins)
    layout.setSpacing(6)
    return widget, layout


def heading(layout, title, actions=()):
    row = QHBoxLayout()
    row.setSpacing(6)
    row.addWidget(label(title, 'consoleTitle'), 1)
    for control in actions:
        row.addWidget(control)
    layout.addLayout(row)
    return row


class Tabs(QWidget):
    """Use existing Navigator styling and instantiate each view on first use."""
    def __init__(self, parent, pages):
        super().__init__(parent)
        self.pages = dict(pages)
        self.views = {}
        self.controls = {}
        self.key = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for name, _ in pages:
            control = button(name, lambda checked=False, name=name: self.show_page(name))
            control.setObjectName('dailyStep')
            self.controls[name] = control
        layout.addWidget(ResponsiveGrid(list(self.controls.values()), len(pages), 108, spacing=5))
        self.stack = WorkspaceStack()
        layout.addWidget(self.stack, 1)

    def show_page(self, name):
        if name not in self.views:
            self.views[name] = self.pages[name]()
            self.stack.addWidget(self.views[name])
        self.key = name
        self.stack.setCurrentWidget(self.views[name])
        for key, control in self.controls.items():
            control.setProperty('current', name == key)
            control.style().unpolish(control)
            control.style().polish(control)
        enter = getattr(self.views[name], 'entered', None)
        if enter:
            enter()
        return self.views[name]

    def entered(self):
        return self.show_page(self.key or next(iter(self.pages)))


class SelectionModel(GridModel):
    changed = Signal()

    def __init__(self, headers, parent, selectable=True):
        self.selectable = selectable
        self.keys = []
        self.checked = set()
        self.available = None
        super().__init__(headers, parent=parent)

    def can_check(self, index):
        return (self.selectable and index.isValid() and index.column() == 0
                and (self.available is None or self.keys[index.row()] in self.available))

    def set_rows(self, rows):
        self.keys = [key for key, _ in rows]
        self.replace([values for _, values in rows])

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.CheckStateRole and self.can_check(index):
            return Qt.CheckState.Checked if self.keys[index.row()] in self.checked else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.UserRole:
            value = self.rows[index.row()][index.column()]
            return value if isinstance(value, (int, float)) else str(value or '')
        return super().data(index, role)

    def flags(self, index):
        flags = super().flags(index)
        if self.can_check(index):
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if role != Qt.ItemDataRole.CheckStateRole or not self.can_check(index):
            return False
        key = self.keys[index.row()]
        if value in (Qt.CheckState.Checked, Qt.CheckState.Checked.value):
            self.checked.add(key)
        else:
            self.checked.discard(key)
        self.selection_changed()
        return True

    def selection_changed(self):
        if self.rowCount():
            self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount()-1, 0),
                                  [Qt.ItemDataRole.CheckStateRole])
        self.changed.emit()


class Summary(QFrame):
    def __init__(self, action, action_text):
        super().__init__()
        self.setObjectName('consolePanel')
        self.setMinimumWidth(208)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 8, 9, 8)
        layout.setSpacing(6)
        self.title = Brief('选中对象')
        self.title.setObjectName('consoleHeading')
        layout.addWidget(self.title)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(30)
        layout.addWidget(scroll, 1)
        self.content = QWidget()
        self.form = QGridLayout(self.content)
        self.form.setContentsMargins(0, 0, 2, 0)
        self.form.setHorizontalSpacing(10)
        self.form.setVerticalSpacing(8)
        self.form.setColumnStretch(0, 2)
        self.form.setColumnStretch(1, 3)
        self.form.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(self.content)
        self.action = button(action_text, action, True) if action else None
        if self.action:
            layout.addWidget(self.action)
        self.set_details('选中对象', (), False)

    def set_details(self, title, fields, enabled=True):
        self.title.update_text(title)
        self.title.setToolTip(title)
        while self.form.count():
            previous = self.form.takeAt(0).widget()
            previous.hide()
            previous.deleteLater()
        if not fields:
            self.form.addWidget(label('在清单中选择一行。', 'muted'), 0, 0, 1, 2)
        for index, (caption, value) in enumerate(fields):
            name = label(caption, 'muted')
            name.setToolTip(caption)
            self.form.addWidget(name, index, 0, Qt.AlignmentFlag.AlignTop)
            item = label('未设置' if value is None or value == '' else str(value))
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setToolTip(item.text())
            item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.form.addWidget(item, index, 1, Qt.AlignmentFlag.AlignTop)
        if self.action:
            self.action.setEnabled(enabled)


class Board(QWidget):
    """A sortable table with persistent business-key checkboxes and foldable panels."""
    focused = Signal()
    grouped = Signal()

    def __init__(self, parent, key, title, columns, groups=(), *, selectable=True,
                 details=None, action=None, action_text='查看详情', field_views=None,
                 model_factory=SelectionModel, selection_actions=None, panel_thresholds=(865,745)):
        super().__init__(parent)
        self.key = key
        self.pref = preferences(key)
        self.groups = tuple(groups)
        self.panel_thresholds = panel_thresholds
        self.field_views = field_views or {}
        self.fields = tuple(col[0] for col in columns)
        self.sort_column = 1 if selectable else 0
        self.first_data_column = self.sort_column
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(360)
        self.save_timer.timeout.connect(remember)

        layout = QVBoxLayout(self)
        layout.setSpacing(5)
        layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(5)
        toolbar.addWidget(label(title, 'consoleHeading'), 1)
        layout.addLayout(toolbar)
        self.toolbar = toolbar
        if selectable:
            actions = [('勾选筛选结果', self.check_filtered), ('清空勾选', self.clear)]
            toolbar.addWidget(menu_button('选择', actions if selection_actions is None else selection_actions))
        if groups:
            toolbar.addWidget(button('分组', lambda: self.toggle('groups')))
        if details:
            toolbar.addWidget(button('详情', lambda: self.toggle('summary')))
        menu = menu_button('字段', [])
        menu.menu().aboutToShow.connect(lambda: self.field_menu(menu.menu(), columns))
        toolbar.addWidget(menu)
        if self.groups:
            self.group_panel, group_layout = panel((6, 7, 6, 6))
            group_layout.addWidget(label('快速分组', 'consoleHeading'))
            self.group_list = QListWidget()
            self.group_list.setObjectName('fulfillmentGroups')
            self.group_list.addItems([text for _, text in self.groups])
            self.group_list.setCurrentRow(0)
            self.group_panel.setMinimumWidth(105)
            self.group_panel.setMaximumWidth(255)
            group_layout.addWidget(self.group_list)
            self.group_list.currentRowChanged.connect(lambda _: self.grouped.emit())
        else:
            self.group_panel = None
        headers = [title for _, title, _ in columns]
        self.model = model_factory(headers, self, selectable)
        self.table = QTableView()
        self.table.setObjectName(key+'Table')
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.proxy.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setMinimumWidth(210)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(self.sort_column, Qt.SortOrder.AscendingOrder)
        self.table.verticalHeader().hide()
        reading = install(self.table)
        reading.apply()
        saved_widths = getattr(QApplication.instance(), 'reading_settings', {}).get('tables', {})
        if reading.key not in saved_widths:
            for index, (_, _, width) in enumerate(columns):
                self.table.setColumnWidth(index, width)
        self.table.joined_column_toggle = self.toggle_filter_column
        self.visible_fields = set(self.pref.get('fields', self.fields))
        self.set_fields(self.visible_fields, save=False)

        listing, listing_layout = panel((5, 5, 5, 5))
        listing_layout.addWidget(self.table, 1)
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(5)
        if self.group_panel:
            self.split.addWidget(self.group_panel)
        self.split.addWidget(listing)
        self.split.setStretchFactor(self.split.indexOf(listing), 1)
        self.summary = Summary(action, action_text) if details else None
        if self.summary:
            self.split.addWidget(self.summary)
            self.summary.setMaximumWidth(510)
        sizes = self.pref.get('sizes')
        if not isinstance(sizes, list) or len(sizes) != self.split.count():
            sizes = ([151] if self.group_panel else [])+[730]+([290] if self.summary else [])
        self.split.setSizes(sizes)
        self.split.splitterMoved.connect(self.remember_sizes)
        layout.addWidget(self.split, 1)
        self.table.selectionModel().currentChanged.connect(lambda *_: self.focused.emit())
        self.fit()

    def group(self):
        index = self.group_list.currentRow() if self.group_panel else -1
        return self.groups[index][0] if index >= 0 else None

    def toggle_filter_column(self, index):
        if index<=self.first_data_column or index>=len(self.fields):
            return False
        field=self.fields[index]
        self.set_fields(self.visible_fields ^ {field})
        return True

    def set_fields(self, fields, *, save=True):
        self.visible_fields = set(fields) | set(self.fields[:self.first_data_column+1])
        for i, field in enumerate(self.fields):
            self.table.setColumnHidden(i, field not in self.visible_fields)
        if save:
            self.pref['fields'] = [f for f in self.fields if f in self.visible_fields]
            self.save_timer.start()

    def field_menu(self, menu, columns):
        menu.clear()
        for name, fields in self.field_views.items():
            menu.addAction(name, lambda fields=fields: self.set_fields(fields))
        if self.field_views:
            menu.addSeparator()
        for index, (field, text, _) in enumerate(columns):
            if index > self.first_data_column:
                action = menu.addAction(text)
                action.setCheckable(True)
                action.setChecked(field in self.visible_fields)
                action.toggled.connect(lambda on, f=field: self.set_fields(
                    self.visible_fields | {f} if on else self.visible_fields - {f}
                ))

    def toggle(self, name):
        widget = self.group_panel if name == 'groups' else self.summary
        show = widget.isHidden()
        if show and self.width() < 700:
            neighbor = self.summary if name == 'groups' else self.group_panel
            if neighbor:
                self.pref['summary' if name == 'groups' else 'groups'] = False
        self.pref[name] = show
        self.fit()
        self.save_timer.start()

    def remember_sizes(self, *_):
        sizes = self.split.sizes()
        stored = self.pref.get('sizes', sizes)
        self.pref['sizes'] = [n or old for n, old in zip(sizes, stored)]
        self.save_timer.start()

    def fit(self):
        for name,widget,threshold in zip(('groups','summary'),(self.group_panel,self.summary),self.panel_thresholds):
            if widget:
                widget.setVisible(self.pref.get(name, self.width() >= threshold))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def row_key(self, index):
        source = self.proxy.mapToSource(index)
        return self.model.keys[source.row()] if source.isValid() else None

    def current(self):
        return self.row_key(self.table.currentIndex())

    def focus(self, key):
        if key in self.model.keys:
            source = self.model.index(self.model.keys.index(key), self.first_data_column)
            index = self.proxy.mapFromSource(source)
            self.table.setCurrentIndex(index)
            self.table.scrollTo(index)
            return True
        return False

    def replace(self, rows, valid_keys=None):
        current = self.current()
        self.model.available = set(valid_keys) if valid_keys is not None else None
        if self.model.available is not None:
            self.model.checked.intersection_update(self.model.available)
        with QSignalBlocker(self.table.selectionModel()):
            self.model.set_rows(rows)
            if not self.focus(current) and self.proxy.rowCount():
                self.table.setCurrentIndex(self.proxy.index(0, self.first_data_column))
        self.focused.emit()
        self.model.changed.emit()

    def check_filtered(self):
        keys = set(self.model.keys)
        if self.model.available is not None:
            keys.intersection_update(self.model.available)
        self.model.checked.update(keys)
        self.model.selection_changed()

    def clear(self):
        self.model.checked.clear()
        self.model.selection_changed()

    def selection_caption(self):
        outside = self.model.checked.difference(self.model.keys)
        return f'筛选 {len(self.model.keys):,} 项 · 已选 {len(self.model.checked):,} 项' + (
            f' · 筛选外 {len(outside):,} 项' if outside else ''
        )
