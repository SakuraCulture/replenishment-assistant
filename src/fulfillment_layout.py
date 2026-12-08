"""Native layouts for the order list and its existing business actions."""
from datetime import timedelta
from functools import partial

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHeaderView, QListWidget, QMessageBox,
    QPushButton, QTableWidgetItem, QVBoxLayout, QWidget,
)

from daily_desk import Brief, Indicators, Sections, menu_button, panel, row, stash
from fulfillment_data import GROUPS, SORTS, STAGE_NAMES, compare, display_group, facts
from lifecycle_rules import JST_ORDER
from ui_controls import button, label
from analytics_stage_totals import finite_number
import work_repository as wr


TITLES = {
    None: '履约总览', 'return': '门店回传', 'operations': '运营签发',
    'jst': '库存分配', 'payment': '付款／采购', 'receipt': '收货核对',
}
KIND_NAMES = {'normal_model': '补货单', 'material': '物料单', 'policy': '政策订单', 'opening': '新店开业'}
IDENTITY = [('selected', '选', 40), ('store', '门店', 170), ('warehouse', '仓', 70), ('day', '业务日期', 100)]
LINKS = [('number', '补货单号', 235), ('online', '聚水潭内部单号', 145), ('purchase', '翱象采购单号', 168),
         ('type', '订单类型', 100), ('signed_at', '正式签发时间', 165), ('note', '资料提示', 240)]
COMMON = [('status', '当前进度', 115)]
STAGE_COLUMNS = {
    None: COMMON + [('signed_value', '签发货值', 102), ('attention', '待核', 58), ('waiting', '环节等待', 90)],
    'return': COMMON + [('signed_value', '签发货值', 103), ('return_skus', '回传款次', 88), ('return_qty', '回传数量', 92),
                        ('return_value', '回传货值', 103), ('return_rate', '回传率', 84)],
    'operations': COMMON + [('return_qty', '回传数量', 92), ('ops_qty', '运营数量', 92), ('ops_delta', '数量差额', 92),
                             ('ops_rate', '运营转化率', 98), ('ops_version', '运营版本', 90), ('ops_value', '运营货值', 96)],
    'payment': COMMON + [('generated', '导入单', 90), ('payment_state', '付款资料', 112), ('paid', '实付金额', 102),
                         ('purchase_state', '采购状态', 115)],
    'receipt': COMMON + [('receipt_state', '收货状态', 108), ('purchase_qty', '采购数量', 90), ('receipt_qty', '实收数量', 90),
                         ('receipt_skus', '实收款次', 88), ('receipt_at', '平台收货时间', 150),
                         ('receipt_value', '平台实收入库额', 120)],
}
CARDS = {
    None: ('查询范围', '未完成订单', '涉及门店', '待履约签发货值', '异常待核', '最长环节等待'),
    'return': ('待回传', '有效回传', '正式签发', '门店回传', '回传差额', '回传率'),
    'operations': ('待运营签发', '有效签发', '门店回传', '运营确认', '修正差额', '运营转化率'),
    'payment': ('待生成导入单', '待付款核对', '待确认付款', '待建采购', '采购结果待核', '异常待核'),
    'receipt': ('待收货', '部分收货', '已收齐', '采购数量', '平台实收入库额', '实收数量率'),
}


def text(value):
    return str(value) if value not in (None, '') else '—'


def amount(value):
    return f'{finite_number(value):,.2f}' if finite_number(value) is not None else '—'


def quantity(value):
    n = finite_number(value)
    return format(n.normalize(), 'f') if n is not None else '—'


def currency(value, partial=False):
    return '—' if value is None else '¥' + amount(value) + ('（部分）' if partial else '')


def total_value(value, mode='value'):
    number, known, total, missing_price = value
    if not known:
        return '—'
    partial = '（部分）' if known < total or missing_price else ''
    if mode == 'value':
        return currency(number, bool(partial))
    return quantity(number) + (' 款次' if mode == 'skus' else '') + partial


def paired(rollup, left, right, mode):
    a, b = rollup[left][mode], rollup[right][mode]
    if not a[1] or not b[1] or a[1] != a[2] or b[1] != b[2] or a[3] or b[3]:
        return None, None
    before, after = finite_number(a[0]), finite_number(b[0])
    return after - before, after / before if before else None


