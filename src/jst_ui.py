"""Daily execution UI. Frozen previews, fixed actions, responsive bounded workers."""
from pathlib import Path
from decimal import Decimal
from contextlib import closing
from functools import partial
import sqlite3
from PySide6.QtGui import QIcon
from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QComboBox,QListWidget,QListWidgetItem,
    QAbstractItemView,QCheckBox,QProgressBar,QMessageBox,QInputDialog,QLineEdit,QTabWidget,QScrollArea,QWidget)
from ui_controls import button,label
from business_ui import run,grid
from ui_tasks import Worker
from interaction_ui import confirm, review_rows
from lifecycle_ui import warn,Review,commit as commit_lifecycle
import jst_orders as service
import jst_batches as batches
import jst_exports
import daily_batch
import export_locations
import warehouse_catalog
from jst_review_ui import AllocationReview
from runtime_support import Cancelled


def selected_ids(path, heads, progress=lambda _:None,cancel=None):
    from runtime_support import checkpoint
    result=[]
    with closing(sqlite3.connect(path)) as db:
        for h in heads:
            checkpoint(cancel);gid=service.active(db,h)
            if gid:result.append(gid)
    return result


def export_orders(parent,host,heads):
    try:
        gids=run(parent,selected_ids,(host.work_repository.path,heads),'读取所选生成单')
        if not gids:QMessageBox.information(parent,'尚未生成','所选订单没有可导出的聚水潭生成记录。');return
        folder=export_locations.initial_directory(parent)
        if not confirm(parent,'导出聚水潭导入单',f'所选{len(heads)}单，可导出{len(gids)}单；其余未生成将跳过。商品编码、单价、数量、订单号四列，每店每仓一份，同名安全覆盖。\n'+folder):return
        r=run(parent,jst_exports.export_checked,(host.work_repository.path,gids,folder),'导出聚水潭订单')
        QMessageBox.information(parent,'导出结果',f"成功{len(r['files'])}份，失败{len(r['failed'])}份，取消：{r['cancelled']}\n"+'\n'.join([*(x['error'] for x in r['failed']),*r.get('warnings',[])]))
    except Exception as exc:warn(parent,exc)


def payment(parent,host,head):
    try:
        gids=run(parent,selected_ids,(host.work_repository.path,[head]),'读取付款草稿')
        if not gids:raise ValueError('未找到生成单，请先生成或导入真实付款单')
        plan=run(parent,service.payment_plan,(host.work_repository.path,gids[0]),'核对付款草稿')
        d=Review(parent,plan);d.setWindowTitle('导入门店付款单 · 使用聚水潭导入单')
        d.layout().insertWidget(0,label('只有数量和金额与实际已付款订单一致，才确认保存。存在差异请取消，使用“导入门店付款单”。','section'))
        try:
            if d.exec():
                return commit_lifecycle(parent,host,plan)
        finally:
            d.deleteLater()
    except Exception as exc:warn(parent,exc)


def stock_receipt(receipt, warehouse):
    return (receipt.get('warehouse')==warehouse and receipt.get('purpose')=='default_catalog'
            and all(receipt.get(key) for key in ('apply_id','revision','source_sha256')))


def preview_fresh(path, heads, owner, manual_order, retained=None, progress=lambda _:None, cancel=None, *, scope=None, restore=False):
    from allocation_stock_retry import by_warehouse, refreshed_receipt
    import allocation_drafts
    from runtime_support import checkpoint
    from performance_log import allocation_stock
    from uuid import uuid4

    trace = uuid4().hex[:12]
    retained = retained or {}
    if restore and scope and not retained:
        prior=allocation_drafts.restore(path,heads,scope,progress,cancel)
        if prior:
            return prior
    receipts = {}
    failures = {}
    skipped = []
    candidates = set()
    pending = []
    for wh in dict.fromkeys(h['warehouse'] for h in heads):
        checkpoint(cancel)
        selected = [h for h in heads if h['warehouse'] == wh]
        if scope:
            selected, ignored = scope.available(path, selected)
            skipped.extend(ignored)
            if not selected:
                continue
        candidates.update((h['oid'], h['warehouse']) for h in selected)
        if wh in retained:
            allocation_stock(trace, wh, 'reuse', 'APPLIED')
            receipts[wh] = retained[wh]
            continue
        pending.append(wh)
    def fetch(wh, report):
        return refreshed_receipt(owner, path, wh, report, cancel, trace)
    sizes={w:sum(warehouse==w for _,warehouse in candidates) for w in pending}
    for wh, (receipt, error) in by_warehouse(owner,pending,fetch,progress,cancel,sizes=sizes).items():
        if error:
            failures[wh] = error
        else:
            receipts[wh] = receipt
    checkpoint(cancel)
    ready = [h for h in heads if (h['oid'], h['warehouse']) in candidates and h['warehouse'] in receipts]
    if not ready:
        if skipped and not failures:
            raise ValueError('本次未刷新库存。' + '；'.join(entry['reason'] for entry in skipped))
        return None, failures, {}
    plan = batches.preview_new(path,ready,None,manual_order,progress,cancel,
                               stock_receipts=receipts,replace_allocations=True)
    if scope:
        scope.checked(path, plan, skipped)
    # Keep the stock adoption and account provenance with this immutable
    # preview. Local-file previews never carry this authority.
    v=plan['payload']
    v['new_batch']['stock_proof']={wh:receipts[wh] for wh in v['new_batch']['stocks']}
    plan['digest']=service.digest(v)
    if scope and not scope.retired.is_set():
        try:
            allocation_drafts.persist(path,heads,plan,failures,manual_order,cancel)
        except (OSError,sqlite3.Error,ValueError) as exc:
            plan['draft_warning']='本次预览尚未保存，退出后需重新核对库存。'+str(exc)
    return plan, failures, receipts if failures else {}


def describe_stock_failures(failures):
    return '\n'.join(f'{warehouse}：{reason}' for warehouse, reason in failures.items())


def preview_outcome(plan):
    value = plan['payload']
    count = len(value['plans'])
    skipped = len(value['skipped'])
    message = f'已生成 {count} 张仓单的分配预览，待确认生成。'
    if skipped:
        return 'PARTIAL', f'{message} {skipped} 张未纳入。'
    return 'REVIEW', message


def fresh_preview_outcome(result):
    plan, failures, _ = result
    if not plan:
        reason = describe_stock_failures(failures)
        return 'FAILED', '未生成库存分配预览。' + ('\n'+reason if reason else '')
    state, message = preview_outcome(plan)
    if failures:
        return 'PARTIAL', message + '\n' + describe_stock_failures(failures)
    return state, message


