"""Warehouse-level authorization inside the existing one-click workbench."""
from decimal import Decimal
from html import escape

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QCheckBox, QListWidget,
                               QTextBrowser, QAbstractItemView)

from business_ui import grid, run
from interaction_ui import show_rows
from ui_controls import label, button


def _fit(dialog, width, height):
    rect = dialog.screen().availableGeometry()
    dialog.resize(min(width, rect.width()-36), min(height, rect.height()-72))


def _name(head):
    return head.get('name') or head['store']


def _action(entry, shared):
    allocation = '按本批已刷新库存分配' if shared else '刷新本仓库存后分配'
    if entry['mode']=='recover':
        return '按已保存原单核对'
    if entry.get('resume_review'):
        return '沿用原分配和预览，待人工核对'
    if entry.get('review_reason'):
        return ('沿用分配' if entry['gid'] else allocation)+'，仅预览，等您核对'
    return '按有效生成单导入' if entry['gid'] else allocation+'并导入'


def _scope(page, prepared, shared):
    ready, skipped = prepared['ready'], prepared['skipped']
    if ready and not skipped and all(e.get('resume_review') for e in ready):
        return True  # No new allocation or external action, go directly to review.
    preview = sum(bool(e.get('review_reason')) for e in ready)
    recover = sum(e['mode']=='recover' for e in ready)
    note = (f'自动下单 {len(ready)-preview-recover} 张 · 预览后等您核对 {preview} 张 · '
            f'只查原单 {recover} 张 · 暂不办理 {len(skipped)} 张')
    explanation = ('已核资料按实配量预览并导入。首次下单或资料变更，先保存分配，另行确认后才下单。'
                   '实际付款仍须人工确认。')
    if shared:
        explanation += ' 沿用库存预览 '+shared['payload']['new_batch']['created']+'。'
    rows = [(_name(e['head']),e['head']['warehouse'],e['head']['number'],e['shop']['name'],
             _action(e,shared)) for e in ready]
    rows.extend((_name(e['head']),e['head']['warehouse'],e['head']['number'],
                 e.get('shop') or '—',e['message']) for e in skipped)
    dialog = QDialog(page)
    dialog.setObjectName('interactionReview')
    dialog.setWindowTitle('确认一键分配下单' if ready else '所选仓单待核')
    _fit(dialog,1170,570)
    root = QVBoxLayout(dialog)
    root.addWidget(label(note))
    root.addWidget(label(explanation,'muted'))
    table,model = grid(dialog,('门店','仓','补货单号','聚水潭店铺','本次处理'),rows,
                       preferred_widths=(205,85,260,175,345))
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    root.addWidget(table,1)
    actions = QHBoxLayout()
    editable = {i+len(ready):e['head'] for i,e in enumerate(skipped) if e.get('edit_setup')}
    if editable:
        def edit():
            index = table.currentIndex().row()
            key = model.indices[index] if index>=0 else None
            if key in editable:
                dialog.edit_head = editable[key]
                dialog.done(2)
        control = button('补齐所选仓单资料',edit)
        actions.addWidget(control)
        def changed(current, _):
            control.setEnabled(current.isValid() and model.indices[current.row()] in editable)
        table.selectionModel().currentRowChanged.connect(changed)
        table.selectRow(next(iter(editable)))
    actions.addStretch()
    close = button('取消' if ready else '关闭',dialog.reject)
    close.setDefault(True)
    actions.addWidget(close)
    if ready:
        actions.addWidget(button('确认本次作业',dialog.accept,True))
    root.addLayout(actions)
    try:
        code = dialog.exec()
        if code==2:
            from jst_auto_order_ui import profiles
            profiles(page,page.host,[dialog.edit_head])
            return None  # Reload local setup; never infer approval from saving a form.
        return code==QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def prepare_scope(page, heads):
    from allocation_visit import shared_preview, PreviewScope
    from allocation_drafts import restore
    import jst_one_click as operation

    while not page.host.closing:
        prepared = run(page,operation.preflight,(page.path,heads),'核对所选仓单与配送资料')
        if page.host.closing:
            break
        center = getattr(page.host,'production_tasks',None)
        new = any(e['mode']=='allocate' for e in prepared['ready'])
        view = shared_preview(center,heads) if center and new else None
        shared = operation.use_preview(prepared,view) if view is not None else None
        if new and view is None:
            draft = run(page,restore,(page.path,heads,PreviewScope()),'核对本批未确认分配')
            if draft:
                shared = operation.use_plan(prepared,draft[0],draft[1])
        if page.host.closing or (page.desk is not None and not page.isVisible()):
            break
        choice = _scope(page,prepared,shared)
        if choice:
            return prepared,shared,view
        if choice is False:
            break


