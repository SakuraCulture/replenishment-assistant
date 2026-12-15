"""Warehouse-scoped sync dialog. All I/O runs on workers; no AX workflow calls."""
import time,uuid
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QComboBox,QLineEdit,QFileDialog,QCheckBox,QMessageBox,QProgressBar,QWidget)
from ui_controls import button,label
from business_ui import grid,run
from ui_tasks import Worker
from runtime_support import Cancelled
from catalog_session_ui import manager
from catalog_sync_bundle import ComponentIntegrityError
from catalog_bundle_ui import show_result
from catalog_sync import SyncProgress, run_sync
from interaction_ui import confirm
from app_defaults import WAREHOUSES

STAGES={'QUEUED':'待处理','WAIT_HOST':'准备查询依据','INTENT_RECORDED':'准备导出','SUBMITTING':'等待平台受理','SUBMISSION_UNKNOWN':'平台受理待核，不重提','ACCEPTED':'平台已受理','DOWNLOADED':'已下载','READY_TO_ADOPT':'已校验，待采用','APPLIED':'已采用','CANCELLED_BEFORE_SUBMIT':'提交前已停止','FAILED_CONFIRMED':'平台拒绝'}

def connect(client,remember_error=None,progress=lambda _:None,cancel=None):
    progress('读取聚水潭共享连接；健康连接继续复用…')
    try:
        if not client.started:client.start()
    except ComponentIntegrityError as exc:
        if remember_error is not None:remember_error(exc)
        raise
    return client.request('sync.status')

def read_connection(parent,client,title):
    errors=[]
    try:return run(parent,connect,(client,errors.append),title)
    except RuntimeError:
        if errors:raise errors[0] from None
        raise

def action(client,command,values,progress=lambda _:None,cancel=None):
    ack=client.request(command,**values)
    if command not in {'accounts.auto','accounts.ensure','accounts.probe','accounts.verify','accounts.open_login'} or 'operation_id' not in ack:return ack
    operation_id=ack['operation_id']
    stopped=False
    while True:
        state=client.request('sync.status',include_batches=False,operation_id=operation_id)
        op=state['operations'][operation_id]
        active=state.get('active') or {}
        progress(active.get('phase',{}).get('message','核验中…'))
        if op['state']!='RUNNING':return op
        if cancel and cancel.is_set() and not stopped and active.get('id')==operation_id:
            client.request('sync.stop',batch_id=operation_id);stopped=True
        time.sleep(.15)

def shutdown(client,progress=lambda _:None,cancel=None):
    while not client.close(timeout=.3):
        progress('正在结束当前操作；保留健康连接，不强杀提交、不关闭浏览器…')
        time.sleep(.15)


def collect_scoped(owner, folder, dbpath, warehouses, purpose, resume, scope,
                   progress=lambda _: None, cancel=None, *, allocation_preview=False, report_unavailable=False):
    client = (owner.acquire_wait(scope, cancel, progress)
              if hasattr(owner,'acquire_wait') else owner.acquire())
    try:
        client.start()
        if report_unavailable:
            warehouses = refreshable_warehouses(client, warehouses, progress)
            if not warehouses:
                return None
        return run_sync(client, folder, dbpath, warehouses, purpose, resume, progress=progress, cancel=cancel,
                        allocation_preview=allocation_preview)
    finally:
        shutdown(client, progress)


def refreshable_warehouses(client, warehouses, progress):
    state = client.request('sync.status', include_batches=False)
    accounts = {item['warehouse']: item for item in state.get('accounts', ())}
    rebind = state.get('rebind_required', {})
    ready = []
    for warehouse in warehouses:
        account = accounts.get(warehouse)
        if rebind.get(warehouse):
            detail = '本仓账号绑定待重新核验'
        elif not account or not account.get('mappingVerified'):
            detail = '请在聚水潭连接设置中核验本仓账号'
        elif not account.get('enabled'):
            detail = '本仓自动同步已停用'
        else:
            ready.append(warehouse)
            continue
        progress(SyncProgress(f'{warehouse} · {detail}', {
            'kind': 'unavailable', 'warehouse': warehouse, 'message': detail,
        }))
    return ready


