"""Batch review backed by the original results, signing and merchandise tools."""
from contextlib import closing

from PySide6.QtCore import QObject, QSignalBlocker, Qt, Slot, QEvent
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QComboBox, QHeaderView, QLabel, QLineEdit, QListWidget, QStyle,
    QStyledItemDelegate, QStyleOptionViewItem, QTableWidgetItem, QWidget,
)

from aoxiang_ui_common import Call
from business_flow import review_state
from daily_desk import Brief, Indicators, Sections, menu_button, panel, row
from daily_tables import TONES
from final_list_insights import (COVERAGE_HELP, ZERO, depth, effective_daily, holding, numeric, protection_days)
from preissue import draft_needs_review, product_block
from supply_review import assess
import result_semantics as sem
import review_amounts
from scheduled_snapshots import fields_for, head_for
from ui_controls import button, label

CHECK, STATE, SIGNED, DEPTH, COVERED, DELTA, MANUAL, CODE = range(14, 22)
PINNED_COLUMNS = (CHECK, 0, 1)
GROUPS = (
    ('all', '全部门店'), ('complete', '计算完成'), ('ready', '正常待签发'),
    ('draft', '调整待核对'), ('review', '经营待核'), ('blocking', '执行阻断'), ('failed', '计算失败'),
    ('budget', '预算未满足'), ('over', '高库存深度'), ('out', '缺货保障不足'),
    ('manual', '人工调整'), ('new', '新品安排'), ('policy', '政策待核'), ('signed', '本日已签发'),
)
VIEWS = (
    ('常规审核', (*PINNED_COLUMNS, 4, STATE, 11, 7, SIGNED)),
    ('资金审核', (*PINNED_COLUMNS, 2, 3, 4, 7, 8, DELTA, 13, 5, 6)),
    ('库存深度', (*PINNED_COLUMNS, 4, DEPTH, COVERED, 11)),
    ('风险核对', (*PINNED_COLUMNS, STATE, 9, 11, COVERED, SIGNED)),
    ('全部字段', tuple(range(CODE+1))),
)


def collect_rows(result, draft=None):
    rows = result['rows']
    # The draft is a complete overlay, including removal of a prior edit.
    # Use it for the shortage badges only. Saved costs and coverage stay frozen.
    edits = (draft or {}).get('edits', result.get('preissue', {}).get('edits', {}))
    metrics = dict.fromkeys(('risk', 'under', 'over', 'out', 'out_covered', 'out_unplanned', 'inbound_covered',
                             'inbound_short', 'out_no_inbound', 'out_pending', 'admission', 'strategy_risk'), 0)
    before = after = demand = ZERO
    for record in rows:
        metrics['risk'] += bool(sem.inbound_risk(record))
        metrics['admission'] += bool(record.get('_meta', {}).get('admission', {}).get('reasons'))
        if not sem.work_eligible(record):
            continue
        saved = sem.order_quantity(record)
        available, count = numeric(record.get('K')), numeric(saved)
        if available is not None and available <= 0:
            metrics['out'] += 1
            edit = edits.get(record['E'], {})
            auto = record.get('_preissue', {}).get('automatic_quantity', saved)
            planned = numeric(edit.get('quantity', auto))
            if record.get('_source') == '资料匹配' and product_block(record):
                planned = ZERO
            if planned is not None and planned > 0:
                metrics['out_covered'] += 1
            elif planned == 0:
                supply = assess(record, planned, edit)
                if supply.group:
                    metrics[supply.group] += 1
                    metrics['out_unplanned'] += supply.unplanned
        metrics['strategy_risk'] += bool((record.get('_product_limit') or {}).get('problem'))
        if record.get('_source') != '资料匹配':
            continue
        held, daily, price = holding(record), effective_daily(record), numeric(record.get('V'))
        target, post = protection_days(record), held + count if held is not None and count is not None else None
        days = depth(post, daily)
        if days is not None and target is not None:
            metrics['under'] += days < target
            metrics['over'] += days > target
        if days is not None and daily > 0 and price is not None and price > 0:
            before += held * price
            after += post * price
            demand += daily * price
    return {**metrics, 'before': before, 'after': after, 'demand': demand, 'money': review_amounts.summarize(rows)}


