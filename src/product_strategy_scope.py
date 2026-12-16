"""Two editable projections over the same versioned store/product policies."""
from collections import defaultdict

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QCompleter, QDialog, QLineEdit, QVBoxLayout, QWidget

from configuration_ui import Board, fit_dialog
from daily_desk import Brief, row
from product_catalog import CONFIG_FIELDS, Query, has_price_filter, price_sites, price_summary, sort_prices
from product_catalog_filters import Filters, combo, fill
from product_bounds_ui import TYPES, batch_bounds, display, matches_kind
from product_catalog_picker import EditableRows, Picker, configure_edits
from product_catalog_tasks import LatestRead
from product_catalog_ui import Pager, summary_row, warehouse_prices
from product_strategy_editor import Effective, STORE_FILTERS, StorePicker, time_text
from product_strategy_identity import SKU_UNIT, unit_names, unit_name
from product_catalog_price import valuation
from product_strategies import active_max, active_range, grouped, has_bounds, nature, pair_version, range_text, status
from ui_controls import button, label

STORE = '按门店管理'
PRODUCT = '按商品管理'
ALL = '全部策略'
GROUPS = (('configured','已配置策略'), ('all','全部'), ('missing','未配置'), ('active','当前生效'),
          ('temporary','临时策略'), ('stopped','已停用'), ('issue','资料待核'))
STORE_AXES = STORE_FILTERS
COLUMNS = (('check','选',34), ('name','商品名称',221), ('code','编码',120), ('unit','库存单位',76),
           ('specified','原指定下限',94), ('effective','有效下限／上限',116), ('new','调整后下限',91),
           ('new_maximum','调整后上限',91), ('period','有效期',153), ('state','策略状态',85),
           ('issue','执行资料',112), ('specified_maximum','原指定上限',94), ('nature','限制类型',116),
           ('hb_price','河北基本售价',126),('sd_price','山东基本售价',126),('quote_hit','售价命中',145))
NEW_AMOUNT, NEW_MAXIMUM = 6, 7


def period(entry):
    return time_text(entry['start'], entry['end']) if entry else '新增默认长期'


def execution_issue(product, entry=None):
    if product is None:
        return '目录缺少该商品'
    return product.issue_for((entry or {}).get('unit'))


def narrowed(query):
    return query != Query()


