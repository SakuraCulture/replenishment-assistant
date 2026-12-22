import path from 'node:path';
import {discover} from './environment.mjs';
import {readOnly} from './connection-journal.mjs';
import {BrowserClient} from './worker-client.mjs';
import {fail,sameIdentity,now,writeJson,canonical} from './common.mjs';

const writeOnce=new Set(['submitOnce','submitPurchase','uploadPurchaseOnce']);
const detached=client=>!!(client?.closed||client?.stopping||client?.connectionState==='DISCONNECTED');
const connectionErrors=new Set(['BROWSER_DISCONNECTED','READ_WORKER_TIMEOUT','CONNECTION_NOT_ESTABLISHED']);
function reconnectable(client,error){
  return connectionErrors.has(error.code)||detached(client)&&['BROWSER_OPERATION_FAILED','IDENTITY_CHECK_FAILED','SETUP_REQUIRED'].includes(error.code);
}
export async function invokeBoundRead(browser,method,args){
  try{return await browser.client[method](...args);}
  catch(error){
    if(!readOnly.has(method))throw error;
    if(browser.reconnect&&reconnectable(browser.client,error)){
      await browser.reconnect(error,method);
      browser.check();return browser.client[method](...args);
    }
    if(error.code!=='IDENTITY_RESPONSE_TIMEOUT'||browser.client.closed)throw error;
    browser.check();browser.onProgress({stage:'身份响应超时：保留原连接，重新核验后只重试本次查询一次'});
    const verified=await browser.client.recheckLogin(browser.config.tenantBinding);
    if(!sameIdentity(verified.identity,browser.config.tenantBinding))fail('WRONG_IDENTITY','共享连接恢复时身份发生变化');
    browser.check();return browser.client[method](...args);
  }
}

// Uses the component's existing browser worker and selectors. Never opens a new profile.
export class BoundBrowser{
  constructor({state,config,binding,signal,onProgress=()=>{},trace=()=>{},Client=BrowserClient,discoverEnvironment=discover}){
    Object.assign(this,{state,config,binding,signal,onProgress,trace,Client,discoverEnvironment});
    this.client=null;this.adapter={onReceipt:null};
    for(const method of ['verifyIdentity','querySingle','warehouseOptions','prepareExport','submitOnce','findTask','originalExportHistory','downloadPurchaseTemplate','preparePurchaseCreate','uploadPurchaseOnce','purchaseImportTask','purchaseImportFailureFile','queryCreateOrders','readPurchaseDetail','queryPurchase','preparePurchase','submitPurchase','purchaseTask','downloadPurchase']){
      this.adapter[method]=async(...args)=>{
        this.check();
        // A write must stay on the very page that completed its preflight.
        if(writeOnce.has(method)&&(!this.connected||detached(this.client)))
          fail('BROWSER_DISCONNECTED','原操作页已中断，保留原任务核对，未在其他页面重发');
        try{await this.ensure();}
        catch(error){
          if(!readOnly.has(method)||!connectionErrors.has(error.code))throw error;
          await this.reconnect(error,method);
        }
        this.check();
        if(method==='uploadPurchaseOnce')return this.client.uploadPurchaseOnce(args[0],this.adapter.beforePurchaseImport);
        return invokeBoundRead(this,method,args);
      };
    }
  }
  check(){if(this.signal?.aborted)fail('PAUSED','已请求暂停；未开始新的平台动作');}
  attachCallbacks(){
    this.client.trace=this.trace;
    this.client.onPhase=stage=>this.onProgress({stage});
    this.client.onReceipt=receipt=>{if(!this.state.recordReceipt(receipt))this.state.recordPurchaseReceipt(receipt);this.adapter.onReceipt?.(receipt);};
    this.client.onImportReceipt=receipt=>this.adapter.onImportReceipt?.(receipt);
  }
  async reconnect(error,method){
    this.check();this.trace('read_recovery',error.code,method);
    this.onProgress({stage:'正在恢复原翱象连接，核验身份后仅继续原查询'});
    this.connected=null;
    if(this.client?.disconnectReason!=='JOB_PAGE_CLOSED')await this.close('READ_RECOVERY');
    this.check();await this.ensure();
  }
  async ensure(){
    if(detached(this.client)){
      this.connected=null;
      if(this.client.closed||this.client.stopping||this.client.disconnectReason!=='JOB_PAGE_CLOSED')await this.close('RECONNECT');
    }
    if(this.client&&!this.client.closed&&this.connected)return;
    if(!this.binding?.enabled)fail('SETUP_REQUIRED','请先配置本机翱象连接');
    const env=await this.discoverEnvironment({extraDataRoot:this.binding.userDataRoot});this.check();
    const profile=env.profiles.find(p=>p.actualProfilePath.toLowerCase()===this.binding.actualProfilePath.toLowerCase());
    const edge=env.installations.find(e=>e.executable.toLowerCase()===this.binding.edgeExecutable.toLowerCase());
    if(!profile||!edge)fail('MACHINE_REBIND_REQUIRED','本机浏览器或已有用户配置变化，请重新绑定');
    if(!this.client||this.client.closed)this.client=new this.Client({
      onPhase:stage=>this.onProgress({stage}),
      onAccepted:receipt=>{if(!this.state.recordReceipt(receipt))this.state.recordPurchaseReceipt(receipt);this.adapter.onReceipt?.(receipt);},
      onImportReceipt:receipt=>this.adapter.onImportReceipt?.(receipt)
    });
    this.client.trace=this.trace;
    const connected=await this.client.connect({candidate:{...profile,edgeExecutable:edge.executable},
      expectedIdentity:this.config.tenantBinding,stateRoot:this.state.root,
      timeout:this.config.resourceLimits.connectTimeoutMs,pageTimeoutMs:this.config.resourceLimits.pageTimeoutMs,
      mode:this.config.browserInteraction?.mode||'background_tab',source:'D13'});
    if(!sameIdentity(connected.identity,this.config.tenantBinding))fail('WRONG_IDENTITY','浏览器身份与命令绑定不同');
    this.connected=connected;
    this.binding={...this.binding,edgeVersion:connected.facts.edgeVersion,actualProfilePath:connected.facts.actualProfilePath,identityVerifiedAt:now()};
    await writeJson(path.join(this.state.root,'config/machine.binding.json'),this.binding);
  }
  async close(reason){
    // Called only after the awaited operation settles. A pause does not kill an in-flight submission.
    await this.client?.stop(reason);this.client=null;this.connected=null;
  }
}

