"""Native daily-workbench layout shared by the four existing business stages."""
from collections import Counter

from PySide6.QtCore import QObject, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMenu,
    QPushButton, QScrollArea, QSizePolicy, QSplitter, QToolButton, QVBoxLayout, QWidget)

import display_settings
from console_layout import ResponsiveGrid, WorkspaceStack
from ui_controls import button, label


def row(*items, spacing=6):
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for item in items:
        if item is None:
            layout.addStretch(1)
        elif isinstance(item, QHBoxLayout):
            layout.addLayout(item)
        else:
            layout.addWidget(item)
    return layout


def panel(title=None):
    pane = QFrame()
    pane.setObjectName('consolePanel')
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(9, 8, 9, 8)
    layout.setSpacing(6)
    if title:
        layout.addWidget(label(title, 'consoleHeading'))
    return pane, layout


def scroll_pane(widget):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(widget)
    scroll.setMinimumWidth(125)
    return scroll


def take_widgets(layout, target):
    while layout.count():
        item = layout.takeAt(0)
        widget, child = item.widget(), item.layout()
        if widget is not None:
            target.addWidget(widget)
        elif child is not None:
            child.setParent(None)
            target.addLayout(child)


def stash(page):
    body = QWidget(page)
    saved = QVBoxLayout(body)
    saved.setContentsMargins(0, 0, 0, 0)
    take_widgets(page.layout(), saved)
    body.hide()
    page.layout().setSpacing(6)
    return body


def menu_button(text, controls):
    b = QToolButton()
    b.setText(text)
    b.setObjectName('dailyMenu')
    b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    menu = QMenu(b)
    b.setMenu(menu)
    bound = []
    for title, action in controls:
        if title is None:
            menu.addSeparator()
        elif isinstance(action, QPushButton):
            a = menu.addAction(title, action.click)
            bound.append((a, action))
        else:
            menu.addAction(title, action)
    menu.aboutToShow.connect(lambda: [a.setEnabled(b.isEnabled()) for a, b in bound])
    return b