def shortage_note(metrics):
    return (f"当前缺货 {metrics['out']:,} 款 · 有拟签发量 {metrics['out_covered']:,} 款\n"
            f"在途已覆盖，待到货 {metrics.get('inbound_covered', 0):,} 款 · "
            f"缺货且未安排补货 {metrics.get('out_unplanned', 0):,} 款"
            f"（其中在途不足 {metrics.get('inbound_short', 0):,} 款） · "
            f"缺货保障待核 {metrics.get('out_pending', 0):,} 款\n"
            "缺货总数含无动销等未列入缺货待办的商品。在途衔接风险另行核对。")


def collect(path, work, day, read_headers, read_context, warehouse_repo, cancel, drafts=None):
    from work_repository import read_connection, loads
    signed, profiles, scenes, current = None, None, None, None
    if read_headers or read_context:
        with closing(read_connection(path)) as db:
            if read_headers:
                signed = {store: revision for store, revision in db.execute(
                    "SELECT store,current FROM normal_orders WHERE day=? AND kind='normal_model'", (day,))}
            if read_context:
                from holiday_scenes import all_scenes
                tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                profiles = ({code: loads(body) for code, body in db.execute('SELECT code,payload FROM store_profiles')}
                            if 'store_profiles' in tables else {})
                scenes = [s for s in all_scenes(db) if s['enabled'] and s['prep']<=day<=s['end']] if 'holiday_scenes' in tables else []
    if warehouse_repo:
        from warehouse_catalog import metadata
        current = {wh: metadata(value) for wh,value in warehouse_repo.catalogs().items()}
    details = {}
    for code, result in work.items():
        if cancel():
            break
        draft = (drafts or {}).get(code)
        details[code] = (result, collect_rows(result, draft), draft)
    return details, signed, profiles, scenes, current


def money_with_head(head, projection):
    if head is not None:
        return review_amounts.from_head(head), head['risk_count']
    if projection is not None:
        return projection['money'], projection['risk']
    return None, 0


class ReviewCheck(QStyledItemDelegate):
    """Center the native checkbox and use the same position for mouse input."""

    def indicator(self, option):
        return option.widget.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator,
                                                      option, option.widget)

    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        style = cell.widget.style()
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, cell, painter, cell.widget)
        if not cell.features & QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator:
            return
        mark = self.indicator(cell)
        mark.moveCenter(cell.rect.center())
        cell.rect = mark
        state = QStyle.StateFlag
        cell.state &= ~(state.State_On | state.State_Off | state.State_NoChange)
        cell.state |= state.State_On if cell.checkState == Qt.CheckState.Checked else state.State_Off
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck, cell, painter, cell.widget)
        painter.save()
        painter.setPen(QColor('#94ABAE' if cell.state & state.State_Enabled else '#D4E0E2'))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(mark.adjusted(0, 0, -1, -1), 2, 2)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        cell.rect = cell.rect.translated(cell.rect.center() - self.indicator(cell).center())
        return super().editorEvent(event, model, cell, index)


