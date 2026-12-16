"""Detail and after-aggregation editors for the same frozen analytical report."""
from dataclasses import replace

from PySide6.QtWidgets import QHBoxLayout,QComboBox
from PySide6.QtCore import QSignalBlocker
from joined_filter import Group,pack,unpack
from joined_filter_ui import FilterBar
from joined_analytics import DETAIL,LEVELS,TREND,group_fields,line


class Criteria:
    def __init__(self,page,layout):
        from order_analytics import STAGES
        self.page=page
        self.bars={}
        self.layout=layout
        self.summary=None
        self.level=QComboBox()
        self.level.setAccessibleName('再按汇总结果筛选')
        self.level.addItem('再筛汇总…','')
        for value,(title,_) in LEVELS.items():
            self.level.addItem('再筛'+title,value)
        self.level.setToolTip('先筛商品再重算合计，最后保留满足合计条件的完整分组。清空汇总条件后可换分组。')
        keys=('day','store','store_name','warehouse','order','sku','name','unit','category','group','price',*STAGES)
        self.detail=FilterBar('analytics.lines',DETAIL,page,anchor=page,scope_note='先筛商品明细 · 再按命中明细重算汇总',
                              pins=('warehouse','group','sku','price'),deferred=True,compact=True,as_of=self.today)
        page.joined=self.detail
        self.detail.changed.connect(page.query)
        self.targets=[]
        for name in ('detail','pending'):
            table=page.tables[name]
            self.detail.attach(table,dict(enumerate(keys)))
            self.targets.append(self.detail.heads[-1])
        row=QHBoxLayout()
        row.addWidget(self.detail,1)
        row.addWidget(self.level)
        layout.addLayout(row)
        self.position=layout.count()
        self.level.currentIndexChanged.connect(self.change)

    def today(self):
        return self.page.end.text().strip()

    def change(self):
        level=self.level.currentData()
        if self.summary:
            self.summary.hide()
            for head in self.summary.heads:head.queue()
        self.summary=None
        if not level:return
        if level not in self.bars:
            fields=group_fields(level)
            bar=FilterBar('analytics.groups.'+level,fields,self.page,anchor=self.page,
                          pins=('value_signed','quantity_payment','missing_receipt'),
                          scope_note='按筛选后'+LEVELS[level][0]+'汇总 · 已知合计与待核款数分列',
                          deferred=True,compact=True,as_of=self.today)
            bar.changed.connect(self.page.query)
            bar.attach(self.page.tables[level],{0:'store_name'})
            self.bars[level]=bar
            self.layout.insertWidget(self.position,bar)
        self.summary=self.bars[level]
        self.summary.show()
        self.headers()

    def headers(self):
        import analytics_stage_totals as stages
        import order_analytics as orders
        mode=self.page.metric_choice.currentData()
        for head in self.targets:
            head.pairs={} if mode=='coverage' else dict(enumerate((
                'day','store','store_name','warehouse','order','sku','name','unit','category','group','price',*orders.STAGES)))
            head.queue()
        if self.summary:
            head=self.summary.heads[0]
            cols={0:'store_name',1:'warehouse',2:'order'}
            head.pairs={} if mode=='coverage' else {
                **{i:k for i,k in cols.items() if k in self.summary.by_key},
                **{i:mode+'_'+s for i,s in enumerate(stages.STAGES,3)}}
            head.queue()

    def spec(self):
        data={}
        if self.detail.plan:data['detail']=pack(self.detail.plan.tree)
        if self.summary and self.summary.plan:
            data.update(level=self.level.currentData(),summary=pack(self.summary.plan.tree))
        return dict(joined_filter=data) if data else {}

    def controls(self,busy):
        self.page.views.setEnabled(not busy)
        self.detail.setEnabled(not busy)
        if self.summary:self.summary.setEnabled(not busy)
        self.level.setEnabled(not busy and not (self.summary and self.summary.plan))

    def accept(self,report):
        self.detail.accept(report.get('joined_detail'))
        if self.summary:self.summary.accept(report.get('joined_summary'))

    def fail(self,message):
        for bar in (self.detail,self.summary):
            if bar and bar.session.pending:bar.fail(message)

    def load(self,q):
        from joined_analytics import plans
        detail,summary,level=plans(q)
        # Legacy views keep the original explicit Query action. V2 views with conditions
        # issue a single read after all controls have been restored together.
        rerun=bool(detail or summary or self.spec())
        self.level.setCurrentIndex(self.level.findData(level) if summary else 0)
        for bar,tree in ((self.detail,detail.tree if detail else Group()),
                         (self.summary,summary.tree if summary else Group())):
            if bar is not None and (bar.plan or tree):
                with QSignalBlocker(bar):bar.apply(tree)
        for bar in self.bars.values():
            if bar is not self.summary:
                with QSignalBlocker(bar):
                    bar.clear()
                    bar.accept(None)
        self.page.dirty()
        self.controls(False)
        if rerun:self.page.query()


def bind_trend(page,layout):
    from workflow_analysis import STAGES
    cols=('day','store','store_name','warehouse','sku','name','upstream_supplier','product_category','group',*STAGES)
    fields=tuple(replace(f,column=cols.index(f.key)) if f.key in cols else f for f in TREND)
    bar=FilterBar('analytics.trend',fields,page,table=page.details,scope_note='当前查询内再筛趋势 · 同步到本视角导出',
                  compact=True,as_of=lambda:(page.report or {}).get('query',{}).get('to'))
    bar.changed.connect(page.clear_period)
    layout.addWidget(bar)
    return bar


def selected(page,rows):
    return page.joined.match(rows,lambda r:line(r,page.joined.plan.used))
