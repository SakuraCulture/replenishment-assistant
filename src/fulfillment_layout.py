"""Fulfillment order lists and their scoped business actions."""
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QListWidget, QMessageBox, QPushButton, QStackedWidget, QTableWidgetItem, QWidget,
)

from analytics_stage_totals import finite_number
import receipt_progress as rp
from daily_desk import Brief, Sections, menu_button, panel, row, stash
from fulfillment_data import GROUPS, STAGE_NAMES, compare, display_group, facts, scoped_value
from fulfillment_detail import OrderDetails, current_value, node_state, receipt_comparison, receipt_explanation, stamp
from fulfillment_query import OrderQuery
from fulfillment_widgets import Metrics, compact_table, empty_panel
from order_lifecycle import key as order_key
from ui_controls import button, label


TITLES = {
    None: '总览', 'return': '门店回传', 'operations': '运营签发',
    'jst': '库存分配', 'payment': '付款／采购', 'receipt': '收货核对', 'history': '已结束订单',
}
KIND_NAMES = {'normal_model': '补货单', 'material': '物料单', 'policy': '政策订单', 'opening': '新店开业'}
IDENTITY = [('selected', '选', 35), ('store', '门店', 154), ('warehouse', '仓', 59), ('day', '业务日期', 96)]
# The summary and filter names remain explicit in saved views and exports.
# Reserve space beside the short labels for the count, including a scrollbar.
RECEIPT_FILTERS = {'received_short': '完成有少收', 'received_extra': '多收或货差',
                   'receipt_review': '同步失败/待核'}
LINKS = [('number', '补货单号', 230), ('online', '聚水潭内部单号', 137), ('purchase', '翱象采购单号', 160),
         ('type', '单据类型', 92), ('signed_at', '签发时间', 145), ('note', '资料提示', 220)]
STATUS = [('status', '当前环节', 111)]
STAGE_COLUMNS = {
    None: STATUS + [('stage_value', '阶段货值', 102), ('waiting', '等待', 56), ('next', '下一步', 104)],
    'return': [('signed_value', '签发货值', 97), ('return_value', '回传货值', 97), ('return_rate', '回传率', 73),
               ('return_delta', '回传差额', 96), ('status', '回传状态', 100)],
    'operations': [('return_value', '回传货值', 97), ('ops_value', '运营货值', 97), ('ops_delta', '修正差额', 96),
                   ('status', '运营状态', 103)],
    'payment': [('trade', '原单金额', 95), ('payment_state', '付款状态', 145), ('purchase_state', '采购状态', 107),
                ('next', '下一步', 104), ('attention', '待核', 59)],
    'receipt': list(rp.COLUMNS),
    'history': STATUS + [('stage_value', '留存货值', 100), ('signed_at', '签发时间', 146), ('attention', '待核', 58)],
}
OPTIONAL_COLUMNS = {
    None: [('signed_value', '签发货值', 98), ('attention', '待核', 58)],
    'return': [('return_skus', '回传款次', 83), ('return_qty', '回传数量', 88)],
    'operations': [('return_qty', '回传数量', 88), ('ops_qty', '运营数量', 88),
                   ('ops_rate', '运营转化率', 96), ('ops_version', '运营版本', 84)],
    'payment': [('paid', '实付金额', 98), ('generated', '导入单', 87)],
    'receipt': [('receipt_skus', '实收款次', 84), ('receipt_at', '平台完成时间', 150)],
    'history': [('signed_value', '签发货值', 98), ('revision', '签发版本', 83)],
}
LEGACY_COLUMNS = {
    'overview': ('status', 'signed_value', 'attention', 'waiting'),
    'return': ('status', 'signed_value', 'return_skus', 'return_qty', 'return_value', 'return_rate'),
    'operations': ('status', 'return_qty', 'ops_qty', 'ops_delta_qty', 'ops_rate', 'ops_version', 'ops_value'),
    'payment': ('status', 'generated', 'payment_state', 'paid', 'purchase_state'),
    'receipt': ('status', 'receipt_state', 'purchase_qty', 'receipt_qty', 'receipt_skus', 'receipt_at', 'receipt_value'),
    'allocation': ('store', 'state', 'demand', 'allocated', 'reduced', 'reduced_sku', 'last_export', 'batch', 'rate', 'unallocated', 'jst'),
}
CARDS = {
    None: ('查询仓单', '未完成', '涉及门店', '全流程异常'),
    'return': ('待回传', '已回传', '正式签发货值', '回传差额'),
    'operations': ('待运营签发', '门店回传货值', '运营签发货值', '运营修正差额'),
    'payment': ('付款采购待办', '待付款资料核对', '待采购生成', '付款采购异常'),
    'receipt': ('收货待办', '部分入库', '最终少收数量', '收货进度'),
    'history': ('查询仓单', '已结束', '存在历史修订', '待重新核对'),
}
NUMERIC = frozenset(('stage_value', 'waiting', 'signed_value', 'return_value', 'return_rate', 'return_delta',
                     'return_skus', 'return_qty', 'ops_value', 'ops_delta', 'ops_qty', 'ops_rate',
                     'trade', 'paid', 'purchase_qty', 'receipt_value', 'receipt_rate', 'receipt_qty', 'receipt_skus', 'receipt_remaining', 'receipt_gap'))
NEXT = {'return': '处理回传', 'operations': '运营签发', 'payment': '处理付款／采购',
        'jst_payment': '核对付款', 'jst_generate': '分配／下单', 'receipt': '核对收货'}


def text(value):
    return str(value) if value not in (None, '') else '—'


def amount(value):
    number = finite_number(value)
    return f'{number:,.2f}' if number is not None else '—'


def quantity(value):
    number = finite_number(value)
    return format(number.normalize(), 'f') if number is not None else '—'


def currency(value, partial=False):
    return '—' if finite_number(value) is None else '¥' + amount(value) + ('（部分）' if partial else '')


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
    if stage == 'payment' and head.get('kind','normal_model') == 'normal_model':
        from payment_facts import status
        return status(head)
    if stage == 'payment':
        if head.get('cancelled_payment_hold'):
            return '取消待重核'
        if head.get('reviewed_payment'):
            return '人工已重核'
    return '已核对' if head.get('health', {}).get(stage) else '待核对' if head.get('present', {}).get(stage) else '未留存'


def menus(title, controls):
    control = menu_button(title, [])
    control.setObjectName('fulfillmentMenu')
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
                caption, callback = item
                menu.addAction(caption, callback)
    menu.aboutToShow.connect(populate)
    return control


def original_buttons(page):
    return {b.text() or b.toolTip(): b for b in page.findChildren(QPushButton)}


