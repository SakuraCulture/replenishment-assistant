"""The shared catalog, store scope and approval flow for daily policy plans."""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import QDateTimeEdit, QLabel, QLineEdit, QVBoxLayout, QWidget

import policy_revision as revision
import special_plans as plans
from business_ui import run
from daily_desk import Brief, Indicators, menu_button, row
from daily_plan_editor import (HEADERS, HELP, KINDS, DailyPlanEditor, PlanTable, WarehouseDelegate,
                               alert, choice, editable, named, table)
from interaction_ui import confirm
from jst_allocation import number, text
from product_decision_table import ProductTable, decimal_value
from ui_controls import button


class Selection:
    def __init__(self, keys=()):
        self.checked = {}
        self.keys = keys
        self.defaults = {}

    def select(self, keys, *, replace=False):
        if replace:
            self.checked.clear()
        self.checked.update(dict.fromkeys(keys))

    def import_defaults(self, rows):
        for item in rows:
            key = item['sku']
            goal, qty = self.defaults.get(key, (KINDS[0], ''))
            self.defaults[key] = item.get('goal_type', goal), item.get('target', qty)


DIFF = (('store', '门店'), ('sku', '商品'), ('old_type', '原目标类型'), ('new_type', '新目标类型'),
        ('original', '原目标量'), ('target', '新目标量'), ('coverage', '历史覆盖依据'),
        ('old_gap', '原剩余需求'), ('gap', '新剩余需求'), ('old_route', '原供货仓'),
        ('new_route', '新供货仓'), ('labels', '变更类型'), ('stages', '原执行阶段'),
        ('effect', '修订影响'), ('issue', '待核原因'))


