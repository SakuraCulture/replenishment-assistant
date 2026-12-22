"""Qt selection, confirmation and task results for 聚水潭 automatic orders."""
from decimal import Decimal
import sqlite3
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QAbstractScrollArea, QComboBox, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QLineEdit, QMenu, QMessageBox, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout)

from business_ui import grid, run
from interaction_ui import confirm, review_rows
from app_defaults import WAREHOUSES
import jst_auto_order as service
from jst_auto_order_store import RELEASED, STAGES, list_orders, save_profiles
from jst_auto_order_template import CONTACT
import jst_delivery_profiles as delivery
import jst_delivery_profiles_xlsx as delivery_xlsx
from jst_order_dialogs import failure_rows, show_job_details
from runtime_support import Cancelled
from table_readability import fit_window
from ui_controls import button, label


def notify(parent, fn):
    try:
        return fn()
    except Cancelled:
        return None
    except (ValueError, RuntimeError, OSError) as exc:
        QMessageBox.warning(parent,'聚水潭自动下单',str(exc))


class DeliveryReview(QDialog):
    def __init__(self, parent, names, changes):
        super().__init__(parent)
        self.setWindowTitle('核对配送资料变更')
        self.resize(1060,460)
        root=QVBoxLayout(self)
        root.addWidget(label(f'共 {len(changes)} 份门店仓资料有修改。请核对后保存。'))
        rows=[]
        for change in changes:
            code=change['store']
            for field,(_,title) in CONTACT.items():
                before,after=change['before'][field],change['after'][field]
                if before!=after:
                    rows.append((change['row'],names.get(code) or code,code,change['warehouse'],title,before or '—',after or '—'))
        table,_=grid(self,('Excel 行','门店','门店编码','供货仓','字段','原值','新值'),rows)
        for i,width in enumerate((72,156,150,88,120,235,235)):
            table.setColumnWidth(i,width)
        root.addWidget(table,1)
        controls=QHBoxLayout()
        controls.addWidget(button('取消',self.reject))
        controls.addWidget(button('确认批量保存',self.accept,True))
        root.addLayout(controls)


class Profiles(QDialog):
    def __init__(self,parent,host,known,data,first=None):
        super().__init__(parent)
        self.host=host
        self.path=host.work_repository.path
        self.known=known
        self.records=data['records']
        self.keys=[(code,warehouse) for code in sorted(data['names']) for warehouse in WAREHOUSES]
        self.setWindowTitle('聚水潭买家和收货资料')
        self.resize(690,440)
        root=QVBoxLayout(self)
        hint=label('下载空白模板或导出已有资料，填写后批量导入。空白字段保留原值。','muted')
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.scope=QComboBox()
        for code,warehouse in self.keys:
            name=data['names'][code]
            display=f'{name} ({code})' if name else code
            self.scope.addItem(f'{display} / {warehouse}')
        if first in self.keys:
            self.scope.setCurrentIndex(self.keys.index(first))
        root.addWidget(self.scope)
        form=QFormLayout()
        self.fields={}
        for key,(_,name) in CONTACT.items():
            field=QLineEdit()
            field.setMaxLength(delivery.ADDRESS_LIMIT if key=='address' else delivery.TEXT_LIMIT)
            self.fields[key]=field
            form.addRow(name,field)
        root.addLayout(form)
        self.status=label('','muted')
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        actions=QHBoxLayout()
        actions.addWidget(button('下载导入模板',self.template_file))
        export_btn=button('导出两仓配送资料表',self.export_file)
        import_btn=button('批量导入配送资料',self.import_file)
        actions.addWidget(export_btn)
        actions.addWidget(import_btn)
        root.addLayout(actions)
        row=QHBoxLayout()
        row.addWidget(button('聚水潭店铺名称维护',self.open_shop_names))
        row.addStretch()
        save_btn=button('保存本仓收货资料',self.save,True)
        row.addWidget(save_btn)
        row.addWidget(button('关闭',self.reject))
        root.addLayout(row)
        self.scope.currentIndexChanged.connect(self.reload)
        if self.keys:
            self.reload()
            if data['warning']:
                self.status.setText(data['warning'])
        else:
            for widget in (self.scope,export_btn,import_btn,save_btn,*self.fields.values()):
                widget.setEnabled(False)
            self.status.setText('可先下载导入模板。维护门店目录后，按门店编码批量导入。')

    def key(self):
        return self.keys[self.scope.currentIndex()]

    def reload(self):
        values=(self.records.get(self.key()) or {}).get('values',{})
        for name,field in self.fields.items():
            field.setText(values.get(name,''))
        self.status.setText('当前门店仓的收货资料')

    def save(self):
        key=self.key()
        values={name:field.text() for name,field in self.fields.items()}
        expected=(self.records.get(key) or {}).get('version')
        result=notify(self,lambda:run(self,delivery.save_profile,(self.path,*key,values,expected),'保存收货资料'))
        if result:
            self.records[key]=result
            self.reload()
            self.status.setText('已保存当前门店仓的收货资料')

    def export_file(self):
        path,_=QFileDialog.getSaveFileName(self,'导出两仓配送资料表','聚水潭配送资料维护.xlsx','Excel (*.xlsx)')
        if path:
            self.export_path(path if Path(path).suffix else path+'.xlsx')

    def template_file(self):
        path,_=QFileDialog.getSaveFileName(self,'下载配送资料导入模板','聚水潭配送资料导入模板.xlsx','Excel (*.xlsx)')
        if path:
            self.template_path(path if Path(path).suffix else path+'.xlsx')

    def template_path(self,path):
        result=notify(self,lambda:run(self,delivery_xlsx.download_template,(path,),'下载配送资料导入模板'))
        if result:
            self.status.setText('已保存空白导入模板，请按“填写说明”录入配送资料。')
        return bool(result)

    def export_path(self,path):
        def export():
            data=run(self,delivery.directory,(self.path,self.known),'读取配送资料')
            return run(self,delivery_xlsx.export,(path,data),'导出两仓配送资料表')

        if notify(self,export):
            self.status.setText('已导出两仓配送资料表，修改后可批量导入。')
            return True
        return False

    def import_file(self):
        path,_=QFileDialog.getOpenFileName(self,'导入配送资料表','','Excel (*.xlsx)')
        if path:
            self.import_path(path)

    def import_path(self,path):
        old=(self.records.get(self.key()) or {}).get('values',{})
        if any(field.text()!=old.get(key,'') for key,field in self.fields.items()):
            self.status.setText('请先保存当前表单，或切换门店仓后再导入。')
            return False

        def import_changes():
            data=run(self,delivery.directory,(self.path,self.known),'读取当前配送资料')
            changes=run(self,delivery_xlsx.plan,(path,data),'核对配送资料表')
            if getattr(self.host,'closing',False):
                return None
            if not changes:
                self.status.setText('表格没有需要保存的配送资料变更。')
                return None
            dialog=DeliveryReview(self,data['names'],changes)
            try:
                accepted=dialog.exec()==QDialog.DialogCode.Accepted
            finally:
                dialog.deleteLater()
            if not accepted or getattr(self.host,'closing',False):
                return None
            saved=run(self,save_profiles,(self.path,changes),'保存本批配送资料')
            return {**data['records'],**saved},len(saved)

        result=notify(self,import_changes)
        if result:
            self.records,count=result
            self.reload()
            self.status.setText(f'已批量保存 {count} 份门店仓配送资料。')
        return bool(result)

    def open_shop_names(self):
        from payment_shop_names_ui import open_names
        open_names(self,self.host)


