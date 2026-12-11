"""Search and audit the full strategy ledger without constructing a store/SKU matrix."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QFormLayout, QLineEdit, QVBoxLayout, QWidget

from configuration_ui import Board, fit_dialog
from daily_desk import Brief, menu_button, row
from product_catalog import CONFIG_FIELDS, Query, has_price_filter, price_sites, price_summary, sort_prices
from product_catalog_filters import Filters, combo, fill
from product_catalog_tasks import LatestRead
from product_catalog_ui import Pager, summary_row, warehouse_prices
from product_bounds_ui import Bounds, TYPES, matches_kind
from product_strategy_editor import Effective
from product_strategy_identity import SKU_UNIT, unit_name
from product_strategy_scope import execution_issue, period
from product_strategies import active_range, grouped, nature, overlap, range_text, status
from runtime_support import checkpoint
from ui_controls import button, label


COLUMNS = (('check','选',34), ('name','商品名称',232), ('store','门店',160), ('minimum','指定下限',83),
           ('maximum','指定上限',83), ('effective','有效下限／上限',126), ('unit','库存单位',71),
           ('period','有效期',158), ('status','策略状态',88), ('issue','执行资料',120), ('reason','经营原因',150),
           ('policy','策略名称',150), ('sku','商品编码',116), ('nature','限制类型',114),('hb_price','河北基本售价',128),('sd_price','山东基本售价',128),
           ('quote_hit','售价命中',145))


def overlaps(group):
    enabled = sorted((p for p in group if p['enabled']), key=lambda p:p['start'])
    marked = set()
    longest = None
    end = ''
    for policy in enabled:
        if longest and overlap(longest,policy):
            marked.update((longest['id'],policy['id']))
        if (stop := policy['end'] or '9999-12-31') > end:
            longest,end = policy,stop
    return marked


def read_all(repo, day, cancel):
    rows = repo.list()
    by_pair = grouped(rows)
    records = {}
    within = set()
    for index,(pair, entries) in enumerate(by_pair.items()):
        if index % 256 == 0:
            checkpoint(cancel)
        records[pair] = active_range(entries,day)
        within.update(overlaps(entries))
    return {r['id']:r for r in rows},records,within


def search_all(entries, within, effective, catalog, day, spec, controls, cancel):
    store, state, group, period_type, reason, interval, kind = controls
    keys = set(effective)
    if catalog and spec != Query():
        scope = {sku for code,sku in keys if not store or code==store}
        field = CONFIG_FIELDS.get(spec.attribute)
        index = ('minimum','maximum').index(field) if field else None
        configured = {sku for (code,sku),value in effective.items() if (not store or code==store)
                      and (value != (None,None) if index is None else value[index] is not None)}
        products = set(catalog.query(spec, configured=configured, scope=scope, cancel=cancel))
    else:
        products = None
    out = []
    for idx,p in enumerate(entries.values()):
        if idx % 256 == 0:
            checkpoint(cancel)
        if store and p['store'] != store or state and status(p,day) != state:
            continue
        if reason and reason not in (p['reason']+' '+p['name']).casefold():
            continue
        if period_type and bool(p['end']) != (period_type=='temporary'):
            continue
        if interval and (p['start'] > interval[1] or (p['end'] or '9999-12-31') < interval[0]):
            continue
        item = catalog.products.get(p['sku']) if catalog else None
        if products is not None and p['sku'] not in products:
            if item is not None or not (spec.attribute == '待核' and not has_price_filter(spec) or spec.search and spec.search.casefold() in
                                       (p['sku']+' '+p['product']).casefold() and spec == Query(search=spec.search,exact=spec.exact)):
                continue
        if group=='overlap' and p['id'] not in within:
            continue
        if group=='issue' and item and not (item.issues or execution_issue(item,p)):
            continue
        bounds = effective[p['store'],p['sku']] if kind == 'conflict' else (p.get('minimum'),p.get('maximum'))
        if matches_kind(bounds, kind, execution_issue(item,p)):
            out.append(p['id'])
    if catalog and spec.price_order:
        ordered = sort_prices(catalog,{entries[key]['sku'] for key in out},spec,cancel)
        indices = {sku:index for index,sku in enumerate(ordered)}
        out.sort(key=lambda key:indices[entries[key]['sku']])
    return out


class AllStrategies(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.entries,self.effective,self.overlap_ids = {},{},set()
        self.visible = []
        self.time_window = ()
        self.ready = False
        self.loader = LatestRead(self)
        self.loader.ready.connect(self.accept)
        self.filter_loader = LatestRead(self)
        self.filter_loader.ready.connect(self.filtered)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(140)
        self.timer.timeout.connect(self.query)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(5)
        self.filters = Filters(self,compact=True)
        self.filters.changed.connect(self.queue)
        layout.addWidget(self.filters)
        self.store = combo((('全部门店',''),))
        self.store.setMinimumContentsLength(10)
        self.state = combo((('全部状态',''), *((v,v) for v in ('生效中','待生效','已到期','已停用'))))
        self.period = combo((('全部有效期',''),('长期','long'),('临时','temporary')))
        self.reason = QLineEdit()
        self.reason.setPlaceholderText('经营原因／策略名称')
        self.date_btn = button('有效期区间', self.date_filter)
        self.bound_kind = combo(TYPES)
        layout.addLayout(row(self.store,self.state,self.period,self.bound_kind,self.date_btn,self.reason))
        for control in (self.store,self.state,self.period,self.bound_kind):
            control.currentIndexChanged.connect(self.queue)
        self.reason.textChanged.connect(self.queue)
        groups = (('all','全部策略'),('overlap','重叠策略'),('issue','资料待核'))
        self.board = Board(self,'allProductPolicies','全部策略清单',COLUMNS,groups,details=True,
                           selection_actions=[('勾选本页',lambda:self.check(self.pages.subset(self.visible))),
                                              ('勾选筛选结果',lambda:self.check(self.visible)),('清空选择',self.clear)])
        fields = self.board.pref.get('fields', ('name','store','minimum','maximum','effective','period','status'))
        if 'minimum' in fields and 'maximum' not in fields:
            fields = (*fields,'maximum')
        self.board.set_fields(fields,save=False)
        self.board.grouped.connect(self.queue)
        self.board.focused.connect(self.summary)
        self.board.model.changed.connect(self.actions)
        layout.addWidget(self.board,1)
        self.note = Brief()
        self.pages = Pager()
        self.pages.moved.connect(self.render)
        layout.addLayout(summary_row(self.note,self.pages))
        self.edit = button('批量调整', lambda:self.owner.perform(self.adjust))
        self.stop = button('停用', lambda:self.owner.perform(lambda:self.activate(False)))
        self.recover = button('恢复', lambda:self.owner.perform(lambda:self.activate(True)))
        self.hist = button('历史变更', lambda:self.owner.perform(self.history))
        export = menu_button('导出', [
            ('筛选策略', lambda:self.owner.perform(lambda:self.owner.export('filtered', self.rows()))),
            ('全部策略', lambda:self.owner.perform(lambda:self.owner.export('all', self.entries.values()))),
            ('当前有效库存上下限', lambda:self.owner.perform(lambda:self.effective_view(True))),
        ])
        layout.addLayout(row(self.edit,self.stop,self.recover,self.hist,None,export))
        self.actions()

    def entered(self):
        self.owner.manager.schedule()
        self.roster()
        self.refresh()

    def roster(self):
        fill(self.store,[('全部门店',''),*sorted((f"{p.get('name',code)} · {code}",code) for code,p in self.owner.stores.items())])

    def catalog(self, data):
        self.filters.adopt(data)
        self.queue()

    def refresh(self):
        self.ready = False
        self.filter_loader.stop()
        repo,day = self.owner.repo,self.owner.day
        self.loader.submit(lambda cancel:read_all(repo,day,cancel))
        self.note.update_text('读取策略台账…')
        self.actions()

    def accept(self, payload, error):
        if error:
            self.note.update_text('策略台账读取待核 · '+error)
            return
        self.entries, self.effective, self.overlap_ids = payload
        self.ready = True
        self.board.model.checked.intersection_update(self.entries)
        self.roster()
        self.queue()

    def queue(self,*_):
        self.filter_loader.stop()
        self.timer.start()

    def query(self):
        if not self.ready:
            return
        if self.filters.price_error:
            self.note.update_text(self.filters.price_error)
            return
        args = (self.entries, self.overlap_ids, self.effective, self.owner.manager.data, self.owner.day,
                self.filters.query(), (self.store.currentData(), self.state.currentData(), self.board.group(),
                                        self.period.currentData(), self.reason.text().strip().casefold(),self.time_window,
                                        self.bound_kind.currentData()))
        self.filter_loader.submit(lambda cancel:search_all(*args,cancel))

    def filtered(self, values, error):
        if error:
            self.note.update_text('策略筛选待核 · '+error)
            return
        self.visible = values
        self.pages.index = 0
        self.render()

    def render(self):
        self.pages.total(len(self.visible))
        catalog = self.owner.manager.data
        spec = self.filters.query()
        rows = []
        for ident in self.pages.subset(self.visible):
            p = self.entries[ident]
            product = catalog.products.get(p['sku']) if catalog else None
            store = self.owner.stores.get(p['store'],{}).get('name',p['store'])
            bounds = self.effective[p['store'],p['sku']]
            rows.append((ident, ('',product.name if product else p['product'],store,p.get('minimum'),p.get('maximum'),
                range_text(*bounds),unit_name(p.get('unit')) or SKU_UNIT,period(p),status(p,self.owner.day),
                execution_issue(product,p) or '具备配置资料',p['reason'],p['name'],p['sku'],nature(*bounds),*warehouse_prices(product),
                price_summary(price_sites(product,spec),lack='—') if product and has_price_filter(spec) else '—')))
        self.board.replace(rows)
        if spec.price_order:
            self.board.proxy.sort(-1)

    def date_filter(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('有效期区间')
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        head, tail = self.time_window or (self.owner.day,self.owner.day)
        start,end = Effective.date(head),Effective.date(tail)
        form.addRow('有效期起始范围',start)
        form.addRow('有效期结束范围',end)
        layout.addLayout(form)
        def apply():
            low,high = start.date().toString('yyyy-MM-dd'),end.date().toString('yyyy-MM-dd')
            if low<=high:
                self.time_window = low,high
                dialog.accept()
        def reset():
            self.time_window = ()
            dialog.accept()
        layout.addLayout(row(button('不限日期',reset),None,button('应用筛选',apply,True)))
        fit_dialog(dialog,480,300)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            self.date_btn.setText('已设区间' if self.time_window else '有效期区间')
            self.date_btn.setToolTip(' 至 '.join(self.time_window))
            self.queue()

    def summary(self):
        p = self.entries.get(self.board.current())
        fields = [] if p is None else [
            ('商品编码',p['sku']),('策略名称',p['name']),('库存单位',unit_name(p.get('unit')) or SKU_UNIT),('适用门店',p['store']),
            ('指定下限／上限',range_text(p.get('minimum'),p.get('maximum'))),
            ('有效下限／上限',range_text(*self.effective[p['store'],p['sku']])),
            ('经营原因',p['reason']),('有效期',period(p)),('版本',f"V{p['revision']:03d}"),
            ('维护人',p['operator']),('更新时间',p['saved']),
            ('重叠策略','有' if p['id'] in self.overlap_ids else '无')]
        self.board.summary.set_details('策略详情', fields)
        self.actions()

    def clear(self):
        self.board.clear()

    def check(self, keys):
        self.board.model.checked.update(keys)
        self.board.model.selection_changed()

    def rows(self):
        return [self.entries[key] for key in self.visible]

    def selected(self):
        keys = self.board.model.checked or {self.board.current()}
        return [self.entries[key] for key in keys if key in self.entries]

    def actions(self,*_):
        if not hasattr(self,'edit'):
            return
        selected = self.selected()
        checked = self.board.model.checked
        if self.ready:
            self.note.update_text(f'{len(self.visible):,} 条符合筛选 · 已勾选 {len(checked):,} 条 · 全部 {len(self.entries):,} 条')
        self.edit.setEnabled(self.ready and bool(selected))
        self.stop.setEnabled(self.ready and any(p['enabled'] for p in selected))
        self.recover.setEnabled(self.ready and any(not p['enabled'] for p in selected))
        self.hist.setEnabled(self.ready and self.board.current() in self.entries)

    def adjust(self):
        rows = self.selected()
        if not rows:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('调整已选策略')
        layout = QVBoxLayout(dialog)
        layout.addWidget(label(f'所选 {len(rows):,} 条策略', 'consoleHeading'))
        bounds = Bounds(dialog)
        layout.addWidget(bounds)
        reason = QLineEdit()
        reason.setPlaceholderText('留空保留原理由')
        layout.addLayout(row(label('经营原因'),reason))
        validity = Effective(self.owner.day,overlay=False)
        layout.addWidget(validity)
        layout.addLayout(row(None,button('核对差异',dialog.accept,True)))
        fit_dialog(dialog,760,360)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        extra,_ = validity.values()
        extra.update(bounds.values())
        if reason.text().strip():
            extra['reason'] = reason.text().strip()
        if extra:
            self.owner.review([{**extra,'id': p['id'],'expected':p['revision'],'store':p['store'],'sku':p['sku']}
                               for p in rows])

    def activate(self, enabled):
        rows = self.selected()
        if requests := [dict(id=p['id'],expected=p['revision'],store=p['store'],sku=p['sku'],enabled=enabled)
                         for p in rows if p['enabled'] != enabled]:
            self.owner.review(requests)

    def history(self):
        if key := self.board.current():
            self.owner.history(key)

    def effective_view(self, export):
        from product_strategy_ui import VIEW_HEADERS,VIEW_WIDTHS,effective_table,readonly_rows
        from product_strategies import effective_rows
        wanted = {(p['store'],p['sku']) for p in self.rows()}
        rows = effective_table([r for r in effective_rows(self.entries.values(),self.owner.day)
                                if (r[0],r[1]) in wanted], self.owner.stores)
        if export:
            self.owner.export('effective', [(self.owner.day,*r) for r in rows])
        else:
            readonly_rows(self,'门店商品有效库存上下限',VIEW_HEADERS,rows,self.owner.day,VIEW_WIDTHS)
