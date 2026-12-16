"""Order-level fulfillment presentation, with the existing action buttons."""
from PySide6.QtWidgets import QWidget

from business_ui import grid
from daily_desk import Brief, Sections, panel, row
from fulfillment_detail import plain, stamp
from fulfillment_layout import menus
from history_trace import LIFE_STAGES, PAIRS, count_money, stage_state
from history_trace_pages import choose_product, searchbox
from history_trace_widgets import (Groups, RecordModel, RecordTable, compact_layout,
                                   dropdown, show_value, value_band)
from ui_controls import button


FIELDS = (
    ('name','商品名称',205,'text'), ('sku','商品编码',125,'text'),
    *((key,title,86,'number') for key,title in LIFE_STAGES),
    *((f'delta_{key}',title+'差量',116,'delta') for key,(_,_,title) in PAIRS.items()),
    *((f'value_{key}',title+'估值',119,'money') for key,(_,_,title) in PAIRS.items()),
    ('notes','单据资料说明',245,'text'),
)
GROUPS = (('', (
    ('all','完整生命周期'), *((key,title) for key,(_,_,title) in PAIRS.items()),
    ('unconfirmed','未确认商品'), ('review','资料待核商品'),
)),)
VIEWS = {
    '常规数量': ('signed','return','operations','allocation','payment','purchase','receipt'),
    '原单与付款': ('sku','allocation','jst_order','payment','purchase','notes'),
    '差量与估值': ('sku','delta_return','delta_operations','delta_allocation','delta_purchase',
                    'delta_receipt','delta_total','value_total','notes'),
    '全部字段': tuple(key for key,*_ in FIELDS),
}
BAND_STAGES = {'签发':'signed','回传':'return','运营':'operations','分配':'allocation',
               '实际付款':'payment','采购':'purchase','实收':'receipt'}
MONEY_BASIS = {'signed':'签发货值','return':'按签发价估值','operations':'按签发价估值',
               'allocation':'分配采用价','payment':'实际付款金额','purchase':'采购货值留存依据',
               'receipt':'平台实收入库额'}


