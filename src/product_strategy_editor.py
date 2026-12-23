"""Optional effective dates and the explicit multi-store configuration dialog."""
from functools import partial

from PySide6.QtCore import QDate, QTimer, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QDateEdit, QDialog, QFormLayout, QLineEdit, QMessageBox, QVBoxLayout, QWidget

from business_ui import run
from configuration_ui import Board, fit_dialog, heading
from daily_desk import Brief, row
from policy_editor_ui import Picker as StoreList
from product_bounds_ui import FIELDS, batch_bounds, display, edit_value
from product_catalog_filters import combo, fill
from product_catalog_picker import EditableRows, Picker, configure_edits
from product_catalog_tasks import LatestRead
from product_catalog import price_sites, price_summary
from product_catalog_ui import Pager, Publications, labels, warehouse_prices
from product_catalog_price import short_warehouse, valuation
from product_strategy_batch import Scope, assign, draft_values, make_requests, read_scope
from product_strategy_identity import SKU_UNIT
from scheduled_snapshots import subset
from ui_controls import button, label

AUTO = 'keep'
PERIODS = (('按原有效期；新策略立即长期有效', AUTO), ('立即生效 · 长期有效','long'),
           ('立即生效 · 指定截止日期','end'), ('指定日期开始 · 长期有效','start'),
           ('指定日期开始 · 指定截止日期','range'))


def time_text(start, end):
    return f'{start} 至 {end}（含）' if end else f'{start} 起长期有效'


class Effective(QWidget):
    changed = Signal()

    def __init__(self, day, *, preserve=True, overlay=True, parent=None):
        super().__init__(parent)
        self.day = day
        self.prefers_preserve = preserve
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(4)
        self.advanced = button('高级生效设置', self.toggle)
        self.advanced.setCheckable(True)
        self.tip = Brief('保留原策略日期；新增默认立即生效、长期有效' if preserve else '默认立即生效、长期有效')
        period_bar = row(self.advanced)
        period_bar.addWidget(self.tip, 1)
        layout.addLayout(period_bar)
        self.extras = QWidget()
        layout.addWidget(self.extras)
        form = QFormLayout(self.extras)
        form.setContentsMargins(0,0,0,2)
        self.mode = combo(PERIODS if preserve else PERIODS[1:])
        self.mode.setObjectName('productStrategyEffectiveMode')
        form.addRow('生效方式', self.mode)
        self.start = self.date(day)
        self.end = self.date(day)
        form.addRow('开始日期', self.start)
        form.addRow('截止日期（含当日）', self.end)
        self.name = QLineEdit()
        self.name.setMaxLength(100)
        self.name.setPlaceholderText('留空使用原名称或由系统生成')
        form.addRow('策略名称（可选）', self.name)
        self.overlay = QCheckBox('新增临时策略，保留原策略')
        self.overlay.setVisible(overlay)
        if overlay:
            form.addRow(self.overlay)
            form.addRow(Brief('重叠上限取小。需要临时放宽时，将原上限和恢复上限按互不重叠的日期段维护，再添加临时上限。'))
        self.has_overlay = overlay
        self.extras.hide()
        self.mode.currentIndexChanged.connect(self.show_dates)
        self.overlay.toggled.connect(self.overlay_changed)
        self.show_dates()

    @staticmethod
    def date(day):
        value = QDate.fromString(day, 'yyyy-MM-dd')
        editor = QDateEdit(value)
        editor.setDisplayFormat('yyyy-MM-dd')
        editor.setCalendarPopup(True)
        return editor

    def toggle(self, *_):
        self.extras.setVisible(self.advanced.isChecked())

    def overlay_changed(self, checked):
        if checked and self.mode.currentData() not in ('end','range'):
            self.mode.setCurrentIndex(self.mode.findData('end'))
        self.show_dates()

    def show_dates(self, *_):
        mode = self.mode.currentData()
        form = self.extras.layout()
        form.setRowVisible(self.start, mode in ('start','range'))
        form.setRowVisible(self.end, mode in ('end','range'))
        self.tip.update_text(dict((value, title) for title,value in PERIODS)[mode])
        self.changed.emit()

    def values(self):
        if not self.advanced.isChecked():
            return {}, False
        mode = self.mode.currentData()
        overlay = self.has_overlay and self.overlay.isChecked()
        if overlay and mode not in ('end','range'):
            raise ValueError('新增临时策略需指定截止日期')
        out = {}
        if mode != AUTO:
            out['start'] = self.start.date().toString('yyyy-MM-dd') if mode in ('start','range') else self.day
            out['end'] = self.end.date().toString('yyyy-MM-dd') if mode in ('end','range') else None
            if out['end'] and out['end'] < out['start']:
                raise ValueError('截止日期须等于或晚于生效日期')
        if self.name.text().strip():
            out['name'] = self.name.text().strip()
        return out, overlay

    def set_day(self, day):
        if day != self.day:
            for editor in (self.start,self.end):
                if editor.date().toString('yyyy-MM-dd') == self.day:
                    editor.setDate(QDate.fromString(day,'yyyy-MM-dd'))
            self.day = day

    def reset(self):
        self.mode.setCurrentIndex(0)
        self.overlay.setChecked(False)
        self.name.clear()
        self.advanced.setChecked(False)
        self.toggle()