class Brief(QLabel):
    """Single-line summary with the complete original text on hover."""
    def __init__(self, text=''):
        super().__init__()
        self.setObjectName('consoleNote')
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.original = ''
        self.update_text(text)

    def update_text(self, text):
        if text != self.original:
            self.original = text
            self.setToolTip(text)
        display = ' '.join(text.splitlines())
        self.setText(self.fontMetrics().elidedText(display, Qt.TextElideMode.ElideRight, max(1, self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_text(self.original)


class Indicators(QWidget):
    def __init__(self, names, *, columns=None):
        super().__init__()
        self.values = {}
        cards = []
        for name in names:
            card, content = panel()
            content.setContentsMargins(8, 5, 8, 5)
            content.setSpacing(0)
            caption = label(name, 'consoleCardCaption')
            content.addWidget(caption)
            value = label('—', 'dailyNumber')
            content.addWidget(value)
            self.values[name] = value
            cards.append(card)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(ResponsiveGrid(cards, columns or len(cards), 100, spacing=6))

    def set(self, values):
        for name, value in values.items():
            if name in self.values:
                self.values[name].setText(str(value))


class Sections(QWidget):
    def __init__(self, owner, key, middle, *, left=None, right=None, sizes=None, right_show_width=920):
        super().__init__()
        self.owner, self.key = owner, key
        self.setObjectName('dailySections' + key)
        prefer = owner.pref.get(key, {})
        saved = prefer if isinstance(prefer, dict) else {}
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.panes, self.buttons = {}, {}
        self.right_auto = saved.get("right_auto", "hidden" not in saved)
        self.right_show_width = right_show_width
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        if left:
            self.add('left', left)
        self.split.addWidget(middle)
        self.split.setStretchFactor(self.split.indexOf(middle), 1)
        if right:
            self.add('right', right)
        layout.addWidget(self.split, 1)
        self.widths = saved.get('sizes')
        if not isinstance(self.widths, list) or len(self.widths) != self.split.count() or not all(
                type(s) is int and s >= 0 for s in self.widths):
            self.widths = sizes or [180, 600, 280][:self.split.count()]
        self.split.setSizes(self.widths)
        for side, widget in self.panes.items():
            if side in (saved.get('hidden') or []):
                widget.hide()
        self.split.splitterMoved.connect(lambda *_: self.changed())

    def add(self, side, widget):
        scroll = scroll_pane(widget)
        self.panes[side] = scroll
        self.split.addWidget(scroll)

    def controls(self):
        buttons = []
        for key, text in (('left', '分组'), ('right', '详情')):
            if key in self.panes:
                target = self.panes[key]
                b = QToolButton()
                b.setObjectName('dailyMenu')
                b.setText(text)
                b.setToolTip('展开或收起' + text)
                b.setCheckable(True)
                b.setChecked(not target.isHidden())
                b.toggled.connect(lambda visible, w=target: self.toggle(w, visible))
                self.buttons[key] = b
                buttons.append(b)
        return buttons

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.right_auto or 'right' not in self.panes:
            return
        side = self.panes['right']
        show = event.size().width() >= self.right_show_width
        if side.isHidden() == show:
            side.setVisible(show)
            if show:
                self.split.setSizes(self.widths)
            control = self.buttons.get('right')
            if control is not None:
                with QSignalBlocker(control):
                    control.setChecked(show)

    def toggle(self, widget, visible):
        if widget is self.panes.get('right'):
            self.right_auto = False
        if not visible and all(not pane.isHidden() for pane in self.panes.values()):
            self.widths = self.split.sizes()
        widget.setVisible(visible)
        if visible:
            self.split.setSizes(self.widths)
        self.changed()

    def changed(self):
        if all(not pane.isHidden() for pane in self.panes.values()):
            self.widths = self.split.sizes()
        hidden = [key for key, pane in self.panes.items()
                  if pane.isHidden() and (key!='right' or not self.right_auto)]
        self.owner.pref[self.key] = {'sizes': list(self.widths), 'hidden': hidden,
                                     'right_auto': self.right_auto}
        self.owner.save_timer.start()


class DailyDesk(QObject):
    """Layout only. Existing host owns acceptance, calculation, editing and signing."""

    def __init__(self, host, work):
        super().__init__(host)
        self.host = host
        self.work = work
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(400)
        self.save_timer.timeout.connect(self.save_preferences)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.setInterval(25)
        self.refresh_timer.timeout.connect(self.refresh)
        self.hidden_stage_content = []
        self.make_shell()
        from daily_prepare import Preparation
        from daily_store_page import StoresPage
        from daily_execution import RunPage
        from daily_review import ReviewPage
        self.prepare = Preparation(self)
        self.stores = StoresPage(self)
        self.execution = RunPage(self)
        self.review = ReviewPage(self)
        self.status_timer = QTimer(self)
        self.status_timer.setInterval(300)
        self.status_timer.timeout.connect(self.refresh_visible)
        self.status_timer.start()
        host.pages.currentChanged.connect(self.stage_changed)
        host.sales.changed.connect(self.schedule)
        self.install_footer()
        self.stage_changed(host.pages.currentIndex())

    @property
    def pref(self):
        settings = QApplication.instance().reading_settings
        value = settings.get('daily_workbench')
        if not isinstance(value, dict):
            value = settings['daily_workbench'] = {}
        return value

    def make_shell(self):
        h = self.host
        layout = self.work.layout()
        layout.setContentsMargins(12, 8, 12, 7)
        layout.setSpacing(7)
        self.original_header = QWidget(self.work)
        self.original_header.hide()
        # Original header and file-operation status row remain the signal targets.
        h.work_header.hide()
        h.job_label.hide()
        h.status.hide()
        h.progress.hide()
        h.cancel_btn.hide()
        h.version_btn.hide()
        h.history_btn.setText('草稿记录')
        h.save_job_btn.setText('保存草稿')
        controls = [('新建今日草稿', h.new_job_btn), ('结束本批并新建', h.end_batch_btn),
                    ('管理参数方案', h.presets_btn)]
        top = QWidget()
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(2)
        title = label('日常补货工作台', 'consoleTitle')
        title.setStyleSheet('font-size:17pt;')
        title.setWordWrap(False)
        top_layout.addLayout(row(title, None, h.history_btn, h.save_job_btn, menu_button('更多操作', controls)))
        self.batch = Brief()
        top_layout.addWidget(self.batch)
        self.top = top
        for index in reversed(range(layout.count())):
            item = layout.itemAt(index)
            child = item.layout()
            if child is None:
                continue
            widgets = [child.itemAt(i).widget() for i in range(child.count())]
            if any(w in widgets for w in (h.job_label, h.status)):
                layout.takeAt(index)
                keep = QVBoxLayout(QWidget(self.original_header))
                take_widgets(child, keep)
                child.deleteLater()
        layout.insertWidget(0, top)
        help_menu = next((a.menu() for a in h.menuBar().actions() if a.text() == '显示与帮助'), None)
        if help_menu is not None:
            help_menu.addAction('版本信息', h.about)
        for control in h.nav:
            control.setObjectName('dailyStep')
        self.work.setObjectName('dailyWorkbench')
        h.pages.currentChanged.connect(lambda *_:h.update_controls())

    def install_footer(self):
        self.footer = QFrame()
        self.footer.setObjectName('dailyFooter')
        layout = QHBoxLayout(self.footer)
        layout.setContentsMargins(8, 3, 3, 3)
        layout.setSpacing(8)
        self.footer_status = Brief()
        self.actions = WorkspaceStack()
        for page in (self.prepare, self.stores, self.execution, self.review):
            self.actions.addWidget(page.actions)
        self.actions.addWidget(QWidget())
        layout.addWidget(self.footer_status, 1)
        layout.addWidget(self.actions)
        layout.addWidget(self.host.progress)
        layout.addWidget(self.host.cancel_btn)
        self.work.layout().addWidget(self.footer)

    def page(self, original):
        old = stash(original)
        self.hidden_stage_content.append(old)
        return old, original.layout()

    def popup(self, title, content, *, size=(960, 720)):
        saved_parent = content.parentWidget()
        dialog = QDialog(self.host)
        dialog.setWindowTitle(title)
        dialog.resize(*size)
        layout = QVBoxLayout(dialog)
        layout.addWidget(content, 1)
        layout.addWidget(button('关闭', dialog.accept))
        content.show()
        try:
            dialog.exec()
        finally:
            content.hide()
            content.setParent(saved_parent)
            dialog.deleteLater()

    def table_preferences(self, table, key, defaults):
        # Save widths, order and visibility without touching business settings.
        header = table.horizontalHeader()
        headers = self.pref.get('tables')
        if not isinstance(headers, dict):
            headers = self.pref['tables'] = {}
        setting = headers.get(key, {})
        if not isinstance(setting, dict):
            setting = {}
        for index in range(header.count()):
            table.setColumnHidden(index, index not in defaults)
        table.setProperty('readingDensity', True)
        self.refresh_density(table)
        widths = setting.get('widths', {})
        for index in range(header.count()):
            value = widths.get(str(index)) if isinstance(widths, dict) else None
            if type(value) is int and 30 <= value <= 900:
                table.setColumnWidth(index, value)
        positions = setting.get('order')
        if isinstance(positions, list) and all(type(i) is int for i in positions) and sorted(positions) == list(range(header.count())):
            for visual, logical in enumerate(positions):
                header.moveSection(header.visualIndex(logical), visual)
        hidden = setting.get('hidden')
        if isinstance(hidden, list):
            for index in range(header.count()):
                table.setColumnHidden(index, index in hidden)
        remember = lambda *_: self.remember_columns(table,key)
        header.sectionMoved.connect(remember)
        header.sectionResized.connect(remember)
        return remember

    def remember_columns(self, table, key):
        header = table.horizontalHeader()
        self.pref.setdefault('tables', {})[key] = {
            'widths': {str(i): table.columnWidth(i) for i in range(header.count()) if not table.isColumnHidden(i)},
            'order': [header.logicalIndex(i) for i in range(header.count())],
            'hidden': [i for i in range(header.count()) if table.isColumnHidden(i)]}
        self.save_timer.start()

    def column_menu(self, table, key, defaults, *, required=()):
        remember = self.table_preferences(table, key, defaults)
        control = menu_button('字段', [])
        menu = control.menu()
        def items():
            menu.clear()
            for i in range(table.horizontalHeader().count()):
                title = table.model().headerData(i, Qt.Orientation.Horizontal) or '选择'
                action = menu.addAction(str(title))
                action.setCheckable(True)
                action.setChecked(not table.isColumnHidden(i))
                action.setEnabled(i not in required)
                def changed(shown, column=i):
                    table.setColumnHidden(column, not shown)
                    remember()
                action.toggled.connect(changed)
        menu.aboutToShow.connect(items)
        return control

    @staticmethod
    def refresh_density(table):
        density = QApplication.instance().property('reading_density')
        height = {'compact': 27, 'standard': 31, 'roomy': 38}.get(density, 31)
        header = table.verticalHeader()
        if header.defaultSectionSize() != height:
            header.setDefaultSectionSize(height)

    def close(self):
        if self.save_timer.isActive():
            self.save_timer.stop()
            self.save_preferences()
        self.status_timer.stop()
        self.refresh_timer.stop()
        self.review.close()

    def save_preferences(self):
        try:
            display_settings.save()
        except OSError as error:
            self.host.status.setText('工作台显示偏好暂未保存 · ' + str(error))

    def schedule(self, *_):
        self.refresh_timer.start()

    def stage_changed(self, index):
        self.actions.setCurrentIndex(index)
        self.schedule()
        self.refresh_visible()

    def filter_stores(self):
        self.stores.filter_keys()

    def refresh(self):
        h = self.host
        if h.closing:
            return
        self.review.refresh()
        self.prepare.refresh()
        stage = h.pages.currentIndex()
        if stage == 1:
            self.stores.refresh()
        elif stage == 2:
            self.execution.refresh()
        self.refresh_visible()

    def refresh_visible(self):
        h = self.host
        if h.closing or not self.work.isVisible():
            return
        for table in (self.prepare.grid, h.store_table, self.execution.table, self.review.table):
            self.refresh_density(table)
        index = h.pages.currentIndex()
        counts = Counter(s['state'] for s in h.states.values())
        wid = getattr(h, 'active_plan', None)
        batch = wid.get('name', '') if wid else '手动补货'
        loaded = (h.loaded or {}).get('stores', {})
        planned = [x['code'] for x in wid.get('stores', ())] if wid else []
        scope = len(set(loaded).union(planned))
        name_note = f'{scope} 家本批门店' if scope else '门店范围待识别'
        manual_state = '计算执行中' if counts['计算中'] or counts['排队中'] else (
            f'{counts["已完成"]} 家计算完成' if counts['已完成'] else '待计算')
        self.batch.update_text(f'{h.job_label.text()} · {batch} · {name_note} · {manual_state}')
        updates = h.production.updates
        status_for = (
            '检查中' if updates.busy or h.worker and h.input_dirty else
            '有待核' if updates.errors else '待检查' if updates.pending or updates.resume else
            '需重新检查' if h.loaded and h.input_dirty
            else '有待核' if self.prepare.has_issues else '已检查' if h.loaded else
            '待检查' if h.sales.paths else '尚未开始',
            '已配置' if getattr(h, 'ready', False) else '待核' if h.loaded else '尚未开始',
            '正在处理' if counts['计算中'] or counts['排队中'] else '有失败' if counts['计算失败'] else
            '待重算' if counts['待重算'] else
            '部分完成' if counts['已完成'] and counts['已完成'] < scope else
            '已完成' if counts['已完成'] and not counts['已停止'] else '已停止' if counts['已停止'] else '尚未开始',
            '有待核' if self.review.problem_count else '可核对' if counts['已完成'] else '尚未开始',
        )
        for i, (name, status) in enumerate(zip(('数据准备', '门店与参数', '计算执行', '核对与签发'), status_for)):
            b = h.nav[i]
            b.setText(f'{i+1:02d} {name} · {status}')
            b.setToolTip(f'{name} · {status}')
            active = i == index or i == 3 and index == 4
            if b.property('current') != active:
                b.setProperty('current', active)
                b.style().unpolish(b)
                b.style().polish(b)
        summary = [self.prepare.summary, h.selection_note.text(), h.run_note.text(), self.review.summary, '门店商品明细'][index]
        self.footer_status.update_text(' · '.join(filter(None, (summary, h.status.text()))))
        if index == 2:
            self.execution.refresh_clock()