def _money(text):
    return '平台未返回金额' if text is None else f'¥{Decimal(text):,.2f}'


class PreviewReview(QDialog):
    """A selected list row never authorizes import. Each check belongs to an online ID."""
    def __init__(self,parent,rows,bound=0,other=0,*,regular=0):
        super().__init__(parent)
        self.setWindowTitle('核对聚水潭平台预览')
        _fit(self,1040,610)
        self.rows = tuple(rows)
        self.regular = regular
        self.checked = set()
        root = QVBoxLayout(self)
        root.addWidget(label(f'已分配，待核对下单 {len(rows)} 张 · 本批已回绑 {bound} 张 · 其他待处理 {other} 张'))
        if regular:
            root.addWidget(label(f'另有 {regular} 张已选常规仓单将一并提交。点「稍后核对」则本次全部暂缓。'))
        root.addWidget(label('下方仅提交逐张核对并勾选的仓单。其余保留原分配和线上单号，可从「一键分配下单」继续。','muted'))
        middle = QHBoxLayout()
        self.list = QListWidget()
        self.list.setObjectName('jstReviewList')
        self.list.setWordWrap(True)
        self.list.setSpacing(2)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for i,r in enumerate(rows):
            self.list.addItem('')
            self.paint_row(i)
        middle.addWidget(self.list,2)
        self.details = QTextBrowser()
        self.details.setOpenLinks(False)
        self.details.setObjectName('jstReviewDetails')
        middle.addWidget(self.details,3)
        root.addLayout(middle,1)
        self.verify = QCheckBox('本张仓单的店铺、配送资料、数量和金额已核对')
        self.verify.setObjectName('jstReviewCheck')
        self.verify.toggled.connect(self.mark)
        self.list.currentRowChanged.connect(self.display)
        root.addWidget(self.verify)
        actions = QHBoxLayout()
        actions.addWidget(button('查看本单商品',self.products))
        actions.addStretch()
        defer = button('稍后核对',self.reject)
        defer.setDefault(True)
        actions.addWidget(defer)
        self.submit = button('确认下单',self.authorize,True)
        self.submit.setEnabled(False)
        actions.addWidget(self.submit)
        root.addLayout(actions)
        self.list.setCurrentRow(0)
        self.update_submit()

    def paint_row(self,i):
        r = self.rows[i]
        head, review = r['head'], r['review']
        state = '已勾选' if r['online'] in self.checked else '待核对'
        item = self.list.item(i)
        item.setText(f"{_name(head)} · {head['warehouse']}\n{state}  ·  {review['reason']}  ·  {review['stats']['quantity']} 件")
        item.setToolTip(head['number'])

    def display(self,i):
        if i<0:
            self.verify.setEnabled(False)
            self.details.clear()
            return
        self.verify.setEnabled(True)
        row = self.rows[i]
        head,review = row['head'],row['review']
        b, c, s = review['binding'], review['contact'], review['stats']
        address = ' '.join(c[k] for k in ('province','city','district','address'))
        with QSignalBlocker(self.verify):
            self.verify.setChecked(row['online'] in self.checked)
        amount = _money(review['amount'])
        if review['amount'] is not None and Decimal(review['amount'])!=Decimal(s['amount']):
            amount += '（与分配货值不同，请核对）'
        fields = [('聚水潭店铺',b['shop']+'  ·  ID '+str(b['shop_id'])),('所属企业',b['company']),
                  ('买家账号',c['buyer']), ('收货人',c['recipient']+'  ·  '+c['phone']),('配送地址',address),
                  ('实际分配',f"{s['sku_count']} 款  ·  {s['quantity']} 件  ·  {_money(s['amount'])}"),
                  ('平台预览',amount),('补货单号',head['number']),('线上单号',row['online'])]
        title = escape(_name(head)+' · '+head['warehouse'])
        body = ''.join(f'<tr><td nowrap>{k}</td><td><b>{escape(v)}</b></td></tr>' for k,v in fields)
        self.details.setHtml(f'<h3>{title}</h3><table cellspacing="6">{body}</table>')
        self.details.verticalScrollBar().setValue(0)

    def products(self):
        from jst_one_click import review_lines
        if (index:=self.list.currentRow())<0:
            return
        row = self.rows[index]
        try:
            rows = run(self,review_lines,(self.parentWidget().path,row),'核对原预览商品')
        except Exception as exc:
            from lifecycle_ui import warn
            warn(self,exc)
            return
        show_rows(self,'原分配商品明细',('商品编码','数量','基本售价','分配货值'),rows,row['head']['number'])

    def mark(self,checked):
        i = self.list.currentRow()
        if i<0:
            return
        key = self.rows[i]['online']
        if checked:
            self.checked.add(key)
        else:
            self.checked.discard(key)
        self.paint_row(i)
        self.update_submit()

    def update_submit(self):
        self.submit.setText(f'确认下单（{len(self.checked)+self.regular} 张）')
        self.submit.setEnabled(bool(self.checked or self.regular))

    def authorize(self):
        if (self.checked or self.regular) and self.submit.isEnabled():
            self.submit.setEnabled(False)
            self.accept()