STORE_FILTERS = (('province','全部省份'),('city','全部城市'),('district','全部区县'),
                 ('store_type','全部店型'),('status','全部经营状态'),
                 ('primary','全部主供仓'),('frequency','全部定时频次'))


class StorePicker(QDialog):
    def __init__(self, parent, stores, *, preselected=(), plans=(), configured=None):
        super().__init__(parent)
        self.setWindowTitle('选择门店')
        self.result_values = ()
        layout = QVBoxLayout(self)
        from joined_filter import Field
        from joined_fields import cell_value
        attributes={'province':'省份','city':'城市','district':'区县','primary':'主供仓',
                    'secondary':'次供仓','frequency':'定时频次','supply_state':'供货关系'}
        filters_extra=[Field(key,title,'enum',choices=tuple(sorted({str(data[key]) for data in stores.values()
                                         if data.get(key) and data[key] not in ('未设置','待核','—')})))
                       for key,title in attributes.items()]
        plans=tuple(plans)
        memberships={code:set() for code in stores}
        for plan in plans:
            for item in plan['stores']:
                if item['code'] in memberships:memberships[item['code']].add(plan['name'])
        if plans:
            filters_extra.append(Field('membership','补货计划','tags',choices=tuple(sorted({p['name'] for p in plans}))))
        if configured is not None:
            configured=frozenset(configured)
            filters_extra.append(Field('configured','已配置商品策略','flag'))
        def extra(code):
            data=stores[code]
            return {**{f.key:cell_value(f,data.get(f.key)) for f in filters_extra if f.key in attributes},
                    'membership':memberships[code],'configured':code in (configured or ())}
        self.picker = StoreList('门店', ('门店名称','门店编码','省市区县','店型','经营状态'), self,
                                extra_fields=filters_extra,extra_record=extra)
        self.picker.set_rows([(code, (p.get('name', code), code, ' / '.join(filter(None, (
            p.get('province'),p.get('city'),p.get('district')))), p.get('store_type') or '—', p.get('status') or '—'))
            for code,p in stores.items()])
        for column,width in enumerate((65,162,92,175,72,95)):
            self.picker.table.setColumnWidth(column,width)
        self.picker.select(preselected)
        fields = {}
        filters = row()
        for field,title in STORE_FILTERS:
            values = sorted({p[field] for p in stores.values() if p.get(field)})
            fields[field] = combo(((title,''), *((value,value) for value in values)))
            fields[field].setMinimumContentsLength(6)
            filters.addWidget(fields[field],1)
        groups = [('全部分组',None)]
        if configured is not None:
            groups.extend((('已配置商品策略',frozenset(configured)),
                           ('未配置商品策略',frozenset(stores)-frozenset(configured))))
        groups.extend((p['name'],frozenset(item['code'] for item in p['stores'])) for p in plans)
        membership = combo(groups)
        membership.setMinimumContentsLength(9)

        def filter_stores(*_):
            group = membership.currentData()
            values = {key:box.currentData() for key,box in fields.items() if box.currentData()}
            from store_profile_query import matches
            self.picker.predicate = lambda code: (group is None or code in group) and matches(stores[code], values)
            self.picker.rebuild()

        for box in (*fields.values(),membership):
            box.currentIndexChanged.connect(filter_stores)
        self.picker.filters.addWidget(membership)
        layout.addLayout(filters)
        layout.addWidget(self.picker, 1)
        layout.addLayout(row(None,button('取消',self.reject),button('确认选择',self.apply,True)))
        fit_dialog(self, 1080, 690)

    def apply(self):
        self.result_values = tuple(self.picker.checked)
        self.accept()


