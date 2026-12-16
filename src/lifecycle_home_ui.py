"""Order tracking projects current warehouse progress from saved facts."""
from datetime import date,timedelta
from PySide6.QtCore import Qt,QSignalBlocker,QTimer
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLineEdit,QComboBox,QTableWidget,QTableWidgetItem,QProgressBar,QMessageBox,QTabWidget,QDialog
from ui_controls import button,label
from history_tasks import HistoryReader
import work_repository as wr
import order_lifecycle as service
import daily_batch
from lifecycle_ui import LifecycleDialog,import_document,import_group,export_selected,warn,review_again
from lifecycle_io import TITLES
from lifecycle_rules import JST_ORDER

class LifecycleWidget(QWidget):
    STAGES={'return':'回传处理','operations':'运营签发','jst':'聚水潭导入单','payment':'付款核对','receipt':'收货核对'}
    def __init__(self,host,stage=None,scope=None,*,parent=None,desk=None,history=False):
        super().__init__(host if parent is None else parent);self.host=host;self.stage=stage;self.fixed_scope=scope;self.records=[];self.page=0;self.checked={}
        self.desk = desk
        self.view = 'history' if history else stage
        self.reader = desk.reader if desk is not None else HistoryReader(host.work_repository.path,host.repository.folder/'lifecycle_index.sqlite3',self)
        self.needs_query = True
        self.initial_selection = False
        self.strict_scope = False
        self.matched_keys = set()
        self.selection_refs = set()
        self.choice_epoch = 0
        changed=getattr(getattr(host,'aoxiang_workflows',None),'purchase_links_changed',None)
        if changed is not None:changed.connect(self.refresh_purchase_progress)
        v=QVBoxLayout(self);v.setContentsMargins(0,0,0,0);v.addWidget(label(self.STAGES.get(stage,'日批次总览 · 看进度，进入对应环节处理'),'section'));filters=QHBoxLayout();self.start=QLineEdit(wr.today());self.end=QLineEdit(wr.today())
        for e in (self.start,self.end):e.setMaximumWidth(120);e.setPlaceholderText('YYYY-MM-DD')
        filters.addWidget(label('业务日期'));filters.addWidget(self.start);filters.addWidget(label('至'));filters.addWidget(self.end);self.search=QLineEdit();self.search.setPlaceholderText('门店 / 仓 / 补货单号 / 聚水潭内部订单号 / 翱象采购单号');self.search.setClearButtonEnabled(True);filters.addWidget(self.search,1);filters.addWidget(button('查询',self.query));filters.addWidget(button('全部未完成（不限日期）',self.all_pending));v.addLayout(filters)
        self.status=QComboBox();self.status.addItems((['待生成','已生成','本环节全部'] if stage=='jst' else ['待处理','本环节全部']) if stage else ['全部记录','全部未完成',*daily_batch.STATUSES,*daily_batch.PURCHASE_STATUSES])
        if stage == 'payment':
            self.status.addItems((*daily_batch.PURCHASE_STATUSES,daily_batch.PURCHASE_FILTER))
        self.warehouse_filter=QComboBox();self.warehouse_filter.addItems(['全部仓','河北仓','山东仓'])
        self.order_kind=QComboBox()
        for title,key in (('补货单','normal_model'),('物料单','material'),('全部类型','all'),('政策订单','policy'),('新店开业','opening')):
            self.order_kind.addItem(title,key)
        if scope and any(h.get('kind')=='material' for h in scope):
            self.order_kind.setCurrentIndex(1 if all(h.get('kind')=='material' for h in scope) else 2)
        row=QHBoxLayout()
        for combo in (self.status,self.warehouse_filter):
            row.addWidget(combo);combo.currentIndexChanged.connect(self.query)
        row.addWidget(self.order_kind)
        self.order_kind.currentIndexChanged.connect(self.order_kind_changed)
        self.generation_filter=None
        if stage=='payment':
            self.generation_filter=QComboBox()
            self.generation_filter.addItem('全部生成状态',None)
            for value,title in daily_batch.GENERATION_FILTERS.items():
                self.generation_filter.addItem(title,value)
            self.generation_filter.setToolTip('按仓单是否有当前聚水潭导入单分组。依据已变化的生成单仍会显示原有待核提示。')
            self.generation_filter.currentIndexChanged.connect(self.query)
            row.addWidget(self.generation_filter)
        row.addWidget(label('按日期查看进度。库存分配按所选批次处理。','muted'),1)
        v.addLayout(row);self.search.returnPressed.connect(self.query)
        self.cards={};row=QHBoxLayout()
        for title in daily_batch.STATUSES:
            key={'待回传':'return','待运营签发':'operations','待付款':'payment','待收货':'receipt'}.get(title)
            b=button(title+'\n—',lambda checked=False,s=title,k=key:self.open_stage(k) if k else self.status.setCurrentText(s));self.cards[title]=b;row.addWidget(b)
            # Before addLayout the buttons have no parent. Showing one here
            # would create a native top-level window for every status.
            if stage is not None:
                b.hide()
        v.addLayout(row);self.bar=QProgressBar();self.bar.setMaximumHeight(14);v.addWidget(self.bar);self.note=label('待查询','muted')
        self.excluded_records=[];self.excluded_btn=button('查看未显示订单（0）',self.show_excluded_orders);self.excluded_btn.setEnabled(False)
        self.excluded_btn.setToolTip('查看被当前筛选排除的有效仓单及全部原因；其他页的符合筛选订单请翻页查看。')
        row=QHBoxLayout();row.addWidget(self.note,1);row.addWidget(self.excluded_btn);v.addLayout(row)
        columns=['勾选','单据详情','下一步','业务日期','门店','仓','补货单号','当前进度','门店回传','运营签发','门店付款','实际收货','资料提示']
        if stage is None:columns[7:7]=['聚水潭内部订单号','翱象采购单号','收货状态']
        columns.append('订单类型')
        self.table=QTableWidget();self.table.setColumnCount(len(columns));self.table.setHorizontalHeaderLabels(columns);self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);self.table.itemChanged.connect(self.check);v.addWidget(self.table,1)
        if stage:
            for column in (8,9,10,11):self.table.setColumnHidden(column,True)
        row=QHBoxLayout();row.addWidget(button('勾选本页',lambda:self.select_page(True)))
        self.purchase_scope = None
        self.purchase_count = 0
        self.purchase_selection_btn = None
        if stage == 'payment':
            self.purchase_selection_btn = button('勾选筛选结果', self.select_purchases)
            self.purchase_selection_btn.setToolTip('跨所有分页勾选当前筛选中可生成采购预览的仓单。')
            row.addWidget(self.purchase_selection_btn)
        row.addWidget(button('清空勾选',lambda:self.select_page(False)));row.addWidget(button('上一页',lambda:self.turn(-1)));row.addWidget(button('下一页',lambda:self.turn(1)));self.selected_label=label('');row.addWidget(self.selected_label);v.addLayout(row)
        from lifecycle_comparison_ui import open_export
        row=QHBoxLayout();row.addWidget(label('生命周期对比'))
        self.order_compare_btn=button('导出订单级对比',lambda:open_export(self,'order'));row.addWidget(self.order_compare_btn)
        self.store_compare_btn=button('导出门店级对比',lambda:open_export(self,'store'));row.addWidget(self.store_compare_btn)
        self.export_btn=button('导出勾选单商品级明细',self.export);row.addWidget(self.export_btn);v.addLayout(row)
        self.actions=QTabWidget();self.primary_actions=[]
        if stage is None:
            from order_migration_ui import open_migration
            v.addWidget(button('完整订单迁移／导入与参数导出（全部本地资料）',lambda:open_migration(self,host)))
            row=QHBoxLayout()
            row.addWidget(button('聚水潭导入单',lambda:self.open_stage('jst')))
            row.addWidget(button('批次作业日志',self.logs));row.addWidget(button('导出勾选签发单',self.export_signed));row.addWidget(button('批量导入混合环节单据',lambda:self.import_stage(None)));v.addLayout(row)
            from data_maintenance_ui import remove
            maintenance=QWidget();layout=QHBoxLayout(maintenance);layout.addWidget(label('永久删除包含关联数据，请先勾选并核对范围。','muted'));layout.addWidget(button('彻底删除勾选订单',lambda:remove(self,self.host,self.action_heads())));maintenance.hide()
            row.addWidget(button('订单维护',lambda:maintenance.setVisible(not maintenance.isVisible())));v.addWidget(maintenance)
            self.actions.hide()
            v.addWidget(label('点击上方待办数量进入对应环节。勾选后带入所选订单，未勾选时沿用日期、仓和搜索条件。','muted'))
        else:
            row=QHBoxLayout()
            def primary(title,fn):
                b=button(title,fn,True);self.primary_actions.append(b);row.addWidget(b)
            if stage=='jst':
                from jst_ui import generate,export_orders,cancel_orders,detail
                primary('生成勾选聚水潭订单',lambda:self.jst_action(generate))
                row.addWidget(button('重试勾选未完成生成',self.retry_generation))
                row.addWidget(button('导出勾选聚水潭订单',lambda:self.jst_action(export_orders)))
                v.addLayout(row);secondary=QHBoxLayout();secondary.addWidget(button('查看分配依据',lambda:self.jst_action(detail)));secondary.addWidget(button('批次作业日志',self.logs));v.addLayout(secondary)
                maintenance=QWidget();m=QHBoxLayout(maintenance);m.addWidget(button('撤销未下单生成单',lambda:self.jst_action(cancel_orders)));maintenance.hide()
                b=button('展开更正与撤销',lambda:maintenance.setVisible(not maintenance.isVisible()));v.addWidget(b);v.addWidget(maintenance)
            else:
                primary('导入'+TITLES[stage],lambda:self.import_stage(stage))
                row.addWidget(button('导出'+TITLES[stage],lambda:export_selected(self,self.host,self.action_heads(),stage)))
                if stage=='payment':row.addWidget(button('使用聚水潭导入单作为付款来源',self.review_payment))
                if stage=='payment':row.addWidget(button('核对聚水潭付款资料',self.review_platform_payment))
                if stage=='payment':row.addWidget(button('原单取消付款重核',self.review_cancelled_payment))
                if stage=='payment':row.addWidget(button('勾选单批量生成翱象采购预览',lambda:self.aoxiang_prepare()))
                if stage=='receipt':row.addWidget(button('勾选单批量同步翱象收货',self.aoxiang_receipts))
                if stage=='return':row.addWidget(button('导出原签发单',self.export_signed))
                if stage in ('return','operations'):
                    from operations_ui import adopt,forward
                    row.addWidget(button('采用回传并运营签发',lambda:adopt(self,self.host,self.action_heads())))
                    if stage=='operations':row.addWidget(button('分配并准备付款',lambda:forward(self,self.host,self.action_heads())))
                if stage in ('return','operations','payment'):row.addWidget(button('聚水潭导入单',lambda:self.open_stage('jst')))
                v.addLayout(row)
            self.actions.hide();v.addWidget(label('本页只处理'+self.STAGES[stage]+'。已完成后可切换“本环节全部”查看或更正；进入下一环节继续沿用当前范围。','muted'))
        self.empty_actions=QWidget();er=QHBoxLayout(self.empty_actions)
        er.addWidget(button('清空日期与筛选',self.clear_filters))
        if stage:er.addWidget(button('查看本环节全部',lambda:self.status.setCurrentText('本环节全部')))
        er.addStretch();self.empty_actions.hide();v.insertWidget(5,self.empty_actions)
        self.selection_label();self.setAcceptDrops(True)
        actions=QHBoxLayout();self.recovery_btn=button('恢复并继续原操作',self.recover_operation);actions.addWidget(self.recovery_btn)
        if self.stage in TITLES:actions.addWidget(button('手动更正勾选单',self.correct_stage))
        v.addLayout(actions)
        if desk is not None:
            from fulfillment_layout import OrderLayout
            self.layout_bridge = OrderLayout(self, desk)
        else:
            from joined_orders import bind
            bind(self,v)
        self.joined_read_id=0

    def set_dates(self, start, end, *, history=False):
        self.start.setText(start)
        self.end.setText(end)
        if history:
            with QSignalBlocker(self.status):
                self.status.setCurrentText('本环节全部' if self.stage else '全部记录')
        self.query(reuse=True)

    def latest_day(self):
        from contextlib import closing
        with closing(wr.read_connection(self.host.work_repository.path)) as db:
            seen = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='normal_orders'").fetchone()
            day = db.execute('SELECT MAX(day) FROM normal_orders').fetchone()[0] if seen else None
        self.set_dates(day or wr.today(), day or wr.today())

    def release_scope(self):
        if self.desk and self.layout_bridge.signed_batch:
            self.layout_bridge.use_signed_batch(False)
            if self.desk.current is self:
                self.desk.mark_stage(None)
        self.strict_scope = False
        self.fixed_scope = None
        self.checked.clear()
        self.initial_selection = False
        self.query(reuse=True)

    def current_filter(self):
        scope = self.layout_bridge.group_key()
        request = {'_fulfillment': True, 'fulfillment_group': scope, 'fulfillment_view': self.view,
                   'fulfillment_today': wr.today(), 'fulfillment_sort': self.layout_bridge.sort.currentData()}
        if self.stage == 'payment' and scope == 'preview':
            request['stage_filter'] = daily_batch.PURCHASE_FILTER
        return request

    def show_selection(self, outside=False):
        from readable_ui import details
        heads = [h for h in self.checked.values() if not outside or (h['oid'], h['warehouse']) not in self.matched_keys]
        name = '筛选范围外的已勾选仓单' if outside else '已勾选仓单'
        details(self, name, ['补货单号', '门店', '仓', '业务日期', '当前进度'],
                [[h[k] for k in ('number', 'name', 'warehouse', 'day', 'status')] for h in heads],
                f'共 {len(heads)} 张，按仓单身份保留选择。')

    def select_filtered(self):
        if not getattr(self, 'applied_request', None) or not self.count or not self.table.isEnabled():
            return
        if self.applied_request.get('stage_filter') == daily_batch.PURCHASE_FILTER:
            self.select_purchases()
            return
        request = dict(self.applied_request)
        epoch = self.choice_epoch
        self.layout_bridge.select_all.setEnabled(False)

        def finished(data):
            if self.choice_epoch != epoch:
                self.selection_label()
                return
            if request != self.applied_request or {tuple(r) for r in data['selection_refs']} != self.selection_refs:
                self.note.setText('筛选仓单或版本已变化，请刷新后重新勾选。')
                self.layout_bridge.show_message(self.note.text())
            else:
                self.checked.update((service.key(head), head) for head in data['records'])
                with QSignalBlocker(self.table):
                    for row in range(self.table.rowCount()):
                        self.table.item(row, 0).setCheckState(Qt.CheckState.Checked)
            self.selection_label()

        def failed(message):
            self.note.setText('无法勾选筛选结果 · ' + message)
            self.layout_bridge.show_message(self.note.text())
            self.selection_label()

        self.reader.request({**request, '_fulfillment_selection': True, '_reuse_tracking_query': True}, finished, failed)

    def action_heads(self):
        if not self.table.isEnabled():
            return []
        from order_keys import execution_reference
        return [h for h in self.checked.values() if (h['oid'],h['warehouse']) in self.matched_keys
                and execution_reference(h) in self.selection_refs]

    def input_scope(self):
        if self.checked:
            return self.action_heads()
        return self.fixed_scope

    def correct_stage(self):
        selected=self.action_heads()
        if len(selected)!=1:
            QMessageBox.information(self,'手动更正','请勾选一张仓单。')
            return
        from order_amendments_ui import open_editor
        if receipt := open_editor(self,self.host,selected[0],self.stage):
            self.imported(receipt)

    def adjust_operations(self):
        checked = self.action_heads()
        focused = self.layout_bridge.head if self.desk is not None else None
        if self.checked and not checked or len(checked) > 1 or not (checked or focused):
            QMessageBox.information(self, '调整运营需求', '请只选择当前环节的一张仓单。')
            return
        from order_amendments_ui import open_editor
        open_editor(self, self.host, checked[0] if checked else focused, 'operations', on_saved=self.imported)

    def recover_operation(self, *, heads=None):
        from lifecycle_recovery_ui import show
        exact_scope = heads if heads is not None else self.input_scope()
        receipt = show(self,self.host,exact_scope,self.stage if self.stage!='jst' else None)
        self.offer_payment_preview(receipt)
        self.query(keep_page=True)

    def clear_filters(self):
        blockers=[QSignalBlocker(x) for x in (self.search,self.warehouse_filter)]
        self.start.clear();self.end.clear();self.search.clear();self.warehouse_filter.setCurrentIndex(0)
        if self.generation_filter is not None:
            blockers.append(QSignalBlocker(self.generation_filter))
            self.generation_filter.setCurrentIndex(0)
        del blockers
        if self.joined.plan:self.joined.clear()
        else:self.query()
    def import_stage(self,stage):
        if self.checked and not self.action_heads():
            self.note.setText('勾选都在筛选外，请先核对操作范围。');return
        from lifecycle_batch_ui import import_batch
        import_batch(self,self.host,stage,scope=self.input_scope(),
                     guided=self.desk is not None and stage in ('return', 'operations'),on_saved=self.imported)
    def review_payment(self):
        from jst_ui import payment
        heads=self.action_heads()
        if len(heads)!=1:QMessageBox.information(self,'选择一张付款草稿','请勾选一张订单核对实际付款；多张实际付款单可使用批量导入。');return
        self.offer_payment_preview(payment(self,self.host,heads[0]))
        self.query(keep_page=True)
    def review_platform_payment(self):
        heads = self.action_heads()
        if len(heads)==1 and heads[0].get('cancelled_payment_hold') and heads[0].get('next')=='payment':
            self._review_cancelled_payment(heads[0]);return
        self._review_platform_payment(heads)

    def review_cancelled_payment(self):
        heads = self.action_heads()
        if len(heads) != 1:
            QMessageBox.information(self,'选择原仓单','请勾选一张原单或付款待重核的仓单。')
            return
        self._review_cancelled_payment(heads[0])

    def _review_cancelled_payment(self, head):
        from contextlib import closing
        from jst_auto_order_store import read as original_record
        from jst_auto_order_ui import open_background_orders
        from jst_cancellation import read as cancelled_case
        from jst_cancellation_ui import review
        from payment_evidence import same_head
        try:
            with closing(wr.read_connection(self.host.work_repository.path, timeout=.15)) as db:
                db.execute('BEGIN')
                case = cancelled_case(db, head)
                if case and case.get('legacy'):
                    original = original_record(db, case['online'])
                    if not original or not same_head(head, original['payload']['head']):
                        raise wr.Conflict('原任务身份需复核。请在单据历史按原线上单号查询。')
        except Exception as error:
            warn(self, error)
            return
        if case and case.get('legacy'):
            open_background_orders(self, self.host, (case['online'],))
            return
        if review(self,self.host,head):
            self.query(keep_page=True)

    def _review_platform_payment(self,heads):
        from jst_fulfillment_jobs import originals_for_scope
        from jst_fulfillment_ui import queue_payment_pull
        if not heads:QMessageBox.information(self,'选择付款核对范围','请勾选需要核对的原仓单。');return
        try:
            skipped=[]
            keys=originals_for_scope(self.host.work_repository.path,heads,blocked=skipped)
            if not keys:
                from interaction_ui import show_rows
                return show_rows(self,'所选原单均需先核对',['仓单','原因与下一步'],
                                 [[r['number'],r['message']] for r in skipped])
            queue_payment_pull(self,self.host,keys,on_saved=self.imported,skipped=skipped)
        except Exception as exc:warn(self,exc)
    def retry_generation(self):
        from business_ui import run
        import jst_tasks
        heads=self.action_heads()
        if not heads:QMessageBox.information(self,'请选择订单','先勾选需要重试的订单；已有生成单不会重新分配。');return
        try:
            run(self,jst_tasks.retry,(self.host.work_repository.path,heads),'记录生成重试')
            self.host.jst_generator.start();self.query(keep_page=True)
        except Exception as exc:warn(self,exc)
    def open_stage(self,stage,heads=None,use_selection=True):
        if stage is None:return
        scope = heads if heads is not None else (self.input_scope()) if use_selection else None
        if self.desk is not None:
            self.desk.switch(stage, source=self, heads=scope)
            self.host.tracking_tabs.setCurrentIndex(0)
            self.host.show_section(3)
            return
        d=StageDialog(self,stage,scope)
        previous=getattr(self.host,'_large_io_dialog',None)
        if stage=='jst':self.host._large_io_dialog=d
        try:d.exec()
        finally:
            if stage=='jst':self.host._large_io_dialog=previous
            d.deleteLater()
        self.query(keep_page=True)
        if self.host.closing:QTimer.singleShot(0,self.host.close)

    def order_kind_changed(self):
        self.checked.clear()
        self.query()
    def imported(self, receipt=None):
        if hasattr(self.host, 'home_tasks'):
            self.host.home_tasks.invalidate()
        self.host.status.setText('所选生命周期单据已保存；原签发未改变。')
        if hasattr(self.host,'jst_generator'):self.host.jst_generator.start()
        if receipt and self.desk is not None:
            from jst_ui import retire_automatic_previews
            changed = {(r['head']['oid'],r['head']['warehouse']) for r in receipt
                       if r.get('head') and r['stage'] in ('return','operations') and r.get('changed')}
            if changed:
                retire_automatic_previews(self.host.production_tasks,changed)
                for panel in self.desk.pages.values():
                    if isinstance(panel,LifecycleWidget) and getattr(panel,'layout_bridge',None):
                        panel.layout_bridge.clear_changed_handoff(changed)
            if count := sum(bool(r.get('no_demand')) for r in receipt):
                self.host.status.setText(f'已保存 · {count} 张仓单本轮无需求，无需新分配。原占用和已有款货仍按原单处理。')
            self.layout_bridge.set_handoff(receipt)
            paid = [row['payment_head'] for row in receipt if row.get('payment_head')]
            active = getattr(self.desk,'current',None)
            if paid and active is not self and isinstance(active, LifecycleWidget):
                active.layout_bridge.payment_saved(paid)
            revisions = [item for item in receipt if item['stage'] == 'operations' and item['changed']
                         and item.get('head') and not item.get('no_demand')]
            if revisions and not self.host.closing:
                from jst_ui import generate
                heads = [item['head'] for item in revisions]
                versions = tuple((item['head']['oid'], item['head']['warehouse'], item['version']) for item in revisions)
                generate(self, self.host, heads, fresh=True, guided=True,
                         on_receipt=self.desk.get_page('jst').allocation_saved, automatic_versions=versions)
        self.offer_payment_preview(receipt)
        self.query(keep_page=True)

    def offer_payment_preview(self, receipt):
        if not receipt or self.host.closing:
            return
        from aoxiang_preview_scope import payment_heads
        from aoxiang_workflow_ui import prepare_selected
        heads = payment_heads(receipt)
        if heads:
            prepare_selected(self, self.host, heads, saved=True, guided=self.desk is not None)
    def jst_action(self,fn):
        heads=sorted(self.action_heads(),key=lambda h:h['list_position'])
        if not heads:QMessageBox.information(self,'请选择订单','请先勾选要操作的店仓订单。');return
        visible={service.key(h) for h in self.records};hidden=sum(service.key(h) not in visible for h in heads)
        if hidden:
            from interaction_ui import confirm
            if not confirm(self,'确认所选范围',f'共{len(heads)}单，其中{hidden}单不在当前页，是否仍操作全部所选？'):return
        fn(self,self.host,heads);self.query(keep_page=True)
    def logs(self):
        from jst_ui import Logs
        d=Logs(self,self.host,self.start.text().strip(),self.end.text().strip());d.exec();d.deleteLater()
    def logs_for(self, head):
        from jst_ui import Logs
        dialog = Logs(self, self.host, head['day'], head['day'], search=head['number'])
        dialog.exec()
        dialog.deleteLater()
    def dragEnterEvent(self,event):
        from pathlib import Path
        urls=event.mimeData().urls()
        if urls and all(u.isLocalFile() and Path(u.toLocalFile()).suffix.lower()=='.xlsx' for u in urls):event.acceptProposedAction()
    def dropEvent(self,event):
        from lifecycle_batch_ui import import_batch
        if self.stage=='jst':QMessageBox.information(self,'更新仓资料','先点“生成勾选聚水潭订单”，在分配窗口选择仓后拖入对应资料，避免混淆仓。');return
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        scope = self.input_scope()
        if self.checked and not scope:return
        if self.desk is not None:
            import_batch(self,self.host,self.stage,scope=scope,paths=paths,on_saved=self.imported,
                         guided=self.stage in ('return','operations'))
        elif receipt := import_batch(self,self.host,self.stage,scope=scope,paths=paths):
            self.imported(receipt)
        event.acceptProposedAction()
    def export_signed(self):
        from business_ui import run
        from interaction_ui import confirm
        import lifecycle_batch,export_locations
        heads=self.action_heads()
        if not heads:QMessageBox.information(self,'请选择订单','先勾选要导出的订单。');return
        folder=export_locations.initial_directory(self)
        if not confirm(self,'导出签发单','按所选仓单及原修订导出。符合条件的原件直接复用，遇同名业务文件另存。\n'+'\n'.join(h['number'] for h in heads)+'\n导出位置：'+folder):return
        try:
            files=run(self,lifecycle_batch.export_signed,(self.host.work_repository.path,heads,folder),'导出签发单')
            from readable_ui import file_results
            file_results(self,files,'签发单已导出')
        except Exception as exc:warn(self,exc)
    def refresh_purchase_progress(self):
        if hasattr(self.host, 'home_tasks'):
            self.host.home_tasks.invalidate()
        if self.isVisible():
            self.query(keep_page=True)
        elif self.stage is None:
            self.host.tracking_stale=True

    def query(self,*_,keep_page=False,reuse=False):
        if self.host.closing:
            return
        if self.desk is not None and getattr(self.desk, 'pages', {}).get(self.desk.stage) is not self:
            self.needs_query = True
            return
        self.needs_query = False
        if not keep_page:
            self.page = 0
        self.purchase_scope = None
        self.purchase_count = 0
        self.excluded_records=[];self.excluded_btn.setText('查看未显示订单（0）');self.excluded_btn.setEnabled(False)
        self.selection_label();self.bar.show();self.table.setEnabled(False);self.export_btn.setEnabled(False);self.bar.setRange(0,0);self.note.setText('正在查询单据进度…可继续使用工作页。')
        self.order_compare_btn.setEnabled(False);self.store_compare_btn.setEnabled(False)
        request={'kind':'daily_batch','from':self.start.text().strip(),'to':self.end.text().strip(),'search':self.search.text().strip(),'status':'' if self.stage or self.status.currentIndex()==0 else self.status.currentText(),'stage_view':self.stage,'stage_filter':self.status.currentText() if self.stage else None,'scope':[[h['oid'],h['warehouse']] for h in self.fixed_scope] if self.fixed_scope is not None else None,'warehouse':'' if self.warehouse_filter.currentIndex()==0 else self.warehouse_filter.currentText(),'page':self.page,'explain_filters':True,'platform_tracking':True}
        request['order_kind']=self.order_kind.currentData()
        if self.joined.plan:
            from joined_filter import pack
            request.update(_joined_filter=pack(self.joined.plan.tree),_joined_day=wr.today())
        from order_keys import execution_reference
        if self.fixed_scope is not None:
            refs = [execution_reference(h) for h in self.fixed_scope]
            if self.strict_scope:
                request['scope_refs'] = refs
            if self.initial_selection:
                request['initial_scope_refs'] = refs
        request['_reuse_tracking_query'] = reuse
        if self.generation_filter is not None:
            request['jst_generation']=self.generation_filter.currentData()
        if self.checked:
            request['_fulfillment_chosen'] = list(self.checked.values())
        if self.desk is not None:
            request.update(self.current_filter())
            self.layout_bridge.select_all.setEnabled(False)
            self.layout_bridge.reading()
        self.joined_read_id+=1
        serial=self.joined_read_id
        def current():
            return serial==self.joined_read_id and (self.desk is None or self.desk.pages.get(self.desk.stage) is self)
        self.reader.request(request,lambda data,r=request:self.query_ready(data,r) if current() else None,
                            lambda message:self.failed(message) if current() else None,
                            lambda value:self.progress(value) if current() else None)
    def query_ready(self,data,request):
        if getattr(self, 'align_payment_entry', False):
            self.align_payment_entry = False
            counts = data.get('fulfillment', {}).get('counts', {})
            if not data.get('matched_keys') and counts.get('pending'):
                group = 'confirmation' if counts.get('confirmation') == counts['pending'] else 'pending'
                with QSignalBlocker(self.status):
                    self.status.setCurrentIndex(self.layout_bridge.query_bar.default_status())
                self.layout_bridge.choose_group(group)
                self.query(reuse=True)
                return
        self.applied_request = {k: v for k, v in request.items() if k not in ('_reuse_tracking_query', '_fulfillment_chosen')}
        if data.get('tracking_metrics'):
            from performance_log import tracking_query
            tracking_query(data['tracking_metrics'])
        from joined_orders import complete
        complete(self,data)
        self.ready(data)
    def progress(self,p):
        if p.get('tracking_settling') and self.desk is not None:
            self.layout_bridge.settling()
            return
        self.bar.setRange(0,max(1,p['total']))
        self.bar.setValue(p['done'])
        self.note.setText(f"读取归档 {p['done']} / {p['total']}")
    def ready(self,data):
        self.purchase_scope = data.get('purchase_scope')
        self.purchase_count = data['count'] if 'purchase_scope' in data else 0
        invalid = [tuple(key) for key in data.get('invalid_selection', ())]
        if self.purchase_scope is not None:
            active = {service.key(h): h['preview_payment'] for h in self.purchase_scope}
            invalid.extend(key for key, h in self.checked.items()
                           if key in active and active[key] != h.get('preview_payment'))
        # Refresh both visible and off-page statuses, but never take a new
        # execution basis (or silently adopt a new payment for a preview).
        from order_keys import execution_reference
        for row in data.get('selected_rows', data['records']):
            key = service.key(row)
            prior = self.checked.get(key)
            if not prior:
                continue
            old = execution_reference(prior)
            new = execution_reference(row)
            legacy = len(old) == 5 and old == new[:5]
            if (not legacy and old != new or
                    prior.get('visibility_token', 0) != row.get('visibility_token', 0) or
                    self.stage == 'payment' and ('gid' in prior and prior['gid'] != row.get('gid') or
                    prior.get('preview_payment') and prior['preview_payment'] != row.get('preview_payment'))):
                invalid.append(key)
            else:
                self.checked[key] = row
        invalid = list(dict.fromkeys(invalid))
        for key in invalid:self.checked.pop(key,None)
        self.records=data['records'];self.page=data['page'];self.count=data['count'];self.bar.hide();self.table.setEnabled(True)
        self.matched_keys = {tuple(x) for x in data.get('matched_keys', ())}
        self.selection_refs = {tuple(x) for x in data.get('selection_refs', ())}
        if self.desk is not None:
            if self.initial_selection:
                self.checked = {service.key(h): h for h in data.get('initial_heads', ())}
                self.initial_selection = False
        self.excluded_records=data.get('filter_explanation',{}).get('excluded',[])
        self.excluded_btn.setText(f'查看未显示订单（{len(self.excluded_records)}）');self.excluded_btn.setEnabled(bool(self.excluded_records))
        self.note.setText(f"日期/关键词范围 {data['scope']} 单 · 符合当前筛选 {data['count']} 单 · 本页显示 {len(self.records)} 单 · 第 {self.page+1}/{max(1,(data['count']+49)//50)} 页；每页50单。")
        if invalid:self.note.setText(self.note.text()+f'；已移除{len(invalid)}条失效勾选，请重新核对选择。')
        self.empty_actions.setVisible(not data['count'])
        if not data['count']:
            from business_flow import empty_message
            self.note.setText(self.note.text()+'\n'+empty_message(self.stage,getattr(self,'applied_request',{}),data))
        for k,b in self.cards.items():
            count=data['counts'][k]
            if k=='待付款':
                count+=sum(data['counts'].get(state,0) for state in daily_batch.PURCHASE_STATUSES)
            b.setText(('付款 / 采购' if k=='待付款' else k)+'\n'+str(count))
        if self.desk is not None:
            self.layout_bridge.render(data)
            if invalid:
                self.layout_bridge.show_message(f'已移除 {len(invalid)} 张状态或版本变化的勾选仓单。')
            self.selection_label()
            return
        blocker=QSignalBlocker(self.table);self.table.setRowCount(len(self.records))
        for i,h in enumerate(self.records):
            c=QTableWidgetItem();c.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable);c.setCheckState(Qt.CheckState.Checked if service.key(h) in self.checked else Qt.CheckState.Unchecked);self.table.setItem(i,0,c)
            notices=[h['note']] if h.get('note') else []
            tracking=h.get('platform_tracking',{})
            shipment=h.get('shipment') or {}
            payment_version=tracking.get('payment_basis',(None,None))[0]
            show_payment=h['status'] in daily_batch.PURCHASE_STATUSES or (self.stage=='receipt' and h['next']=='receipt')
            if show_payment and h['health'].get('payment') and payment_version is not None:
                payment_label='已锁定付款' if shipment.get('payment_lock') else '已确认付款'
                notices.append(f'{payment_label} V{payment_version:03d}')
            platform=h.get('platform_purchase')
            if platform:notices.append('翱象 '+platform['orderId']+'：'+platform['status']+'（观察 '+platform.get('observedAt','未知')+'）'+('；作废后实收待处理' if platform.get('receipt_state')=='VOIDED_REVIEW' else ''))
            receipt_review=bool((platform or {}).get('payment_review'))
            if receipt_review:notices.append('付款金额已更正，原采购实收待人工核对')
            if h.get('locked'):
                originals=tracking.get('jst_numbers',[])
                notices.append('聚水潭原单 '+originals[0] if len(originals)==1 else '仓单已锁定，聚水潭原单关联待核')
            if h.get('generation_summary'):notices.append('聚水潭生成 '+h['generation_summary']['amount']+' 元')
            if h.get('generation_task') and self.stage!='receipt':notices.append(h['generation_task']['message'])
            if h['legacy_incomplete']:notices.append('已有旧回传资料，请导入完整确认单')
            if h['old_revision']:notices.append('旧签发修订另有下游资料，未转移至本修订')
            if h['warehouse']=='旧版未标仓':notices.append('仓归属待核，不能自动关联')
            values=[h['day'],h['name']+'（'+h['store']+'）',h['warehouse'],h['number'],h['status'],*[('已导入' if h['present'].get(s) else '启用前未留存' if s=='operations' and h.get('flow_version',1)==1 else '未导入') for s in service.ALL_STAGES],'；'.join(notices)]
            if self.stage is None:
                values[4:4]=['、'.join(tracking.get('jst_numbers',[])) or '未提供',
                             '、'.join(tracking.get('ax_numbers',[])) or ('待绑定' if tracking.get('await_binding') else '未关联'),
                             '待人工核对' if receipt_review else tracking.get('receipt_status','未记录收货')]
            values.append({'material':'物料单','policy':'政策订单','opening':'新店开业'}.get(h.get('kind'),'补货单'))
            for j,x in enumerate(values,3):self.table.setItem(i,j,QTableWidgetItem(str(x)))
            self.table.item(i,self.table.columnCount()-2).setToolTip(values[-2])
            if self.stage is None:
                self.table.item(i,7).setToolTip(self.table.item(i,7).text()+' · '+tracking.get('jst_source','未提供'))
                self.table.item(i,8).setToolTip(self.table.item(i,8).text())
                receipt=button(values[6],lambda checked=False,r=h:self.open_receipt_record(r))
                receipt.setToolTip('点击查看正式实收或最近收货状态'+('\n'+tracking['detail'] if tracking.get('detail') else ''))
                self.table.setCellWidget(i,9,receipt)
            self.table.setCellWidget(i,1,button('查看订单详情',lambda checked=False,r=h:self.open_comparison(r)))
            s=h['next'];recheck=s and h['present'].get(s)
            title='生成聚水潭订单' if s=='jst_generate' else '核对付款草稿' if s=='jst_payment' else ('重新核对' if recheck else '导入')+TITLES[s] if s in TITLES else '无后续待办'
            if self.stage:
                applicable=s in ({'jst_generate'} if self.stage=='jst' else {'payment','jst_payment'} if self.stage=='payment' else {self.stage})
                if not applicable:title='本环节已处理'
                elif self.stage=='payment' and s=='payment':
                    if shipment.get('online') and h['health'].get('payment'):title='刷新聚水潭原单'
                    elif h['health'].get(JST_ORDER):title='核对聚水潭付款资料'
                if self.stage=='receipt' and receipt_review:title,applicable='待人工核对 · 打开原采购',True
            else:
                applicable=s is not None
                if s:title='进入'+self.STAGES[{'jst_generate':'jst','jst_payment':'payment'}.get(s,s)]
            if applicable and h['status'] in daily_batch.PURCHASE_STATUSES:
                title='核对翱象采购'
            b=button(title,lambda checked=False,r=h:self.next(r));b.setEnabled(applicable and h['warehouse']!='旧版未标仓');self.table.setCellWidget(i,2,b)
        del blocker
        widths=[45,110,165,100,185,70,250,155,100,100,100,100,260]
        if self.stage is None:widths[7:7]=[170,175,145]
        widths.append(92)
        for i,width in enumerate(widths):self.table.setColumnWidth(i,width)
        self.selection_label()
    def show_excluded_orders(self):
        if not self.excluded_records:return
        from readable_ui import details
        rows=[[r[k] for k in ('number','store','name','warehouse','status')]+['\n'.join(r['reasons'])] for r in self.excluded_records]
        details(self,'未显示订单与原因',['补货单号','门店编码','门店名称','仓','当前进度','全部未显示原因'],rows,
                '以下为当前日期/关键词范围内，被限定范围、环节、仓、锁或进度筛选排除的有效仓单。同一单可有多个原因；符合筛选的其他页订单请翻页查看。')
    def failed(self,message):
        if self.joined.session.pending is not None or self.joined.plan:
            self.joined.fail(message)
            self.bar.hide()
            if self.records:
                self.table.setEnabled(False)
                self.export_btn.setEnabled(False)
                self.note.setText('条件未应用，保留上次结果 · 请重新查询。')
                if self.desk is not None:
                    self.layout_bridge.show_message(self.note.text())
                    self.layout_bridge.select_all.setEnabled(False)
                    self.layout_bridge.page_summary.update_text('上次查询结果 · 当前只读')
                return
        self.purchase_scope = None
        self.purchase_count = 0
        if self.purchase_selection_btn is not None:
            self.purchase_selection_btn.setEnabled(False)
        self.excluded_records=[];self.excluded_btn.setText('查看未显示订单（0）');self.excluded_btn.setEnabled(False)
        self.records=[];self.table.setRowCount(0);self.bar.setRange(0,1);self.bar.setValue(0);self.note.setText('查询失败：'+message+'；可重新查询');self.table.setEnabled(True);self.applied_request=None;self.order_compare_btn.setEnabled(False);self.store_compare_btn.setEnabled(False)
        if self.desk is not None:
            self.matched_keys.clear()
            self.layout_bridge.select_all.setEnabled(False)
            self.layout_bridge.failed(message)
    def check(self,item):
        if item.column()!=0 or item.row()>=len(self.records):return
        h=self.records[item.row()]
        self.choice_epoch += 1
        if item.checkState()==Qt.CheckState.Checked:self.checked[service.key(h)]=h
        else:self.checked.pop(service.key(h),None)
        self.selection_label()
    def selection_label(self):
        count = len(self.action_heads())
        text = f'已勾选 {len(self.checked)} 单'
        if count < len(self.checked):
            text += f'（筛选外或依据已变 {len(self.checked)-count} 单，本次仅办 {count} 单）'
        if self.desk is not None and hasattr(self, 'layout_bridge'):
            self.layout_bridge.select_all.setEnabled(bool(self.matched_keys) and self.table.isEnabled())
            self.layout_bridge.selection_changed()
        self.selected_label.setText(text)
        self.export_btn.setEnabled(bool(self.action_heads()))
        enabled=bool(self.checked) or bool(getattr(self,'count',0) and getattr(self,'applied_request',None))
        self.order_compare_btn.setEnabled(enabled);self.store_compare_btn.setEnabled(enabled)
        if self.purchase_selection_btn is not None:
            self.purchase_selection_btn.setText(f'勾选筛选结果（{self.purchase_count} 单）')
            self.purchase_selection_btn.setEnabled(bool(self.purchase_count))

    def select_purchases(self):
        if not self.purchase_count or self.host.closing:
            return
        if self.purchase_scope is None:
            from aoxiang_preview_scope import MAX_ORDERS
            QMessageBox.information(self, '请选择本批仓单',
                                    f'当前筛选有 {self.purchase_count} 单，每批最多 {MAX_ORDERS} 单。请缩小范围或逐页选择。')
            return
        self.checked.update((service.key(head),head) for head in self.purchase_scope)
        blocker = QSignalBlocker(self.table)
        for i, head in enumerate(self.records):
            state = Qt.CheckState.Checked if service.key(head) in self.checked else Qt.CheckState.Unchecked
            self.table.item(i, 0).setCheckState(state)
        del blocker
        self.selection_label()

    def select_page(self,on):
        if on and self.desk is not None and not self.table.isEnabled():
            return
        if not on:
            self.checked.clear()
            self.initial_selection = False
            self.choice_epoch += 1
        with QSignalBlocker(self.table):
            for i, head in enumerate(self.records):
                if on:
                    self.checked[service.key(head)] = head
                self.table.item(i,0).setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        if on:
            self.choice_epoch += 1
        self.selection_label()
    def turn(self,n):self.page=max(0,self.page+n);self.query(keep_page=True,reuse=True)
    def all_pending(self):
        self.start.clear();self.end.clear();b=QSignalBlocker(self.status)
        if self.stage:
            self.status.setCurrentIndex(0)
        else:
            self.status.setCurrentText('全部未完成')
        if self.desk is not None:
            self.layout_bridge.choose_group('pending' if self.stage else 'unfinished')
        del b;self.query()
    def export(self):export_selected(self,self.host,sorted(self.action_heads(),key=lambda h:h['list_position']))
    def open_comparison(self, head, initial_tab='lifecycle'):
        if not self.table.isEnabled():
            return
        try:
            self.host.open_archive(head, initial_tab)
        except Exception as exc:
            warn(self, exc)
        finally:
            # Refresh the warehouse head and revalidate old checks before any further action.
            self.query(keep_page=True, reuse=False)
    def open_purchase_record(self, head):
        if head.get('purchase_history'):
            return self.aoxiang_prepare([head])
        from aoxiang_receipt_ui import open_receipts
        platform = head.get('platform_purchase') or {}
        if open_receipts(self, self.host, head, focus=platform.get('purchase_id')):
            self.query(keep_page=True)

    def open_receipt_record(self,head):
        tracking=head.get('platform_tracking',{})
        try:
            platform=head.get('platform_purchase') or {}
            if platform.get('payment_review'):
                from aoxiang_receipt_ui import open_receipts
                open_receipts(self,self.host,head,focus=platform['purchase_id'])
                self.query(keep_page=True)
                return
            if head['present'].get('receipt'):
                from lifecycle_ui import Document
                dialog=Document(self,self.host,head,'receipt');dialog.exec();dialog.deleteLater()
                return
            dialog=QMessageBox(QMessageBox.Icon.Information,'收货情况 · '+head['number'],
                               tracking.get('receipt_status','未记录收货'),QMessageBox.StandardButton.Close,self)
            if tracking.get('detail'):dialog.setInformativeText(tracking['detail'])
            action=(dialog.addButton('查看 / 同步翱象收货',QMessageBox.ButtonRole.ActionRole)
                    if tracking.get('ax_numbers') else None)
            dialog.exec()
            synchronize=action is not None and dialog.clickedButton() is action
            dialog.deleteLater()
            if synchronize:
                from aoxiang_receipt_ui import open_receipts
                if open_receipts(self,self.host,head):self.query(keep_page=True)
        except Exception as exc:warn(self,exc)
    def next(self,head):
        if self.stage=='receipt' and ((head.get('platform_purchase') or {}).get('payment_review')
                or head.get('next')=='receipt' and (head.get('platform_tracking') or {}).get('linked_purchase')):
            self.open_purchase_record(head);return
        s=head['next']
        if not s:return
        if s=='payment' and head.get('cancelled_payment_hold'):
            self._review_cancelled_payment(head);return
        if daily_batch.purchase_action(head):
            self.aoxiang_prepare([head]);return
        if self.desk is not None and s=='jst_generate' and head.get('kind','normal_model')=='normal_model':
            if head.get('status')=='原执行待核':
                self.desk.get_page('jst').open_tasks_for({(head['oid'],head['warehouse'])})
                return
            if head.get('status')=='待下单' and head.get('gid'):
                # "处理本单" always refers to the focused warehouse, even when
                # several are checked. Re-read this exact revision and allocation.
                self.desk.switch('jst',heads=[head],independent=True,strict=True,order_gid=head['gid'])
                return
        if not self.stage:self.open_stage({'jst_generate':'jst','jst_payment':'payment'}.get(s,s),[head]);return
        if s in ('jst_generate','jst_payment'):
            from jst_ui import generate,payment
            if s=='jst_generate':generate(self,self.host,[head],on_receipt=lambda _:self.query(keep_page=True))
            else:self.offer_payment_preview(payment(self,self.host,head))
            self.query(keep_page=True);return
        shipment=head.get('shipment') or {}
        if s=='payment' and shipment.get('online') and head['health'].get('payment'):
            if getattr(self.host,'production_tasks',None):
                self._review_platform_payment([head])
                return
            from business_ui import run
            from catalog_session_ui import manager
            from jst_fulfillment import run_order_payment
            try:
                result=run(self,run_order_payment,(self.host.work_repository.path,[shipment['online']],
                    manager(self.host).session),'刷新聚水潭原单')
                if result and result[0]['state']=='READY':self._review_platform_payment([head])
                elif result and result[0]['state']!='MATCHES_PAYMENT':warn(self,result[0]['message'])
                self.query(keep_page=True)
            except Exception as exc:warn(self,exc)
            return
        if s=='payment' and head['health'].get(JST_ORDER):
            self._review_platform_payment([head]);return
        result=review_again(self,self.host,head,s) if head['present'][s] else import_document(self,self.host,s,head)
        if result:
            self.offer_payment_preview(result)
            self.query(keep_page=True)
    def shutdown(self):
        if self.desk is None:
            self.reader.shutdown()

    def aoxiang_prepare(self,heads=None):
        from aoxiang_workflow_ui import prepare_selected
        selected=sorted(self.action_heads(),key=lambda h:h['list_position']) if heads is None else heads
        if heads is None and self.desk is not None:
            selected = [h for h in selected if daily_batch.purchase_action(h)]
        if len(selected)==1 and selected[0].get('purchase_history'):
            head=selected[0]
            previous=head['purchase_history']
            manager=self.host.aoxiang_workflows
            try:
                job=manager.store.get(previous['batch'])
                def same(item):
                    owner=item.get('head') or item.get('basis') or {}
                    binding=(item.get('result') or {}).get('binding') or {}
                    return (not item.get('source_deleted') and not item.get('rebuild_to')
                            and all(owner.get(k)==head.get(k) for k in ('oid','warehouse','store','number'))
                            and binding.get('orderId')==previous['order_id'])
                if job.get('kind')!='upload' or sum(same(i) for i in job['items'])!=1:
                    raise ValueError('原关联已变化，请刷新仓单再核对原采购。')
                manager.open_queue(job['id'])
            except Exception as exc:
                warn(self,exc)
            return
        prepare_selected(self,self.host,selected, guided=self.desk is not None)
        self.query(keep_page=True)

    def aoxiang_receipts(self):
        if not self.action_heads():QMessageBox.information(self,'先选择范围','请先勾选要同步的仓单。');return
        from aoxiang_workflow_ui import open_receipt_selection
        open_receipt_selection(self,self.host,sorted(self.action_heads(),key=lambda h:h['list_position']))


