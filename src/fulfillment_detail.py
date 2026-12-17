"""Selected warehouse-order concerns, timeline and evidence."""
from datetime import datetime, timedelta, timezone

from PySide6.QtCore import Qt
import receipt_progress as rp
from PySide6.QtWidgets import QFormLayout, QTabWidget, QVBoxLayout, QWidget

from analytics_stage_totals import finite_number
from daily_desk import row
from fulfillment_data import STAGE_NAMES, compare, facts
from ui_controls import button, label


CHINA = timezone(timedelta(hours=8))
NODES = {**STAGE_NAMES, 'jst_order': '聚水潭原单', 'payment': '付款确认', 'purchase': '实际采购'}


def value(value, *, money=False, partial=False):
    current = finite_number(value)
    if current is None:
        return '—'
    text = f'¥{current:,.2f}' if money else format(current.normalize(), 'f')
    return text + ('（部分）' if partial else '')


def stamp(raw):
    if not raw:
        return '—'
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return str(raw)
    local = parsed.astimezone(CHINA) if parsed.tzinfo else parsed
    return local.strftime('%Y-%m-%d %H:%M')


def receipt_comparison(head):
    numbers = compare(head, 'purchase', 'receipt', 'quantity')
    if numbers is None or not facts(head, 'receipt').get('purchase'):
        return None, None
    purchased, arrived = numbers
    breakdown=facts(head,'receipt').get('receipt_breakdown') or {}
    short=finite_number(breakdown.get('short')) if not breakdown.get('pending') else None
    return short, arrived / purchased if purchased else None


def receipt_explanation(head):
    record=facts(head,'receipt')
    data=record.get('receipt_breakdown')
    if not data:
        return ''
    parts=['对照采购' if record.get('purchase') else '对照付款']
    for key,title in (('short','少收'),('extra','多收')):
        if data[key+'_lines']:
            parts.append(f"{title} {data[key+'_lines']} 款 {value(data[key])} 件")
    if data['pending']:
        parts.append(f"{data['pending']} 款数量待核")
    if len(parts)==1:
        parts.append('逐款数量相符')
    return ' · '.join(parts)


def receipt_note(head, comparison, reason):
    """Keep actual platform warnings. Replace only the generic completion disclaimer."""
    from lifecycle_stages import DOCUMENTS_COMPLETE_NOTE
    if not head.get('next') and reason == DOCUMENTS_COMPLETE_NOTE:
        if comparison:
            return '单据已齐 · ' + comparison
        return '单据已齐 · 数量尚未核实，请查看收货依据'
    return '\n'.join(filter(None,(comparison,reason)))


def current_value(head):
    following = head.get('next')
    stages = {
        'return': ('signed',), 'operations': ('return', 'signed'),
        'payment': ('payment', 'allocation', 'operations', 'return', 'signed'),
        'jst_payment': ('jst_order', 'allocation', 'signed'),
        'jst_generate': ('operations', 'return', 'signed'),
        'receipt': ('receipt', 'payment', 'signed'),
        None: ('receipt', 'payment', 'signed'),
    }
    for key in stages.get(following, ('signed',)):
        data = facts(head, key)
        if data.get('value') is not None:
            return key, data
    return None, {}


def node_state(head, key):
    tracking = head.get('platform_tracking') or {}
    available = facts(head, key)
    if key == 'payment' and head.get('kind','normal_model') == 'normal_model':
        from payment_facts import status
        return status(head)
    if key == 'payment':
        if head.get('cancelled_payment_hold'):
            return '取消待重核'
        if head.get('reviewed_payment'):
            return '人工已重核'
    if key == 'signed':
        return '已签发'
    if key == 'model' and available:
        return '已留存'
    if head.get('retained_receipt'):
        if key == 'purchase':
            return '原采购已留存'
        if key == 'receipt':
            return '原实收已归档'
    if key == 'purchase':
        if head.get('purchase_preview_ready'):
            return '采购待授权'
        if head.get('purchase_history'):
            if head['purchase_history'].get('voided'):
                return '已作废，收货待核' if tracking.get('receipt_needs_review') else '原采购已作废'
            return '原采购待核'
        return '已关联原采购' if tracking.get('linked_purchase') else '受理待核' if tracking.get('await_binding') else '待关联' if tracking.get('ax_numbers') else '未记录'
    if key == 'receipt' and tracking.get('receipt_needs_review'):
        return '待重新核对'
    if key == 'receipt' and tracking.get('receipt_partial'):
        return '部分收货'
    if key == 'allocation':
        return '分配已留存，仓资料见分配' if available else '分配结果待核' if head.get('gid') else '未记录'
    if head.get('health', {}).get(key):
        return '已确认'
    if head.get('present', {}).get(key):
        return '待重新核对'
    return '未记录'