def profiles(parent,host,heads=(), *, focus=None):
    if getattr(host,'closing',False):
        return
    known={code:state.get('name',code) for code,state in getattr(host,'states',{}).items()}
    for head in heads:
        known[head['store']]=head.get('name') or known.get(head['store'],'')
    data=notify(parent,lambda:run(parent,delivery.directory,(host.work_repository.path,known),'读取门店与配送资料'))
    if data is None or getattr(host,'closing',False):
        return
    first=(heads[0]['store'],heads[0]['warehouse']) if heads else focus
    dialog=Profiles(parent,host,known,data,first)
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()


class Orders(QDialog):
    def __init__(self,parent,host,focus=(),failures=(),*,guided=False,warehouse_scope=None):
        super().__init__(parent)
        self.path=host.work_repository.path
        self.host=host
        self.focus=list(focus)
        self.warehouse_scope = None if warehouse_scope is None else frozenset(warehouse_scope)
        self.guided = guided
        self.records=[]
        self.visible_count=0
        self.busy=False
        self.initial=True
        self.redo_target=None
        self.batch_redo_targets=[]
        self.setWindowTitle('聚水潭自动下单')
        self.setObjectName('jstAutomaticOrders')
        fit_window(self,1280,650)
        self.setMinimumSize(640,360)
        pane=QVBoxLayout(self)
        policy=QSizePolicy.Policy
        instruction=label('聚水潭的「已付款待审核」表示导入完成。实际付款由业务在付款核对中确认。','muted')
        instruction.setWordWrap(False)
        instruction.setSizePolicy(policy.Ignored,policy.Fixed)
        pane.addWidget(instruction)
        self.scope_hint = label('', 'muted')
        self.scope_hint.setWordWrap(True)
        self.scope_hint.setVisible(self.warehouse_scope is not None)
        pane.addWidget(self.scope_hint)

        filters=QHBoxLayout()
        self.search=QLineEdit()
        self.search.setPlaceholderText('搜索门店、补货单号、线上号或内部单号')
        self.search.setAccessibleName(self.search.placeholderText())
        self.search.setClearButtonEnabled(True)
        self.warehouse_filter=QComboBox()
        self.warehouse_filter.setAccessibleName('仓库筛选')
        self.warehouse_filter.addItem('全部仓')
        for warehouse in WAREHOUSES:
            self.warehouse_filter.addItem(warehouse,warehouse)
        self.status_filter=QComboBox()
        self.status_filter.setAccessibleName('下单状态筛选')
        self.status_filter.addItem('全部状态')
        self.status_filter.addItem('原单已取消（当前）','CANCELLED')
        self.status_filter.addItem('本机生成版本已变化','generation_changed')
        for stage,title in STAGES.items():
            if stage!='CANCELLED':
                self.status_filter.addItem(title,stage)
        self.status_filter.addItem('历史任务','history')
        filters.addWidget(self.search,1)
        filters.addWidget(self.warehouse_filter)
        filters.addWidget(self.status_filter)
        pane.addLayout(filters)

        toolbar=QHBoxLayout()
        toolbar.addWidget(button('勾选当前列表',lambda:self.select(True)))
        toolbar.addWidget(button('清空勾选',lambda:self.select(False)))
        toolbar.addWidget(button('刷新任务',self.reload))
        self.selection_hint=label('','muted')
        self.selection_hint.setWordWrap(False)
        self.selection_hint.setSizePolicy(policy.Ignored,policy.Fixed)
        toolbar.addWidget(self.selection_hint,1)
        self.more_btn=QPushButton('更多操作')
        self.more_menu=QMenu(self.more_btn)
        self.more_btn.setMenu(self.more_menu)
        toolbar.addWidget(self.more_btn)
        pane.addLayout(toolbar)

        self.authorization = label('', 'muted')
        self.authorization.setWordWrap(True)
        pane.addWidget(self.authorization)

        headers=('选择','门店','仓','补货单号','聚水潭店铺','款数','数量','分配金额','平台预览金额','金额差额','线上单号','内部单号','下单状态','付款资料','处理提示')
        self.table=QTableWidget(0,len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setSortingEnabled(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSizePolicy(policy.Expanding,policy.Expanding)
        self.table.setMinimumSize(0,0)
        self.table.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.table.verticalHeader().setDefaultSectionSize(max(27,self.table.fontMetrics().height()+9))
        for column,width in enumerate((50,147,64,177,110,54,68,99,106,91,188,105,135,125,290)):
            self.table.setColumnWidth(column,width)
        header = self.table.horizontalHeader()
        for visual, logical in enumerate((0,1,2,5,6,8,9,12,7,3,4,10,11,13,14)):
            header.moveSection(header.visualIndex(logical), visual)
        evidence_columns = (3,4,10,11,13,14)
        for column in evidence_columns:
            self.table.setColumnHidden(column, True)
        self.table.itemChanged.connect(self.controls)
        from joined_filter_ui import table_subset
        self.joined=table_subset('orders.jst.submit',self,pane,self.table,self.filter_rows,
                                 scope='仅办理可见勾选 · 预览和导入须单独确认')
        pane.addWidget(self.table,1)

        summary=QHBoxLayout()
        self.note=label('','muted')
        self.note.setWordWrap(False)
        self.note.setSizePolicy(policy.Ignored,policy.Fixed)
        summary.addWidget(self.note,1)
        self.details_btn=button('查看作业明细',self.show_details)
        summary.addWidget(self.details_btn)
        evidence = button('平台标识及依据', lambda: None)
        evidence.setCheckable(True)
        def toggle_evidence(enabled):
            for column in evidence_columns:
                self.table.setColumnHidden(column, not enabled)
        evidence.toggled.connect(toggle_evidence)
        summary.addWidget(evidence)
        pane.addLayout(summary)
        self.exception_hint = label('', 'muted')
        self.exception_hint.setWordWrap(True)
        self.exception_hint.hide()
        pane.addWidget(self.exception_hint)

        self.buttons={'probe':self.more_action('核对平台账号和店铺',lambda:self.perform('probe'))}
        self.export=self.more_action('保存核对用 XLS',self.save_file)
        self.redo_btn=self.more_action('核对取消并重做',self.redo)
        self.redo_btn.setToolTip('勾选一张或多张当前仓单，核实原单已取消后可确认登记重做。')
        self.redo_control = QToolButton(self)
        self.redo_control.setDefaultAction(self.redo_btn)
        self.redo_control.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        summary.addWidget(self.redo_control)
        self.batch_redo_btn=self.more_action('批量登记重做',self.batch_redo)
        self.manual_btn=self.more_action('人工处理',self.open_manual)
        self.fact_btn=self.more_action('人工确认取消或未成单',self.resolve_original)
        self.more_menu.addSeparator()
        self.allocation=self.more_action('补取付款资料并核对',self.pull_allocation)
        self.payment_history=self.more_action('历次付款资料',self.show_payment_history)
        import jst_fulfillment_jobs as fulfillment_jobs
        self.auto_allocation=self.more_menu.addAction('检查历史出库资料')
        self.auto_allocation.setCheckable(True)
        self.auto_allocation.setChecked(fulfillment_jobs.enabled(self.path))
        self.auto_allocation.toggled.connect(self.configure_allocation)

        footer=QHBoxLayout()
        for action,title in (('preview','更新平台预览'),('submit','确认提交平台订单'),('recover','核对原平台订单')):
            control=button(title,lambda checked=False,a=action:self.perform(a),action=='submit')
            self.buttons[action]=control
            footer.addWidget(control)
        footer.addStretch(1)
        self.close_btn=button('关闭',self.reject)
        self.close_btn.setText('关闭')
        footer.addWidget(self.close_btn)
        pane.addLayout(footer)

        self.search.textChanged.connect(self.filter_rows)
        self.warehouse_filter.currentIndexChanged.connect(self.filter_rows)
        self.status_filter.currentIndexChanged.connect(self.filter_rows)
        self.set_job(f'{len(failures)} 张制表待处理' if failures else '暂无作业结果',failure_rows(failures))
        self.reload()
        if guided:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0,self.preview_inherited)

    def preview_inherited(self):
        if not self.isVisible() or self.busy or not self.focus or self.host.closing:
            return
        rows = [r for r in self.selected() if r['online'] in self.focus]
        uncertain = [r for r in rows if r['stage'] in ('IMPORT_UNKNOWN', 'AUDIT_UNKNOWN')]
        fresh = [r for r in rows if r['stage'] == 'PREPARED']
        if uncertain:
            if getattr(self, 'parallel', False):
                self.pending_inherited = tuple(r['online'] for r in fresh)
            self.perform('recover', scoped=uncertain)
        if fresh and self.isVisible() and not self.host.closing:
            self.perform('preview', scoped=fresh)

    def more_action(self,title,callback):
        option=self.more_menu.addAction(title)
        option.triggered.connect(callback)
        return option

    def set_job(self,summary,rows=()):
        self.note.setText(summary)
        self.note.setToolTip(summary)
        self.job_rows=tuple(rows)
        self.details_btn.setEnabled(bool(self.job_rows))

    def show_details(self):
        if self.job_rows:
            show_job_details(self,self.job_rows)

    def remember_job(self,action,result,selected):
        by_online={r['online']:r for r in selected}
        details=[]
        for result_row in result:
            online=result_row['online']
            source=by_online.get(result_row.get('replaces',online),{})
            status=STAGES.get(result_row['stage'],'已核对') if action!='probe' else '核对通过'
            if not result_row['ok']:
                status='待处理' if result_row['stage']!='IMPORT_FAILED' else '导入失败'
            reason=result_row['reason']
            payment=(result_row.get('payment') or {}).get('message')
            if payment and payment!=reason:
                reason+='\n'+payment
            details.append((source.get('warehouse','—'),source.get('number','—'),online,status,reason))
        count=len(result)
        if action=='preview':
            previewed=sum(r.get('previewed',False) for r in result)
            ready=sum(r['ok'] and r['stage']=='PREVIEWED' and not r.get('internal') for r in result)
            summary=f'已预览 {previewed} 张 · 可确认导入 {ready} 张 · {count-ready} 张待处理'
        elif action=='probe':
            ready=sum(r['ok'] for r in result)
            summary=f'已核对账号及店铺 {ready} 张 · {count-ready} 张待处理'
        else:
            linked=sum(bool(r['ok'] and r.get('internal')) for r in result)
            what='导入结果' if action=='submit' else '原单'
            held=sum(bool(r.get('original_exception')) for r in result)
            if held:
                summary=(f'已核对{what} {count} 张 · 已关联 {linked} 张 · 平台原单异常待核 {held} 张'
                         f' · 其余待处理 {count-linked-held} 张。请核对原单，勿重复导入。')
            else:
                summary=f'已核对{what} {count} 张 · 查回 {linked} 张 · {count-linked} 张待处理'
        self.set_job(summary,details)

    def reload(self):
        chosen={r['online'] for r in self.selected(visible_only=False)}
        all_rows = list_orders(self.path, warehouse_scope=self.warehouse_scope)
        if self.warehouse_scope is not None:
            # Browsing the selected warehouse history is distinct from a guided
            # list of online numbers. Never promote an empty subset to "all".
            matched = len({(r['oid'],r['warehouse']) for r in all_rows})
            n = len(self.warehouse_scope)
            self.setWindowTitle(f'聚水潭自动下单 · 限定 {n} 张仓单')
            hint = f'仅查看所选 {n} 张仓单的任务及历史，已有记录 {matched} 张。'
            if not n:
                hint = '当前筛选内没有可用的勾选仓单。请返回列表重新选择。'
            elif matched < n:
                hint += f'另 {n-matched} 张暂无下单任务，请到「库存分配」查看制表原因或准备平台预览。'
            self.scope_hint.setText(hint)
        keyed={r['online']:r for r in all_rows}
        self.records=[keyed[key] for key in self.focus if key in keyed] if self.focus else all_rows
        from contextlib import closing
        import jst_fulfillment_store as fulfillment
        import work_repository as wr
        with closing(wr.read_connection(self.path)) as db:
            allocation={r['online']:fulfillment.current(db,r['online']) for r in self.records}
        self.payment_ready = {r['online'] for r in self.records if r['stage'] in ('IMPORTED', 'AUDITED')
                              and (allocation[r['online']] or {}).get('state') == 'READY'}
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.records))
        for i,r in enumerate(self.records):
            item=QTableWidgetItem()
            item.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r['online'] in chosen or self.initial and self.focus else Qt.CheckState.Unchecked)
            self.table.setItem(i,0,item)
            state=allocation[r['online']]
            labels={'READY':'待人工确认付款','WAIT_ALLOCATION':'等待实配','CANCELLED':'原单取消',
                    'WAIT_CONNECTION':'等待仓连接','SOURCE_UNVERIFIED':'来源待核','NEEDS_REVIEW':'付款资料待核',
                    'RETRY_PAYMENT_READ':'等待补取付款资料','PAYMENT_SOURCE_PENDING':'平台原单待核',
                    'MATCHES_PAYMENT':'沿用已确认付款'}
            payment_label = labels.get((state or {}).get('state'),'尚未拉取')
            reason = r['reason']
            if r.get('retained_allocation'):
                payment_label = '旧单付款资料'
            elif r.get('original_exception'):
                payment_label = '原单待核，暂不付款'
            elif r['stage'] not in ('IMPORT_UNKNOWN','IMPORT_FAILED'):
                reason = (state or {}).get('message') or reason
            values=(r['name'] or r['store'],r['warehouse'],r['number'],r['shop'],r['sku_count'],r['quantity'],
                    r['amount'],r['preview_amount'],self.amount_delta(r),r['online'],r['internal'],r['stage_label'],
                    payment_label,reason)
            for j,value in enumerate(values,1):
                cell=QTableWidgetItem(str(value if value is not None else '—'))
                cell.setToolTip(cell.text())
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsSelectable)
                self.table.setItem(i,j,cell)
        self.table.blockSignals(False)
        self.initial=False
        self.filter_rows()

    def filter_rows(self):
        warehouse=self.warehouse_filter.currentData()
        status=self.status_filter.currentData()
        tokens=self.search.text().casefold().split()
        keys=('name','store','shop','number','online','internal')
        eligible=[]
        for i,record in enumerate(self.records):
            visible=(not warehouse or record['warehouse']==warehouse) and self.matches_status(record,status)
            if visible and tokens:
                text=' '.join(str(record.get(key) or '') for key in keys).casefold()
                visible=all(token in text for token in tokens)
            if visible: eligible.append(i)
        self.visible_count=self.joined.restrict(eligible)
        self.controls()

    @staticmethod
    def matches_status(record,status):
        if status=='generation_changed':
            return not record['historical'] and (record.get('allocation_superseded')
                                                 or service.GENERATION_CHANGED in (record['reason'] or ''))
        if status=='history':
            return record['historical']
        if status=='CANCELLED':
            return record['stage']==status and not record['historical']
        return not status or record['stage']==status

    def selected(self, *, visible_only=True):
        return [record for i,record in enumerate(self.records)
                if (not visible_only or not self.table.isRowHidden(i))
                and (item:=self.table.item(i,0)) is not None and item.checkState()==Qt.CheckState.Checked]

    def select(self,wanted):
        state=Qt.CheckState.Checked if wanted else Qt.CheckState.Unchecked
        with QSignalBlocker(self.table):
            for i in range(self.table.rowCount()):
                if not wanted or not self.table.isRowHidden(i):
                    self.table.item(i,0).setCheckState(state)
        self.controls()

    def eligible(self,rows,action):
        if action=='preview':
            return [r for r in rows if r['stage'] in ('PREPARED','PREVIEWED','IMPORT_UNKNOWN','IMPORT_FAILED')
                    and not (r['historical'] or r['internal'] or r.get('allocation_superseded') or r.get('original_exception') or r['import_outcome']=='accepted')]
        if action=='submit':
            return [r for r in rows if r['stage']=='PREVIEWED'
                    and not (r['historical'] or r['internal'] or r.get('allocation_superseded'))]
        if action=='recover':
            return [r for r in rows if r['stage'] in RELEASED and r['stage']!='MANUAL_HANDOFF']
        if action=='redo':
            return [r for r in rows if not r.get('historical') and r['stage']!='MANUAL_HANDOFF']
        return rows

    def controls(self,*_):
        rows=self.selected()
        stages={r['stage'] for r in rows}
        free=not self.busy and bool(rows)
        self.buttons['probe'].setEnabled(free and 'MANUAL_HANDOFF' not in stages and not any(r.get('historical') for r in rows))
        counts={action:len(self.eligible(rows,action)) for action in ('preview','submit','recover')}
        primary = ('submit' if counts['submit'] else 'recover' if stages & {'IMPORT_UNKNOWN', 'AUDIT_UNKNOWN'}
                   else 'preview' if counts['preview'] else 'recover')
        for key in counts:
            control = self.buttons[key]
            name = 'primary' if key == primary else ''
            if control.objectName() != name:
                control.setObjectName(name)
                control.style().unpolish(control)
                control.style().polish(control)
        for action,count in counts.items():
            self.buttons[action].setEnabled(free and bool(count))
        submit = self.eligible(rows, 'submit')
        originals = sum(bool(r['internal']) for r in rows)
        pending = len(rows) - len(submit) - originals
        qty = sum((Decimal(str(r.get('quantity') or 0)) for r in submit), Decimal(0))
        known = [(Decimal(str(r['preview_amount'])), delta) for r in submit
                 if (delta := self.amount_delta(r)) is not None]
        amount = sum((a for a, _ in known), Decimal(0))
        delta = sum((d for _, d in known), Decimal(0))
        partial = '（部分待核）' if len(known) < len(submit) else ''
        execution = (f' · 数量 {qty:,f} · 平台金额 ¥{amount:,.2f} · 较分配差额 ¥{delta:+,.2f}{partial}'
                     if submit else '')
        held = [r for r in rows if r.get('original_exception')]
        if held:
            linked = sum(bool(r['internal']) and not r.get('original_exception') for r in rows)
            remaining = len(rows) - len(submit) - linked - len(held)
            self.authorization.setText(f'可提交 {len(submit)} 张 · 已关联 {linked} 张 · 平台原单异常待核 {len(held)} 张'
                                       f' · 其余待处理 {remaining} 张' + execution)
        else:
            self.authorization.setText(f'可提交 {len(submit)} 张 · 有原单 {originals} 张 · 其余待处理 {pending} 张' + execution)
        self.buttons['submit'].setToolTip('确认后提交勾选范围中的就绪仓单。' if submit else
                                           '请勾选有效预览。已有原单可直接核对，依据更新时需重做分配。')
        self.buttons['recover'].setToolTip('沿原平台单号核对。请勾选已有原单或结果待核的仓单。')
        self.show_exceptions(rows)
        self.more_btn.setEnabled(not self.busy)
        hidden_checked=len(self.selected(visible_only=False))-len(rows)
        hint=f'显示 {self.visible_count}/{len(self.records)} 张 · 已勾选 {len(rows)} 张'
        self.selection_hint.setText(hint+(f' · 筛选外 {hidden_checked} 张' if hidden_checked else ''))
        self.selection_hint.setToolTip(f"{hint} · 筛选外已勾选 {hidden_checked} 张\n"
                                       f"可平台预览 {counts['preview']} 张 · 可确认导入 {counts['submit']} 张 · 可核对原单 {counts['recover']} 张")
        manual_file = len(rows)==1 and bool(rows[0].get('cancel_export'))
        self.export.setEnabled(free and len(rows)==1 and (manual_file or not stages&RELEASED)
                               and not rows[0].get('allocation_superseded'))
        self.export.setText('重导手工 XLS（沿用新号）' if manual_file else
                            '保存历史原文件' if stages=={'WITHDRAWN'} else '保存核对用 XLS')
        self.manual_btn.setText('核对并回绑新号' if len(rows)==1 and 'cancel_export' in rows[0] else '人工处理')
        if len(rows)==1 and 'cancel_export' in rows[0]:
            self.authorization.setText('手工导入待回绑 · 仅上传一次。更多操作可重导原件、核对并回绑新号。')
        self.allocation.setEnabled(free and all(r['internal'] and r['stage']!='CANCELLED'
                                               and not r.get('allocation_superseded') for r in rows))
        self.payment_history.setEnabled(free and len(rows)==1 and bool(rows[0]['internal']))
        redo_available = free and bool(self.eligible(rows, 'redo'))
        self.redo_btn.setEnabled(redo_available)
        self.batch_redo_btn.setEnabled(redo_available and len(rows)>1)
        self.manual_btn.setEnabled(free and len(rows)==1 and 'WITHDRAWN' not in stages)
        self.fact_btn.setEnabled(free and len(rows)==1 and not rows[0].get('historical')
                                 and not rows[0].get('allocation_superseded'))

    def show_exceptions(self, rows):
        from jst_order_confirmation import exception_title
        pending = [r for r in rows if r.get('original_exception') and not r.get('historical')]
        self.exception_hint.setVisible(bool(pending))
        if pending:
            first = pending[0]
            info = first['original_exception']
            location = ' · '.join(filter(None, (first['warehouse'], first.get('company'), first['shop'])))
            accepted = '已受理' if first.get('import_outcome') == 'accepted' else '已查到平台原单'
            hint = (f"{location} · {accepted} · {exception_title(info)} · "
                    f"聚水潭「订单 → 订单」查 {first['online']}，页面内部号 {info['internal']}。"
                    "先核实平台原单，处理后点「核对原平台订单」，暂不付款，勿重复导入。")
            if len(pending) > 1:
                hint += f" 共 {len(pending)} 张待核，逐单查看平台标识及依据。"
            self.exception_hint.setText(hint)
            self.exception_hint.setToolTip(first['reason'])

    @staticmethod
    def amount_delta(row):
        from decimal import InvalidOperation

        try:
            return Decimal(str(row['preview_amount'])) - Decimal(str(row['amount']))
        except (InvalidOperation, TypeError):
            return None

    def resolve_original(self):
        rows = self.selected()
        if self.busy or len(rows)!=1 or rows[0].get('historical'):
            return
        from jst_outcome_ui import choose
        from jst_manual_outcome import resolve, CANCEL
        row=rows[0]
        choice=choose(self,row)
        if choice=='link':
            return self.open_manual()
        if not choice:
            return
        self.busy=True
        self.controls()
        try:
            saved=run(self,resolve,(self.path,row['online'],row['sequence'],*choice),'保存原单核实记录')
            if not saved:
                return
            successor=saved['online']
            self.set_job(f"已保留原分配。下次制表沿用 {successor}，未向平台提交。")
            if saved['decision']==CANCEL:
                receipt=run(self,service.prepare,(self.path,[saved]),'按原分配准备后继单')
                if not receipt or receipt['failed'] or receipt['ready']!=[successor]:
                    raise service.Check('原处置已保存，后继号已保留。请回库存分配核对制表资料。')
                if self.focus and successor not in self.focus:
                    self.focus.append(successor)
                dest,_=QFileDialog.getSaveFileName(self,'保存后继单（未向平台提交）',successor+'.xls','Excel 97-2003 (*.xls)')
                if dest:
                    from jst_manual_order import export_original
                    target=Path(dest)
                    if target.suffix.lower()!='.xls':
                        target=target.with_suffix('.xls')
                    run(self,export_original,(self.path,successor,target,'manual'),'保存手工 XLS')
                self.set_job(f"手工导入待回绑 · {successor}。更多操作可重导原件，手工上传一次后核对并回绑新号。")
            else:
                QMessageBox.information(self,'已恢复本仓办理资格','原记录已存档，未提交。请从库存分配继续准备本仓下单。')
        except (ValueError,RuntimeError,OSError) as exc:
            QMessageBox.warning(self,'请核对原任务',str(exc))
        finally:
            self.busy=False
            self.reload()

    def open_manual(self):
        rows=self.selected()
        if not self.busy and len(rows)==1:
            from jst_manual_order_ui import open_manual_order
            open_manual_order(self,self.host,[rows[0]['online']])
            self.reload()

    def redo(self):
        rows = self.selected()
        if self.busy or not self.eligible(rows, 'redo'):
            return
        if len(rows) > 1:
            return self.batch_redo()
        row = rows[0]
        order_label = f"{row['number']} · {row['warehouse']}"
        from catalog_session_ui import manager
        from jst_cancellation import begin_redo
        self.busy = True
        self.controls()
        self.set_job('正在核实聚水潭原单是否取消…')
        try:
            owner = manager(self.host).session
            result = run(self,service.run_browser,
                         (self.path,[row['online']],owner,'recover_cancelled'),'核实聚水潭原单是否取消')
            if not result:
                raise service.Check('未取得原单回查结果，请继续核对原任务。')
            checked = result[0]
            if not checked['ok'] or checked['stage'] != 'CANCELLED':
                raise service.Check('尚未核实原单已取消。\n'+checked['reason'])
            self.set_job('已核实平台原单取消',[(row['warehouse'],row['number'],row['online'],'原单已取消',checked['reason'])])
            from jst_cancellation import redo_note
            approved=(checked['sequence'],checked['internal'])
            purchase_note=run(self,redo_note,(self.path,row['online'],approved),'核对本仓原付款与收货记录')
            if not confirm(self,'确认沿原仓单重做',
                           f"{order_label} · 聚水潭 {checked['internal']} 已核实取消。\n"
                           '只登记本仓的后继号，返回库存分配。未提交新单，旧付款需另行核对。'
                           + ('\n'+purchase_note if purchase_note else ''),
                           actions=('登记本仓后继号','暂不重做')):
                return
            from functools import partial
            redo = run(self,partial(begin_redo,approved=approved),
                       (self.path,row['online']),'登记后继执行并核销原占用')
            if not redo:
                raise service.Check('未收到重做结果，请刷新任务并核对原记录。')
            self.redo_target = redo.get('handoff',redo['head'])
            self.accept()
        except Cancelled:
            self.set_job('本次操作已取消。')
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            detail = f"{order_label}\n聚水潭线上单号 {row['online']}\n{exc}"
            self.set_job('取消重做未完成 · 1 张待处理',[(row['warehouse'],row['number'],row['online'],'待处理',str(exc))])
            QMessageBox.warning(self,'取消重做未完成',detail)
        finally:
            self.busy = False
            if self.redo_target is None:
                self.reload()

    def batch_redo(self):
        rows = self.selected()
        if self.busy or len(rows)<2 or not self.eligible(rows, 'redo'):
            return
        from catalog_session_ui import manager
        from jst_cancellation import preview_redo_batch, register_redo_batch

        self.busy = True
        self.controls()
        self.set_job(f'正在核对所选 {len(rows)} 张仓单…')
        try:
            owner = manager(self.host).session
            reviewed = run(self,preview_redo_batch,(self.path,rows,owner),'逐仓核对聚水潭原单')
            ready = sum(r['approved'] is not None for r in reviewed)
            summary = f'核对 {len(reviewed)} 张 · 可登记 {ready} 张 · 待处理 {len(reviewed)-ready} 张'
            review_table = [(r['warehouse'],r['number'],r['online'],r['internal'] or '—',
                             '可登记' if r['approved'] is not None else '待处理',r['reason']) for r in reviewed]
            self.set_job(summary,[row[:3]+row[4:] for row in review_table])
            confirmed = review_rows(
                self,'批量登记重做 · 核对结果',('仓','补货单号','结果','处理原因','原内部单号','原线上单号'),
                [(wh,number,status,reason,internal,online) for wh,number,online,internal,status,reason in review_table],
                summary+'\n确认后保留原执行记录并带回分配页。已有有效的新分配可直接用于下单。',
                f'确认登记 {ready} 张' if ready else '',widths=(74,165,85,270,100,218))
            if not confirmed or not ready:
                return
            results = run(self,register_redo_batch,(self.path,reviewed),'批量登记重做')
            heads = [r['release'].get('handoff',r['release']['head']) for r in results if r['release']]
            pending = len(results)-len(heads)
            self.set_job(f'已登记 {len(heads)} 张 · 待处理 {pending} 张',[
                (r['warehouse'],r['number'],r['online'],'已登记' if r['release'] else '待处理',r['reason'])
                for r in results])
            if heads:
                if pending:
                    self.show_details()
                self.batch_redo_targets = heads
                self.accept()
        except Cancelled:
            self.set_job('本次原单核对已停止。')
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            self.set_job(f'批量登记重做未完成 · {len(rows)} 张待处理',[
                (r['warehouse'],r['number'],r['online'],'待处理',str(exc)) for r in rows])
        finally:
            self.busy = False
            if not self.batch_redo_targets:
                self.reload()

    def show_payment_history(self):
        from contextlib import closing
        from jst_order_payment import KIND, LABEL, LEGACY_KIND, LEGACY_LABEL
        from jst_fulfillment_store import history
        from readable_ui import details
        from work_repository import read_connection
        rows = self.selected()
        if self.busy or len(rows) != 1:
            return
        with closing(read_connection(self.path)) as db:
            records = history(db, rows[0]['online'])
        details(self, '原单的历次付款资料', ['原件保存时间','来源','商品数量','商品金额','摘要'],
                [[saved, {KIND: LABEL, LEGACY_KIND: LEGACY_LABEL}.get(kind, '聚水潭销售出库或历史实配明细'), quantity, amount, digest]
                 for saved,kind,quantity,amount,digest in records])

    def pull_allocation(self):
        rows=self.selected()
        if self.busy or not rows:return
        if getattr(self, 'parallel', False):
            from jst_fulfillment_ui import queue_payment_pull
            queue_payment_pull(self, self.host, tuple(row['online'] for row in rows))
            return
        self.busy=True;self.controls()
        try:
            from jst_fulfillment_ui import pull_and_review
            receipt=notify(self,lambda:pull_and_review(self,self.host,[r['online'] for r in rows]))
            if receipt is not None:
                self.set_job(f'付款核对完成 {len(receipt)} 张。')
        finally:
            self.busy=False;self.reload()

    def configure_allocation(self,enabled):
        import jst_fulfillment_jobs as jobs
        result=notify(self,lambda:run(self,jobs.configure,(self.path,enabled),'保存实配自动检查设置'))
        if result is None:
            self.auto_allocation.blockSignals(True)
            self.auto_allocation.setChecked(jobs.enabled(self.path))
            self.auto_allocation.blockSignals(False)
        runner=getattr(self.host,'jst_fulfillment_runner',None)
        if runner and result is not None:
            runner.configured(result)

    def save_file(self):
        r=self.selected()[0]
        suffix = '_撤销历史' if r['stage']=='WITHDRAWN' else ''
        dest,_=QFileDialog.getSaveFileName(self,self.export.text(),r['online']+suffix+'.xls','Excel 97-2003 (*.xls)')
        if dest:
            target=Path(dest)
            if target.suffix.lower()!='.xls':target=target.with_suffix('.xls')
            if r.get('cancel_export'):
                from jst_manual_order import export_original
                notify(self,lambda:run(self,export_original,(self.path,r['online'],target,'manual'),'重导手工 XLS'))
            else:
                notify(self,lambda:run(self,service.export_file,(self.path,r['online'],target),'保存核对文件'))

    def recover_unknown(self, keys):
        if self.busy or self.host.closing or not (self.isVisible() or getattr(self, 'parallel', False)):
            return
        rows = [row for row in self.records if row['online'] in keys
                and row['stage'] in ('IMPORT_UNKNOWN', 'AUDIT_UNKNOWN')]
        if rows:
            self.perform('recover', scoped=rows)

    def perform(self,action,*,scoped=None):
        rows=self.eligible(self.selected() if scoped is None else scoped,action)
        if self.busy or not rows or not self.buttons[action].isEnabled():
            return
        approved={r['online']:r['sequence'] for r in rows}
        if action=='submit' and any(r.get('one_click_review') for r in rows):
            from jst_one_click_ui import confirm_from_orders
            approved = notify(self,lambda:confirm_from_orders(self,rows))
            if not approved:
                return
            rows = [r for r in rows if r['online'] in approved]
        from catalog_session_ui import manager
        owner=manager(self.host).session
        self.busy=True
        self.controls()
        if getattr(self, 'parallel', False):
            self.queue_action(action, rows, owner, approved)
            return
        result = None
        try:
            from jst_fulfillment import run_order_actions
            result=notify(self,lambda:run(self,run_order_actions,
                (self.path,[r['online'] for r in rows],owner,action,approved),self.buttons[action].text()))
            if result is not None:
                replacements={r['replaces']:r['online'] for r in result if r.get('replaces')}
                self.focus=[replacements.get(key,key) for key in self.focus]
                self.remember_job(action,result,rows)
        finally:
            self.busy=False
            self.reload()
        if self.guided and action=='submit' and result:
            keys = {item['online'] for item in result if item['stage'] in ('IMPORT_UNKNOWN', 'AUDIT_UNKNOWN') and not item.get('original_exception')}
            if keys:
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0, self, lambda: self.recover_unknown(keys))

    def queue_action(self, action, rows, owner, approved):
        from functools import partial
        from PySide6.QtCore import QTimer
        from jst_fulfillment import run_order_actions
        center = self.host.production_tasks
        keys = tuple(r['online'] for r in rows)
        title = self.buttons[action].text()
        unknown = set()
        saved = set()

        def ready(result):
            changes = {r['replaces']: r['online'] for r in result if r.get('replaces')}
            self.focus = [changes.get(key, key) for key in self.focus]
            self.remember_job(action, result, rows)
            if action in ('submit', 'recover'):
                from production_tasks import resolve_review
                advanced = [r['online'] for r in result if r['stage'] in (
                    'IMPORTED', 'AUDITED', 'IMPORT_UNKNOWN', 'AUDIT_UNKNOWN', 'CANCELLED', 'REVIEW')]
                resolve_review(center, 'jst-order-preview', advanced,
                               '本批已进入原单核对。请按原线上单号查看下单结果，不重复提交。')
            if self.guided and action == 'submit':
                unknown.update(r['online'] for r in result if r['stage'] in ('IMPORT_UNKNOWN','AUDIT_UNKNOWN') and not r.get('original_exception'))
            if self.guided and action in ('submit', 'recover'):
                saved.update(r['online'] for r in result if r.get('ok') and r['stage'] in ('IMPORTED','AUDITED')
                             and (r.get('original_bound') or (r.get('payment') or {}).get('state')=='READY'))

        def failed(message):
            self.set_job('作业遇到异常 · 可从原任务继续核对',
                         [(r['warehouse'], r['number'], r['online'], '待核', str(message)) for r in rows])

        def finished(_):
            self.busy = False
            if console := getattr(self.host, 'home_console', None):
                console.read_metadata()
            if self.host.closing or center.closing:
                return
            if action in ('submit', 'recover', 'redo') and hasattr(self.host, 'fulfillment'):
                self.host.fulfillment.platform_changed()
            if saved == set(keys) == set(self.focus) and not self.batch_redo_targets and not self.redo_target:
                self.host.home_tasks.invalidate()
                self.accept()
                return
            self.reload()
            if (action == 'recover' and saved and self.focus and self.payment_ready == set(self.focus)
                    and not self.batch_redo_targets and not self.redo_target):
                # A recovery reads only the unresolved keys. Recheck the
                # entire original selection, including the earlier successes.
                self.host.home_tasks.invalidate()
                self.accept()
                return
            if unknown:
                QTimer.singleShot(0, self, lambda: self.recover_unknown(unknown))
                return
            pending = getattr(self, 'pending_inherited', ())
            self.pending_inherited = ()
            if pending:
                fresh = [r for r in self.records if r['online'] in pending and r['stage'] == 'PREPARED']
                self.perform('preview', scoped=fresh)
            if not self.busy and not self.isVisible():
                self.reject()

        def state(result):
            if action in ('submit','recover') and any(r.get('original_bound') for r in result):
                bound=sum(bool(r.get('original_bound')) for r in result)
                details=sum(bool(r.get('original_bound')) and (r.get('payment') or {}).get('state')=='READY' for r in result)
                return ('COMPLETE' if bound==len(keys)==details else 'PARTIAL'), (
                    f'已回绑 {bound}/{len(keys)} 张 · 已读回原单明细 {details} 张 · '
                    f'{bound-details} 张明细待核，可独立导入财务付款单 · {len(keys)-bound} 张核对原单')
            good = sum(bool(r.get('ok')) for r in result)
            remaining = len(keys) - good
            followup = sum(bool(r.get('payment')) and r['payment'].get('state') == 'READY' for r in result)
            status = 'PARTIAL' if good and remaining else 'REVIEW' if remaining or followup else 'COMPLETE'
            return status, f'{good}/{len(keys)} 张仓单已核对 · {remaining} 张待核 · {followup} 张付款待确认'

        item = center.submit(partial(run_order_actions, queued=True), (self.path, keys, owner, action, approved),
                             title, scope=f'{len(keys)} 张仓单 · '+ '、'.join(dict.fromkeys(r['warehouse'] for r in rows)),
                             jst_online=keys,
                             route=lambda:open_background_orders(self.host, self.host, keys), success=ready,
                             failed=failed, finished=finished, outcome=state)
        if item is None:
            self.busy = False
            self.controls()

    def reject(self):
        if getattr(self, 'parallel', False) and self.busy:
            self.hide()
        else:
            super().reject()

    def closeEvent(self, event):
        if getattr(self, 'parallel', False) and self.busy:
            self.hide()
            event.ignore()
        else:
            super().closeEvent(event)