def confirm_from_orders(page, rows):
    from jst_one_click import saved_reviews, reviewed_scope
    normal = {r['online']:r['sequence'] for r in rows if not r.get('one_click_review')}
    marked = [r for r in rows if r.get('one_click_review')]
    pending = run(page,saved_reviews,(page.path,marked),'读取待核对的原预览')
    dialog = PreviewReview(page,pending,regular=len(normal))
    try:
        if dialog.exec()==QDialog.DialogCode.Accepted and not page.host.closing:
            return {**normal,**reviewed_scope(r for r in pending if r['online'] in dialog.checked)}
    finally:
        dialog.deleteLater()


def review_pending(page, results, skipped, owner):
    from jst_one_click import submit_reviews
    pending = [r for r in results if r.get('review')]
    if not pending or page.host.closing or (page.desk is not None and not page.isVisible()):
        return results
    bound = sum(bool(r.get('internal')) for r in results)
    dialog = PreviewReview(page,pending,bound,len(results)+len(skipped)-len(pending)-bound)
    try:
        if dialog.exec()!=QDialog.DialogCode.Accepted or page.host.closing:
            return results
        approved = [r for r in pending if r['online'] in dialog.checked]
    finally:
        dialog.deleteLater()
    def summary(records):
        done = sum(bool(r.get('internal')) for r in records)
        return ('COMPLETE' if done==len(records) else 'PARTIAL' if done else 'REVIEW',
                f'本次确认 {len(records)} 张 · 已回绑 {done} 张 · 请按原单核对其余结果')
    updated = run(page,submit_reviews,(page.path,approved,owner),'提交已核对的聚水潭原预览',outcome=summary)
    by_online = {r['online']:r for r in updated}
    return [by_online.get(r.get('online'),r) for r in results]