def plain(content='', role=None):
    item = label(content, role or '')
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setWordWrap(True)
    item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return item


def form_fields(fields):
    form = QFormLayout()
    form.setContentsMargins(0, 0, 0, 0)
    form.setHorizontalSpacing(8)
    form.setVerticalSpacing(5)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    values = {}
    for name in fields:
        caption = plain(name, 'consoleNote')
        item = plain('—')
        form.addRow(caption, item)
        values[name] = (caption, item)
    return form, values


class OrderDetails(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('fulfillmentDetails')
        self.head = None
        self.heading = plain('订单详情', 'consoleHeading')
        self.identity = plain('', 'consoleNote')
        self.status = plain('', 'fulfillmentOrderStatus')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for field in (self.heading, self.identity, self.status):
            layout.addWidget(field)
        self.prompt = plain('在清单中选择一张仓单。', 'consoleNote')
        layout.addWidget(self.prompt)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName('fulfillmentDetailsTabs')
        self.tabs.tabBar().setObjectName('fulfillmentDetailTabsBar')
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideNone)
        layout.addWidget(self.tabs)
        layout.addStretch(1)

        overview = self.tab('业务摘要')
        self.main_value = plain('—', 'fulfillmentNumber')
        self.value_label = plain('', 'consoleNote')
        overview.addWidget(self.value_label)
        overview.addWidget(self.main_value)
        form, self.values = form_fields((
            '正式签发货值', '回传货值', '运营货值', '回传差额', '运营修正差额',
            '留存分配货值', '聚水潭原单金额', '实付金额', '付款状态', '采购状态',
            '已入库数量', '平台入库金额', '最终少收数量', '收货进度', '待入库数量', '最近同步时间',
            '采购数量', '实收数量', '平台实收入库额', '较采购少收', '实收／采购', '最近同步记录',
        ))
        overview.addLayout(form)
        self.todo = plain('当前待处理', 'consoleRowTitle')
        self.reason = plain('', 'consoleNote')
        self.next_btn = button('处理本单', owner.next_order, True)
        self.receipt_diff_btn = button('查看逐款收货差异',self.receipt_differences)
        self.receipt_diff_btn.hide()
        overview.addWidget(self.todo)
        overview.addWidget(self.reason)
        overview.addWidget(self.receipt_diff_btn)
        overview.addWidget(self.next_btn)
        overview.addStretch(1)

        timeline = self.tab('生命周期')
        self.nodes = {}
        for key, title in NODES.items():
            point = plain(title, 'consoleRowTitle')
            status = plain('', 'consoleNote')
            content = plain('', 'consoleNote')
            action = button('查看', lambda checked=False, stage=key: self.open_node(stage))
            action.setObjectName('fulfillmentSmallAction')
            timeline.addLayout(row(point, None, action))
            timeline.addWidget(status)
            timeline.addWidget(content)
            self.nodes[key] = (status, content, action)
        timeline.addWidget(button('商品级生命周期对照', owner.open_detail))
        timeline.addStretch(1)

        evidence = self.tab('单据与依据')
        self.references = {}
        for key, title in (
            ('signed', '原正式签发单'), ('return', '门店回传单'), ('operations', '运营签发单'),
            ('allocation', '库存分配批次'), ('jst_order', '聚水潭内部订单'), ('payment', '付款资料'),
            ('purchase', '翱象采购单与子单'), ('receipt', '实际收货记录'),
            ('revision', '历史修订'), ('logs', '作业日志'),
        ):
            caption = plain(title, 'consoleRowTitle')
            detail = plain('', 'consoleNote')
            action = button('查看', lambda checked=False, stage=key: self.open_node(stage))
            action.setObjectName('fulfillmentSmallAction')
            evidence.addLayout(row(caption, None, action))
            evidence.addWidget(detail)
            self.references[key] = (detail, action)
        self.full = button('完整单据与历史依据', owner.open_detail)
        evidence.addWidget(self.full)
        evidence.addStretch(1)

    def tab(self, title):
        pane = QWidget(self.tabs)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(7, 7, 7, 7)
        layout.setSpacing(5)
        from PySide6.QtWidgets import QScrollArea, QFrame
        scroller=QScrollArea(self.tabs)
        scroller.setWidgetResizable(True)
        scroller.setFrameShape(QFrame.Shape.NoFrame)
        scroller.setWidget(pane)
        self.tabs.addTab(scroller, title)
        return layout

    def show_order(self, head):
        self.head = head
        self.prompt.setVisible(head is None)
        for field in (self.tabs, self.status, self.identity):
            field.setVisible(head is not None)
        if head is None:
            self.heading.setText('订单详情')
            return
        self.heading.setText(head['name'] + ' · ' + head['warehouse'])
        self.identity.setText(head['day'] + '  ·  ' + head['number'])
        self.status.setText(node_state(head,'purchase') if head.get('purchase_preview_ready') else head['status'])
        self.refresh_summary()
        self.refresh_nodes()
        self.refresh_references()
        if line:=self.owner.uploading(head):
            self.show_upload(line)

    def show_upload(self,line):
        self.status.setText(line.status)
        if 'purchase' in self.nodes:
            self.nodes['purchase'][0].setText(line.status)
        if '采购状态' in self.values and self.owner.page.view=='payment':
            self.values['采购状态'][1].setText(line.status)
        self.todo.setText('采购进度')
        self.todo.show()
        self.reason.setText(line.reason)
        self.reason.show()
        self.next_btn.setText('查看原上传批次')
        self.next_btn.show()

    def refresh_summary(self):
        head, stage = self.head, self.owner.page.view
        tracking = head.get('platform_tracking') or {}
        current, metric = current_value(head)
        money = lambda key: value(facts(head, key).get('value'), money=True, partial=bool(facts(head, key).get('unpriced')))
        self.value_label.setText((NODES[current] + '货值') if current in ('model', 'signed', 'return', 'operations', 'allocation')
                                 else {'jst_order': '聚水潭原单金额', 'payment': '实际付款金额', 'receipt': '平台实收入库额'}.get(current, '阶段货值'))
        self.main_value.setText(value(metric.get('value'), money=True, partial=bool(metric.get('unpriced'))))
        values = {}
        if stage == 'return':
            values = {'正式签发货值': money('signed'), '回传货值': money('return'),
                      '回传差额': self.delta('signed', 'return')}
        elif stage == 'operations':
            values = {'回传货值': money('return'), '运营货值': money('operations'),
                      '运营修正差额': self.delta('return', 'operations')}
        elif stage == 'payment':
            pay = facts(head,'payment')
            paid=pay.get('payable',pay.get('value'))
            values = {'留存分配货值': money('allocation'), '聚水潭原单金额': money('jst_order') if facts(head,'jst_order').get('value') is not None else '未留存',
                      '实付金额': value(paid,money=True) if finite_number(paid) is not None else '实付待核', '付款状态': node_state(head, 'payment'),
                      '采购状态': node_state(head, 'purchase')}
        elif stage == 'receipt':
            gap, rate = receipt_comparison(head)
            values = {'采购数量': value(facts(head, 'purchase').get('quantity')),
                      '实收数量': value(facts(head, 'receipt').get('quantity')),
                      '平台实收入库额': money('receipt'), '较采购少收': value(gap),
                      '实收／采购': f'{rate:.1%}' if rate is not None else '—',
                      '最近同步记录': stamp(tracking.get('receipt_observed_at'))}
            # Manual receipt evidence can be compared to paid lines without a verified PO.
            received = facts(head,'receipt')
            if received.get('receipt_breakdown') and not received.get('purchase'):
                for key in ('较采购少收','实收／采购'):
                    del values[key]
        obs=rp.view(head) if stage=='receipt' else None
        if obs:
            metrics=rp.fields(obs,stamp)
            self.value_label.setText('采购单 '+(obs.get('po') or '待核'))
            self.main_value.setText(metrics['receipt_rate'])
            self.status.setText(metrics['receipt_state'])
            values={caption:metrics[key] for key,caption,_ in rp.COLUMNS if key not in ('receipt_state','receipt_rate')}
        for name, (caption, result) in self.values.items():
            caption.setVisible(name in values)
            result.setVisible(name in values)
            result.setText(values.get(name, ''))
        reason = head.get('note') or tracking.get('detail') or ''
        comparison = receipt_explanation(head)
        show_progress=bool(obs and obs.get('token'))
        self.receipt_diff_btn.setText('查看逐款入库进度' if show_progress else '查看逐款收货差异')
        self.receipt_diff_btn.setVisible(show_progress or bool(comparison and facts(head,'receipt').get('purchase_diff')))
        reason = receipt_note(head,comparison,reason)
        if obs:
            reason='\n'.join(filter(None,(obs.get('reason'),
                '合并采购已归档' if obs.get('group_posted') else '实收已归档'
                if head.get('health',{}).get('receipt') else '仅为进度观察，未登记正式实收。')))
        if stage in (None,'receipt','payment') and tracking.get('linked_purchase'):
            from receipt_continuity import guidance
            detail=guidance(head,obs or rp.view(head))
            if detail:
                reason=detail+('\n实收已归档' if head.get('health',{}).get('receipt') else '\n尚未登记正式实收')
        from order_tracking_refs import lookup_note
        lookup = lookup_note(tracking, self.owner.page.search.text())
        if lookup:
            reason = '\n'.join(filter(None, (lookup, reason)))
        self.todo.setText('查单提示' if lookup else '实收核对' if comparison and not head.get('next') else '当前待处理')
        self.todo.setVisible(bool(reason))
        self.reason.setText(reason)
        self.reason.setVisible(bool(reason))
        cancelled = head.get('next')=='payment' and head.get('cancelled_payment_hold')
        receipt = self.owner.page.stage == 'receipt' and tracking.get('linked_purchase')
        self.next_btn.setText('查看原采购与收货' if receipt else '原单取消付款重核' if cancelled else
                              '查看原上传批次' if head.get('purchase_history') else '处理本单')
        self.next_btn.setVisible(self.owner.next_applies(head))

    def receipt_differences(self):
        head,page=self.head,self.owner.page
        if head is None or not page.table.isEnabled():
            return
        from business_ui import run
        from fulfillment_data import receipt_difference_rows
        from lifecycle_ui import warn
        from readable_ui import details
        obs=rp.view(head) if page.stage=='receipt' else None
        if obs and obs.get('token'):
            from receipt_projection import detail
            try:
                verified=run(page,detail,(page.host.work_repository.path,head),'读取本机采购及入库明细')
            except Exception as exc:
                warn(page,exc)
                return
            rows=[]
            for item in verified['lines']:
                diff=finite_number(item['difference'])
                reason=item['reason'] or ('待核' if diff is None else '多收' if diff>0 else
                       '最终少收' if diff<0 and verified['final'] else '待入库' if diff<0 else '一致')
                rows.append([item['sku'],item['name'] or '名称未提供',item['unit'] or '单位待核',rp.show(item['quantity']),
                             rp.show(item['received']),value(diff) if diff is not None else '待核',
                             rp.show(item['amount'],True),reason])
            details(page,'逐款入库进度 · '+head['number'],['商品编码','商品名称','单位','采购数量','已入库数量',
                            '入库减采购','平台入库金额','状态与原因'],rows,
                    ' · '.join(filter(None,(verified['po'],head['warehouse'],verified['status'],
                        '最近同步 '+stamp(verified.get('observed_at')),verified.get('reason')))))
            return
        receipt=facts(head,'receipt')
        reference='采购' if receipt.get('purchase') else '付款'
        try:
            rows=run(page,receipt_difference_rows,(page.host.work_repository.path,head),'读取逐款收货差异')
        except Exception as exc:
            warn(page,exc)
            return
        display=[]
        for r in rows:
            diff=r['difference']
            display.append([r['sku'] or '待核',r['name'],'依据外' if r['outside'] else value(r['expected']),
                            value(r['received']),'数量待核' if diff is None else '少收' if diff<0 else '多收',
                            value(abs(diff)) if diff is not None else '—'])
        details(page,'逐款收货差异 · '+head['number'],['商品编码','商品名称',reference+'数量','实收数量','核对结果','相差件数'],
                display,f"{head['warehouse']} · 实收第 {receipt['version']} 版 · "+receipt_explanation(head)+
                '。仅列差异与待核商品，缺失数量不按 0 计算。')

    def delta(self, earlier, later):
        a, b = facts(self.head, earlier), facts(self.head, later)
        result = compare(self.head, earlier, later, 'value')
        return value(result[1]-result[0], money=True) if result and not (a.get('unpriced') or b.get('unpriced')) else '—'

    def refresh_nodes(self):
        head = self.head
        for key, (state, content, action) in self.nodes.items():
            fact = facts(head, key)
            state.setText(node_state(head, key))
            parts = []
            if fact.get('saved'):
                parts.append(stamp(fact['saved']))
            if fact.get('version'):
                parts.append(f"V{fact['version']:03d}")
            if fact.get('skus') is not None:
                parts.append(value(fact['skus']) + ' 款')
            if fact.get('quantity') is not None:
                parts.append('数量 ' + value(fact['quantity']))
            if fact.get('value') is not None:
                parts.append(value(fact['value'], money=True, partial=bool(fact.get('unpriced'))))
            earlier = {'return': 'signed', 'operations': 'return'}.get(key)
            if earlier and (difference := self.delta(earlier, key)) != '—':
                parts.append('差额 ' + difference)
            content.setText(' · '.join(parts))
            content.setVisible(bool(parts))
            action.setVisible(key in ('model', 'signed') or bool(fact or head.get('present', {}).get(key)) or
                              (key == 'purchase' and bool((head.get('platform_tracking') or {}).get('ax_numbers') or head.get('purchase_history'))))

    def refresh_references(self):
        head = self.head
        tracking = head.get('platform_tracking') or {}
        revision = head.get('child_revision') or head['revision']
        data = {
            'signed': head['number'] + f' · V{revision:03d}',
            'jst_order': ' · '.join(tracking.get('jst_numbers', ())) or node_state(head, 'jst_order'),
            'purchase': ' · '.join(tracking.get('ax_numbers', ())) or
                        (head.get('purchase_history') or {}).get('order_id') or node_state(head, 'purchase'),
            'allocation': node_state(head, 'allocation'),
            'revision': f'当前 V{revision:03d} · 可查看留存修订',
            'logs': '按本仓单识别有关作业',
        }
        for key, (detail, action) in self.references.items():
            fact = facts(head, key)
            detail.setText(data.get(key) or fact.get('source') or node_state(head, key))
            action.setEnabled(key in ('signed', 'allocation', 'revision', 'logs') or bool(fact)
                              or bool(head.get('present', {}).get(key))
                              or (key == 'jst_order' and bool(tracking.get('jst_numbers')))
                              or (key == 'purchase' and bool(tracking.get('ax_numbers') or head.get('purchase_history'))))

    def open_node(self, key):
        head, page = self.head, self.owner.page
        if head is None or not page.table.isEnabled():
            return
        if key in ('model', 'signed', 'revision'):
            # All three views can reach the editable lifecycle in the same dialog.
            page.open_comparison(head, 'audit' if key == 'model' else 'signed')
        elif key == 'allocation':
            page.open_stage('jst', [head], use_selection=False)
        elif key == 'logs':
            page.logs_for(head)
        elif key == 'purchase':
            page.open_purchase_record(head)
        elif key == 'receipt' and not head.get('present', {}).get('receipt'):
            page.open_receipt_record(head)
        elif key in ('return', 'operations', 'payment', 'receipt') and head.get('present', {}).get(key):
            from lifecycle_ui import Document
            dialog = Document(page, page.host, head, key)
            dialog.exec()
            if dialog.changed:
                page.query(keep_page=True)
            dialog.deleteLater()
        else:
            self.owner.open_detail()