def configure_columns(desk, table, key, definitions, default_count, *, defaults=None):
    saved = desk.pref['columns'].setdefault(key, {})
    if not isinstance(saved, dict):
        saved = desk.pref['columns'][key] = {}
    old = LEGACY_COLUMNS.get(key, ())
    if key != 'allocation':
        old = tuple(d[0] for d in IDENTITY) + old + tuple(d[0] for d in LINKS)
    previous = saved.get('widths') if isinstance(saved.get('widths'), dict) else {}
    widths = {old[int(i)]: v for i, v in previous.items() if isinstance(i, str) and i.isdigit() and int(i) < len(old)}
    custom = saved.get('field_widths')
    if isinstance(custom, dict):
        widths.update(custom)
    visibility = saved.get('field_visibility')
    if not isinstance(visibility, dict):
        visibility = {}
        previous_hidden = saved.get('hidden')
        if isinstance(previous_hidden, list) and key in LEGACY_COLUMNS:
            old_defaults = 7 if key == 'allocation' else len(IDENTITY) + len(LEGACY_COLUMNS[key])
            visibility = {name: i not in previous_hidden for i, name in enumerate(old)
                          if (i not in previous_hidden) != (i < old_defaults)}
    header = table.horizontalHeader() if hasattr(table, 'horizontalHeader') else table.header()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    for i, (field, _, width) in enumerate(definitions):
        chosen = widths.get(field)
        table.setColumnWidth(i, chosen if type(chosen) is int and 32 <= chosen <= 920 else width)
        visible_by_default = i in defaults if defaults is not None else i < default_count
        required = 1 if key == 'allocation' else 2
        table.setColumnHidden(i, i >= required and not visibility.get(field, visible_by_default))

    def remember(*_):
        dimensions = saved.get('field_widths')
        if not isinstance(dimensions, dict):
            dimensions = saved['field_widths'] = {}
        dimensions.update({f: table.columnWidth(i) for i, (f, _, _) in enumerate(definitions) if not table.isColumnHidden(i)})
        saved['field_visibility'] = {f: not table.isColumnHidden(i) for i, (f, _, _) in enumerate(definitions)}
        desk.save_timer.start()

    control = menu_button('字段', [])
    control.setObjectName('fulfillmentMenu')
    menu = control.menu()

    def toggle(shown, column):
        table.setColumnHidden(column, not shown)
        remember()

    densities = {'compact': ('紧凑', 27), 'normal': ('标准', 30), 'roomy': ('宽松', 35)}

    def set_density(mode):
        _, height = densities[mode]
        if hasattr(table, 'verticalHeader'):
            table.verticalHeader().setDefaultSectionSize(height)
        else:
            table.setProperty('rowDensity', mode)
            table.style().unpolish(table)
            table.style().polish(table)
            table.doItemsLayout()

    current_density = saved.get('row_density')
    set_density(current_density if current_density in densities else 'normal')

    def store_density(mode):
        set_density(mode)
        saved['row_density'] = mode
        desk.save_timer.start()

    def populate():
        menu.clear()
        density = menu.addMenu('表格密度')
        for mode, (caption, _) in densities.items():
            action = density.addAction(caption)
            action.setCheckable(True)
            action.setChecked(saved.get('row_density', 'normal') == mode)
            action.triggered.connect(lambda checked=False, m=mode: store_density(m))
        menu.addSeparator()
        for i, (_, title, _) in enumerate(definitions):
            action = menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(not table.isColumnHidden(i))
            action.setEnabled(i >= required)
            action.toggled.connect(lambda shown, c=i: toggle(shown, c))

    menu.aboutToShow.connect(populate)
    header.sectionResized.connect(remember)
    return control
def display_values(head,view,signed_batch=False,next_decision=None,decision_refs=()):
    """Business captions shared by row rendering and the read-only query."""
    tracking = head.get('platform_tracking') or {}
    r, ops, pay, receipt = (facts(head, s) for s in ('return', 'operations', 'payment', 'receipt'))
    paid=pay.get('payable',pay.get('value'))
    signed = facts(head, 'signed')
    _, current = current_value(head)
    finished = head.get('next') is None
    returned = compare(head, 'signed', 'return', 'value')
    adjusted = compare(head, 'return', 'operations', 'value')
    compare_returns = returned and not (r.get('unpriced') or signed.get('unpriced'))
    compare_ops = adjusted and not (r.get('unpriced') or ops.get('unpriced'))
    gap, rate = receipt_comparison(head)
    purchase = head.get('platform_purchase') or {}

    def partial(fact):
        return amount(fact.get('value')) + ('（部分）' if fact.get('value') is not None and fact.get('unpriced') else '')

    ready = head.get('purchase_preview_ready')
    next_step = '核对采购预览' if ready else NEXT.get(head.get('next'), '查看归档' if finished else '—')
    if view == 'payment' and head.get('kind','normal_model') == 'normal_model':
        from payment_facts import next_label
        next_step = next_label(head) or next_step
    if signed_batch and head['status']=='已结束' and finished:
        next_step = '无需操作'
    elif signed_batch and next_decision and (head['oid'], head['warehouse']) in decision_refs:
        kind = next_decision[0]
        if kind=='ax':
            next_step = '核对采购预览' if next_decision[2]=='ready' else '核对原采购'
        else:
            next_step = {'pay-batch':'核对实付','retry':'重试采购预览','jst-submit':'核对并下单',
                         'jst-original':'核对原任务'}.get(kind, next_step)
    result={'store': head['name'], 'warehouse': head['warehouse'], 'day': head['day'],
            'number': head['number'], 'online': '、'.join(tracking.get('jst_numbers', [])),
            'purchase': '、'.join(tracking.get('ax_numbers', [])) or (head.get('purchase_history') or {}).get('order_id',''), 'type': KIND_NAMES.get(head.get('kind'), '补货单'),
            'status': node_state(head,'purchase') if ready else head['status'], 'next': next_step,
            'note': head.get('note'), 'stage_value': partial(current),
            'signed_at': stamp(head.get('saved')), 'revision': f"V{head.get('child_revision') or head['revision']:03d}",
            'attention': '待核' if display_group(head, view, 'attention') else '—',
            'signed_value': partial(signed), 'return_value': partial(r),
            'return_skus': quantity(r.get('skus')), 'return_qty': quantity(r.get('quantity')),
            'return_delta': amount(returned[1] - returned[0]) if compare_returns else '—',
            'return_rate': f'{returned[1]/returned[0]:.1%}' if compare_returns and returned[0] else '—',
            'ops_qty': quantity(ops.get('quantity')), 'ops_value': partial(ops),
            'ops_version': f"V{ops['version']:03d}" if ops else '—',
            'ops_delta': amount(adjusted[1] - adjusted[0]) if compare_ops else '—',
            'ops_rate': f'{adjusted[1]/adjusted[0]:.1%}' if compare_ops and adjusted[0] else '—',
            'generated': '已生成' if head.get('gid') else '未生成', 'payment_state': stage_state(head, 'payment'),
            'trade': amount(facts(head, 'jst_order').get('value')) if facts(head, 'jst_order').get('value') is not None else '未留存',
            'paid': amount(paid) if finite_number(paid) is not None else '实付待核',
            'purchase_state': node_state(head,'purchase') if ready or head.get('purchase_history') else purchase.get('status') or ('已关联' if tracking.get('linked_purchase') else
                '受理待核' if tracking.get('await_binding') else head['status'] if head['status'] in ('待建采购', '采购待核对') else '—'),
            'receipt_state': ' · '.join(filter(None,(tracking.get('receipt_status'),receipt_explanation(head)))),
            'receipt_skus': quantity(receipt.get('skus')),
            'purchase_qty': quantity(facts(head, 'purchase').get('quantity')), 'receipt_qty': quantity(receipt.get('quantity')),
            'receipt_at': stamp(receipt.get('completed')), 'receipt_rate': f'{rate:.1%}' if rate is not None else '—',
            'receipt_gap': quantity(gap), 'receipt_value': amount(receipt.get('value')),
            'receipt_sync':stamp(tracking.get('receipt_observed_at')), 'receipt_remaining':'—'}
    observation=rp.view(head)
    if observation:
        result.update(rp.fields(observation,stamp))
        if head.get('next')=='receipt' and tracking.get('linked_purchase'):
            result['next']=observation.get('sync_action') or ('核对原采购收货' if observation.get('review') else '等待收货')
        result['note']=' · '.join(filter(None,(observation['reason'],result['note'])))
        if observation['po']:
            result['purchase']=observation['po']
    return result

