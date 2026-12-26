"""Layout and presentation of the final replenishment workbench."""
from html import escape

from PySide6.QtCore import Qt, QSignalBlocker, QTimer, QObject, QEvent
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QBoxLayout,
    QMenu, QSizePolicy, QSplitter, QTableView,
    QTableWidget, QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from final_list_insights import (COVERAGE_HELP, GROUP_HELP, GROUPS, GROUP_SECTIONS, INVENTORY_COLUMNS,
                                 gap_text, number_text, warehouse_available)
from product_decision_widgets import Groups, group_visibility_control, product_search, scope_navigation, title_row
from product_holding import FINAL_COLUMNS, evidence as product_evidence
from product_stock_limits import AUDIT_FIELDS as LIMIT_COLUMNS, exception_text, manual_excess
from store_consumables import CATEGORY, GROUP as CONSUMABLES, REASON as CONSUMABLE_REASON
from table_readability import fit_window, full_row, install
from ui_controls import button, label


LIMIT_START = 32 + len(FINAL_COLUMNS)
LIMIT_FIELDS = tuple(range(LIMIT_START, LIMIT_START+len(LIMIT_COLUMNS)))
INVENTORY_FIELDS = tuple(range(LIMIT_START+len(LIMIT_COLUMNS), LIMIT_START+len(LIMIT_COLUMNS)+len(INVENTORY_COLUMNS)))
POOL_COLUMNS=(INVENTORY_FIELDS[-1]+1, INVENTORY_FIELDS[-1]+2)
COLUMN_ORDER = (0, 4, 1, 2, *POOL_COLUMNS, 3, 28, 30, 29, 18, 19, 20, 5, 6, 21, 22, 7, 31, 23, 8, 9, 10, 11, 12,
                14, *INVENTORY_FIELDS, 15, 24, 25, 26, 27, 13, 16, 17, 33, *LIMIT_FIELDS,
                *(column for column in range(32,LIMIT_START) if column != 33))
COLUMN_WIDTHS = (47, 99, 66, 130, 168, 68, 50, 82, 73, 86, 76, 100, 100, 175, 252, 92, 90,
                 110, 64, 64, 85, 103, 103, 85, 96, 96, 96, 95, 130, 87, 115, 88,
                 *(width for _, _, width in (*FINAL_COLUMNS,*LIMIT_COLUMNS)), *(width for _,width in INVENTORY_COLUMNS),94,112)
BASE_COLUMNS = frozenset((0, 4, 9))
VIEWS = {
    '常规补货': (1, 2, *POOL_COLUMNS, 19, 5, 6, 7, 8, 11, 15),
    '库存深度': (1, 2, 20, 5, 6, 21, 22, 8, 12, 15),
    '库存数量': (1, 2, 5, 6, *INVENTORY_FIELDS, 14),
    '资金治理': (1, 2, 23, 24, 25, 11, 26, 27),
    '风险核对': (1, 2, 11, 14, 13, 5, 6, 21, 22, 15, 7, 29),
    '商品经营策略': (1, 2, 31, *range(32,LIMIT_START), *LIMIT_FIELDS),
    '全部字段': tuple(range(len(COLUMN_WIDTHS))),
}

COMPACT = """
QPushButton {padding:5px 9px;}
QPushButton#primary {padding:6px 10px;}
QToolButton {background:white;border:1px solid #CCDADD;border-radius:5px;padding:5px 8px;}
QToolButton:checked {background:#E0F0EC;color:#176C63;}
QToolButton:hover {border-color:#78AAA4;background:#EAF3F3;}
QComboBox,QLineEdit {padding:4px;min-height:18px;}
QHeaderView::section {padding:4px;}
QSplitter::handle {background:#E6EDEE;}
QFrame[workbenchCard="true"] {background:white;border:1px solid #DDE6E8;border-radius:5px;}
"""


def compact_label(text='', muted=False):
    widget = label(text, 'muted' if muted else None)
    widget.setWordWrap(False)
    widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    return widget