class ReviewPage(QObject):
    def __init__(self, desk):
        super().__init__(desk)
        self.h = h = desk.host
        self.desk = desk
        self.legacy, page = desk.page(h.overview_page)
        self.table = h.overview
        self.checked, self.projections, self.signed, self.profiles, self.scenes = set(), {}, {}, {}, []
        self.flags = {}
        self.pending = None
        self.catalogs_current = None
        self.failed_projections = {}
        self.signed_day = None
        self.generation, self.header_generation, self.context_generation = 0, None, None
        self.summary, self.problem_count, self.error = '', 0, ''
        self.kpis = Indicators(('预算前可补需求', '本次安排', '未满足需求', '人工改量最终货值', '较自动增减', '新品货值'))
        self.kpis.values['人工改量最终货值'].setToolTip(review_amounts.MANUAL_HELP)
        self.kpis.values['较自动增减'].setToolTip(review_amounts.MANUAL_HELP)
        self.kpis.values['新品货值'].setToolTip(review_amounts.NEW_HELP)
        page.addWidget(self.kpis)
        self.inline_metrics=Brief()
        self.inline_metrics.hide()
        page.addWidget(self.inline_metrics)
        h.overview_page.installEventFilter(self)
        self.operating = Brief()
        page.addWidget(self.operating)
        h.signing_footer.hide()
        left, groups = panel('审核分组')
        self.group = QListWidget()
        self.group.addItems([title for key,title in GROUPS])
        self.group.setObjectName('dailyGroups')
        self.group.setCurrentRow(0)
        self.group.currentRowChanged.connect(self.filter)
        groups.addWidget(self.group, 1)
        self.scope = Brief()
        groups.addWidget(self.scope)
        middle, main = panel()
        main.addLayout(row(label('门店补货方案', 'consoleHeading'), None))
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('搜索门店名称或编码')
        self.search.textChanged.connect(self.filter)
        self.sort = QComboBox()
        self.sort.addItems(('按风险排序', '按货值排序', '按补后覆盖排序', '按门店排序'))
        self.sort.currentIndexChanged.connect(lambda *_: h.refresh_tables())
        self.view = QComboBox()
        self.view.addItems([title for title,_ in VIEWS])
        lookup=row(self.search,self.sort,self.view)
        lookup.setStretch(0,1)
        main.addLayout(lookup)
        self.table.setColumnCount(CODE+1)
        for index, title in enumerate(('选', '审核状态', '签发记录', '补后覆盖（天）', '有拟签发量 / 当前缺货', '人工增减（元）',
                                       '已改商品', '门店编码'), CHECK):
            self.table.setHorizontalHeaderItem(index, QTableWidgetItem(title))
        self.table.horizontalHeaderItem(CHECK).setToolTip('勾选门店后，可使用「签发所选」')
        for index, width in {0:153,1:78,2:105,3:112,4:110,7:105,11:218,12:177,13:105,
                             STATE:106, SIGNED:112, DEPTH:112, COVERED:103,
                             DELTA:114, MANUAL:90,CODE:116}.items():
            self.table.setColumnWidth(index,width)
        header = self.table.horizontalHeader()
        for position, column in enumerate(VIEWS[0][1]):
            header.moveSection(header.visualIndex(column), position)
        self.table.cellClicked.disconnect(h.open_overview)
        self.table.cellDoubleClicked.connect(self.open_cell)
        h.fixed_overview.view.doubleClicked.connect(lambda i: self.open_cell(i.row(),i.column()))
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(31)
        self.table.setWordWrap(False)
        self.table.setMinimumWidth(285)
        self.table.itemChanged.connect(self.check)
        self.table.currentCellChanged.connect(self.detail)
        from joined_filter_ui import FilterBar,table_titles
        from joined_fields import columns
        from joined_filter import Field
        fields=columns(table_titles(self.table),skip=(CHECK,),mapping={
            i:Field('metric'+str(i),self.table.horizontalHeaderItem(i).text(),kind)
            for i,kind in ((2,'money'),(3,'money'),(4,'money'),(5,'money'),(6,'money'),(7,'money'),
                           (8,'money'),(9,'number'),(DEPTH,'number'),(DELTA,'money'),(MANUAL,'number'))})
        group_fields=tuple(Field('status.'+k,title,'flag') for k,title in GROUPS if k!='all')
        self.joined=FilterBar('daily.review',fields+group_fields,middle,table=self.table,
                  compact=True,scope_note='本轮门店 · 卡片统计全批，签发按已勾')
        self.joined.changed.connect(self.filter)
        main.addWidget(self.joined)
        main.addWidget(self.table, 1)
        tools, side = panel('决策审核工具')
        self.focused = label('选择一行核对门店', 'consoleRowTitle')
        self.basis = QLabel()
        self.basis.setWordWrap(True)
        self.basis.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        side.addWidget(self.focused)
        side.addWidget(self.basis)
        self.open_store = h.final_list_btn
        side.addWidget(self.open_store)
        self.product_scope = menu_button('审核范围', ())
        self.product_scope.menu().aboutToShow.connect(self.build_product_scope)
        side.addWidget(self.product_scope)
        self.product_risks = menu_button('定位商品问题', ())
        self.product_risks.menu().aboutToShow.connect(self.build_product_risks)
        side.addWidget(self.product_risks)
        from product_holding_workbench import show_impact
        self.strategy_impact = button('查看策略影响摘要', lambda: show_impact(h, tuple(h.results)))
        self.strategy_note = Brief()
        side.addWidget(self.strategy_note)
        side.addWidget(self.strategy_impact)
        for category, items in (
            ('调整补货策略', (h.issue_policy_btn,)),
            ('经营诊断', (h.inventory_btn, h.diagnosis_btn)),
            ('专项核对', (h.new_products_btn, h.policy_review_btn, h.scene_results_btn)),
        ):
            side.addWidget(menu_button(category, [(b.text(), b) for b in items]))
        side.addWidget(label('签发与导出', 'consoleRowTitle'))
        side.addWidget(h.signing_footer.results)
        side.addWidget(h.signing_footer.folder)
        side.addWidget(h.signing_footer.followup)
        self.receipt_note = Brief()
        side.addWidget(self.receipt_note)
        side.addWidget(label('工具打开后核对作用范围', 'consoleNote'))
        side.addStretch()
        from daily_desk import scroll_pane
        regions = Sections(desk, 'review', middle, left=left, right=scroll_pane(tools), sizes=[178,700,285])
        for option in regions.controls():
            main.itemAt(0).layout().addWidget(option)
        columns = desk.column_menu(self.table, 'review', VIEWS[0][1], required=PINNED_COLUMNS)
        # Existing preferences may still place the checkbox after the status column.
        for position, column in enumerate(PINNED_COLUMNS):
            header.moveSection(header.visualIndex(column), position)
            self.table.setColumnHidden(column, False)
        header.setSectionResizeMode(CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(CHECK, 40)
        header.setSectionsMovable(False)
        fixed = h.fixed_overview
        fixed.set_columns(PINNED_COLUMNS)
        for view in (self.table, fixed.view):
            view.setItemDelegateForColumn(CHECK, ReviewCheck(view))
        main.itemAt(0).layout().addWidget(columns)
        main.itemAt(0).layout().addWidget(menu_button('选择', [
            ('勾选当前可签发结果', lambda: self.toggle_visible(True)),
            ('清空勾选', lambda: self.toggle_visible(False)),
        ]))
        self.view.currentIndexChanged.connect(self.change_view)
        saved_view = desk.pref.get('review_view', 0)
        if type(saved_view) is int and 0 <= saved_view < len(VIEWS):
            with QSignalBlocker(self.view):
                self.view.setCurrentIndex(saved_view)
        tips = self.table.horizontalHeaderItem(DEPTH)
        tips.setToolTip(COVERAGE_HELP)
        page.addWidget(regions, 1)
        self.selected_sign = button('签发所选', lambda: h.confirm_normal(initial=self.checked_codes()))
        self.sign = button('审核并签发', self.review_signing, True)
        self.actions = QWidget()
        self.actions.setLayout(row(menu_button('更多', [
            (h.batch_export.text(), h.batch_export), ('仅签发所选', self.selected_sign),
            ('仅确认归档', h.issue_btn), ('分步签发并导出', h.merchant_btn),
            ('返回门店配置', lambda: h.navigate(1)),
        ]), self.sign, h.signing_footer.import_returns))
        self.identity = None

    def checked_codes(self):
        return [code for code in self.h.overview_codes if code in self.checked]

    def review_signing(self):
        from signing_review_ui import open_review
        from daily_signing_state import writable
        if not writable(self.h) or self.h.worker:
            return
        open_review(self.h, {code for code in self.checked if self.h.states[code]['state'] == '已完成'})

    def change_view(self, index):
        if index < 0:
            return
        active = VIEWS[index][1]
        for column in range(self.table.columnCount()):
            self.table.setColumnHidden(column, column not in active)
        self.desk.remember_columns(self.table, 'review')
        self.desk.pref['review_view'] = index
        self.desk.save_timer.start()

    def projection(self, code, result):
        metric = self.projections.get(code)
        if metric and metric[0] is result and metric[2] is self.h.preissue_drafts.get(code):
            return metric[1]
        return None

    def saved_money(self, code, result):
        # Draft edits change shortage coverage, never the committed row amounts.
        # A new result (including a recalculation) must supply its own amounts.
        metric = self.projections.get(code)
        if result is not None and metric and metric[0] is result:
            return metric[1]['money']
        return None

    def observe(self):
        h = self.h
        entries = {s: fields_for(h.results,s) for s, state in h.states.items()
                   if state['state']=='已完成' and head_for(h.results,s) is None}
        self.projections = {s: pair for s, pair in self.projections.items()
                            if entries.get(s) is pair[0]}
        self.failed_projections = {s: r for s,r in self.failed_projections.items() if entries.get(s) is r}
        if self.pending is not None or h.closing:
            return
        key = (h.job_day, self.generation)
        headers, context = key != self.header_generation, key != self.context_generation
        work = {s:r for s,r in entries.items() if r is not None and self.projection(s, r) is None and s not in self.failed_projections}
        frozen = bool((h.loaded or {}).get('intake', {}).get('frozen'))
        repository = h.catalog_repository if frozen and self.catalogs_current is None and h.pages.currentIndex() == 0 else None
        if not (work or headers or context or repository):
            return
        self.header_generation, self.context_generation = key, key
        from threading import Event
        self.cancel = Event()
        day, path = h.job_day, h.work_repository.path
        cancelled = self.cancel.is_set
        drafts = {s: h.preissue_drafts.get(s) for s in work}
        def read(_):
            return key, collect(path,work,day,headers,context,repository,cancelled,drafts)
        worker = self.pending = Call(read, h)
        worker.succeeded.connect(self.accept_projection)
        worker.failed.connect(lambda message: self.projection_error(key,work,repository,message))
        worker.finished.connect(self.projection_finished)
        worker.start()

    @Slot(object)
    def accept_projection(self, reply):
        key, value = reply
        if key == (self.h.job_day, self.generation):
            details, signed, profiles, scenes, current = value
            self.projections.update(details)
            if signed is not None:
                self.signed = signed
                self.signed_day = self.h.job_day
            if profiles is not None:
                self.profiles, self.scenes = profiles, scenes
            if current is not None:
                self.catalogs_current = current
            self.error = ''

    def projection_error(self, key, work, repository, message):
        if key == (self.h.job_day, self.generation):
            self.failed_projections.update(work)
            if repository:
                self.catalogs_current = {}
            self.error = message

    @Slot()
    def projection_finished(self):
        worker, self.pending = self.pending, None
        worker.deleteLater()
        if not self.h.closing:
            self.h.refresh_tables()

    def invalidate(self):
        self.failed_projections.clear()
        self.catalogs_current = None
        self.generation += 1
        self.desk.schedule()

    def close(self):
        if self.pending is not None:
            self.cancel.set()
            self.pending.wait()

    def classification(self, code, result):
        h = self.h
        state = h.states[code]['state']
        kind = review_state(state, result)
        is_current = self.signed_day == h.job_day
        if kind in ('ready', 'review'):
            if h.input_dirty:
                kind = 'blocking'
            elif draft_needs_review(result, h.preissue_drafts.get(code)):
                kind = 'draft'
        flags = {kind, 'all'}
        if result is not None:
            flags.add('complete')
            s = result['summary']
            if s['candidate_amount'] > s['amount']:
                flags.add('budget')
            head = head_for(h.results, code)
            metrics = self.projection(code,result)
            money = review_amounts.from_head(head) if head is not None else self.saved_money(code, result)
            if money and money['manual_count']:
                flags.add('manual')
            if money and money['new_amount'] > 0:
                flags.add('new')
            if metrics and metrics['over']:
                flags.add('over')
            if s.get('holding_gaps') or metrics and (metrics.get('out_unplanned') or metrics.get('out_pending')):
                flags.add('out')
            if (result.get('daily_policy') or {}).get('issues'):
                flags.add('policy')
        if state=='计算失败':
            flags.add('failed')
        if is_current and code in self.signed:
            flags.add('signed')
        if kind in ('ready', 'review') and h.production.fully_signed(code):
            flags.add('signed')
            flags.discard(kind)
        return flags

    def order_codes(self, keys, results):
        self.flags = {s:self.classification(s,results.get(s)) for s in keys}
        sorting = self.sort.currentIndex()
        def order(s):
            r = results.get(s)
            flags = self.flags[s]
            if sorting == 1:
                return (-(r['summary']['amount'] if r else 0), s)
            if sorting == 2:
                data = self.projection(s,r) or {}
                return (-(data['after']/data['demand'] if data.get('demand') else -1),s)
            if sorting == 3:
                return (self.h.states[s]['name'],s)
            priority = next((i for i,key in enumerate(('blocking','draft','review','complete')) if key in flags),4)
            return (priority,s)
        return sorted(keys, key=order)

    def eventFilter(self,obj,event):
        if event.type() in (QEvent.Type.Resize,QEvent.Type.Show):
            compact=obj.height()<390
            self.kpis.setVisible(not compact)
            self.inline_metrics.setVisible(compact)
        return False

    def refresh(self):
        h = self.h
        self.observe()
        footer = h.signing_footer
        from daily_signing_state import writable
        footer.sync()
        self.sign.setEnabled(h.merchant_btn.isEnabled() and writable(h))
        self.receipt_note.update_text(footer.summary.text() if footer.receipt else '')
        self.receipt_note.setVisible(bool(footer.receipt))
        from product_holding_workbench import caption, read_impact
        values = read_impact(h, tuple(h.results))
        has_strategy = any(values.values())
        self.strategy_impact.setVisible(has_strategy)
        self.strategy_note.setVisible(has_strategy)
        if has_strategy:
            self.strategy_note.update_text(caption(values))
        self.detail()

    def selected_key(self):
        i = self.table.currentRow()
        keys = getattr(self.h,'overview_codes',[])
        return keys[i] if 0 <= i < len(keys) else None

    def render(self, results, money, totals, finished, selected_key):
        h = self.h
        new_identity = (h.job_day, id(h.loaded))
        if new_identity != self.identity:
            self.checked.clear()
            self.identity = new_identity
        self.checked.intersection_update(s for s in results if results[s] is not None)
        values = review_amounts.combine(money)
        unknown = len(money) < finished
        show = lambda value: f'¥{value:,.2f}' if finished else '—'
        self.kpis.values['人工改量最终货值'].setToolTip(review_amounts.MANUAL_HELP+'\n'+review_amounts.count_text(values,'manual'))
        self.kpis.values['较自动增减'].setToolTip(review_amounts.MANUAL_HELP+'\n'+review_amounts.delta_text(values))
        self.kpis.values['新品货值'].setToolTip(review_amounts.NEW_HELP+'\n'+review_amounts.count_text(values,'new'))
        self.kpis.set(dict(zip(self.kpis.values, (*[show(v) for v in totals],
                       ('待汇总' if unknown else show(values['manual_amount'])),
                       ('待汇总' if unknown else f"¥{values['manual_delta']:+,.2f}" if finished else '—'),
                       ('待汇总' if unknown else show(values['new_amount']))))))
        self.inline_metrics.update_text('    '.join(k+' '+v.text() for k,v in self.kpis.values.items()))
        self.inline_metrics.setToolTip('\n'.join(k+' '+v.text()+'  '+v.toolTip() for k,v in self.kpis.values.items()))
        complete_metrics = [d for code,r in results.items() if (d := self.projection(code,r)) is not None]
        demand = sum(d['demand'] for d in complete_metrics)
        coverage = sum(d['after'] for d in complete_metrics)/demand if demand else None
        drafts, flagged, blocked = (sum(group in flags for flags in self.flags.values())
                                    for group in ('draft','review','blocking'))
        self.problem_count = drafts+flagged+blocked
        text = f'调整待核对 {drafts} 家 · 经营待核 {flagged} 家 · 执行阻断 {blocked} 家'
        unpriced = sum(r['summary'].get('unpriced',0) for r in results.values() if r)
        if unpriced:
            text += f' · 补货未计价 {unpriced} 款'
        if coverage is not None:
            text += f' · 可核预计补后持有 {coverage:.1f} 天 · 覆盖依据 {len(complete_metrics)}/{finished} 家'
        if self.error:
            text += ' · 部分统计暂不可读'
        self.operating.update_text(text)
        before = sum(d['before'] for d in complete_metrics)/demand if demand else None
        details = [COVERAGE_HELP, review_amounts.NOTE]
        if before is not None:
            details.extend((f'可核预计补前持有 {before:.1f} 天',
                            f"低于保护期 {sum(d['under'] for d in complete_metrics):,} 店款 · "
                            f"超出保护期 {sum(d['over'] for d in complete_metrics):,} 店款"))
        if complete_metrics:
            details.append(shortage_note({key: sum(d.get(key, 0) for d in complete_metrics) for key in (
                'out', 'out_covered', 'inbound_covered', 'out_unplanned', 'inbound_short', 'out_pending')}))
        if self.error:
            details.append(self.error)
        self.operating.setToolTip('\n'.join(details))
        with QSignalBlocker(self.table):
            for i, code in enumerate(h.overview_codes):
                r = results.get(code)
                flags = self.flags[code]
                d = self.projection(code,r)
                head = head_for(h.results,code)
                m = review_amounts.from_head(head) if head is not None else self.saved_money(code, r)
                check = self.table.item(i, CHECK) or QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled if r else Qt.ItemFlag.NoItemFlags)
                check.setCheckState(Qt.CheckState.Checked if code in self.checked and r else Qt.CheckState.Unchecked)
                if self.table.item(i,CHECK) is None:
                    self.table.setItem(i,CHECK,check)
                if 'blocking' in flags:
                    state, tone = '执行阻断','blocked'
                elif 'draft' in flags:
                    state, tone = '调整待核对','review'
                elif 'review' in flags:
                    state, tone = '经营待核','review'
                elif 'signed' in flags and 'ready' not in flags and r:
                    state, tone = '本轮已签发','ready'
                else:
                    state, tone = ('可核对','ready') if r else ('待计算','muted')
                version = self.signed.get(code) if self.signed_day == h.job_day and 'signed' in flags else None
                content = (state, f'V{version:03d}' if version else '—',
                           f"{d['after']/d['demand']:.1f}" if d and d['demand'] else '—',
                           f"{d['out_covered']} / {d['out']}" if d and d['out'] else '—',
                           f"{m['manual_delta']:+,.2f}" if m else '—', str(m['manual_count']) if m else '—', code)
                for column, value in enumerate(content, STATE):
                    cell = self.table.item(i,column)
                    if cell is None:
                        cell = QTableWidgetItem()
                        self.table.setItem(i,column,cell)
                    if cell.text()!=value:
                        cell.setText(value)
                        cell.setToolTip(value)
                    if column == COVERED:
                        cell.setToolTip(shortage_note(d) if d else value)
                    if column==STATE:
                        cell.setForeground(QBrush(QColor(TONES[tone])))
        if selected_key in h.overview_codes and self.selected_key()!=selected_key:
            self.table.setCurrentCell(h.overview_codes.index(selected_key),0)
        self.filter()

    def matching(self, use_group=True):
        group = GROUPS[max(0,self.group.currentRow())][0] if use_group else 'all'
        old_group = (None, 'blocking', 'review', 'complete')[self.h.review_filter.currentIndex()]
        tokens = self.search.text().casefold().split()
        eligible={code for code,flags in self.flags.items()
                if group in flags and (old_group is None or old_group in flags)
                and all(t in (code+' '+self.h.states[code]['name']).casefold() for t in tokens)}

        if not use_group or not self.joined.plan:
            if use_group:self.joined.accept(None)
            return eligible
        from joined_fields import fact
        indices={k:i for i,k in enumerate(self.h.overview_codes)}
        def project(code):
            i=indices[code]
            cells=[(v.text() if (v:=self.table.item(i,c)) else None) for c in range(self.table.columnCount())]
            data=fact(self.joined.fields,cells)
            data.update(('status.'+k,k in self.flags[code]) for k,_ in GROUPS)
            return data
        return set(self.joined.match(sorted(eligible.intersection(indices)),project,lambda k:k))

    def filter(self, *_):
        h = self.h
        matches, scope = self.matching(), self.matching(False)
        for i, (key,title) in enumerate(GROUPS):
            count = sum(key in self.flags[s] for s in scope)
            self.group.item(i).setText(f'{title}  {count}')
        for i,code in enumerate(h.overview_codes):
            self.table.setRowHidden(i, code not in matches)
        h.fixed_overview.sync()
        self.scope.update_text(f'显示 {len(matches)} / {len(self.flags)} 家')
        self.selected_sign.setEnabled(bool(self.checked) and h.issue_btn.isEnabled())
        self.summary = (f"{len(self.flags)} 家 · 完成 {sum('complete' in f for f in self.flags.values())} · "
                        f"常规待签发 {sum('ready' in f for f in self.flags.values())} · "
                        f"已勾选 {len(self.checked)}（筛选外 {len(self.checked-matches)}） · "
                        f"待核 {sum('draft' in f or 'review' in f for f in self.flags.values())} · "
                        f"阻断 {sum('blocking' in f for f in self.flags.values())} · 本日签发 {sum('signed' in f for f in self.flags.values())}")
        self.detail()

    def check(self, item):
        if item.column()!=CHECK:
            return
        code = self.h.overview_codes[item.row()]
        if item.checkState() == Qt.CheckState.Checked:
            self.checked.add(code)
        else:
            self.checked.discard(code)
        self.filter()

    def toggle_visible(self, value):
        if value:
            self.checked.update(s for s in self.matching() if 'complete' in self.flags[s])
        else:
            self.checked.clear()
        self.h.refresh_tables()

    def open_detail(self):
        code = self.visible_store()
        if code in self.h.results:
            draft = self.h.preissue_drafts.get(code) or {}
            group = 'edited' if 'draft' in self.flags.get(code, ()) and draft.get('edits') else 'review_scope'
            self.h.open_product_decision([code], caption='当前选中门店', group=group)

    def visible_store(self):
        index = self.table.currentRow()
        return self.selected_key() if index >= 0 and not self.table.isRowHidden(index) else None

    def open_cell(self, index, column):
        h = self.h
        if column == CHECK or not (0 <= index < len(h.overview_codes)) or self.table.isRowHidden(index):
            return
        code = h.overview_codes[index]
        if code not in h.results:
            h.status.setText('本店尚无计算结果。')
            return
        groups = {7:'budget_gap', 9:'must_gap', 10:'local', 12:'edited', 13:'new',
                  DEPTH:'under', COVERED:'out_unplanned', MANUAL:'edited'}
        if column in (11, STATE):
            if 'draft' in self.flags.get(code, ()):
                self.table.setCurrentCell(index,column)
                self.open_detail()
                return
            issues = self.product_issues(code)
            group = issues[0][0] if issues else 'review_scope'
        else:
            group = groups.get(column, 'review_scope')
        h.open_product_decision([code], group=group, caption='当前选中门店')

    def build_product_scope(self):
        h, menu = self.h, self.product_scope.menu()
        menu.clear()
        complete = tuple(code for code in h.overview_codes
                         if h.states[code]['state'] == '已完成' and code in h.results)
        def add(title, codes):
            action = menu.addAction(f'{title}（{len(codes)} 家）',
                                    lambda: h.open_product_decision(codes, caption=title))
            action.setEnabled(bool(codes))
        store = self.visible_store()
        add('当前选中门店', (store,) if store in h.results else ())
        add('已勾选门店', tuple(code for code in complete if code in self.checked))
        matching = self.matching()
        add('当前筛选门店', tuple(code for code in complete if code in matching))
        add('本批全部有效门店', complete)

    def product_issues(self, code):
        h = self.h
        record = fields_for(h.results, code)
        if record is None:
            return []
        metrics = self.projection(code, record) or {}
        summary = record['summary']
        inbound = metrics.get('risk', record.get('risk_count', 0))
        values = (('unpriced', '补货未计价', summary.get('unpriced', 0)),
                  ('inbound_risk', '在途衔接风险', inbound),
                  ('admission', '商品准入问题', metrics.get('admission', 0)),
                  ('out_unplanned', '缺货且未安排补货', metrics.get('out_unplanned', 0)),
                  ('out_pending', '缺货保障待核', metrics.get('out_pending', 0)),
                  ('must_gap', '必采持有不足', summary.get('holding_gaps', 0)),
                  ('strategy_risk', '库存策略冲突', metrics.get('strategy_risk', 0)))
        return [(key, title, count) for key, title, count in values if count]

    def build_product_risks(self):
        h, menu = self.h, self.product_risks.menu()
        menu.clear()
        if (code := self.visible_store()) not in h.results:
            return
        issues = self.product_issues(code)
        for key, title, count in (*issues, ('execution_blocked', '商品阻断', 0), ('business_review', '经营待核', 0)):
            text = f'{title}（{count:,} 条）' if count else title
            menu.addAction(text, lambda checked=False, group=key:
                           h.open_product_decision([code], group=group, caption='当前选中门店'))

    def detail(self, *_):
        i = self.table.currentRow()
        h = self.h
        present = 0 <= i < len(h.overview_codes) and not self.table.isRowHidden(i)
        s = h.overview_codes[i] if present else None
        self.open_store.setEnabled(s in h.results)
        self.open_store.setText('核对待应用调整' if 'draft' in self.flags.get(s, ()) else '审核商品及调整数量')
        self.product_risks.setEnabled(s in h.results)
        if s is None:
            self.focused.setText('选择一行核对门店')
            self.basis.setText('')
            return
        self.focused.setText(h.states[s]['name']+' · '+s)
        parts = [self.table.item(i,c).text() for c in (1,2,STATE,11) if self.table.item(i,c) is not None]
        metrics = self.projection(s,fields_for(h.results,s))
        if metrics and metrics['demand']:
            parts.append(f"预计持有 {metrics['before']/metrics['demand']:.1f} → {metrics['after']/metrics['demand']:.1f} 天")
        self.basis.setText('\n'.join(part for part in parts if part and part!='—'))
