"""The order overview and the signed-product workspace."""
from collections import Counter

from PySide6.QtCore import QSignalBlocker, QTimer
from PySide6.QtWidgets import QLineEdit, QProgressBar, QWidget

from console_layout import ResponsiveGrid
from daily_desk import Brief, Sections, panel, row, scroll_pane
from fulfillment_detail import form_fields, plain, stamp
from history_trace import GROUPS, LIFE_STAGES, by_group, count_money, stage_state
from history_trace_widgets import (Groups, RecordModel, RecordTable, compact_layout,
                                   dropdown, show_value, value_band)
from ui_controls import button, label


SIGN_FIELDS = (
    ('name','商品名称',215,'text'), ('sku','商品编码',125,'text'), ('category','商品类目',110,'text'),
    ('type','推荐类型',108,'text'), ('model','原模型建议',96,'number'), ('suggestion','例外后建议',96,'number'),
    ('candidate','候选数',75,'number'), ('signed','签发数',75,'number'), ('amount','签发货值',98,'money'),
    ('reason','核心理由',140,'text'), ('qualified','常规资格',85,'text'),
    ('manual_before','调整前',82,'number'), ('manual_after','调整后',82,'number'),
    ('delta','调整差额',90,'delta'), ('adjustment','调整原因',145,'text'),
    ('price','签发采用价',96,'money'), ('manual_amount','调整货值',90,'money'),
    ('month','近30天销量',102,'number'), ('stock','门店可用',90,'number'),
    ('inbound','门店在途',90,'number'), ('moq','最小出库量',90,'number'),
    ('turnover','资格周转天数',105,'number'), ('threshold','生效阈值',96,'number'),
    ('warehouse','实际供货仓',87,'text'), ('unit','库存单位',82,'text'), ('barcode','条码',115,'text'),
)
SIGN_VIEWS = {
    '常规签发': ('name','type','model','candidate','signed','amount','reason'),
    '模型决策': ('sku','type','model','suggestion','candidate','signed','qualified','reason','turnover','threshold'),
    '人工调整': ('sku','manual_before','manual_after','delta','manual_amount','adjustment','signed'),
    '资金及货值': ('price','amount','manual_amount','signed','candidate','reason'),
    '库存及需求': ('category','month','stock','inbound','moq','model','signed'),
    '全部字段': tuple(key for key,*_ in SIGN_FIELDS),
}


def searchbox(placeholder):
    line = QLineEdit()
    line.setPlaceholderText(placeholder)
    line.setClearButtonEnabled(True)
    return line


def choose_product(table, model, sku):
    for position, index in enumerate(model.indices):
        if model.rows[index]['sku'] == sku:
            item = model.index(position,0)
            table.setCurrentIndex(item)
            table.scrollTo(item)
            return True
    return False


def form_caption(form):
    form.setContentsMargins(0,0,0,0)
    return form


SUMMARY_FIELDS = ('商品编码','推荐类型','原模型建议','候选数量','最终签发货值','较原模型增减','核心理由','签发前调整')


