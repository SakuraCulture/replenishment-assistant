"""Inventory allocation with explicit date and stored-batch views."""
from PySide6.QtCore import QDate, QSignalBlocker, Qt
from PySide6.QtWidgets import QComboBox, QDialog, QListWidget, QListWidgetItem, QSizePolicy, QStackedWidget, QTextBrowser, QVBoxLayout, QWidget

from daily_desk import Brief, Sections, panel, row, stash
from fulfillment_detail import form_fields, stamp
from fulfillment_layout import configure_columns, currency, menus, original_buttons, quantity
from fulfillment_widgets import Metrics, compact_query, compact_table, date_caption, date_edit, empty_panel, read_dates
from ui_controls import button, label
import jst_results as service
import jst_review as review
import work_repository as wr


COLUMNS = (
    ('store', '门店／仓单', 189), ('state', '执行状态', 162), ('demand', '需求货值', 95),
    ('allocated', '分配货值', 96), ('reduced', '减少金额', 92), ('reduced_sku', '减量SKU', 80),
    ('last_export', '最近导出', 128), ('batch', '分配批次', 99), ('rate', '金额满足率', 97),
    ('unallocated', '未安排SKU', 96), ('jst', '自动下单状态', 129),
)
ORDER_FILTERS = ('全部订单', '待分配', '已分配', '存在减量', '结果待核')
BATCH_FILTERS = ('全部分配批次', '当前批次', '未完成批次', '待恢复批次', '历史批次')
BATCH_STATES = {'active': '进行中', 'paused': '已暂停', 'complete': '已处理'}
TASK_STATES = {'pending': '待处理', 'failed': '失败待核', 'done': '已处理', 'cancelled': '已结束',
               'waiting': '等待', 'blocked': '待处理', 'needs_review': '待核'}
CAPTIONS = ('涉及仓单', '需求货值', '有效分配货值', '金额满足率')