class OrderLayout:
    def __init__(self, page, desk):
        self.page, self.desk = page, desk
        self.head = None
        self.report = None
        self.key = page.view or 'overview'
        default = IDENTITY + STAGE_COLUMNS[page.view]
        if page.view == 'receipt':
            # Put status and progress before the horizontal fold. Column
            # preferences still bind to field names (including the date).
            near = ('selected', 'store', 'warehouse', 'receipt_rate', 'receipt_state',
                    'purchase_qty', 'receipt_qty', 'day')
            default.sort(key=lambda col: near.index(col[0]) if col[0] in near else len(near))
        seen = {field for field, *_ in default}
        self.definitions = default + [d for d in OPTIONAL_COLUMNS[page.view] + LINKS if d[0] not in seen]
        table = page.table
        table.setColumnCount(len(self.definitions))
        table.setHorizontalHeaderLabels([caption for _, caption, _ in self.definitions])
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(29)
        compact_table(table)
        from daily_review import ReviewCheck
        table.setItemDelegateForColumn(0, ReviewCheck(table))
        self.buttons = original_buttons(page)
        page.legacy_layout_content = stash(page)
        root = page.layout()
        root.setSpacing(6)
        self.cards = Metrics(CARDS[page.view], '指标按日期、供货仓、单据类型及关键词汇总。分组、排序和勾选只改变清单。')
        root.addWidget(self.cards)
        if page.view in (None,'payment'):
            self.pipeline = label('', 'consoleNote')
            self.pipeline.setWordWrap(True)
            root.addWidget(self.pipeline)
        self.query_bar = OrderQuery(self)
        self.sort = self.query_bar.sort
        root.addWidget(self.query_bar)
        from joined_orders import bind
        bind(page,root,self.definitions)
        self.message = Brief()
        root.addWidget(self.message)
        self.message.hide()

        left, groups = panel('当前环节筛选')
        self.groups = QListWidget()
        self.groups.setObjectName('fulfillmentGroups')
        if page.view == 'receipt':
            self.groups.setWordWrap(True)
            self.groups.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.groups.addItems([caption for _, caption in GROUPS[page.view]])
        with QSignalBlocker(page.status):
            page.status.setCurrentIndex(self.query_bar.default_status())
        self.groups.setCurrentRow(0)
        self.groups.currentRowChanged.connect(self.change_group)
        groups.addWidget(self.groups, 1)
        core, main = panel()
        self.detail = OrderDetails(self)
        page.joined.detail=self.detail
        self.full, self.next_btn = self.detail.full, self.detail.next_btn
        self.sections = Sections(desk, self.key, core, left=left, right=self.detail, sizes=[155, 735, 291])
        columns = configure_columns(desk, table, self.key, self.definitions, len(default))
        main.addLayout(row(label('历史仓单' if page.view == 'history' else '仓单清单', 'consoleHeading'),
                           None, *self.sections.controls(), columns))
        self.select_all = button('勾选筛选', page.select_filtered)
        main.addLayout(row(self.buttons['勾选本页'], self.select_all, self.buttons['清空勾选'],
                           None, *self.auxiliary(), self.report_menu(), self.recovery_menu()))
        self.body = QStackedWidget()
        self.body.addWidget(table)
        empty, self.empty_title, self.empty_text = empty_panel()
        self.see_stage = button('查看本环节全部', self.show_stage)
        self.see_stage.setToolTip('保留日期、关键词、仓库及原仓单范围，切到本环节全部记录。')
        self.see_stage.hide()
        empty.layout().insertWidget(empty.layout().count()-1,self.see_stage,0,Qt.AlignmentFlag.AlignHCenter)
        self.body.addWidget(empty)
        main.addWidget(self.body, 1)
        self.page_summary = Brief()
        self.page_number = label('—', 'consoleNote')
        self.prev, self.next_page = self.buttons['上一页'], self.buttons['下一页']
        pagination = row(self.page_summary, self.prev, self.page_number, self.next_page)
        pagination.setStretch(0, 1)
        main.addLayout(pagination)
        root.addWidget(self.sections, 1)

        self.operation_scope = Brief()
        self.signed_batch = False
        self.saved_handoff = None
        self.paid_refresh = set()
        self.preview_notice = ''
        self.continuation_refs = set()
        self.next_decision = None
        self.decision_refs = set()
        self.handoff_operations = ()
        self.recovery = button('核对并继续原作业', self.resume_original)
        self.recovery.hide()
        self.next_scope = button('继续处理本批', self.follow_handoff, True)
        self.next_scope.hide()
        self.quick_issue = button('按本批回传签发', self.review_returns, True)
        self.quick_issue.hide()
        self.returns_to_issue = ()
        self.primary = self.footer_actions()
        self.more_returns = button('导入待回传仓单', self.import_remaining)
        self.more_returns.hide()
        footer = QWidget()
        footer.setObjectName('fulfillmentFooter')
        scope = menus('操作范围', [('查看已勾选仓单', self.show_checked),
                                  ('查看筛选外勾选', lambda: page.show_selection(True)),
                                  ('查看当前筛选范围', self.show_filtered), page.excluded_btn])
        actions = row(self.operation_scope, scope, self.recovery, *getattr(self,'visible_primary',self.primary), self.more_returns,
                      self.next_scope, self.quick_issue)
        actions.setStretch(0, 1)
        actions.setContentsMargins(7, 3, 7, 3)
        footer.setLayout(actions)
        root.addWidget(footer)
        table.currentCellChanged.connect(self.focus)
        table.cellDoubleClicked.connect(lambda r, c: self.open_detail() if c else None)
        self.query_bar.restore()
        self.focus()

    def choose_group(self, name):
        index = next((i for i, (g, _) in enumerate(GROUPS[self.page.view]) if name == g), None)
        if index is not None:
            with QSignalBlocker(self.groups):
                self.groups.setCurrentRow(index)

    def change_group(self, _):
        with QSignalBlocker(self.page.status):
            self.page.status.setCurrentIndex(self.query_bar.default_status())
        self.page.query(reuse=True)

    def report_menu(self):
        page = self.page
        controls = [page.order_compare_btn, page.store_compare_btn, page.export_btn]
        if page.stage:
            from lifecycle_io import TITLES as documents
            controls.insert(0, self.buttons['导出' + documents[page.stage]])
        if '导出原签发单' in self.buttons:
            controls.insert(0, self.buttons['导出原签发单'])
        if page.stage is None:
            controls.insert(0, self.buttons['导出勾选签发单'])
        if page.stage=='receipt':
            from lifecycle_comparison_ui import open_export
            controls.insert(0,('导出收货进度',lambda:open_export(page,'progress')))
        return menus('导出', controls)

    def recovery_menu(self):
        page = self.page
        controls = [page.recovery_btn]
        if page.stage:
            controls.append(self.buttons['手动更正勾选单'])
        controls += [('履约后台任务', self.desk.open_tasks)]
        if page.stage is None:
            controls += [self.buttons['批次作业日志'], ('订单维护', self.open_maintenance)]
        return menus('作业', controls)

    def auxiliary(self):
        page = self.page
        if page.view == 'history':
            return []
        if page.stage is None:
            return [menus('导入', [self.buttons['批量导入混合环节单据']])]
        controls = []
        if page.stage == 'return':
            controls.append(self.buttons['采用回传并运营签发'])
        if page.stage == 'operations':
            controls.append(self.buttons['分配并准备付款'])
        if '聚水潭导入单' in self.buttons:
            controls.append(self.buttons['聚水潭导入单'])
        if page.stage == 'payment':
            controls += [self.buttons['核对聚水潭付款资料'],page.primary_actions[0], self.buttons['使用聚水潭导入单作为付款来源'],
                         self.buttons['原单取消付款重核'], ('核对回读付款资料', page.host.jst_fulfillment_runner.open_review),
                         ('自动下单任务', self.desk.open_auto_tasks), ('翱象批次作业', page.host.aoxiang_workflows.open_queue)]
        if page.stage == 'receipt':
            controls.append(page.primary_actions[0])
        return [menus('环节工具', controls)] if controls else []

    def footer_actions(self):
        page = self.page
        if page.view == 'history':
            return [button('查看完整生命周期', self.open_detail, True)]
        if page.stage is None:
            return [button('进入处理', self.apply_to_selection, True)]
        if page.stage == 'operations':
            self.adjust_operations = button('调整运营需求', page.adjust_operations)
            return [self.adjust_operations, self.buttons['采用回传并运营签发'], page.primary_actions[0]]
        if page.stage == 'payment':
            from finance_payments_ui import intake
            self.invoices = button('批量导入财务付款单',lambda:intake(page),True)
            self.invoices.setToolTip('未勾选时按文件匹配，可跨批次。已勾选时仅核对筛选内的勾选仓单。')
            self.verify = button('核对并确认付款',lambda:intake(page,retained=True))
            review=self.buttons['原单取消付款重核']
            review.hide()
            self.visible_primary = [self.invoices,self.verify,review,self.buttons['勾选单批量生成翱象采购预览']]
            return [self.buttons['勾选单批量生成翱象采购预览'],review]
        if page.stage == 'receipt':
            return [self.buttons['勾选单批量同步翱象收货']]
        return [page.primary_actions[0]]

    def use_signed_batch(self, active):
        if not (active or self.signed_batch):
            return
        self.signed_batch = active
        self.report = None
        self.head = None
        self.desk.nav[None].setText('本批进度' if active else TITLES[None])
        self.query_bar.unfinished_shortcut.setVisible(not active)
        single = self.detail.next_btn
        single.setObjectName('' if active else 'primary')
        single.style().unpolish(single)
        single.style().polish(single)
        self.reset_handoff()
        self.more_returns.hide()
        self.primary[0].setVisible(not active)

    def remaining_returns(self):
        if not self.signed_batch or not self.report or not self.page.table.isEnabled():
            return []
        keys = {tuple(k) for k in self.report.get('awaiting_returns', ())}
        if self.page.checked:
            keys.intersection_update((h['oid'],h['warehouse']) for h in self.page.action_heads())
        return [h for h in self.page.fixed_scope or () if (h['oid'],h['warehouse']) in keys]

    def import_remaining(self):
        from lifecycle_batch_ui import import_batch
        from PySide6.QtWidgets import QFileDialog
        heads = self.remaining_returns()
        if heads:
            paths, _ = QFileDialog.getOpenFileNames(self.page, '选择待回传仓单文件', '', 'Excel (*.xlsx)')
            if paths:
                import_batch(self.page, self.page.host, 'return', scope=heads, paths=paths,
                             guided=True, on_saved=self.page.imported)

    def batch_guide(self):
        if not self.report:
            return '本批进度  ·  按本次签发的仓单跟踪办理进度。'
        counts = self.report.get('navigation_counts', {})
        if self.paid_refresh:
            return '实付已保存  ·  正在核对原付款并准备采购预览，无需重新付款。'
        if self.returns_to_issue:
            return '运营签发  ·  按回传量直接核对签发，需要调量可打开运营签发。'
        if self.continuation_refs and self.next_decision:
            kind = self.next_decision[0]
            if kind == 'pay-batch':
                return '实付核对  ·  批量导入财务付款单，核对商品、差异、运费和实际付款后确认。'
            if kind in ('ax','retry','upload-progress'):
                return '翱象采购  ·  ' + (self.preview_notice or '请核对原采购任务，勿重复上传。')
            return '聚水潭下单  ·  核对店铺、数量及金额。已有任务按原单继续。'
        if self.saved_handoff and not self.continuation_refs:
            if self.saved_handoff[0]=='jst':
                return '库存分配  ·  运营已签发。核对本批实配和仓缺，确认后准备平台预览。'
            return '运营签发  ·  请核对本轮回传。'
        if counts.get('finished') and counts['finished']==len(self.page.fixed_scope or ()):
            return '本批已结束  ·  如需查看依据，可打开仓单详情。'
        if counts.get('receipt'):
            return '收货核对  ·  按已关联的采购单核对实收。未到货保持等待。'
        if self.preview_notice:
            return self.preview_notice
        if counts.get('return'):
            return f"门店回传  ·  当前范围还有 {counts['return']} 张待办。只导入尚未回传的仓单，已有回传可在门店回传页修订。"
        return '本批进度  ·  机器作业完成后按原仓单更新，查看下方可办理的下一步。'

    def display_batch_progress(self):
        if not self.signed_batch:
            return
        page = self.page
        waiting = self.remaining_returns()
        self.more_returns.setVisible(bool(waiting))
        self.more_returns.setText(f'导入待回传 {len(waiting)} 张')
        allowed = self.batch_action_matches()
        if self.saved_handoff:
            self.quick_issue.setVisible(allowed and bool(self.returns_to_issue))
            self.next_scope.setVisible(allowed and bool(self.next_decision or not self.continuation_refs))
        self.primary[0].setVisible(not allowed or (not self.saved_handoff and not waiting and self.primary[0].isEnabled()))
        if self.desk.current is page:
            if self.report is None and page.table.isEnabled():
                text = '本批进度暂未读到  ·  已保存的单据无需重做，点「查询」刷新后继续。'
            elif allowed or not page.table.isEnabled():
                text = self.batch_guide()
            else:
                text = '当前筛选或勾选已改变  ·  可按当前范围办理，恢复原范围后继续整批。'
            self.desk.guidance.setText(text)
            self.desk.guidance.setAccessibleName(text)

    def batch_action_matches(self):
        # The archive selection uses (oid, revision, warehouse). The page's
        # matched keys and the decision board both use (oid, warehouse).
        if not self.signed_batch or not self.saved_handoff:
            return True
        keys = self.decision_refs if self.continuation_refs else {
            (h['oid'], h['warehouse']) for h in self.saved_handoff[1]}
        if not keys.issubset(self.page.matched_keys):
            return False
        return not self.page.checked or keys.issubset(
            (h['oid'],h['warehouse']) for h in self.page.action_heads())

    def reset_handoff(self):
        self.saved_handoff = None
        self.paid_refresh.clear()
        self.preview_notice = ''
        self.continuation_refs.clear()
        self.next_decision = None
        self.decision_refs.clear()
        self.handoff_operations = ()
        self.returns_to_issue = ()
        self.quick_issue.hide()
        self.next_scope.hide()

    def clear_changed_handoff(self, changed):
        if self.saved_handoff and any((h['oid'],h['warehouse']) in changed for h in self.saved_handoff[1]):
            self.reset_handoff()
            self.selection_changed()

    def set_handoff(self, receipt):
        groups = {}
        for item in receipt:
            stage, head = item['stage'], item.get('head')
            if head and stage in ('return', 'operations') and not item.get('no_demand'):
                groups.setdefault(stage, []).append(head)
        if not groups:
            return
        stage = 'operations' if 'operations' in groups else 'return'
        if self.signed_batch:
            from order_keys import execution_reference
            signed = {execution_reference(h)[:5] for h in self.page.fixed_scope or ()}
            if any(execution_reference(h)[:5] not in signed for h in groups[stage]):
                return
        target, caption = ('jst', '计算本批库存分配') if stage == 'operations' else ('operations', '核对本批运营签发')
        self.saved_handoff = (target, groups[stage])
        self.paid_refresh.clear()
        self.preview_notice = ''
        self.continuation_refs.clear()
        self.next_decision = None
        self.returns_to_issue = ()
        if stage == 'return':
            from order_keys import demand_basis
            candidates = [item for item in receipt if item['stage']=='return' and not item.get('no_demand')]
            if candidates and all(item.get('return_digest') and item.get('head') and item['version']==1
                                  and item['changed'] and item['head'].get('kind','normal_model')=='normal_model'
                                  for item in candidates):
                self.returns_to_issue = tuple(dict(item['head'], demand_basis=demand_basis(
                    {'version': item['version'], 'digest': item['return_digest']}, None)) for item in candidates)
        self.quick_issue.setVisible(bool(self.returns_to_issue))
        self.next_scope.setObjectName('' if self.returns_to_issue else 'primary')
        self.next_scope.style().unpolish(self.next_scope)
        self.next_scope.style().polish(self.next_scope)
        self.quick_issue.setText(f'按回传量签发 {len(self.returns_to_issue)} 张')
        self.quick_issue.setToolTip('只核对刚保存的回传版本。需调量、修订或改选仓单请用运营签发。')
        self.handoff_operations = tuple((item['head']['oid'], item['head']['warehouse'], item['version'])
                                        for item in receipt if item['stage']=='operations' and item.get('head') and not item.get('no_demand'))
        warehouses = sorted({h['warehouse'] for h in groups[stage]})
        if stage == 'operations' and len(warehouses) == 1:
            caption = f'办理{warehouses[0]}库存分配'
        self.next_scope.setText(caption)
        self.next_scope.setToolTip(f"继续本次已保存的 {len(groups[stage])} 张仓单 · " + '、'.join(warehouses))
        self.next_scope.show()
        self.selection_changed()

    def prepared_allocation(self):
        if not self.saved_handoff or self.saved_handoff[0] != 'jst':
            return None
        center = self.page.host.production_tasks
        from order_keys import execution_reference
        heads = self.saved_handoff[1]
        key = ('allocation', None, False, tuple(execution_reference(h) for h in heads), self.handoff_operations)
        if all(center.allocation_pending.get((h['oid'], h['warehouse'])) == key for h in heads):
            return center.allocation_routes.get(key)
        return None

    def advance_one_click(self, scope, shared, results):
        """Consume only the complete matching handoff. Decisions still come from saved tasks."""
        if (not self.signed_batch or not self.saved_handoff or self.saved_handoff[0] != 'jst'
                or not scope or scope.updated or scope.retired.is_set() or not scope.versions):
            return
        versions = {(oid, wh): version for oid, wh, version in self.handoff_operations}
        if scope.versions != versions:
            return
        from order_keys import execution_reference
        def key(head):
            return execution_reference(head)[:5]
        expected = {key(head) for head in self.saved_handoff[1]}
        planned = {key(p['head']): p['gid'] for p in shared['payload']['plans']}
        saved = {key(r['head']): r['allocated_gid'] for r in results if r.get('allocated_gid')}
        if (len(expected) != len(results) or set(planned) != expected or saved != planned):
            return
        self.advance_after_allocation(self.handoff_operations, {
            'prepare_platform': True,
            'generated_heads': [{'head': r['head'], 'gid': r['allocated_gid']} for r in results],
        })

    def advance_after_allocation(self, versions, receipt):
        if not versions or self.handoff_operations != versions or not receipt.get('prepare_platform'):
            return
        self.continuation_refs = {(item['head']['oid'], item['head']['warehouse'])
                                  for item in receipt.get('generated_heads', ()) if item.get('gid')}
        if self.continuation_refs:
            self.next_scope.hide()

    def payment_saved(self, heads):
        def same(h):
            return h['oid'], h['warehouse'], h['revision'], h['digest']
        originals = {same(h) for h in self.saved_handoff[1]} if self.saved_handoff else set()
        refs = {(h['oid'], h['warehouse']) for h in heads if same(h) in originals}
        refs &= self.continuation_refs
        if not refs:
            return
        self.paid_refresh.update(refs)
        self.next_scope.hide()
        self.next_decision = None
        self.preview_notice = f'实付已保存 {len(refs)} 张，正在准备采购预览'
        # Never leave the old "待付款" detail on screen after a real COMMIT.
        self.page.query(keep_page=True)

    def update_continuation(self, decisions):
        if not self.continuation_refs:
            if self.saved_handoff and self.saved_handoff[0]=='jst' and self.prepared_allocation():
                entry=next((d for d in decisions.values() if d.key[:2]==('allocation',None) and
                            d.key[4:]==(self.handoff_operations,)),None)
                self.next_scope.setText('核对本批库存分配预览' if entry else '查看本批库存分配进度')
                self.next_scope.setToolTip(entry.scope if entry else '打开原分配作业，不重复拉取库存。')
            return
        candidates = [d for d in decisions.values()
                      if d.warehouse_refs and self.continuation_refs.issuperset(d.warehouse_refs)
                      and not (d.key[0]=='pay-batch' and self.paid_refresh.intersection(d.warehouse_refs))]
        decision = next((d for d in candidates if d.key[0] in ('jst-submit', 'pay-batch')
                         or d.key[0]=='ax' and d.key[2]=='ready'
                         or d.key[0]=='retry' and d.key[1][0]=='paid-preview'), None)
        if not decision:
            decision = next((d for d in candidates if d.key[0] in ('jst-original','jst-preview','jst-review')
                             or d.key[0]=='ax' and d.key[2]=='review'), None)
        if not decision:
            decision = next((d for d in candidates if d.key[0]=='upload-progress'),None)
        previous = self.next_decision
        self.next_decision = decision.key if decision else None
        self.decision_refs = set(decision.warehouse_refs) if decision else set()
        if decision:
            if decision.key[0]=='retry':
                self.preview_notice = '实际付款已保存，采购预览准备未完成，无需重新确认付款。'
            elif decision.key[0]=='ax' and decision.key[2]=='ready':
                self.preview_notice = f'实付已保存，{len(decision.warehouse_refs)} 张采购预览待授权'
            elif decision.key[0]=='upload-progress':
                self.preview_notice = '采购已授权，按原批次继续，无需重复上传。'
            else:
                self.preview_notice = ''
            self.next_scope.setText('查看采购进度（原批次）' if decision.key[0]=='upload-progress'
                                    else f'{decision.action} {len(decision.warehouse_refs)} 张')
            self.next_scope.setToolTip(decision.title+' · '+decision.scope)
            self.next_scope.setEnabled(True)
        elif previous and previous[0] in ('ax','retry','upload-progress'):
            self.preview_notice = ''
        self.next_scope.setVisible(bool(decision))
        self.selection_changed()
        if decision and previous != decision.key and decision.key[0]!='upload-progress' and self.page.isVisible():
            QTimer.singleShot(0, self.page, self.refresh_continuation)

    def refresh_continuation(self):
        if (self.page.isVisible() and self.next_decision and self.next_decision[0]!='upload-progress'
                and not self.page.search.hasFocus()):
            self.page.query(keep_page=True)

    def follow_handoff(self):
        from work_feedback_ui import foreground_check
        action = self.next_scope.text()
        # Checking a cross-page selection or opening the payment page can
        # already require database reads. Acknowledge before either step.
        lead = '文件选择前，正在核对仓单' if action.startswith('批量导入财务付款单') else '正在核对本批范围'
        with foreground_check(self.page.host, f'{lead} · {action}'):
            if not self.batch_action_matches():
                return
            if self.continuation_refs:
                if self.next_decision:
                    self.page.host.home_console.decisions.open(self.next_decision)
                return
            if self.saved_handoff:
                stage, heads = self.saved_handoff
                reopen = self.prepared_allocation()
                if reopen:
                    reopen()
                else:
                    self.desk.open_handoff(stage, heads, allocate=stage == 'jst')

    def review_returns(self):
        from work_feedback_ui import foreground_check
        if not self.returns_to_issue:
            return
        with foreground_check(self.page.host, f'运营签发 · 正在核对 {len(self.returns_to_issue)} 张回传仓单'):
            if self.batch_action_matches():
                from operations_ui import adopt
                adopt(self.page, self.page.host, self.returns_to_issue, initial_returns=True)

    def resume_original(self):
        heads = self.page.action_heads()
        if self.page.checked and not heads:return
        if not heads and self.head:
            heads = [self.head]
        if heads:
            self.page.recover_operation(heads=heads)

    def group_key(self):
        return GROUPS[self.page.view][max(0, self.groups.currentRow())][0]

    def update_cards(self):
        stats = self.report['fulfillment']
        counts, values = stats['counts'], stats['values']
        stage = self.page.view
        alerts = ()
        count = lambda key: f"{counts[key]} 单"
        navigation = self.report.get('navigation_counts')
        if hasattr(self,'pipeline'):
            self.pipeline.setText(stats.get('pipeline',''))
        if navigation is not None and stage != 'history':
            self.desk.update_nav_counts(navigation)
        if stage is None:
            nums = (f"{stats['orders']} 单", f"{stats['unfinished']} 单", f"{stats['stores']} 家", count('attention'))
            alerts = ('全流程异常',) if stats['attention'] else ()
        elif stage == 'history':
            nums = (f"{stats['orders']} 单", count('finished'), count('revised'), count('recheck'))
            self.desk.update_history_count(counts['finished'])
        elif stage == 'payment':
            buying = self.group_key() in ('purchase', 'purchase_review', 'preview', 'unbound') or self.page.status.currentText() in (
                '待建采购', '采购待核对', '可生成采购预览')
            self.primary[0].setVisible(buying)
            nums = (count('pending'), count('payment_check'), count('purchase'), f"{stats['attention']} 单")
            alerts = ('付款采购异常',) if stats['attention'] else ()
        elif stage == 'receipt':
            obs=stats.get('receiving') or {}
            rate=finite_number(obs.get('rate'))
            if not obs.get('known'):
                _, archive_rate=paired(values, 'purchase', 'receipt', 'quantity')
                if not obs and archive_rate is not None:
                    rate=archive_rate*100
            coverage='（部分）' if obs.get('known',0)<obs.get('scope',0) else ''
            nums = (count('pending'), count('partial'),
                    quantity(obs.get('shortage') if obs else stats.get('receipt_short')),
                    f'{rate:.1f}%'+coverage if rate is not None else '待核')
            self.cards.setToolTip(f"收货进度按可核实的 {obs.get('known',0)}/{obs.get('scope',0)} 张仓单已入库合计除以采购合计。"
                                  f"最终少收仅计 {obs.get('closed',0)} 张完成单，不跨款抵扣。观察数据不计入正式实收。")
        else:
            left, right = ('return', 'operations') if stage == 'operations' else ('signed', 'return')
            delta, _ = paired(values, left, right, 'value')
            nums = (count('pending'), total_value(values[left]['value']),
                    total_value(values[right]['value']), currency(delta)) if stage == 'operations' else (
                    count('pending'), count('done'), total_value(values[left]['value']), currency(delta))
        self.cards.set(dict(zip(CARDS[stage], nums)), alerts)

    def show_message(self, message):
        self.message.update_text(message)
        self.message.setVisible(bool(message))

    def show_stage(self):
        if not self.page.stage or not self.page.table.isEnabled():
            return
        self.choose_group('all')
        if self.page.joined.plan:
            with QSignalBlocker(self.page.status):
                self.page.status.setCurrentIndex(self.query_bar.default_status())
            self.page.joined.clear()
        else:self.change_group(None)

    def show_empty(self, title, note=''):
        self.see_stage.hide()
        self.empty_title.setText(title)
        self.empty_text.setText(note)
        self.body.setCurrentIndex(1)
        self.detail.show_order(None)

    def reading(self):
        self.query_bar.refresh()
        self.show_message('')
        self.page_summary.update_text('正在查询仓单')
        self.prev.setEnabled(False)
        self.next_page.setEnabled(False)
        if self.paid_refresh:
            if hasattr(self,'pipeline'):
                self.pipeline.setText(self.preview_notice+'，正在更新本批进度。')
            self.show_empty('实付已保存', '正在刷新原仓单状态，无需再次确认付款。')
        elif self.report is None or not self.page.records:
            self.show_empty('正在查询仓单', '查询完成后会更新清单。')
        self.selection_changed()

    def settling(self):
        self.page_summary.update_text('后台正在更新仓单，稍后自动刷新')
        if self.paid_refresh:
            self.show_empty('实付已保存', '正在更新本批采购进度，清单将自动刷新，无需再次确认付款。')
        elif self.report is None or not self.page.records:
            self.show_empty('正在更新仓单进度', '后台正在保存结果，清单将自动刷新。')

    def failed(self, message):
        from history_read import TrackingChanged
        self.report = None
        self.cards.set(dict.fromkeys(CARDS[self.page.view], '—'))
        if isinstance(message, TrackingChanged):
            title = '实付已保存 · 清单待刷新' if self.paid_refresh else '仓单进度待更新'
            self.show_empty(title, '仓单仍在更新，请稍后点「查询」刷新。已保存的单据无需重做。')
            self.page.note.setText(title)
        else:
            self.show_empty('查询失败', '可调整条件或点「查询」重试。')
        self.show_message(message)
        self.focus()
        self.prev.setEnabled(False)
        self.next_page.setEnabled(False)
        self.page_summary.update_text('')
        self.page_number.setText('—')

    def render(self, data):
        page, table = self.page, self.page.table
        self.paid_refresh.clear()
        self.report = data
        self.upload_bases={tuple(s[0][:2]):s for s in data['fulfillment'].get('pending_uploads',())}
        self.update_cards()
        counts = data['fulfillment']['counts']
        for i, (key, caption) in enumerate(GROUPS[page.view]):
            count = counts[key]
            item = self.groups.item(i)
            if page.view == 'receipt':
                item.setToolTip(caption)
                caption = RECEIPT_FILTERS.get(key, caption)
            item.setText(f'{caption}  {count}' if count is not None and key != 'preview' else caption)
        previous = self.head
        with QSignalBlocker(table):
            table.setRowCount(len(page.records))
            for i, head in enumerate(page.records):
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                check.setCheckState(Qt.CheckState.Checked if order_key(head) in page.checked else Qt.CheckState.Unchecked)
                table.setItem(i, 0, check)
                values = self.row_values(head)
                for c, (field, _, _) in enumerate(self.definitions[1:], 1):
                    result = str(values.get(field) or '—')
                    cell = QTableWidgetItem(result)
                    cell.setToolTip(self.cell_tooltip(head, field, result))
                    if field in NUMERIC:
                        cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if (field == 'attention' and result != '—') or (field.endswith('_state') and '待核' in result):
                        cell.setForeground(QBrush(QColor('#875811')))
                    table.setItem(i, c, cell)
            if page.records:
                focus = next((i for i, h in enumerate(page.records) if previous and order_key(h) == order_key(previous)), 0)
                table.setCurrentCell(focus, 1)
        pages = max(1, (data['count'] + 49)//50)
        self.page_number.setText(f'{page.page + 1} / {pages}')
        self.prev.setEnabled(page.page > 0)
        self.next_page.setEnabled(page.page + 1 < pages)
        self.page_summary.update_text(f"命中 {data['count']} 单 · 本页 {len(page.records)} 单")
        if page.records:
            self.body.setCurrentIndex(0)
        elif not data['scope']:
            self.show_empty('当前查询范围没有仓单', '可扩大日期范围或搜索指定补货单号。')
        elif self.group_key() == 'pending':
            self.show_empty('本环节当前没有待办', '要查已处理的仓单，可保留当前日期和关键字查看本环节全部。')
        else:
            self.show_empty('当前筛选没有命中', '可调整分组、仓库或高级条件。')
        self.see_stage.setVisible(bool(page.stage and not page.records and data['scope']
                                     and (self.group_key()!='all' or page.status.currentIndex()!=self.query_bar.default_status())))
        self.query_bar.refresh()
        self.query_bar.remember()
        self.focus()
        self.paint_upload()

    def uploading(self, head):
        if self.page.view not in (None,'payment'):
            return None
        from upload_presentation import line_for
        return line_for(self.page.host,head)

    def paint_upload(self):
        """Patch visible cells only. Do not re-query or alter the underlying selection."""
        from upload_presentation import active,summary,project
        page=self.page
        if page.view not in (None,'payment') or not self.report or not page.table.isEnabled():
            return
        jobs=active(page.host)
        if not jobs:
            return
        lines,counts=project(jobs,self.upload_bases,self.report['fulfillment']['counts'])
        if not lines:
            return
        for index,(key,caption) in enumerate(GROUPS[page.view]):
            if key in ('human','system','external','purchase_review'):
                self.groups.item(index).setText(f'{caption}  {counts[key]}')
        if hasattr(self,'pipeline'):
            self.pipeline.setText('本范围已授权的采购 · '+summary(lines)+' · 原批结束后更新环节统计')
        with QSignalBlocker(page.table):
            for i,h in enumerate(page.records):
                if not (line:=self.uploading(h)):
                    continue
                fields=self.live_values(line)
                for col,(key,_,_) in enumerate(self.definitions[1:],1):
                    value=fields.get(key)
                    cell=page.table.item(i,col)
                    if cell and value and cell.text()!=value:
                        cell.setText(value)
                        cell.setToolTip(line.reason)
        if self.head and self.uploading(self.head):
            self.detail.show_upload(self.uploading(self.head))

    @staticmethod
    def live_values(line):
        fields={'status':line.status,'purchase_state':line.status,
                'next':'查看原上传批次','note':line.reason}
        if line.po:
            fields['purchase']=line.po
        return fields

    def row_values(self, head):
        values=display_values(head,self.page.view,self.signed_batch,self.next_decision,self.decision_refs)
        if line:=self.uploading(head):
            values.update(self.live_values(line))
        return values

    def cell_tooltip(self, head, field, rendered):
        if (line:=self.uploading(head)) and field in self.live_values(line):
            return line.reason
        if field == 'waiting':
            return '现有订单档案未统一记录进入当前环节的时间。'
        if field == 'stage_value':
            key, _ = current_value(head)
            return STAGE_NAMES[key] + ' · ' + rendered if key else '缺少可靠货值依据'
        if field in ('attention', 'next') and head.get('note'):
            return str(head['note'])
        return rendered

    def focus(self, *_):
        n, records = self.page.table.currentRow(), self.page.records
        if self.page.table.isEnabled():
            self.head = records[n] if 0 <= n < len(records) else None
            self.detail.show_order(self.head)
        self.selection_changed()

    def selection_changed(self):
        page = self.page
        checked = list(page.checked.values())
        if checked:
            outside = sum((h['oid'], h['warehouse']) not in page.matched_keys for h in checked)
            limit = ' · 筛选外 '+str(outside)+' 张不办理' if outside else ''
            stores = {h.get('store') for h in checked} - {None, ''}
            summary = (f"已勾选 {len(checked)} 张" + (f" · {len(stores)} 家" if stores else '') + limit
                       + f" · 签发货值 {total_value(scoped_value(checked, 'signed'))}")
        elif self.head and self.next_applies(self.head) and page.view is None and not self.signed_batch:
            summary = '未勾选 · 继续当前仓单 ' + self.head['name'] + ' · ' + self.head['warehouse']
        elif self.continuation_refs:
            heads = (page.host.home_tasks.data or {}).get('heads', ())
            finished = sum(h.get('status') == '已结束' for h in heads
                           if (h['oid'], h['warehouse']) in self.continuation_refs)
            summary = f'本批 {len(self.continuation_refs)} 张 · 已结束 {finished} 张'
        elif self.saved_handoff:
            target, heads = self.saved_handoff
            summary = f"本批已{'保存回传' if target == 'operations' else '运营签发'} {len(heads)} 张"
        elif page.fixed_scope is not None:
            summary = f'限定 {len(page.fixed_scope)} 张仓单 · 已勾选 0 张'
        else:
            summary = '已勾选 0 张 · 点行查看，勾选办理'
        checked = page.action_heads()
        if page.checked:
            summary = f'本次 {len(checked)} 张 · '+summary
        self.operation_scope.update_text((self.preview_notice+' · ' if self.preview_notice else '')+summary)
        self.detail.setEnabled(page.table.isEnabled())
        ready = page.table.isEnabled() and (not page.checked or bool(checked))
        from fulfillment_data import needs_recheck
        affected = [h for h in (checked or ([self.head] if self.head else []))
                    if needs_recheck(h, page.stage)]
        self.recovery.setVisible(ready and page.view != 'history' and bool(affected))
        self.recovery.setToolTip('；'.join(h['note'] for h in affected if h.get('note')))
        self.next_scope.setEnabled(bool(self.next_decision or self.saved_handoff and (ready or self.prepared_allocation())))
        self.quick_issue.setEnabled(bool(self.returns_to_issue and page.table.isEnabled()))
        if page.view == 'history':
            self.primary[-1].setEnabled(ready and self.head is not None)
        elif page.stage is None:
            self.primary[-1].setEnabled(ready and bool(any(self.next_applies(h) for h in checked)
                                        or not checked and self.head and self.next_applies(self.head)))
        elif page.stage == 'operations':
            adopt = self.buttons['采用回传并运营签发']
            valid_returns = sum(bool(h.get('health', {}).get('return')) for h in checked)
            available = ready and valid_returns > 0
            adopt.setEnabled(available)
            adopt.setText(f'采用回传并运营签发 {valid_returns} 张' if checked else '采用回传并运营签发')
            adopt.setToolTip(f'已勾选 {len(checked)} 张，有效回传 {valid_returns} 张。未回传或版本变化的单独列出，确认后只保存可办理的仓单。')
            exact = checked[0] if len(checked) == 1 else self.head if not checked else None
            self.adjust_operations.setEnabled(ready and bool(exact and
                (exact.get('health', {}).get('return') or exact.get('present', {}).get('operations'))))
            self.adjust_operations.setToolTip('按一张仓单的原运营记录或已确认回传调整，保存前核对差异。')
            importing = page.primary_actions[0]
            importing.setEnabled(ready)
            importing.setText('导入新版运营需求' if any(h.get('present', {}).get('operations') for h in checked) else '导入运营签发单')
            # Selecting another warehouse for issue must not lead to the
            # previously issued warehouse's allocation. Its task stays available.
            if self.saved_handoff and self.saved_handoff[0] == 'jst' and not self.continuation_refs:
                issued = {(h['oid'],h['warehouse']) for h in self.saved_handoff[1]}
                chosen = {(h['oid'],h['warehouse']) for h in checked}
                self.next_scope.setVisible(not page.checked or chosen == issued)
            next_visible = self.saved_handoff is not None and self.next_scope.isVisibleTo(page)
            for control, primary in ((adopt, available and not next_visible),
                                     (importing, not available and not next_visible)):
                name = 'primary' if primary else ''
                if control.objectName() != name:
                    control.setObjectName(name)
                    control.style().unpolish(control)
                    control.style().polish(control)
        elif page.stage == 'payment':
            purchase, paid = self.primary
            self.invoices.setEnabled(ready and (not page.checked or bool(checked)))
            self.verify.setEnabled(ready and bool(checked))
            from daily_batch import purchase_action
            relevant = [h for h in checked if purchase_action(h)]
            lookup = sum(bool(h.get('purchase_history')) for h in relevant)
            purchase.setText('查看原上传批次' if lookup==len(relevant)==1 else '核对勾选仓单的采购范围' if lookup else '勾选单批量生成翱象采购预览')
            cancelled = bool(len(checked)==1 and checked[0].get('cancelled_payment_hold') and checked[0].get('next')=='payment')
            paid.setVisible(cancelled)
            paid.setEnabled(ready and cancelled)
            self.invoices.setVisible(not cancelled)
            self.verify.setVisible(not cancelled)
            if checked:
                purchase.setVisible(bool(relevant) and not cancelled)
            purchase.setEnabled(ready and bool(relevant) and not cancelled)
            self.buttons['核对聚水潭付款资料'].setEnabled(
                ready and bool(checked) and not cancelled and len(relevant)<len(checked))
        elif page.stage == 'receipt':
            self.primary[0].setEnabled(ready and bool(checked))
            self.primary[0].setText('批量同步／恢复原采购')
            self.primary[0].setToolTip('按所选仓单关联的原采购同步实收。已受理的导出沿原任务核对。')
        elif page.stage == 'return':
            self.primary[0].setEnabled(ready)
            name = '' if self.saved_handoff else 'primary'
            if self.primary[0].objectName() != name:
                self.primary[0].setObjectName(name)
                self.primary[0].style().unpolish(self.primary[0])
                self.primary[0].style().polish(self.primary[0])
            title = '导入新版门店回传' if any(h.get('present', {}).get('return') for h in checked) else '导入门店回传单'
            self.primary[0].setText(title)
        self.buttons['勾选本页'].setEnabled(ready and bool(page.records))
        self.buttons['清空勾选'].setEnabled(bool(page.checked))
        self.display_batch_progress()

    def show_checked(self):
        from readable_ui import details
        records = list(self.page.checked.values())
        details(self.page, '勾选的仓单范围', ['补货单号', '门店', '仓', '业务日期', '当前进度'],
                [[h[k] for k in ('number', 'name', 'warehouse', 'day', 'status')] for h in records],
                self.operation_scope.original + '。筛选外仓单仅保留标记。')
        if records and len(records) != len(self.page.action_heads()):
            from interaction_ui import confirm
            if confirm(self.page, '跨筛选办理', f'切换至上表完整的 {len(records)} 张勾选仓单？只切换范围，正式办理仍需核对。'):
                self.desk.switch(self.page.view, source=self.page, heads=records, independent=True, strict=True)

    def show_filtered(self):
        report = self.report
        if not report or not self.page.table.isEnabled():
            return
        from readable_ui import details
        rows = self.page.records
        synopsis = (f"当前筛选 {report['count']} 张仓单 · {report['filtered_stores']} 家门店"
                    + f" · 签发货值 {total_value(report['filtered_value'])}。下表展示当前页，可执行范围以原业务预检为准。")
        details(self.page, '当前筛选范围', ['补货单号', '门店', '仓', '业务日期', '当前进度'],
                [[h[k] for k in ('number', 'name', 'warehouse', 'day', 'status')] for h in rows], synopsis)

    def next_applies(self, head):
        if self.uploading(head):
            return True
        if self.page.view == 'history' or head['warehouse'] == '旧版未标仓':
            return False
        stage = self.page.stage
        next_step = head.get('next')
        if stage is None:
            return next_step is not None
        if stage == 'payment':
            return next_step in ('payment', 'jst_payment', 'jst_generate') or bool(head.get('preview_payment'))
        return next_step == stage or stage == 'receipt' and bool((head.get('platform_purchase') or {}).get('payment_review'))

    def open_detail(self):
        if self.head is not None and self.page.table.isEnabled():
            self.page.open_comparison(self.head)

    def next_order(self):
        if self.head is not None and self.page.table.isEnabled() and self.next_applies(self.head):
            if line:=self.uploading(self.head):
                return self.page.host.aoxiang_workflows.open_queue(line.job)
            self.page.next(self.head)

    def apply_to_selection(self):
        page = self.page
        if not page.checked:
            self.next_order()
            return
        mapping = {'jst_generate': 'jst', 'jst_payment': 'payment'}
        groups = {}
        for head in page.action_heads():
            stage = head.get('next')
            if stage:
                groups.setdefault(mapping.get(stage, stage), []).append(head)
        if not groups:
            return
        if len(groups) == 1:
            stage = next(iter(groups))
        else:
            from PySide6.QtWidgets import QInputDialog
            choices = {f'{TITLES[stage]} · {len(heads)} 张': stage for stage, heads in groups.items()}
            choice, accepted = QInputDialog.getItem(page, '选择本次处理环节', '已勾选仓单的当前进度',
                                                     list(choices), 0, False)
            if not accepted:
                return
            stage = choices[choice]
        self.desk.open_handoff(stage, groups[stage])

    def open_maintenance(self):
        from fulfillment_maintenance import show
        show(self.page)
