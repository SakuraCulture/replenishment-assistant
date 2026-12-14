"""Order filters share a small visible toolbar and an on-demand advanced form."""
from datetime import date, timedelta

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFormLayout, QVBoxLayout, QWidget

from daily_desk import row
from fulfillment_data import GROUPS, SORTS
from fulfillment_widgets import compact_query, date_caption, date_edit, read_dates
from ui_controls import button, label
import work_repository as wr


class OrderQuery(QWidget):
    def __init__(self, owner):
        super().__init__()
        from fulfillment_layout import menus
        self.owner, self.page = owner, owner.page
        page = self.page
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        bar = QWidget()
        compact_query(bar, page.search)
        self.dates = menus('日期范围', [
            ('今日订单', lambda: self.set_dates(wr.today(), wr.today())),
            ('最近业务日期', page.latest_day),
            ('最近 7 天', lambda: self.set_dates((date.fromisoformat(wr.today()) - timedelta(days=6)).isoformat(), wr.today())),
            ('不限日期', lambda: self.set_dates('', '')),
            ('自定义日期', self.advanced),
        ])
        self.sort = QComboBox(self)
        for key, caption in SORTS.items():
            self.sort.addItem(caption, key)
        self.sort.hide()
        self.sort.currentIndexChanged.connect(lambda _: page.query(reuse=True))
        page.search.setPlaceholderText('门店／补货单号／聚水潭线上或内部号／采购单号')
        page.search.setToolTip('聚水潭线上单号、页面待核内部号请粘贴完整号码。查旧单请切到已结束订单 → 全部历史订单，核对日期和本批范围。')
        quick = button('全部未完成', self.unfinished) if page.view != 'history' else None
        self.unfinished_shortcut = quick
        search = owner.buttons['查询']
        dates = (self.dates, quick) if quick is not None else (self.dates,)
        controls = row(*dates, page.warehouse_filter, page.order_kind, page.search,
                       button('高级筛选', self.advanced), search, spacing=5)
        controls.setStretch(controls.indexOf(page.search), 1)
        bar.setLayout(controls)
        outer.addWidget(bar)
        self.chips = QWidget()
        self.tokens = row()
        self.chips.setLayout(self.tokens)
        outer.addWidget(self.chips)
        self.chips.hide()

    def set_dates(self, start, end):
        self.page.start.setText(start)
        self.page.end.setText(end)
        self.page.query(reuse=True)

    def unfinished(self):
        if self.page.stage:
            self.owner.desk.open_home(None, unfinished=True)
        else:
            self.page.all_pending()

    def advanced(self):
        page = self.page
        dialog = QDialog(page)
        dialog.setWindowTitle('高级筛选')
        box = QVBoxLayout(dialog)
        form = QFormLayout()
        start, end = date_edit(page.start.text(), '起始 YYYY-MM-DD'), date_edit(page.end.text(), '截止 YYYY-MM-DD')
        form.addRow('业务日期范围', row(start, label('～'), end))
        # Stage progress has one visible source of truth. "本环节全部" must
        # not be intersected with a hidden, still-active "全部待办" group.
        scope = None
        live = [('排序', self.sort, 0)]
        if page.stage and page.view in GROUPS:
            scope = QComboBox()
            scope.setObjectName('stageScope')
            for key, caption in GROUPS[page.view]:
                scope.addItem(caption, key)
            scope.setCurrentIndex(scope.findData(self.owner.group_key()))
            form.addRow('当前环节筛选', scope)
            if page.status.currentIndex()!=self.default_status():
                # Older preferences can contain a second active filter. Keep
                # it visible and removable without silently widening a query.
                live.insert(0, ('额外进度条件', page.status, self.default_status()))
        else:
            live.insert(0, ('进度', page.status, self.default_status()))
        if page.generation_filter is not None:
            live.append(('聚水潭生成状态', page.generation_filter, 0))
        choices = []
        for caption, original, default in live:
            field = QComboBox()
            for i in range(original.count()):
                field.addItem(original.itemText(i), original.itemData(i))
            field.setCurrentIndex(original.currentIndex())
            form.addRow(caption, field)
            choices.append((original, field, default))
        box.addLayout(form)
        error = label('', 'consoleNote')
        box.addWidget(error)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.button(QDialogButtonBox.StandardButton.Ok).setText('应用')
        actions.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        def reset():
            start.clear()
            end.clear()
            if scope is not None:
                scope.setCurrentIndex(scope.findData('all'))
            for _, field, default in choices:
                field.setCurrentIndex(default)
        actions.addButton('清空高级条件', QDialogButtonBox.ButtonRole.ResetRole).clicked.connect(reset)
        box.addWidget(actions)
        actions.rejected.connect(dialog.reject)

        def accept():
            try:
                first, last = read_dates(start.text(), end.text())
            except ValueError:
                error.setText('请输入有效日期，起始日期应早于或等于截止日期。')
                return
            for original, copy, _ in choices:
                with QSignalBlocker(original):
                    original.setCurrentIndex(copy.currentIndex())
            if scope is not None:
                self.owner.choose_group(scope.currentData())
            dialog.accept()
            self.set_dates(first, last)

        actions.accepted.connect(accept)
        dialog.exec()
        dialog.deleteLater()

    def default_status(self):
        return self.page.status.findText('本环节全部') if self.page.stage else 0

    def refresh(self):
        page = self.page
        start, end = page.start.text().strip(), page.end.text().strip()
        self.dates.setText(date_caption(start, end))
        self.dates.setToolTip('业务日期 ' + (start or '不限起日') + ' 至 ' + (end or '不限止日'))
        while self.tokens.count():
            item = self.tokens.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        criteria = []
        for control, default in ((page.status, self.default_status()), (self.sort, 0), (page.generation_filter, 0)):
            redundant = control is page.status and page.view is None and self.owner.group_key() == 'unfinished' and page.status.currentText() == '全部未完成'
            if control is not None and control.currentIndex() != default and not redundant:
                criteria.append((control.currentText(), lambda c=control, ix=default: c.setCurrentIndex(ix)))
        if page.fixed_scope is not None:
            criteria.append((f'限定 {len(page.fixed_scope)} 张仓单', page.release_scope))
        for caption, action in criteria:
            control = button(caption + '  ×', action)
            control.setObjectName('fulfillmentChip')
            self.tokens.addWidget(control)
        self.tokens.addStretch(1)
        self.chips.setVisible(bool(criteria))

    def restore(self):
        page, owner = self.page, self.owner
        queries = owner.desk.pref.get('queries', {})
        saved = queries.get(owner.key, {}) if isinstance(queries, dict) else {}
        if not isinstance(saved, dict):
            saved = {}
        try:
            start, end = read_dates(str(saved.get('start') or ''), str(saved.get('end') or ''))
        except ValueError:
            start = end = ''
        page.start.setText(start)
        page.end.setText(end)
        default = 'unfinished' if page.view is None else GROUPS[page.view][0][0]
        owner.choose_group(saved.get('group', default))
        controls = [(page.status, 'status', False), (page.warehouse_filter, 'warehouse', False),
                    (page.order_kind, 'kind', True), (self.sort, 'sort', True)]
        if page.generation_filter is not None:
            controls.append((page.generation_filter, 'generation', True))
        for control, key, use_data in controls:
            if key not in saved:
                continue
            index = control.findData(saved[key]) if use_data else control.findText(saved[key])
            if index >= 0:
                with QSignalBlocker(control):
                    control.setCurrentIndex(index)
        search = saved.get('search')
        if isinstance(search, str):
            page.search.setText(search)
        self.refresh()

    def remember(self):
        page, owner = self.page, self.owner
        if page.fixed_scope is not None:
            return
        saved = owner.desk.pref.get('queries')
        if not isinstance(saved, dict):
            saved = owner.desk.pref['queries'] = {}
        current = dict(start=page.start.text().strip(), end=page.end.text().strip(), search=page.search.text(),
                       warehouse=page.warehouse_filter.currentText(), kind=page.order_kind.currentData(),
                       status=page.status.currentText(), group=owner.group_key(), sort=self.sort.currentData())
        if page.generation_filter is not None:
            current['generation'] = page.generation_filter.currentData()
        if saved.get(owner.key) != current:
            saved[owner.key] = current
            owner.desk.save_timer.start()