class GenerationDialog(QDialog):
    def __init__(self,parent,host,heads,batch_id=None,correction=False,*,fresh=False,guided=False):
        super().__init__(parent);self.batch_id=batch_id;self.correction_mode=correction;self.host=host;self.path=host.work_repository.path;self.heads=list(heads);self.plan=None;self.worker=None;self.export_worker=None;self.export_queue=[];self.saved=[];self.close_pending=False;self.committing=False;self.catalogs={};self.receipt=None;self.setObjectName('jstGeneration')
        self._completed=False;self.stop_requested=False
        self.fresh=fresh
        self.replace_allocations = fresh
        self.preview_scope = None
        self.guided = guided
        self.frozen_selection = None
        self.stock_failures={}
        self.stock_receipts={}
        self.manual_catalogs={}
        self.loading_stock=False
        self.previewing=False
        self.setWindowTitle('重新分配本批所选' if correction else '继续原分配批次' if batch_id else '计算库存分配' if guided else '准备新分配批次');self.setAcceptDrops(True)
        root = QVBoxLayout(self)
        inputs = QScrollArea(self)
        inputs.setWidgetResizable(True)
        inputs.setAccessibleName('分配范围与库存依据')
        inputs.setFrameShape(QScrollArea.Shape.NoFrame)
        inputs.setMinimumHeight(140)
        inputs.setMaximumHeight(265)
        body = QWidget(inputs)
        inputs.setWidget(body)
        controls = QHBoxLayout()
        self.scope_hint = label(f'{len(heads)} 张待核仓单', 'section')
        controls.addWidget(self.scope_hint, 1)
        self.basis_btn = button('资料与分配顺序', lambda: None)
        self.basis_btn.toggled.connect(inputs.setVisible)
        self.basis_btn.setCheckable(True)
        self.basis_btn.setChecked(True)
        controls.addWidget(self.basis_btn)
        self.manual_btn=button('手动分配',self.toggle_stock_mode)
        self.manual_btn.setObjectName('manualStockAllocation')
        controls.addWidget(self.manual_btn)
        self.preview_btn=button('重新预览' if self.guided else '预览库存分配',self.preview,not self.guided)
        controls.addWidget(self.preview_btn)
        root.addLayout(controls)
        root.addWidget(inputs)
        v=QVBoxLayout(body);v.setContentsMargins(0,0,4,0)
        self.stock_intro=label('刷新所选仓的聚水潭库存，在本次所选仓单内按顺序分配。' if fresh
                               else '按本批仓资料及顺序核对库存分配。','section')
        v.addWidget(self.stock_intro)
        top=QHBoxLayout();self.warehouse=QComboBox()
        self.warehouse.addItems(list(dict.fromkeys(h['warehouse'] for h in heads)) if fresh else warehouse_catalog.WAREHOUSES)
        top.addWidget(self.warehouse)
        self.update_btn=button('更新该仓当前资料',self.choose);top.addWidget(self.update_btn);self.default_btn=button('读取当前仓资料',self.defaults);top.addWidget(self.default_btn);top.addWidget(button('下载仓资料模板',self.template));v.addLayout(top)
        self.sync_btn=button('从聚水潭刷新当前仓资料',self.sync_catalog);v.addWidget(self.sync_btn)
        if fresh:
            self.update_btn.setText('导入该仓库存文件')
            self.default_btn.setText('使用该仓本机资料')
        self.source=label('正在读取仓资料…','muted');self.source.setWordWrap(True);v.addWidget(self.source)
        self.order_list=QListWidget();self.order_list.setMaximumHeight(90);self.order_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        for h in heads:
            item=QListWidgetItem(h['number']+' · '+h.get('name',h['store'])+' · '+h['warehouse']);item.setData(Qt.ItemDataRole.UserRole,h);self.order_list.addItem(item)
        v.addWidget(self.order_list);self.arranging=False;self.order_list.model().rowsMoved.connect(self.order_moved)
        options=QHBoxLayout();options.addWidget(label('分配顺序'))
        self.order_mode=QComboBox();self.order_mode.addItems(['回传确认时间优先','上方人工顺序（拖动后自动采用）']);options.addWidget(self.order_mode)
        self.restore_order_btn=button('恢复回传时间顺序',self.restore_order);options.addWidget(self.restore_order_btn)
        self.order_note=label('默认按回传确认时间；预览后列表显示实际执行顺序。','muted');options.addWidget(self.order_note,1)
        self.correction=QCheckBox('仅重新分配本批所选可更正仓单，未选单保留占用');options.addWidget(self.correction);v.addLayout(options);self.order_mode.currentIndexChanged.connect(self.invalidate);self.correction.setChecked(correction);self.correction.setVisible(correction);self.correction.setEnabled(False)
        preview_actions=QHBoxLayout()
        self.recovery_btn=button('恢复分配状态',self.recover_state);preview_actions.addWidget(self.recovery_btn)
        self.evidence_btn=button('导出本批采用仓资料',self.export_stock_evidence);self.evidence_btn.setObjectName('exportAllocationStockEvidence');self.evidence_btn.setToolTip('导出预览或原批实际采用的仓资料和库存依据，不读取当前默认资料替代。');preview_actions.addWidget(self.evidence_btn);v.addLayout(preview_actions)
        self.summary=label('选择仓资料后预览。确认生成时固定库存和分配顺序。','muted')
        self.summary.setWordWrap(True);self.summary.setMinimumHeight(self.summary.fontMetrics().lineSpacing()+6);v.addWidget(self.summary)
        self.stock_records_btn=button('查看仓资料采集记录',self.open_stock_records);self.stock_records_btn.hide()
        self.cached_btn = button('用本机最近仓资料重新预览', self.preview_cached)
        self.cached_btn.setToolTip('按本机当前资料的真实时间和版本预览，确认后才保存分配。')
        v = root
        self.review=AllocationReview(self);v.addWidget(self.review,1)
        self.accept_issues=QCheckBox('已核对缺口及待核原因，同意待核商品本次不安排');v.addWidget(self.accept_issues)
        self.auto_export=QCheckBox('每单保存后立即导出，后续继续生成');self.auto_export.setChecked(False);v.addWidget(self.auto_export)
        self.bar=QProgressBar();self.bar.setRange(0,1);v.addWidget(self.bar);self.status=label('待预览','muted');self.status.setWordWrap(True)
        feedback=QHBoxLayout();feedback.addWidget(self.status,1);feedback.addWidget(self.stock_records_btn);feedback.addWidget(self.cached_btn);v.addLayout(feedback)
        actions=QHBoxLayout();self.generate_btn=button('确认生成',self.generate,True);self.generate_btn.setEnabled(False);actions.addWidget(self.generate_btn);self.stop_btn=button('停止剩余任务',self.stop);self.stop_btn.setEnabled(False);actions.addWidget(self.stop_btn);close_button=button('关闭',self.reject);close_button.setObjectName('');close_button.setIcon(QIcon());close_button.setText('关闭');actions.addWidget(close_button);v.addLayout(actions)
        self.close_button=close_button
        self.completed=QListWidget();self.completed.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection);self.completed.setMaximumHeight(115);v.addWidget(self.completed)
        self.completed.hide()
        actions=QHBoxLayout();self.completed_note=label('已生成0单 · 已选择0单','muted');actions.addWidget(self.completed_note)
        self.select_completed_btn=button('全选已生成单',self.completed.selectAll);actions.addWidget(self.select_completed_btn)
        self.export_saved_btn=button('导出所选已生成单（0单）',self.export_saved);actions.addWidget(self.export_saved_btn);v.addLayout(actions)
        self.next_platform = button('准备已完成仓单的下单预览', self.continue_platform, True)
        self.next_platform.hide()
        actions.addWidget(self.next_platform)
        self.completed.itemSelectionChanged.connect(self.completed_selection);self.completed_selection()
        self.warehouse.currentIndexChanged.connect(self.describe)
        self.apply_mode()
        from table_readability import fit_window
        fit_window(self,1220,800)
        QTimer.singleShot(0, self.initialize_preview)

    def initialize_preview(self):
        self.load_catalogs()
        if self.guided and (self.isVisible() or getattr(self, 'background_preview', False)) and not self.host.closing:
            self.preview(restore=True)

    def preview_cached(self):
        if self.fresh and self.select_stock_mode(fresh=False):
            self.manual_catalogs.clear()
            self.preview()

    def toggle_stock_mode(self):
        if self.select_stock_mode(fresh=not self.fresh) and self.fresh:
            self.preview()

    def select_stock_mode(self, *, fresh):
        if not self.replace_allocations or self.batch_id or self.stock_busy():
            return False
        self.fresh = fresh
        self.stock_failures = {}
        self.stock_receipts = {}
        self.catalogs.clear()
        self.stock_records_btn.hide()
        self.invalidate()
        self.scope_hint.setText('等待库存分配预览')
        self.status.setText('准备刷新聚水潭库存。' if fresh else '选择库存依据后，可直接预览本次所选仓单。')
        self.basis_btn.setChecked(True)
        self.apply_mode()
        self.load_catalogs()
        return True

    def stock_busy(self):
        return self.previewing or self.loading_stock or self.worker is not None or self.export_worker is not None

    def apply_mode(self):
        busy = self.stock_busy()
        manual = self.replace_allocations and not self.fresh and not self.batch_id
        self.manual_btn.setVisible(self.replace_allocations and not self.batch_id)
        self.manual_btn.setText('改用聚水潭库存' if manual else '手动分配')
        self.preview_btn.setText('按所选资料预览' if manual else '仅重试待刷新仓' if self.fresh and self.stock_failures and not self.batch_id
                                 else '刷新库存并预览' if self.fresh and not self.batch_id
                                 else '预览库存分配')
        self.cached_btn.setVisible(self.fresh and self.guided and not self.batch_id)
        self.update_btn.setVisible(not self.replace_allocations or manual)
        self.default_btn.setVisible(not self.replace_allocations or manual)
        self.sync_btn.setVisible(not self.replace_allocations)
        for widget in (self.preview_btn, self.manual_btn, self.cached_btn, self.stock_records_btn,
                       self.recovery_btn, self.evidence_btn):
            widget.setEnabled(not busy)
        for widget in (self.update_btn,self.default_btn,self.sync_btn,self.order_mode,self.restore_order_btn,self.order_list):
            widget.setEnabled(not busy and not self.batch_id)
        if self.batch_id:
            self.stock_intro.setText('沿用原批冻结的仓资料和分配顺序。')
            self.order_note.setText('沿用本批冻结顺序；不能通过拖动或切换策略改变。')
        elif manual:
            self.stock_intro.setText('手动选择库存依据。可使用本机最近资料，也可为本次分配导入库存文件。')
        elif self.fresh:
            self.stock_intro.setText('刷新所选仓的聚水潭库存，在本次所选仓单内按顺序分配。')
        self.correction.setEnabled(False)
        self.setAcceptDrops(not busy and not self.batch_id and not self.fresh)
    def sync_catalog(self):
        if self.worker or self.export_worker or self.batch_id:return
        from catalog_sync_ui import open_sync
        if open_sync(self.host,[self.warehouse.currentText()],'allocation_baseline',self):self.invalidate();self.load_catalogs()
    def load_catalogs(self):
        self.loading_stock=True
        self.apply_mode()
        try:
            if self.batch_id:
                with closing(sqlite3.connect(self.path)) as db:spec=batches.context(db,self.batch_id)
                self.catalogs=spec['stocks']
                self.summary.setText('原批依据：冻结仓资料、原分配顺序和本批已保存占用。')
            elif not self.fresh:self.catalogs=run(self,service.catalogs,(self.path,self.host.repository.folder),'读取可选仓资料')
            self.describe()
        except Exception as exc:warn(self,exc)
        finally:
            self.loading_stock=False
            self.apply_mode()
    def describe(self):
        warehouse=self.warehouse.currentText()
        manual_file=self.manual_catalogs.get(warehouse) if not self.fresh and not self.batch_id else None
        x=manual_file or self.catalogs.get(warehouse,{}).get('catalog')
        if not x:
            self.source.setToolTip('')
            self.source.setText('预览时获取所选仓的最新库存。' if self.fresh else '该仓暂无可用的本机资料，请导入库存文件。')
            return
        basis = '本批冻结依据' if self.batch_id else '本次选用的文件' if manual_file else '当前仓资料'
        warning = warehouse_catalog.execution_warning(x)
        self.source.setText(f"{x['warehouse']} · {Path(x.get('source_path','')).name} · 导入 {x.get('imported_at','')} · {len(x['items'])}款 · 版本 {x['revision']} · {basis}" + ('\n'+warning if warning else ''))
        self.source.setToolTip(x.get('source_path',''))
    def invalidate(self,*_):
        self.plan=None;self.generate_btn.setEnabled(False);self.generate_btn.setText('确认生成')
        self.summary.setText('资料或顺序变化，请重新预览。')
        self.review.replace([],'原预览已失效，请重新预览')
    def order_moved(self,*_):
        if self.arranging or self.batch_id:return
        self.order_mode.setCurrentIndex(1);self.order_note.setText('已采用上方人工顺序；请重新预览后生成。');self.invalidate()
    def show_order(self,plans,skipped=()):
        by_key={(self.order_list.item(i).data(Qt.ItemDataRole.UserRole)['oid'],self.order_list.item(i).data(Qt.ItemDataRole.UserRole)['warehouse']):self.order_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.order_list.count())}
        heads=[by_key[(p['head']['oid'],p['head']['warehouse'])] for p in [*plans,*skipped]]
        self.arranging=True
        try:
            self.order_list.clear()
            for h,row in zip(heads,[*plans,*skipped]):
                reason=row.get('reason','')
                text=h['number']+' · '+h.get('name',h['store'])+' · '+h['warehouse']
                if reason:text='未纳入 · '+text+' · '+reason
                item=QListWidgetItem(text)
                item.setToolTip(text)
                item.setData(Qt.ItemDataRole.UserRole,h)
                self.order_list.addItem(item)
        finally:self.arranging=False
    def restore_order(self):
        if self.batch_id or self.worker:return
        self.order_mode.setCurrentIndex(0);self.preview()
    def completed_selection(self):
        n=len(self.gids());total=self.completed.count();busy=bool(self.worker or self.export_worker)
        self.completed_note.setText(f'已生成{total}单 · 已选择{n}单（高亮选择，可多选）')
        self.export_saved_btn.setText(f'导出所选已生成单（{n}单）')
        self.export_saved_btn.setEnabled(n>0 and not busy)
        self.select_completed_btn.setEnabled(total>0 and not busy)
        self.evidence_btn.setEnabled(not busy)
    def choose(self):
        from PySide6.QtWidgets import QFileDialog
        title = '为本次分配导入' if self.replace_allocations else '更新'
        p,_=QFileDialog.getOpenFileName(self,title+self.warehouse.currentText()+'库存资料','','Excel (*.xlsx)')
        if p:self.refresh_stock(p)
    def refresh_stock(self,path):
        if self.stock_busy() or self.batch_id or self.fresh:return
        confirmable=self.generate_btn.isEnabled()
        self.generate_btn.setEnabled(False)
        self.loading_stock=True
        self.apply_mode()
        try:
            wh=self.warehouse.currentText()
            if self.replace_allocations:
                catalog=run(self,warehouse_catalog.import_catalog,(path,wh),'读取本次库存文件')
                self.manual_catalogs[wh]=catalog
                self.invalidate()
                self.status.setText(wh+'库存文件已选定，请预览分配。')
                self.describe()
                return
            repo=warehouse_catalog.Repository(self.host.repository.folder)
            def adopt(progress=lambda _:None,cancel=None):
                expected=repo.current_digest(wh)
                catalog=warehouse_catalog.import_catalog(path,wh,progress,cancel)
                repo.save(catalog,expected_digest=expected,cancel=cancel)
                return catalog
            c=run(self,adopt,(),'更新该仓当前资料')
            self.catalogs[wh]={'catalog':c};self.invalidate();self.describe()
            updated=getattr(self.host,'current_warehouse_adopted',None)
            if updated:updated(c)
            warning=warehouse_catalog.execution_warning(c)
            if warning:QMessageBox.warning(self,'资料已读取，执行字段待补',warning)
        except Exception as exc:warn(self,exc)
        finally:
            self.loading_stock=False
            self.apply_mode()
            self.generate_btn.setEnabled(confirmable and self.plan is not None)
    def defaults(self):
        if not self.batch_id and not self.stock_busy():
            self.manual_catalogs.pop(self.warehouse.currentText(),None)
            self.invalidate()
            self.load_catalogs()
    def template(self):
        import import_templates
        p,_=export_locations.save_file(self,'下载仓资料最低模板','仓商品资料模板.xlsx','Excel (*.xlsx)')
        if p:
            try:import_templates.write('catalog',p)
            except Exception as exc:warn(self,exc)
    def dragEnterEvent(self,event):
        u=event.mimeData().urls()
        if not self.worker and len(u)==1 and u[0].isLocalFile() and Path(u[0].toLocalFile()).suffix.lower()=='.xlsx':event.acceptProposedAction()
    def dropEvent(self,event):self.refresh_stock(event.mimeData().urls()[0].toLocalFile());event.acceptProposedAction()
    def recover_pending(self,heads):
        groups=run(self,batches.unfinished,(self.path,heads),'核对所选订单的原分配批次')
        if not groups:return True
        if self.guided and len(groups) == 1 and len(groups[0]['selected']) == len(heads):
            group = groups[0]
            with closing(sqlite3.connect(self.path)) as db:
                spec = batches.context(db, group['batch_id'])
            self.batch_id = group['batch_id']
            self.frozen_selection = heads
            self.catalogs = spec['stocks']
            self.apply_mode()
            self.setWindowTitle('按原批计算库存分配')
            return True
        from jst_batch_recovery_ui import RecoveryDialog
        if getattr(self,'parallel_workflow',False) and (not self.isVisible() or not self.isActiveWindow()):
            self.status.setText('涉及不同的原分配批次，返回本窗口核对后重新预览。')
            return False
        self.invalidate();d=RecoveryDialog(self,groups)
        try:
            if not d.exec():self.status.setText('已返回；原批任务和库存未改动。');return False
            action,bid=d.action,d.batch_id
        finally:d.deleteLater()
        if action=='restart':
            n=run(self,batches.release_unfinished,(self.path,groups),'结束所选未完成项')
            self.status.setText(f'已结束所选{n}项；重新预览当前选定资料，尚未生成新订单。')
        else:
            with closing(sqlite3.connect(self.path)) as db:spec=batches.context(db,bid)
            self.batch_id=bid;self.correction_mode=False;self.catalogs=spec['stocks']
            self.order_list.clear()
            for m in spec['members']:
                if m['status'] not in ('pending','failed'):continue
                h=m['head'];item=QListWidgetItem(h['number']+' · '+h.get('name',h['store'])+' · '+h['warehouse']);item.setData(Qt.ItemDataRole.UserRole,h);self.order_list.addItem(item)
            self.setWindowTitle('继续原分配批次');self.apply_mode();self.describe()
            self.status.setText('已转入原批；沿用其冻结库存及全部剩余任务，预览后确认才执行。')
        return True
    def show_task_progress(self, message):
        if self.previewing:
            self.status.setText(message)

    def show_meter(self,item):
        from work_feedback_ui import inline
        inline(self,item)
        if getattr(self,'parallel_workflow',False):
            self.close_button.setText('收起，后台继续')

    def open_stock_records(self):
        if self.stock_busy() or not self.fresh or not self.stock_failures:return
        from catalog_sync_ui import open_sync
        failures=list(self.stock_failures)
        for receipt in open_sync(self.host,failures,'default_catalog',self):
            warehouse=receipt.get('warehouse')
            if warehouse in failures and stock_receipt(receipt,warehouse):
                self.stock_receipts[warehouse]=receipt
        restored = {wh:self.stock_receipts[wh] for wh in failures if wh in self.stock_receipts}
        if not restored or self.host.closing:
            return
        if not self.batch_id:
            QTimer.singleShot(0, self, self.preview)
            return
        # An already committed batch has a frozen warehouse scope. Do not
        # reopen it or give the pending warehouse its sibling's reservation.
        committed = set((self.receipt or {}).get('completed_stock_scope', ()))
        remaining = [self.order_list.item(i).data(Qt.ItemDataRole.UserRole)
                     for i in range(self.order_list.count())]
        remaining = [h for h in remaining if h['warehouse'] in restored
                     and (h['oid'],h['warehouse']) not in committed]
        if not remaining or not committed:
            self.status.setText('本批已保存分配保持不变，请在库存分配列表勾选仍需办理的仓单。')
            return
        self.status.setText('本批已保存分配保持不变。仅为恢复库存的仓单打开新的分配预览。')
        for wh in restored:
            self.stock_failures.pop(wh, None)
        self.stock_records_btn.setVisible(bool(self.stock_failures))
        generate(self, self.host, remaining, fresh=True, guided=True,
                 on_receipt=getattr(self,'on_receipt',None), recovered_stock=restored,
                 recovered_manual=self.order_mode.currentIndex()==1,
                 replacements=self.preview_scope.replacements if self.preview_scope else None)

    def preview_failed(self,message,*,stock=False):
        self.plan=None
        self.scope_hint.setText('库存分配预览未完成')
        self.review.replace([],'库存分配预览未完成')
        self.generate_btn.setEnabled(False)
        self.summary.setText('库存分配预览未完成。\n'+message)
        self.status.setText(message)
        self.stock_records_btn.setVisible(stock)
        if self.guided or getattr(self,'parallel_workflow',False):
            return
        prompt=QMessageBox(QMessageBox.Icon.Warning,'库存分配预览未完成',message,QMessageBox.StandardButton.Ok,self)
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        records=prompt.addButton('查看仓资料采集记录',QMessageBox.ButtonRole.ActionRole) if stock else None
        prompt.setDefaultButton(QMessageBox.StandardButton.Ok)
        prompt.exec()
        if records is not None and prompt.clickedButton() is records:
            QTimer.singleShot(0,self,self.open_stock_records)

    def preview(self,*,restore=False):
        if self.stock_busy() or self.preview_scope and self.preview_scope.retired.is_set():
            return
        self.previewing=True
        self.apply_mode()
        self.generate_btn.setEnabled(False)
        self.generate_btn.setText('确认生成')
        self.generate_btn.setToolTip('等待当前范围的有效库存分配预览。')
        self.scope_hint.setText('正在核对分配范围…')
        self.plan=None
        self.accept_issues.setChecked(False)
        self.stock_records_btn.hide()
        self.summary.setText('正在准备库存分配预览…')
        try:
            heads=[self.order_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.order_list.count())]
            self.describe()
            if not self.batch_id and (self.guided or not self.fresh) and not self.recover_pending(heads):
                self.scope_hint.setText('待核对原分配批次')
                return
            heads = [self.order_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.order_list.count())]
            if self.batch_id:
                scope = heads if self.correction_mode else self.frozen_selection
                self.plan=run(self,batches.preview_existing,(self.path,self.batch_id,scope,self.correction_mode),
                              '预览原批库存分配',outcome=preview_outcome)
            else:
                manual_order=self.order_mode.currentIndex()==1
                if self.fresh:
                    from catalog_session_ui import manager
                    self.plan,self.stock_failures,self.stock_receipts=run(
                        self,partial(preview_fresh, scope=self.preview_scope,restore=restore),
                        (self.path,heads,manager(self.host).session,manual_order,self.stock_receipts),
                        '刷新聚水潭库存并预览分配',outcome=fresh_preview_outcome)
                    if not self.plan:
                        reason=describe_stock_failures(self.stock_failures)
                        self.preview_failed(reason or '本次没有可预览的仓单。',stock=bool(self.stock_failures))
                        return
                else:
                    from_local = partial(batches.preview_new, replace_allocations=self.replace_allocations,
                                         stock_overrides=self.manual_catalogs.copy())
                    title = '手动预览库存分配' if self.replace_allocations else '预览新批库存分配'
                    self.plan=run(self,from_local,(self.path,heads,None,manual_order),title,outcome=preview_outcome)
                    if self.preview_scope:
                        self.preview_scope.checked(self.path, self.plan)
                self.catalogs.update(self.plan['payload']['new_batch']['stocks']);self.describe()
            v=self.plan['payload']
            excluded={(s['head']['oid'],s['head']['warehouse']) for s in v['skipped']}
            stock_pending=[{'head':h,'reason':self.stock_failures[h['warehouse']]} for h in heads if not self.batch_id and h['warehouse'] in self.stock_failures
                           and (h['oid'],h['warehouse']) not in excluded]
            self.show_order(v['plans'],[*v['skipped'],*stock_pending]);self.review.replace(v['plans'], '本次确认范围')
            self.scope_hint.setText(f"可确认分配 {len(v['plans'])} 张 · 未纳入 {len(v['skipped'])+len(stock_pending)} 张")
            if v['plans'] and not v['skipped'] and not stock_pending and not any(p.get('previous_payment') for p in v['plans']):
                self.basis_btn.setChecked(False)
            self.order_note.setText('上方列表即本次预览执行顺序；跳过单列在末尾，不参与分配。')
            payment_corrections=sum(bool(p.get('previous_payment')) for p in v['plans'])
            redo_stocks = sorted({p['head']['warehouse'] for p in v['plans'] if p.get('reserve_other_orders')})
            redo_note = (' 已核对重做仓的其他本地占用（'+'、'.join(redo_stocks)+'）。') if redo_stocks else ''
            self.summary.setText(f"本次预览 {len(v['plans'])} 张仓单；跳过 {len(v['skipped'])} 张（不计入本次汇总）。"+(('首项 '+v['skipped'][0]['head']['number']+' · '+v['skipped'][0]['reason']+'。逐单原因见资料与分配顺序。') if v['skipped'] else '')+(f'\n其中{payment_corrections}单的旧付款依据已因新回传失效：旧付款事实保留；本次仅更新本地分配，生成后需重新核对付款，不自动更改聚水潭或翱象订单。' if payment_corrections else '')+redo_note)
            self.status.setText('预览完成，请核对分配结果后确认生成。' if v['plans'] else '当前范围没有可生成的仓单。')
            if self.plan.get('resumed'):
                self.order_mode.blockSignals(True)
                self.order_mode.setCurrentIndex(int(self.plan['original_order']))
                self.order_mode.blockSignals(False)
                self.status.setText('已找回 '+v['new_batch']['created']+' 的原预览，尚未确认。沿用当时库存及顺序，需更新请刷新库存。')
            if self.plan.get('draft_warning'):
                self.status.setText(self.plan['draft_warning'])
            if self.replace_allocations and not self.fresh and not self.batch_id:
                sources = ' · '.join(
                    f"{wh} {'本次导入' if wh in self.manual_catalogs else '本机资料'} {stock['catalog'].get('imported_at') or '导入时间待核'}"
                    for wh,stock in v['new_batch']['stocks'].items())
                self.status.setText(self.status.text()+'\n'+sources)
            if stock_pending:
                self.status.setText(f'{len(stock_pending)} 张仓单待刷新。已就绪仓可先确认生成。\n'
                                    +' · '.join(wh+'：'+reason for wh,reason in self.stock_failures.items()))
                self.summary.setText(self.summary.text()+f'\n还有 {len(stock_pending)} 张仓单待刷新。已就绪仓可先确认生成。')
                self.stock_records_btn.show()
            if self.guided and v['plans']:
                self.generate_btn.setText(f'确认分配 {len(v["plans"])} 张仓单')
                self.summary.setText(self.summary.text() + '\n确认后保存本次分配及库存占用。需要更正的旧分配及下游资料按原规则处理。')
                self.accept_issues.setVisible(any(p['summary']['issues'] for p in v['plans']))
            if payment_corrections:
                self.status.setText(self.status.text()+'\n旧付款事实保留。保存分配后请重新核对实际付款。')
            self.generate_btn.setEnabled(bool(v['plans']));self.accept_issues.setChecked(False)
            self.generate_btn.setToolTip('确认后保存所列分配及库存占用。' if v['plans'] else '本次暂无可保存记录，请核对跳过或待刷新的仓单。')
        except Cancelled:
            self.scope_hint.setText('本次预览已取消')
            self.summary.setText('本次库存分配预览已取消。')
            self.review.replace([],'本次预览已取消')
            self.status.setText('可重新预览')
        except Exception as exc:
            self.stock_receipts={}
            self.preview_failed(str(exc) or type(exc).__name__)
        finally:
            self.previewing=False
            self.apply_mode()
            if getattr(self, 'background_preview', False):
                self.preview_ready()
    def export_stock_evidence(self):
        if self.stock_busy():return
        import jst_stock_evidence as evidence
        from runtime_support import Cancelled
        if self.plan:
            fn,args=evidence.export_preview,(self.path,self.plan)
        elif self.batch_id:
            fn,args=evidence.export_batch,(self.path,self.batch_id)
        else:
            QMessageBox.information(self,'请先预览库存分配','先点击“预览库存分配”，再导出本次预览实际采用的仓资料；当前默认资料不代表本批已采用。');return
        target,_=export_locations.save_file(self,'导出本批采用仓资料','聚水潭本批采用仓资料.xlsx','Excel (*.xlsx)')
        if not target:self.status.setText('已取消选择导出位置；未导出文件。');return
        try:
            result=run(self,fn,(*args,target),'导出本批实际采用仓资料')
            self.status.setText('采用仓资料已导出：'+str(result))
        except Cancelled:self.status.setText('采用仓资料导出已取消；原分配和库存未改变。')
        except Exception as exc:warn(self,exc)

    def validate_displayed_preview(self):
        from allocation_drafts import completed
        if self.guided and completed(self.path,self.plan):
            v=self.plan['payload']
            message=f"另一窗口已完成本批 {len(v['plans'])} 张分配。已核回原结果，未重复分配或下单。"
            self.status.setText(message)
            self.review.replace(v['plans'],'已保存的原分配 · 只读')
            self.generate_btn.setEnabled(False)
            self.generate_btn.setText('已核回原分配')
            self.scope_hint.setText('已办理 · 原批 '+v['batch_id'][:8])
            self.summary.setText(message+' 请从库存分配查看已保存的仓单。')
            self.receipt=dict(generated=[p['gid'] for p in v['plans'] if p['summary']['positive']],
                              zero=[p['head']['number'] for p in v['plans'] if not p['summary']['positive']],
                              errors=[],skipped=v.get('skipped',[]),original=True)
            if hasattr(self,'visit'):
                self.visit.end(message,self.receipt)
            return False
        digest=self.plan['digest']
        self.preview_scope.checked(self.path,self.plan)
        if self.plan['digest']==digest:
            return True
        v=self.plan['payload']
        self.review.replace(v['plans'],'重新核实后的本次确认范围')
        stock=[dict(head=h,reason=self.stock_failures[h['warehouse']]) for h in self.heads
               if h['warehouse'] in self.stock_failures and not any(s['head']['oid']==h['oid'] and
                 s['head']['warehouse']==h['warehouse'] for s in v['skipped'])]
        self.show_order(v['plans'],[*v['skipped'],*stock])
        self.accept_issues.setChecked(False)
        count=len(v['plans'])
        self.scope_hint.setText(f'可确认分配 {count} 张 · 未纳入 {len(v["skipped"])+len(stock)} 张')
        self.generate_btn.setText(f'确认分配 {count} 张仓单')
        self.generate_btn.setEnabled(bool(count))
        self.status.setText('确认范围已变化。已保留独立仓单的原数量和顺序，请核对新范围。')
        self.summary.setText(self.scope_hint.text()+'。逐单原因见资料与分配顺序。')
        self.basis_btn.setChecked(True)
        return False

    def generate(self):
        if not self.plan or self.stock_busy():return
        if self.preview_scope and not self.batch_id:
            try:
                if not self.validate_displayed_preview():
                    return
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.generate_btn.setEnabled(False)
                self.preview_failed(str(exc))
                return
        v=self.plan['payload']
        if any(p['summary']['issues'] for p in v['plans']) and not self.accept_issues.isChecked():QMessageBox.warning(self,'请核对待核商品','请先核对并勾选待核商品本次不安排。');return
        if not self.guided and self.replace_allocations and not self.batch_id:
            rows=[(p['head']['warehouse'],p['head']['number'],p['summary']['amount']) for p in v['plans']]
            if not review_rows(self,'确认本次库存分配',('仓','补货单号','分配金额（元）'),rows,
                               f'确认后保存这 {len(rows)} 张仓单的本次分配，旧分配及其下游资料随即失效。原平台单和历史凭据可继续核对。',
                               '确认生成',widths=(86,238,138)):return
        elif not self.guided:
            payment_notice='\n旧付款保留；更正分配后请重新核对付款。此处不修改平台订单。' if any(p.get('previous_payment') for p in v['plans']) else ''
            rows=[(p['head']['warehouse'],p['head']['number'],p['summary']['amount']) for p in v['plans']]
            if not review_rows(self,'确认生成聚水潭订单',('仓','补货单号','分配金额（元）'),rows,
                               f"将按预览顺序生成{len(rows)}单，保存库存预留与待核对付款草稿。尚未付款。"+payment_notice,
                               '确认生成',widths=(86,238,138)):return
        self.status.setText(f"正在核对本次 {len(v['plans'])} 张仓单，尚未保存分配。")
        self.folder=export_locations.initial_directory(self);self.saved=[];self.completed.clear();self.completed.show();self.receipt=None;self.stop_requested=False
        accept=self.accept_issues.isChecked()
        if self.guided and self.fresh and not self.batch_id and not v['correction']:
            # A large order's two checksum passes must not run on the GUI thread.
            # Capture exactly the preview the operator saw, before dispatch.
            w=Worker(batches.execute_guided,(self.path,v,self.plan['digest'],accept),self)
        else:
            w=Worker(batches.execute,(self.path,self.plan,accept),self)
        self.worker=w
        w.status.connect(self.status.setText);w.row_progress.connect(self.progress);w.commit_state.connect(self.boundary);w.business_event.connect(self.saved_order);w.success.connect(self.generation_done);w.cancelled.connect(lambda:self.status.setText('已停止，已保存订单保留'));w.finished.connect(self.worker_finished)
        for b in (self.generate_btn,self.preview_btn,self.update_btn,self.default_btn,self.order_mode,self.restore_order_btn,self.correction,self.order_list,self.auto_export,self.sync_btn,self.evidence_btn):b.setEnabled(False)
        self.apply_mode()
        self.completed_selection();self.stop_btn.setEnabled(True)
        self.status.repaint()
        if getattr(self,'parallel_workflow',False):
            w.failed.connect(self.status.setText)
            item=self.host.production_tasks.track(w,'保存库存分配',scope=f"{len(v['plans'])} 张仓单",route=self.visit.saved_result,
                                             order_refs=[(p['head']['oid'],p['head']['warehouse']) for p in v['plans']],
                                             resources=('allocation-commit',),outcome=self.allocation_outcome)
            self.show_meter(item)
        else:
            w.failed.connect(lambda s:warn(self,RuntimeError(s)))
            w.start()

    @staticmethod
    def allocation_outcome(result):
        good = len(result['generated']) + len(result['zero'])
        failed = len(result['errors'])
        pending = result.get('zero_review') or result.get('excluded_rows') or result.get('finalization_pending')
        state = 'PARTIAL' if good and (failed or result['cancelled'] or pending) else 'CANCELLED' if result['cancelled'] else 'FAILED' if failed else 'COMPLETE'
        if pending and not failed and not result['cancelled'] and not result['generated']:
            state = 'REVIEW'
        return state, batches.receipt_summary(result)
    def progress(self,n,total):self.bar.show();self.bar.setRange(0,max(1,total) if total else 0);self.bar.setValue(n)
    def boundary(self,on):
        self.committing=on;self.stop_btn.setEnabled(not on);self.stop_btn.setText('正在提交，暂不能停止' if on else '停止剩余任务')
        if not on and self.close_pending:self.stop()
    def saved_order(self,value):
        signal = getattr(getattr(self.host, 'production_tasks', None), 'allocation_committed', None)
        if signal is not None:
            signal.emit(value, getattr(self, 'allocation_owner', None))
        if not value['positive']:return
        gid=value['gid']
        if gid in self.saved:return
        self.saved.append(gid);item=QListWidgetItem(value['number']+' · 已保存可导出');item.setData(Qt.ItemDataRole.UserRole,gid);self.completed.addItem(item)
        self.completed_selection()
        if self.auto_export.isChecked() and not self.stop_requested:self.export_queue.append(gid);self.dispatch_export()
    def dispatch_export(self):
        if self.export_worker or not self.export_queue:return
        gid=self.export_queue.pop(0);w=Worker(jst_exports.export_checked,(self.path,[gid],self.folder),self);self.export_worker=w
        self.completed_selection()
        w.success.connect(self.export_done)
        w.finished.connect(self.export_finished)
        if getattr(self,'parallel_workflow',False):
            w.failed.connect(self.status.setText)
            self.host.production_tasks.track(w,'导出分配结果',scope=self.task_scope,route=self.visit.saved_result,
                                             resources=('files',),cancellable=False)
        else:
            w.failed.connect(lambda message:warn(self,RuntimeError(message)))
            w.start()
    def export_done(self,r):
        for f in r['files']:
            for i in range(self.completed.count()):
                x=self.completed.item(i)
                if x.data(Qt.ItemDataRole.UserRole)==f['gid']:x.setText(x.text().split(' · ')[0]+' · 已导出')
        if r['failed']:self.status.setText('订单已保存；导出失败，可选中原单重试：'+r['failed'][0]['error'])
        if r.get('warnings'):self.status.setText('；'.join(r['warnings']))
    def export_finished(self):
        w=self.export_worker;self.export_worker=None;w.deleteLater();self.dispatch_export();self.completed_selection()
        self.apply_mode()
        if self.close_pending and not self.worker and not self.export_worker:self._completed=True;self.accept()
        if (self.guided and not self.worker and not self.export_worker and self.receipt
                and self.receipt['generated'] and not self.receipt.get('recheck_payment')):
            self.next_platform.show()

    def generation_done(self,r):
        plans=self.plan['payload']['plans'] if self.plan else []
        if strip:=getattr(self.host,'work_strip',None):
            strip.allocation_result(r,plans)
        committed=[p for p in plans if p['gid'] in r['generated'] or p['head']['number'] in r['zero']]
        if any(p.get('previous_payment') and not p['previous_payment'].get('redo') for p in committed):
            r['recheck_payment'] = True
            self.next_platform.hide()
        if getattr(self,'parallel_workflow',False):
            r['generated_heads'] = [{'head':p['head'],'gid':p['gid']} for p in committed if p['gid'] in r['generated']]
        self.review.replace(committed,'本次已保存分配结果')
        total = len(self.heads) if self.replace_allocations and not self.batch_id else len(plans)
        self.scope_hint.setText(f'已保存分配 {len(committed)} 张 · 未保存 {total-len(committed)} 张')
        self.summary.setText(f"已保存 {len(committed)} / {total} 张仓单。取消、跳过、待刷新及失败的仓单未计入上方已保存结果。")
        self.batch_id=r.get('batch_id',self.batch_id);self.receipt=r
        if committed and hasattr(self, 'visit'):
            self.visit.end(f'本次已保存分配 {len(committed)} 张。打开只读结果，不重新取库存。', r)
        message=batches.receipt_summary(r)
        if r['cancelled']:
            message += ' · 已停止剩余任务'
        if r['errors']:
            failures={number:x['error'] for x in r['errors'] for number in x['orders']}
            for row in range(self.order_list.count()):
                item=self.order_list.item(row)
                h=item.data(Qt.ItemDataRole.UserRole)
                if h['number'] in failures:
                    text=h['number']+' · '+h.get('name',h['store'])+' · '+h['warehouse']+' · '+failures[h['number']]
                    item.setText(text)
                    item.setToolTip(text)
        details = ('首项 '+r['errors'][0]['error']+'。详见资料与分配顺序。' if r['errors'] and not r.get('retry_at') else '')
        payment_note = '旧付款事实保留。请进入付款核对，按实际付款资料重新确认。' if r.get('recheck_payment') else ''
        self.status.setText('\n'.join(filter(None,(message,batches.review_instructions(r),details,payment_note,r.get('audit_warning')))))
        self.describe()
        if self.stock_failures:
            r['completed_stock_scope']=[(p['head']['oid'],p['head']['warehouse']) for p in committed]
            self.status.setText(self.status.text()+'\n'+'、'.join(self.stock_failures)+'库存待刷新。返回列表后可继续所选仓单。')
        if r.get('recovery_warning'):self.status.setText(self.status.text()+'\n'+r['recovery_warning']+('，可离开本页，请保持补货助手运行。' if r.get('retry_at') else '；点击“恢复分配状态”，已保存订单不重做。'))
    def recover_state(self):
        if self.stock_busy():return
        bid=self.batch_id or (self.plan or {}).get('payload',{}).get('batch_id')
        if not bid:
            self.status.setText('尚未建立分配批次，可重新预览；没有执行库存分配。');return
        try:
            r=run(self,batches.recover_batch,(self.path,bid),'核对已保存结果并恢复分配状态')
            if self.host.closing:return
            self.batch_id=bid;self.receipt=r
            for gid in r['generated']:
                p=service.get(self.path,gid)
                self.saved_order({'positive':True,'gid':gid,'number':p['head']['number']})
            self.status.setText(r['message']);self.plan=None;self.generate_btn.setEnabled(False)
        except Exception as exc:warn(self,exc)
    def continue_platform(self):
        if (self.worker or self.export_worker or not self.receipt or not self.receipt['generated']
                or self.receipt.get('recheck_payment')):
            return
        self.receipt['prepare_platform'] = True
        if getattr(self,'parallel_workflow',False):
            self.publish_receipt()
        else:
            self.accept()

    def publish_receipt(self):
        receipt = self.receipt
        if receipt is None:
            return
        stage = (id(receipt), bool(receipt.get('prepare_platform')))
        if stage != getattr(self,'sent_receipt',None):
            self.sent_receipt = stage
            self.on_receipt(receipt)

    def worker_finished(self):
        self.close_button.setText('关闭')
        w=self.worker;self.worker=None;w.deleteLater();self.committing=False;self.stop_btn.setEnabled(False)
        for b in (self.preview_btn,self.update_btn,self.default_btn,self.order_mode,self.restore_order_btn,self.correction,self.order_list,self.auto_export,self.sync_btn,self.evidence_btn):b.setEnabled(True)
        self.apply_mode();self.bar.hide();self.completed_selection()
        self.plan=None;self.generate_btn.setEnabled(False)
        if getattr(self,'parallel_workflow',False):
            if self.guided and self.receipt and self.receipt['generated'] and not self.receipt.get('recheck_payment'):
                self.next_platform.show()
                if not self.receipt['cancelled'] and not self.receipt.get('finalization_pending') and (self.fresh or not self.replace_allocations):
                    self.receipt['prepare_platform'] = True
                    self.next_platform.hide()
            self.publish_receipt()
            if (self.guided and self.receipt and self.receipt.get('prepare_platform')
                    and not self.receipt['errors'] and not self.stock_failures and not self.export_worker
                    and not self.auto_export.isChecked() and not self.host.closing):
                self._completed = True
                self.accept()
            return
        if self.close_pending and not self.export_worker:self._completed=True;self.accept()
        elif (self.guided and not self.export_worker and self.receipt and self.receipt['generated']
              and not self.receipt.get('recheck_payment') and not self.host.closing):
            if self.receipt['errors'] or self.receipt['cancelled'] or self.stock_failures or (self.replace_allocations and not self.fresh):
                self.next_platform.show()
            else:
                self.continue_platform()
    def stop(self):
        if self.committing:return
        self.stop_requested=True
        if self.worker:self.worker.cancel.set()
        if self.export_worker:self.export_worker.cancel.set()
        self.export_queue.clear();self.status.setText('已请求停止；保留已提交单和已导出文件。');self.stop_btn.setEnabled(False)
    def gids(self):return [i.data(Qt.ItemDataRole.UserRole) for i in self.completed.selectedItems()]
    def export_saved(self):
        ids=self.gids()
        if not ids:QMessageBox.information(self,'请选择已生成单','在下方完成列表选择要导出的订单，可多选。');return
        self.folder=export_locations.initial_directory(self);self.export_queue.extend(g for g in ids if g not in self.export_queue);self.dispatch_export()
    def reject(self):
        if getattr(self,'parallel_workflow',False) and self.stock_busy():
            self.hide()
            return
        if self.stock_busy():
            if self.host.closing:
                self.close_pending=True
                self.stop()
            else:
                self.status.setText('正在前台办理，请保持窗口打开。需要停止时请点“停止剩余任务”，已保存结果保留。')
            return
        self._completed=True
        super().reject()
    def closeEvent(self,event):
        if self.stock_busy():
            self.reject();event.ignore()
        elif getattr(self,'parallel_workflow',False):
            self.reject();event.accept()
        else:self._completed=True;event.accept()