def show_outcome(page, records):
    dialog = QDialog(page)
    dialog.setWindowTitle('一键作业结果')
    _fit(dialog,1280,565)
    root = QVBoxLayout(dialog)
    bound = sum(bool(r.get('internal')) for r in records)
    pending = sum(bool(r.get('review')) for r in records)
    root.addWidget(label(f'共 {len(records)} 张 · 已回绑 {bound} 张 · 待人工核对下单 {pending} 张 · '
                         f'其他待处理 {len(records)-bound-pending} 张'))
    if pending:
        root.addWidget(label('待人工核对的仓单尚未下单。勾选原仓单，点「一键分配下单」继续，不会重新分配。','muted'))
    rows = [(_name(r['head']),r['head']['warehouse'],r['head']['number'],
             r.get('internal') or '—',r['status'],r['message'],r.get('online') or '—') for r in records]
    table,model = grid(dialog,('门店','仓','补货单号','聚水潭内部单号','状态','处理提示','线上单号'),rows,
                       preferred_widths=(210,80,260,138,202,320,240))
    header = table.horizontalHeader()
    for index,section in enumerate((0,1,4,5,2,3,6)):
        header.moveSection(header.visualIndex(section),index)
    root.addWidget(table,1)
    detail = QTextBrowser()
    detail.setMaximumHeight(max(95,detail.fontMetrics().height()*5))
    root.addWidget(detail)
    def select(current,_):
        if current.isValid():
            name,wh,number,internal,status,message,online=rows[model.indices[current.row()]]
            detail.setPlainText(f'{name} · {wh} · {status}\n{message}\n'
                                f'{number}    线上单号 {online}    聚水潭内部单号 {internal}')
    table.selectionModel().currentRowChanged.connect(select)
    if rows:
        table.selectRow(next((i for i,r in enumerate(records) if not r.get('internal')),0))
    root.addWidget(button('关闭',dialog.reject))
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()


def verify_scope(page,heads):
    from PySide6.QtWidgets import QComboBox
    from catalog_session_ui import manager
    from platform_order_scope import choose
    import jst_company_check
    import jst_results
    heads=choose(page,page.path,heads)
    if not heads:return
    dialog=QDialog(page)
    dialog.setWindowTitle('按仓批量重新核验')
    layout=QVBoxLayout(dialog)
    layout.addWidget(label('仅核验当前筛选内勾选的仓单。保留原分配，不导入、不付款。'))
    warehouse=QComboBox()
    warehouse.addItem(f'全部所选仓（{len(heads)} 张）','')
    for wh in sorted({h['warehouse'] for h in heads}):
        warehouse.addItem(f"{wh}（{sum(h['warehouse']==wh for h in heads)} 张）",wh)
    layout.addWidget(warehouse)
    layout.addWidget(button('开始核验（不下单）',dialog.accept,primary=True))
    layout.addWidget(button('取消',dialog.reject))
    if not dialog.exec():return
    wh=warehouse.currentData()
    selected=[h for h in heads if not wh or h['warehouse']==wh]
    records=run(page,jst_company_check.verify,(page.path,selected,manager(page.host).session),'按仓核验原分配和原单')
    if page.host.closing:return
    passed=[r for r in records if r['status']=='已通过']
    original=sum(r['status']=='仅核原单' for r in records)
    summary=f'已通过 {len(passed)} 张 · 仅核原单 {original} 张 · 待处理 {len(records)-len(passed)-original} 张 · 未下单'
    page.status.setText(summary)
    result=QDialog(page)
    result.setWindowTitle('按仓核验结果')
    _fit(result,1210,555)
    root=QVBoxLayout(result)
    root.addWidget(label(summary))
    root.addWidget(label('核验不改变原分配。只勾选通过项后，可点「一键分配下单」继续。已发起的只查原单。','muted'))
    rows=[(_name(r['head']),r['head']['warehouse'],r['head']['number'],r['status'],
           r.get('company','—'),r.get('shop','—'),r['message']) for r in records]
    table,_=grid(result,('门店','仓','补货单号','结果','企业','平台店铺','原因与下一步'),rows,
                 preferred_widths=(145,70,225,95,150,140,360))
    root.addWidget(table,1)
    actions=QHBoxLayout()
    root.addLayout(actions)
    actions.addStretch()
    actions.addWidget(button('保留原勾选并关闭',result.reject))
    if passed:
        actions.addWidget(button('仅勾选本次通过项',result.accept,primary=True))
    if result.exec() and passed:
        page.chosen.clear()
        page.chosen.update(jst_results.key(r['head']) for r in passed)
        page.render()