class LifecycleProducts(QWidget):
    def __init__(self, owner, dialog):
        super().__init__()
        self.owner, self.dialog = owner, dialog
        self.view = None
        self.updating = False
        outer = compact_layout(self)
        band,self.values = value_band(tuple(BAND_STAGES))
        outer.addWidget(band)
        self.mode = dropdown((('quantity','数量'),('skus','SKU 款数'),('value','货值')))
        self.mode.currentIndexChanged.connect(self.update_totals)
        self.status = Brief('正在读取履约事实')
        headline = row()
        headline.addWidget(self.status,1)
        headline.addWidget(self.mode)
        outer.addLayout(headline)
        left, groups = panel('履约差异')
        self.groups = Groups(GROUPS)
        groups.addWidget(self.groups,1)
        self.groups.currentItemChanged.connect(self.filter)
        middle = QWidget()
        layout = compact_layout(middle)
        right, side = panel('商品履约详情')
        self.name = plain('请选择商品','consoleHeading')
        side.addWidget(self.name)
        self.identity = plain('', 'muted')
        side.addWidget(self.identity)
        self.timeline, self.timeline_model = grid(right,['环节','数量','状态／版本'])
        self.timeline.verticalHeader().hide()
        self.timeline.setMinimumHeight(178)
        side.addWidget(self.timeline,1)
        self.timeline.clicked.connect(self.show_stage_evidence)
        self.timeline.doubleClicked.connect(self.open_stage_document)
        self.stage_evidence = plain('', 'muted')
        side.addWidget(self.stage_evidence)
        self.basis = plain('', 'muted')
        side.addWidget(self.basis)
        self.why = button('查看原签发及决策依据',lambda:self.owner.open_evidence(self.sku()))
        side.addWidget(self.why)
        self.model = RecordModel(FIELDS,self,missing=self.missing)
        self.table = RecordTable(self.model,owner.pref.setdefault('life_columns',{}),owner.queue_save,middle)
        self.table.selectionModel().currentRowChanged.connect(self.select)
        self.table.clicked.connect(self.select)
        self.table.frozen.clicked.connect(self.select)
        self.table.doubleClicked.connect(lambda _:self.owner.open_evidence(self.sku()))
        self.table.frozen.doubleClicked.connect(lambda _:self.owner.open_evidence(self.sku()))
        self.search = searchbox('搜索商品名称／编码／资料说明')
        self.search.textChanged.connect(self.filter)
        self.difference = dropdown((('all','全部商品'),('different','仅看有差异'),('increase','仅看增量'),
                                    ('reduce','仅看减量'),('zero','仅看已确认清零')))
        self.difference.currentIndexChanged.connect(self.filter)
        self.sort = dropdown((('','表头排序'),('amount','按差异货值'),('quantity','按差异数量')))
        self.sort.currentIndexChanged.connect(self.sort_by_change)
        from joined_history import records
        self.joined=records('process',self,layout,self.table,FIELDS,self.filter)
        layout.addWidget(self.table,1)
        self.caption = Brief()
        layout.addWidget(self.caption)
        self.sections = Sections(owner,'lifecycle',middle,left=left,right=right,sizes=[160,680,300])
        bar = row()
        bar.addWidget(self.search,1)
        for widget in (self.difference,self.sort,self.table.field_menu(VIEWS,'履约追踪',owner.queue_save),
                       *self.sections.controls()):
            bar.addWidget(widget)
        outer.addLayout(bar)
        outer.addWidget(self.sections,1)
        self.primary = button('当前环节',self.do_primary,True)
        self.primary.setEnabled(False)
        self.actions = row()
        self.command_menus = []
        self.retry = False
        outer.addLayout(self.actions)

    def set_actions(self, groups):
        # The original buttons continue to own execution and enabled state.
        for title, controls in groups:
            control = menus(title,controls)
            control.setEnabled(False)
            self.command_menus.append(control)
            self.actions.addWidget(control)
        self.actions.addStretch(1)
        self.actions.addWidget(self.primary)

    def missing(self, record, key):
        if key not in dict(LIFE_STAGES):
            return '—'
        if self.view:
            state = stage_state(self.view,key)
            document = self.view['documents'].get(key)
            if document and self.view['health'].get(key):
                return '范围外' if document.get('schema')==2 else '旧单未列出'
            if state=='待处理' and key in ('return','operations','payment','receipt'):
                return '未导入'
            return {'资料待核':'待核','需要重新核对':'待重新核对','不适用':'不适用',
                    '未发生':'未发生'}.get(state,'未确认')
        return '未确认'

    def effective(self,key):
        if self.view and key=='allocation' and self.view['flow_version']==1:
            return 'return','allocation','回传 → 分配（旧流程）'
        return PAIRS[key]

    def use_view(self, view):
        self.view = view
        self.retry = False
        for control in self.command_menus:
            control.setEnabled(True)
        self.updating = True
        self.model.replace(view['rows'])
        self.updating = False
        self.status.update_text(view['status']+(' · '+view['note'] if view.get('note') else ''))
        active = self.primary_button()
        self.primary.setText(active.text() if active else '资料已留存')
        self.primary.setVisible(active is not None)
        self.primary.setEnabled(bool(active and active.isEnabled()))
        self.update_totals()
        self.filter()

    def primary_button(self):
        if not self.view:
            return None
        stage = self.view.get('next')
        if stage=='receipt' and self.view.get('linked_purchase') and self.dialog.ax_receipt.isEnabled():
            return self.dialog.ax_receipt
        if stage in ('payment','receipt') and self.view.get('purchase_waiting') and self.dialog.ax_purchase.isEnabled():
            return self.dialog.ax_purchase
        return self.dialog.import_buttons.get(stage)

    def show_error(self):
        self.retry = True
        self.primary.setText('重新读取')
        self.primary.setVisible(True)
        self.primary.setEnabled(True)

    def reading(self):
        self.status.update_text('正在读取此版本的履约事实')
        self.primary.setEnabled(False)
        for control in self.command_menus:
            control.setEnabled(False)

    def do_primary(self):
        if self.retry:
            self.dialog.refresh()
        elif b:=self.primary_button():
            b.click()

    def update_totals(self,*_):
        metric = self.mode.currentData()
        for caption, stage in BAND_STAGES.items():
            fact = self.view['fulfillment_facts'].get(stage,{}) if self.view else {}
            raw = fact.get(metric)
            dec = None
            if raw is not None:
                from analytics_stage_totals import finite_number
                dec = finite_number(raw)
            display = count_money(dec) if metric=='value' else show_value(dec,'number')
            if dec is not None and metric=='value' and fact.get('unpriced'):
                display += '（部分）'
            field = self.values[caption]
            field.setText(display)
            field.setToolTip(' · '.join(filter(None,(MONEY_BASIS[stage] if metric=='value' else '',fact.get('source')))))

    def sku(self):
        selection = self.model.record(self.table.currentIndex())
        return selection['sku'] if selection else ''

    def filter(self,*_):
        if self.updating or self.view is None:
            return
        self.updating = True
        sku = self.sku() or self.owner.sku
        group = self.groups.key()
        mode = self.difference.currentData()
        terms = self.search.text().casefold().split()
        counts = dict.fromkeys(self.groups.items,0)
        matches = []
        candidates = [i for i,txt in enumerate(self.model.search) if all(t in txt for t in terms)]
        for idx in self.joined.indices(candidates):
            item = self.model.rows[idx]
            values = [item.get('delta_'+key) for key in PAIRS] if group not in PAIRS else [item.get('delta_'+group)]
            numeric = [n for n in values if n is not None]
            current = {
                'all':True,'different':any(n!=0 for n in numeric),'increase':any(n>0 for n in numeric),
                'reduce':any(n<0 for n in numeric),'zero':item['confirmed_zero'],
            }
            if not current[mode]:
                continue
            tags = {'all',*(key for key in PAIRS if item.get('delta_'+key) not in (None,0))}
            if item['unconfirmed']:
                tags.add('unconfirmed')
            if item['review']:
                tags.add('review')
            for key in tags:
                counts[key] += 1
            if group in tags:
                matches.append(idx)
        self.groups.counts(counts)
        if group in PAIRS and group!=getattr(self,'last_group',None):
            one,two,_ = self.effective(group)
            self.table.fields(('sku',one,two,'delta_'+group,'value_'+group,'notes'))
        elif group=='all' and getattr(self,'last_group','all')!='all':
            self.table.fields(self.table.prefs.get('fields',VIEWS['常规数量']))
        self.last_group = group
        self.model.show_indices(matches)
        found = choose_product(self.table,self.model,sku)
        if not found:
            self.table.setCurrentIndex(self.model.index(0,0))
        self.sort_by_change()
        self.caption.update_text(f'{len(matches):,} / {len(self.model.rows):,} 款 · 差额按已留存数量对照')
        self.updating = False
        self.select(update_context=found or not self.owner.sku)

    def sort_by_change(self,*_):
        value = self.sort.currentData()
        if not value:
            return
        group = self.groups.key()
        key = ('value_' if value=='amount' else 'delta_') + (group if group in PAIRS else 'total')
        col = next(i for i,(name,*_) in enumerate(FIELDS) if name==key)
        from PySide6.QtCore import Qt
        self.table.sortByColumn(col,Qt.SortOrder.AscendingOrder)

    def locate(self, sku, reveal=False):
        if not sku or choose_product(self.table,self.model,sku) or not reveal:
            return
        self.updating = True
        self.groups.choose('all')
        self.search.clear()
        self.difference.setCurrentIndex(0)
        self.updating = False
        self.filter()
        choose_product(self.table,self.model,sku)

    def select(self,*_,update_context=True):
        if self.updating:
            return
        item = self.model.record(self.table.currentIndex())
        self.why.setEnabled(bool(item))
        self.name.setText(item.get('name') or item['sku'] if item else '请选择商品')
        self.identity.setText(item['sku'] if item else '')
        self.stage_evidence.setText('')
        if not item or not self.view:
            self.timeline_model.replace([])
            self.basis.setText('')
            return
        if update_context:
            self.owner.sku = item['sku']
        facts = self.view['fulfillment_facts']
        result = []
        for key,title in LIFE_STAGES:
            fact = facts.get(key,{})
            doc = self.view['documents'].get(key) or {}
            version = fact.get('version') or doc.get('version')
            state = stage_state(self.view,key)
            if item.get(key)==0:
                state = '已确认 0'
            evidence = state + (f' · V{version:03d}' if version else '')
            result.append([title,show_value(item.get(key),'number',self.missing(item,key)),evidence])
        self.timeline_model.replace(result)
        self.timeline.reading_controller.apply()
        from PySide6.QtWidgets import QHeaderView
        self.timeline.setColumnWidth(0,89)
        self.timeline.setColumnWidth(1,65)
        self.timeline.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch)
        self.basis.setText('签发至实收差额 '+show_value(item.get('delta_total'),'delta')+
                           ('\n'+item['notes'] if item.get('notes') else ''))

    def show_stage_evidence(self,index):
        if not index.isValid() or not self.view:
            return
        key, title = LIFE_STAGES[index.row()]
        fact = self.view['fulfillment_facts'].get(key,{})
        doc = self.view['documents'].get(key) or {}
        saved = fact.get('saved') or doc.get('saved') or doc.get('at')
        details = ' · '.join(filter(None,(stamp(saved) if saved else '',fact.get('source'))))
        self.stage_evidence.setText(title+' · '+(details or stage_state(self.view,key)))

    def open_stage_document(self,index):
        if index.isValid():
            key,_ = LIFE_STAGES[index.row()]
            btn = self.dialog.views.get(key)
            if btn and btn.isEnabled():
                btn.click()