def generate(parent,host,heads,batch_id=None,correction=False,*,fresh=False,guided=False,on_receipt=None,
             automatic_versions=(), recovered_stock=None, recovered_manual=False, replacements=None):
    if not heads:QMessageBox.information(parent,'请选择订单','先勾选要生成的店仓订单。');return
    def new_dialog(owner):
        dialog = GenerationDialog(owner,host,heads,batch_id,correction,fresh=fresh,guided=guided)
        if fresh and not batch_id:
            from allocation_visit import PreviewScope
            dialog.preview_scope = PreviewScope(automatic_versions, replacements)
        if recovered_stock:
            if recovered_manual:
                dialog.order_mode.setCurrentIndex(1)
            dialog.stock_receipts = dict(recovered_stock)
            dialog.setWindowTitle('仅继续库存已恢复的仓单')
        return dialog
    center = getattr(host,'production_tasks',None)
    if center and on_receipt is not None:
        from order_keys import execution_reference
        if fresh and not batch_id and not correction and not recovered_stock:
            from allocation_visit import shared_preview
            try:
                existing = shared_preview(center, heads, automatic_versions, replacements)
            except (OSError, sqlite3.Error, ValueError) as exc:
                center.notice('请核对原分配预览', str(exc))
                return
            if existing is not None:
                if automatic_versions:
                    return existing
                return existing.visit()
        key = ('allocation',batch_id,correction,tuple(execution_reference(h) for h in heads), automatic_versions)
        if recovered_stock:
            key += (tuple(sorted((wh,r['apply_id']) for wh,r in recovered_stock.items())),)
        from allocation_visit import AllocationVisit
        def create():
            reopen = AllocationVisit(center, key, heads)
            dialog = new_dialog(host)
            dialog.parallel_workflow = True
            dialog.task_scope = f'{len(heads)} 张仓单'
            dialog.return_task = dialog.visit = reopen
            dialog.finished.connect(lambda _: reopen.end('原预览已关闭，请从订单跟踪继续未完成仓单。'))
            dialog.on_receipt = on_receipt
            dialog.allocation_owner = getattr(on_receipt, '__self__', None)
            if automatic_versions:
                configure_automatic_preview(dialog, center, key, heads, reopen, on_receipt)
            return dialog
        return center.show_view(key, create, visible=not automatic_versions)
    d=new_dialog(parent);previous=getattr(host,'_large_io_dialog',None);host._large_io_dialog=d
    try:
        d.exec()
        return d.receipt
    finally:
        host._large_io_dialog=previous
        d.deleteLater()
        if host.closing:QTimer.singleShot(0,host.close)