class StageDialog(QDialog):
    """Focused task workspace; overview state remains in its existing widget."""
    def __init__(self,overview,stage,scope=None,*,inherit_filters=True):
        super().__init__(overview);self.overview=overview;self.stage=stage;self._completed=False;self.setWindowTitle(LifecycleWidget.STAGES[stage]+' · 环节工作页');self.resize(1360,850)
        v=QVBoxLayout(self);v.addWidget(button('← 返回订单跟踪总览',self.reject))
        if stage=='jst':
            from jst_results_ui import ResultsPage
            self.setProperty('jstResults',True);self.panel=ResultsPage(overview.host,scope,self,order_kind=overview.order_kind.currentData() if inherit_filters else 'normal_model');v.addWidget(self.panel,1)
            if scope is None and inherit_filters:
                from PySide6.QtCore import QDate
                for target,value in ((self.panel.day,overview.start.text()),(self.panel.end,overview.end.text())):
                    with QSignalBlocker(target):
                        target.setDate(QDate.fromString(value, 'yyyy-MM-dd') if value else target.minimumDate())
                self.panel.search.setText(overview.search.text())
                self.panel.warehouse.setCurrentText(overview.warehouse_filter.currentText())
            return
        v.addWidget(label('限定所选 '+str(len(scope))+' 单' if scope is not None else '沿用总览日期、仓及搜索；本页筛选不改总览。','muted'))
        self.panel=LifecycleWidget(overview.host,stage,scope,parent=self);v.addWidget(self.panel,1)
        if scope is None and inherit_filters:
            blocker = QSignalBlocker(self.panel.order_kind)
            self.panel.order_kind.setCurrentIndex(overview.order_kind.currentIndex())
            del blocker
        next_stage={'return':'operations','operations':'jst','payment':'receipt'}.get(stage)
        if next_stage:
            v.insertWidget(1,button('进入'+LifecycleWidget.STAGES[next_stage]+' →（沿用当前范围）',lambda:self.panel.open_stage(next_stage)))
        if inherit_filters:
            for target,source in ((self.panel.start,overview.start),(self.panel.end,overview.end),(self.panel.search,overview.search)):
                target.setText(source.text())
            blocker=QSignalBlocker(self.panel.warehouse_filter)
            self.panel.warehouse_filter.setCurrentIndex(overview.warehouse_filter.currentIndex())
            del blocker
        else:
            self.panel.start.clear()
            self.panel.end.clear()
            self.panel.search.clear()
        if scope:
            self.panel.checked={service.key(h):h for h in scope};blocker=QSignalBlocker(self.panel.status);self.panel.status.setCurrentText('本环节全部');del blocker
        QTimer.singleShot(0,lambda:self.panel.query(keep_page=True))
    def done(self,result):
        if self.stage=='jst' and self.panel.worker:
            self.panel.close_pending=result;self.panel.stop();return
        self.panel.shutdown();self._completed=True;super().done(result)
    def closeEvent(self,event):
        self.reject()
        if self._completed:event.accept()
        else:event.ignore()
