"""Allocation presentation mounted on the original result and export actions."""
from PySide6.QtCore import QDate, QSignalBlocker, Qt
from PySide6.QtWidgets import QComboBox, QListWidget, QWidget

from daily_desk import Brief, Indicators, Sections, panel, row, stash
from fulfillment_layout import configure_columns, menus, original_buttons, quantity
from ui_controls import button, label
import jst_results as service
import jst_review as review
import work_repository as wr


COLUMN_DEFS = (
    ('store', '门店／仓单', 240), ('state', '准备情况', 186), ('demand', '运营需求金额', 113),
    ('allocated', '已分配金额', 102), ('reduced', '减少金额', 95), ('reduced_sku', '减量 SKU', 83),
    ('last_export', '最近导出', 145), ('batch', '分配批次', 105), ('rate', '金额满足率', 105),
    ('unallocated', '未安排 SKU', 95), ('jst', '自动下单状态', 135),
)
GROUPS = (('all', '当前范围全部'), ('pending', '待分配订单'), ('ready', '有效分配结果'),
          ('reduced', '存在减量'), ('recover', '待核／需恢复'))
CAPTIONS = ('待分配仓单', '运营需求货值', '实际分配货值', '减少货值',
            '金额满足率', '减量 SKU', '未安排 SKU', '金额待核')