class SignedProducts(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.totals = {}
        self.filtering = False
        outer = compact_layout(self)
        middle = QWidget()
        main = compact_layout(middle)
        left, filters = panel('商品决策分组')
        self.groups = Groups(GROUPS)
        filters.addWidget(self.groups,1)
        right, detail = panel('商品决策摘要')
        self.name = plain('', 'consoleHeading')
        detail.addWidget(self.name)
        band, self.selected_values = value_band(('最终签发数量',))
        detail.addWidget(band)
        form, self.info = form_fields(SUMMARY_FIELDS)
        detail.addLayout(form_caption(form))
        self.explain = button('查看决策依据',lambda:owner.open_evidence(self.sku()),True)
        self.formation = button('查看数量形成过程',lambda:owner.open_evidence(self.sku(),'数量形成过程'))
        detail.addWidget(self.explain)
        detail.addWidget(self.formation)
        detail.addStretch(1)
        self.model = RecordModel(SIGN_FIELDS,self)
        self.table = RecordTable(self.model,owner.pref.setdefault('signed_columns',{}),owner.queue_save,middle)
        self.type_filter = dropdown((('', '全部推荐类型'),))
        self.category_filter = dropdown((('', '全部类目'),))
        self.issue_filter = dropdown((('', '叠加条件'), *((k,n) for _, pairs in GROUPS for k,n in pairs if k!='all')))
        self.search = searchbox('搜索商品名称／编码／条码')
        self.debounce = QTimer(self);self.debounce.setSingleShot(True);self.debounce.setInterval(150)
        self.debounce.timeout.connect(self.apply)
        self.search.textChanged.connect(lambda _:self.debounce.start())
        self.search.returnPressed.connect(self.apply)
        from joined_history import records
        self.joined=records('signed',self,main,self.table,SIGN_FIELDS,self.apply)
        main.addWidget(self.table,1)
        self.caption = Brief()
        main.addWidget(self.caption)
        self.sections = Sections(owner,'signed',middle,left=left,right=right,sizes=[170,690,300])
        self.field_view = self.table.field_menu(SIGN_VIEWS,'签发明细',owner.queue_save)
        tools = row()
        tools.addWidget(self.search,1)
        for control in (self.type_filter,self.category_filter,self.issue_filter,self.field_view,*self.sections.controls()):
            tools.addWidget(control)
        outer.addLayout(tools)
        outer.addWidget(self.sections,1)
        for widget in (self.type_filter,self.category_filter,self.issue_filter):
            widget.currentIndexChanged.connect(self.apply)
        self.groups.currentItemChanged.connect(self.apply)
        self.table.selectionModel().currentRowChanged.connect(self.select)
        self.table.clicked.connect(self.select)
        self.table.frozen.clicked.connect(self.select)
        self.table.doubleClicked.connect(lambda _:owner.open_evidence(self.sku()))
        self.table.frozen.doubleClicked.connect(lambda _:owner.open_evidence(self.sku()))
        self.select()

    def sku(self):
        selected = self.model.record(self.table.currentIndex())
        return selected['sku'] if selected else ''

    def replace(self, products):
        self.filtering = True
        self.model.replace(products)
        self.totals = Counter(flag for p in products for flag in p['flags'])
        for key, widget in (('type',self.type_filter),('category',self.category_filter)):
            current = widget.currentData()
            with QSignalBlocker(widget):
                while widget.count() > 1:
                    widget.removeItem(1)
                for value in sorted({p[key] for p in products if p[key]},key=str):
                    widget.addItem(str(value),value)
                widget.setCurrentIndex(max(widget.findData(current),0))
        self.filtering = False
        self.apply()

    def apply(self,*_):
        if self.filtering:
            return
        self.debounce.stop()
        self.filtering = True
        sku = self.sku() or self.owner.sku
        group, extra = self.groups.key(), self.issue_filter.currentData()
        kind, category = self.type_filter.currentData(), self.category_filter.currentData()
        terms = self.search.text().casefold().split()
        matches = [i for i,p in enumerate(self.model.rows)
                   if (not kind or p['type']==kind) and (not category or p['category']==category)
                   and (not extra or extra in p['flags'])
                   and all(term in self.model.search[i] for term in terms)]
        matches = self.joined.indices(matches)
        totals = Counter(flag for i in matches for flag in self.model.rows[i]['flags'])
        self.groups.counts(totals if terms or kind or category or extra or self.joined.plan else self.totals)
        self.model.show_indices(i for i in matches if group in self.model.rows[i]['flags'])
        self.caption.update_text(f'当前 {self.model.rowCount():,} 条 · 本版本 {len(self.model.rows):,} 条')
        found = choose_product(self.table,self.model,sku)
        if not found:
            self.table.setCurrentIndex(self.model.index(0,0))
        self.filtering = False
        self.select(update_context=found or not self.owner.sku)

    def locate(self, sku, reveal=False):
        if not sku or choose_product(self.table,self.model,sku) or not reveal:
            return
        self.filtering=True
        self.groups.choose('all')
        for widget in (self.type_filter,self.category_filter,self.issue_filter):
            widget.setCurrentIndex(0)
        self.search.clear()
        self.filtering=False
        self.apply()
        choose_product(self.table,self.model,sku)

    def select(self, *_, update_context=True):
        if self.filtering:
            return
        p = self.model.record(self.table.currentIndex())
        self.explain.setEnabled(bool(p))
        self.formation.setEnabled(bool(p))
        self.name.setText(p['name'] or p['sku'] if p else '请选择商品')
        values = {}
        self.selected_values['最终签发数量'].setText('—')
        if p:
            unit = p['unit'] or ''
            signed, model = p['signed'], p['model']
            delta = signed-model if signed is not None and model is not None else None
            self.selected_values['最终签发数量'].setText(show_value(signed,'number') + (' '+unit if signed is not None else ''))
            values = dict(zip(SUMMARY_FIELDS, (
                p['sku'], p['type'], show_value(model,'number'), show_value(p['candidate'],'number'),
                count_money(p['amount']), show_value(delta,'delta'), p['reason'], p['adjustment'],
            )))
            if update_context:
                self.owner.sku = p['sku']
        for field, (_, entry) in self.info.items():
            entry.setText(str(values.get(field) or '—'))


STRUCTURE = (('signed','已签发商品'),('unsigned','未签发商品'),('moving','动销补货'),
             ('recovery','缺货恢复'),('must','必卖商品'),('new','新品商品'),('manual','签发前调整'))


class Overview(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.totals = {}
        self.scope = None
        self.life = None
        outer = compact_layout(self)
        body = QWidget()
        layout = compact_layout(body)
        metrics, self.values = value_band(('最终签发货值','签发商品','工作商品','当前环节'))
        layout.addWidget(metrics)
        box, steps = panel('履约进度')
        self.steps = {}
        nodes = []
        for code,title in LIFE_STAGES:
            field = button(title,lambda checked=False,stage=code:owner.open_lifecycle(stage))
            field.setObjectName('traceNode')
            field.setToolTip(title)
            nodes.append(field)
            self.steps[code] = field, title
        steps.addWidget(ResponsiveGrid(nodes,8,118))
        layout.addWidget(box)
        classes, counts = panel('签发商品结构')
        self.mode = dropdown((('count','SKU 款数'),('value','签发货值')))
        overlap = Brief('部分分类允许重叠')
        bar = row()
        bar.addWidget(overlap,1)
        bar.addWidget(self.mode)
        counts.addLayout(bar)
        self.tags = {}
        for key,title in STRUCTURE:
            b = button(title,lambda checked=False,c=key:owner.open_signed(c))
            b.setObjectName('auxiliary')
            progress = QProgressBar()
            progress.setTextVisible(False)
            progress.setRange(0,1000)
            progress.setFixedHeight(5)
            reading = plain('—')
            counts.addLayout(row(b,None,reading))
            counts.addWidget(progress)
            self.tags[key] = (b,progress,reading)
        self.mode.currentIndexChanged.connect(self.refresh_groups)
        bases, detail = panel('历史决策与业务依据')
        form, self.basis = form_fields(('查看签发版本','当前有效版本','当时模型版本','归档时间','模型建议货值',
                                       '模型候选商品','调整商品与差额'))
        detail.addLayout(form)
        links = row()
        for text, fn in (('当时参数与规则',lambda:owner.open_evidence(owner.sku,'当时参数')),
                         ('查看原始附件',owner.show_attachments),('此单操作日志',owner.events)):
            action = button(text,fn)
            action.setObjectName('auxiliary')
            links.addWidget(action)
        links.addStretch(1)
        detail.addLayout(links)
        detail.addStretch(1)
        layout.addWidget(ResponsiveGrid([classes,bases],2,300),1)
        outer.addWidget(scroll_pane(body),1)
        self.note = Brief('正在读取历史签发')
        self.next_step = button('进入履约追踪',owner.open_next,True)
        outer.addLayout(row(self.note,None,self.next_step))

    def set_signing(self, head, view):
        self.scope = head
        self.totals = by_group(view['trace'])
        current = self.owner.rev.itemText(self.owner.rev.findData(head['current_revision'])) if self.owner.rev.findData(head['current_revision']) >= 0 else ''
        models = {p['sku'] for p in view['trace'] if p.get('candidate') is not None and p['candidate']>0}
        adjustments = [p for p in view['trace'] if 'manual' in p['flags']]
        known = [p['manual_amount'] for p in adjustments if p['manual_amount'] is not None]
        values = (self.owner.version_text(head),current or '待核',view['model_version'] or '未留存',stamp(head.get('saved')),
                  count_money(view['summary'].get('calculated_amount')), f'{len(models):,} 款',
                  f'{len(adjustments):,} 款 · '+(count_money(sum(known))+('（部分）' if len(known)<len(adjustments) else '') if known else '—'))
        for (_, entry), value in zip(self.basis.values(),values):
            entry.setText(value)
        for title, value in (('最终签发货值',count_money(view['summary'].get('amount'))),
                             ('签发商品',f"{self.totals.get('signed',{}).get('count',0):,} 款"),
                             ('工作商品',f"{self.totals.get('working',{}).get('count',0):,} 款")):
            self.values[title].setText(value)
        self.refresh_groups()
        self.update_lifecycle(None)

    def refresh_groups(self,*_):
        k = self.mode.currentData()
        base = self.totals.get('all' if k=='count' else 'signed',{}).get(k,0)
        for key,(_, progress, reading) in self.tags.items():
            item = self.totals.get(key,{})
            value = item.get(k,0)
            reading.setText((f'{value:,} 款' if k=='count' else count_money(value) +
                             ('（部分）' if item.get('unpriced') else '')))
            progress.setValue(int(1000 * min(value/base,1)) if base else 0)

    def update_lifecycle(self, view):
        self.life = view
        self.values['当前环节'].setText(view['status'] if view else '待读取')
        for key,(control,title) in self.steps.items():
            state = stage_state(view,key) if view else ('已完成' if self.scope and key=='signed' else '待读取')
            control.setText(title+'\n'+state)
            control.setProperty('nodeTone','done' if state.startswith('已') else
                                'wait' if state in ('待处理','资料待核','需要重新核对','部分完成','受理待核') else 'quiet')
            control.style().unpolish(control)
            control.style().polish(control)
            control.setToolTip(title+' · '+state)
        self.note.update_text((view.get('note') or view['status']) if view else '正在读取此版本的履约事实')
        self.next_step.setText('进入对应履约处理' if view and view.get('next') else '打开履约追踪')
