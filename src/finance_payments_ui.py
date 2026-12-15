"""Invoice intake and human confirmation in the existing fulfillment desk."""
import getpass
from collections import Counter
from decimal import Decimal

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QSplitter,
    QTableWidget, QTableWidgetItem, QVBoxLayout)

import finance_payments as finance
from ui_controls import button


def _bar(*widgets):
    box = QHBoxLayout()
    for w in widgets:
        if w is None:
            box.addStretch(1)
        else:
            box.addWidget(w)
    return box


def _text(style=''):
    widget = QLabel()
    widget.setObjectName(style)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return widget


def _table(headers, widths):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setMinimumHeight(84)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setWordWrap(False)
    table.verticalHeader().setDefaultSectionSize(max(28, table.fontMetrics().height()+9))
    for col, width in enumerate(widths):
        table.setColumnWidth(col, width)
    return table


def _fill(table, i, values, start=0):
    for column, value in enumerate(values, start):
        text = str(value) if value is not None else '—'
        cell = QTableWidgetItem(text)
        cell.setToolTip(text)
        table.setItem(i, column, cell)


def explain(item):
    if item.get('issue'):
        return item['issue']
    if item.get('duplicate'):
        return '与已确认内容相同，沿用原凭据'
    doc = item['finance']
    counts = Counter(r for detail in doc['differences'] for r in detail['reasons'])
    reasons = [f'{name} {n} 款' for name, n in counts.items()]
    if doc['fee_unlisted']:
        reasons.append('运费未列')
    if item.get('correcting'):
        reasons.insert(0,'更正原款')
        reasons.append(item.get('hold') or '更新尚未上传的采购预览')
    elif item.get('hold'):
        reasons.append(item['hold'])
    return ' · '.join(reasons) or '商品与数量金额一致'


def _values(item):
    h, doc = item.get('head') or {}, item.get('finance') or {}
    return (h.get('name') or h.get('store') or item.get('label'), h.get('warehouse'),
            explain(item), doc.get('quantity'), doc.get('goods'),
            '待核实' if doc.get('fee_unlisted') else doc.get('freight'), doc.get('payable'),
            h.get('number'), item.get('internal'), item.get('online'), doc.get('compare_to'))


def _diff(item):
    doc = item.get('finance') or {}
    return bool(doc.get('differences') or item.get('correcting') or doc.get('fee_unlisted'))


