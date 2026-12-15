"""Store-first shared preview/history view; no writes and lazy SKU rendering."""
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QStackedWidget,QComboBox,QLineEdit,QLabel,QSizePolicy
from ui_controls import label,button
from business_ui import grid
import jst_review as review


class SummaryLabel(QLabel):
    """Keep all summary lines visible; let the result table use remaining height."""
    def __init__(self,text=''):
        super().__init__(text);self.setWordWrap(True)
        self.setStyleSheet('font-size:11pt;font-weight:600;')
        self.setSizePolicy(QSizePolicy.Preferred,QSizePolicy.Minimum)
    def fit_height(self):
        self.ensurePolished()
        self.setMinimumHeight(max(self.fontMetrics().lineSpacing(),self.heightForWidth(max(1,self.width()))))
    def setText(self,text):
        super().setText(text);self.fit_height()
    def resizeEvent(self,event):
        super().resizeEvent(event);self.fit_height()


class AllocationReview(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent);self.groups=[];self.current=None;self.entries=[]
        v=QVBoxLayout(self);v.setContentsMargins(0,0,0,0)
        self.supply=SummaryLabel();self.supply.hide();v.addWidget(self.supply)
        self.total=SummaryLabel('尚未读取分配结果');v.addWidget(self.total)
        self.definition=label('', 'muted');self.definition.setWordWrap(True)
        self.definition.setToolTip('按仓与商品取首单分配前可供余额，跨仓不混用。数量为库存单位合计。金额仅含可计价行，箱规增配单列。')
        v.addWidget(self.definition)
        self.pages=QStackedWidget();v.addWidget(self.pages,1)
        overview=QWidget();ov=QVBoxLayout(overview);ov.setContentsMargins(0,0,0,0)
        ov.addWidget(label('选择门店，可查看缺口商品、仓单及具体原因。','muted'))
        self.store_table,self.store_model=grid(self,['门店','仓单数','分配依据金额（元）','已分配（元）','减少（元）','金额满足率','涉及商品款数','减量款数','金额待核款数','箱规增配（元）'])
        for i,w in enumerate((210,65,115,115,115,95,80,80,100,115)):self.store_table.setColumnWidth(i,w)
        from joined_filter_ui import business_grid
        from joined_filter import Field
        self.joined_store=business_grid('orders.allocation.stores',overview,ov,self.store_table,
                                        '查门店汇总 · 不改分配顺序和本批确认范围')
        ov.addWidget(self.store_table,1);self.pages.addWidget(overview);self.store_table.clicked.connect(self.open_store)
        detail=QWidget();dv=QVBoxLayout(detail);dv.setContentsMargins(0,0,0,0);dv.addWidget(button('← 返回门店汇总',lambda:self.pages.setCurrentIndex(0)))
        self.detail_title=SummaryLabel();dv.addWidget(self.detail_title)
        filters=QHBoxLayout();self.warehouse=QComboBox();self.kind=QComboBox();self.kind.addItems(['全部商品','有减量','完全未安排','已安排','资料待核'])
        self.search=QLineEdit();self.search.setPlaceholderText('商品编码 / 名称 / 原因 / 补货单号');self.search.setClearButtonEnabled(True)
        filters.addWidget(self.warehouse);filters.addWidget(self.kind);filters.addWidget(self.search,1);dv.addLayout(filters)
        self.detail_note=label('','muted');self.detail_note.setWordWrap(True);dv.addWidget(self.detail_note)
        self.table,self.model=grid(self,['仓','补货单号','商品编码','商品名称','确认需求量','分配量','减少量','单价','需求金额','分配金额','减少金额','原因','箱规','资料可用','分配前余额','分配后余额','箱规增配量','箱规增配金额'])
        for i,w in enumerate((75,215,135,200,75,75,75,80,100,100,100,160,65,80,95,95,95,115)):self.table.setColumnWidth(i,w)
        self.joined_detail=business_grid('orders.allocation.lines',detail,dv,self.table,'查商品 · 确认仍按整批',
                                         mapping={i:Field('line'+str(i),self.model.headers[i],'number')
                                                  for i in (4,5,6,12,13,14,15,16)})
        self.model.modelReset.connect(self.update_detail_note)
        dv.addWidget(self.table,1);self.pages.addWidget(detail)
        self.pages.currentChanged.connect(self.overview_visible)
        self.warehouse.currentIndexChanged.connect(self.filter);self.kind.currentIndexChanged.connect(self.filter);self.search.textChanged.connect(self.filter)
    def overview_visible(self, index):
        self.total.setVisible(index == 0)
        self.supply.setVisible(index == 0 and bool(self.groups))
        self.definition.setVisible(index == 0 and bool(self.definition.text()))

    def replace(self,plans,scope='本次分配预览', *, saved=False):
        self.groups=review.stores(plans);all_entries=[entry for g in self.groups for entry in g['entries']]
        self.total.setText(f'{scope} · {len(self.groups)} 家门店 / {len(plans)} 张仓单\n'+review.caption(review.metrics(all_entries)))
        qty = review.quantities(all_entries)
        q = review.qty_text
        available = q(qty['available']) + ('（部分待核）' if qty['available'] is not None and qty['stock_partial'] else '')
        pending = qty['pending']
        suffix = f" · 待核需求 {q(qty['pending_demand'])} 件（{pending} 行）" if pending else ''
        scope_note = '已核' if pending and qty['quantity'] is not None else ''
        stage = '当时实配' if saved else '预计分配'
        self.supply.setText(f"确认需求 {q(qty['demand'])} · 可供 {available} · {scope_note}{stage} {q(qty['quantity'])}"
                            f" · {scope_note}未满足 {q(qty['missing'])}{suffix}")
        reasons = qty['reasons']
        explanation = ' · '.join(f'{reason}（{count} 行）' for reason, count in reasons)
        short = ' · '.join(f'{reason}（{count} 行）' for reason, count in reasons[:2])
        self.definition.setText('供应差额 · ' + short if reasons else '')
        self.definition.setToolTip(explanation or '可供按每仓每款首次分配前的余额汇总。')
        self.overview_visible(0)
        rows=[]
        for g in self.groups:
            m=g['metrics'];rows.append([g['name']+'（'+g['store']+'）',len(g['plans']),review.amount_text(m,'demand'),review.amount_text(m,'allocated'),review.amount_text(m,'reduced'),f"{m['rate']:.1%}" if m['rate'] is not None else '—',m['sku'],m['reduced_sku'],m['unknown'],review.amount_text(m,'increased')])
        self.store_model.replace(rows);self.current=None;self.entries=[];self.model.replace([]);self.pages.setCurrentIndex(0)
    def open_store(self,index):
        if not index.isValid():return
        g=self.groups[self.store_model.indices[index.row()]];self.current=g;self.entries=g['entries']
        self.detail_title.setText(g['name']+'（'+g['store']+'）\n'+review.caption(g['metrics']))
        blockers=[QSignalBlocker(w) for w in (self.warehouse,self.kind,self.search)]
        self.warehouse.clear();self.warehouse.addItem('全部仓','');self.warehouse.addItems(list(dict.fromkeys(h['warehouse'] for h,r in self.entries)))
        self.kind.setCurrentIndex(0);self.search.clear();del blockers
        self.filter();self.pages.setCurrentIndex(1)
    def filter(self,*_):
        wh=self.warehouse.currentText() if self.warehouse.currentIndex()>0 else '';kind=self.kind.currentText();terms=self.search.text().lower().split();rows=[]
        for h,r in self.entries:
            if wh and h['warehouse']!=wh:continue
            q=review.verified_quantity(r);want=review.number(r.get('demand'));price=review.number(r.get('price'));amount=review.number(r.get('amount'))
            reduced=max(want-q,0) if want is not None and q is not None else None
            increased=max(q-want,0) if want is not None and q is not None else None
            unknown=any(x is None for x in (want,q,price,amount))
            if kind=='有减量' and not (reduced is not None and reduced>0):continue
            if kind=='完全未安排' and q!=0:continue
            if kind=='已安排' and not (q is not None and q>0):continue
            if kind=='资料待核' and not (r.get('issue') or unknown):continue
            text=' '.join(str(x) for x in (r['sku'],r.get('name'),r.get('reason'),h['number'])).lower()
            if not all(t in text for t in terms):continue
            needed=want*price if want is not None and price is not None else None
            cut=max(needed-amount,0) if needed is not None and amount is not None else None
            extra=max(amount-needed,0) if needed is not None and amount is not None else None
            fmt=lambda n:'待核' if n is None else review.money(n)
            rows.append([h['warehouse'],h['number'],r['sku'],r.get('name'),r.get('demand'),r.get('quantity') if q is not None else '待核',str(reduced) if reduced is not None else '待核',r.get('price') if price is not None else '待核',fmt(needed),fmt(amount),fmt(cut),r.get('reason'),r.get('step'),r.get('stock'),r.get('before'),r.get('after'),str(increased) if increased is not None else '待核',fmt(extra)])
        self.model.replace(rows)

    def update_detail_note(self):
        # Both the original controls and the combined filter reset this model.
        self.detail_note.setText(
            f'当前查看 {self.model.rowCount():,} / {len(self.entries):,} 行 · '
            '上方金额按本店全部仓单合计，筛选不改变分配和导出范围。')