def retire_automatic_previews(center, changed):
    """Retire only affected draft members. Never mutate an in-flight confirmation."""
    stale={center.allocation_pending[ref] for ref in changed if ref in center.allocation_pending}
    if not stale:
        return
    for ref,key in list(center.allocation_pending.items()):
        if ref in changed:
            center.allocation_pending.pop(ref)
    for key in stale:
        center.decisions.pop(key,None)
        dialog=center.views.get(key)
        scope=getattr(dialog,'preview_scope',None)
        if scope and not dialog.receipt and key in center.allocation_pending.values():
            scope.updated=scope.updated.union(changed.intersection(scope.versions))
            if dialog.stock_busy():
                # preview_ready validates the original order before announcing
                # it; a running writer checks each version in its transaction.
                continue
            if dialog.plan:
                try:
                    dialog.validate_displayed_preview()
                    dialog.preview_ready()
                    continue
                except (OSError,ValueError,sqlite3.Error):
                    pass
        for ref in tuple(center.allocation_pending):
            if center.allocation_pending.get(ref)==key:
                center.allocation_pending.pop(ref)
        center.allocation_routes.pop(key,None)
        if dialog is not None and not dialog.receipt:
            if getattr(dialog, 'preview_scope', None):
                dialog.preview_scope.retired.set()
            if hasattr(dialog, 'visit'):
                dialog.visit.end('原需求已变更，此分配预览已失效。')
            dialog.plan = None
            dialog.generate_btn.setEnabled(False)
            dialog.status.setText('本批需求已更新，原预览失效。请在库存分配重新核对仍有需求的仓单。')
    center.decisions_changed.emit()