def stage_state(head, stage):
    return '有效' if head.get('health', {}).get(stage) else '待重新核对' if head.get('present', {}).get(stage) else '未留存'


def menus(title, controls):
    """Mirror the original button enablement and live scope/count text."""
    control = menu_button(title, [])
    menu = control.menu()

    def populate():
        menu.clear()
        for item in controls:
            if item is None:
                menu.addSeparator()
            elif isinstance(item, QPushButton):
                action = menu.addAction(item.text() or item.toolTip(), item.click)
                action.setEnabled(item.isEnabled())
                action.setToolTip(item.toolTip())
            else:
                caption, execute = item
                menu.addAction(caption, execute)
    menu.aboutToShow.connect(populate)
    return control


def original_buttons(page):
    return {b.text() or b.toolTip(): b for b in page.findChildren(QPushButton)}


def configure_columns(desk, table, key, definitions, default_count):
    header = table.header() if hasattr(table, 'header') else table.horizontalHeader()
    table.setObjectName('fulfillmentTable')
    saved = desk.pref.setdefault('columns', {}).setdefault(key, {})
    widths = saved.get('widths') or {}
    hidden = saved.get('hidden', [])
    required = 2
    for i, (_, _, width) in enumerate(definitions):
        chosen = widths.get(str(i), width)
        table.setColumnWidth(i, chosen if type(chosen) is int and 32 <= chosen <= 920 else width)
        table.setColumnHidden(i, i >= required and (i in hidden if 'hidden' in saved else i >= default_count))
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)

    def remember(*_):
        saved['widths'] = {str(i): table.columnWidth(i) for i in range(len(definitions)) if not table.isColumnHidden(i)}
        saved['hidden'] = [i for i in range(len(definitions)) if table.isColumnHidden(i)]
        desk.save_timer.start()

    control = menu_button('字段', [])
    menu = control.menu()

    def populate():
        menu.clear()
        for i, (_, title, _) in enumerate(definitions):
            action = menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(not table.isColumnHidden(i))
            action.setEnabled(i >= required)

            def changed(shown, column=i):
                table.setColumnHidden(column, not shown)
                remember()
            action.toggled.connect(changed)
    menu.aboutToShow.connect(populate)
    header.sectionResized.connect(remember)
    return control