MODES = (('全部统一配置','uniform'),('按商品配置','sku'),
         ('按门店配置','store'),('逐组合配置','pair'))


class BatchRows(EditableRows):
    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        value = super().data(index,role)
        if role == Qt.ItemDataRole.EditRole and value in ('混合值','未修改','—'):
            return ''
        return value


class SpecialEditor(QDialog):
    def __init__(self, owner, preselected=(), products=(), initial='uniform'):
        super().__init__(owner)
        self.owner = owner
        self.stores = tuple(dict.fromkeys(preselected))
        self.products = tuple(dict.fromkeys(products))
        self.specs = {}
        self.scope,self.previous,self.floors = Scope(),{},{}
        self.draft = {}
        self.resolving = False
        self.render_timer = QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.timeout.connect(self.render)
        self.reader = LatestRead(self)
        self.reader.ready.connect(self.adopt_scope)
        self.setWindowTitle('商品经营策略 · 批量专项配置')
        self.setObjectName('productStrategySpecial')
        layout = QVBoxLayout(self)
        layout.setSpacing(6)
        self.note = Brief()
        heading(layout, '批量专项配置', (button('导入 Excel', self.import_book),))
        self.publications = Publications(owner.manager,self)
        layout.addWidget(self.publications)
        self.store_button = button('选择门店', self.choose_stores)
        self.product_button = button('选择商品', self.choose_products)
        pick = row(self.store_button, self.product_button)
        pick.addWidget(self.note,1)
        layout.addLayout(pick)
        self.scope_note = Brief()
        layout.addWidget(self.scope_note)
        self.reason = QLineEdit()
        self.reason.setMaxLength(200)
        self.reason.setPlaceholderText('新增策略须填写经营原因，修改已有策略可沿用原原因')
        self.mode = combo(MODES)
        self.mode.setObjectName('productBatchQuantityMode')
        self.mode.setMinimumContentsLength(10)
        self.mode.setCurrentIndex(self.mode.findData(initial))
        self.mode.currentIndexChanged.connect(self.mode_changed)
        self.apply_fields = button('设置上下限', lambda:self.owner.perform(self.uniform))
        self.clear_upper = button('清除上限', lambda:self.owner.perform(lambda:self.uniform(clear_upper=True)))
        self.stop = button('停用策略', lambda:self.owner.perform(self.disable))
        layout.addLayout(row(self.mode, self.apply_fields, self.clear_upper,self.stop,None))
        layout.addWidget(Brief('双击新下限或新上限逐项调整，空白保留已有待改量，输入「清除」移除该侧限制。模式切换会保留待修改。'))
        self.period = Effective(owner.day, preserve=True, overlay=True)
        layout.addWidget(self.period)
        columns = (('name','门店／商品',247),('unit','库存单位',65),('old_min','当前下限',82),
                   ('old_max','当前上限',82),('new_min','新下限',80),('new_max','新上限',80),
                   ('state','待改性质',78),('hb_price','河北基本售价',134),('sd_price','山东基本售价',134),
                   ('actual','本批实际供货仓',124),('scope','覆盖组合',85),('sku','商品编码',116),
                   ('category','商品类目',113),('tags','商品标签',138),('hit','售价命中',148),
                   ('value','待改上下限货值',175),('issue','资料待核',155))
        self.board = Board(self,'productSpecial','库存目标配置',columns,selectable=False,model_factory=BatchRows,
                           field_views={'库存配置':('name','unit','old_min','old_max','new_min','new_max','state',
                                                 'scope','hb_price','sd_price'),
                                        '商品与目标货值':('name','sku','unit','category','tags','hb_price','sd_price',
                                                       'actual','hit','value','issue')})
        if 'fields' not in self.board.pref:
            self.board.set_fields(self.board.field_views['库存配置'],save=False)
        configure_edits(self.board,4,5)
        self.board.model.field_edited.connect(self.changed)
        self.board.focused.connect(self.actions)
        self.price_note = Brief()
        layout.addWidget(self.board,1)
        layout.addWidget(self.price_note)
        self.pages = Pager()
        self.pages.moved.connect(self.render)
        self.confirm = button('核对全部待修改', lambda:self.owner.perform(self.apply), True)
        self.clear = button('清空待修改',self.clear_draft)
        layout.addLayout(row(label('经营原因'),self.reason))
        layout.addLayout(row(self.pages,None,self.clear,button('取消',self.reject),self.confirm))
        owner.manager.loaded.connect(self.catalog_changed)
        self.resolve()
        fit_dialog(self,1180,780)

    def done(self, result):
        self.reader.stop()
        self.render_timer.stop()
        super().done(result)

    def choose_stores(self):
        from replenishment_plans import Repository
        plans = Repository(self.owner.repo.path).list()
        picker = StorePicker(self,self.owner.stores,preselected=self.stores,plans=plans,
                             configured=self.owner.configured_stores)
        if picker.exec() == QDialog.DialogCode.Accepted and picker.result_values!=self.stores:
            self.stores = picker.result_values
            self.resolve()

    def current_results(self):
        host = self.owner.host
        return host.results if host.job_day==self.owner.day else {}

    def choose_products(self):
        picker = Picker(self,self.owner.host,preselected=self.products,
                        actual_prices=bool(self.current_results()),choice_specs=self.specs,allow_empty=True)
        if picker.exec() == QDialog.DialogCode.Accepted:
            selected = tuple(picker.result_values)
            specs = picker.result_specs
            if selected!=self.products or specs!=self.specs:
                self.products,self.specs = selected,specs
                self.resolve()

    def import_book(self):
        self.owner.perform(self.owner.import_book)

    def resolve(self):
        self.resolving = True
        self.scope_note.update_text('正在读取已选组合及策略版本…')
        self.pages.index = 0
        self.actions()
        results = self.current_results() if self.specs else {}
        retained = subset(results,[code for code in self.stores if code in results])
        if self.specs and results:
            from strategy_box_ui import capture
            retained = capture(self.owner, self.owner.day, self.stores)
        args = (self.owner.repo,self.stores,self.products,dict(self.specs),self.owner.manager.data,
                retained,self.owner.day)
        self.reader.submit(lambda cancel:read_scope(*args,cancel))

    def adopt_scope(self, data, error):
        self.resolving = False
        if error:
            self.scope,self.previous,self.floors = Scope(),{},{}
            self.render()
            self.scope_note.update_text('已选范围读取待核 · '+error)
            return
        self.scope,self.previous,self.floors = data
        self.render()

    def catalog_changed(self, _):
        # Catalogue changes update the display while the user-selected identities stay fixed.
        self.render()

    def mode_changed(self, *_):
        self.pages.index = 0
        self.render()

    def targets(self, key=None):
        mode = self.mode.currentData()
        if key is None and mode!='uniform':
            key = self.board.current()
        return self.scope.section(mode,key) if (mode=='uniform' or key is not None) else ()

    def amend(self, pairs, fields):
        total = len(pairs)
        if not total or not fields:
            return
        args = (self.draft,pairs,fields,self.previous,self.owner.manager.data,self.scope.warehouses,self.owner.day)
        if total>800:
            self.draft = run(self,partial(assign,total=total),args,
                             f'更新 {total:,} 个待修改组合')
        else:
            self.draft = assign(*args,lambda _:None,None)
        self.render_timer.start(0)

    def changed(self,key,column,value):
        def update():
            if value and value not in ('混合值','未修改','—'):
                field,title = FIELDS[column-4]
                self.amend(self.targets(key),{field:edit_value(value,title)})
        self.owner.perform(update)
        self.render_timer.start(0)

    def uniform(self, *, clear_upper=False):
        targets = self.targets()
        fields = batch_bounds(self,len(targets),clear_upper=clear_upper)
        if fields:
            self.amend(targets,fields)

    def disable(self):
        targets = self.targets()
        count = len(targets)
        if count and QMessageBox.question(self,'停用所选策略',
              f'把当前范围中的 {count:,} 个组合加入待停用。保存前会核对现有策略与版本。')==QMessageBox.StandardButton.Yes:
            self.amend(targets,{'enabled':False})

    def clear_draft(self):
        self.draft.clear()
        self.render()

    def render(self, *_):
        scope = self.scope
        mode = self.mode.currentData()
        keys = {'store':scope.stores,'sku':scope.products,'pair':scope.rows,'uniform':(None,) if scope.theoretical else ()}[mode]
        self.pages.total(len(keys))
        catalog = self.owner.manager.data
        rows = []
        for key in self.pages.subset(keys):
            store = key[0] if mode=='pair' else key if mode=='store' else ''
            sku = key[1] if mode=='pair' else key if mode=='sku' else ''
            item = catalog.products.get(sku) if catalog and sku else None
            name = ' / '.join(filter(None,(self.owner.stores.get(store,{}).get('name',store),
                                          item.name if item else sku)))
            pairs = scope.section(mode,key)
            old_low,old_high,low,high,stage = draft_values(pairs,self.floors,self.draft)
            prices = warehouse_prices(item) if sku else ('—','—')
            actual = scope.warehouses.get((store,sku),'')
            category = tags = hit = value = issue = '—'
            if item:
                category = ' / '.join(dict.fromkeys(' › '.join(filter(None,site.category)) for site in item.sites.values()))
                tags = ' / '.join(short_warehouse(w)+' '+labels(site) for w,site in item.sites.items())
                issue = item.identity_issue or ' · '.join(item.issues) or '已核对'
                spec = self.specs.get(sku)
                if spec:
                    hit = price_summary(price_sites(item,spec,actual=actual or None),lack='当前价不再命中')
                if mode=='pair' and (editing := self.draft.get((store,sku))):
                    lows = editing.fields.get('minimum')
                    highs = editing.fields.get('maximum')
                    value = ' · '.join(short_warehouse(wh)+' '+' ／ '.join(
                        output if field in editing.fields else '沿用' for field,output in
                        zip(('minimum','maximum'),valuation((lows,highs),site.sale_price)))
                        for wh,site in item.sites.items() if not actual or wh==actual)
            unit = item.unit or ('待核' if item.identity_issue else SKU_UNIT) if item else '按SKU'
            rows.append((key,(name or '本次所选门店与商品',unit,
                              old_low,old_high,low,high,stage,*prices,actual or '—',len(pairs),
                              sku or '—',category,tags,hit,value,issue)))
        self.board.model.editable = {key for key, values in rows if values[2]!='—'}
        self.board.replace(rows)
        self.note.update_text(f'已选 {len(self.stores):,} 家门店 · {len(self.products):,} 款商品')
        outside = sum(not scope.includes(pair) for pair in self.draft)
        if not self.resolving:
            self.scope_note.update_text(
                f'理论 {scope.theoretical:,} 组 · 实际 {len(scope.rows):,} 组 · '
                f'不符合 {scope.excluded:,} 组 · 供货仓或基本售价待核 {scope.unresolved:,} 组 · '
                f'待修改 {len(self.draft):,} 组（选择外 {outside:,}）')
        self.actions()

    def actions(self, *_):
        if not hasattr(self,'confirm'):
            return
        targets = self.mode.currentData()=='uniform' or self.board.current() is not None
        ready = not self.resolving and bool(self.scope.rows) and targets
        for control in (self.apply_fields,self.clear_upper,self.stop):
            control.setEnabled(ready)
        self.clear.setEnabled(bool(self.draft))
        self.confirm.setEnabled(bool(self.draft) and not self.resolving)
        if self.specs:
            self.price_note.update_text(
                '实际供货仓范围按选取时的留存计算确定。刷新基本售价时保留已选组合；重新选择后才核对新范围。')
        else:
            self.price_note.update_text('基本售价来自各仓商品资料，可在差异预览查看按门店售价估算的分仓目标货值。')

    def apply(self):
        rules,overlay = self.period.values()
        if overlay and any(edit.fields.get('enabled') is False for edit in self.draft.values()):
            raise ValueError('待停用策略请单独保存。本次新增临时策略须设置库存上下限。')
        requests = run(self,make_requests,(self.draft,rules,self.reason.text().strip(),overlay),
                       '核对待修改范围')
        scope = self.scope
        context = {'stores': len(self.stores), 'products':len(self.products),
                   'theoretical':scope.theoretical,'actual':len(scope.rows),'excluded':scope.excluded,
                   'unresolved':scope.unresolved,'outside':sum(not scope.includes(pair) for pair in self.draft),
                   'clear_absent':len(self.draft)-len(requests),
                   'warehouses':{pair:edit.warehouse for pair,edit in self.draft.items() if edit.warehouse}}
        if self.owner.review(requests,parent=self,context=context):
            self.accept()