def configure_automatic_preview(dialog, center, key, heads, reopen, saved):
    from business_decisions import Decision

    refs = [(head['oid'], head['warehouse']) for head in heads]
    for ref in refs:
        center.allocation_pending[ref] = key
    center.allocation_routes[key] = reopen
    dialog.background_preview = True

    def current():
        live=[r for r in refs if r not in dialog.preview_scope.updated]
        return (bool(live) and center.views.get(key) is dialog and not dialog.receipt and
                all(center.allocation_pending.get(ref) == key for ref in live))

    def ready():
        if not current():
            dialog.generate_btn.setEnabled(False)
            dialog.plan = None
            if hasattr(dialog, 'visit'):
                dialog.visit.end('原需求已变更，此分配预览已失效。')
            dialog.status.setText('本批已有更新的运营需求，打开当前有效分配预览。')
            return
        if dialog.plan and dialog.preview_scope.updated:
            try:
                dialog.validate_displayed_preview()
            except (OSError,ValueError,sqlite3.Error) as exc:
                dialog.preview_failed(str(exc))
        plan = (dialog.plan or {}).get('payload', {})
        accepted = len(plan.get('plans', ()))
        action = '确认库存分配' if accepted else '核对库存分配范围'
        title = '库存分配预览待确认' if accepted else '库存分配需处理'
        scope = f'{accepted} 张可确认 · {len(heads) - accepted} 张待核' if accepted else dialog.status.text()
        scope = '、'.join(sorted({h['warehouse'] for h in heads})) + ' · ' + scope
        center.publish_decision(Decision(key, title, scope, action, reopen, notice=True), current)

    def release():
        for ref in refs:
            if center.allocation_pending.get(ref) == key:
                center.allocation_pending.pop(ref)
        center.allocation_routes.pop(key, None)
        center.decisions_changed.emit()

    def on_saved(receipt):
        for page in getattr(getattr(dialog.host, 'fulfillment', None), 'pages', {}).values():
            bridge = getattr(page, 'layout_bridge', None)
            if hasattr(bridge, 'advance_after_allocation'):
                bridge.advance_after_allocation(key[4], receipt)
        release()
        saved(receipt)

    dialog.preview_ready = ready
    dialog.on_receipt = on_saved
    dialog.finished.connect(lambda _: release())