class OrderLayout:
    def __init__(self, page, desk):
        self.page, self.desk = page, desk
        self.head = None
        self.report = None
        self.key = page.stage or 'overview'
        self.definitions = IDENTITY + STAGE_COLUMNS[page.stage] + LINKS
        page.table.setColumnCount(len(self.definitions))
        page.table.setHorizontalHeaderLabels([caption for _, caption, _ in self.definitions])
        page.table.setAlternatingRowColors(True)
        page.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        page.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        page.table.setWordWrap(False)
        page.table.verticalHeader().hide()
        page.table.verticalHeader().setDefaultSectionSize(31)
        page.table.setMinimumWidth(300)
        from daily_review import ReviewCheck
        page.table.setItemDelegateForColumn(0, ReviewCheck(page.table))
        buttons = original_buttons(page)
        page.legacy_layout_content = stash(page)
        root = page.layout()
        root.setSpacing(7)
        card_titles = CARDS[page.stage]
        self.cards = Indicators(card_titles)
        for metric in self.cards.values.values():
            metric.setObjectName('fulfillmentNumber')
        self.cards.setToolTip('指标按当前查询或分组统计。货值缺少可靠依据时显示横线；部分金额不补零。')
        root.addWidget(self.cards)
        self.scope = Brief()
        root.addWidget(self.query_bar(buttons))
        root.addWidget(page.bar)
        root.addWidget(page.note)
        root.addWidget(page.empty_actions)
        root.addWidget(self.scope)

        left, groups = panel('快捷分组')
        self.groups = QListWidget()
        self.groups.setObjectName('dailyGroups')
        self.groups.addItems([title for _, title in GROUPS[page.stage]])
        self.groups.setCurrentRow(1 if page.stage else 0)
        if page.stage:
            with QSignalBlocker(page.status):
                page.status.setCurrentText('本环节全部')
        self.groups.currentRowChanged.connect(self.change_group)
        groups.addWidget(self.groups, 1)
        if page.stage is None:
            groups.addWidget(menus('分配与历史', [
                ('库存分配与订单生成', lambda: page.open_stage('jst')),
                buttons['批次作业日志'], ('订单维护', self.open_maintenance),
            ]))
        center, main = panel()
        right, details = panel('当前订单详情')
        self.detail_text = label('选择一行查看订单。')
        self.detail_text.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details.addWidget(self.detail_text)
        self.full = button('查看完整生命周期', self.open_detail)
        details.addWidget(self.full)
        self.next_btn = button('处理本单', self.next_order)
        details.addWidget(self.next_btn)
        if page.stage == 'receipt':
            self.receipt_btn = button('查看采购及收货依据', lambda: page.open_receipt_record(self.head))
            details.addWidget(self.receipt_btn)
        details.addStretch(1)
        split = Sections(desk, self.key, center, left=left, right=right, sizes=[168, 710, 300])
        header = row(label('仓单清单', 'consoleHeading'), None, *split.controls(),
                     configure_columns(desk, page.table, self.key, self.definitions, len(IDENTITY) + len(STAGE_COLUMNS[page.stage])))
        if page.stage in ('return', 'operations'):
            self.mode = QComboBox()
            for caption, key in (('数量', 'quantity'), ('SKU 款次', 'skus'), ('货值', 'value')):
                self.mode.addItem(caption, key)
            if page.stage == 'return':
                self.mode.setCurrentIndex(self.mode.findData('value'))
            self.mode.setToolTip('切换本环节指标的统计口径。')
            self.mode.currentIndexChanged.connect(self.update_cards)
            header.addWidget(self.mode)
        main.addLayout(header)
        self.select_all = button('勾选筛选结果', page.select_filtered)
        main.addLayout(row(buttons['勾选本页'], self.select_all, buttons['清空勾选'], None,
                           buttons['上一页'], buttons['下一页']))
        main.addWidget(page.table, 1)
        root.addWidget(split, 1)

        reports = [page.order_compare_btn, page.store_compare_btn, page.export_btn]
        if page.stage:
            from lifecycle_io import TITLES as documents
            reports.append(buttons['导出' + documents[page.stage]])
        if '导出原签发单' in buttons:
            reports.append(buttons['导出原签发单'])
        if page.stage is None:
            reports.append(buttons['导出勾选签发单'])
        reports_menu = menus('报表与导出', reports)
        other, primary = self.footer_actions(buttons)
        footer = QWidget()
        footer.setObjectName('fulfillmentFooter')
        footer_layout = row(page.selected_label, None, reports_menu, other, *primary)
        footer_layout.setContentsMargins(6, 3, 6, 3)
        footer.setLayout(footer_layout)
        root.addWidget(footer)
        self.primary = primary
        page.table.currentCellChanged.connect(self.focus)
        page.table.cellDoubleClicked.connect(lambda r, c: self.open_detail() if c else None)
        self.focus()

    def change_group(self, _):
        with QSignalBlocker(self.page.status):
            self.page.status.setCurrentText('本环节全部' if self.page.stage else '全部记录')
        self.page.query(reuse=True)

    def query_bar(self, buttons):
        from PySide6.QtWidgets import QVBoxLayout
        page = self.page
        bar = QWidget()
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        dates = menus('日期范围', [
            ('今日订单', lambda: page.set_dates(wr.today(), wr.today())),
            ('最近业务日期', page.latest_day),
            ('最近 7 天', lambda: page.set_dates((wr_date() - timedelta(days=6)).isoformat(), wr.today())),
            ('全部未完成 · 不限日期', page.all_pending),
            ('全部历史 · 不限日期', lambda: page.set_dates('', '', history=True)),
        ])
        for field in (page.start, page.end):
            field.setMaximumWidth(115)
            field.returnPressed.connect(page.query)
        local = [page.status] + ([page.generation_filter] if page.generation_filter is not None else [])
        self.sort = QComboBox()
        self.sort.setAccessibleName('排序')
        for key, caption in SORTS.items():
            self.sort.addItem(caption, key)
        self.sort.currentIndexChanged.connect(lambda _: page.query(reuse=True))
        layout.addLayout(row(dates, page.start, label('至'), page.end, page.warehouse_filter, page.order_kind, None,
                             *local, self.sort))
        page.search.setPlaceholderText('门店 / 补货单号 / 聚水潭内部单号 / 翱象采购单号')
        self.clear_scope = button('解除所选范围', page.release_scope)
        self.clear_scope.hide()
        layout.addLayout(row(page.search, self.clear_scope, page.excluded_btn, buttons['查询']))
        layout.itemAt(1).layout().setStretch(0, 1)
        return bar

    def footer_actions(self, buttons):
        page = self.page
        tools = [('查看已勾选仓单', lambda: page.show_selection(False)),
                 ('查看筛选外勾选', lambda: page.show_selection(True)), None,
                 page.recovery_btn]
        if page.stage is None:
            tools += [buttons['批次作业日志'], ('履约后台任务', self.desk.open_tasks), ('库存分配与订单生成', lambda: page.open_stage('jst')),
                      ('订单维护', self.open_maintenance)]
            return menus('更多操作', tools), [buttons['批量导入混合环节单据'],
                                              button('进入处理', self.apply_to_selection, True)]
        tools.extend((buttons['手动更正勾选单'], ('履约后台任务', self.desk.open_tasks)))
        if '聚水潭导入单' in buttons:
            tools.append(buttons['聚水潭导入单'])
        primary = page.primary_actions[:]
        if page.stage == 'return':
            primary.insert(0, buttons['采用回传并运营签发'])
        if page.stage == 'operations':
            tools.append(buttons['采用回传并运营签发'])
            primary.insert(0, buttons['分配并准备付款'])
        if page.stage == 'payment':
            tools += [buttons['使用聚水潭导入单作为付款来源'], buttons['原单取消付款重核'],
                      buttons['核对聚水潭付款资料'], buttons['勾选单批量生成翱象采购预览'],
                      ('核对回读付款资料', page.host.jst_fulfillment_runner.open_review),
                      ('自动下单任务', self.desk.open_auto_tasks), ('翱象批次作业', page.host.aoxiang_workflows.open_queue)]
            primary = [page.primary_actions[0], buttons['勾选单批量生成翱象采购预览'], buttons['核对聚水潭付款资料']]
        if page.stage == 'receipt':
            primary.append(buttons['勾选单批量同步翱象收货'])
        return menus('环节工具', tools), primary

    def group_key(self):
        return GROUPS[self.page.stage][max(0, self.groups.currentRow())][0]

    def update_cards(self):
        if self.report is None:
            return
        data = self.report
        f = data['fulfillment']
        counts, values = f['counts'], f['values']
        stage = self.page.stage
        if stage is None:
            self.desk.update_nav_counts(counts)
            value = f['queue_value']
            card = self.cards.values['待履约签发货值']
            card.setToolTip(f'按未结束仓单原签发货值统计。可核 {value[1]} / {value[2]} 张仓单。')
            caption = card.parentWidget().layout().itemAt(0).widget()
            caption.setText('待履约签发货值' + (' · 部分' if value[1] < value[2] or value[3] else ''))
            self.cards.values['最长环节等待'].setToolTip('现有订单档案未统一记录进入当前环节的时间。')
            nums = (f"{data['scope']} 单", f"{f['unfinished']} 单", f"{f['stores']} 家", currency(value[0]),
                    f"{f['attention']} 单", '—')
        elif stage == 'payment':
            buying = self.group_key() in ('purchase', 'purchase_review', 'preview') or self.page.status.currentText() in (
                '待建采购', '采购待核对', '可生成采购预览')
            self.primary[1].setVisible(buying)
            self.primary[2].setVisible(not buying)
            nums = tuple(f"{counts[x]} 单" for x in ('generation', 'payment_check', 'confirmation', 'purchase', 'purchase_review', 'attention'))
        elif stage == 'receipt':
            _, rate = paired(values, 'purchase', 'receipt', 'quantity')
            nums = (f"{counts['pending']} 单", f"{counts['partial']} 单", f"{counts['done']} 单",
                    total_value(values['purchase']['quantity'], 'quantity'), total_value(values['receipt']['value']),
                    f'{rate:.1%}' if rate is not None else '—')
        else:
            mode = self.mode.currentData()
            earlier, later = ('return', 'operations') if stage == 'operations' else ('signed', 'return')
            delta, rate = paired(values, earlier, later, mode)
            nums = (f"{counts['pending']} 单", f"{counts['done']} 单", total_value(values[earlier][mode], mode),
                    total_value(values[later][mode], mode),
                    ('—' if delta is None else f'¥{delta:+,.2f}' if mode == 'value' else
                     ('+' if delta > 0 else '') + quantity(delta)), f'{rate:.1%}' if rate is not None else '—')
        self.cards.set(dict(zip(CARDS[stage], nums)))

    def render(self, data):
        page, table = self.page, self.page.table
        self.report = data
        f = data['fulfillment']
        self.update_cards()
        for i, (key, caption) in enumerate(GROUPS[page.stage]):
            count = f['counts'][key]
            self.groups.item(i).setText(f'{caption}  {count}' if count is not None and key != 'preview' else caption)
        previous = self.head
        with QSignalBlocker(table):
            table.setRowCount(len(page.records))
            for i, head in enumerate(page.records):
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                from order_lifecycle import key
                check.setCheckState(Qt.CheckState.Checked if key(head) in page.checked else Qt.CheckState.Unchecked)
                table.setItem(i, 0, check)
                values = self.row_values(head)
                for c, (field, _, _) in enumerate(self.definitions[1:], 1):
                    value = str(values.get(field) or '—')
                    cell = QTableWidgetItem(value)
                    cell.setToolTip(value)
                    if field == 'status' and head.get('next') is None:
                        cell.setForeground(QBrush(QColor('#176C63')))
                    elif field == 'attention' and values.get('attention') == '待核':
                        cell.setForeground(QBrush(QColor('#875811')))
                    table.setItem(i, c, cell)
            if page.records:
                focused = next((i for i, h in enumerate(page.records) if previous and
                                (h['oid'], h['warehouse']) == (previous['oid'], previous['warehouse'])), 0)
                table.setCurrentCell(focused, 1)
        self.clear_scope.setVisible(page.fixed_scope is not None)
        self.scope.update_text(f'限定 {len(page.fixed_scope)} 张仓单' if page.fixed_scope is not None else '')
        self.scope.setVisible(page.fixed_scope is not None)
        self.focus()

    def row_values(self, head):
        tr = head.get('platform_tracking') or {}
        r, ops, pay, receipt = (facts(head, s) for s in ('return', 'operations', 'payment', 'receipt'))
        signed = facts(head, 'signed')
        a, b = compare(head, 'return', 'operations', 'quantity') or (None, None)
        returned = compare(head, 'signed', 'return', 'value')
        purchase = head.get('platform_purchase') or {}
        return {'store': head['name'], 'warehouse': head['warehouse'], 'day': head['day'], 'number': head['number'],
                'online': '、'.join(tr.get('jst_numbers', [])), 'purchase': '、'.join(tr.get('ax_numbers', [])),
                'type': KIND_NAMES.get(head.get('kind'), '补货单'), 'status': head['status'], 'note': head.get('note'),
                'signed_value': amount(signed.get('value')) + ('（部分）' if signed.get('unpriced') else ''),
                'signed_at': (head.get('saved') or '')[:19].replace('T', ' '),
                'attention': '待核' if display_group(head, self.page.stage, 'attention') else '—',
                'return_skus': quantity(r.get('skus')), 'return_qty': quantity(r.get('quantity')),
                'return_value': amount(r.get('value')) + ('（部分）' if r.get('unpriced') else ''),
                'return_rate': f'{returned[1]/returned[0]:.1%}' if returned and returned[0] and not r.get('unpriced')
                    and not signed.get('unpriced') else '—', 'ops_qty': quantity(ops.get('quantity')),
                'ops_value': amount(ops.get('value')), 'ops_version': f"V{ops['version']:03d}" if ops else '—',
                'ops_delta': quantity(b-a) if a is not None else '—', 'ops_rate': f'{b/a:.1%}' if a else '—',
                'generated': '已生成' if head.get('gid') else '未生成', 'payment_state': stage_state(head, 'payment'),
                'paid': amount(pay.get('value')), 'purchase_state': purchase.get('status') or
                    ('已关联' if tr.get('linked_purchase') else '受理待确认' if tr.get('await_binding') else '—'),
                'receipt_state': tr.get('receipt_status'), 'receipt_skus': quantity(receipt.get('skus')),
                'purchase_qty': quantity(facts(head, 'purchase').get('quantity')),
                'receipt_qty': quantity(receipt.get('quantity')), 'receipt_at': text(receipt.get('completed')),
                'receipt_value': amount(receipt.get('value'))}

    def focus(self, *_):
        n, records = self.page.table.currentRow(), self.page.records
        self.head = records[n] if 0 <= n < len(records) and self.page.table.isEnabled() else None
        self.full.setEnabled(self.head is not None)
        self.selection_changed()
        active = self.head is not None and self.head['warehouse'] != '旧版未标仓' and self.next_applies(self.head)
        self.next_btn.setVisible(self.head is not None and active)
        if hasattr(self, 'receipt_btn'):
            self.receipt_btn.setEnabled(self.head is not None)
        if self.head is None:
            self.detail_text.setText('选择一行查看订单。')
            return
        h = self.head
        ids = self.row_values(h)
        child = h.get('child_revision', h.get('revision'))
        lines = [f"{h['name']} · {h['warehouse']}", f"{h['day']} · {ids['type']} · {h['status']}",
                 f"补货单号  {h['number']}", f"签发版本  V{child:03d}",
                 '聚水潭  '+text(ids['online']), '翱象采购  '+text(ids['purchase']), '']
        for key, name in STAGE_NAMES.items():
            saved = facts(h, key)
            state = '已签发' if key == 'signed' else '已留存' if saved else stage_state(h, key)
            if not saved and key == 'allocation':
                state = '请在库存分配核对' if h.get('gid') else '—'
            if not saved and key == 'purchase':
                state = '已关联' if h.get('platform_tracking', {}).get('linked_purchase') else '—'
            if saved:
                if saved.get('version'):
                    state += f" · V{saved['version']:03d}"
                if saved.get('quantity') is not None:
                    state += f" · 数量 {quantity(saved['quantity'])}"
                date = (saved.get('saved') or '')[:16].replace('T', ' ')
                if date:
                    state += ' · '+date
            lines.append(name + '  ' + state)
        if ids['note']:
            lines.extend(('', ids['note']))
        self.detail_text.setText('\n'.join(lines))

    def selection_changed(self):
        if self.page.stage is None:
            self.primary[-1].setEnabled(any(self.next_applies(h) for h in self.page.checked.values())
                                        or bool(not self.page.checked and self.head and self.next_applies(self.head)))

    def next_applies(self, head):
        stage = self.page.stage
        next_step = head.get('next')
        if stage is None:
            return next_step is not None
        if stage == 'payment':
            return next_step in ('payment', 'jst_payment', 'jst_generate')
        return next_step == stage or stage == 'receipt' and (head.get('platform_purchase') or {}).get('payment_review')

    def open_detail(self):
        if self.head is not None:
            self.page.open_comparison(self.head)

    def next_order(self):
        if self.head is not None and self.next_applies(self.head):
            self.page.next(self.head)

    def apply_to_selection(self):
        page = self.page
        if not page.checked:
            self.next_order()
            return
        rows = list(page.checked.values())
        mapping = {'jst_generate': 'jst', 'jst_payment': 'payment'}
        stages = {mapping.get(h['next'], h['next']) for h in rows}
        if len(stages) != 1 or None in stages:
            QMessageBox.information(page, '选择处理环节', '勾选范围含不同环节或已结束仓单。请按环节筛选后重新勾选。')
            return
        page.open_stage(stages.pop(), rows)

    def open_maintenance(self):
        from data_maintenance_ui import remove
        from order_migration_ui import open_migration
        page = self.page
        heads = tuple(page.checked.values())
        dialog = QDialog(page)
        dialog.setWindowTitle('订单维护')
        dialog.resize(670, 350)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('订单维护', 'section'))
        scope = f"已勾选 {len(heads)} 张仓单"
        if heads:
            scope += ' · ' + '、'.join(sorted({h['warehouse'] for h in heads})) + ' · ' + min(h['day'] for h in heads) + ' 至 ' + max(h['day'] for h in heads)
        layout.addWidget(label(scope, 'consoleNote'))
        layout.addLayout(row(button('批次作业日志', page.logs), button('恢复并继续原操作', page.recover_operation)))
        layout.addWidget(button('完整订单迁移／导入与参数导出', lambda: open_migration(dialog, page.host)))
        layout.addStretch()
        layout.addWidget(label('永久删除 · 进入原删除预检', 'consoleRowTitle'))
        delete = button('彻底删除勾选订单…', lambda: remove(dialog, page.host, heads))
        delete.setEnabled(bool(heads))
        layout.addLayout(row(delete, None, button('关闭', dialog.reject)))
        dialog.exec()
        dialog.deleteLater()


def wr_date():
    from datetime import date
    return date.fromisoformat(wr.today())
