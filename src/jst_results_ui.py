"""One persistent, store-first result page; export actions never allocate stock."""
import copy
from pathlib import Path
from PySide6.QtCore import Qt,QDate,QTimer,QSignalBlocker,QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QDateEdit,QLineEdit,QComboBox,
    QTreeWidget,QTreeWidgetItem,QProgressBar,QDialog,QMessageBox,QInputDialog)
from ui_controls import label,button
from ui_tasks import Worker
from history_tasks import HistoryReader
from allocation_result_refresh import AllocationRefresh
from jst_preparation_notice import PreparationNotice, active_orders, preparation_outcome
from business_ui import run
from interaction_ui import confirm
from jst_review_ui import SummaryLabel,AllocationReview
import jst_review as review
import jst_results as service
import jst_batches as batches
import export_locations
import work_repository as wr

ROLE=Qt.ItemDataRole.UserRole
CHECKED=Qt.CheckState.Checked


class ResultsPage(QWidget):
    parallel_workflow = True
    protect_editor_while_waiting = True
    def __init__(self,host,scope=None,parent=None,*,order_kind='normal_model',desk=None):
        super().__init__(parent);self.host=host;self.path=host.work_repository.path;self.scope=scope
        if scope and any(h.get('kind')=='material' for h in scope):
            order_kind = 'material' if all(h.get('kind')=='material' for h in scope) else 'all'
        self.order_kind = order_kind
        self.desk = desk
        self.desk_layout = None
        self.data=None;self.records=[];self.count=0;self.worker=None;self.reading=False;self.closing=False;self.reviewing=False
        self.batch_id=None;self.close_pending=None;self.last_plan=None;self.remaining=[];self.chosen=set();self.own_generations={};self.building=False;self.payment_notice=''
        self.redo_targets=set()
        self.redo_handoff={}
        self.strict_scope = False
        self.auto_allocate = False
        self.order_handoff = None
        self.platform_after_allocation = ()
        self.reader=HistoryReader(self.path,host.repository.folder/'jst_result_index.sqlite3',self)
        v=QVBoxLayout(self);v.setContentsMargins(0,0,0,0)
        v.addWidget(label('聚水潭导入单 · 看分配结果，随时导出','section'))
        row=QHBoxLayout();row.addWidget(label('业务日期'));self.day=QDateEdit();self.day.setCalendarPopup(True);self.day.setDisplayFormat('yyyy-MM-dd')
        self.day.setDate(QDate.fromString(min(h['day'] for h in scope) if scope else wr.today(),'yyyy-MM-dd'));row.addWidget(self.day)
        self.end=QDateEdit();self.end.setCalendarPopup(True);self.end.setDisplayFormat('yyyy-MM-dd');self.end.setDate(QDate.fromString(max(h['day'] for h in scope) if scope else wr.today(),'yyyy-MM-dd'));row.addWidget(label('至'));row.addWidget(self.end)
        self.refresh_btn=button('刷新列表',self.refresh_list);row.addWidget(self.refresh_btn)
        self.scope_btn=button('解除所选单限制',self.clear_scope);row.addWidget(self.scope_btn);self.scope_btn.setVisible(scope is not None)
        row.addStretch();self.prepare_btn=button('准备新分配批次',self.prepare);row.addWidget(self.prepare_btn);v.addLayout(row)
        self.scope_note=label('','muted');v.addWidget(self.scope_note)
        row=QHBoxLayout();self.batch_btn=button('选择分配批次',self.choose_batch);row.addWidget(self.batch_btn)
        self.all_batches_btn=button('返回日期范围',self.clear_batch);row.addWidget(self.all_batches_btn)
        self.continue_btn=button('继续原批未完成任务',self.continue_batch);row.addWidget(self.continue_btn)
        self.recovery_btn=button('恢复分配状态',self.recover_state);row.addWidget(self.recovery_btn)
        self.reallocate_btn=button('重新分配本批勾选单',self.reallocate);row.addWidget(self.reallocate_btn);v.addLayout(row)
        self.adjust_btn = button('调整商品分配', self.adjust_allocation)
        row.addWidget(self.adjust_btn)
        self.total=SummaryLabel('正在读取已保存结果…');v.addWidget(self.total)
        self.counts=label('','muted');v.addWidget(self.counts)
        row=QHBoxLayout();self.search=QLineEdit();self.search.setPlaceholderText('门店 / 仓 / 补货单号 / 聚水潭内部订单号 / 翱象采购单号');self.search.setClearButtonEnabled(True);row.addWidget(self.search,1)
        self.warehouse=QComboBox();self.warehouse.addItems(['全部仓','河北仓','山东仓']);row.addWidget(self.warehouse)
        row.addWidget(button('勾选筛选结果',self.select_visible));row.addWidget(button('清空勾选',self.clear_selection));v.addLayout(row)
        v.addWidget(label('展开门店可单选仓单；双击查看商品。导出和新建批次只处理当前筛选中的订单，数量在按钮上显示。','muted'))
        self.table=QTreeWidget();self.table.setColumnCount(7);self.table.setHeaderLabels(['门店 / 仓单','准备情况','需求金额','已分配金额','减少金额','减量SKU','最近导出'])
        self.table.setAlternatingRowColors(True);self.table.setUniformRowHeights(True);self.table.setSortingEnabled(False)
        for i,width in enumerate((320,200,110,110,110,85,160)):self.table.setColumnWidth(i,width)
        if desk is None:
            from joined_allocation import attach
            attach(self,v)
        self.table.itemChanged.connect(self.checked);self.table.itemDoubleClicked.connect(self.detail);v.addWidget(self.table,1)
        self.table.currentItemChanged.connect(lambda *_: self.refresh_adjustment())
        self.selection=label('已勾选0单，可导出0份','muted');v.addWidget(self.selection)
        folder=QHBoxLayout();folder.addWidget(label('导出位置'));self.folder=QLineEdit(export_locations.initial_directory(self));self.folder.setReadOnly(True);self.folder.setAccessibleName('本次导出文件夹');folder.addWidget(self.folder,1)
        self.folder_btn=button('更改本次目录',self.choose_folder);folder.addWidget(self.folder_btn);v.addLayout(folder)
        self.progress=QProgressBar();self.progress.setRange(0,1);v.addWidget(self.progress)
        self.status=label('正在读取结果…','muted');v.addWidget(self.status)
        row=QHBoxLayout();self.all_btn=button('导出本批全部（0份）',self.export_all,True);self.selected_btn=button('导出勾选（0份）',self.export_selected)
        self.open_btn=button('打开导出文件夹',self.open_folder);row.addWidget(self.all_btn);row.addWidget(self.selected_btn);row.addWidget(self.open_btn);v.addLayout(row)
        self.evidence_btn=button('导出当前筛选采用仓资料（0单）',self.export_stock_evidence);self.evidence_btn.setObjectName('exportSavedStockEvidence');self.evidence_btn.setToolTip('导出已保存分配实际使用的商品资料和库存依据；不同批次分别标识，不用当前默认资料替换。');v.addWidget(self.evidence_btn)
        row=QHBoxLayout();self.payment_all_btn=button('按当前筛选核对付款（0单）',self.payment_all)
        self.payment_selected_btn=button('按勾选核对付款（0单）',self.payment_selected)
        row.addWidget(self.payment_all_btn);row.addWidget(self.payment_selected_btn);v.addLayout(row)
        row=QHBoxLayout()
        self.company_btn=button('按仓批量重新核验',self.check_company)
        self.company_btn.setToolTip('仅核验当前筛选内的勾选仓单，不重新分配，不导入订单')
        self.one_click_btn=button('一键分配下单',self.one_click)
        self.one_click_btn.setObjectName('jstOneClick')
        self.one_click_btn.setToolTip('首次或资料变更先预览，逐单核对后下单。已有分配沿用原任务，已发起的只查原单。')
        self.auto_prepare_btn=button('准备自动下单',self.auto_prepare)
        self.auto_tasks_btn=button('自动下单任务',self.auto_tasks)
        self.auto_profiles_btn=button('买家和收货资料',self.auto_profiles)
        row.addWidget(self.company_btn);row.addWidget(self.one_click_btn);row.addWidget(self.auto_prepare_btn);row.addWidget(self.auto_tasks_btn);row.addWidget(self.auto_profiles_btn);v.addLayout(row)
        row=QHBoxLayout();self.retry_btn=button('重试未完成导出',self.retry);self.stop_btn=button('停止本次导出',self.stop)
        row.addWidget(self.retry_btn);row.addWidget(self.stop_btn);self.tools_btn=button('其他订单操作',self.tools);row.addWidget(self.tools_btn);v.addLayout(row)
        self.day.dateChanged.connect(self.day_changed);self.end.dateChanged.connect(self.day_changed);self.search.textChanged.connect(self.filter_changed);self.warehouse.currentIndexChanged.connect(self.filter_changed)
        self.updates = AllocationRefresh(self)
        self.timer = self.updates.timer
        for field in (self.day, self.end):
            field.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
            field.setSpecialValueText('不限日期')
        if desk is not None:
            from fulfillment_allocation import AllocationLayout
            self.desk_layout = AllocationLayout(self, desk)
        else:
            QTimer.singleShot(0,self,self.refresh)
        self.sheet_notice = PreparationNotice(self)
        activity = getattr(getattr(host, 'production_tasks', None), 'order_activity_changed', None)
        if activity is not None:
            activity.connect(self.order_activity)
        v.insertWidget(max(0, v.count()-2) if desk else v.indexOf(self.status), self.sheet_notice)
        self.controls()

    def date_range(self):
        return tuple('' if field.date() == field.minimumDate() else field.date().toString('yyyy-MM-dd')
                     for field in (self.day, self.end))

    def effective_keys(self):
        # Capture only the matching rows across pages. Saved receipts carry their own frozen IDs.
        return self.chosen.intersection(service.key(r['head']) for r in self.visible_records())

    def order_activity(self):
        # Other order windows can start or finish work on the same warehouse.
        if not self.closing and self.preparing_orders != active_orders(self.host.production_tasks):
            self.controls()

    def controls(self):
        busy=self.worker is not None or self.reviewing;ready=self.data is not None and not self.closing and not self.reading
        visible_rows = self.visible_records() if self.data else []
        visible={service.key(r['head']) for r in visible_rows}
        running = self.preparing_orders = active_orders(getattr(self.host, 'production_tasks', None))
        transferable = {service.key(r['head']) for r in self.records if r.get('gid') and r['state'] == 'ready'}
        n=len(transferable & visible)
        effective = visible & self.chosen
        m=len(transferable & effective)
        self.all_btn.setText(f'导出当前筛选（{n}份）');self.selected_btn.setText(f'导出勾选（{m}份）')
        self.all_btn.setEnabled(ready and not busy and n>0);self.selected_btn.setEnabled(ready and not busy and m>0)
        evidence_rows=self.stock_evidence_records()
        self.evidence_btn.setText('导出本批采用仓资料' if self.batch_id else ('导出勾选采用仓资料' if self.chosen else '导出当前筛选采用仓资料')+f'（{len(evidence_rows)}单）')
        self.evidence_btn.setEnabled(ready and not busy and (bool(self.batch_id) or bool(evidence_rows)))
        self.payment_all_btn.setText(f'按当前筛选核对付款（{n}单）');self.payment_selected_btn.setText(f'按勾选核对付款（{m}单）')
        self.payment_all_btn.setEnabled(ready and not busy and n>0);self.payment_selected_btn.setEnabled(ready and not busy and m>0)
        self.auto_prepare_btn.setText(f'准备勾选单自动下单（{m}单）')
        preparing = bool(effective & running) and not ((transferable & effective) - running)
        self.auto_prepare_btn.setEnabled(ready and not busy and bool(effective) and not preparing)
        if preparing:
            self.auto_prepare_btn.setText('正在制表或预览…')
        if effective and not m:self.auto_prepare_btn.setText('查看暂不能制表的原因')
        chosen=len(self.chosen & visible)
        self.company_btn.setEnabled(ready and not self.reading and not busy and not preparing and chosen>0 and not getattr(self.host,'closing',False))
        self.one_click_btn.setText(f'一键分配下单（{chosen}单）')
        self.one_click_btn.setEnabled(ready and not self.reading and not busy and not preparing and chosen>0 and not getattr(self.host,'closing',False))
        self.auto_profiles_btn.setEnabled(not busy and not self.closing)
        self.auto_tasks_btn.setEnabled(not busy and not self.closing)
        for b in (self.payment_all_btn,self.payment_selected_btn):b.setToolTip('直接使用已保存生成单，无需导出再导入；核对实际已付款后才保存。')
        outside = len(self.chosen - visible)
        self.selection.setText(f'已勾选 {len(self.chosen)} 单' + (f'（筛选外 {outside} 单）' if outside else '')
                               + f'，可导出 {m} 份')
        self.selection.setToolTip('本次只办理筛选内勾选。要跨筛选办理，请在操作范围核对全部勾选并切换范围。')
        for b in (self.day,self.end,self.refresh_btn,self.scope_btn,self.folder_btn,self.prepare_btn,self.tools_btn,self.batch_btn,self.all_batches_btn):b.setEnabled(not busy and not self.closing)
        if self.order_kind!='material':self.prepare_btn.setEnabled(ready and not self.reading and not busy and chosen>0)
        self.day.setEnabled(not busy and not self.batch_id);self.end.setEnabled(not busy and not self.batch_id)
        selected=[r for r in self.visible_records() if service.key(r['head']) in self.chosen]
        correction_rows=[r for r in selected if r.get('batch_id') and (r.get('gid') or r.get('original_zero'))]
        paid_correction=self.order_kind!='material' and any(r.get('paid_correction') for r in selected)
        self.continue_btn.setEnabled(ready and not busy and bool(self.batch_id) and bool(self.data.get('batch_pending')))
        self.recovery_btn.setEnabled(ready and not busy and bool(self.batch_id))
        count=(len(correction_rows) if self.order_kind=='material' else
               sum(bool(r.get('paid_correction')) for r in selected) if paid_correction else chosen)
        caption = '按原批更正勾选单' if paid_correction else '重新分配勾选单'
        self.reallocate_btn.setText(f'{caption}（{count}单）')
        self.reallocate_btn.setEnabled(ready and not self.reading and not busy and count>0)
        self.refresh_adjustment()
        if self.desk_layout is not None and hasattr(self.desk_layout, 'platform_btn'):
            self.desk_layout.platform_btn.setText('正在制表或预览…' if preparing else f'准备平台预览（{m}单）')
            self.desk_layout.platform_btn.setEnabled(ready and not busy and not preparing and m > 0)
        tooltip = ('沿用原批库存更正所选物料仓单。' if self.order_kind=='material' else
                   '使用原批冻结库存，保存分配后重新核对实际付款。' if paid_correction else
                   '按最新聚水潭库存预览所选仓单，确认后保存分配。')
        self.reallocate_btn.setToolTip(tooltip)
        self.continue_btn.setToolTip('先选择分配批次；继续使用其冻结库存和原顺序')
        if not n:self.all_btn.setToolTip('当前筛选没有有效生成单；请准备批次或核对待处理原因')
        self.stop_btn.setEnabled(self.worker is not None and not self.worker.cancel.is_set());self.retry_btn.setEnabled(bool(self.remaining) and not busy and not self.closing)
        if self.desk_layout is not None:
            self.desk_layout.update_actions(visible, n, m)
        if hasattr(self, 'sheet_notice'):
            self.sheet_notice.display(visible_rows)
        self.updates.resume()

    def showEvent(self, event):
        super().showEvent(event)
        self.updates.visible(True)

    def hideEvent(self, event):
        self.updates.visible(False)
        super().hideEvent(event)

    def refresh_list(self):
        if self.data is None:
            if not self.reading:
                self.refresh()
        else:
            self.updates.manual()

    def refresh(self):
        if self.closing or self.worker or self.reviewing:return
        self.reading=True;self.controls()
        start, end = self.date_range()
        date_text = (start or '不限起日') + ' 至 ' + (end or '不限止日')
        self.scope_note.setText(('分配批次 '+self.batch_id[:8]+' · 冻结库存、原分配顺序' if self.batch_id else date_text+' · 日期范围（可包含多个分配批次）')+(' · 限定所选 '+str(len(self.scope))+' 单' if self.scope is not None else ''))
        if self.data is None:self.progress.show();self.progress.setRange(0,0)
        if self.desk_layout is not None:
            self.desk_layout.refresh_scope()
        self.updates.request()

    def result_query(self):
        from order_keys import execution_reference
        start, end = self.date_range()
        request = {'kind':'jst_results','day':start or '0001-01-01','date_end':end or '9999-12-31','batch_id':self.batch_id,'scope':[list(service.key(h)) for h in self.scope] if self.scope is not None else None,'platform_tracking':True,'order_kind':self.order_kind,'batch_details':self.desk_layout is not None}
        if self.scope is not None and self.strict_scope:
            request['scope_refs'] = [execution_reference(h) for h in self.scope]
        return request
    def read_progress(self,p):
        if self.data is None:self.progress.setRange(0,max(1,p['total']));self.progress.setValue(p['done']);self.status.setText(p['text'])
    def failed_read(self,message):
        self.order_handoff = None
        self.reading=False;self.data=None;self.records=[];self.count=0;self.chosen.clear();self.table.clear();self.total.setText('结果读取失败，请刷新');self.status.setText(message);self.progress.setRange(0,1);self.controls()
        if self.desk_layout is not None:
            self.progress.hide()
            self.desk_layout.show_empty('分配结果读取失败', '可点「刷新」后重试。')
    def ready(self,data,*,passive=False):
        if self.closing:return
        changed=data!=self.data;old={r['gid'] for r in self.records if r['state']=='ready'};new={r['gid'] for r in data['records'] if r['state']=='ready'}
        changed_selection = set()
        if self.redo_handoff:
            from order_keys import execution_reference
            actual = {service.key(r['head']):(execution_reference(r['head']),r.get('gid')) for r in data['records']}
            changed_selection.update(k for k,expected in self.redo_handoff.items() if actual.get(k)!=expected)
            self.chosen.difference_update(changed_selection)
            self.redo_handoff.clear()
        # A second receipt can arrive during a read of the first. Do not
        # consume the newer acknowledgement on that older snapshot.
        own_generations = self.own_generations
        self.own_generations = dict(own_generations) if self.updates.pending else {}
        if self.chosen and self.records:
            identity = ('revision', 'digest', 'execution_epoch', 'demand_basis')
            previous = {service.key(r['head']): (tuple(r['head'].get(k) for k in identity),r.get('gid')) for r in self.records}
            for r in data['records']:
                head = r['head']
                key = service.key(head)
                if key in self.chosen and key in previous:
                    old_basis, old_gid = previous[key]
                    same_save = key in own_generations and own_generations[key] == r.get('gid')
                    if same_save:
                        self.own_generations.pop(key, None)
                    if (tuple(head.get(k) for k in identity) != old_basis or
                            (r.get('gid') != old_gid and not same_save)):
                        changed_selection.add(key)
            self.chosen.difference_update(changed_selection)
        self.reading=False;self.data=data;self.records=data['records'];self.count=len(self.records)
        if data.get('batch_label'):self.scope_note.setText('分配批次 '+data['batch_label']+' · 冻结库存、原分配顺序')
        self.chosen.intersection_update(service.key(r['head']) for r in self.records)
        c=data['counts']
        if changed:self.render()
        if self.last_plan and new-old:self.status.setText(f'新增 {len(new-old)} 份可导出结果；不会加入已开始的导出，可再次导出。')
        elif self.last_plan is None:
            if any(r.get('paid_correction') for r in self.records):
                self.status.setText('旧分配已失效，不能直接导出。请勾选仓单，按原批更正后重新核对实际付款。')
            elif c['ready']:
                self.status.setText('查询完成；业务进度见各单状态。可重复导出有效结果，不重新分配。')
            elif self.desk_layout is not None and not self.batch_id and any(r.get('hold_token') for r in self.records):
                self.status.setText('标「旧」的是原分配金额。单独勾选待交接仓单，按新需求预览。保存新分配时才交接占用。')
            elif any((r.get('gid') or r.get('original_zero')) and r['state']=='stale' for r in self.records):
                self.status.setText('旧分配已失效。请勾选要更正的仓单，再点「重新分配勾选单」。')
            elif self.desk_layout is not None and not self.batch_id and self.records and all(r.get('withdrawn') for r in self.records):
                self.status.setText('旧占用已释放，更正后的需求已保留。勾选仓单后点「计算库存分配」。')
            else:
                self.status.setText('当前范围没有可导出结果：尚未回传请先确认回传；已回传请准备分配批次，或选择原批继续。')
        if self.payment_notice:self.status.setText(self.payment_notice)
        if any(r.get('withdrawn') and service.key(r['head']) in self.chosen for r in self.records):
            action='计算库存分配' if self.desk_layout is not None and not self.batch_id else '准备新分配批次'
            self.status.setText(f'已勾选撤销完成的仓单。点「{action}」，按仓刷新资料，再预览并确认生成。')
        redo_scope = self.redo_targets & self.chosen
        if redo_scope:
            ready = sum(r['state']=='ready' and service.key(r['head']) in redo_scope for r in self.records)
            note = f'已返回 {len(redo_scope)} 张重做仓单。'
            if ready:
                note += f'{ready} 张已有可用分配，可点「准备平台预览」。' if self.desk_layout else f'{ready} 张已有可用分配，可点「准备勾选单自动下单」。'
            if ready < len(redo_scope):
                note += '其余仓单请点「计算库存分配」后核对本仓结果。' if self.desk_layout else '其余仓单请查看各单状态，按提示完成分配。'
            self.status.setText(note)
        if changed_selection:
            self.status.setText(f'{len(changed_selection)} 张已勾选仓单的签发、需求或分配依据已变化，请刷新后重新勾选。')
        self.progress.hide();self.controls()
        if self.desk_layout is not None:
            self.desk_layout.refresh_scope()
        if passive:
            return
        if self.order_handoff:
            gid, self.order_handoff = self.order_handoff, None
            if self.isVisible():
                self.resume_order(gid)
            return
        if self.auto_allocate and self.isVisible():
            self.auto_allocate = False
            QTimer.singleShot(0, self, self.prepare)
        if self.platform_after_allocation and self.isVisible():
            ids, self.platform_after_allocation = self.platform_after_allocation, ()
            QTimer.singleShot(0, self, lambda: self.open_platform_preview(ids))
        if getattr(self,'auto_payment_scope',None) and self.isVisible():
            QTimer.singleShot(0,self,self.prepare_payment_automatically)

    def prepare_payment_automatically(self):
        scope=getattr(self,'auto_payment_scope',None)
        if not scope or self.closing or self.worker or self.reviewing or self.reading or self.desk is not None and not self.isVisible():return
        entries=[r for r in self.records if service.key(r['head']) in scope]
        if {service.key(r['head']) for r in entries}!=scope:return
        if any(r['state'] not in ('ready','zero') for r in entries):return
        self.auto_payment_scope=None
        ready=[r for r in entries if r['state']=='ready']
        if not ready:self.status.setText('本范围分配为0，无可转入付款的生成单；结果已保留。');return
        self.reviewing=True;self.controls()
        try:
            from jst_payment_ui import review
            result=review(self,self.host,ready)
            self.status.setText('付款已保存；可进入收货核对。' if result else '已准备付款核对；本次未确认付款，分配结果保留，可再次点击核对付款。')
        except Exception as exc:self.status.setText('分配结果已保留；付款准备未完成：'+str(exc)+'。可点击核对付款重试。')
        finally:self.reviewing=False;self.controls()
    def day_changed(self,*_,order_gid=None):
        self.order_handoff = order_gid
        if self.desk_layout is not None:
            self.desk_layout.page_no = 0
            self.desk_layout.show_empty('正在查询分配结果')
        self.updates.cancel()
        self.updates.accepted = None
        self.own_generations.clear()
        self.data=None;self.records=[];self.table.clear();self.clear_selection()
        if self.desk_layout is None:
            self.remaining = []
            self.last_plan = None
        self.refresh()
    def clear_scope(self):
        self.strict_scope = self.auto_allocate = False
        self.platform_after_allocation = ()
        self.scope=None;self.scope_btn.hide();self.day_changed()
    def clear_selection(self):self.chosen.clear();self.render();self.controls()
    def filter_changed(self,*_):
        if self.desk_layout is not None:
            self.desk_layout.page_no = 0
        self.render()
        self.controls()
        self.status.setText('筛选外勾选已保留，本次不办理。' if self.chosen-self.effective_keys()
                            else '只办理当前筛选内的勾选仓单。')

    def visible_records(self):
        from order_tracking_refs import matches
        terms=self.search.text().lower().split();wh=self.warehouse.currentText() if self.warehouse.currentIndex() else ''
        from joined_allocation import filtered
        return filtered(self,[r for r in self.records if (not wh or r['head']['warehouse']==wh)
                and (not terms or matches(r['head'],terms,('name','store','warehouse','number')))
                and (self.desk_layout is None or self.desk_layout.included(r))])

    def render(self):
        if self.data is None:return
        visible_rows=self.visible_records()
        if self.desk_layout is None:
            self.total.setText('当前筛选：'+review.caption(service.aggregate([r for r in visible_rows if r['state'] in ('ready','zero')])))
        else:
            self.desk_layout.refresh(visible_rows)
        self.counts.setText(f"查询范围 {len(self.records)} 单；当前筛选 {len(visible_rows)} 单 / {len({r['head']['store'] for r in visible_rows})} 店 · 可导出 {sum(r['state']=='ready' for r in visible_rows)} 份；金额只计有效分配，缺价单列待核。")
        expanded={self.table.topLevelItem(i).data(0,ROLE) for i in range(self.table.topLevelItemCount()) if self.table.topLevelItem(i).isExpanded()}
        current = self.table.currentItem()
        identity = current.data(0, ROLE) if current is not None else None
        selected = None
        scroll=self.table.verticalScrollBar().value();block=QSignalBlocker(self.table);self.table.clear();self.building=True
        visible={service.key(r['head']) for r in visible_rows}
        groups = [(g, [r for r in g['records'] if service.key(r['head']) in visible]) for g in self.data['groups']]
        groups = [(g, rs) for g, rs in groups if rs]
        if self.desk_layout is not None:
            groups = self.desk_layout.visible_groups(groups)
        for g, rs in groups:
            m=service.aggregate([r for r in rs if r['state'] in ('ready','zero')]);n=sum(r['state']=='ready' for r in rs)
            top=QTreeWidgetItem([g['name']+'（'+g['store']+'）',f'{n}/{len(rs)} 仓单可导出',*[review.amount_text(m,k) if any(r['projection'] and r['state'] in ('ready','zero') for r in rs) else '待处理' for k in ('demand','allocated','reduced')],str(m['reduced_sku']),max((r['last_export'] for r in rs if r['last_export'] not in ('—','未导出')),default='未导出')])
            if self.desk_layout is not None:
                for i, value in enumerate(self.desk_layout.quantities(m), 7):
                    top.setText(i, value)
            self.table.addTopLevelItem(top);top.setData(0,ROLE,g['store']);top.setFlags(top.flags()|Qt.ItemFlag.ItemIsAutoTristate|Qt.ItemFlag.ItemIsUserCheckable)
            if identity == g['store']:
                selected = top
            for r in rs:
                m=service.aggregate([r]);reason=r['reason']+(' · 已关联自动下单' if r.get('auto_internal') else ' · 有历史下单标记' if r['locked'] else '')
                if r.get('one_click_pending'):
                    reason='待核对下单 · 点「一键分配下单」继续原预览'
                child=QTreeWidgetItem([r['head']['warehouse']+' · '+r['head']['number'],reason,*[review.amount_text(m,k) if r['projection'] else '待处理' for k in ('demand','allocated','reduced')],str(m['reduced_sku']) if r['projection'] else '—',r['last_export']])
                if r.get('hold_token') and r['projection']:
                    for col in (2,3,4,5):
                        child.setText(col, '旧 ' + child.text(col))
                if self.desk_layout is not None:
                    for i, value in enumerate(self.desk_layout.quantities(m, r), 7):
                        child.setText(i, value)
                top.addChild(child);child.setData(0,ROLE,list(service.key(r['head'])));child.setFlags(child.flags()|Qt.ItemFlag.ItemIsUserCheckable);child.setCheckState(0,CHECKED if service.key(r['head']) in self.chosen else Qt.CheckState.Unchecked)
                for c in range(self.table.columnCount()):child.setToolTip(c,child.text(c))
                if identity == child.data(0, ROLE):
                    selected = child
            top.setExpanded(g['store'] in expanded or self.desk_layout is not None and len(groups) <= 8)
            if self.desk_layout is not None:
                self.desk_layout.align_values(top)
        if self.desk_layout is not None and selected is not None:
            self.table.setCurrentItem(selected)
        self.table.verticalScrollBar().setValue(scroll);self.building=False;del block
        if self.desk_layout is not None:
            self.desk_layout.display_results(visible_rows)
    def checked(self,*_):
        if self.building:return
        for i in range(self.table.topLevelItemCount()):
            top=self.table.topLevelItem(i)
            for j in range(top.childCount()):
                child=top.child(j)
                key = tuple(child.data(0, ROLE))
                if child.checkState(0) == CHECKED:
                    self.chosen.add(key)
                else:
                    self.chosen.discard(key)
        self.controls()
    def select_visible(self):
        if self.desk_layout is not None:
            self.chosen.update(service.key(r['head']) for r in self.visible_records())
            self.render()
            self.controls()
            return
        for i in range(self.table.topLevelItemCount()):self.table.topLevelItem(i).setCheckState(0,CHECKED)
    def detail(self,item,*_):
        if self.worker or not self.data:return
        k=item.data(0,ROLE);rs=[r for r in self.records if (service.key(r['head'])==tuple(k) if isinstance(k,list) else r['head']['store']==k)]
        gids=[r['gid'] for r in rs if r['gid']]
        if not gids:QMessageBox.information(self,'尚无可查看的生成单','；'.join(dict.fromkeys(r['reason'] for r in rs)));return
        try:
            values=run(self,service.detail,(self.path,gids),'读取已保存商品明细')
            d=QDialog(self);d.setProperty('jstResults',True);d.setWindowTitle('聚水潭导入单 · 商品明细');d.resize(1220,800);v=QVBoxLayout(d)
            v.addWidget(label('当时保存的分配结果；需核对的旧结果不会计入普通批量导出。','muted'));review_widget=AllocationReview(d);review_widget.replace(values,'所选门店已保存结果');v.addWidget(review_widget,1)
            if len(review_widget.groups)==1:review_widget.open_store(review_widget.store_model.index(0,0))
            actions=QHBoxLayout();actions.addWidget(button('返回结果页',d.reject))
            if len(rs)==1 and len(gids)==1:
                def amend():
                    from order_amendments_ui import open_editor
                    if open_editor(d,self.host,rs[0]['head'],'allocation'):d.accept()
                actions.addWidget(button('手动更正本仓分配',amend))
            v.addLayout(actions)
            changed=d.exec()==QDialog.DialogCode.Accepted;d.deleteLater()
            if changed:self.refresh()
        except Exception as exc:self.status.setText(str(exc))

    def adjustment_record(self):
        if len(active := self.effective_keys()) == 1:
            key = next(iter(active))
        elif not self.chosen and self.table.currentItem() is not None:
            value = self.table.currentItem().data(0, ROLE)
            key = tuple(value) if isinstance(value, list) else None
        else:
            key = None
        return next((row for row in self.visible_records() if row.get('gid') and service.key(row['head']) == key), None) if key else None

    def refresh_adjustment(self):
        self.adjust_btn.setEnabled(bool(self.data and not (self.closing or self.reading or self.worker or self.reviewing)
                                         and self.adjustment_record()))
        self.adjust_btn.setToolTip('按一张已保存分配的仓单调整，确认前仍可核对差异和原库存依据。')

    def adjust_allocation(self):
        if found := self.adjustment_record():
            from order_amendments_ui import open_editor
            open_editor(self, self.host, found['head'], 'allocation', on_saved=lambda _: self.refresh())

    def stock_evidence_records(self):
        return [r for r in self.visible_records() if r.get('gid') and (not self.chosen or service.key(r['head']) in self.chosen)]

    def export_stock_evidence(self):
        if self.worker or self.reviewing or self.closing or not self.data:return
        import jst_stock_evidence as evidence
        from runtime_support import Cancelled
        from lifecycle_ui import warn
        if self.batch_id:
            fn,args=evidence.export_batch,(self.path,self.batch_id)
        else:
            gids=list(dict.fromkeys(r['gid'] for r in self.stock_evidence_records()))
            if not gids:
                self.status.setText('所选范围没有已保存分配依据；请先生成，或在预览窗口导出未确认预览采用的资料。');return
            fn,args=evidence.export_generations,(self.path,gids)
        target,_=export_locations.save_file(self,'导出实际采用仓资料','聚水潭实际采用仓资料.xlsx','Excel (*.xlsx)')
        if not target:self.status.setText('已取消选择导出位置；未导出文件。');return
        self.reviewing=True;self.updates.cancel();self.controls()
        try:
            result=run(self,fn,(*args,target),'导出实际采用仓资料')
            self.status.setText('实际采用仓资料已导出：'+str(result))
        except Cancelled:self.status.setText('采用仓资料导出已取消；原分配和库存未改变。')
        except Exception as exc:
            self.status.setText('采用仓资料未导出：'+str(exc));warn(self,exc)
        finally:self.reviewing=False;self.controls()

    def export_all(self):
        if self.data:self.begin(service.export_plan(self.data,{service.key(r['head']) for r in self.visible_records()}))
    def export_selected(self):
        if self.data:self.begin(service.export_plan(self.data,self.effective_keys()))
    def ready_scope(self, title, *, selected=True):
        """Resolve one frozen subset. Never substitute hidden or non-current rows."""
        if self.reading or self.worker or self.closing or self.reviewing:
            return []
        records=[r for r in self.visible_records() if not selected or service.key(r['head']) in self.chosen]
        ready=[r for r in records if r.get('gid') and r['state']=='ready']
        if not ready:
            self.status.setText('本次没有可用的已确认分配。请核对仓单状态，先分配或核对原单。')
            return []
        if len(ready)<len(records):
            from interaction_ui import review_rows
            rows=[(r['head']['number'],r['head']['warehouse'],'本次办理' if r.get('gid')
                   and r['state']=='ready' else '跳过',r.get('reason') or '') for r in records]
            if not review_rows(self,title,('仓单','仓','是否办理','依据'),rows,
                    f'本次按已确认分配办理 {len(ready)} 张，另 {len(records)-len(ready)} 张保持原状。',
                    f'继续办理 {len(ready)} 张'):
                return []
        return ready

    def payment_all(self):self.review_payment(False)
    def payment_selected(self):self.review_payment(True)
    def review_payment(self,selected):
        if self.worker or self.reviewing or self.closing or not self.data:return
        import jst_payment,jst_payment_ui
        from lifecycle_ui import warn
        try:
            rows=self.ready_scope('核对付款范围',selected=selected)
            if not rows:return
            entries=jst_payment.selection(rows)
            self.reviewing=True;self.updates.cancel();self.controls()
            receipt=jst_payment_ui.review(self,self.host,entries)
            self.payment_receipt=receipt
            if receipt is not None:self.payment_notice=f'付款核对完成 {len(receipt)} 单，新增或更新 {sum(r["changed"] for r in receipt)} 单。'
            else:self.payment_notice='已取消付款核对，本次未保存付款单。'
            self.status.setText(self.payment_notice)
        except Exception as exc:warn(self,exc)
        finally:
            self.reviewing=False;self.controls()
            if not self.closing:self.refresh()
    def begin(self,plan):
        if self.worker or self.closing or not plan['entries']:return
        self.updates.cancel();self.last_plan=copy.deepcopy(plan);self.last_folder=self.folder.text();self.remaining=[]
        w=Worker(service.export,(self.path,self.last_plan,self.last_folder),self);self.worker=w
        w.status.connect(self.status.setText);w.row_progress.connect(self.export_progress);w.success.connect(self.export_done);w.failed.connect(self.export_failed);w.cancelled.connect(lambda:self.export_failed('导出已取消，尚未完成的原结果可重试'))
        w.finished.connect(self.export_finished);self.progress.setRange(0,len(plan['entries']));self.progress.setValue(0);self.status.setText(f"正在导出 {len(plan['entries'])} 份；范围已固定。")
        self.progress.show();self.controls();w.start()
    def export_progress(self,n,total):self.progress.setRange(0,max(1,total));self.progress.setValue(n)
    def export_done(self,r):
        self.remaining=r['remaining'];self.receipt=r
        messages=[f"成功 {len(r['files'])}/{r['total']} 份，未完成 {len(r['remaining'])} 份。可直接再次导出。"]
        heads={e['gid']:e['head'] for e in self.last_plan['entries']}
        messages.extend(heads[x['gid']]['name']+' / '+heads[x['gid']]['warehouse']+'：'+x['error'] for x in r['failed'])
        messages.extend(r.get('warnings',[]));self.status.setText('\n'.join(messages))
    def export_failed(self,message):
        self.remaining=[r['gid'] for r in self.last_plan['entries']];self.status.setText('导出未完成：'+message)
    def export_finished(self):
        w=self.worker;self.worker=None;w.deleteLater();self.controls()
        if self.close_pending is not None:
            QTimer.singleShot(0,self,lambda:self.window().done(self.close_pending))
        elif getattr(self, 'close_host_when_finished', False):
            self.close_host_when_finished = False
            QTimer.singleShot(0, self.host, self.host.close)
        else:
            self.refresh()
    def retry(self):
        if not self.last_plan or not self.remaining:return
        p=copy.deepcopy(self.last_plan);p['entries']=[r for r in p['entries'] if r['gid'] in self.remaining];self.folder.setText(self.last_folder);self.begin(p)
    def stop(self):
        if self.worker:self.worker.cancel.set();self.status.setText('正在停止后续文件；已完成文件保留。');self.controls()
    def choose_folder(self):
        p=export_locations.directory(self,'本次导出目录',self.folder.text())
        if p:self.folder.setText(p)
    def open_folder(self):
        p=Path(self.folder.text())
        if p.is_dir():QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:self.status.setText('目录尚未创建；导出时自动创建。')
    def choose_batch(self):
        try:
            rows=run(self,batches.listing,(self.path,),'读取分配批次')
            if not rows:QMessageBox.information(self,'尚无分配批次','回传确认后，先点击“准备新分配批次”。');return
            titles=[r['label']+' · '+{'active':'进行中','paused':'已暂停','complete':'已处理'}.get(r['status'],r['status'])+' · '+r['batch_id'][:8] for r in rows]
            choice,ok=QInputDialog.getItem(self,'选择原分配批次','选择后查看该批全部订单，替代当前日期及勾选限制；继续、重分配均沿用原库存。',titles,0,False)
            if ok:
                self.activate_batch(rows[titles.index(choice)]['batch_id'])
        except Exception as exc:self.status.setText(str(exc))
    def activate_batch(self, batch_id):
        if self.worker or self.reviewing or batch_id == self.batch_id:
            return
        self.batch_id = batch_id
        self.scope = None
        self.scope_btn.hide()
        self.day_changed()

    def clear_batch(self):
        if not self.worker and not self.reviewing:
            self.batch_id = None
            self.day_changed()
    def recover_state(self):
        if self.worker or self.reviewing or not self.batch_id:return
        from business_ui import run
        from lifecycle_ui import warn
        import jst_batches
        try:
            r=run(self,jst_batches.recover_batch,(self.host.work_repository.path,self.batch_id),'核对原批已保存结果')
            if self.host.closing:return
            self.refresh();self.status.setText(r['message'])
        except Exception as exc:warn(self,exc)
    def continue_batch(self):self.open_existing(False)
    def reallocate(self):
        if self.order_kind=='material':self.open_existing(True)
        else:self.prepare(redo=True)
    def open_existing(self,correction,*,selection=None):
        if self.worker or self.reviewing:return
        if not correction and not self.batch_id:return
        import jst_ui
        self.reviewing=True;self.controls()
        try:
            import sqlite3
            from contextlib import closing
            bid=self.batch_id
            selected_keys=self.effective_keys()
            if correction:
                selected=selection if selection is not None else [r for r in self.visible_records() if service.key(r['head']) in self.chosen]
                selected_keys={service.key(r['head']) for r in selected}
                if not selected:QMessageBox.information(self,'请先勾选订单','勾选需要更正的门店或仓单，再按原批重新分配。');return
                missing=[r for r in selected if not r.get('batch_id') or not (r.get('gid') or r.get('original_zero'))]
                if missing:
                    QMessageBox.information(self,'所选订单需分别处理','以下订单没有可替换的原批生成单，请先取消这些勾选；未生成的订单使用“准备新分配批次”。\n'+'\n'.join(r['head']['number']+'：'+r['reason'] for r in missing));return
                groups={}
                for r in selected:groups.setdefault(r['batch_id'],[]).append(r)
                if bid is None:
                    ids=list(groups)
                    if len(ids)>1:
                        with closing(sqlite3.connect(self.path)) as db:contexts=[batches.context(db,i,load_stock=False) for i in ids]
                        titles=[c['label']+f" · 所选{len(groups[c['batch_id']])}单 · "+c['batch_id'][:8] for c in contexts]
                        choice,ok=QInputDialog.getItem(self,'选择本次要更正的原批','所选订单来自多个批次。每次仅更正一个原批，沿用其冻结库存；其他勾选保留。',titles,0,False)
                        if not ok:return
                        bid=ids[titles.index(choice)]
                    else:bid=ids[0]
            with closing(sqlite3.connect(self.path)) as db:c=batches.context(db,bid,load_stock=False)
            heads=[m['head'] for m in c['members'] if service.key(m['head']) in selected_keys and m['status']=='done'] if correction else [m['head'] for m in c['members'] if m['status'] in ('pending','failed')]
            if not heads:QMessageBox.information(self,'没有适用任务','本批没有未完成任务，或没有勾选可重新分配的已生成单；请展开仓单查看准备情况。');return
            jst_ui.generate(self,self.host,heads,bid,correction,guided=selection is not None and self.desk_layout is not None,
                            on_receipt=self.allocation_saved)
        except Exception as exc:self.status.setText(str(exc))
        finally:
            self.reviewing=False
            self.resume_results()
    def prepare(self, *, redo=False):
        if not self.data or self.worker or self.reviewing:
            return
        import jst_ui
        if self.order_kind!='material':
            guided = self.desk_layout is not None
            rows = self.visible_records()
            selected = [r for r in rows if service.key(r['head']) in self.chosen]
            paid = [r for r in selected if r.get('paid_correction')]
            selected = [r for r in selected if not r.get('paid_correction')]
            if not redo:
                selected = [r for r in selected if r['state'] in ('pending', 'stale') and not r['locked']]
            blocked = [r for r in selected if r.get('replacement_blocker')]
            selected = [r for r in selected if not r.get('replacement_blocker')]
            if paid and (redo or not selected):
                untouched=[r for r in rows if service.key(r['head']) in self.chosen and not r.get('paid_correction')]
                if untouched:
                    self.status.setText(f"本次只更正原款 {len(paid)} 张。其余 {len(untouched)} 张保留勾选，"
                                        f"如 {untouched[0]['head']['number']}。待分配请用“准备新分配批次”。")
                self.open_existing(True,selection=paid)
                return
            if blocked and not selected:
                self.status.setText(f"{len(blocked)} 张待核。"+blocked[0]['head']['number']+' · '+
                                    blocked[0]['replacement_blocker']+'。点选对应仓单查看依据。')
                return
            heads = [r['head'] for r in selected]
            if not heads:
                self.status.setText('请勾选待分配仓单；已完成可准备平台下单，待核对象可查看原依据。')
                return
            replacements = {service.key(r['head']): tuple(r['allocation_stamp']) for r in selected
                            if (redo or r['state'] == 'stale') and r.get('allocation_stamp')}
            self.reviewing=True;self.controls()
            try:
                if paid or blocked:
                    self.status.setText(f'本次仅预览 {len(heads)} 张。旧款更正 {len(paid)} 张请点「按原批更正勾选单」，'
                                        f'待核 {len(blocked)} 张请查看原依据。其他勾选保留。')
                center=getattr(self.host,'production_tasks',None)
                if center:
                    # Returning to an already visible preview only raises it.
                    # Acknowledge this click before validating the stored basis.
                    scope=f'{len(heads)} 张仓单'
                    notice=self.status.text() if paid or blocked else ''
                    previous=tuple(center.views.values())
                    checking=f'正在核对 {scope}的库存分配预览，核对期间请稍候。'
                    self.status.setText(checking)
                    self.status.repaint()
                    view=jst_ui.generate(self,self.host,heads,fresh=True,guided=guided,on_receipt=self.allocation_saved,
                                         replacements=replacements)
                    if self.status.text()==checking:
                        if view is None:
                            message='预览未打开，请查看核对原因后重试。'
                        elif any(view is other for other in previous):
                            message=f'已接回 {scope}的原分配预览，未重复取库存。'
                        else:
                            message=f'已打开 {scope}的库存分配窗口，请在窗口中核对预览。'
                        self.status.setText((notice+' ' if notice else '')+message)
                    return
                receipt=jst_ui.generate(self,self.host,heads,fresh=True,guided=guided,replacements=replacements)
                if receipt and (receipt['generated'] or receipt['zero']):
                    if receipt.get('prepare_platform') and not getattr(self, 'auto_payment_scope', None):
                        self.platform_after_allocation = tuple(receipt['generated'])
                    self.batch_id=None
                    self.last_plan=None
                    self.remaining=[]
            finally:
                self.reviewing=False
                self.resume_results()
            return
        rows=[r for r in self.visible_records() if (not self.chosen or service.key(r['head']) in self.chosen) and not r['gid'] and not r.get('original_zero') and not r['locked']]
        if not rows:
            selected=[r for r in self.visible_records() if service.key(r['head']) in self.chosen]
            if selected and all((r.get('gid') or r.get('original_zero')) and r.get('batch_id') for r in selected) and any(r['state']=='stale' for r in selected):self.reallocate();return
            QMessageBox.information(self,'没有可加入新批的订单','有效生成单可直接导出。回传已变化时，请勾选并按原批重新分配。已有下游单据时请先核对对应环节。');return
        jst_ui.generate(self,self.host,[r['head'] for r in rows],on_receipt=self.allocation_saved);self.refresh()

    def resume_results(self):
        # Returning from a non-blocking dialog should not lock an unchanged list.
        if (self.data is None or self.auto_allocate or self.platform_after_allocation
                or self.order_handoff or getattr(self, 'auto_payment_scope', None)):
            self.refresh()
        else:
            self.controls()
            self.updates.schedule()

    def allocation_saved(self, receipt):
        if self.closing or self.host.closing or not getattr(self.host,'production_tasks',None):
            return
        # Only a generation acknowledged in this window can carry a check
        # forward once. A basis change always requires fresh selection.
        for item in receipt.get('generated_heads', ()):
            key = service.key(item['head'])
            if key in self.chosen and item.get('gid'):
                self.own_generations[key] = item['gid']
        if receipt.get('prepare_platform') and receipt.get('generated_heads'):
            self.queue_platform(receipt['generated_heads'], True)
        self.host.home_tasks.invalidate()
        if getattr(self, 'auto_payment_scope', None) and self.isVisible():
            self.refresh()
        else:
            self.updates.schedule()
    def terminate_held(self,parent=None):
        if self.worker or self.reviewing or self.reading or self.closing or self.host.closing:return
        import getpass
        from functools import partial
        from jst_orders import cancel_generated
        from lifecycle_ui import warn
        owner=parent or self
        chosen=[r for r in self.visible_records() if service.key(r['head']) in self.chosen]
        if len(chosen)!=1 or not chosen[0].get('hold_token'):
            QMessageBox.information(owner,'先核对原占用','请在当前筛选内只勾选一张待交接的仓单。')
            return
        row=chosen[0]
        head=row['head']
        self.reviewing=True
        self.controls()
        try:
            dialog=QInputDialog(owner)
            dialog.setWindowTitle('终止旧分配并释放占用')
            dialog.setLabelText(f"{head['name']} · {head['warehouse']} · {head['number']}\n"
                f"仅终止未发送的旧分配，释放 {row['held_quantity']} 件，保留更正后的需求。\n"
                '若要重新分配，可取消后直接预览新需求。确认旧单从未上传，请填写核实依据。')
            dialog.setOkButtonText('确认终止并释放占用')
            dialog.setCancelButtonText('取消，保留占用')
            try:
                if not dialog.exec():return
                reason=dialog.textValue()
            finally:
                dialog.deleteLater()
            if not reason.strip():
                QMessageBox.information(owner,'未释放占用','核实依据不能为空，原分配保持不变。')
                return
            done=run(owner,partial(cancel_generated,hold_token=row['hold_token']),
                     (self.path,[row['gid']],getpass.getuser()+' · '+reason.strip()),'复核旧分配并释放占用')
            if done:
                self.last_plan=None
                self.batch_id=None
                self.host.home_tasks.invalidate()
                if parent:parent.accept()
        except Exception as exc:
            warn(owner,exc)
        finally:
            self.reviewing=False
            if not parent:self.refresh()
            self.controls()

    def tools(self):
        if not self.data or self.worker:return
        import jst_ui
        selected=[r for r in self.visible_records() if service.key(r['head']) in self.chosen]
        heads=[r['head'] for r in selected]
        legacy_gids=[r['gid'] for r in selected if r['locked'] and r['gid'] and not r.get('auto_internal')]
        d=QDialog(self);d.setWindowTitle('其他订单操作');v=QVBoxLayout(d);v.addWidget(label(f'已勾选 {len(heads)} 张仓单'))
        def action(fn):
            if heads:fn(d,self.host,heads);d.accept()
            else:QMessageBox.information(d,'请先勾选','返回结果页勾选要操作的门店或仓单。')
        def withdraw_selected():
            if not heads:
                QMessageBox.information(d,'请先勾选','返回结果页勾选要核对的仓单。')
                return
            self.reviewing=True;self.updates.cancel();self.controls()
            try:
                released = jst_ui.cancel_orders(d,self.host,heads)
                if released:
                    self.batch_id = None
                    self.chosen = {service.key(r['head']) for r in released}
                    self.last_plan = None
                    self.redo_targets.clear()
                d.accept()
            finally:
                self.reviewing=False;self.controls()
        if len(selected)==1 and selected[0].get('hold_token'):
            v.addWidget(button('终止未发送的旧分配并释放占用',lambda:self.terminate_held(d)))
        v.addWidget(button('撤销未下单生成单',withdraw_selected))
        v.addWidget(button('查看当时资料依据',lambda:action(jst_ui.detail)))
        if legacy_gids:
            def reconcile():
                if jst_ui.reconcile_legacy_orders(d,self.host,legacy_gids):d.accept()
            v.addWidget(button(f'核对历史下单标记（{len(legacy_gids)}单）',reconcile))
        def old_export():
            p=service.export_plan(self.data,self.effective_keys(),True);p['entries']=[r for r in p['entries'] if r['state']=='stale']
            if not p['entries']:return
            if confirm(d,'明确导出旧结果','以下结果依据已变化；仅导出当时保存的数量，不更新或重新分配：\n'+'\n'.join(r['head']['number']+'：'+r['reason'] for r in p['entries'])):d.accept();self.begin(p)
        v.addWidget(button('导出勾选旧结果（需核对）',old_export))
        def cancel_pending():
            if not self.batch_id:QMessageBox.information(d,'请选择批次','返回结果页，先选择要撤销未完成任务的批次。');return
            reason,ok=QInputDialog.getText(d,'撤销本批未完成任务','只撤销尚未生成的任务，已生成单保留；填写原因：')
            if ok and reason.strip() and confirm(d,'撤销本批未完成任务','确认结束本批尚未生成的任务？'):
                try:run(d,batches.cancel_unfinished,(self.path,self.batch_id,reason),'撤销未完成任务');d.accept()
                except Exception as exc:self.status.setText(str(exc))
        v.addWidget(button('撤销本批未完成任务',cancel_pending))
        def logs():
            start, end = self.date_range()
            log=jst_ui.Logs(d,self.host,start,end);log.exec();log.deleteLater()
        v.addWidget(button('批次作业日志',logs));v.addWidget(button('返回结果页',d.reject));d.exec();d.deleteLater();self.refresh()

    def check_company(self):
        from jst_one_click_ui import verify_scope
        from lifecycle_ui import warn
        from runtime_support import Cancelled
        if self.worker or self.reading or self.reviewing or self.closing or self.host.closing:return
        heads=[r['head'] for r in self.visible_records() if service.key(r['head']) in self.chosen]
        if not heads:return
        self.reviewing=True
        self.controls()
        try:
            verify_scope(self,heads)
        except Cancelled:
            self.status.setText('已停止核验，未分配、未下单，原单可继续核对。')
        except Exception as exc:
            warn(self,exc)
        finally:
            self.reviewing=False
            self.controls()

    def one_click(self):
        import jst_one_click as operation
        from catalog_session_ui import manager
        from jst_one_click_ui import prepare_scope, review_pending, show_outcome
        from lifecycle_ui import warn
        from runtime_support import Cancelled
        if self.worker or self.reading or self.reviewing or self.closing or self.host.closing:return
        heads=[r['head'] for r in self.visible_records() if service.key(r['head']) in self.chosen]
        if not heads:return
        self.reviewing=True;self.controls()
        try:
            from platform_order_scope import choose
            heads = choose(self,self.path,heads)
            if not heads:return
            from functools import partial
            scope=prepare_scope(self,heads)
            if not scope:return
            prepared,shared,view=scope
            ready=prepared['ready']
            if self.host.closing:return
            def adopted(event):
                if event.get('kind')=='adopted' and event.get('catalog'):
                    self.host.current_warehouse_adopted(event['catalog'])
            execute=partial(operation.execute,shared=shared) if shared else operation.execute
            def outcome(records):
                bound=sum(bool(row.get('internal')) for row in records)
                total=len(records)+len(prepared['skipped'])
                waiting=sum(bool(row.get('review')) for row in records)
                message=(f'待确认下单 {waiting} 张，勾选原仓单点「一键分配下单」继续。' if waiting else '实际付款须人工核对。')
                return ('REVIEW' if not bound else 'PARTIAL' if bound!=total else 'COMPLETE',
                        f'已回绑 {bound}/{total} 张 · 其他待核 {total-bound-waiting} 张。'+message)
            owner=manager(self.host).session
            result=run(self,execute,(self.path,ready,owner),'聚水潭一键分配下单',
                       on_business_event=adopted,outcome=outcome)
            for row in result:
                if row.get('allocated_gid') and service.key(row['head']) in self.chosen:
                    self.own_generations[service.key(row['head'])]=row['allocated_gid']
            if shared and view is not None and not self.host.closing:
                # The hidden automatic preview cannot later replace these
                # orders. Expose the same immutable receipts when revisited.
                gids=[r['allocated_gid'] for r in result if r.get('allocated_gid')]
                if gids or any(row.get('batch_id') for row in result):
                    # The shared preview is being retired without its normal
                    # save callback. Hand the verified scope back to the signed
                    # overview, but never start a second platform preparation.
                    if self.desk is not None:
                        overview = self.desk.pages.get(None)
                        if overview is not None:
                            overview.layout_bridge.advance_one_click(
                                view.preview_scope, shared, result)
                    view.visit.end(f'本批已由一键作业办理，生成 {len(gids)} 张。待核单请在库存分配核对。',{'generated':gids})
                    view.generate_btn.setEnabled(False)
                    view.reject()
            if self.host.closing:return
            result=review_pending(self,result,prepared['skipped'],owner)
            if self.host.closing:return
            # The result table, home task counts and platform decisions use
            # different local readers. Refresh both even on partial replies.
            if console := getattr(self.host, 'home_console', None):
                console.read_metadata()
            if tasks := getattr(self.host, 'home_tasks', None):
                tasks.invalidate()
            runner=getattr(self.host,'jst_fulfillment_runner',None)
            if runner:runner.refresh_pending()
            if self.desk is not None and not self.isVisible():return
            show_outcome(self,[*result,*prepared['skipped']])
        except Cancelled:
            self.status.setText('已停止后续作业；已保存分配和原下单任务可继续核对。')
        except Exception as exc:
            warn(self,exc)
        finally:
            self.reviewing=False
            self.controls()
            if not self.host.closing:self.refresh()

    def resume_order(self, gid):
        """One explicit handoff, never a side effect of a passive refresh."""
        rows = [r for r in self.visible_records() if r.get('gid') == gid
                and service.key(r['head']) in self.chosen]
        if len(rows) != 1 or rows[0]['state'] != 'ready':
            self.chosen.clear()
            self.render()
            self.controls()
            self.status.setText('原分配或仓单状态已变化，未制表。请返回订单跟踪核对本仓单。')
            return
        task = rows[0].get('automatic_order')
        if task and (task['gid'] == gid or task['stage'] not in ('PREPARED', 'PREVIEWED')):
            from jst_auto_order_ui import open_background_orders
            open_background_orders(self, self.host, (task['online'],), on_redo=self.focus_redo)
            return
        self.open_platform_preview((gid,))

    def open_platform_preview(self, gids=()):
        if self.closing or self.worker or self.reviewing or not self.isVisible():
            return
        wanted = set(gids)
        rows = ([r for r in self.records if r['state']=='ready' and r.get('gid') in wanted]
                if wanted else self.ready_scope('核对平台预览范围'))
        if not rows:
            self.status.setText('所选单暂无有效分配结果，可在分配依据查看原因。')
            return
        self.prepare_platform(rows, guided=True)

    def prepare_platform(self, rows, *, guided=False):
        from jst_auto_order import prepare
        from jst_auto_order_ui import notify, open_orders
        from platform_order_scope import choose
        if getattr(self.host, 'production_tasks', None):
            selected = choose(self, self.path, rows, lambda row:row['head'])
            if selected:
                self.queue_platform(selected, guided)
            return
        self.reviewing = True
        self.controls()
        try:
            def task():
                selected = choose(self, self.path, rows, lambda row: row['head'])
                if not selected:
                    return
                result = run(self, prepare, (self.path, selected), '核对有效分配并准备平台预览')
                if self.closing or self.host.closing:
                    return
                if result['ready']:
                    self.focus_redo(open_orders(self,self.host,result['ready'],result['failed'], guided=guided))
                elif result['failed']:
                    from jst_order_dialogs import failure_rows,show_job_details
                    show_job_details(self,failure_rows(result['failed']))
            notify(self, task)
        finally:
            self.reviewing=False
            if not self.host.closing:
                self.refresh()

    def auto_prepare(self):
        import jst_auto_order
        from jst_auto_order_ui import notify,open_orders
        if self.worker or self.reviewing:return
        current=self.effective_keys()
        if not any(r['state']=='ready' and r['gid'] and service.key(r['head']) in current for r in self.records):
            return notify(self,lambda:jst_auto_order.selection(self.visible_records(),current))
        rows=self.ready_scope('核对自动下单制表范围')
        if not rows:return
        keys={service.key(r['head']) for r in rows}
        if getattr(self.host, 'production_tasks', None):
            notify(self,lambda:self.prepare_platform(jst_auto_order.selection(rows,keys)))
            return
        self.reviewing=True;self.controls()
        def prepare():
            selected=jst_auto_order.selection(rows,keys)
            from platform_order_scope import choose
            selected=choose(self,self.path,selected,lambda row:row['head'])
            if not selected:return
            result=run(self,jst_auto_order.prepare,(self.path,selected),'按勾选仓单制表')
            if not self.closing and not self.host.closing:
                if result['ready']:self.focus_redo(open_orders(self,self.host,result['ready'],result['failed']))
                elif result['failed']:
                    from jst_order_dialogs import failure_rows,show_job_details
                    show_job_details(self,failure_rows(result['failed']))
        try:notify(self,prepare)
        finally:self.reviewing=False;self.refresh()

    def auto_tasks(self, *, source=None):
        refs = None
        if source is None or source is self:
            if self.chosen:
                refs = self.effective_keys()
            elif (self.scope is not None or self.batch_id or self.desk_layout is not None
                  or self.search.text().strip() or self.warehouse.currentIndex()):
                refs = {service.key(r['head']) for r in self.visible_records()}
        else:
            # The stage menu follows the current query across pages. The
            # independent task center remains an explicit unrestricted entry.
            refs = set(source.matched_keys) if source.table.isEnabled() else set()
            heads = source.input_scope()
            if heads is not None:
                refs.intersection_update(service.key(h) for h in heads)
        return self.open_tasks_for(refs)

    def open_tasks_for(self, refs):
        from jst_auto_order_ui import notify,open_orders,open_background_orders
        if self.closing or self.host.closing:
            return
        if getattr(self.host, 'production_tasks', None):
            return open_background_orders(self, self.host, on_redo=self.focus_redo, warehouse_scope=refs)
        if self.worker or self.reviewing:
            return
        self.reviewing=True;self.controls()
        try:self.focus_redo(notify(self,lambda:open_orders(self,self.host,warehouse_scope=refs)))
        finally:self.reviewing=False;self.refresh()

    def queue_platform(self, selected, preflight):
        from functools import partial
        from catalog_session_ui import manager
        from jst_auto_order import prepare
        from jst_auto_order_ui import open_background_orders
        from jst_fulfillment import run_order_actions
        from jst_order_dialogs import failure_rows, show_job_details

        host, center, path = self.host, self.host.production_tasks, self.path
        records = {}
        running = active_orders(center)
        if running:
            requested = len(selected)
            selected = [row for row in selected if service.key(row['head']) not in running]
            if len(selected) < requested:
                self.status.setText(f'{requested-len(selected)} 张仓单正在制表或预览，请查看原作业。')
                if not selected:
                    return
        source = tuple(row['head']['number'] for row in selected)
        refs = {(h['number'],h['warehouse']):(h['oid'],h['warehouse']) for h in (r['head'] for r in selected)}
        title = '准备聚水潭平台预览' if preflight else '按仓单制表'

        def open_result():
            if records.get('ready'):
                # Viewing the job must not enqueue a second preview. The dialog
                # should explain the first result, even when nothing was ready.
                dialog=open_background_orders(self, host, records['ready'], records['failed'],
                                              guided=False, on_redo=self.focus_redo)
                if preflight and dialog is not None and not dialog.busy:
                    dialog.guided=True
                    dialog.reload()
                    outcome_rows = records.get('preview', ())
                    current = {r['online']:r for r in dialog.records}
                    recent = [r for r in outcome_rows if r['online'] in current
                              and current[r['online']].get('sequence')==r.get('sequence')]
                    if recent:
                        dialog.remember_job('preview',recent,dialog.records)
                    elif not outcome_rows:
                        dialog.note.setText('平台预览已排入后台。请查看原作业进度，未完成前不必重新预览。')
            elif records.get('failed'):
                show_job_details(host, failure_rows(records['failed']))

        def preview_finished(_):
            if not host.closing:
                if not self.closing:
                    self.updates.schedule()
                host.home_console.read_metadata()

        def prepared(value):
            records.update(value)
            if host.closing or center.closing:
                return
            if not self.closing:
                self.sheet_notice.record(selected, value)
                self.controls()
            if value['ready'] and preflight:
                keys = tuple(value['ready'])
                service = partial(run_order_actions, queued=True)
                def outcome(rows):
                    ready = sum(bool(row.get('ok')) and row['stage']=='PREVIEWED' for row in rows)
                    problem=next((str(r.get('reason') or '')[:110] for r in rows if not r.get('ok')), '')
                    return ('PARTIAL' if ready and ready<len(keys) else 'REVIEW',
                            f'{ready}/{len(keys)} 张预览就绪，可打开原作业核对'+(' · '+problem if problem else ''))
                failed = {(r['number'],r['warehouse']) for r in value['failed']}
                center.submit(service, (path, keys, manager(host).session, 'preview'), title,
                              order_refs={ref for name,ref in refs.items() if name not in failed}, jst_online=keys,
                              key=('jst-order-preview', tuple(sorted(keys))),
                              scope=f'{len(keys)} 张生成仓单', route=open_result, outcome=outcome,
                              success=lambda rows: records.update(preview=rows),
                              finished=preview_finished)
            if not self.closing:
                self.updates.schedule()

        center.submit(prepare, (path, list(selected)), '按所选仓单制表',
                      scope=f'{len(source)} 张仓单', route=open_result, outcome=preparation_outcome,
                      key=('jst-prepare', tuple(sorted(row['gid'] for row in selected))),
                      success=prepared, resources=('files',), order_refs=refs.values())

    def focus_redo(self,heads):
        if not heads:return
        from order_keys import execution_reference
        self.auto_allocate=False
        self.platform_after_allocation=()
        self.auto_payment_scope=None
        self.batch_id=None
        self.last_plan=None
        self.remaining=[]
        self.scope=[{k:v for k,v in h.items() if k!='_redo_gid'} for h in heads]
        self.strict_scope = True
        self.scope_btn.show()
        self.redo_targets={service.key(head) for head in heads}
        self.redo_handoff={service.key(h):(execution_reference(h),h['_redo_gid']) for h in heads if '_redo_gid' in h}
        days=[head['day'] for head in heads]
        with QSignalBlocker(self.day),QSignalBlocker(self.end),QSignalBlocker(self.search),QSignalBlocker(self.warehouse):
            self.day.setDate(QDate.fromString(min(days),'yyyy-MM-dd'))
            self.end.setDate(QDate.fromString(max(days),'yyyy-MM-dd'))
            self.search.clear()
            self.warehouse.setCurrentText('全部仓')
        if self.desk_layout is not None:
            with QSignalBlocker(self.desk_layout.orders):
                self.desk_layout.orders.setCurrentIndex(0)
        # An intentional release changed the old gid. Discard that OLD projection;
        # the new one still must match the exact scope, demand and expected gid.
        self.day_changed()
        self.chosen=set(self.redo_targets)
        self.controls()

    def auto_profiles(self):
        heads=[r['head'] for r in self.visible_records() if service.key(r['head']) in self.chosen]
        self.open_profiles(heads)

    def open_profiles(self, heads):
        from jst_auto_order_ui import notify,profiles
        if self.worker or self.reviewing:return
        self.reviewing=True;self.controls()
        try:notify(self,lambda:profiles(self,self.host,heads))
        finally:
            self.reviewing=False
            self.resume_results()

    def shutdown(self):
        self.closing=True
        self.updates.visible(False)
        self.reader.shutdown()
