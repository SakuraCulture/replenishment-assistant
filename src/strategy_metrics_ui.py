"""Read-only aggregation of the effective, filtered pair scope."""
from PySide6.QtWidgets import QDialog,QVBoxLayout,QFileDialog,QCheckBox,QSplitter
from PySide6.QtCore import Qt
from business_ui import run
from daily_desk import row
from configuration_ui import fit_dialog
from strategy_tables import Table,PageBar,choice
from ui_controls import button,label
import strategy_metrics as core


class Metrics(QDialog):
    def __init__(self,owner,lines,axis):
        super().__init__(owner)
        self.m=owner
        self.day=owner.day
        self.lines=lines
        self.checked=owner.ticked.intersection(owner.lookup)
        self.setWindowTitle('有效策略 · 经营分析与店品明细')
        layout=QVBoxLayout(self)
        self.axis=choice(core.AXES)
        self.axis.setCurrentIndex(axis)
        self.filter=choice(('全部','在营','未经营','限制重铺','仅在途','在营未达下限','仅上限','自动量超限','经营待核'))
        self.selection=QCheckBox('仅看勾选')
        self.total=label('')
        self.export_btn=button('导出当前范围',lambda:self.m.perform(self.save))
        layout.addLayout(row(self.axis,self.filter,self.selection,self.total,None,self.export_btn))
        explain=label('经营覆盖按在营与未经营计算。下限达成只看在营、有正下限且库存可核的店品。增量为同版本自动安排，横线表示无依据或不适用。')
        explain.setWordWrap(True)
        layout.addWidget(explain)
        self.grid=Table(self)
        self.details=Table(self)
        self.caption=label('')
        self.back=button('看全部组',self.reset)
        from PySide6.QtWidgets import QWidget
        split=QSplitter(Qt.Orientation.Vertical)
        for table in (self.grid,self.details):
            part=QWidget()
            box=QVBoxLayout(part)
            box.setContentsMargins(0,0,0,0)
            if table is self.details:
                box.addLayout(row(self.caption,None,self.back,
                              button('勾选下方全部页',lambda:self.mark(True)),
                              button('取消下方勾选',lambda:self.mark(False))))
            box.addWidget(table,1)
            box.addWidget(PageBar(table))
            split.addWidget(part)
        layout.addWidget(split,1)
        self.count=label('')
        layout.addLayout(row(self.count,None,button('返回',self.reject),
                             button('带回当前筛选内勾选',self.accept)))
        self.axis.currentIndexChanged.connect(self.fill)
        self.filter.currentIndexChanged.connect(self.fill)
        self.selection.toggled.connect(self.fill)
        self.grid.clicked.connect(self.drill)
        self.details.rows.checkedChanged.connect(self.changed)
        self.fill()
        fit_dialog(self,1380,820)

    def changed(self,*_):
        if self.selection.isChecked():
            self.fill()
        else:self.counts()

    def counts(self):
        self.count.setText(f'范围内勾选 {len(self.checked):,} 组 · 原筛选外勾选不变 · 导出下方全部页，导出选中项请勾选「仅看勾选」')

    def fill(self,*_):
        idx=self.filter.currentIndex()
        self.visible=self.lines
        if self.selection.isChecked():
            self.visible=[x for x in self.visible if (x.store,x.sku) in self.checked]
        if idx:
            keep=(None,lambda x:x.state=='在营',lambda x:x.state=='未经营',lambda x:x.limited=='是',
                  lambda x:x.state=='仅在途',lambda x:x.floor=='未达',lambda x:x.low is None and x.high is not None,
                  lambda x:x.cap=='超限',lambda x:x.state in ('资料待核','待核'))[idx]
            self.visible=list(filter(keep,self.visible))
        axis=self.axis.currentIndex()
        self.groups,self.values=core.group(self.visible,axis)
        self.grid.show_rows(('分组','标识',*core.MEASURES),list(self.groups),self.values.get)
        self.grid.setColumnWidth(0,220)
        self.grid.rows.sort_value=self.order_value
        self.total.setText(f'{len(self.groups):,} 组 · {len(self.visible):,} 店品')
        self.reset()

    def order_value(self,k,col):
        value=self.values[k][col]
        if col in (11,14) and value!='—':return float(value[:-1])
        return value

    def reset(self):
        self.show_details(self.visible,'全部组')

    def drill(self,index):
        k=self.grid.rows.key_at(index.row())
        self.show_details(self.groups[k],self.values[k][0])

    def show_details(self,rows,name):
        self.scope=rows
        self.by={(x.store,x.sku):x for x in rows}
        self.details.show_rows(core.DETAIL,list(self.by),lambda k:self.by[k].detail(),self.checked)
        self.caption.setText(f'{name[:24]} · 明细 {len(rows):,} 行')
        self.back.setEnabled(rows is not self.visible)
        self.export_btn.setEnabled(bool(rows))
        self.counts()

    def mark(self,on):
        if on:self.checked.update(self.by)
        else:self.checked.difference_update(self.by)
        if self.selection.isChecked():self.fill()
        else:
            self.details.viewport().update()
            self.counts()

    def save(self):
        dest=QFileDialog.getSaveFileName(self,'导出当前分组及下方全部页','策略经营分析-'+self.day+'.xlsx','Excel (*.xlsx)')[0]
        if not dest:return
        n=run(self,core.export,(dest,self.day,self.axis.currentIndex(),self.scope),'导出策略经营分析')
        self.count.setText(f'已导出 {n:,} 组 · {dest}')


def unchanged(m,day,lookup,checked):
    # Refresh may replace both dictionaries while this read-only dialog is open.
    # Transfer only checked identities, never stock or calculated results.
    if m.mode!=0 or not m.browsable or m.day!=day or m.ticked!=checked:return False
    if lookup is m.lookup:return True
    if lookup.keys()!=m.lookup.keys():return False
    return all(a is m.lookup[k] or sorted(map(core.identity,a))==sorted(map(core.identity,m.lookup[k]))
               for k,a in lookup.items())


def show(m,axis):
    if not m.ready or m.mode!=0:raise ValueError('请先完成当前业务日的本地策略核对')
    if m.search_wait.isActive():m.render()
    if not m.lookup:raise ValueError('当前条件没有有效策略')
    lookup=m.lookup
    day=m.day
    checked=m.ticked.copy()
    result=run(m,core.collect,(m.repo.path,m.day,lookup,m.data,m.stores,m.capture_items()),'汇总策略经营情况')
    def check():
        if not unchanged(m,day,lookup,checked):
            raise ValueError('当前策略或筛选范围已更新，请重新打开汇总')
    check()
    dialog=Metrics(m,result,axis)
    try:
        if dialog.exec():
            check()
            m.ticked.difference_update(lookup)
            m.ticked.update(dialog.checked)
            m.show_checks()
    finally:dialog.deleteLater()