export class BoundBrowserPool{
  constructor(Browser=BoundBrowser){this.trace=()=>{};this.Browser=Browser;this.browser=null;this.key=null;}
  keyFor({binding,config}){
    return canonical({identity:config.tenantBinding,profile:binding.actualProfilePath,
      edge:binding.edgeExecutable,userDataRoot:binding.userDataRoot,profileDirectory:binding.profileDirectory,
      mode:config.browserInteraction?.mode||'background_tab',
      pageTimeoutMs:config.resourceLimits.pageTimeoutMs,connectTimeoutMs:config.resourceLimits.connectTimeoutMs});
  }
  async acquire(args){
    const key=this.keyFor(args);
    if(this.browser&&this.key!==key)await this.close('BINDING_CHANGED');
    if(!this.browser){this.browser=new this.Browser({...args,trace:this.trace});this.key=key;}
    else Object.assign(this.browser,args);
    if(this.browser.client)this.browser.attachCallbacks();
    return this.browser;
  }
  async forSetup(candidate,old,onPhase){
    const b=this.browser;
    if(b?.client&&!b.client.closed&&!b.client.stopping&&
      (b.client.connectionState!=='DISCONNECTED'||b.client.disconnectReason==='JOB_PAGE_CLOSED')&&old.config&&old.binding&&this.key===this.keyFor(old)&&
      old.binding.actualProfilePath.toLowerCase()===candidate.actual_profile_path.toLowerCase()&&
      old.binding.edgeExecutable.toLowerCase()===candidate.edge_executable.toLowerCase()){
      b.client.onPhase=onPhase;return b.client;
    }
    await this.close('SETUP_RECONNECT');return null;
  }
  adopt(args,client,connected){
    // Setup has exclusive operation ownership and already released any different profile.
    if(this.browser?.client&&this.browser.client!==client)fail('SESSION_CONFLICT','不能覆盖仍存活的浏览器连接');
    this.browser=new this.Browser({...args,trace:this.trace});this.key=this.keyFor(args);
    Object.assign(this.browser,{client,connected});this.browser.attachCallbacks();
  }
  status(){return {worker_pid:this.browser?.client?.child?.pid||null,connected:!!(this.browser?.connected&&!detached(this.browser.client))};}
  async close(reason){await this.browser?.close(reason);this.browser=null;this.key=null;}
}