class Review(QDialog):
    """The actual save set never includes hidden rows, even after select-all."""
    def __init__(self, parent, packet):
        super().__init__(parent)
        self.setWindowTitle('核对并确认付款 · 财务付款单')
        self.packet = packet
        self.items = packet['items']
        self.eligible = {i for i, item in enumerate(self.items) if finance.eligible(item)}
        self.chosen = self.eligible.copy()
        self.visible = set(range(len(self.items)))
        self.entries = []
        self.approval = None
        self.operator = getpass.getuser()
        box = QVBoxLayout(self)
        box.setSpacing(5)
        self.title = _text('consoleHeading')
        source = (f"原勾选 {packet['requested']} 张" if packet['requested'] else '按文件中的订单号匹配，可跨批次')
        self.title.setText(f"{source} · {len(packet['files'])} 份原件 / {packet['rows']} 行"
                           f" · 可确认 {len(self.eligible)} 张 · 需处理 {sum(bool(r.get('issue')) for r in self.items)} 项"
                           f" · 已确认未变 {sum(bool(r.get('duplicate')) for r in self.items)} 张")
        box.addWidget(self.title)
        self.mode = QComboBox()
        self.mode.addItems(('全部记录','可确认','仅有差异或更正','需处理','已确认未变'))
        self.search = QLineEdit()
        self.search.setPlaceholderText('门店、仓单、线上单号、内部单号或原因')
        self.select = button('勾选可见可办单', lambda:self.toggle(True))
        self.clear = button('清空可见勾选', lambda:self.toggle(False))
        searchbar = _bar(self.mode,self.search,self.select,self.clear)
        searchbar.setStretch(1,1)
        box.addLayout(searchbar)
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        self.grid = _table(('采用','门店','仓','差异及下一步','件数','商品金额','运费','应付','补货单号',
                            '聚水潭内部单号','线上单号','核对依据'),
                           (49,161,66,297,67,100,85,98,256,141,224,165))
        self.grid.setRowCount(len(self.items))
        self.texts=[]
        for i,item in enumerate(self.items):
            cell = QTableWidgetItem()
            cell.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            if i in self.eligible:
                cell.setFlags(cell.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                cell.setCheckState(Qt.CheckState.Checked)
            else:
                cell.setText('—')
            self.grid.setItem(i,0,cell)
            values = _values(item)
            self.texts.append(' '.join(str(v or '') for v in values).casefold())
            _fill(self.grid,i,values,1)
        split.addWidget(self.grid)
        self.detail = _table(('商品编码','商品','差异原因','原数量','付款数量','原单价','付款单价','原金额','付款金额','金额差'),
                             (130,155,175,70,79,75,83,80,83,80))
        split.addWidget(self.detail)
        split.setStretchFactor(0,3)
        split.setStretchFactor(1,2)
        box.addWidget(split,1)
        self.note = _text()
        box.addWidget(self.note)
        self.scope = _text()
        self.totals = _text('consoleHeading')
        box.addWidget(self.scope)
        box.addWidget(self.totals)
        self.extra = QCheckBox('已核实新增商品编码、数量及门店归属')
        self.no_fee = QCheckBox('已核实未列运费的单据无需另付运费')
        box.addWidget(self.extra)
        box.addWidget(self.no_fee)
        self.complete = QCheckBox()
        box.addWidget(self.complete)
        self.cancel = button('稍后核对',self.reject)
        self.save = button('确认保存实际付款',self.confirm,True)
        box.addLayout(_bar(QLabel('经办人  '+self.operator),None,self.cancel,self.save))
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        self.grid.itemChanged.connect(self.check)
        self.grid.currentCellChanged.connect(self.inspect)
        self.mode.currentIndexChanged.connect(self.filter)
        self.search.textChanged.connect(self.filter)
        for btn in (self.extra,self.no_fee,self.complete):
            btn.toggled.connect(self.enable)
        self.grid.setCurrentCell(0,1)
        self.refresh()
        screen = self.screen().availableGeometry()
        self.resize(min(1220,screen.width()-32),min(824,screen.height()-56))

    def filter(self):
        mode = self.mode.currentIndex()
        query = self.search.text().strip().casefold()
        self.visible.clear()
        for i,r in enumerate(self.items):
            match = (True, i in self.eligible, _diff(r),bool(r.get('issue')),bool(r.get('duplicate')))[mode]
            visible = match and query in self.texts[i]
            self.grid.setRowHidden(i,not visible)
            if visible:
                self.visible.add(i)
        if self.grid.currentRow() not in self.visible:
            self.grid.setCurrentCell(min(self.visible,default=-1),1)
            self.inspect(self.grid.currentRow())
        self.refresh()

    def toggle(self, on):
        with QSignalBlocker(self.grid):
            for i in self.visible & self.eligible:
                self.grid.item(i,0).setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
                (self.chosen.add if on else self.chosen.discard)(i)
        self.refresh()

    def check(self, cell):
        if cell.column() or cell.row() not in self.eligible:
            return
        (self.chosen.add if cell.checkState()==Qt.CheckState.Checked else self.chosen.discard)(cell.row())
        self.refresh()

    def inspect(self, index, *_):
        table = self.detail
        table.setRowCount(0)
        if index not in self.visible:
            self.note.clear()
            return
        item = self.items[index]
        head = item.get('head') or {}
        details = sorted(item.get('details',[]),key=lambda d:not d['reasons'])
        table.setRowCount(len(details))
        for n,d in enumerate(details):
            _fill(table,n,(d['sku'], d['name'], '、'.join(d['reasons']) or '一致', d['original'], d['qty'],
                           d['price'],d['unit_price'],d['amount'],d['paid'],d['delta']))
        if not details:
            rows = item.get('lines',[])
            options = item.get('candidates',[])
            table.setRowCount(len(rows)+len(options))
            for n,number in enumerate(options):
                _fill(table,n,('候选仓单',number,'请补齐可靠标识'))
            for n,r in enumerate(rows,len(options)):
                _fill(table,n,(r.get('sku'),r.get('name'),r.get('error') or '原表第 '+str(r['line'])+' 行',
                               None,r.get('quantity'),None,None,None,r.get('amount')))
        reasons = [head.get('number') or item.get('label',''), (item.get('finance') or {}).get('compare_to'),
                   explain(item)]
        if item.get('impacts'):
            reasons.extend(' · '.join(str(v) for v in x) for x in item['impacts'])
        if item.get('lines'):
            reasons.append(item['lines'][0]['file']['name'])
        text='  /  '.join(x for x in reasons if x)
        self.note.setText(text if len(text)<150 else text[:146]+'…')
        self.note.setToolTip(text)
        table.scrollToTop()

    def refresh(self):
        self.entries = [self.items[i] for i in sorted(self.chosen & self.visible)]
        count = len(self.entries)
        hidden = len(self.chosen-self.visible)
        self.scope.setText(f'当前可见 {len(self.visible)} 项 · 共勾选 {len(self.chosen)} 张'
                           f' · 筛选外勾选 {hidden} 张不办理 · 仅保存可见勾选 {count} 张'
                           f' · 其中有差异或更正 {sum(_diff(r) for r in self.entries)} 张')
        extra = any(r.get('needs_extra') for r in self.entries)
        no_fee = any(r['finance']['fee_unlisted'] for r in self.entries)
        self.extra.setVisible(extra)
        self.no_fee.setVisible(no_fee)
        for btn in (self.complete,self.extra,self.no_fee):
            btn.setChecked(False)
        self.complete.setEnabled(bool(count))
        self.complete.setText(f'已核实这 {count} 张的实付、差异和完整范围。缺行及明确填 0 的商品本次未付款。')
        self.save.setText(f'确认保存实际付款 {count} 张')
        self.enable()

    def enable(self):
        amounts = [sum(Decimal(r['finance'][k]) for r in self.entries) for k in ('goods','freight','payable')]
        known = self.no_fee.isHidden() or self.no_fee.isChecked()
        fee = f'¥{amounts[1]:,.2f}' if known else f'已列 ¥{amounts[1]:,.2f}，其余待核'
        payable = f'¥{amounts[2]:,.2f}' if known else '待核实运费'
        self.totals.setText(f'本次商品 ¥{amounts[0]:,.2f}   ·   运费 {fee}   ·   实际应付 {payable}')
        self.save.setEnabled(bool(self.entries) and self.complete.isChecked() and
                             known and (self.extra.isHidden() or self.extra.isChecked()))

    def confirm(self):
        if not self.save.isEnabled():
            return
        self.approval = finance.scope(self.entries,complete=self.complete.isChecked(),
            additions=self.extra.isChecked(),no_fee=self.no_fee.isChecked(),operator=self.operator)
        self.save.setEnabled(False)
        self.accept()


def _refs(items):
    return [(r['oid'],r['warehouse']) for r in items if r.get('oid')]


def _save(page, entries, approval):
    host = page.host
    center = host.production_tasks
    heads = [r['head'] for r in entries]
    keys = tuple(sorted(r['operation'] for r in entries))
    refs = _refs(heads)
    def message(result):
        failed = result['blocked']
        count = len(result['saved']) + len(result['recovered'])
        why = (f" · {len(failed)} 张需复核 · "+failed[0]['message']) if failed else ''
        return ('REVIEW' if failed else 'COMPLETE'), f'实际付款已保存 {count} 张'+why

    def finish(result):
        if host.closing:
            return
        rows = result['saved']+result['recovered']
        if rows:
            page.imported(rows)
        else:
            page.query(keep_page=True)
        center.notice('财务付款单',message(result)[1])

    center.submit(finance.commit,(host.work_repository.path,entries,approval),'保存实际付款',
                  key=('finance-confirm',keys),scope=f'{len(entries)} 张 · 按本次确认范围保存',
                  resources=tuple(('finance',key) for key in refs),success=finish,outcome=message,
                  route=lambda:host.fulfillment.open_handoff('payment',heads),order_refs=refs)


def intake(page, *, retained=False, requested=None):
    from jst_fulfillment_ui import review_context
    host = page.host
    center = host.production_tasks
    heads = page.action_heads() if requested is None else list(requested)
    if (requested is not None or retained or page.checked) and not heads:
        center.notice('核对财务付款单','请勾选本次需核对的可见仓单。筛选外仓单不会一并办理。')
        return
    if not retained:
        files,_ = QFileDialog.getOpenFileNames(page,'批量导入财务付款单','','财务付款单 (*.xlsx *.xlsm *.xls)')
        if not files:
            return
    from work_feedback_ui import checking
    checking(host,'实付核对 · 正在匹配财务付款单'+(f' · 本次 {len(heads)} 张仓单' if heads else ' · 按文件范围'))
    before = review_context(host)
    path = host.work_repository.path
    args = (path,heads) if retained else (path,files,heads or None)
    refs = _refs(heads)
    key = ('finance-intake',tuple(sorted(refs)),() if retained else tuple(sorted(files)))
    def show(packet):
        if host.closing or center.closing:
            return
        page.query(keep_page=True)
        view_key = ('finance-review',tuple(f['sha'] for f in packet['files']),
                    tuple((r.get('review_id'),r.get('issue')) for r in packet['items']))
        def dialog():
            d = Review(host,packet)
            d.accepted.connect(lambda:_save(page,d.entries,d.approval))
            return d
        focus = QApplication.focusWidget()
        if (before != review_context(host) or QApplication.activeModalWidget() or
                (focus and (focus.window()!=host or any(focus.inherits(cls) for cls in
                    ('QLineEdit','QAbstractSpinBox','QTextEdit'))))):
            center.notice('财务单核对已完成','请回到付款／采购核对本批，尚未保存付款。')
            return
        center.show_view(view_key,dialog)
    def outcome(packet):
        n = sum(finance.eligible(r) for r in packet['items'])
        issues = sum(bool(r.get('issue')) for r in packet['items'])
        return ('REVIEW' if issues else 'COMPLETE'), f'财务凭据可确认 {n} 张 · 需处理 {issues} 项 · 未提交付款'
    center.submit(finance.reopen if retained else finance.prepare,args,'匹配财务付款单',
                  key=key,scope=f'勾选 {len(heads)} 张' if heads else '按文件逐单匹配，等待人工确认',
                  resources=('daily-finance-review',),success=show,outcome=outcome,order_refs=refs,
                  route=lambda:host.fulfillment.open_handoff('payment',heads) if heads else host.fulfillment.get_page('payment'))