class ScopeView(QWidget):
    def __init__(self, owner, *, by_store):
        super().__init__(owner)
        self.owner, self.by_store = owner, by_store
        self.scope = ''
        self.saved = {}
        self.by_pair = {}
        self.drafts = defaultdict(dict)
        self.draft_versions = defaultdict(dict)
        self.items = defaultdict(dict)
        self.in_filter = []
        self.matching = {}
        self.ready = False
        self.preferred_scope = ''
        self.loader = LatestRead(self)
        self.loader.ready.connect(self.accept_rows)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.filter_rows)

        layout = QVBoxLayout(self)
        layout.setSpacing(5)
        layout.setContentsMargins(0,0,0,0)
        self.scope_note = Brief()
        self.scope_button = None
        self.bound_kind = combo(TYPES)
        self.bound_kind.setMinimumContentsLength(8)
        self.bound_kind.currentIndexChanged.connect(self.queue)
        if by_store:
            self.store_search = combo()
            self.store_search.setEditable(True)
            self.store_search.setMinimumContentsLength(16)
            self.store_search.setInsertPolicy(self.store_search.InsertPolicy.NoInsert)
            completer = self.store_search.completer()
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
            completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
            self.store_search.activated.connect(lambda _: self.set_scope(self.store_search.currentData() or ''))
            completer.activated.connect(self.locate_store)
            self.scope_group = combo((('全部门店',''),('已配置门店','configured'),('未配置门店','unconfigured')))
            self.scope_group.setMinimumContentsLength(8)
            self.scope_group.currentIndexChanged.connect(self.roster)
            scope_bar = row(label('当前门店'), self.store_search, self.scope_group)
            scope_bar.addWidget(self.scope_note, 1)
            scope_bar.addWidget(self.bound_kind)
            scope_bar.addWidget(button('多门店批量配置',lambda:self.owner.perform(self.open_batch)))
            layout.addLayout(scope_bar)
        else:
            self.scope_button = button('定位商品', self.choose_product, True)
            self.sku_input = QLineEdit()
            self.sku_input.setPlaceholderText('输入现有或历史商品编码')
            self.sku_input.returnPressed.connect(lambda: self.owner.perform(self.open_code))
            scope_bar = row(self.scope_button,button('多商品批量配置',lambda:self.owner.perform(self.open_batch)), self.sku_input)
            scope_bar.addWidget(self.scope_note, 1)
            scope_bar.addWidget(self.bound_kind)
            layout.addLayout(scope_bar)
        self.product_filters = None
        self.store_filters = {}
        if by_store:
            self.product_filters = Filters(self, compact=True)
            self.product_filters.changed.connect(self.queue)
            layout.addWidget(self.product_filters)
        else:
            self.search = QLineEdit()
            self.search.setPlaceholderText('搜索门店名称／编码')
            self.search.textChanged.connect(self.queue)
            for key, title in STORE_AXES:
                box = combo(((title,''),))
                box.setMinimumContentsLength(5)
                box.currentIndexChanged.connect(self.queue)
                self.store_filters[key] = box
            layout.addLayout(row(self.search, *self.store_filters.values(), button('清空筛选', self.reset_store_filters)))
        columns = list(COLUMNS)
        if not by_store:
            columns[1] = ('name','门店名称',221)
            columns[2] = ('code','门店编码',120)
        self.board = Board(self, 'productPolicyByStore' if by_store else 'productPolicyByProduct',
                           '门店商品策略清单' if by_store else '商品门店策略清单', columns, GROUPS,
                           details=True,model_factory=EditableRows,panel_thresholds=(1030,1310),
                           field_views={'库存配置':('name','unit','effective','new','new_maximum','state'),
                                        '分仓基本售价':('name','unit','hb_price','sd_price','quote_hit','issue')},
                           selection_actions=[
                             ('勾选本页', lambda: self.check(self.pages.subset(self.in_filter))),
                             ('勾选筛选结果', lambda: self.check(self.in_filter)), ('清空选择',self.clear_check)])
        fields = self.board.pref.get('fields')
        if fields is None:
            fields = ('name','unit','effective','new','new_maximum','state')
        elif 'new' in fields and 'new_maximum' not in fields:
            fields = (*fields,'new_maximum')
        self.board.set_fields(fields, save=False)
        configure_edits(self.board, NEW_AMOUNT, NEW_MAXIMUM)
        self.board.model.field_edited.connect(self.changed)
        self.board.model.changed.connect(self.update_actions)
        self.board.grouped.connect(self.queue)
        self.board.focused.connect(self.summary)
        from joined_filter_ui import bind_cells
        from joined_filter import Field
        self.joined=bind_cells('strategy.legacy.'+('shop' if by_store else 'sku'),
            self,layout,self.board.table,[t for _,t,_ in columns],self.filter_rows,skip=(0,),
            mapping={i:Field(key,t,'money' if i>12 else 'number')
                     for i,(key,t,_) in enumerate(columns) if i in (4,6,7,11,13,14)},
            scope='当前经营策略 · 批量范围以原勾选为准',compact=True)
        layout.addWidget(self.board, 1)
        self.pages = Pager()
        self.pages.moved.connect(self.render)
        self.caption = Brief()
        layout.addLayout(summary_row(self.caption,self.pages))

        self.reason = QLineEdit()
        self.reason.setMaxLength(200)
        self.reason.setPlaceholderText('经营原因（新增必填，修改留空保留原原因）')
        layout.addLayout(row(label('本次经营原因'), self.reason))
        self.period = Effective(owner.day)
        layout.addWidget(self.period)
        self.add = button('添加商品' if by_store else '添加门店', self.add_entries)
        self.uniform_btn = button('批量设置上下限', lambda: self.owner.perform(self.uniform))
        self.clear_upper_btn = button('清除指定上限', lambda: self.owner.perform(lambda: self.uniform(clear_upper=True)))
        self.stop_btn = button('停用', lambda: self.owner.perform(lambda: self.activate(False)))
        self.recover_btn = button('恢复', lambda: self.owner.perform(lambda: self.activate(True)))
        self.save_btn = button('核对并保存', lambda: self.owner.perform(self.save), True)
        self.history_btn = button('历史变更', lambda: self.owner.perform(self.history))
        self.clear_btn = button('清除待改量', self.clear)
        layout.addLayout(row(self.add, self.uniform_btn, self.clear_upper_btn, self.stop_btn, self.recover_btn, self.history_btn,
                             None, self.clear_btn, self.save_btn))
        self.scope_note.update_text('请选择门店' if by_store else '请选择要维护的商品')
        self.update_actions()

    def entered(self):
        self.period.set_day(self.owner.day)
        self.owner.manager.schedule()
        self.roster()
        self.refresh()

    def roster(self, *_):
        if self.by_store:
            stores = self.owner.stores
            configured = self.owner.configured_stores
            group = self.scope_group.currentData()
            data = [(f"{p.get('name') or code} · {code}", code) for code,p in stores.items()
                    if not group or (code in configured) == (group=='configured')]
            if self.scope in stores and self.scope not in {code for _,code in data}:
                data.append((f"{stores[self.scope].get('name',self.scope)} · {self.scope}", self.scope))
            fill(self.store_search, sorted(data))
            if self.preferred_scope in stores:
                self.set_scope(self.preferred_scope)
                self.preferred_scope = ''
            elif not self.scope and self.store_search.currentData():
                self.set_scope(self.store_search.currentData())
            elif self.scope:
                self.store_search.setCurrentIndex(max(0,self.store_search.findData(self.scope)))
        else:
            for key,title in STORE_AXES:
                options = {p.get(key,'') for p in self.owner.stores.values()} - {'',None}
                fill(self.store_filters[key], [(title,''), *((v,v) for v in sorted(options))])
            self.queue()

    def catalog(self, data):
        if self.product_filters:
            self.product_filters.adopt(data)
        self.queue()

    def locate_store(self, caption):
        if isinstance(caption, str):
            index = self.store_search.findText(caption)
            if index >= 0:
                self.set_scope(self.store_search.itemData(index))

    def set_scope(self, value):
        if not value or value == self.scope:
            return
        self.scope = value
        self.reason.clear()
        self.period.reset()
        self.board.model.checked.clear()
        self.board.group_list.setCurrentRow(0)
        self.matching = {}
        self.in_filter = []
        self.board.replace(())
        self.refresh()
        self.scope_heading()
        self.update_actions()

    def reset_store_filters(self):
        self.search.clear()
        for box in self.store_filters.values():
            box.setCurrentIndex(0)

    def choose_product(self):
        picker = Picker(self, self.owner.host, single=True)
        if picker.exec() == QDialog.DialogCode.Accepted:
            self.set_scope(picker.result_values)
        picker.deleteLater()

    def open_batch(self):
        checked = [self.target(key) for key in self.board.model.checked]
        stores = tuple(dict.fromkeys(row[0] for row in checked if row))
        skus = tuple(dict.fromkeys(row[1] for row in checked if row))
        if self.scope:
            if self.by_store:
                stores = (self.scope,)
            else:
                skus = (self.scope,)
        self.owner.special(stores,skus,'store' if self.by_store else 'sku')

    def open_code(self):
        from business_ui import run
        from purchase_io import code
        sku = code(self.sku_input.text())
        data = self.owner.manager.data
        if not (data and sku in data.products) and not run(
                self, lambda progress, cancel: self.owner.repo.list(sku=sku), (), '查询历史商品编码'):
            raise ValueError('当前商品目录和策略台账未找到该编码。')
        self.set_scope(sku)

    def refresh(self):
        if not self.scope:
            return
        scope, repo, by_store = self.scope,self.owner.repo,self.by_store
        self.ready = False
        self.scope_heading()
        self.loader.submit(lambda _: repo.list((scope,)) if by_store else repo.list(sku=scope))
        self.update_actions()

    def accept_rows(self, rows, error):
        if error:
            self.caption.update_text('商品策略读取待核 · '+error)
            self.update_actions()
            return
        self.saved = {p['id']:p for p in rows}
        self.by_pair = grouped(rows)
        self.ready = True
        self.scope_heading()
        self.filter_rows()

    def scope_heading(self):
        data = self.owner.manager.data
        if not self.by_store:
            item = data.products.get(self.scope) if data else None
            caption = (f"{item.name} · {item.sku} · {item.unit or SKU_UNIT} · {' / '.join(item.sites)}"
                       if item else self.scope or '请选择要维护的商品')
        else:
            store = self.owner.stores.get(self.scope, {})
            caption = store.get('name', self.scope)
        if self.ready:
            live = [p for p in self.saved.values() if has_bounds(p)]
            configured = len({(p['store'],p['sku']) for p in live})
            caption += (f' · 已配置 {configured:,} 项 · 生效 {sum(status(p,self.owner.day)=="生效中" for p in live):,}'
                        f' 条 · 临时 {sum(bool(p["end"]) for p in live):,} 条')
        self.scope_note.update_text(caption)

    def queue(self, *_):
        self.timer.start()

    def pair_for(self, other):
        return (self.scope, other) if self.by_store else (other, self.scope)

    def candidates(self, group):
        drafts = self.items[self.scope]
        if group == 'missing':
            others = drafts if self.by_store else self.owner.stores
            for other in others:
                pair = self.pair_for(other)
                records = self.by_pair.get(pair, ())
                if not any(has_bounds(record) for record in records):
                    yield (*pair, records[-1]) if records else pair
            if self.by_store:
                for pair, records in self.by_pair.items():
                    if pair[1] not in drafts and not any(has_bounds(record) for record in records):
                        yield (*pair, records[-1])
            return
        for pair, rows in self.by_pair.items():
            for entry in rows:
                yield (*pair, entry)
        if group in ('configured', 'all', 'issue'):
            for other in drafts:
                pair = self.pair_for(other)
                yield pair

    def filter_rows(self):
        if not self.ready:
            return
        cat = self.owner.manager.data
        self.scope_heading()
        if self.by_store and self.product_filters.price_error:
            self.caption.update_text(self.product_filters.price_error)
            return
        spec = self.product_filters.query() if self.by_store else None
        group = self.board.group()
        effective = {pair: active_range(entries,self.owner.day) for pair, entries in self.by_pair.items()}
        field = CONFIG_FIELDS.get(spec.attribute) if spec else None
        want_index = ('minimum','maximum').index(field) if field else None
        configured = {sku for (_,sku),bounds in effective.items()
                      if (bounds!= (None,None) if want_index is None else bounds[want_index] is not None)}
        kind = self.bound_kind.currentData()
        queries = (set(cat.query(spec, configured=configured, scope={sku for _,sku in self.by_pair} |
                                 set(self.items[self.scope]))) if self.by_store and cat and narrowed(spec) else None)
        search = self.search.text().casefold().split() if not self.by_store else ()
        store_filters = {key:box.currentData() for key,box in self.store_filters.items() if box.currentData()}
        matches_rows = {}
        for item in self.candidates(group):
            store, sku, *saved = item
            entry = saved[0] if saved else None
            product = cat.products.get(sku) if cat else None
            if queries is not None and sku not in queries:
                if not (product is None and spec.attribute=='待核' and not has_price_filter(spec)):
                    continue
            profile = self.owner.stores.get(store, {})
            if search and not all(word in (store+' '+profile.get('name','')).casefold() for word in search):
                continue
            if any(profile.get(key) != value for key,value in store_filters.items()):
                continue
            if group in ('active','configured') and entry and not has_bounds(entry) and entry['id'] not in self.drafts[self.scope]:
                continue
            if group == 'active' and (not entry or status(entry,self.owner.day) != '生效中'):
                continue
            if group == 'temporary' and (not entry or not entry['end']):
                continue
            if group == 'stopped' and (not entry or entry['enabled']):
                continue
            if group == 'issue' and product and not execution_issue(product, entry):
                continue
            bounds = effective.get((store,sku), (None,None))
            if bounds == (None,None) and entry and kind not in ('conflict','stop'):
                bounds = entry.get('minimum'),entry.get('maximum')
            if not matches_kind(bounds, kind, execution_issue(product,entry)):
                continue
            key = entry['id'] if entry else (store, sku)
            matches_rows[key] = (store,sku,entry)
        order=self.joined.match_cells(list(matches_rows),lambda k:self.strategy_cells(k,matches_rows[k],spec),lambda k:k)
        matches_rows={key:matches_rows[key] for key in order}
        self.matching = matches_rows
        self.in_filter = list(matches_rows)
        if cat and spec and spec.price_order:
            ordered = sort_prices(cat,{sku for _,sku,_ in matches_rows.values()},spec)
            order = {sku:i for i,sku in enumerate(ordered)}
            self.in_filter.sort(key=lambda key:order[matches_rows[key][1]])
        self.pages.index = 0
        self.render()

    def editable(self, store, sku, entry):
        product = self.owner.manager.data.products.get(sku) if self.owner.manager.data else None
        return bool(product and not product.identity_issue
                    and len(unit_names((product.unit, (entry or {}).get('unit')))) <= 1)

    def strategy_cells(self,key,record,spec):
        store,sku,entry=record
        data=self.owner.manager.data
        day=self.owner.day
        item = data.products.get(sku) if data else None
        name = (item.name if item else entry['product'] if entry else sku) if self.by_store else (
            self.owner.stores.get(store, {}).get('name',store))
        changes = self.drafts[self.scope].get(key, {})
        target = active_range(self.by_pair.get((store,sku),()), day)
        saved = entry or {}
        unit = unit_name(saved.get('unit')) or (item.unit or SKU_UNIT if item else '待核')
        return ('', name, sku if self.by_store else store, unit,
                           saved.get('minimum'), range_text(*target), display(changes.get('minimum', '')),
                           display(changes.get('maximum', '')), period(entry), status(entry,day) if entry else '待新增',
                           execution_issue(item,entry) or '具备配置资料', saved.get('maximum'), nature(*target),
                           *warehouse_prices(item),
                           price_summary(price_sites(item,spec),lack='—') if item and spec and has_price_filter(spec) else '—')

    def render(self):
        self.pages.total(len(self.in_filter))
        visible = self.pages.subset(self.in_filter)
        self.board.model.editable = {key for key in visible if self.editable(*self.matching[key])}
        spec = self.product_filters.query() if self.by_store else None
        rows = [(key,self.strategy_cells(key,self.matching[key],spec)) for key in visible]
        self.board.replace(rows)
        if spec and spec.price_order:
            self.board.proxy.sort(-1)

    def change(self, key, amount, side='minimum'):
        pending = self.drafts[self.scope].setdefault(key, {})
        if amount == '':
            pending.pop(side, None)
        else:
            pending[side] = None if amount == '清除' else amount
        if pending:
            if target := self.target(key):
                self.draft_versions[self.scope].setdefault(key, pair_version(self.by_pair.get(target[:2], ())))
        else:
            self.drafts[self.scope].pop(key, None)
            self.draft_versions[self.scope].pop(key, None)

    def changed(self, key, column, amount):
        self.change(key, amount, 'minimum' if column == NEW_AMOUNT else 'maximum')
        self.update_actions()

    def check(self, keys):
        self.board.model.checked.update(keys)
        self.board.model.selection_changed()

    def clear_check(self):
        self.board.model.checked.clear()
        self.board.model.selection_changed()

    def update_actions(self, *_):
        if not hasattr(self,'save_btn'):
            return
        selected = self.board.model.checked
        count = len(self.drafts[self.scope])
        self.caption.update_text(f'当前筛选 {len(self.in_filter):,} 行 · 已勾选 {len(selected):,} 行'
                                 f' · 筛选外 {len(selected-self.matching.keys()):,} 行 · 待改量 {count:,} 行'
                                 if self.ready else '读取当前范围…' if self.scope else '请选择维护范围')
        active = bool(self.scope and self.ready)
        self.add.setEnabled(active and bool(self.owner.manager.data) and bool(self.owner.stores))
        self.uniform_btn.setEnabled(active and bool(selected or self.board.current() is not None))
        self.clear_upper_btn.setEnabled(active and bool(selected or self.board.current() in self.saved))
        self.stop_btn.setEnabled(active and bool(self.chosen_policies(True)))
        self.recover_btn.setEnabled(active and bool(self.chosen_policies(False)))
        self.history_btn.setEnabled(active and self.board.current() in self.saved)
        self.clear_btn.setEnabled(active and count>0)
        self.save_btn.setEnabled(active and bool(count or selected or self.board.current() in self.saved))

    def summary(self):
        key = self.board.current()
        record = self.matching.get(key)
        if not record:
            self.board.summary.set_details('当前策略', ())
            return
        store, sku, entry = record
        catalog = self.owner.manager.data
        item = catalog.products.get(sku) if catalog else None
        unit = unit_name((entry or {}).get('unit')) or (item.unit or SKU_UNIT if item else '待核')
        fields = [('门店', self.owner.stores.get(store, {}).get('name',store)), ('商品',item.name if item else sku),
                  ('商品编码',sku), ('策略库存单位',unit),
                  ('执行资料',execution_issue(item,entry) or '具备配置资料')]
        bounds = active_range(self.by_pair.get((store,sku),()), self.owner.day)
        fields.extend((('有效下限／上限', range_text(*bounds)), ('限制类型', nature(*bounds))))
        if item:
            for warehouse,site in item.sites.items():
                low,high = valuation(bounds,site.sale_price)
                fields.extend(((warehouse+'基本售价',site.sale_price.caption),(warehouse+'目标货值',low+' ／ '+high)))
        if entry:
            fields.extend((('原指定下限／上限',range_text(entry.get('minimum'),entry.get('maximum'))),
                           ('有效期',period(entry)),('经营原因',entry['reason']),
                           ('策略版本',f"V{entry['revision']:03d}"),('维护记录',entry['saved']+' · '+entry['operator'])))
        self.board.summary.set_details('当前策略', fields)
        self.update_actions()

    def choose_pending(self, other, amount):
        pair = self.pair_for(other)
        rows = self.by_pair.get(pair, ())
        actives = [p for p in rows if status(p,self.owner.day)=='生效中' and not p['end']]
        if len(actives)==1:
            if amount:
                self.change(actives[0]['id'], amount)
            return actives[0]['id']
        if len(actives)>1:
            return None
        self.items[self.scope][other] = None
        if amount:
            self.change(pair, amount)
        return pair

    def add_entries(self):
        if self.by_store:
            active = {sku: active_max(rows,self.owner.day) for (_,sku),rows in self.by_pair.items()}
            amounts = {sku:self.drafts[self.scope].get((self.scope, sku),{}).get('minimum') or ''
                       for sku in self.items[self.scope]}
            dialog = Picker(self,self.owner.host, current=active, quantities=amounts, store=self.scope)
        else:
            dialog = StorePicker(self,self.owner.stores, preselected=self.items[self.scope])
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        chosen = dialog.result_values if self.by_store else dict.fromkeys(dialog.result_values, '')
        skipped = []
        for other, amount in chosen.items():
            key = self.choose_pending(other,amount)
            if key is not None:
                self.board.model.checked.add(key)
            else:
                skipped.append(other)
        dialog.deleteLater()
        self.board.group_list.setCurrentRow(0)
        self.filter_rows()
        if skipped:
            self.owner.note.update_text(f'{len(skipped):,} 项已有临时或重叠策略 · 请在表中选定确切版本后调整')

    def target(self, key):
        if key in self.saved:
            entry = self.saved[key]
            return entry['store'], entry['sku'], entry
        return (*key, None) if isinstance(key, tuple) else None

    def chosen_keys(self):
        return self.board.model.checked or ({self.board.current()} if self.board.current() is not None else set())

    def chosen_policies(self, enabled):
        return [p for key in self.chosen_keys() if (p := self.saved.get(key)) and p['enabled'] == enabled]

    def uniform(self, *, clear_upper=False):
        selected = self.chosen_keys()
        if not selected:
            return
        changes = batch_bounds(self, len(selected), clear_upper=clear_upper)
        if not changes:
            return
        skipped = 0
        for key in selected:
            target = self.target(key)
            if target and self.editable(*target):
                if target[2] or has_bounds(changes):
                    for field, amount in changes.items():
                        self.change(key,amount,field)
            else:
                skipped += 1
        self.render()
        if skipped:
            self.owner.note.update_text(f'{skipped:,} 项库存单位或身份待核 · 暂未设量')

    def clear(self):
        self.drafts[self.scope].clear()
        self.draft_versions[self.scope].clear()
        self.render()

    def history(self):
        if (key := self.board.current()) in self.saved:
            self.owner.history(key)

    def activate(self, enabled):
        entries = self.chosen_policies(not enabled)
        if entries:
            requests = [dict(id=p['id'], expected=p['revision'], store=p['store'], sku=p['sku'], enabled=enabled) for p in entries]
            self.owner.review(requests)

    def save(self):
        edits = self.drafts[self.scope]
        reason = self.reason.text().strip()
        extra, overlay = self.period.values()
        keys = set(edits)
        if extra or reason:
            keys.update(self.chosen_keys())
        if not keys:
            raise ValueError('请先设置库存上限或下限。')
        requests = []
        seen_pairs = set()
        for key in sorted(keys, key=str):
            target = self.target(key)
            if not target:
                raise ValueError('待修改的策略版本已经变化，请重新选择。')
            store, sku, entry = target
            quantities = edits.get(key, {})
            if (overlay or not entry) and not has_bounds(quantities):
                raise ValueError('请为新增策略填写至少一项库存限制 · '+store+' / '+sku)
            req = {'store':store,'sku':sku,**quantities, **extra,
                   'pair_version': self.draft_versions[self.scope].get(key, pair_version(self.by_pair.get((store,sku),())))}
            if overlay:
                if (store,sku) in seen_pairs:
                    raise ValueError('新增临时策略时，每个门店商品组合请选择一行。')
                seen_pairs.add((store,sku))
            if entry and not overlay:
                req.update(id=entry['id'], expected=entry['revision'])
            if reason:
                req['reason'] = reason
            requests.append(req)
        if self.owner.review(requests):
            self.drafts[self.scope].clear()
            self.draft_versions[self.scope].clear()
            self.items[self.scope].clear()
            self.reason.clear()
            self.period.reset()
