"""Navigation for existing workspace instances and dialogs."""
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QFrame, QScrollArea, QSizePolicy, QStyle, QToolButton, QVBoxLayout, QWidget

import display_settings
from ui_controls import label


GROUPS = (
    ('workspace', '工作台', (
        ('home', '首页总览', '首页'),
    )),
    ('planning', '计划管理', (
        ('daily', '日常补货', '补货出单'),
        ('policy', '政策订单', '政策订单'),
        ('opening', '新店开业', '新店开业'),
        ('material', '物料订单', '物料单'),
        ('plans', '补货计划库', '补货计划库'),
    )),
    ('execution', '执行与经营治理', (
        ('tracking', '订单跟踪', '订单跟踪'),
        ('stockout', '缺货率治理', '缺货率'),
        ('analytics', '经营分析与报表', '经营分析与报表'),
        ('decisions', '决策复查', '决策复查'),
    )),
    ('administration', '基础管理', (
        ('stores', '门店档案', '门店档案'),
        ('product-catalog', '商品目录', '商品目录'),
        ('parameters', '补货策略中心', '补货策略中心'),
        ('admission', '商品准入管理', '商品准入管理'),
        ('timed', '定时工作台', '定时工作台'),
    )),
    ('tools', '系统工具', (
        ('ai', 'AI 协助', 'AI 协助'),
        ('playbooks', 'AI 常用业务', 'AI 常用业务'),
        ('ai_tasks', 'AI 任务', 'AI任务'),
        ('exports', '导出设置', '导出设置'),
        ('maintenance', '数据维护', '数据维护'),
        ('configuration-tools', '配置高级维护', '配置高级维护'),
        ('help', '显示与帮助', '显示与帮助'),
    )),
)
SECTION_ROUTES = {0: 'home', 1: 'daily', 2: 'decisions', 4: 'configuration-tools'}


class Sidebar(QFrame):
    def __init__(self, host, entries):
        super().__init__(host)
        self.host = host
        self.setObjectName('supplyPlanNavigation')
        self.active = None
        app = QApplication.instance()
        preferences = getattr(app, 'reading_settings', {}).get('supply_plan_navigation', {})
        if not isinstance(preferences, dict):
            preferences = {}
        self.collapsed = preferences.get('compact') is True
        closed_groups = preferences.get('closed')
        self.closed = set(key for key, _, _ in GROUPS if isinstance(closed_groups, list) and key in closed_groups)
        frame = QVBoxLayout(self)
        frame.setContentsMargins(9, 8, 9, 8)
        frame.setSpacing(5)
        self.brand = label('补货助手', 'section')
        self.collapse = QToolButton()
        self.collapse.setObjectName('consoleCollapse')
        self.collapse.clicked.connect(self.toggle)
        from PySide6.QtWidgets import QHBoxLayout
        header = QHBoxLayout()
        header.addWidget(self.brand, 1)
        header.addWidget(self.collapse)
        frame.addLayout(header)
        self.scroll = scroll = QScrollArea()
        scroll.setObjectName('consoleNavigationScroll')
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        frame.addWidget(scroll, 1)
        content = QWidget()
        scroll.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self.buttons = {}
        self.groups = {}
        for key, title, items in GROUPS:
            heading = QToolButton()
            heading.setObjectName('consoleNavigationGroup')
            heading.setText(title)
            heading.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            heading.setAccessibleName(title)
            heading.clicked.connect(lambda checked=False, k=key: self.toggle_group(k))
            layout.addWidget(heading)
            container = QWidget()
            content_layout = QVBoxLayout(container)
            content_layout.setContentsMargins(0, 0, 0, 4)
            content_layout.setSpacing(2)
            layout.addWidget(container)
            self.groups[key] = heading, container
            for route, title, original in items:
                control = entries[original]
                control.setObjectName('consoleNavigationItem')
                control.setText(title)
                control.setIcon(QIcon())
                control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                control.setProperty('navigationTitle', title)
                control.setToolTip(title)
                control.setAccessibleName(title)
                content_layout.addWidget(control)
                self.buttons[route] = control
        layout.addStretch()
        host.sections.currentChanged.connect(self.mark_current)
        host.tracking_tabs.currentChanged.connect(self.mark_current)
        host.installEventFilter(self)
        self.apply()
        self.mark_current()

    def save(self):
        app = QApplication.instance()
        app.reading_settings['supply_plan_navigation'] = {'compact': self.collapsed, 'closed': sorted(self.closed)}
        try:
            display_settings.save()
        except OSError as exc:
            self.host.statusBar().showMessage('导航偏好暂未保存 · ' + str(exc), 5000)

    def toggle(self):
        self.collapsed = not self.collapsed
        self.apply()
        self.save()

    def toggle_group(self, key):
        self.closed.symmetric_difference_update({key})
        self.apply()
        self.save()

    def eventFilter(self, obj, event):
        if obj is self.host and event.type() == QEvent.Type.Resize:
            self.fit(event.size().width())
        return super().eventFilter(obj, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange) and getattr(self, 'buttons', None):
            QTimer.singleShot(0, self, lambda: self.fit(self.host.width()))

    def fit(self, width):
        margins = self.layout().contentsMargins()
        text_width = max(control.sizeHint().width() for control in self.buttons.values())
        scroll_width = self.scroll.verticalScrollBar().sizeHint().width()
        compact_width = text_width + margins.left() + margins.right() + scroll_width + 1
        expanded_width = max(compact_width, min(232, max(148, round(width * .16))))
        self.setFixedWidth(compact_width if self.collapsed else expanded_width)

    def apply(self):
        self.fit(self.host.width())
        self.brand.setVisible(not self.collapsed)
        title = '展开导航' if self.collapsed else '收起导航'
        self.collapse.setToolTip(title)
        self.collapse.setAccessibleName(title)
        icon = QStyle.StandardPixmap.SP_ArrowRight if self.collapsed else QStyle.StandardPixmap.SP_ArrowLeft
        self.collapse.setIcon(self.style().standardIcon(icon))
        for group, (heading, container) in self.groups.items():
            is_open = group not in self.closed
            heading.setVisible(not self.collapsed)
            heading.setArrowType(Qt.ArrowType.DownArrow if is_open else Qt.ArrowType.RightArrow)
            container.setVisible(self.collapsed or is_open)
        self.mark_current()

    def mark_current(self, *_):
        index = self.host.sections.currentIndex()
        if index == 3:
            route = 'tracking' if self.host.tracking_tabs.currentIndex() == 0 else 'analytics'
        elif index == getattr(self.host.stockout_hub, 'index', None):
            route = 'stockout'
        else:
            route = getattr(self.host.sections.currentWidget(), 'configuration_route', SECTION_ROUTES.get(index))
        if self.active == route:
            return
        for key in (self.active, route):
            if key in self.buttons:
                control = self.buttons[key]
                control.setProperty('current', key == route)
                control.style().unpolish(control)
                control.style().polish(control)
        self.active = route