def reconcile_legacy_orders(parent,host,gids):
    """Release an existing local mark after the operator has verified the original order."""
    if not gids:return False
    title='核对历史下单标记'
    reason,ok=QInputDialog.getText(parent,title,'请先在聚水潭核实原单已撤销或无需执行，再填写核对依据。本次仅更正本地历史标记。')
    if not ok:return False
    if not reason.strip():
        QMessageBox.information(parent,title,'请填写原单处理结果和核对依据。')
        return False
    if not confirm(parent,title,f'确认更正 {len(gids)} 张仓单的历史下单标记？已有付款或收货记录须通过对应环节核对。'):return False
    try:
        run(parent,service.lock,(host.work_repository.path,gids,reason,True),'更正历史下单标记')
    except Exception as exc:
        warn(parent,exc)
        return False
    return True


def _withdraw_unsent_evidence(parent, candidates):
    """Collect a first-hand observation for the operator's exact checked scope."""
    d = QDialog(parent); d.setWindowTitle('补记最终导入未发送'); d.resize(825,540)
    v = QVBoxLayout(d)
    v.addWidget(label('勾选原作业负责人能确认从未发送最终导入的仓单，并记录核对人及依据。'))
    options = QListWidget()
    for row in candidates:
        item = QListWidgetItem(row['head']['number']+' · '+row['head']['warehouse']+' · '+row['online'])
        item.setData(Qt.ItemDataRole.UserRole,row)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
        options.addItem(item)
    v.addWidget(options,1)
    def choose_all():
        for i in range(options.count()):
            options.item(i).setCheckState(Qt.CheckState.Checked)
    v.addWidget(button('勾选本列表全部',choose_all))
    operator = QLineEdit(); operator.setPlaceholderText('核对人'); operator.setAccessibleName('核对人')
    basis = QLineEdit(); basis.setPlaceholderText('核对依据，如原作业由本人操作并停在平台预览')
    basis.setAccessibleName('未发送核对依据')
    operator.setMaxLength(80); basis.setMaxLength(500)
    v.addWidget(operator); v.addWidget(basis)
    statement = QCheckBox('我已核实所勾选仓单从未发送最终导入，也未从网页或其他入口导入。')
    v.addWidget(statement)
    actions = QHBoxLayout()
    cancel = button('取消',d.reject); cancel.setDefault(True); actions.addWidget(cancel)
    apply = button('加入撤销清单',d.accept,True); actions.addWidget(apply); v.addLayout(actions)
    def selected():
        return [options.item(i).data(Qt.ItemDataRole.UserRole) for i in range(options.count())
                if options.item(i).checkState()==Qt.CheckState.Checked]
    def controls(*_):
        apply.setEnabled(statement.isChecked() and bool(selected()) and bool(operator.text().strip())
                         and len(basis.text().strip())>=2)
    options.itemChanged.connect(controls); statement.toggled.connect(controls)
    operator.textChanged.connect(controls); basis.textChanged.connect(controls); controls()
    try:
        if d.exec()==QDialog.DialogCode.Accepted:
            from jst_withdrawal import confirm_unsent
            return {row['online']:confirm_unsent(row,operator.text().strip(),basis.text().strip()) for row in selected()}
        return {}
    finally:
        d.deleteLater()