class AllocationLayout:
    def __init__(self, page, desk):
        self.page, self.desk = page, desk
        self.page_no, self.pages = 0, 1
        self.batch_headers = None
        self.records_by_key = {}
        buttons = original_buttons(page)
        page.legacy_layout_content = stash(page)
        root = page.layout()
        root.setSpacing(6)
        self.cards = Metrics(CAPTIONS, '按日期范围或所选实际批次内的全部仓单汇总。可核金额按有效分配计算。')
        root.addWidget(self.cards)
        self.dates = menus('业务日期', [
            ('今日订单', lambda: self.set_dates(wr.today(), wr.today())),
            ('不限日期', lambda: self.set_dates('', '')),
            ('自定义日期', self.custom_dates),
        ])
        self.kind = QComboBox()
        for name, kind in (('补货单', 'normal_model'), ('物料单', 'material'), ('全部类型', 'all'),
                           ('政策订单', 'policy'), ('新店开业', 'opening')):
            self.kind.addItem(name, kind)
        self.kind.currentIndexChanged.connect(self.change_kind)
        query = QWidget()
        compact_query(query, page.search)
        page.refresh_btn.setText('刷新中')
        page.refresh_btn.setMinimumWidth(page.refresh_btn.sizeHint().width())
        page.refresh_btn.setText('刷新')
        query_row = row(self.dates, page.warehouse, self.kind, page.search, page.scope_btn, page.refresh_btn, spacing=5)
        query_row.setStretch(query_row.indexOf(page.search), 1)
        query.setLayout(query_row)
        root.addWidget(query)

        left, filters = panel('分配范围')
        page.all_batches_btn.setText('按业务日期查询')
        filters.addWidget(page.all_batches_btn)
        self.batch_filter = QComboBox()
        self.batch_filter.addItems(BATCH_FILTERS)
        self.batch_filter.currentIndexChanged.connect(self.show_batches)
        filters.addWidget(self.batch_filter)
        self.batch_list = QListWidget()
        self.batch_list.setObjectName('fulfillmentGroups')
        self.batch_list.itemClicked.connect(self.activate)
        self.batch_list.itemActivated.connect(self.activate)
        filters.addWidget(self.batch_list, 1)

        core, main = panel()
        details, aside = panel('分配依据')
        self.focus = label('在清单中选择仓单。', 'consoleNote')
        self.focus.setTextFormat(Qt.TextFormat.PlainText)
        self.focus.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        aside.addWidget(self.focus)
        form, self.details = form_fields(('实际分配批次', '库存快照', '需求版本', '分配货值', '减量', '执行进度', '历史下单标记', '最近导出'))
        aside.addLayout(form)
        self.detail_btn = button('分配商品和原始依据', self.open_detail)
        self.detail_btn.setEnabled(False)
        aside.addWidget(self.detail_btn)
        aside.addWidget(label('导出目录', 'consoleRowTitle'))
        folder = Brief(page.folder.text())
        page.folder.textChanged.connect(folder.update_text)
        aside.addWidget(folder)
        aside.addStretch(1)

        self.sections = Sections(desk, 'allocation', core, left=left, right=details, sizes=[165, 735, 285])
        compact_table(page.table)
        page.table.setColumnCount(len(COLUMNS))
        page.table.setHeaderLabels([caption for _, caption, _ in COLUMNS])
        header = page.table.header()
        for visual, logical in enumerate((0, 2, 3, 5, 8, 1, 4, 6, 7, 9, 10)):
            header.moveSection(header.visualIndex(logical), visual)
        columns = configure_columns(desk, page.table, 'allocation', COLUMNS, len(COLUMNS), defaults={0, 1, 2, 3, 5, 8})
        self.mode = Brief()
        heading = row(self.mode, *self.sections.controls(), columns)
        heading.setStretch(0, 1)
        main.addLayout(heading)
        self.orders = QComboBox()
        self.orders.addItems(ORDER_FILTERS)
        self.orders.currentIndexChanged.connect(page.filter_changed)
        self.select_page = button('勾选本页', self.check_page)
        exports = menus('导出', [page.all_btn, page.selected_btn, page.evidence_btn, None, page.folder_btn, page.open_btn])
        selection = menus('勾选', [self.select_page, buttons['勾选筛选结果'], buttons['清空勾选']])
        ordering = menus('订单生成', [page.one_click_btn, page.company_btn, page.auto_prepare_btn, page.auto_tasks_btn])
        recovery = menus('恢复', [page.continue_btn, page.recovery_btn, page.retry_btn, page.stop_btn,
                                 ('查看作业消息', self.show_export_status)])
        more = menus('环节工具', [page.batch_btn, page.payment_all_btn, page.payment_selected_btn,
                                  page.auto_profiles_btn, page.tools_btn])
        main.addLayout(row(self.orders, selection, exports, None, ordering, recovery, more))
        from joined_allocation import attach
        attach(page,main)
        self.body = QStackedWidget()
        self.body.addWidget(page.table)
        empty, self.empty_title, self.empty_text = empty_panel()
        self.body.addWidget(empty)
        main.addWidget(self.body, 1)
        self.result_note = Brief()
        self.page_number = label('1 / 1', 'consoleNote')
        self.previous = button('上一页', lambda: self.turn(-1))
        self.following = button('下一页', lambda: self.turn(1))
        self.release_btn = button('终止旧分配并释放占用', lambda:page.terminate_held())
        self.release_btn.hide()
        pagination = row(self.result_note, self.release_btn, self.previous, self.page_number, self.following)
        pagination.setStretch(0, 1)
        main.addLayout(pagination)
        root.addWidget(self.sections, 1)

        page.progress.setMaximumHeight(6)
        root.addWidget(page.progress)
        page.status.setWordWrap(False)
        page.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.summary = Brief()
        self.inspect_btn = button('操作范围', self.inspect_scope)
        page.continue_btn.setText('继续原分配批次')
        for control in (page.prepare_btn, page.continue_btn):
            control.setObjectName('primary')
        footer = QWidget()
        footer.setObjectName('fulfillmentFooter')
        page.prepare_btn.setText('计算库存分配')
        self.platform_btn = button('准备平台下单预览', lambda: page.open_platform_preview())
        self.platform_btn.setEnabled(False)
        actions = row(self.summary, self.inspect_btn, page.adjust_btn, page.reallocate_btn,
                      self.platform_btn, page.prepare_btn, page.continue_btn)
        actions.setStretch(0, 1)
        actions.setContentsMargins(7, 3, 7, 3)
        footer.setLayout(actions)
        root.addLayout(row(page.status, spacing=0))
        root.addWidget(footer)
        page.table.currentItemChanged.connect(self.show_detail)
        self.restore()
        self.refresh_scope()
        self.show_empty('正在查询分配结果')

    def restore(self):
        values = self.desk.pref.get('allocation_query') or {}
        page = self.page
        if not isinstance(values, dict):
            values = {}
        try:
            start, end = read_dates(values.get('start',''), values.get('end',''))
        except (ValueError, AttributeError):
            start = end = ''
        self.apply_dates(start, end)
        with QSignalBlocker(page.warehouse), QSignalBlocker(page.search), QSignalBlocker(self.orders):
            page.warehouse.setCurrentIndex(max(0, page.warehouse.findText(values.get('warehouse') or '全部仓')))
            search = values.get('search')
            page.search.setText(search if isinstance(search, str) else '')
            group = values.get('order_filter', 0)
            self.orders.setCurrentIndex(group if type(group) is int and 0 <= group < len(ORDER_FILTERS) else 0)
        kind = values.get('kind')
        if self.kind.findData(kind) != -1:
            page.order_kind = kind
        self.set_kind(page.order_kind)

    def remember(self):
        page = self.page
        if page.scope is not None or page.batch_id:
            return
        start, end = page.date_range()
        record = dict(start=start, end=end, warehouse=page.warehouse.currentText(), search=page.search.text(),
                      kind=page.order_kind, order_filter=self.orders.currentIndex())
        if self.desk.pref.get('allocation_query') != record:
            self.desk.pref['allocation_query'] = record
            self.desk.save_timer.start()

    def apply_dates(self, start, end):
        page = self.page
        with QSignalBlocker(page.day), QSignalBlocker(page.end):
            for edit, value in ((page.day, start), (page.end, end)):
                edit.setDate(QDate.fromString(value, 'yyyy-MM-dd') if value else edit.minimumDate())

    def set_dates(self, start, end):
        if self.page.worker or self.page.reviewing:
            return
        self.page.batch_id = None
        self.apply_dates(start, end)
        self.page.day_changed()

    def custom_dates(self):
        page = self.page
        dialog = QDialog(page)
        dialog.setWindowTitle('分配查询日期')
        layout = QVBoxLayout(dialog)
        date_from, date_to = page.date_range()
        start, end = date_edit(date_from, '起始 YYYY-MM-DD'), date_edit(date_to, '截止 YYYY-MM-DD')
        layout.addLayout(row(start, label('～'), end))
        error = label('', 'consoleNote')
        layout.addWidget(error)

        def apply():
            try:
                first, last = read_dates(start.text(), end.text())
            except ValueError:
                error.setText('请输入有效日期，起始日期应早于或等于截止日期。')
                return
            dialog.accept()
            self.set_dates(first, last)

        layout.addLayout(row(None, button('应用', apply, True), button('取消', dialog.reject)))
        dialog.exec()
        dialog.deleteLater()

    def set_kind(self, kind):
        with QSignalBlocker(self.kind):
            self.kind.setCurrentIndex(self.kind.findData(kind))

    def change_kind(self):
        self.page.order_kind = self.kind.currentData()
        self.page.batch_id = None
        self.page.scope = None
        self.page.scope_btn.hide()
        self.page.day_changed()

    def refresh_scope(self):
        page = self.page
        start, end = page.date_range()
        self.dates.setText(date_caption(start, end))
        self.dates.setToolTip('业务日期范围')
        self.dates.setEnabled(not page.batch_id and not (page.worker or page.reviewing))
        mode = '实际批次 ' + page.batch_id[:8] if page.batch_id else '按业务日期查询'
        if page.scope is not None:
            mode += f' · 限定 {len(page.scope)} 张'
        self.mode.update_text(mode)
        if page.data is None:
            return
        headers = page.data.get('batch_headers', [])
        if self.batch_headers != headers:
            self.batch_headers = headers
            self.show_batches()
        else:
            self.mark_current_batch()
        self.remember()

    def mark_current_batch(self):
        with QSignalBlocker(self.batch_list):
            item = next((self.batch_list.item(i) for i in range(self.batch_list.count())
                         if self.batch_list.item(i).data(Qt.ItemDataRole.UserRole) == self.page.batch_id), None)
            self.batch_list.setCurrentItem(item)

    def show_batches(self, *_):
        self.batch_list.clear()
        group = self.batch_filter.currentIndex()
        for header in self.batch_headers or []:
            counts = header['counts']
            remaining = counts.get('pending', 0) + counts.get('failed', 0)
            status = header['status']
            batch_id = header['batch_id']
            if group and not (group == 1 and (batch_id == self.page.batch_id or status == 'active')
                              or group == 2 and remaining or group == 3 and status == 'paused' and remaining
                              or group == 4 and status == 'complete'):
                continue
            caption = BATCH_STATES.get(status, status)
            created = stamp(header['created'])
            item = QListWidgetItem(created[5:] + '  ' + caption)
            item.setData(Qt.ItemDataRole.UserRole, batch_id)
            item.setToolTip(header['label'] + '\n批次 ' + batch_id + f'\n{caption} · 待处理 {remaining} 张')
            self.batch_list.addItem(item)
        if not self.batch_list.count():
            item = QListWidgetItem('没有符合条件的批次')
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.batch_list.addItem(item)
        self.mark_current_batch()

    def activate(self, item):
        batch = item.data(Qt.ItemDataRole.UserRole)
        if batch:
            self.page.activate_batch(batch)

    def included(self, record):
        group = self.orders.currentIndex()
        if group == 0:
            return True
        state = record['state']
        if group == 1:
            return state in ('pending', 'waiting')
        if group == 2:
            return state in ('ready', 'zero')
        if group == 4:
            return state == 'stale'
        projection = record.get('projection')
        return bool(projection and any(bits[1] for bits in projection['flags'].values()))

    def visible_groups(self, groups):
        self.pages = max(1, (len(groups)+49)//50)
        self.page_no = min(self.page_no, self.pages-1)
        self.page_number.setText(f'{self.page_no+1} / {self.pages}')
        self.previous.setEnabled(self.page_no > 0)
        self.following.setEnabled(self.page_no + 1 < self.pages)
        return groups[self.page_no*50:(self.page_no+1)*50]

    def turn(self, amount):
        target = min(self.pages-1, max(0, self.page_no+amount))
        if target != self.page_no:
            self.page_no = target
            self.page.render()

    def check_page(self):
        from jst_results_ui import CHECKED
        table = self.page.table
        for i in range(table.topLevelItemCount()):
            table.topLevelItem(i).setCheckState(0, CHECKED)

    def align_values(self, group):
        for item in (group, *(group.child(i) for i in range(group.childCount()))):
            for col in (2, 3, 4, 5, 8, 9):
                item.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def quantities(self, projection, record=None):
        rate = projection['rate']
        values = [f'{rate:.1%}' if rate is not None else '—', str(projection['unallocated'])]
        if record is None:
            return ['—', *values, '—']
        if record.get('hold_token'):
            # A protected allocation is historical. Its rate cannot describe the new demand.
            values = ['—', '—']
        return [(record.get('batch_id') or '')[:8] or '—', *values,
                '已关联内部单号' if record.get('auto_internal') else
                '待人工核对下单' if record.get('one_click_pending') else '—']

    def refresh(self, _rows):
        data = self.page.data
        if self.desk.current is self.page and 'navigation' in data:
            from fulfillment_data import navigation_counts
            from order_tracking_refs import matches
            wh = self.page.warehouse.currentText() if self.page.warehouse.currentIndex() else ''
            terms = self.page.search.text().lower().split()
            self.desk.update_nav_counts(navigation_counts(
                h for h in data['navigation'] if (not wh or h['warehouse'] == wh)
                and (not terms or matches(h, terms, ('name','store','warehouse','number')))))
        metric = data['metrics']
        rate = metric['rate']
        self.records_by_key = {service.key(r['head']): r for r in data['records']}
        priced = metric['priced_rows']
        known_zero = any(r.get('projection') for r in data['records'] if r['state'] == 'zero') and not metric['sku']
        values = (f"{len(data['records'])} 单", *(('¥' + review.amount_text(metric, k) if priced or known_zero else '—')
                                                for k in ('demand', 'allocated')),
                  f'{rate:.1%}' if rate is not None else '—')
        self.cards.set(dict(zip(CAPTIONS, values)))
        quantities = metric['quantities']
        need, actual = quantities or (None, None)
        pending = (f"待核需求 {quantity(metric['pending_demand'])} 件（{metric['quantity_missing']} 行）。"
                   if metric.get('quantity_missing') else '')
        self.cards.setToolTip(f"按日期或实际批次汇总。已核运营需求 {quantity(need)}，实配 {quantity(actual)}。"
                              f"{pending}金额待核 {metric['unknown']} 款。金额满足率按已计价范围计算。")
        self.remember()

    def show_empty(self, title, description=''):
        self.empty_title.setText(title)
        self.empty_text.setText(description)
        self.body.setCurrentIndex(1)
        self.show_detail(None)

    def display_results(self, visible_rows):
        page = self.page
        self.held = {service.key(r['head']):r for r in visible_rows if r.get('hold_token')}
        cue = f' · {len(self.held)} 张旧分配待交接，单独勾选后可核对占用' if self.held else ' · 点行查看，勾选办理'
        self.result_note.update_text(f"查询 {len(page.records)} 单 · 命中 {len(visible_rows)} 单 / "
                                     f"{len({r['head']['store'] for r in visible_rows})} 家"+cue)
        if visible_rows:
            self.body.setCurrentIndex(0)
            self.show_detail(page.table.currentItem())
            return
        if not page.records:
            self.show_empty('当前查询没有仓单', '可扩大日期或选择其他实际分配批次。')
        else:
            self.show_empty('当前筛选没有命中', '可调整门店、供货仓及状态筛选。')

    def show_detail(self, item, *_):
        from jst_results_ui import ROLE
        choice = item.data(0, ROLE) if item is not None else None
        found = self.records_by_key.get(tuple(choice)) if isinstance(choice, list) else None
        self.detail_btn.setEnabled(item is not None)
        if not found:
            self.focus.setText(item.text(0) if item is not None else '在清单中选择一张仓单。')
            for caption, value in self.details.values():
                caption.hide()
                value.hide()
            return
        head = found['head']
        self.focus.setText(head['name'] + ' · ' + head['warehouse'] + '\n' + head['day'] + ' · ' + head['number'])
        projection = found.get('projection') or {}
        demand = projection.get('return') or {}
        version = demand.get('version')
        basis = projection.get('bid') or (self.page.data or {}).get('batch_stock_keys', {}).get(head['warehouse'])
        task = found.get('assignment_task') or {}
        status = TASK_STATES.get(task.get('status'), task.get('status')) or ''
        flag = projection.get('flags') or {}
        amounts = projection.get('amounts', {})
        priced = projection.get('priced_rows')
        partial = any(bits[2] for bits in flag.values())
        data = {
            '实际分配批次': found.get('batch_id') or self.page.batch_id or '—',
            '库存快照': basis or '—',
            '需求版本': ('旧 ' if found.get('hold_token') else '') + ('运营签发' if projection.get('demand_stage') == 'operations' else '门店回传') + f' V{version:03d}' if type(version) is int else '—',
            '分配货值': currency(amounts.get('allocated'), partial) if priced and found['state'] == 'ready' else
                        currency(0) if found['state'] == 'zero' else '—',
            '减量': f'{sum(bits[1] for bits in flag.values())} 款' if projection else '—',
            '执行进度': ' · '.join(filter(None, (status, task.get('message') or found['reason']))),
            '历史下单标记': '有' if found['locked'] else '无',
            '最近导出': found['last_export'],
        }
        for key, (caption, item) in self.details.items():
            caption.show()
            item.show()
            item.setText(data[key])

    def update_actions(self, visible, all_exports, chosen_exports):
        page = self.page
        busy = bool(page.worker or page.reviewing or page.reading)
        batch = bool(page.batch_id)
        page.continue_btn.setVisible(batch)
        page.prepare_btn.setVisible(not batch)
        page.all_batches_btn.setEnabled(batch and not busy)
        self.batch_list.setEnabled(not busy)
        self.dates.setEnabled(not batch and not busy)
        self.select_page.setEnabled(bool(visible) and not busy)
        outside = len(page.chosen - visible)
        chosen = page.chosen & visible
        held = getattr(self,'held',{})
        single = held.get(next(iter(chosen))) if len(chosen)==1 else None
        can_replace = bool(single and not batch and not single['locked'] and not single.get('replacement_blocker')
                           and single['state']=='stale' and not single.get('paid_correction'))
        # Only for this exact single eligible selection do both buttons open the same preview.
        page.reallocate_btn.setVisible(not can_replace)
        page.prepare_btn.setText('按新需求重新分配' if can_replace else '计算库存分配')
        page.prepare_btn.setToolTip('先预览新分配。确认保存时交接旧占用，取消预览保留旧占用。' if can_replace else '')
        picked=[r for r in page.visible_records() if service.key(r['head']) in chosen] if chosen else []
        paid=sum(bool(r.get('paid_correction')) for r in picked)
        fresh=sum(r['state'] in ('pending','stale') and not r.get('paid_correction')
                  and not r['locked'] and not r.get('replacement_blocker') for r in picked)
        if not batch and paid:
            page.prepare_btn.setText(f'计算新分配（{fresh}单）' if fresh else f'按原批更正（{paid}单）')
            page.reallocate_btn.setVisible(bool(fresh))
        self.release_btn.setVisible(bool(single))
        self.release_btn.setEnabled(bool(single) and not busy and not page.closing)
        if single:
            self.release_btn.setText(f"终止旧分配并释放 {single['held_quantity']} 件占用")
            self.release_btn.setToolTip(single['head']['number']+' · '+single['reason']+' 仅限确认未发送的旧分配。')
        scope = f'本次勾选 {len(chosen)} 张' + (f' · 实际批次 {page.batch_id[:8]}' if batch else '')
        if paid and not batch:
            scope+=f' · 新分配 {fresh} 张 · 原批更正 {paid} 张'
        if outside:
            scope += f' · 筛选外 {outside} 张不办理'
        eligible = chosen_exports if page.chosen else all_exports
        self.summary.update_text(scope + (f' · 可导出 {eligible} 份' if page.chosen else f' · 筛选内可导出 {eligible} 份'))
        self.inspect_btn.setEnabled(page.data is not None and not busy)

    def inspect_scope(self):
        page = self.page
        dialog = QDialog(page)
        dialog.setWindowTitle('库存分配 · 操作范围')
        layout = QVBoxLayout(dialog)
        choice = QComboBox()
        choice.addItems(['已勾选仓单', '当前筛选结果'])
        if page.batch_id:
            choice.addItem('当前实际分配批次')
        if not page.chosen:
            choice.setCurrentIndex(1)
        layout.addWidget(choice)
        summary = label('', 'consoleNote')
        layout.addWidget(summary)
        from business_ui import grid
        table, model = grid(dialog, ['补货单号', '门店', '仓', '导出资格', '处理依据'])
        layout.addWidget(table, 1)
        def use_checked():
            if not page.chosen or choice.currentIndex() or page.reading or page.worker or page.reviewing:
                return
            heads = [dict(r['head']) for r in page.records if service.key(r['head']) in page.chosen]
            if len(heads) != len(page.chosen):
                return
            dialog.accept()
            self.desk.switch('jst', source=page, heads=heads, independent=True, strict=True)
        use_all = button('确认使用完整勾选范围', use_checked)
        layout.addLayout(row(None, use_all, button('关闭', dialog.reject)))

        def update():
            index = choice.currentIndex()
            use_all.setVisible(index == 0 and bool(page.chosen))
            visible = page.visible_records() if index == 1 else [
                r for r in page.records if index == 2 or service.key(r['head']) in page.chosen]
            entries = [r for r in visible if r.get('gid') and r['state'] == 'ready']
            total = service.aggregate(entries)
            money = currency(total['allocated'], bool(total['unknown'])) if total['priced_rows'] else '—'
            stores = len({r['head']['store'] for r in visible})
            summary.setText(f'{len(visible)} 张仓单 · {stores} 家门店 · 可导出 {len(entries)} 份 · 可核分配货值 {money}')
            model.replace([[r['head']['number'], r['head']['name'], r['head']['warehouse'],
                            '可导出' if r.get('gid') and r['state'] == 'ready' else '暂不可导出', r['reason']] for r in visible])

        choice.currentIndexChanged.connect(update)
        update()
        dialog.resize(820, 415)
        dialog.exec()
        dialog.deleteLater()

    def show_export_status(self):
        dialog = QDialog(self.page)
        dialog.setWindowTitle('库存分配与导出 · 作业消息')
        dialog.resize(650, 365)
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