def open_background_orders(parent, host, focus=(), failures=(), *, guided=False, on_redo=None, confirmation=False,
                           warehouse_scope=None):
    center = getattr(host, 'production_tasks', None)
    def handoff(targets):
        if not targets or getattr(host,'closing',False):
            return
        desk = getattr(host,'fulfillment',None)
        if desk and all(h.get('kind','normal_model')=='normal_model' for h in targets):
            page=desk.get_page('jst')
            if page.worker or page.reviewing:
                QMessageBox.information(host,'重做已登记','当前库存分配仍在作业。原仓单已登记重做，待当前作业结束后，在库存分配按原仓单号继续。')
                return
            host.tracking_tabs.setCurrentIndex(0)
            if desk.current is not page:
                desk.switch('jst',independent=True)
            host.show_section(3)
            page.focus_redo(targets)
        elif on_redo:
            on_redo(targets)
    if center is None:
        targets = open_orders(parent, host, focus, failures, guided=guided, warehouse_scope=warehouse_scope)
        handoff(targets)
        return

    def build():
        dialog = Orders(host, host, focus, failures, guided=guided, warehouse_scope=warehouse_scope)
        dialog.parallel = True
        dialog.parallel_workflow = True
        dialog.protect_editor_while_waiting = True
        if confirmation:
            dialog.setWindowTitle('聚水潭订单提交核对')
            dialog.guided = True
        dialog.finished.connect(lambda _:
            handoff(dialog.batch_redo_targets or ([dialog.redo_target] if dialog.redo_target else [])))
        return dialog

    if warehouse_scope is not None:
        key = ('jst-warehouse-tasks', frozenset(warehouse_scope))
        existing = center.views.get(key)
        if existing is not None and not existing.busy:
            existing.reload()
        return center.show_view(key, build)
    return center.show_view(('jst-orders', tuple(focus)), build)


def open_orders(parent,host,focus=(),failures=(),*,guided=False,warehouse_scope=None):
    dialog=Orders(parent,host,focus,failures,guided=guided,warehouse_scope=warehouse_scope)
    try:
        dialog.exec()
        return dialog.batch_redo_targets or ([dialog.redo_target] if dialog.redo_target else [])
    finally:
        dialog.deleteLater()