def cancel_orders(parent,host,heads):
    from catalog_session_ui import manager
    from interaction_ui import show_rows
    from table_readability import fit_window
    import jst_withdrawal
    from runtime_support import Cancelled

    path = host.work_repository.path
    owner = manager(host).session
    title = '撤销未下单生成单'
    decisions = {'ready':'可撤销','platform':'需先取消平台原单',
                 'cancelled':'已取消，转原单重做','blocked':'证据不足或待处理'}
    try:
        checked = run(parent,jst_withdrawal.preview,(path,heads,owner),'逐单核对原聚水潭订单')
        d = QDialog(parent); d.setWindowTitle(title); fit_window(d,1250,700)
        v = QVBoxLayout(d)
        note = label(''); v.addWidget(note)
        table, model = grid(d, ('补货单号','原仓及企业','聚水潭店铺','线上单号','核对结果','将释放占用','依据或阻塞'))
        table.setProperty('wrap_business_rows',True)
        table.reading_controller.apply()
        for i, width in enumerate((157,137,137,218,112,96)):
            table.setColumnWidth(i,width)
        header = table.horizontalHeader()
        table.verticalHeader().setSectionResizeMode(header.ResizeMode.ResizeToContents)
        v.addWidget(table,1)
        def quantities(index):
            row = checked[index.row()]
            if row['result']=='ready':
                show_rows(d,'将释放的商品占用 · '+row['head']['number'],('商品编码','占用数量'),
                          list(row['stamp']['reserved'].items()))
        table.doubleClicked.connect(quantities)
        reason = QLineEdit('按最新库存重新分配'); reason.setAccessibleName('撤销原因')
        reason.setPlaceholderText('填写本次撤销原因'); v.addWidget(reason)
        actions = QHBoxLayout()
        close = button('取消',d.reject); close.setDefault(True); actions.addWidget(close)
        def record_unsent():
            try:
                additions = _withdraw_unsent_evidence(d, [r for r in checked if r.get('attestable') and r['result']=='blocked'])
            except ValueError as exc:
                warn(d,exc); return
            if additions:
                checked[:] = [additions.get(r['online'],r) for r in checked]
                refresh()
        attach = button('补记未发送凭据',record_unsent); actions.addWidget(attach)
        apply = button('确认撤销',d.accept,True); actions.addWidget(apply); v.addLayout(actions)
        approved = []
        def refresh():
            approved[:] = [r for r in checked if r['result']=='ready']
            rows = []
            for r in checked:
                h = r['head']
                release = '—'
                if r['result']=='ready':
                    reserved = r['stamp']['reserved']
                    amount = service.allocation.text(sum((Decimal(q) for q in reserved.values()),Decimal(0)))
                    release = f'{len(reserved)}款 / {amount}件'
                rows.append((h['number'],h['warehouse']+'\n'+(r['company'] or '企业待核'),
                             r['shop'] or '—',r['online'] or '—',decisions[r['result']],release,r['message']))
            model.replace(rows)
            note.setText(f'已核对 {len(checked)} 张仓单，可撤销 {len(approved)} 张。确认后复查可撤销清单，释放对应占用。'
                         '双击可撤销行查看逐款占用。')
            reason.setVisible(bool(approved))
            apply.setVisible(bool(approved)); apply.setText(f'确认撤销 {len(approved)} 张')
            apply.setEnabled(bool(reason.text().strip()))
            attach.setVisible(any(r.get('attestable') and r['result']=='blocked' for r in checked))
        reason.textChanged.connect(lambda value:apply.setEnabled(bool(value.strip())))
        refresh()
        try:
            accepted = d.exec()==QDialog.DialogCode.Accepted
            entered = reason.text()
        finally:
            d.deleteLater()
        if accepted and approved and not host.closing:
            return run(parent,jst_withdrawal.withdraw,(path,approved,entered,owner),'复查并撤销所确认仓单')
    except Cancelled:
        return None
    except Exception as exc:
        warn(parent,exc)
    return None