class Overview(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.cards = []
        self.captions = {}
        self.condensed = None
        self.labels = {}
        self.columns = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(6)
        for key, name in (
            ('total', '拟签发货值'), ('delta', '较自动安排'), ('units', '拟签发记录 / 数量'), ('edited', '人工调整'),
            ('new', '新品货值'), ('coverage', '补后覆盖'), ('budget', '预算余 / 超'), ('risk', '风险商品'),
        ):
            frame = QFrame()
            frame.setProperty('workbenchCard', True)
            layout = QVBoxLayout(frame)
            layout.setContentsMargins(8, 4, 8, 4)
            layout.setSpacing(1)
            layout.addWidget(compact_label(name, muted=True))
            value = compact_label('—')
            value.setStyleSheet('font-weight:600;color:#176C63;')
            layout.addWidget(value)
            self.cards.append(frame)
            self.captions[key] = name
            self.labels[key] = value
        self.arrange(4)

    def arrange(self, columns):
        if self.columns == columns:
            return
        self.columns = columns
        for i in range(8):
            self.grid.setColumnStretch(i, int(i < columns))
        for i, card in enumerate(self.cards):
            self.grid.addWidget(card, i // columns, i % columns)

    def resizeEvent(self, event):
        ideal = max(132, self.fontMetrics().horizontalAdvance('余 ¥123,456.78') + 22)
        self.arrange(8 if self.width() >= 8 * ideal + 42 else 4)
        super().resizeEvent(event)

    def text(self, key, value, detail=''):
        widget = self.labels[key]
        widget.setText(value)
        widget.setToolTip(detail or value)
        if self.condensed is not None:
            self.condensed.setText('拟签发 '+self.labels['total'].text()+'  ·  '+self.labels['units'].text()+
                                   '  ·  风险 '+self.labels['risk'].text())


class FrozenTable(QTableView):
    """Share the same model and selection with a small pinned identity viewport."""

    def __init__(self, proxy, prefs, parent=None, *, pinned=(0, 4), widths=COLUMN_WIDTHS,
                 read_only=False, daily_order=True):
        super().__init__(parent)
        self.pinned = pinned
        self.read_only = read_only
        self.daily_order = daily_order
        self.freeze = False
        self.compact_columns = None
        self.prefs = prefs
        self.setModel(proxy)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.setHorizontalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self.setEditTriggers(QTableView.EditTrigger.NoEditTriggers if read_only else
                             QTableView.EditTrigger.DoubleClicked | QTableView.EditTrigger.EditKeyPressed)
        self.verticalHeader().hide()
        self.setWordWrap(False)
        header = self.horizontalHeader()
        header.setMinimumSectionSize(38)
        header.setSectionsMovable(False)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.setSortingEnabled(True)
        stored = prefs.get('widths', {})
        for column, default in enumerate(widths):
            width = stored.get(str(column), default)
            self.setColumnWidth(column, max(38, min(1200, width)) if type(width) is int else default)

        self.frozen = QTableView(self)
        self.frozen.setModel(proxy)
        self.frozen.setSelectionModel(self.selectionModel())
        self.frozen.setAlternatingRowColors(True)
        self.frozen.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.frozen.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.frozen.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.frozen.setFrameShape(QFrame.Shape.NoFrame)
        self.frozen.setWordWrap(False)
        self.frozen.verticalHeader().hide()
        self.frozen.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.frozen.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.frozen.setVerticalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self.frozen.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        small_header = self.frozen.horizontalHeader()
        small_header.setMinimumSectionSize(38)
        small_header.setSectionsClickable(True)
        small_header.setStretchLastSection(False)
        for col in range(proxy.columnCount()):
            self.frozen.setColumnHidden(col, col not in self.pinned)
        for col in self.pinned:
            self.frozen.setColumnWidth(col, self.columnWidth(col))
        header.sectionResized.connect(self.update_width)
        small_header.sectionResized.connect(self.resize_frozen)
        small_header.sectionClicked.connect(self.sort_identity)
        header.sortIndicatorChanged.connect(self.indicate_sort)
        for first, second in ((self, self.frozen), (self.frozen, self)):
            first.verticalScrollBar().valueChanged.connect(second.verticalScrollBar().setValue)
        self.frozen.viewport().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.frozen.viewport().customContextMenuRequested.connect(lambda p: self.open_context_menu(self.frozen, p))
        self.viewport().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.viewport().customContextMenuRequested.connect(lambda p: self.open_context_menu(self, p))
        action = QAction('查看当前行完整内容', self)
        action.setShortcut(QKeySequence('Ctrl+Shift+D'))
        action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        action.triggered.connect(lambda: full_row(self))
        self.addAction(action)
        self.viewport().stackUnder(self.frozen)
        self.set_freeze(prefs.get('freeze', True))

    def set_freeze(self, enabled):
        self.freeze = enabled
        self.prefs['freeze'] = enabled
        self.frozen.setVisible(enabled)
        self.update_frozen()

    def update_width(self, column, old, new):
        if new > 0:
            self.prefs.setdefault('widths', {})[str(column)] = new
        if column in self.pinned:
            with QSignalBlocker(self.frozen.horizontalHeader()):
                self.frozen.setColumnWidth(column, self.columnWidth(column))
            self.update_frozen()

    def resize_frozen(self, column, old, new):
        if column in self.pinned and self.columnWidth(column) != new:
            self.setColumnWidth(column, new)

    def sort_identity(self, column):
        header = self.horizontalHeader()
        ascending = Qt.SortOrder.AscendingOrder
        descending = Qt.SortOrder.DescendingOrder
        order = descending if header.sortIndicatorSection() == column and header.sortIndicatorOrder() == ascending else ascending
        self.sortByColumn(column, order)

    def indicate_sort(self, column, order):
        header = self.frozen.horizontalHeader()
        header.setSortIndicatorShown(column in self.pinned)
        header.setSortIndicator(column, order)

    def update_frozen(self):
        if not self.freeze:
            return
        rect = self.viewport().geometry()
        header = self.horizontalHeader()
        width = sum(self.columnWidth(col) for col in self.pinned)
        width = min(width, max(0, rect.width() - 110))
        self.frozen.setGeometry(rect.x(), header.y(), width, rect.height() + header.height())
        self.frozen.horizontalHeader().setFixedHeight(header.height())
        self.frozen.verticalScrollBar().setValue(self.verticalScrollBar().value())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'frozen'):
            self.update_density()
            self.arrange_columns()
            self.update_frozen()

    def open_context_menu(self, view, point):
        from table_readability import open_row_menu
        index = view.indexAt(point)
        if index.isValid():
            self.setCurrentIndex(index)
        open_row_menu(self, view.viewport().mapToGlobal(point))

    def arrange_columns(self):
        if not self.daily_order:
            return
        compact = self.viewport().width() < 985
        if compact == self.compact_columns:
            return
        self.compact_columns = compact
        priority = (0, 4, 9, 11, 5, 6, 8, 15, 1, 2) if compact else ()
        ordered = (*priority, *(col for col in COLUMN_ORDER if col not in priority))
        header = self.horizontalHeader()
        for i, col in enumerate(ordered):
            header.moveSection(header.visualIndex(col), i)

    def update_density(self):
        density = QApplication.instance().property('reading_density') or 'standard'
        padding = {'compact': 6, 'standard': 9, 'roomy': 14}.get(density, 9)
        size = self.fontMetrics().height() + padding
        self.verticalHeader().setDefaultSectionSize(size)
        self.frozen.verticalHeader().setDefaultSectionSize(size)

    def scrollTo(self, index, hint=QTableView.ScrollHint.EnsureVisible):
        bar = self.horizontalScrollBar()
        offset = bar.value()
        super().scrollTo(index, hint)
        if self.freeze and index.isValid():
            if index.column() in self.pinned:
                bar.setValue(offset)
            elif self.visualRect(index).x() < self.frozen.width():
                bar.setValue(bar.value() + self.visualRect(index).x() - self.frozen.width())


def toggle(text, checked, parent=None):
    widget = QToolButton(parent)
    widget.setText(text)
    widget.setCheckable(True)
    widget.setChecked(checked)
    return widget


def menu_button(text, parent):
    widget = QToolButton(parent)
    widget.setText(text)
    widget.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    menu = QMenu(widget)
    widget.setMenu(menu)
    return widget, menu


class Room(QObject):
    """Temporary fit by client dimensions. A small screen must not rewrite desktop preferences."""
    def __init__(self,d):
        super().__init__(d)
        self.d=d
        self.last=None
        d.installEventFilter(self)
        d.table_host.installEventFilter(self)

    def eventFilter(self,obj,event):
        if event.type() in (QEvent.Type.Resize,QEvent.Type.Show):
            d=self.d
            if obj is d.table_host:
                inline=obj.width()>=865 and d.height()<670
                d.batch_row.setDirection(QBoxLayout.Direction.LeftToRight if inline else QBoxLayout.Direction.TopToBottom)
                return False
            band=(d.width()<1170,d.width()<1010,d.height()<665)
            if band!=self.last:
                self.last=band
                left,right,short=band
                for ctrl,key,fold in ((d.left_toggle,'left',left),(d.right_toggle,'right',right)):
                    with QSignalBlocker(ctrl):
                        ctrl.setChecked(not fold and d.layout_preferences.get(key,True))
                d.overview.setVisible(not short)
                d.overview.condensed.setVisible(short)
                d.overview_menu.setVisible(short)
                d.body.layout().setSpacing(2 if short else 5)
                d.layout().setSpacing(2 if short else 5)
                d.table_host.layout().setSpacing(2 if short else 4)
                d.batch_row.setSpacing(2 if short else 4)
                d.refresh_panes()
        return False


def assemble(dialog, delegate):
    """Build the native workbench around the existing final-list model and commands."""
    d = dialog
    d.setStyleSheet(COMPACT)
    root = QVBoxLayout(d)
    root.setContentsMargins(9, 8, 9, 8)
    root.setSpacing(5)
    d.body = QWidget()
    root.addWidget(d.body, 1)
    body = QVBoxLayout(d.body)
    body.setContentsMargins(0, 0, 0, 0)
    body.setSpacing(5)

    prefs = getattr(QApplication.instance(), 'reading_settings', {}).setdefault('final_restock_workbench', {})
    d.layout_preferences = prefs
    top = title_row('日常补货审核')
    d.left_toggle = toggle('筛选栏', prefs.get('left', True))
    d.right_toggle = toggle('商品详情', prefs.get('right', True))
    top.addWidget(d.left_toggle)
    top.addWidget(d.right_toggle)
    top.addWidget(button('门店汇总', d.show_money_details))
    more_button, more = menu_button('更多操作', d)
    if d.editable:
        more.addAction('设置改量原因 / 批量填入', d.edit_reason)
    more.addAction('查看当前商品全部字段', lambda: full_row(d.table))
    if d.editable:
        more.addSeparator()
        more.addAction('放弃所选门店全部调整', d.restore_all)
    top.addWidget(more_button)
    body.addLayout(top)
    d.context = compact_label('', muted=True)
    body.addWidget(d.context)
    tools = QHBoxLayout()
    special, menu = menu_button('专项操作', d)
    if d.editable:
        menu.addAction('安排当前门店新品', lambda: d.special('new'))
        menu.addAction('调整本轮补货策略', lambda: d.special('strategy'))
        menu.addAction('维护当前门店资质／拒收', lambda: d.special('admission'))
    menu.addAction('查看商品准入问题', lambda: d.show_special_group('admission'))
    menu.addAction('查看排除商品', lambda: d.show_special_group('excluded'))
    menu.addAction('查看在途衔接风险', lambda: d.show_special_group('inbound_risk'))
    tools.addWidget(special)
    d.condition_button, d.condition_menu = menu_button('筛选条件', d)
    d.condition_menu.aboutToShow.connect(d.filter_menu)
    tools.addWidget(d.condition_button)
    d.tags_button = button('商品标签', lambda: d.joined.open_field('tags'))
    d.tags_button.setToolTip('按本批归属仓标签筛选，可任选、同时满足或排除多个标签。筛选不会改变拟签发数量。')
    tools.addWidget(d.tags_button)
    from daily_exclusions_ui import attach
    attach(d, tools, menu_button)
    tools.addStretch()
    body.addLayout(tools)
    d.overview = Overview(d)
    d.overview_menu, overview_menu = menu_button('经营概览',d)
    d.overview.condensed = compact_label()
    d.overview.condensed.setStyleSheet('font-weight:600;color:#176C63;')
    def overview_now():
        overview_menu.clear()
        for key,caption in d.overview.captions.items():
            entry=overview_menu.addAction(caption+'    '+d.overview.labels[key].text())
            entry.setToolTip(d.overview.labels[key].toolTip())
    overview_menu.aboutToShow.connect(overview_now)
    tools.insertWidget(2,d.overview_menu)
    tools.insertWidget(3,d.overview.condensed,1)
    body.addWidget(d.overview)
    from console_layout import ResponsiveGrid
    d.review_buttons = {}
    for key, caption in (('review_scope', '审核范围'), ('execution_blocked', '商品阻断'),
                         ('business_review', '经营待核'), ('planned_clear', '拟签发正常'), ('all', '全部商品')):
        control = button(caption, lambda checked=False, group=key: d.open_review_group(group))
        control.setObjectName('businessDecisionFilter')
        control.setAccessibleName(caption)
        d.review_buttons[key] = control
    body.addWidget(ResponsiveGrid(list(d.review_buttons.values()), 5, 96))

    d.splitter = QSplitter(Qt.Orientation.Horizontal)
    d.splitter.setChildrenCollapsible(False)
    d.splitter.setHandleWidth(5)
    body.addWidget(d.splitter, 1)
    d.left = QWidget()
    d.left.setMinimumWidth(142)
    nav = QVBoxLayout(d.left)
    nav.setContentsMargins(0, 0, 0, 0)
    nav.setSpacing(5)
    nav.addWidget(label('门店范围'))
    d.stores = QComboBox()
    d.stores.setMinimumContentsLength(8)
    d.stores.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    d.stores.addItem('全部所选门店', '')
    for store in d.codes:
        d.stores.addItem(d.results[store]['store_name'], store)
    nav.addLayout(scope_navigation(d.stores, d.left))
    d.nav_store = compact_label('', muted=True)
    nav.addWidget(d.nav_store)
    d.warehouses = QComboBox()
    d.warehouses.addItem('全部供货仓', '')
    for warehouse in d.model.warehouses:
        d.warehouses.addItem(warehouse, warehouse)
    nav.addWidget(d.warehouses)
    d.quick_list = Groups(GROUP_SECTIONS, GROUPS, prefs, d, help_for=GROUP_HELP,
                          pinned=('review_scope', 'all', CONSUMABLES, 'execution_blocked', 'business_review'))
    groups_header = QHBoxLayout()
    groups_header.addWidget(label('快捷分组'))
    groups_header.addStretch()
    groups_header.addWidget(group_visibility_control(d.quick_list))
    nav.addLayout(groups_header)
    d.quick_items = d.quick_list.items
    d.quick_list.select(d.start_group)
    nav.addWidget(d.quick_list, 1)
    d.splitter.addWidget(d.left)

    center = QWidget()
    center.setMinimumWidth(315)
    work = QVBoxLayout(center)
    work.setContentsMargins(0, 0, 0, 0)
    work.setSpacing(4)
    search_line = QHBoxLayout()
    d.search = product_search()
    search_line.addWidget(d.search, 1)
    d.column_view = QComboBox()
    d.column_view.setAccessibleName('字段视图')
    d.column_view.addItems(VIEWS.keys())
    d.column_view.setCurrentText(prefs.get('view', '常规补货'))
    d.field_button, d.field_menu = menu_button('字段', d)
    search_line.addWidget(d.column_view)
    search_line.addWidget(d.field_button)
    d.business_btn = button('高级筛选', d.edit_business_filters)
    search_line.addWidget(d.business_btn)
    search_line.addWidget(button('重置', d.reset_filters))
    work.addLayout(search_line)

    selection = QHBoxLayout()
    d.selection_status = compact_label('已勾选 0', muted=True)
    selection.addWidget(d.selection_status, 2)
    d.business_summary = compact_label('', muted=True)
    selection.addWidget(d.business_summary, 2)
    d.selection_scope = QComboBox()
    d.selection_scope.setAccessibleName('批量操作范围')
    d.selection_scope.addItems(['当前可见勾选', '全部勾选（含筛选外）'])
    selection.addWidget(d.selection_scope)
    d.table_host=center
    d.batch_row=QBoxLayout(QBoxLayout.Direction.TopToBottom)
    d.batch_row.addLayout(selection)
    actions = QHBoxLayout()
    d.select_btn = button('勾选当前筛选', lambda: d.check_visible(True))
    d.clear_btn = button('清空勾选', d.clear_checks)
    d.bulk_btn = button('批量调整', d.bulk, True)
    d.restore_btn = button('恢复自动量', d.restore)
    d.use_listing = button('按清单补足', d.choose_list)
    d.use_listing.setToolTip('为本工作台选定的门店匹配铺货清单。')
    for widget in (d.select_btn, d.clear_btn, d.use_listing, d.bulk_btn, d.restore_btn):
        actions.addWidget(widget)
        widget.setVisible(d.editable)
    actions.addStretch()
    d.batch_row.addLayout(actions)
    work.addLayout(d.batch_row)
    d.table = FrozenTable(d.display, prefs, center, read_only=not d.editable)
    d.table.setObjectName('finalDecisionProducts')
    def toggle_filter_column(index):
        if index in BASE_COLUMNS:
            return False
        name=d.column_view.currentText()
        columns=d.layout_preferences.setdefault('columns',{}).setdefault(name,{})
        columns[str(index)]=d.table.isColumnHidden(index)
        apply_columns(d)
        return True
    d.table.joined_column_toggle=toggle_filter_column
    d.table.setItemDelegateForColumn(9, delegate(d.table))
    work.addWidget(d.table, 1)
    if d.display is not d.proxy:
        d.display.sort_enabled = True
        pages = QHBoxLayout()
        note = compact_label('', muted=True)
        previous = button('上一页', lambda: d.change_page(-1))
        following = button('下一页', lambda: d.change_page(1))
        previous.setObjectName('finalPrevious')
        following.setObjectName('finalNext')
        pages.addWidget(note, 1)
        pages.addWidget(previous)
        pages.addWidget(following)
        work.addLayout(pages)

        def refresh_page():
            model = d.display
            start = model.page*model.size
            ending = start + model.rowCount()
            note.setText(f'第 {model.page+1} / {model.pages} 页 · 当前页 {start+1 if ending else 0:,}–{ending:,} 条')
            previous.setEnabled(model.page > 0)
            following.setEnabled(model.page+1 < model.pages)
        d.display.changed.connect(refresh_page)
    d.splitter.addWidget(center)

    d.right = QWidget()
    d.right.setMinimumWidth(160)
    detail = QVBoxLayout(d.right)
    detail.setContentsMargins(0, 0, 0, 0)
    detail.setSpacing(5)
    detail.addWidget(label('商品决策详情'))
    d.detail_text = QTextBrowser()
    d.detail_text.setOpenLinks(False)
    d.detail_text.setMinimumWidth(100)
    d.detail_text.setAccessibleName('商品决策详情')
    detail.addWidget(d.detail_text, 1)
    def frozen_details():
        from strategy_plan_ui import show_frozen
        idx=d.current_product_index()
        if idx.isValid():show_frozen(d,d.model.entries[idx.row()])
    d.strategy_trace=button('查本批策略依据',frozen_details)
    detail.addWidget(d.strategy_trace)
    d.restore_current_btn = button('恢复此款自动量', d.restore_current)
    d.restore_current_btn.setEnabled(False)
    d.restore_current_btn.setVisible(d.editable)
    detail.addWidget(d.restore_current_btn)
    d.splitter.addWidget(d.right)
    d.splitter.setStretchFactor(0, 0)
    d.splitter.setStretchFactor(1, 1)
    d.splitter.setStretchFactor(2, 0)

    d.review_panel = QWidget()
    review_area = QVBoxLayout(d.review_panel)
    review_area.setContentsMargins(0, 0, 0, 0)
    review_area.setSpacing(3)
    line = QHBoxLayout()
    d.confirm_all = QCheckBox('确认本次全部例外')
    line.addWidget(d.confirm_all)
    line.addStretch()
    line.addWidget(button('查看选中风险全文', lambda: full_row(d.review)))
    review_area.addLayout(line)
    d.review = QTableWidget(0, 4)
    d.review.setHorizontalHeaderLabels(['确认', '门店 / 商品', '约束类型', '内容'])
    d.review.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    d.review.setMaximumHeight(126)
    d.review.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
    review_area.addWidget(d.review)
    body.addWidget(d.review_panel)
    d.review_panel.hide()
    d.setup_async(body)
    d.message.setWordWrap(False)
    d.message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    d.metrics = compact_label('', muted=True)
    root.addWidget(d.metrics)

    bottom = QHBoxLayout()
    d.state_label = compact_label()
    d.state_label.setStyleSheet('color:#176C63;font-weight:600;')
    bottom.addWidget(d.state_label, 1)
    d.review_toggle = toggle('风险明细', False)
    d.review_toggle.hide()
    d.review_toggle.toggled.connect(d.review_panel.setVisible)
    bottom.addWidget(d.review_toggle)
    bottom.addWidget(button('返回原作业', d.reject))
    exports, export_menu = menu_button('导出内部明细', d)
    export_menu.addAction('导出当前门店全部工作商品', lambda: d.export_internal(False))
    export_menu.addAction('导出当前门店筛选内商品', lambda: d.export_internal(True))
    bottom.addWidget(exports)
    d.commit_controls = QWidget()
    commit_buttons = QHBoxLayout(d.commit_controls)
    commit_buttons.setContentsMargins(0, 0, 0, 0)
    d.draft_btn = button('保存待核对草稿', d.keep_draft)
    d.preview_btn = button('核对修改与预算', d.preview)
    d.apply_btn = button('应用最终数量', d.apply, True)
    d.apply_btn.setEnabled(False)
    d.apply_btn.setToolTip('请先核对修改与预算。若有例外，处理后再应用本批最终数量。')
    for widget in (d.draft_btn, d.preview_btn, d.apply_btn):
        commit_buttons.addWidget(widget)
    bottom.addWidget(d.commit_controls)
    d.commit_controls.setVisible(d.editable)
    root.addLayout(bottom)

    d.money_dialog = QDialog(d)
    d.money_dialog.setWindowTitle('门店经营汇总')
    money_layout = QVBoxLayout(d.money_dialog)
    d.budget_note = label('')
    d.budget_note.setToolTip('整店汇总覆盖所有仓；同一商品可以同时计入人工改量和新品。')
    money_layout.addWidget(d.budget_note)
    d.money_grain = label('', 'muted')
    money_layout.addWidget(d.money_grain)
    d.money_table = QTableWidget(0, 7)
    d.money_table.setHorizontalHeaderLabels(['门店', '拟签发金额', '人工改量金额', '较自动增减', '新品金额', '新品较自动增减', '预算余 / 超'])
    d.money_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    d.money_table.setAlternatingRowColors(True)
    money_layout.addWidget(d.money_table, 1)
    money_layout.addWidget(button('返回工作台', d.money_dialog.accept))
    install(d.review)
    d.review.setColumnWidth(0,70)
    d.review.setColumnWidth(1,174)
    d.review.setColumnWidth(2,145)
    d.review.horizontalHeader().setStretchLastSection(True)
    install(d.money_table)
    fit_window(d.money_dialog, 1060, 530)

    def panels():
        d.left.setVisible(d.left_toggle.isChecked())
        d.right.setVisible(d.right_toggle.isChecked())
        sizes = prefs.get('panels', [])
        width = d.splitter.width()
        default = [int(width * .16), int(width * .64), int(width * .20)]
        d.splitter.setSizes(sizes if len(sizes) == 3 else default)
        if d.right.isVisible():
            d.refresh_detail()
    def splitter_moved(*_):
        widths = d.splitter.sizes()
        saved = prefs.get('panels', [200, 780, 245])
        prefs['panels'] = [current or previous for current, previous in zip(widths, saved)]
    def toggle_pane(side,other,on):
        if d.width()>=1170:
            prefs[side]=on
        elif on:
            with QSignalBlocker(other): other.setChecked(False)
        panels()
    d.refresh_panes=panels
    d.left_toggle.toggled.connect(lambda on:toggle_pane('left',d.right_toggle,on))
    d.right_toggle.toggled.connect(lambda on:toggle_pane('right',d.left_toggle,on))
    d.splitter.splitterMoved.connect(splitter_moved)
    fit_window(d, 1510, 875)
    d.left.setVisible(d.left_toggle.isChecked())
    d.right.setVisible(d.right_toggle.isChecked())
    d._room=Room(d)
    QTimer.singleShot(0, d, panels)
    d.finished.connect(lambda *_: save_layout(d))


def save_layout(dialog):
    from display_settings import save
    try:
        save()
    except OSError:
        pass


def apply_columns(dialog):
    name = dialog.column_view.currentText()
    prefs = dialog.layout_preferences
    prefs['view'] = name
    custom = prefs.get('columns', {}).get(name, {})
    shown = (set(VIEWS[name]) | BASE_COLUMNS)
    if name == '库存数量' and len(dialog.results) == 1:
        shown.discard(1)  # The sole store is already identified in the inspector.
    for col in range(dialog.model.columnCount()):
        dialog.table.setColumnHidden(col, not custom.get(str(col), col in shown))
    dialog.table.update_frozen()


def field_menu(dialog):
    menu = dialog.field_menu
    menu.clear()
    freeze = menu.addAction('冻结勾选与商品名称')
    freeze.setCheckable(True)
    freeze.setChecked(dialog.table.freeze)
    freeze.toggled.connect(dialog.table.set_freeze)
    menu.addAction('恢复本视图默认字段', dialog.reset_columns)
    menu.addSeparator()
    for col in range(dialog.model.columnCount()):
        if col in BASE_COLUMNS:
            continue
        title = dialog.model.headerData(col, Qt.Orientation.Horizontal)
        action = menu.addAction(title)
        action.setCheckable(True)
        action.setChecked(not dialog.table.isColumnHidden(col))
        action.toggled.connect(lambda show, column=col: dialog.toggle_column(column, show))


def detail_html(model, index):
    import business_presenter
    import result_semantics as sem
    store, row = model.entries[index]
    basis, choice = model.basis[index], model.decision_at(index)
    def text(value):
        return escape(number_text(value) if value is not None else '待核')
    def section(title, fields):
        prefix = f'<h4 style="color:#176C63;margin:10px 0 4px">{title}</h4>'
        lines = (f'<span style="color:#60777D">{name}</span>　{text(value)}<br>' for name, value in fields)
        return prefix + ''.join(lines)
    import daily_exclusions as exclusions
    body = f'<b>{text(row.get("D"))}</b>'
    view=model.money.views[model.key(index)]
    if view.get('_daily_policy') or view.get('_preissue'):
        from normal_exports import visible_decision
        from daily_policy import note
        reason=visible_decision(view)
        fields=[('拟签发依据',reason)]
        if view.get('_daily_policy') and reason!=note(view):
            fields.append(('本次政策贡献',note(view)))
        body+=section('本次决策理由', fields)
    if row.get('_business_pool'):
        from business_pool import detail
        body += section('经营资格与保障', detail(row))
    if 'excluded' in choice.flags:
        body += section('作业排除', (('原因', model.risk_text(index)),))
    if CONSUMABLES in choice.flags:
        return body + section('门店耗材', (
            ('操作入口', CONSUMABLE_REASON),
            ('门店 / 供货仓', f'{model.results[store]["store_name"]} / {row.get("AU") or "待核"}'),
            ('编码', row.get('E')), ('条码', row.get('F')), ('类目', CATEGORY),
            ('仓可供', warehouse_available(row)), ('箱规 / 单位', model.column_value(index, 7)),
        ))
    body += section('商品信息', (
        ('门店 / 供货仓', f'{model.results[store]["store_name"]} / {row.get("AU") or "待核"}'),
        ('编码', row.get('E')), ('条码', row.get('F')), ('类目', row.get('_category')),
        ('商品标签', exclusions.tag_text(exclusions.tags(row))),
        ('必采状态', model.column_value(index, 29)), ('基本售价（元）', row.get('V')),
        ('箱规 / 单位', model.column_value(index, 7)),
    ))
    body += section('需求与库存', (
        ('周销 / 月销', f'{text(row.get("I"))} / {text(row.get("J"))}'), ('有效日均需求', basis.daily),
        ('可用 / 在途', f'{number_text(basis.available)} / {number_text(basis.inbound)}'),
        ('计算时归属仓可供', warehouse_available(row)),
        ('补前深度（天）', model.column_value(index, 21)), ('模型保护期（天）', basis.target),
    ))
    quantities = (('库存目标量', basis.inventory_target), ('补后净持有量', choice.supply.position),
                  ('补后缺口量', gap_text(choice.stock_shortage)))
    if choice.supply.text:
        body += section('缺货归因', (('本轮判断', choice.supply.text),
            *quantities,
            ('核对口径', '可用库存保留负数，加全部在途和拟签发量。到货时间需另行核实。')))
    original = model.money.rows[model.key(index)]
    body += section('模型决策', (('自动安排', model.automatic(index)), ('首要依据', sem.explanation(original) or '未留存'),
                                   ('净需求', original.get('AQ')), ('取整前保护目标', sem.pre_round_target(original))))
    if row.get('_product_holding') or row.get('_product_limit'):
        facts = [(title, amount+' '+unit) for title, amount, unit, _ in product_evidence(row)]
        if row.get('_product_holding'):
            facts.append(('本次保障结论', model.column_value(index, LIMIT_START-1) or '目标已覆盖'))
        if row.get('_product_limit'):
            facts.extend((('本次拟签发后的库存位置',model.column_value(index,LIMIT_FIELDS[-2])),
                          ('本次上限结论',model.column_value(index,LIMIT_FIELDS[-1]) or '在有效范围内')))
            proof = manual_excess(row,model.qty(index))
            if proof and not proof['problem']:
                facts.append(('人工上限例外明细',exception_text(proof)))
        if row.get('_strategy_origin'):
            facts.insert(0,('本批归属',row['_strategy_origin']['text']))
        body += section('商品经营策略', facts)
    body += section('人工调整', (
        ('拟签发数量', model.qty(index)), ('较自动差额', model.column_value(index, 10)),
        ('原因', model.edit_for(index).get('reason') or '—'),
    ))
    body += section('调整结果', (
        *(() if choice.supply.text else quantities),
        ('补后深度（天）', model.column_value(index, 15)), ('拟签发货值（元）', choice.amount),
        ('资金变化（元）', model.column_value(index, 27)), ('风险与提示', model.risk_text(index) or '—'),
        ('预算约束', business_presenter.value_text(model.results[store]['budget'].get('limit'), 'budget')),
    ))
    parameter_lines = business_presenter.parameter_rows(model.results[store], original)
    body += section('本次生效参数', ((key, ' '.join(filter(None, (str(value), unit)))) for key, value, unit, _ in parameter_lines))
    return body