class AllocationLayout:
    def __init__(self, page, desk):
        self.page, self.desk = page, desk
        self.page_no = 0
        self.pages = 1
        self.cached = None
        buttons = original_buttons(page)
        page.legacy_layout_content = stash(page)
        root = page.layout()
        root.setSpacing(7)
        self.cards = Indicators(CAPTIONS, columns=8)
        self.cards.setToolTip('按当前筛选的有效分配汇总。金额满足率为已分配货值 ÷ 运营确认需求货值。')
        root.addWidget(self.cards)
        self.quantity_note = Brief()
        root.addWidget(self.quantity_note)
        dates = menus('日期范围', [
            ('今日订单', lambda: self.set_dates(wr.today(), wr.today())),
            ('全部日期', lambda: self.set_dates('', '')),
        ])
        self.kind = QComboBox()
        for caption, kind in (('补货单', 'normal_model'), ('物料单', 'material'), ('全部类型', 'all'),
                              ('政策订单', 'policy'), ('新店开业', 'opening')):
            self.kind.addItem(caption, kind)
        self.kind.currentIndexChanged.connect(self.change_kind)
        for editor in (page.day, page.end):
            editor.setMaximumWidth(145)
        root.addLayout(row(dates, page.day, label('至'), page.end, page.warehouse, self.kind, page.scope_btn, None, page.refresh_btn))
        root.addWidget(page.search)
        root.addWidget(page.scope_note)
        root.addWidget(page.progress)
        page.status.setMaximumHeight(36)
        root.addWidget(page.status)
        root.addWidget(page.counts)
        left, groups = panel('分配范围')
        groups.addWidget(page.all_batches_btn)
        groups.addWidget(page.batch_btn)
        self.groups = QListWidget()
        self.groups.setObjectName('dailyGroups')
        self.groups.addItems([caption for _, caption in GROUPS])
        self.groups.setCurrentRow(0)
        self.groups.currentRowChanged.connect(self.group_changed)
        groups.addWidget(self.groups, 1)
        groups.addWidget(menus('原批与恢复', [page.continue_btn, page.recovery_btn, page.reallocate_btn]))
        middle, main = panel()
        right, details = panel('分配详情')
        self.focus = label('选中一张仓单查看本次分配。')
        self.focus.setTextFormat(Qt.TextFormat.PlainText)
        self.focus.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details.addWidget(self.focus)
        self.detail_btn = button('查看分配商品和待核依据', self.open_detail)
        self.detail_btn.setEnabled(False)
        details.addWidget(self.detail_btn)
        details.addWidget(menus('订单生成', [page.one_click_btn, page.auto_prepare_btn, page.auto_tasks_btn, page.auto_profiles_btn]))
        details.addWidget(menus('付款核对', [page.payment_all_btn, page.payment_selected_btn]))
        details.addWidget(page.tools_btn)
        folder = Brief(page.folder.text())
        page.folder.textChanged.connect(folder.update_text)
        details.addWidget(label('本次导出目录', 'consoleNote'))
        details.addWidget(folder)
        details.addStretch(1)
        split = Sections(desk, 'allocation', middle, left=left, right=right, sizes=[171, 700, 298])
        page.table.setColumnCount(len(COLUMN_DEFS))
        page.table.setHeaderLabels([title for _, title, _ in COLUMN_DEFS])
        columns = configure_columns(desk, page.table, 'allocation', COLUMN_DEFS, 7)
        main.addLayout(row(label('门店／仓单分配结果', 'consoleHeading'), None, *split.controls(), columns))
        self.page_number = label('1 / 1', 'consoleNote')
        main.addLayout(row(buttons['勾选筛选结果'], buttons['清空勾选'], None,
                           button('上一页', lambda: self.turn(-1)), self.page_number, button('下一页', lambda: self.turn(1))))
        main.addWidget(page.table, 1)
        root.addWidget(split, 1)
        exports = menus('报表与导出', [page.selected_btn, page.evidence_btn, None, page.folder_btn, page.open_btn,
                                  page.retry_btn, page.stop_btn,
                                  ('查看作业消息', lambda: self.show_export_status())])
        work = menus('作业', [page.continue_btn, page.recovery_btn, page.reallocate_btn, None, page.auto_tasks_btn,
                             page.payment_all_btn, page.payment_selected_btn, None,
                             ('查看已勾选仓单', self.show_selection),
                             ('查看筛选外勾选', lambda: self.show_selection(True))])
        footer = QWidget()
        footer.setObjectName('fulfillmentFooter')
        footer.setLayout(row(page.selection, None, exports, work, page.all_btn, page.prepare_btn))
        footer.layout().setContentsMargins(6, 3, 6, 3)
        root.addWidget(footer)
        page.table.currentItemChanged.connect(self.show_detail)
        self.set_kind(page.order_kind)

    def set_dates(self, start, end):
        page = self.page
        if page.worker or page.reviewing:
            return
        page.batch_id = None
        with QSignalBlocker(page.day), QSignalBlocker(page.end):
            for edit, value in ((page.day, start), (page.end, end)):
                edit.setDate(QDate.fromString(value, 'yyyy-MM-dd') if value else edit.minimumDate())
        page.day_changed()

    def set_kind(self, kind):
        with QSignalBlocker(self.kind):
            self.kind.setCurrentIndex(self.kind.findData(kind))

    def change_kind(self):
        self.page.order_kind = self.kind.currentData()
        self.page.batch_id = None
        self.page.scope = None
        self.page.scope_btn.hide()
        self.page.day_changed()

    def group_changed(self):
        self.page_no = 0
        self.page.filter_changed()

    def included(self, record):
        group = GROUPS[max(0, self.groups.currentRow())][0]
        if group == 'all':
            return True
        if group == 'pending':
            return record['state'] not in ('ready', 'zero')
        if group == 'ready':
            return record['state'] in ('ready', 'zero')
        if group == 'recover':
            return record['state'] == 'stale' or bool(record.get('locked'))
        projection = record.get('projection')
        return bool(projection and any(bits[1] for bits in projection['flags'].values()))

    def visible_groups(self, groups):
        limit = 50
        self.pages = max(1, (len(groups) + limit - 1) // limit)
        self.page_no = min(self.page_no, self.pages - 1)
        self.page_number.setText(f'{self.page_no + 1} / {self.pages}')
        return groups[self.page_no * limit:(self.page_no + 1) * limit]

    def turn(self, n):
        target = min(self.pages - 1, max(0, self.page_no + n))
        if target != self.page_no:
            self.page_no = target
            self.page.render()

    def quantities(self, projection, record=None):
        if not projection:
            return ['—', '—', '—', '—']
        rate = projection['rate']
        if record is None:
            return ['—', f'{rate:.1%}' if rate is not None else '—', str(projection['unallocated']), '—']
        return [(record.get('batch_id') or '')[:8] or '—', f'{rate:.1%}' if rate is not None else '—',
                str(projection['unallocated']), '已关联内部单号' if record.get('auto_internal') else '—']

    def refresh(self, rows):
        scope = tuple(service.key(r['head']) for r in rows)
        if self.cached and self.cached[:2] == (id(self.page.data), scope):
            totals = self.cached[2]
        else:
            totals = service.aggregate([r for r in rows if r['state'] in ('ready', 'zero')])
            self.cached = (id(self.page.data), scope, totals)
        rate = totals['rate']
        has_basis = any(r.get('projection') for r in rows if r['state'] in ('ready', 'zero'))
        values = (f"{sum(r['state'] not in ('ready', 'zero') for r in rows)} 单",
                  *(('¥' + review.amount_text(totals, name)) if has_basis and (totals['priced_rows'] or not totals['sku']) else '—'
                    for name in ('demand', 'allocated', 'reduced')),
                  f'{rate:.1%}' if rate is not None else '—',
                  str(totals['reduced_sku']), str(totals['unallocated']), str(totals['unknown']))
        self.cards.set(dict(zip(CAPTIONS, values)))
        amounts = totals['quantities']
        if amounts:
            need, given = amounts
            quantity_rate = f'{given/need:.1%}' if need else '—'
            text = f'运营需求 {quantity(need)} · 实配 {quantity(given)} · 数量满足率 {quantity_rate}'
            if totals['quantity_missing']:
                text += f" · {totals['quantity_missing']} 单无完整数量依据"
        else:
            text = '有效分配数量  —'
        self.quantity_note.update_text(text)

    def show_detail(self, item, *_):
        from jst_results_ui import ROLE
        scope = item.data(0, ROLE) if item is not None else None
        self.detail_btn.setEnabled(item is not None)
        if not isinstance(scope, list):
            self.focus.setText(item.text(0) + '\n' + item.text(1) if item else '选中一张仓单查看本次分配。')
            return
        selected = next((r for r in self.page.records if service.key(r['head']) == tuple(scope)), None)
        if selected is None:
            return
        head = selected['head']
        projection = selected.get('projection') or {}
        basis = '已保存分配的采用仓资料' if projection else '待分配或待核'
        self.focus.setText('\n'.join((
            f"{head['name']} · {head['warehouse']}", head['number'], selected['reason'],
            '分配批次  ' + (selected.get('batch_id') or '—'),
            f"分配顺序  {selected.get('sequence') or projection.get('position') or '—'}",
            '库存依据  ' + basis,
            '历史下单标记  ' + ('有' if selected['locked'] else '无'),
            '最近导出  ' + selected['last_export'],
            '聚水潭内部单号  ' + str(selected.get('auto_internal') or '—'),
        )))

    def show_selection(self, outside=False):
        from readable_ui import details
        visible = {service.key(r['head']) for r in self.page.visible_records()} if outside else set()
        rows = [(r['head'], r['reason']) for r in self.page.records
                if service.key(r['head']) in self.page.chosen - visible]
        details(self.page, '筛选范围外的已勾选仓单' if outside else '已勾选仓单',
                ['补货单号', '门店', '仓', '业务日期', '分配进度'],
                [[h['number'], h['name'], h['warehouse'], h['day'], reason] for h, reason in rows],
                f'共 {len(rows)} 张。变更分配批次或日期范围后重新选择。')

    def show_export_status(self):
        from PySide6.QtWidgets import QDialog, QTextBrowser, QVBoxLayout
        dialog = QDialog(self.page)
        dialog.setWindowTitle('库存分配与导出 · 作业消息')
        dialog.resize(650, 395)
        layout = QVBoxLayout(dialog)
        output = QTextBrowser()
        output.setPlainText(self.page.status.text())
        layout.addWidget(output, 1)
        layout.addWidget(button('关闭', dialog.reject))
        dialog.exec()
        dialog.deleteLater()

    def open_detail(self):
        item = self.page.table.currentItem()
        if item is not None:
            self.page.detail(item)