class PolicyWorkbenchEditor(DailyPlanEditor):
    allow_warehouse_revision = True
    plan_in_background = True
    parallel_workflow = True
    protect_editor_while_waiting = True

    def __init__(self, parent, catalog, original=None):
        self.path, self.host = parent.path, parent.host
        self.actor = plans.required(parent.actor.text(), '经办人')
        self.plan = original['plan'] if original else None
        self.base = original['version'] if original else 0
        self.draft_key, self.saved = revision.load_draft(self.path, self.plan, self.base, self.actor)
        self.draft_token = None
        self.diff_rows = []
        self.impact_ready = False
        self.target_baseline = {(line['store'], line['sku']): line
                                for line in (original or {}).get('lines', ()) if decimal_value(line['target'])}
        self.target_coverage = {}
        super().__init__(parent, catalog, original)
        self.restore_button.setVisible(self.saved is not None)
        self.layout().itemAt(self.layout().count()-1).layout().insertWidget(1, button('保存草稿', self.save_draft))

    def make_pages(self):
        self.store_picker = Selection()
        self.product_picker = Selection(self.catalog.products)
        page = QWidget()
        layout = QVBoxLayout(page)
        self.name = named(QLineEdit(), '政策名称')
        now = datetime.now(plans.BEIJING).replace(tzinfo=None, microsecond=0)
        self.start = QDateTimeEdit(QDateTime(now))
        self.end = QDateTimeEdit(QDateTime(now + timedelta(days=7)))
        for field in (self.start, self.end):
            field.setCalendarPopup(True)
            field.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
        self.state = named(choice(plans.POLICY_STATES), '政策执行状态')
        self.state.setVisible(bool(self.original))
        layout.addLayout(row(QLabel('政策名称'), self.name, QLabel('开始（北京时间）'), self.start,
                             QLabel('截止（不含）'), self.end, self.state))
        self.detail_summary = Brief()
        self.restore_button = button('继续已保存草稿', self.restore_draft)
        self.restore_button.hide()
        layout.addLayout(row(button('选择商品', self.choose_products), button('选择门店', self.choose_stores),
                             menu_button('导入／模板', (
                                 ('导入商品', lambda: self.import_file(False)),
                                 ('导入逐店目标', lambda: self.import_file(True)),
                                 ('粘贴商品编码', self.paste_codes),
                                 ('下载商品模板', lambda: self.save_template(False)),
                                 ('下载逐店明细模板', lambda: self.save_template(True)))),
                             None, self.restore_button))
        self.indicators = Indicators(('当前配置商品', '当前配置门店', '已有逐店目标', '待展开新组合'))
        layout.addWidget(self.indicators)
        self.config_grid = table('商品目标配置', ('商品名称', '商品编码', '新组合目标类型', '每店默认数量', '已载入目标'),
                                 (320, 155, 150, 135, 100))
        self.config_grid.setSelectionMode(self.config_grid.SelectionMode.ExtendedSelection)
        from joined_policy import plan_bar
        self.config_joined=plan_bar(page,layout,self.config_grid,self.refresh_products,'products',
            scope='在已选商品中显示 · 全部新选商品仍按原范围设置')
        layout.addWidget(self.config_grid, 1)
        self.default_type = choice(KINDS)
        self.default_qty = QLineEdit()
        self.default_qty.setPlaceholderText('每店默认数量')
        layout.addLayout(row(QLabel('新组合默认值'), self.default_type, self.default_qty,
                             button('应用到全部新选商品', lambda: self.set_defaults(False)),
                             button('只应用到高亮商品', lambda: self.set_defaults(True)), None))
        layout.addWidget(self.detail_summary)
        explanation = QLabel('新增商品按每店默认量与所选门店生成组合。已有或导入的逐店目标优先。'+HELP)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.pages.addWidget(page)
        self.make_plan()
        self.scopes = choice(('高亮组合', '全部组合（含筛选外）', '高亮商品的组合', '高亮门店的组合', '当前筛选内全部组合'))
        self.scopes.addItems(('筛选内已勾','全部已勾（含筛选外）'))
        self.bulk_warehouse = choice(('保持供货仓', '随日常', *plans.WAREHOUSES))
        tools = self.pages.widget(1).layout().itemAt(1).layout()
        tools.insertWidget(0, self.scopes)
        tools.insertWidget(3, self.bulk_warehouse)
        self.make_approval()
        self.refresh_products()

    def make_target_grid(self, page):
        area = QWidget(page)
        layout = QVBoxLayout(area)
        layout.setContentsMargins(0, 0, 0, 0)
        caption = '商品决策工作台 · 政策目标调整'
        layout.addWidget(QLabel(caption+' · '+(f'按 V{self.base:03d} 修订' if self.base else '新政策草稿')))
        headers = ('采用', *HEADERS, '原目标量', '原目标覆盖依据', '剩余需求', '目标参考货值')
        self.target_model = PlanTable(headers, area, self.remember)
        groups = {'edited': '已调整目标', 'pending': '资料待核', 'cancelled': '已取消采用',
                  **{kind: kind for kind in KINDS}}
        self.targets = ProductTable(self.target_model, area, scene='policy',
                                    widths=(55, 152, 214, 99, 88, 82, 120, 85, 135, 101, 110),
                                    scope_for=self.target_scope, quick_for=self.target_groups, groups=groups,
                                    numeric={'target': ('目标数量', 4), 'original': ('原目标数量', 7),
                                             'gap': ('剩余需求', 9), 'amount': ('目标参考货值', 10)},
                                    detail_for=self.target_detail, search_for=self.target_search,
                                    pinned=(0, 1, 2), read_only=False)
        view = self.targets.view
        named(view, '逐店商品计划')
        editable(view, 3)
        view.setItemDelegateForColumn(5, WarehouseDelegate(view))
        view.verticalHeader().setDefaultSectionSize(max(40, view.fontMetrics().height()*2+9))
        view.frozen.verticalHeader().setDefaultSectionSize(view.verticalHeader().defaultSectionSize())
        from joined_policy import Marks
        self.batch_marks=Marks(self,self.targets,layout)
        layout.addWidget(self.targets, 1)
        return view, area

    def plan_model(self):
        return self.target_model

    def focus_target(self, row):
        self.targets.focus_source(row, 4)

    def target_scope(self, i):
        (store, _), row, _ = self.review_rows[i]
        return store, row['store_name'] or store, self.target_model.rows[i][5]

    def target_search(self, i):
        (_, sku), _, _ = self.review_rows[i]
        return tuple(item.get('商品条码') or item.get('条码')
                     for item in self.catalog.products.get(sku, {}).values())

    def target_groups(self, i):
        key, _, issue = self.review_rows[i]
        values = self.target_model.rows[i]
        yield values[3]
        if issue or values[4] and decimal_value(values[4]) is None:
            yield 'pending'
        if not values[0] or decimal_value(values[4]) == 0:
            yield 'cancelled'
        if (key, plans.LINE_PLAN) in self.line_edits:
            yield 'edited'

    def target_detail(self, i):
        key, _, _ = self.review_rows[i]
        base = self.target_baseline.get(key, {})
        fact = self.target_coverage.get(key, {})
        row = self.target_model.rows[i]
        return [('门店商品目标', list(zip(self.target_model.headers[1:], row[1:]))),
                ('原版本与执行依据', [('原目标类型', base.get('goal_type')), ('原供货仓', revision.route(base)),
                                 ('原执行阶段', fact.get('stages')), ('待核原因', fact.get('issue')),
                                 ('参考货值口径', '指定仓基本售价 × 目标量')])]

    def generate_rows(self, stores, progress=lambda _: None, cancel=None):
        review, display = super().generate_rows(stores, progress, cancel)
        if self.original:
            details, _, _ = revision.describe(self.path, self.original, self.original, progress, cancel)
            self.target_coverage = {(row['store'], row['sku']): row for row in details}
        for (key, _, _), values in zip(review, display):
            values.extend(self.target_indicators(key, values))
        return review, display

    def target_indicators(self, key, values):
        use, _, _, kind, qty, route, *_ = values
        original = self.target_baseline.get(key)
        facts = self.target_coverage.get(key, {})
        target = decimal_value(qty)
        warehouse = self.catalog.products.get(key[1], {}).get(route, {})
        price = decimal_value(warehouse.get('基本售价'))
        amount = format(price*target, '.2f') if use and price is not None and price > 0 and target is not None else None
        gap = '待核对' if original else '待计算'
        if not use or target == 0:
            gap = '0'
        elif kind == '持有下限':
            gap = '待按库存和在途计算'
        elif original and kind == original['goal_type'] and route == revision.route(original):
            prior_gap = decimal_value(facts.get('gap'))
            if str(qty) == original['target']:
                gap = facts.get('gap') or gap
            elif prior_gap is not None and prior_gap > 0 and target is not None:
                covered = decimal_value(original['target']) - prior_gap
                gap = text(max(Decimal(0), target - covered))
        return [original['target'] if original else None, facts.get('coverage'), gap, amount]

    def remember(self, i, j, value):
        super().remember(i, j, value)
        key = self.review_rows[i][0]
        values = self.target_model.rows[i]
        values[7:] = self.target_indicators(key, values)
        event = self.target_model
        if not getattr(self, 'bulk_editing', False):
            event.dataChanged.emit(event.index(i, 7), event.index(i, 10))

    def make_approval(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.change_filter = choice(('全部记录', '仅变更记录', '仅有执行影响', '仅待核'))
        self.change_filter.currentIndexChanged.connect(self.draw_diff)
        self.change_search = QLineEdit()
        self.change_search.setPlaceholderText('门店 / 商品名称或编码 / 仓单号')
        self.change_search.textChanged.connect(self.draw_diff)
        layout.addLayout(row(self.change_search, self.change_filter))
        self.review_grid = table('发布与修订差异明细', tuple(title for _, title in DIFF),
                                 (160, 195, 104, 104, 85, 85, 155, 100, 100, 95, 95, 100, 125, 180, 180))
        from joined_policy import plan_bar
        self.diff_joined=plan_bar(page,layout,self.review_grid,self.draw_diff,'difference',
            scope='仅查看发布差异 · 发布按全部采用的正量目标核对')
        layout.addWidget(self.review_grid, 1)
        self.selection_note = Brief()
        self.review_grid.selectionModel().currentChanged.connect(self.show_impact)
        layout.addWidget(self.selection_note)
        self.reason = named(QLineEdit('' if self.original else '首次发布'), '发布或修订依据')
        self.reason.setPlaceholderText('修订原因')
        layout.addLayout(row(QLabel('修订原因' if self.original else '发布依据'), self.reason,
                             QLabel('经办人 '+self.actor)))
        self.pages.addWidget(page)

    def load_original(self, data):
        self.name.setText(data['title'])
        for control, key in ((self.start, 'start'), (self.end, 'end')):
            control.setDateTime(QDateTime.fromString(data[key][:19], Qt.DateFormat.ISODate))
        self.state.setCurrentText(plans.execution_state(data))
        for line in data['lines']:
            key = line['store'], line['sku']
            if key not in self.details or Decimal(line['target']):
                self.details[key] = dict(line)
            self.catalog.stores.setdefault(line['store'], {'name': line.get('store_name')})
        self.store_picker.select(line['store'] for line in self.details.values() if Decimal(line['target']))
        if not self.store_picker.checked:
            self.store_picker.select(data['stores'])
        self.refresh_products()

    def load_previous_targets(self, data):
        self.details.clear()
        self.store_picker.select((),replace=True)
        self.product_picker.select((),replace=True)
        for line in data['lines']:
            if not Decimal(line['target']):
                continue
            self.details[line['store'],line['sku']] = dict(line)
            self.catalog.stores.setdefault(line['store'], {'name':line.get('store_name')})
        self.store_picker.select(line['store'] for line in self.details.values())
        self.refresh_products()
        self.error.setText(f'已载入 V{data["version"]:03d} 的目标，批准后将生成新版本')

    def show_step(self, index):
        self.pages.setCurrentIndex(index)
        self.heading.setText(('修订政策' if self.original else '新建政策')+' · '+
                             ('经营目标配置' if index == 0 else '逐店计划核对与发布'))
        self.back.setEnabled(index > 0)
        self.forward.setEnabled(index != 2 or self.impact_ready)
        self.forward.setText(('生成逐店计划','预览修订差异' if self.original else '预览发布范围',
                              '批准修订' if self.original else '核对并发布')[index])
        self.error.clear()
        (self.name, self.grid, self.review_grid)[index].setFocus()

    def forward_step(self):
        index = self.pages.currentIndex()
        try:
            if index == 0:
                plans.required(self.name.text(), '政策名称')
                if self.start.dateTime() >= self.end.dateTime():
                    raise ValueError('截止须晚于开始')
                if self.state.currentText() != '已终止':
                    for key in self.product_picker.checked:
                        default = self.product_picker.defaults.get(key, (KINDS[0], ''))
                        number(default[1], key+' 的每店默认数量')
                if self.original and (self.state.currentText() == '已终止' or not self.store_picker.checked):
                    self.review_rows.clear()
                    self.plan_model().reset([])
                else:
                    self.generate()
            elif index == 1:
                self.prepare_approval()
            else:
                if not self.impact_ready:
                    return
                plans.required(self.reason.text(), '发布或修订依据')
                self.value = self.draft
                self.draft_token = (self.draft_key, self.saved['sha']) if self.saved else None
                self.accept()
                return
            self.show_step(index+1)
        except (ValueError, OSError, RuntimeError) as exc:
            alert(self.error, str(exc))

    def choose_products(self):
        from product_catalog_picker import Picker

        dialog = Picker(self, self.host, preselected=self.product_picker.checked, allow_empty=True,
                        price_basis='purchase', excluded_skus=self.catalog.restricted)
        if dialog.exec():
            self.product_picker.select(dialog.result_values, replace=True)
            self.refresh_products()

    def choose_stores(self):
        from product_strategy_editor import StorePicker
        from product_strategy_ui import roster

        stores = dict(self.catalog.stores)
        for code, profile in roster(self.path).items():
            stores[code] = dict(stores.get(code,{}), **{k:v for k,v in profile.items() if v not in ('',None)})
        self.catalog.stores.update(stores)
        dialog = StorePicker(self, stores, preselected=self.store_picker.checked)
        if dialog.exec():
            self.store_picker.select(dialog.result_values, replace=True)
            self.refresh_products()

    def apply_import(self, rows, detail, source):
        super().apply_import(rows, detail, source)
        self.refresh_products()

    def refresh_products(self):
        stores = self.store_picker.checked
        new = self.product_picker.checked
        counts = Counter(sku for (store, sku), p in self.details.items() if store in stores and Decimal(p['target']))
        keys = tuple(dict.fromkeys((*new, *counts)))
        display = []
        for key in keys:
            item = next(iter(self.catalog.products.get(key, {}).values()), {})
            kind, qty = self.product_picker.defaults.get(key, (KINDS[0], ''))
            display.append((item.get('商品名称') or key, key, kind if key in new else '逐店配置',
                            qty or '待填' if key in new else '—', counts[key]))
        display=self.config_joined.match_cells(display,lambda r:r,lambda r:r[1])
        self.config_grid.model().reset(display)
        self.indicators.set({'当前配置商品': f'{len(keys):,} 款', '当前配置门店': f'{len(stores):,} 家',
                             '已有逐店目标': f'{sum(counts.values()):,} 项',
                             '待展开新组合': f'{len(new)*len(stores)-sum(store in stores and sku in new for store,sku in self.details):,} 项'})
        self.detail_summary.update_text(f'已选 {len(new):,} 款用于展开新目标。' +
                                        (f'原版本 V{self.base:03d} · {self.plan}' if self.original else ''))

    def set_defaults(self, selected):
        try:
            qty = text(number(self.default_qty.text(), '每店默认数量'))
            skus = (self.config_grid.model().rows[index.row()][1]
                    for index in self.config_grid.selectionModel().selectedRows()) if selected else self.product_picker.checked
            keys = [sku for sku in skus if sku in self.product_picker.checked]
            if not keys:
                raise ValueError('请先选择用于展开新组合的商品')
            self.product_picker.defaults.update(dict.fromkeys(keys, (self.default_type.currentText(), qty)))
            self.refresh_products()
            self.error.clear()
        except ValueError as exc:
            alert(self.error, str(exc))

    def bulk(self, enabled=None):
        if self.targets.timer.isActive():
            self.targets.refresh()
        selected = self.targets.selected_rows()
        scope = self.scopes.currentIndex()
        if scope == 1:
            selected = range(len(self.review_rows))
        elif scope in (2,3):
            offset = 1 if scope == 2 else 0
            keys = {self.review_rows[i][0][offset] for i in selected}
            selected = [i for i, (key, _, _) in enumerate(self.review_rows) if key[offset] in keys]
        elif scope == 4:
            selected = sorted(self.targets.proxy.allowed)
        elif scope in (5,6):
            self.batch_marks.update()
            selected=self.batch_marks.indices(scope==5)
        model = self.plan_model()
        try:
            if not selected:
                raise ValueError('请先选择配置范围或高亮目标')
            qty = self.bulk_qty.text().strip()
            goal = self.bulk_type.currentText() if self.bulk_type.currentIndex() else ''
            warehouse = self.bulk_warehouse.currentText() if self.bulk_warehouse.currentIndex() else ''
            if enabled is None:
                if not (qty or goal or warehouse):
                    raise ValueError('请填写数量、目标类型或供货仓')
                if qty:
                    number(qty, '批量数量')
            fields = ((0,enabled),) if enabled is not None else tuple(
                (column,value) for column,value in ((3,goal),(4,qty),(5,warehouse)) if value)
            outside = sum(index not in self.targets.proxy.allowed for index in selected)
            if outside and not confirm(self, '确认批量目标范围',
                                       f'本次将调整 {len(selected):,} 条目标，其中 {outside:,} 条在当前筛选外。'):
                return
            self.bulk_editing = True
            try:
                for index in selected:
                    for column,value in fields:
                        model.rows[index][column]=value
                        self.remember(index,column,value)
            finally:
                self.bulk_editing = False
            model.dataChanged.emit(model.index(min(selected),0),model.index(max(selected),10))
            self.error.setText(f'已修改 {len(selected):,} 条目标')
        except ValueError as exc:
            alert(self.error, str(exc))

    def prepare_approval(self):
        issues = []
        lines, _ = self.prepared_lines(issues)
        active = {line['id'] for line in lines}
        active_stores = {line['store'] for line in lines}
        active_skus = {line['sku'] for line in lines}
        old = self.original
        if not lines and not old:
            raise ValueError('请先采用至少一条有效目标。'+(issues[0][1] if issues else ''))
        self.draft = dict(old or {}, kind='policy', title=self.name.text(), mode=plans.LINE_PLAN,
                          execution='daily', execution_state=self.state.currentText(),
                          start=self.start.dateTime().toString('yyyy-MM-ddTHH:mm:ss'),
                          end=self.end.dateTime().toString('yyyy-MM-ddTHH:mm:ss'))
        if old:
            lines += [dict(line, target='0') for line in old['lines'] if line['id'] not in active]
        self.draft.update(stores=list(dict.fromkeys(line['store'] for line in lines)), lines=lines)
        self.diff_rows, totals, orders = run(self, revision.describe, (self.path, old, self.draft), '核对修订影响')
        self.diff_rows.extend(dict(store=line['store'], sku=line['sku'], name=line.get('name', ''),
                                   store_name=line.get('store_name', ''), labels='待核', issue=issue)
                              for line, issue in issues)
        self.impact_ready = not issues
        counts = ' · '.join(f'{key} {totals[key]:,} 项' for key in
                           ('新增','取消','提高','降低','目标类型','供货仓','超目标覆盖'))
        notes = [f'{self.start.text()} 至 {self.end.text()}（北京时间，截止不含）']
        if old:
            old_stores = {line['store'] for line in old['lines'] if Decimal(line['target'])}
            old_skus = {line['sku'] for line in old['lines'] if Decimal(line['target'])}
            unsigned = sum(stage == '已分配，原单待核' for _,stage in orders.values())
            notes.insert(0, f'V{self.base:03d} → V{self.base+1:03d} · 批准即生效 · {self.state.currentText()}')
            notes.append(f'新增门店 {len(active_stores-old_stores):,} 家 · 移除 {len(old_stores-active_stores):,} 家'
                         f' · 新增商品 {len(active_skus-old_skus):,} 款 · 移除 {len(old_skus-active_skus):,} 款')
            notes.append(f'涉及原仓单 {len(orders):,} 张 · 其中已分配、尚无原单依据 {unsigned:,} 张')
        by_type = Counter(line['goal_type'] for line in lines if Decimal(line['target']))
        scope = f'采用 {len(active_stores):,} 家店 · {len(active_skus):,} 款 · {len(active):,} 项'
        notes.extend((scope + ' · ' + ' / '.join(f'{k} {by_type[k]:,} 项' for k in KINDS), counts))
        if issues or totals['待核']:
            notes.append(f'资料须修正 {len(issues):,} 项 · 原执行依据待核 {totals["待核"]:,} 项')
        self.summary.setText('\n'.join(notes))
        self.draw_diff()

    def draw_diff(self, *_):
        query = self.change_search.text().strip().casefold()
        grouping = self.change_filter.currentIndex()
        rows = []
        for value in self.diff_rows:
            tokens = (value.get('store_name',''), value['store'], value.get('name',''), value['sku'],
                      *value.get('orders', ()))
            if query and query not in ' '.join(tokens).casefold():
                continue
            if ((grouping == 1 and not value['labels']) or (grouping == 2 and not value.get('orders'))
                    or (grouping == 3 and not value['issue'])):
                continue
            rows.append(value)
        def display(a):
            return [str(a.get('store_name') or a['store']), str(a.get('name') or a['sku']),
                    *(a.get(key, '—') or '—' for key,_ in DIFF[2:])]
        self.shown_diff = rows = self.diff_joined.match_cells(rows,display)
        self.review_grid.model().reset([display(a) for a in rows])
        self.selection_note.update_text(f'符合筛选 {len(rows):,} 项 · 点击查看门店编码、SKU 和关联单据')

    def show_impact(self, index, _previous):
        if index.isValid():
            item = self.shown_diff[index.row()]
            self.selection_note.update_text(' · '.join(filter(None, (
                item['store'], item['sku'], '、'.join(item.get('orders', ())),
                item.get('effect'), item.get('issue')))))

    def save_draft(self):
        try:
            payload = dict(title=self.name.text(), state=self.state.currentText(),
                           start=self.start.dateTime().toString('yyyy-MM-ddTHH:mm:ss'),
                           end=self.end.dateTime().toString('yyyy-MM-ddTHH:mm:ss'),
                           stores=list(self.store_picker.checked), skus=list(self.product_picker.checked),
                           details=list(self.details.values()), defaults=self.product_picker.defaults,
                           edits=[(key, edits) for (key,_), edits in self.line_edits.items()],
                           reason=self.reason.text())
            self.saved = revision.save_draft(self.path, self.draft_key, self.plan, self.base, payload, self.actor,
                                             expected=self.saved['sha'] if self.saved else None)
            self.restore_button.show()
            self.error.setText('草稿已保存 · 当前正式版本继续执行')
        except (ValueError, RuntimeError) as exc:
            alert(self.error, str(exc))

    def restore_draft(self):
        _, saved = revision.load_draft(self.path, self.plan, self.base, self.actor)
        if not saved:
            alert(self.error, '当前版本没有可继续的草稿')
            return
        self.saved = saved
        draft = saved['body']['editor']
        self.name.setText(draft['title'])
        self.state.setCurrentText(draft['state'])
        for widget, key in ((self.start, 'start'), (self.end, 'end')):
            widget.setDateTime(QDateTime.fromString(draft[key], Qt.DateFormat.ISODate))
        self.store_picker.select(draft['stores'], replace=True)
        self.product_picker.select(draft['skus'], replace=True)
        self.product_picker.defaults = draft['defaults']
        self.details = {(line['store'],line['sku']): line for line in draft['details']}
        self.line_edits = {(tuple(key),plans.LINE_PLAN): {int(k):v for k,v in edits.items()} for key,edits in draft['edits']}
        self.reason.setText(draft['reason'])
        self.refresh_products()
        self.error.setText('已载入草稿')
