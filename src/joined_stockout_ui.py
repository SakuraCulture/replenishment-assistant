"""One expression per report. The acquisition/snapshot tab is never an execution scope."""
from dataclasses import replace
from joined_filter import Outcome,pack
from joined_filter_ui import FilterBar
from joined_stockout import STORES,WAREHOUSES


class Report:
    def __init__(self,page,layout,warehouse=False):
        self.page=page
        self.wh=warehouse
        self.sequence=0
        self.waiting=False
        self.last=None
        self.failed=False
        if warehouse:
            from warehouse_stockout_exports import DETAIL
            specs=WAREHOUSES
            table=page.tables[2]
            keys=[k for k,_ in DETAIL]
            pins=('warehouse','supplier','stock','excluded')
        else:
            specs=STORES
            table=page.details
            keys=['day','store','shop','sku','name','month','stock','inbound',None,'source','warehouse',
                  'mandatory','category','supplier','tags','replen_status','product_status']
            pins=('store','warehouse','category','stock','inbound_status')
        note='仓商品日' if warehouse else '店品日'
        fields=[replace(f,column=keys.index(f.key)) if f.key in keys else f for f in specs]
        self.bar=FilterBar('reports.stockout.'+('warehouse' if warehouse else 'store'),fields,page,
                           table=table,pins=pins,compact=True,deferred=True,
                           scope_note=note+' · 剔除前筛选 · 不改变采集范围',as_of=lambda:page.end.date().toString('yyyy-MM-dd'))
        page.joined=self.bar
        self.bar.changed.connect(self.query)
        layout.insertWidget(layout.indexOf(page.total),self.bar)
        page.tabs.currentChanged.connect(lambda i:self.bar.setVisible(i!=3))
        self.bar.setVisible(page.tabs.currentIndex()!=3)

    def query(self):
        if self.wh:self.page.query()
        else:
            self.page.reset_pages()
            self.page.refresh()

    def options(self):
        if not self.bar.plan:return {}
        return dict(joined_filter=pack(self.bar.plan.tree),joined_date=self.bar.plan.as_of.isoformat())

    def clear(self):
        if self.bar.plan or self.bar.session.failed is not None:self.bar.clear()
        else:self.query()

    def can_export(self):
        if self.waiting or self.failed or (self.last and self.last!=self.page.options()):
            self.bar.note('请先查询成功后按相同条件导出')
            return False
        return True

    def wrap(self,options,callback,*,summary=True):
        self.sequence+=1
        serial=self.sequence
        bar=self.bar
        self.waiting=True
        page=self.page
        if summary and (bar.plan or bar.session.failed is not None) and not bar.session.pending:
            bar.session.issue(bar.plan.tree)
            bar.update_strip()
        targets=page.tables[:3] if self.wh else [page.details,page.cuts,page.trend]
        for t in targets:t.setEnabled(False)
        def finish(value):
            if serial!=self.sequence:return
            self.waiting=False
            self.failed=False
            if summary:
                self.last=options
                stats=value.get('joined_counts')
                # Counts only. Product keys and actual rows stay in the paged report.
                bar.accept(Outcome(range(stats['hits']),range(stats['pending']),stats['total']) if stats else None)
            for t in targets:t.setEnabled(True)
            callback(value)
        def fail(message):
            if serial!=self.sequence:return
            self.waiting=False
            self.failed=True
            if bar.plan or bar.session.pending:bar.fail(message)
            else:bar.note('本次查询未完成，显示上次结果')
        finish.joined_failure=fail
        return finish


def search_mode():
    from PySide6.QtWidgets import QComboBox
    control=QComboBox()
    control.setAccessibleName('搜索词的关系')
    for title,key in [('完整短语','phrase'),('包含所有词','words'),('包含任一词','some')]:
        control.addItem(title,key)
    control.setToolTip('默认按原来的完整短语搜索；多词请用空格分隔，仅影响当前候选范围')
    return control
