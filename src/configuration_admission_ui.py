"""Main-window entry to the established qualification and refusal workspaces."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QHBoxLayout, QListWidget, QPushButton, QSplitter, QVBoxLayout, QWidget

from admission_overview_ui import Overview
from supply_exception_ui import SupplyPage
from configuration_history_ui import EventPage
from configuration_ui import Summary, Tabs, heading, panel, preferences, remember
from daily_desk import menu_button
from fulfillment_widgets import Metrics
from ui_controls import button, label


class AdmissionPage(QWidget):
    configuration_route = 'admission'

    def __init__(self, host):
        super().__init__(host)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        heading(layout, '商品准入管理', (button('刷新', self.entered),))
        self.tabs = Tabs(self, (
            ('二类医疗资质', lambda: AdmissionList(self, host, 'qualification')),
            ('门店拒收清单', lambda: AdmissionList(self, host, 'refusals')),
            ('变更记录', lambda: EventPage(self, host.work_repository.path, 'admission')),
            ('分仓禁供', lambda: SupplyPage(self, host)),
        ))
        layout.addWidget(self.tabs, 1)

    def entered(self):
        self.tabs.entered()


class AdmissionList(Overview):
    def __init__(self, parent, host, kind):
        super().__init__(parent, host, kind)
        self.setWindowFlags(Qt.WindowType.Widget)
        layout = self.layout()
        for index in (0, 1):
            layout.itemAt(index).widget().hide()
        self.summary.hide()
        self.captions = ('有效','待核验','无资质','已到期') if kind == 'qualification' else ('拒收中','已解除','已到期')
        self.metrics = Metrics(self.captions, '本机门店准入现状')
        layout.insertWidget(3, self.metrics)

        columns = QSplitter(Qt.Orientation.Horizontal)
        columns.setChildrenCollapsible(False)
        groups, group_layout = panel((6, 7, 6, 6))
        group_layout.addWidget(label('状态分组', 'consoleHeading'))
        self.groups = QListWidget()
        self.groups.setObjectName('fulfillmentGroups')
        self.groups.addItems([self.state.itemText(n) for n in range(self.state.count())])
        self.groups.setCurrentRow(self.state.currentIndex())
        self.groups.currentRowChanged.connect(self.state.setCurrentIndex)
        self.state.currentIndexChanged.connect(self.groups.setCurrentRow)
        group_layout.addWidget(self.groups)
        groups.setMinimumWidth(100)
        columns.addWidget(groups)
        index = layout.indexOf(self.table)
        layout.removeWidget(self.table)
        columns.addWidget(self.table)
        self.table.setMinimumWidth(210)
        self.detail = Summary(self.details, '查看准入详情')
        columns.addWidget(self.detail)
        columns.setStretchFactor(1, 1)
        self.split = columns
        self.pref = preferences('admission-' + kind)
        sizes = self.pref.get('sizes')
        columns.setSizes(sizes if isinstance(sizes, list) and len(sizes) == 3 else [148, 700, 260])
        self.save_layout = QTimer(self)
        self.save_layout.setSingleShot(True)
        self.save_layout.setInterval(360)
        self.save_layout.timeout.connect(remember)
        columns.splitterMoved.connect(self.remember_sizes)
        layout.insertWidget(index, columns, 1)

        for row in [layout.itemAt(i).layout() for i in range(layout.count())]:
            if not isinstance(row, QHBoxLayout):
                continue
            controls = [row.itemAt(i).widget() for i in range(row.count())]
            commands = [control for control in controls if isinstance(control, QPushButton)]
            if any(control is self.edit_btn for control in commands):
                self.compact_actions(row, commands, (self.edit_btn,), '资料工具')
            elif kind == 'refusals' and any(control is self.delete_btn for control in commands):
                self.compact_actions(row, commands, (self.edit_checked_btn,), '批量操作')

        top = QHBoxLayout()
        top.addStretch()
        top.addWidget(button('分组', lambda: self.toggle_panel('groups')))
        top.addWidget(button('详情', lambda: self.toggle_panel('summary')))
        fields = menu_button('字段', [])
        fields.menu().aboutToShow.connect(lambda: self.fields_menu(fields.menu()))
        top.addWidget(fields)
        layout.insertLayout(index, top)
        self.group_panel = groups
        fields_hidden = self.pref.get('hidden_fields', [])
        for column in range(2, self.model.columnCount()):
            self.table.setColumnHidden(column, column in fields_hidden)
        self.table.selectionModel().currentChanged.connect(lambda *_: self.update_summary())
        self.update_summary()

    def compact_actions(self, row, controls, primary, title):
        commands = []
        for control in controls:
            if control in primary:
                continue
            text = control.text() or control.accessibleName()
            row.removeWidget(control)
            control.hide()
            if text != '关闭':
                commands.append((text, control))
        row.addWidget(menu_button(title, commands))

    def entered(self):
        self.reload()

    def fields_menu(self, menu):
        menu.clear()
        for column in range(2, self.model.columnCount()):
            action = menu.addAction(str(self.model.headerData(column, Qt.Orientation.Horizontal)))
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(column))
            action.toggled.connect(lambda checked, col=column: self.set_field(col, checked))

    def set_field(self, column, visible):
        self.table.setColumnHidden(column, not visible)
        self.pref['hidden_fields'] = [i for i in range(2, self.model.columnCount()) if self.table.isColumnHidden(i)]
        self.save_layout.start()

    def remember_sizes(self, *_):
        sizes = self.split.sizes()
        prior = self.pref.get('sizes', [148, 700, 260])
        self.pref['sizes'] = [new or old for new, old in zip(sizes, prior)]
        self.save_layout.start()

    def toggle_panel(self, key):
        widget = self.group_panel if key == 'groups' else self.detail
        show = widget.isHidden()
        self.pref[key] = show
        if show and self.width() < 650:
            self.pref['summary' if key == 'groups' else 'groups'] = False
        self.fit_panels()
        self.save_layout.start()

    def fit_panels(self):
        self.group_panel.setVisible(self.pref.get('groups', self.width() >= 790))
        self.detail.setVisible(self.pref.get('summary', self.width() >= 680))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'group_panel'):
            self.fit_panels()

    def filter(self, *_):
        super().filter(*_)
        if not hasattr(self, 'metrics') or not self.data:
            return
        status = 2 if self.kind == 'qualification' else 6
        rows = self.data[self.kind]
        self.metrics.set({condition: sum(row[status] == condition for row in rows)
                          for condition in self.captions})
        self.update_summary()

    def update_summary(self):
        row = self.selected() if self.data else None
        if not row:
            self.detail.set_details('商品准入摘要', (), False)
            return
        if self.kind == 'qualification':
            fields = [('门店编码', row[0]), ('资质状态', row[2]), ('核验状态', row[3]), ('核验人', row[4]),
                      ('有效截止', row[6]), ('拒收中商品', row[7])]
        else:
            fields = [('门店编码', row[0]), ('商品编码', row[2]), ('商品名称', row[3]),
                      ('拒收原因', row[4]), ('有效截止', row[5]), ('状态', row[6])]
        self.detail.set_details(row[1] or row[0], fields)
