import {fork} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {uid,AppError} from './common.mjs';
import {CONNECTION_STATES} from './browser-connection.mjs';
import {readOnly} from './connection-journal.mjs';
import {HostPurchaseGuards} from './purchase-guard-ipc.mjs';

export class BrowserClient{
  constructor({onPhase=()=>{},onAccepted=()=>{},onImportReceipt=()=>{},workerFile=new URL('./browser-worker.mjs',import.meta.url)}={}){
    this.connectionState='NOT_CONNECTED';this.trace=()=>{};this.disconnectReason='';
    this.onImportReceipt=onImportReceipt;
    this.pending=new Map();this.onPhase=onPhase;this.onReceipt=onAccepted;this.child=fork(fileURLToPath(workerFile),[],{stdio:['ignore','ignore','pipe','ipc'],windowsHide:true,execPath:process.execPath});
    this.hostGuards=new HostPurchaseGuards(m=>{if(this.child.connected)this.child.send(m,()=>{});},this.pending);
    this.child.stderr.on('data',()=>{});
    this.child.on('error',()=>{this.trace('transport','WORKER_IPC_ERROR');});
    this.child.on('message',m=>{
      if(['purchase_guard_check','purchase_guard_abort'].includes(m?.event)){
        void this.hostGuards.receive(m);return;
      }
      if(m.event==='connection'){
        const next=CONNECTION_STATES.has(m.state)?m.state:'UNKNOWN';
        if(next==='DISCONNECTED'){
          this.disconnectReason=this.stopReason||m.reason||'BROWSER_DISCONNECTED';
          this.loginState='UNKNOWN';this.loginError=null;
        }else if(next==='CONNECTED')this.disconnectReason='';
        if(this.connectionState!==next)this.trace('transport',next==='DISCONNECTED'?this.disconnectReason:next);
        this.connectionState=next;return;
      }
      if(m.event==='login'){if(m.error||this.loginState!==m.state)this.trace('login',m.error?.code||m.state);this.loginState=m.state;this.loginError=m.error;return;}
      if(m.event==='phase'){this.onPhase(m.phase);return;}
      if(m.event==='purchase_import_receipt'){
        try{this.onImportReceipt?.(m.receipt);}catch(e){for(const p of this.pending.values()){clearTimeout(p.timer);p.reject(new AppError('IMPORT_RECEIPT_WRITE_FAILED','采购受理记录保存失败；保留上传意图，禁止重传'));}this.pending.clear();void this.stop('IMPORT_RECEIPT_WRITE_FAILED');}return;
      }
      if(m.event==='accepted'){
        try{this.onReceipt?.(m.receipt);}catch(e){for(const p of this.pending.values()){clearTimeout(p.timer);p.reject(new AppError('RECEIPT_STATE_WRITE_FAILED','受理信息写入失败；保留未决状态并停止连接'));}this.pending.clear();void this.stop('RECEIPT_STATE_WRITE_FAILED');}return;
      }
      const p=this.pending.get(m.id);if(!p)return;this.pending.delete(m.id);clearTimeout(p.timer);this.hostGuards.finish(m.id);
      if(m.error)p.reject(new AppError(m.error.code,m.error.message,m.error.details));else p.resolve(m.result);
    });
    this.child.on('close',()=>{
      this.disconnectReason=this.stopReason||this.disconnectReason||'WORKER_EXITED';
      this.trace('worker_exit',this.disconnectReason);
      for(const p of this.pending.values()){clearTimeout(p.timer);p.reject(new AppError('BROWSER_DISCONNECTED','浏览器执行器已断开；已知任务和未决记录保持'));}this.pending.clear();this.hostGuards.close();this.closed=true;});
  }
  call(method,params={},timeout=90000,beforePurchaseImport=null){
    if(this.closed||this.stopping)return Promise.reject(new AppError('BROWSER_DISCONNECTED','浏览器执行器已结束'));
    const id=uid();return new Promise((resolve,reject)=>{
      const expire=()=>{
        this.pending.delete(id);
        const code=readOnly.has(method)?'READ_WORKER_TIMEOUT':'WORKER_RESPONSE_UNKNOWN';
        this.trace('timeout',code,method);
        reject(new AppError(code,readOnly.has(method)?'只读查询未响应，保留原任务':'操作应答超时，不能据此重放提交'));
        void this.stop(code);
      };
      const timer=setTimeout(()=>{
        const request=this.pending.get(id);
        if(!request)return;
        if(!readOnly.has(method))return expire();
        // Accept a late reply on the same worker before retiring a genuinely stuck reader.
        this.trace('read_grace','READ_SLOW',method);
        request.timer=setTimeout(expire,Math.min(5000,Math.max(1,timeout/10)));
      },timeout);
      this.pending.set(id,{resolve,reject,timer,method,intentId:params.intent?.id,beforePurchaseImport});this.child.send({id,method,params},err=>{
        if(err&&this.pending.has(id)){
          clearTimeout(this.pending.get(id).timer);this.pending.delete(id);
          reject(new AppError('BROWSER_DISCONNECTED','执行通道已中断，先核对原任务'));void this.stop('WORKER_IPC_ERROR');
        }
      });
    });
  }
  connect(params){this.pageTimeoutMs=params.pageTimeoutMs||30000;return this.call('connect',params,(params.timeout||60000)+this.pageTimeoutMs*2);}
  recheckLogin(expectedIdentity){return this.call('recheckLogin',{expectedIdentity});}
  observeLogin(){return this.call('observeLogin');}
  verifyIdentity(expected){return this.call('verifyIdentity',{expected});}
  querySingle(code,name){return this.call('querySingle',{code,name},Math.max(90000,(this.pageTimeoutMs||30000)*6));}
  warehouseOptions(term){return this.call('warehouseOptions',{term});}
  inspect(){return this.call('inspect');}
  prepareExport(expected){return this.call('prepareExport',{expected});}
  submitOnce(params){return this.call('submitOnce',params);}
  findTask(taskId,{refresh=false}={}){return this.call('findTask',{taskId,refresh},120000);}
  originalExportHistory(criteria){return this.call('originalExportHistory',criteria,120000);}
  queryPurchase(params){return this.call('queryPurchase',params,Math.max(180000,(this.pageTimeoutMs||30000)*12));}
  preparePurchase(query,sourceId){return this.call('preparePurchase',{query,sourceId},120000);}
  submitPurchase(params){return this.call('submitPurchase',params,120000);}
  purchaseTask(taskId,sourceId,query){return this.call('purchaseTask',{taskId,sourceId,query},180000);}
  downloadPurchase(params){return this.call('downloadPurchase',params,(params.timeoutMs||600000)+120000);}
  downloadPurchaseTemplate(params){return this.call('downloadPurchaseTemplate',params,(params.timeoutMs||60000)+Math.max(120000,(this.pageTimeoutMs||30000)*4));}
  preparePurchaseCreate(params){return this.call('preparePurchaseCreate',params,Math.max(180000,(this.pageTimeoutMs||30000)*12));}
  uploadPurchaseOnce(params,beforePurchaseImport){return this.call('uploadPurchaseOnce',params,Math.max(120000,(this.pageTimeoutMs||30000)*4),beforePurchaseImport);}
  purchaseImportTask(params){return this.call('purchaseImportTask',params,180000);}
  purchaseImportFailureFile(params){return this.call('purchaseImportFailureFile',params,25000);}
  queryCreateOrders(params){return this.call('queryCreateOrders',params,Math.max(180000,(this.pageTimeoutMs||30000)*12));}
  readPurchaseDetail(params){return this.call('readPurchaseDetail',params,180000);}
  async drain(){
    while(this.pending.size&&!this.closed)await new Promise(resolve=>setTimeout(resolve,40));
    if(this.stopping)await this.stopping;
  }
  stop(reason='SESSION_CLOSED'){
    if(this.stopping)return this.stopping;
    if(this.closed)return Promise.resolve();
    this.stopReason=reason;
    return this.stopping=new Promise(resolve=>{
      const timer=setTimeout(()=>{this.child.kill();},5000);
      this.child.once('close',()=>{clearTimeout(timer);resolve();});
      if(this.child.connected)this.child.send({method:'stop'},err=>{if(err&&!this.closed)this.child.kill();});
      else this.child.kill();
    });
  }
}