def account_scoped(owner,command,values,progress=lambda _:None,cancel=None):
    client=owner.acquire()
    try:
        client.start()
        if command=='session.reset':
            client.reconnect(values['warehouse'])
            command='accounts.verify'
        return action(client,command,values,progress,cancel)
    finally:
        shutdown(client,progress)

class Dialog(QDialog):
    def __init__(self,host,warehouses=None,purpose='default_catalog',parent=None,*,binding_repair=False):
        super().__init__(parent or host);self.host=host;self.purpose=purpose;self.worker=None;self._completed=False;self.committing=False;self.close_pending=False;self.state={};self.probe=None;self.adopted=[]
        self.binding_repair=binding_repair
        self.owner=manager(host).session
        from unattended_resources import configured
        self.scoped_collection=not binding_repair and configured(host.repository.folder)
        self.client=None if self.scoped_collection else self.owner.acquire()
        v=QVBoxLayout(self)
        if binding_repair:
            self.setWindowTitle('聚水潭 · 核验并保存仓账号');self.resize(820,360)
            v.addWidget(label('登录本仓专用浏览器，核对公司与所选仓后保存。','section'))
        else:
            self.setWindowTitle('聚水潭商品资料 · 刷新当前仓资料');self.resize(1090,710)
            v.addWidget(label('选择仓 → 核验账号 → 获取并采用；两仓使用各自账号。','section'))
            v.addWidget(label('通过对应仓聚水潭账号获取全商品档案。采用后补货检查和新分配共用该仓资料，按首入库日期判断仓新品。','muted'))
        row=QHBoxLayout();self.warehouse=QComboBox();self.warehouse.addItems(warehouses if binding_repair else WAREHOUSES)
        if warehouses:self.warehouse.setCurrentText(warehouses[0])
        row.addWidget(self.warehouse);self.account=label('尚未读取连接设置');row.addWidget(self.account,1);v.addLayout(row)
        self.auto_btn=button('核验本仓账号' if binding_repair else '自动配置所选仓浏览器',self.auto_configure,True);v.addWidget(self.auto_btn)
        self.manual=QWidget();manual=QVBoxLayout(self.manual);manual.setContentsMargins(0,0,0,0)
        manual_title='手动选择专用浏览器' if binding_repair else '手动配置与启停（高级）'
        v.addWidget(button(manual_title,lambda:self.manual.setVisible(not self.manual.isVisible())));v.addWidget(self.manual);self.manual.hide()
        self.profile=QLineEdit();self.profile.setPlaceholderText('已有专用浏览器的 Default 或 Profile 目录');row=QHBoxLayout();row.addWidget(self.profile,1);self.pick=button('选择专用浏览器',self.choose);row.addWidget(self.pick);manual.addLayout(row)
        self.company=QLineEdit();self.company.setPlaceholderText('公司名称（无法自动识别时填写聚水潭页顶部公司名）')
        if binding_repair:v.insertWidget(2,self.company)
        else:manual.addWidget(self.company)
        row=QHBoxLayout();self.probe_btn=button('核验所选浏览器',self.probe_account);row.addWidget(self.probe_btn);self.login_btn=button('打开登录页',self.login);row.addWidget(self.login_btn);self.disable_btn=button('停用本仓自动同步',lambda:self.enable(False));row.addWidget(self.disable_btn);self.enable_btn=button('启用本仓自动同步',lambda:self.enable(True));row.addWidget(self.enable_btn);manual.addLayout(row)
        row=QHBoxLayout();self.rebind_btn=button('纠正本仓绑定',lambda:self.reset_bindings([self.warehouse.currentText()]));row.addWidget(self.rebind_btn)
        self.rebind_both_btn=button('纠正两仓错绑',lambda:self.reset_bindings(list(WAREHOUSES)));row.addWidget(self.rebind_both_btn);manual.addLayout(row)
        hint='请在本仓专用浏览器登录后核验账号。' if binding_repair else '选择仓库后点击自动配置，在打开的专用浏览器登录该仓账号即可。'
        self.identity=label(hint,'muted');self.identity.setWordWrap(True);v.addWidget(self.identity)
        row=QHBoxLayout();self.connection=label('尚未连接浏览器','muted');self.connection.setWordWrap(True);row.addWidget(self.connection,1)
        self.reconnect_btn=button('重新连接本仓',self.reconnect);row.addWidget(self.reconnect_btn);v.addLayout(row)
        self.confirmation=QWidget();row=QHBoxLayout(self.confirmation);row.setContentsMargins(0,0,0,0)
        self.mapping=QCheckBox('我确认上方账号的商品资料和可用库存对应所选物理仓');row.addWidget(self.mapping,1)
        self.bind_btn=button('确认对应仓并保存',self.bind,True);row.addWidget(self.bind_btn)
        (v if binding_repair else manual).addWidget(self.confirmation)
        row=QHBoxLayout();self.fetch=button('刷新所选仓资料',lambda:self.start([self.warehouse.currentText()]),True);row.addWidget(self.fetch);self.both=button('刷新所有已启用仓资料',self.start_enabled);row.addWidget(self.both);v.addLayout(row)
        self.table,self.model=grid(self,['仓库','公司','步骤','商品数','结果 / 下一步']);v.addWidget(self.table,1)
        for i,width in enumerate([85,240,140,75,450]):self.table.setColumnWidth(i,width)
        row=QHBoxLayout();self.records=QComboBox();row.addWidget(self.records,1);self.resume_btn=button('继续原记录未完成项',self.resume);row.addWidget(self.resume_btn);self.resume_one=button('仅继续所选仓原任务',lambda:self.resume(True));row.addWidget(self.resume_one);v.addLayout(row)
        self.bar=QProgressBar();self.bar.setRange(0,1);v.addWidget(self.bar);self.note=label('等待操作','muted');self.note.setWordWrap(True);v.addWidget(self.note)
        row=QHBoxLayout();self.stop=button('停止本次同步',self.cancel);self.stop.setEnabled(False);row.addWidget(self.stop);row.addWidget(button('关闭',self.reject));v.addLayout(row)
        if binding_repair:
            for widget in (self.connection,self.reconnect_btn,self.rebind_btn,self.rebind_both_btn,self.disable_btn,self.enable_btn,
                           self.fetch,self.both,self.table,self.records,self.resume_btn,self.resume_one,self.bar,self.note,self.stop):
                widget.hide()
        self.clock=QTimer(self);self.clock.setInterval(500);self.clock.timeout.connect(self.tick)
        self.warehouse.currentIndexChanged.connect(self.select_account);self.records.currentIndexChanged.connect(self.show_record);self.profile.textChanged.connect(self.clear_probe);self.company.textChanged.connect(self.clear_probe);self.mapping.toggled.connect(self.controls)
        try:self.state=self.read_state('读取聚水潭连接设置');self.refresh(self.state)
        except Exception:
            if self.client:run(self,shutdown,(self.client,),'安全关闭连接',cancellable=False)
            raise
    def read_state(self,title):
        if self.client:return read_connection(self,self.client,title)
        return run(self,lambda progress,cancel:self.owner.read_status(),(),title)
    def choose(self):
        p=QFileDialog.getExistingDirectory(self,'选择已有的专用浏览器配置目录')
        if p:self.profile.setText(p)
    def rebind_pending(self):
        return bool(self.state.get('rebind_required',{}).get(self.warehouse.currentText()))
    def auto_configure(self):
        if self.binding_repair and not self.rebind_pending():
            self.identity.setText('本仓绑定状态已更新，请返回重新检查。');return
        self.clear_probe()
        options={'require_confirmation':True,'company':self.company.text().strip()} if self.binding_repair else {}
        op=self.invoke('accounts.auto',warehouse=self.warehouse.currentText(),expected_version=self.binding_version(),**options)
        if op and op['state']=='SUCCEEDED':
            if op.get('result',{}).get('requires_confirmation'):
                result=op['result'];self.profile.setText(result['binding']['actualProfilePath']);self.company.setText(result['scope']['company'])
                self.probe=op;self.identity.setText('已核验公司 '+result['scope']['company']+'。确认与所选仓对应后勾选并保存。');self.controls()
            else:self.reload();self.identity.setText('本仓专用浏览器和账号已自动配置，可直接刷新仓资料。')
        elif op:self.identity.setText(op.get('error',{}).get('message','自动配置未完成'))
    def clear_probe(self,*_):self.probe=None;self.mapping.setChecked(False);self.controls()
    def account_data(self):return next((a for a in self.state.get('accounts',[]) if a['warehouse']==self.warehouse.currentText()),None)
    def binding_version(self):
        a=self.account_data();return a['bindingVersion'] if a else self.state.get('binding_epochs',{}).get(self.warehouse.currentText(),0)
    def reset_bindings(self,warehouses):
        if self.worker:return
        plan=self.invoke('accounts.reset_preview',warehouses=warehouses)
        if not plan:return
        scope='\n'.join(r['warehouse']+'：'+r['company']+'；未完成 '+str(r['unfinished'])+' 项' for r in plan['rows'])
        text=scope+f"\n\n将结束以上范围的 {plan['unfinished']} 项本地旧采集并解除绑定。旧记录、平台任务号、文件和浏览器均保留；不会撤销平台任务。\n随后逐仓核验正确公司并保存，重新获取资料、检查计算。另一仓（若未选）、订单和历史签发不改。"
        if not confirm(self,'核对纠正绑定范围',text):return
        result=self.invoke('accounts.reset_bindings',warehouses=warehouses,expected_fingerprint=plan['fingerprint'],operation_id=uuid.uuid4().hex,confirmed=True)
        if result:
            self.reload();self.clear_probe();self.host.file_changed()
            message='旧本地采集已结束，所选绑定已解除；浏览器和文件保留。请逐仓核验正确公司，勾选确认后保存，再重新获取资料。备份：'+result['backup_path']
            self.identity.setText(message);self.note.setText(message)
    def select_account(self,*_):
        self.clear_probe();a=self.account_data()
        unbound='待重新绑定' if self.binding_repair else '尚未绑定，可继续使用手动资料'
        self.account.setText((a['expectedCompany']+' · '+('已启用' if a['enabled'] else '已停用')) if a else unbound)
        self.profile.setText(a['binding']['actualProfilePath'] if a else '');self.company.setText(a['expectedCompany'] if a else '');self.show_connection();self.controls()
    def show_connection(self):
        wh=self.warehouse.currentText();c=next((x for x in self.state.get('connections',[]) if x['warehouse']==wh),{})
        names={'CONNECTED':'已连接，可复用','DISCONNECTED':'连接已断开，下次操作需重连','CONNECTING':'正在自动连接专用浏览器','NOT_CONNECTED':'尚未连接浏览器'}
        self.connection.setText(wh+' · '+names.get(c.get('state'),'尚未连接浏览器')+(' · '+c['reason'] if c.get('reason') else ''))
    def reconnect(self):
        a=self.account_data()
        if not a:return
        def operation(progress,cancel):
            progress('主动重新连接本仓；另一仓和翱象连接保持不变。请留意浏览器授权提示。')
            if not self.client:return account_scoped(self.owner,'session.reset',{'warehouse':a['warehouse']},progress,cancel)
            self.client.reconnect(a['warehouse'])
            return action(self.client,'accounts.verify',{'warehouse':a['warehouse']},progress,cancel)
        try:
            op=run(self,operation,(),'重新连接本仓');self.reload()
            self.identity.setText('本仓连接及账号已核验，可继续原任务。' if op['state']=='SUCCEEDED' else op.get('error',{}).get('message','连接未完成'))
        except Exception as exc:QMessageBox.warning(self,'连接未完成',str(exc))
    def invoke(self,command,**values):
        try:
            callback,argument=(action,self.client) if self.client else (account_scoped,self.owner)
            result=run(self,callback,(argument,command,values),'聚水潭账号设置')
            self.state=self.read_state('读取连接状态');self.show_connection()
            return result
        except Exception as exc:QMessageBox.warning(self,'操作未完成',str(exc));return None
    def probe_account(self):
        self.clear_probe();op=self.invoke('accounts.probe',warehouse=self.warehouse.currentText(),profilePath=self.profile.text().strip(),company=self.company.text().strip())
        self.probe=op
        if op and op['state']=='SUCCEEDED':
            scope=op['result']['scope'];self.identity.setText(scope['company']+f" · 全部状态 {scope['expectedRows']:,} 款。请核对物理仓后保存。")
        elif op:self.identity.setText(op.get('error',{}).get('message','核验未完成'))
        self.controls()
    def login(self):
        op=self.invoke('accounts.open_login',warehouse=self.warehouse.currentText(),probe_id=self.probe.get('id') if self.probe else None)
        if op:self.identity.setText('请在该仓专用浏览器正常登录，完成后重新核验。' if op['state']=='SUCCEEDED' else op.get('error',{}).get('message','打开失败'))
    def bind(self):
        if not self.probe or self.probe['state']!='SUCCEEDED' or not self.mapping.isChecked():return
        version=self.binding_version();op=self.invoke('accounts.bind',warehouse=self.warehouse.currentText(),expected_version=version,probe_id=self.probe['id'],mapping_verified=True)
        if op:
            self.reload();self.identity.setText('账号及浏览器未变化，原任务和绑定版本保留。' if op['bindingVersion']==version else '本仓绑定已保存；请获取正确仓资料后重新检查计算。')
            if self.binding_repair:self.reject()
    def enable(self,value):
        a=self.account_data()
        if a and self.invoke('accounts.set_enabled',warehouse=a['warehouse'],expected_version=a['bindingVersion'],expected_enabled_version=a.get('enabledVersion',0),enabled=value):
            self.reload()
            message=('本仓自动同步已启用，可继续原任务；原账号及文件保留。' if value else
                     '本仓自动同步已停用；原任务、文件和浏览器连接保留。运行中的任务需用“停止本次同步”安全停止，继续原任务前先启用本仓。')
            self.identity.setText(message);self.note.setText(message)
    def reload(self):self.refresh(self.read_state('读取采集状态'))
    def refresh(self,state):
        previous=self.records.currentData();self.state=state;self.records.blockSignals(True);self.records.clear()
        for b in state.get('batches',[]):self.records.addItem(b['createdAt'][:19].replace('T',' ')+' · '+{'default_catalog':'商品资料','allocation_baseline':'分配入口','scheduled_replenishment':'定时补货','stockout_analysis':'缺货率采集'}.get(b['purpose'],'未知用途')+' · '+'、'.join(i['account']['warehouse'] for i in b['items']),b['id'])
        index=self.records.findData(previous);self.records.setCurrentIndex(max(index,0));self.records.blockSignals(False);self.select_account();self.show_record()
    def show_record(self,*_):
        b=next((b for b in self.state.get('batches',[]) if b['id']==self.records.currentData()),None);rows=[]
        for i in (b or {}).get('items',[]):
            receipt=i.get('receipt') or {};error=i.get('adoption_error') or (i.get('error') or {}).get('message','');a=i['account']
            ended=i.get('retirement');rows.append([a['warehouse'],a['expectedCompany'],('本地已结束' if ended else '未完成，需处理' if error else STAGES.get(i['stage'],i['stage'])),receipt.get('row_count') or receipt.get('count') or (i.get('native') or {}).get('scope',{}).get('expectedRows','—'),'纠正绑定时已归档；平台任务和文件保留' if ended else '已采用' if i.get('adoption') else error or '等待处理'])
        self.model.replace(rows);self.controls()
    def controls(self,*_):
        busy=self.worker is not None
        verified=bool(self.probe and self.probe['state']=='SUCCEEDED')
        self.auto_btn.setEnabled(not busy and (not self.binding_repair or self.rebind_pending()))
        self.warehouse.setEnabled(not busy and not self.binding_repair)
        for widget in [self.profile,self.company,self.pick,self.probe_btn,self.login_btn,self.records]:widget.setEnabled(not busy)
        if self.binding_repair:self.confirmation.setVisible(self.rebind_pending() or verified)
        self.mapping.setEnabled(not busy and verified)
        a=self.account_data();self.fetch.setEnabled(not busy and bool(a and a['enabled']));self.both.setEnabled(not busy and any(a['enabled'] for a in self.state.get('accounts',[])))
        self.reconnect_btn.setEnabled(not busy and bool(a))
        self.rebind_btn.setEnabled(not busy);self.rebind_both_btn.setEnabled(not busy)
        self.bind_btn.setEnabled(not busy and verified and self.mapping.isChecked());self.disable_btn.setEnabled(not busy and bool(a and a['enabled']));self.enable_btn.setEnabled(not busy and bool(a and not a['enabled']))
        b=next((b for b in self.state.get('batches',[]) if b['id']==self.records.currentData()),None);self.resume_btn.setEnabled(not busy and bool(b and b['purpose']==self.purpose and any(not i.get('adoption') and not i.get('retirement') for i in b['items'])))
        self.resume_one.setEnabled(self.resume_btn.isEnabled() and any(not i.get('adoption') and not i.get('retirement') and i['account']['warehouse']==self.warehouse.currentText() for i in (b or {}).get('items',[])))
        self.stop.setEnabled(busy and not self.committing and not self.worker.cancel.is_set())
    def start_enabled(self):self.start([a['warehouse'] for a in self.state.get('accounts',[]) if a['enabled']])
    def resume(self,only_selected=False):
        b=next(b for b in self.state['batches'] if b['id']==self.records.currentData());ids=[i['id'] for i in b['items'] if not i.get('adoption') and not i.get('retirement') and (not only_selected or i['account']['warehouse']==self.warehouse.currentText())]
        if ids:self.start([],{'batch_id':b['id'],'item_ids':ids})
    def start(self,warehouses,resume=None):
        if self.worker:return
        if self.purpose=='default_catalog' and getattr(self.host,'results',{}) and not confirm(self,'更新后需重新检查','成功采用后，本次计算将需要重新检查；已签发单及历史快照不变。'):return
        args=(self.host.repository.folder,self.host.work_repository.path,warehouses,self.purpose,resume)
        if self.client:self.worker=Worker(run_sync,(self.client,*args),self)
        else:
            scope=warehouses
            if resume:
                batch=next(b for b in self.state['batches'] if b['id']==resume['batch_id'])
                scope=[i['account']['warehouse'] for i in batch['items'] if i['id'] in resume['item_ids']]
            self.worker=Worker(collect_scoped,(self.owner,*args,scope),self)
        self.worker.status.connect(self.on_progress);self.worker.business_event.connect(self.on_business_event);self.worker.commit_state.connect(self.commit_state);self.worker.success.connect(self.success);self.worker.failed.connect(lambda m:self.note.setText('未完成：'+m));self.worker.cancelled.connect(lambda:self.note.setText('已停止，原任务保留'));self.worker.finished.connect(self.worker_finished)
        self.started=time.monotonic();self.phase='准备中';self.clock.start();self.bar.setRange(0,0);self.controls();self.worker.start()
    def on_progress(self,message):
        self.phase=message;self.note.setText(message)
    def on_business_event(self,event):
        if event['kind']=='adopted':
            self.adopted.append(event['ack'])
            if event['catalog']:self.host.current_warehouse_adopted(event['catalog'])
        elif event['kind']=='status':
            self.state=event['state'];b=self.state['batches'][0];self.records.blockSignals(True);self.records.clear();self.records.addItem(b['createdAt'][:19],b['id']);self.records.blockSignals(False);self.show_record()
            self.show_connection()
            self.phase=(self.state.get('active') or {}).get('phase',{}).get('message','本轮处理结束');done=sum(bool(i.get('adoption') or i.get('error') or i.get('adoption_error')) for i in b['items']);self.bar.setRange(0,len(b['items']));self.bar.setValue(done)
    def tick(self):self.note.setText(f'{self.phase} · 已用时 {time.monotonic()-self.started:.0f} 秒'+(' · 已请求停止，等待当前安全步骤结束' if self.worker and self.worker.cancel.is_set() else ''))
    def commit_state(self,active):self.committing=active;self.controls()
    def success(self,result):
        self.state['batches']=[result['batch']];self.show_record()
        # The last status event can precede the host adoption acknowledgement.
        # Use the final returned batch for progress, just as for the result table.
        items=result['batch']['items'];done=sum(bool(i.get('adoption') or i.get('error') or i.get('adoption_error')) for i in items)
        self.bar.setRange(0,len(items));self.bar.setValue(done)
        self.phase=f"本轮已采用 {result['adopted']} 仓；未完成项可按原记录继续";self.note.setText(self.phase)
    def worker_finished(self):
        self.clock.stop();w=self.worker;self.worker=None;w.deleteLater();self.controls()
        if self.close_pending:QTimer.singleShot(0,self.reject)
    def cancel(self):
        if self.worker and not self.committing:self.worker.cancel.set();self.controls();self.tick()
    def reject(self):
        if self.worker:self.close_pending=True;self.cancel();return
        try:
            if self.client:run(self,shutdown,(self.client,),'结束当前操作并保留连接',cancellable=False)
        except Exception as exc:QMessageBox.warning(self,'连接仍需处理',str(exc));return
        self._completed=True;super().reject()
    def closeEvent(self,event):
        self.reject();event.accept() if self._completed else event.ignore()


def open_sync(host,warehouses=None,purpose='default_catalog',parent=None,*,binding_repair=False):
    if getattr(host,'worker',None) or getattr(host,'readonly',False):return []
    d=None;previous=getattr(host,'_large_io_dialog',None)
    try:
        if binding_repair and (not warehouses or len(warehouses)!=1 or warehouses[0] not in WAREHOUSES):
            raise ValueError('请只选择要核验绑定的仓库。')
        startup=getattr(host,'browser_startup',None)
        if not binding_repair and startup and 'jst' in startup.workers:
            from browser_startup import yield_startup
            run(parent or host,yield_startup,(host,'jst'),'等待自动连接检查让行')
        d=Dialog(host,warehouses,purpose,parent,binding_repair=binding_repair);host._large_io_dialog=d
        if binding_repair:QTimer.singleShot(0,d,d.auto_configure)
        d.exec();return d.adopted
    except ComponentIntegrityError as exc:
        show_result(parent or host,'商品资料同步未打开',str(exc),exc.details);return []
    except Exception as exc:
        QMessageBox.warning(parent or host,'商品资料同步未打开',str(exc));return []
    finally:
        host._large_io_dialog=previous
        if d:d.deleteLater()
        if host.closing:QTimer.singleShot(0,host.close)