def detail(parent,host,heads,*,frozen_gids=()):
    try:
        gids=frozen_gids or run(parent,selected_ids,(host.work_repository.path,heads),'读取聚水潭订单')
        if not gids:raise ValueError('所选单尚未生成')
        d=QDialog(parent);d.setWindowTitle('聚水潭分配依据 · 门店汇总');d.resize(1250,820);v=QVBoxLayout(d)
        note=label('','muted');note.setWordWrap(True)
        review=AllocationReview(d);v.addWidget(review,1)
        v.addWidget(label('当时资料原件：选择对应仓单后下载，不使用当前资料替代。','muted'));choice=QComboBox();v.addWidget(choice);v.addWidget(note)
        from allocation_visit import saved_details
        from PySide6.QtWidgets import QPlainTextEdit
        links = QPlainTextEdit(d)
        links.setAccessibleName('原分配对应的平台单据')
        links.setReadOnly(True)
        links.setMaximumHeight(80)
        v.addWidget(links)
        values, references = run(parent,saved_details,(host.work_repository.path,gids),'读取原分配和本地平台记录')
        def load(i):
            links.setPlainText(references[i])
            p=values[i];note.setText(p['head']['number']+' · '+p['head']['warehouse']+' · 生成 '+p['saved']+' · 资料 '+p['catalog'].get('source_path',''))
        for p in values:
            choice.addItem(p['head']['number'])
        choice.currentIndexChanged.connect(load);load(0);review.replace(values,'所选已生成仓单（历史分配结果）',saved=True)
        def source():
            target,_=export_locations.save_file(d,'下载当时仓商品资料原表','当时仓商品资料.xlsx','Excel (*.xlsx)')
            if target:
                try:run(d,service.export_source,(host.work_repository.path,gids[choice.currentIndex()],target),'读取当时原件')
                except Exception as exc:warn(d,exc)
        v.addWidget(button('下载当时仓商品资料原表',source));v.addWidget(button('关闭',d.accept));d.exec();d.deleteLater()
    except Exception as exc:warn(parent,exc)


class Logs(QDialog):
    def __init__(self,parent,host,start,end,*,search=''):
        super().__init__(parent)
        from joined_filter_ui import FilterBar,business_grid
        from joined_journal import FIELDS
        self.host=host
        self.start,self.end=start,end
        self.page=self.count=0
        self.snapshot=None
        self.records=[]
        self.setWindowTitle('日批次作业日志')
        self.resize(1120,720)
        v=QVBoxLayout(self)
        self.search=QLineEdit(search)
        self.search.setPlaceholderText('门店编码 / 补货单号 / 仓 / 动作 / 结果（多词全含，与下方组合同时满足）')
        self.search.setClearButtonEnabled(True)
        v.addWidget(self.search)
        row=QHBoxLayout()
        self.previous=button('上一页',lambda:self.turn(-1))
        self.next=button('下一页',lambda:self.turn(1))
        self.export_button=button('导出当前查询日志',self.export)
        self.summary=label('首次查询中…','muted')
        self.summary.setWordWrap(True)
        row.addWidget(button('查询',self.query))
        row.addWidget(self.previous)
        row.addWidget(self.next)
        row.addWidget(self.summary,1)
        row.addWidget(self.export_button)
        v.addLayout(row)
        self.table,self.model=grid(self,['业务日期','操作时间','门店','仓','单号','环节','动作'])
        self.joined=FilterBar('operations.journal',FIELDS,self,table=self.table,pins=('warehouse','action'),
                              scope_note='原日期范围内 · 上方关键词全含 · 按完整查询导出',
                              as_of=end or None,deferred=True)
        self.joined.changed.connect(self.query)
        v.addWidget(self.joined)
        v.addWidget(self.table,1)
        from business_presenter import HEADERS
        self.technical=QCheckBox('展开完整技术字段')
        v.addWidget(self.technical)
        self.technical.toggled.connect(lambda *_:self.show_detail(self.table.currentIndex()))
        self.detail,self.detail_model=grid(self,HEADERS)
        v.addWidget(self.detail,1)
        self.detail_filters=business_grid('operations.journal.event',self,v,self.detail,'当前事件明细 · 不影响上方日志及导出')
        self.table.clicked.connect(self.show_detail)
        self.search.returnPressed.connect(self.query)
        self.search.textChanged.connect(self.update_state)
        self.update_state()
        QTimer.singleShot(0,self,self.query)

    def update_state(self,*_):
        valid=self.snapshot is not None and not self.joined.session.error
        changed=valid and self.search.text()!=self.snapshot.text
        ready=valid and not changed
        self.previous.setEnabled(ready and self.page>0)
        self.next.setEnabled(ready and (self.page+1)*50<self.count)
        self.export_button.setEnabled(ready and self.count>0)
        if not valid:
            self.summary.setText('查询未完成，请重新查询' if not self.records else '查询未完成，仍显示上次结果')
        elif changed:
            self.summary.setText('关键词有修改，请查询后再翻页或导出')
        else:
            self.summary.setText(f'第 {self.page+1} 页 · 共 {self.count:,} 条 · 导出全部命中日志')

    def turn(self,delta):
        self.query(page=max(0,self.page+delta))

    def query(self,*_,page=0):
        from business_log_views import log_page
        from joined_journal import condition
        from joined_filter import Outcome
        try:
            attempt=condition(self.search.text(),self.joined.plan)
            result=run(self,log_page,(self.host.work_repository.path,self.start,self.end,attempt,page),'查询批次日志')
            rows=result['rows']
            self.model.replace([[r.get('display_name',r['store']) if k=='store' else r[k]
                                 for k in ('day','at','store','warehouse','number','group','action')] for r in rows])
            self.detail_model.replace([])
            self.records=rows
            self.page,self.count=result['page'],result['count']
            self.snapshot=condition(attempt.text,self.joined.plan,result['signature'])
            # No checkbox or business action on this read-only page. Only counts travel.
            self.joined.accept(Outcome(range(self.count),range(self.count,self.count+result['pending']),result['total']))
            self.setWindowTitle(f'日批次作业日志 · 共{self.count}条 · 第{self.page+1}页，每页50条；导出包含全部查询结果')
        except Exception as exc:
            self.joined.fail(str(exc))
            warn(self,exc)
        finally:self.update_state()

    def show_detail(self,index):
        if not index.isValid():return
        from business_log_views import detail_rows
        r=self.records[self.model.indices[index.row()]]
        self.detail_model.replace(detail_rows(r['detail'],self.technical.isChecked()))

    def export(self):
        self.update_state()
        if not self.export_button.isEnabled():return
        saved=self.snapshot
        p,_=export_locations.save_file(self,'导出批次作业日志','批次作业日志.xlsx','Excel (*.xlsx)')
        if p:
            try:run(self,daily_batch.export_logs,(self.host.work_repository.path,p,self.start,self.end,saved),'导出日志')
            except Exception as exc:warn(self,exc)
