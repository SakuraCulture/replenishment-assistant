import fs from 'node:fs/promises';
import path from 'node:path';
import crypto from 'node:crypto';
import {AsyncLocalStorage} from 'node:async_hooks';
import {JobStore} from './job-store.mjs';
import {AccountSessions,accountId,validateIdentity} from './accounts.mjs';
import * as native from './product-export.mjs';
import {ARCHIVE,exportArchive,recoverArchive} from './archive-export.mjs';
import {CatalogError,check,now,sha,canonical,safeError,WAREHOUSES} from './common.mjs';
import {disconnectBounded} from './service-lifetime.mjs';
import {version as bindingVersion,retired,requireLive,resetPlan,resetBindings,withBindingGate} from './binding-recovery.mjs';
import {sameBinding} from './storage-paths.mjs';
import {OrderFlow} from './order-import.mjs';
import {AllocationFlow} from './order-allocation.mjs';
import {SaleoutPages} from './saleout-allocation.mjs';
import {browserFault} from './browser-recovery.mjs';

const businessAccount=a=>({id:a.id,warehouse:a.warehouse,expectedCompany:a.expectedCompany,expectedCoid:a.expectedCoid,expectedUid:a.expectedUid,mappingVerified:a.mappingVerified,bindingVersion:a.bindingVersion,binding:a.binding});
const unresolved=i=>!retired(i)&&(i.native?.submissions>0||i.native?.nativeTaskRef)&&!['FAILED_CONFIRMED','DOWNLOADED'].includes(i.native.stage)&&!i.adoption;
const scopedActions=new Set(['sync.start','sync.resume','sync.retry_unsubmitted','sync.status','sync.stop',
  'sync.provide_observation','sync.record_adoption_error','sync.acknowledge_adoption','session.release']);

// Only a new allocation preview selects work automatically. Explicit recovery
// still addresses the original batch/item, including its account and manifest.
const stockPurposes=new Set(['default_catalog','allocation_baseline']);
function pendingStockExports(data,{warehouse,expected_catalog_digest:current},purpose){
  const pending=[];
  let latestApplied=-Infinity;
  for(const batch of Object.values(data.batches)){
    if(!stockPurposes.has(batch.purpose))continue;
    for(const item of batch.items){
      if(item.account.warehouse!==warehouse||retired(item))continue;
      const n=item.native;
      // Retrying yesterday's download changes updatedAt but not the stock observation.
      const queried=Date.parse(n?.scope?.queriedAt??n?.createdAt??batch.createdAt);
      if(item.adoption){
        if(item.stage==='APPLIED'&&item.adoption.warehouse===warehouse&&queried>latestApplied)
          latestApplied=queried;
        continue;
      }
      if(n?.stage==='FAILED_CONFIRMED')continue;
      if(['SUBMITTING','SUBMISSION_UNKNOWN'].includes(n?.stage)||n?.submissions>0&&!n.nativeTaskRef)
        throw new CatalogError('SUBMISSION_UNKNOWN',warehouse+'原库存导出受理不明，待核原导出。请在仓商品资料采集记录核对原批 '+batch.id);
      if(!batch.allocationPreview&&!n?.nativeTaskRef)continue;
      pending.push({batch,item,queried});
    }
  }
  return pending.filter(({batch,item,queried})=>{
    if(item.migration?.needs_binding)return true;
    if(queried<latestApplied)return false;
    // A scheduled or manual publication can also replace the host's basis.
    // A validated file may be awaiting only its host acknowledgement after a crash.
    const changed=current&&Object.hasOwn(item,'expected_catalog_digest')&&item.expected_catalog_digest!==current;
    if(changed&&(!item.receipt||item.adoption_error))return false;
    if(item.stopped||batch.state==='STOPPED')
      throw new CatalogError('PENDING_TASK',warehouse+'原采集已人工停止。请在仓资料采集记录明确继续或结束原批 '+batch.id);
    if(batch.purpose!==purpose){
      if(!item.native?.nativeTaskRef)return false;
      throw new CatalogError('PENDING_TASK',warehouse+'已受理另一用途的库存采集，请在仓资料采集记录核对原批 '+batch.id+'，未重复导出');
    }
    return true;
  });
}

export class CatalogService {
  static async open({stateRoot,parentPid,bridgeRoot,lockRoot,forbiddenRoots,storageAliases,validator,driver}){
    return new CatalogService({stateRoot,bridgeRoot,lockRoot,forbiddenRoots,storageAliases,validator,
      driver:typeof driver?.close==='function'?driver:undefined,
      store:await JobStore.open(stateRoot,{parentPid})});
  }
  constructor({store,stateRoot,bridgeRoot,lockRoot,forbiddenRoots,storageAliases=[],validator,driver,orderPages}){
    Object.assign(this,{store,stateRoot,validator,storageAliases});this.ordersActive=null;this.catalogActive=new Map();this.operation=new AsyncLocalStorage();this.shuttingDown=false;this.sequence=0;this.controlTail=Promise.resolve();
    this.sessions=driver?null:new AccountSessions({stateRoot,bridgeRoot,lockRoot,forbiddenRoots,storageAliases,phase:(phase,message)=>{const active=this.operation.getStore();if(active)active.phase={phase,message,at:now()};}});
    this.driver=driver||{
      binding:(...a)=>this.sessions.binding(...a),
      automaticBinding:(...a)=>this.sessions.automaticBinding(...a),
      inspect:(...a)=>this.sessions.inspect(...a),
      page:(...a)=>this.sessions.page(...a),
      orderScope:(...a)=>this.sessions.orderScope(...a),
      orderMark:(...a)=>this.sessions.orderMark(...a),
      disconnect:account=>this.sessions.disconnect(account.binding),
      query:(page,a)=>native.queryAll(page,a),
      export:(page,o)=>native.exportAll(page,o),
      recover:(page,o)=>native.receiveKnownExport(page,o),
      exportArchive,recoverArchive,
      validate:(file,o)=>native.validateProductFile(file,{...o,validator}),
      close:()=>this.sessions.close(),
    };
    this.orders=new OrderFlow(this.driver,{pages:orderPages});
    this.dailyFlows=new Map();
    this.dailyActive=new Map();
    this.newDailyFlow=()=>new OrderFlow(this.driver,{pages:orderPages});
    this.allocations=new AllocationFlow(this.driver,{store:this.store,root:stateRoot,pages:new SaleoutPages()});
  }
  allActive(){return [this.ordersActive,...this.dailyActive.values(),...this.catalogActive.values()].filter(Boolean);}
  get active(){return this.allActive()[0]||null;}
  requireScope(c,warehouses){
    if(c.scoped&&warehouses.some(wh=>!c.scope.includes(wh)))
      throw new CatalogError('SESSION_CONFLICT','仓项超出本次仓资料操作权');
  }
  async requireSlot(warehouses,scoped){
    const active=this.allActive();
    if(active.some(item=>!scoped||!item.scoped||item.warehouses.some(w=>warehouses.includes(w))))
      throw new CatalogError('BUSY','所用仓浏览器已有原操作，请等本仓释放');
    if(scoped){
      const all=[...warehouses,...active.flatMap(item=>item.warehouses)];
      const accounts=this.store.accounts().filter(a=>all.includes(a.warehouse));
      const profiles=[];const enterprises=[];
      for(const a of accounts){
        validateIdentity(a);
        const dir=a.binding.userDataRoot;
        if(!dir)throw new CatalogError('ACCOUNT_UNVERIFIED','缺少专用浏览器配置');
        const real=this.sessions?await fs.realpath(dir):path.resolve(dir);
        profiles.push(real.toLowerCase());enterprises.push(String(a.expectedCoid));
      }
      if(accounts.length!==all.length||new Set(profiles).size!==all.length||new Set(enterprises).size!==all.length)
        throw new CatalogError('ACCOUNT_ISOLATION','各仓须使用独立且已核验的实例和企业');
    }
  }
  async patch(batchId,itemId,change){
    await this.store.write(data=>{
      const b=data.batches[batchId],i=b?.items.find(i=>i.id===itemId);if(!i)throw Error('原任务不存在');
      requireLive(i);
      Object.assign(i,change,{updatedAt:now()});b.updatedAt=now();b.sequence=(b.sequence||0)+1;
    });
  }
  current(batch,item){return requireLive(this.store.batch(batch).items.find(i=>i.id===item));}
  status(batchId,{includeBatches=true,includeOperationHistory=true,operationId}={}){
    const active=batchId?this.catalogActive.get(batchId):this.active;
    const data=this.store.read();
    const accounts=Object.values(data.accounts||{});
    const operationHistory=data.operations||{};
    let operations={};
    if(includeOperationHistory){
      operations=operationHistory;
    }else if(typeof operationId==='string'&&Object.hasOwn(operationHistory,operationId)){
      operations={[operationId]:operationHistory[operationId]};
    }
    let batches=[];
    if(batchId){
      batches=[this.store.batch(batchId)];
    }else if(includeBatches){
      batches=Object.values(data.batches).slice(-50).reverse();
    }
    return {protocol:'jst.catalog.v1',running:!!active,
      active:active?{id:active.id,kind:active.kind,stopRequested:active.controller.signal.aborted,phase:active.phase}:null,
      accounts,operations,binding_epochs:data.bindingEpochs||{},rebind_required:data.rebindRequired||{},
      connections:this.sessions?.status(accounts)||[],batches};
  }
  command(c){
    if(['capabilities','sync.status','session.health','sync.stop','shutdown'].includes(c.action))return this.dispatch(c);
    if(c.scoped&&(c.action==='order.payment_detail'||c.daily_order_session===true&&
        ['order.probe','order.preview','order.stage_import','order.import','order.lookup'].includes(c.action))){
      // Register the read under the same guard as sync.start, but do not
      // serialize an independent warehouse behind its page response.
      const admitted=this.controlTail.catch(()=>{}).then(()=>this.beginPaymentRead(c));
      this.controlTail=admitted.then(()=>{},()=>{});
      return admitted.then(job=>job.response);
    }
    const op=this.controlTail.catch(()=>{}).then(()=>this.dispatch(c));this.controlTail=op;return op;
  }
  async verifyReadSlot(c,warehouse){
    if(!c.lease_id||!WAREHOUSES.includes(warehouse)||!Array.isArray(c.scope)
        ||c.scope.length!==1||c.scope[0]!==warehouse||c.item_id)
      throw new CatalogError('SESSION_CONFLICT','本次原单查询仅限授权仓库');
    if(this.shuttingDown)throw new CatalogError('CLOSING','采集服务正在安全关闭');
    if(this.ordersActive||this.allActive().some(item=>item.owner===c.lease_id))
      throw new CatalogError('BUSY','当前原单仍在核对，请等待原操作结束');
    await this.requireSlot([warehouse],true);
    if(this.shuttingDown)throw new CatalogError('CLOSING','采集服务正在安全关闭');
  }
  async beginPaymentRead(c){
    const wh=c.spec?.warehouse??c.warehouse;
    if(c.warehouse&&c.warehouse!==wh)throw new CatalogError('SESSION_CONFLICT','原订单没有本仓权限');
    await this.verifyReadSlot(c,wh);
    if(c.daily_order_session===true){
      const entry=this.dailyFlows.get(wh);
      if(entry?.owner!==c.lease_id){
        this.dailyFlows.set(wh,{owner:c.lease_id,orders:this.newDailyFlow()});
      }
    }
    return {response:this.orderOperation(c)};
  }
  async dispatch(c){
    const action=c.action;
    if(c.scoped&&action==='session.reset'){
      await this.verifyReadSlot(c,c.warehouse);
    }else if(c.scoped){
      if(!scopedActions.has(action)||!c.lease_id||!Array.isArray(c.scope)||!c.scope.length||c.scope.some(w=>!WAREHOUSES.includes(w)))
        throw new CatalogError('SESSION_CONFLICT','本次操作权只适用于指定仓的资料采集');
      if(c.item_id){
        this.requireScope(c,[this.current(c.batch_id,c.item_id).account.warehouse]);
        const active=this.catalogActive.get(c.batch_id);
        if(active&&active.owner!==c.lease_id)throw new CatalogError('SESSION_CONFLICT','本次回执不属于该活动原任务');
      }
    }
    if(action==='capabilities')return {protocol:'jst.catalog.v1',component_version:'0.31.0',dedicated_browser:true,password_login:false,warehouse_slots:true,background_payment_slot:true,daily_order_slots:true};
    // Callers follow one acknowledged account operation without copying its history into the reply.
    if(action==='sync.status')return this.status(c.batch_id,{
      includeBatches:c.include_batches!==false,includeOperationHistory:false,operationId:c.operation_id,
    });
    if(action==='sync.migration_snapshot'){
      if(this.active)throw new CatalogError('BUSY','请先安全结束聚水潭采集或核验，再导出迁移包');
      await this.store.tail.catch(()=>{});return this.store.read();
    }
    if(action==='session.health')return {connections:this.sessions?.status(this.store.accounts())||[]};
    if(action==='session.release'){
      const owned=this.allActive().filter(item=>!c.lease_id||item.owner===c.lease_id);
      for(const item of owned)item.controller.abort();
      if(!c.scoped&&!owned.length&&!this.active)this.orders.permits.clear();
      if(!owned.length)for(const [wh,entry] of this.dailyFlows){
        if(!c.lease_id||entry.owner===c.lease_id)this.dailyFlows.delete(wh);
      }
      return {idle:!owned.length};
    }
    if(action==='sync.stop'||action==='shutdown'){
      if(action==='shutdown')this.shuttingDown=true;
      const owned=this.allActive().filter(item=>(!c.batch_id||c.batch_id===item.id)&&(!c.lease_id||item.owner===c.lease_id));
      for(const item of owned)item.controller.abort();
      return {stop_requested:true,still_running:!!owned.length};
    }
    if(action==='sync.provide_observation'){
      const i=this.current(c.batch_id,c.item_id);
      if(!i||i.observationRequest!==c.token||i.stage!=='WAIT_HOST')throw new CatalogError('STALE_OBSERVATION','查询依据请求已变化');
      if(i.observation&&canonical(i.observation)!==canonical(c.observation))throw Error('同一查询不能替换库存观察');
      await this.patch(c.batch_id,c.item_id,{observation:c.observation});return {accepted:true};
    }
    if(action==='sync.record_adoption_error'){
      const i=this.current(c.batch_id,c.item_id);if(!i?.receipt||i.adoption)throw Error('该项不可记录采用错误');
      await this.patch(c.batch_id,c.item_id,{adoption_error:String(c.message).slice(0,2000)});return {accepted:true};
    }
    if(action==='sync.acknowledge_adoption'){
      return withBindingGate(this.stateRoot,async()=>{
        const i=this.current(c.batch_id,c.item_id);
        if(!i?.receipt||i.receipt.source_sha256!==c.receipt?.source_sha256||i.account.warehouse!==c.receipt?.warehouse)throw Error('采用回执与原文件/仓不符');
        if(i.adoption&&canonical(i.adoption)!==canonical(c.receipt))throw Error('原采用回执不能覆盖');
        if(!i.adoption&&bindingVersion(this.store.read(),i.account.warehouse)!==(i.account.bindingVersion??0))
          throw new CatalogError('CONFIG_CONFLICT','原采集绑定已变化，未登记采用回执');
        if(!i.adoption)await this.patch(c.batch_id,c.item_id,{adoption:c.receipt,stage:'APPLIED',error:null,adoption_error:null});
        return {accepted:true};
      });
    }
    if(this.shuttingDown)throw new CatalogError('CLOSING','采集服务正在安全关闭');
    if(action==='accounts.reset_preview'){
      if(this.active)throw new CatalogError('BUSY','请先安全停止当前采集或核验');
      const {basis,...plan}=resetPlan(this.store.read(),c.warehouses);return plan;
    }
    if(action==='accounts.reset_bindings')return resetBindings(this,c);
    if(action==='accounts.bind'||action==='accounts.set_enabled'){
      if(this.active&&(action!=='accounts.set_enabled'||this.active.kind!=='batch'))throw new CatalogError('BUSY','请先结束当前采集或核验');
      return this.configure(c);
    }
    if(action==='sync.start')return this.start(c);
    if(this.active&&!(c.scoped&&action==='session.reset')&&!['sync.resume','sync.retry_unsubmitted'].includes(action))
      throw new CatalogError('BUSY','已有采集或账号核验在运行，可查看状态或停止');
    if(action==='order.capabilities')return {probe:true,preview:true,ordinary_audit:true,allocation:true,payment_detail:true,
      allocation_quantity_contract:'final_saleout_and_native_transaction',allocation_live_validated:false};
    if(['order.probe','order.preview','order.stage_import','order.import','order.lookup','order.stage_audit','order.audit','order.allocation','order.payment_detail'].includes(action))
      return this.orderOperation(c);
    if(action==='session.reset'){
      this.dailyFlows.delete(c.warehouse);
      const a=this.store.read().accounts?.[c.warehouse];
      if(!a||!WAREHOUSES.includes(c.warehouse))throw new CatalogError('ACCOUNT_UNVERIFIED','请先保存本仓账号配置');
      if(!this.sessions)throw new CatalogError('SESSION_UNAVAILABLE','当前连接不支持主动重连');
      await this.sessions.disconnect(a.binding);
      return {disconnected:true,warehouse:c.warehouse};
    }
    if(['accounts.ensure','accounts.auto','accounts.probe','accounts.verify','accounts.open_login'].includes(action))return this.accountOperation(c);
    if(action==='sync.resume'||action==='sync.retry_unsubmitted')return this.resume(c);
    throw new CatalogError('UNKNOWN_ACTION','未知商品资料操作');
  }
  async resume(c){
    const b=this.store.batch(c.batch_id),ids=c.item_ids||b.items.filter(i=>!i.adoption&&!retired(i)).map(i=>i.id);
    if(this.catalogActive.has(b.id))throw new CatalogError('BUSY','原采集仍在执行，可继续查看原进度');
    if(b.items.some(i=>ids.includes(i.id)&&i.migration?.needs_binding))throw new CatalogError('MIGRATION_BINDING_REQUIRED','迁入任务已暂停；请先在本机核验相同仓账号并确认保存，再继续原任务，不会重发已受理导出');
    if(!ids.length||new Set(ids).size!==ids.length||ids.some(id=>!b.items.some(i=>i.id===id)))throw Error('恢复项无效');
    ids.forEach(id=>requireLive(b.items.find(i=>i.id===id)));
    if(c.action==='sync.retry_unsubmitted'&&ids.some(id=>{
      const item=b.items.find(i=>i.id===id),n=item.native;
      return item.adoption||item.receipt||n?.nativeTaskRef||n?.submissions>0||
        !['QUEUED','INTENT_RECORDED'].includes(item.stage)||
        (n&&(n.stage!=='INTENT_RECORDED'||n.submissions!==0));
    }))throw new CatalogError('SUBMISSION_UNKNOWN','该项可能已经提交，只能核对原任务');
    if(c.allocation_preview&&(!stockPurposes.has(b.purpose)||ids.length!==1||c.purpose&&c.purpose!==b.purpose))
      throw new CatalogError('REPORT_SCOPE','库存分配预览只可继续原仓的库存任务');
    if(c.allocation_preview&&(b.state==='STOPPED'||b.items.some(i=>ids.includes(i.id)&&i.stopped)))
      throw new CatalogError('PENDING_TASK','原采集已人工停止，请在仓资料采集记录明确继续');
    const warehouses=b.items.filter(i=>ids.includes(i.id)).map(i=>i.account.warehouse);
    this.requireScope(c,warehouses);
    if(c.recover_only&&b.items.some(i=>ids.includes(i.id)&&!i.native?.nativeTaskRef))
      throw new CatalogError('NEEDS_ORIGINAL_TASK','本次仅回收已受理原任务，未取得原平台编号的仓项继续待核');
    if(c.native_task_ref&&b.items.some(i=>ids.includes(i.id)&&i.native?.nativeTaskRef!==c.native_task_ref))
      throw new CatalogError('REPORT_SCOPE','原库存任务号已变化，请核对仓资料采集记录');
    await this.requireSlot(warehouses,!!c.scoped);
    this.launch(b.id,'batch',(signal,active)=>this.run(b.id,ids,signal,active),warehouses,c);return {batch_id:b.id};
  }
  async orderOperation(c){
    const wh=c.spec?.warehouse||c.warehouse;
    const data=this.store.read();
    const account=data.accounts?.[wh];
    if(!account||data.rebindRequired?.[wh])throw new CatalogError('ACCOUNT_UNVERIFIED','请先核验对应仓专用账号');
    validateIdentity(account);
    const active={id:crypto.randomUUID(),kind:'order',owner:c.lease_id,scoped:!!c.scoped,
      warehouses:[wh],controller:new AbortController(),
      phase:{phase:'ORDER',message:'聚水潭订单操作',warehouse:wh,at:now()}};
    const daily=c.scoped&&c.daily_order_session===true;
    const flow=daily?this.dailyFlows.get(wh)?.orders:this.orders;
    if(daily)this.dailyActive.set(wh,active);
    else this.ordersActive=active;
    let page;
    try{
      active.promise=this.operation.run(active,()=>c.action==='order.allocation'?this.allocations.run(c,account,active.controller.signal):flow.run(c.action.slice(6),c,account,active.controller.signal,p=>{page=p;}));
      return await active.promise;
    }catch(e){
      if (process.env.JST_AUTO_ORDER_DIAGNOSTIC==='1') {
        const location=String(e?.stack||'').match(/(?:order-import|order-list|product-export)\.mjs:\d+:\d+/g)||[];
        const operation=String(e?.message||'').match(/^(?:page|frame|locator)\.[a-zA-Z]+(?=:)/)?.[0];
        console.error('订单页面诊断 '+JSON.stringify({action:c.action,name:e?.name,
          code:e instanceof CatalogError?e.code:undefined,operation,location}));
      }
      if(c.action==='order.payment_detail'||c.action==='order.lookup'&&c.identity_only){
        const fault=browserFault(e,page);
        if(fault==='connection')throw new CatalogError('JST_CONNECTION_LOST','查询原单时本仓浏览器连接中断');
        if(fault==='location')throw new CatalogError('JST_PAGE_LOCATION','本仓原订单查询页面未能定位所需控件');
      }
      if(e instanceof CatalogError)throw e;
      // Browser exception traces may embed fields from a locator or a form.
      throw new CatalogError('ORDER_PAGE_CHANGED','聚水潭页或连接响应待核');
    }finally{
      if(this.ordersActive===active)this.ordersActive=null;
      if(this.dailyActive.get(wh)===active)this.dailyActive.delete(wh);
    }
  }
  async configure(c,verified=null){
    const data=this.store.read(),old=data.accounts?.[c.warehouse];if(!WAREHOUSES.includes(c.warehouse))throw Error('未知仓库');
    const epoch=bindingVersion(data,c.warehouse);
    if(epoch!==c.expected_version)throw new CatalogError('CONFIG_CONFLICT','账号设置已由其他窗口更新，请重新核对');
    if(c.action==='accounts.set_enabled'){
      if(!old||typeof c.enabled!=='boolean')throw Error('账号或启用状态无效');
      if(c.expected_enabled_version!==undefined&&c.expected_enabled_version!==(old.enabledVersion||0))
        throw new CatalogError('CONFIG_CONFLICT','本仓启停状态已由其他窗口更新，请刷新后重试');
      if(old.enabled===c.enabled)return old;
      // This switch controls future work, not the identity of frozen tasks.
      // Keep bindingVersion and pending evidence intact; never abort a commit.
      const next={...old,enabled:c.enabled,enabledVersion:(old.enabledVersion||0)+1};
      await this.store.write(d=>{d.accounts[c.warehouse]=next;});return next;
    }
    let next;
    {
      const op=verified||data.operations?.[c.probe_id];
      if(op?.retirement||(op?.bindingEpoch!==undefined&&op.bindingEpoch!==epoch))throw new CatalogError('PROBE_STALE','原核验已随绑定纠错失效，请重新核验浏览器');
      if(op?.state!=='SUCCEEDED'||!['accounts.probe','accounts.auto','accounts.ensure'].includes(op.action)||op.warehouse!==c.warehouse||c.mapping_verified!==true)throw Error('请完成本仓账号核验并确认库存范围');
      const r=op.result;next={id:accountId(c.warehouse),warehouse:c.warehouse,expectedCompany:r.scope.company,
        expectedCoid:r.scope.coid,expectedUid:r.scope.uid,binding:r.binding,mappingVerified:true,enabled:true,
        mappingEvidence:op.action==='accounts.ensure'?'应用启动自动准备'+c.warehouse+'专用浏览器，登录身份核验后保存':
          op.action==='accounts.auto'?'用户选择'+c.warehouse+'专用浏览器自动配置，登录账号核验后保存':'业务在本机确认该账号资料对应'+c.warehouse,verifiedAt:op.finishedAt};
      const imported=Object.values(data.batches).flatMap(b=>b.items).filter(i=>!retired(i)&&!i.adoption&&i.account.warehouse===c.warehouse&&i.migration?.needs_binding);
      if(imported.some(i=>i.account.expectedCoid!==next.expectedCoid||i.account.expectedUid!==next.expectedUid))throw new CatalogError('MIGRATION_ACCOUNT_MISMATCH','本机核验账号与迁入原采集账号不同；原任务和文件保留，请使用原仓账号核验，不会用新账号重发原任务');
      if(!imported.length&&old&&old.mappingVerified&&old.expectedCompany===next.expectedCompany&&old.expectedCoid===next.expectedCoid&&old.expectedUid===next.expectedUid&&sameBinding(old.binding,next.binding,this.storageAliases))return old;
      if(Object.values(data.batches).some(b=>b.items.some(i=>!retired(i)&&!i.migration?.needs_binding&&i.account.warehouse===c.warehouse&&(unresolved(i)||!i.adoption&&i.receipt))))
        throw new CatalogError('PENDING_TASK','本仓旧采集占用当前绑定。请先用“纠正本仓绑定”归档旧采集；两仓互换时用“纠正两仓错绑”');
      for(const a of Object.values(data.accounts||{}))if(a.warehouse!==c.warehouse&&(
          a.expectedCoid===next.expectedCoid&&a.expectedUid===next.expectedUid||sameBinding(a.binding,next.binding,this.storageAliases)))throw Error('两个仓不能使用同一账号或浏览器绑定');
    }
    next.bindingVersion=epoch+1;
    if(this.sessions&&old?.binding&&!sameBinding(old.binding,next.binding,this.storageAliases))await this.sessions.disconnect(old.binding);
    await withBindingGate(this.stateRoot,()=>this.store.write(d=>{
      if(bindingVersion(d,c.warehouse)!==epoch)throw new CatalogError('CONFIG_CONFLICT','仓绑定已变化，请重新核对');
      d.accounts||={};d.accounts[c.warehouse]=next;if(d.bindingEpochs)d.bindingEpochs[c.warehouse]=next.bindingVersion;if(d.rebindRequired)delete d.rebindRequired[c.warehouse];
      if(c.action==='accounts.bind')for(const b of Object.values(d.batches))for(const i of b.items)
        if(i.migration?.needs_binding&&!i.adoption&&!retired(i)&&i.account.warehouse===c.warehouse){
          i.account=businessAccount(next);i.migration={...i.migration,needs_binding:false,verified_at:now()};
        }
    }));return next;
  }
  launch(id,kind,fn,warehouses=[],command={}){
    if(this.shuttingDown)throw new CatalogError('CLOSING','正在安全关闭，未开始新动作');
    const active={id,kind,owner:command.lease_id,scoped:!!command.scoped,allocationPreview:command.allocation_preview===true,warehouses,controller:new AbortController(),phase:{phase:'STARTING',message:'准备中',at:now()}};
    active.recoveryLimit=Number.isInteger(command.recovery_remaining)?Math.max(0,Math.min(4,command.recovery_remaining)):4;
    if(command.action==='sync.retry_unsubmitted')active.recoveryLimit=0;
    active.recoveryUntil=Number.isSafeInteger(command.recovery_until)?command.recovery_until:null;
    this.catalogActive.set(id,active);active.promise=Promise.resolve().then(()=>this.operation.run(active,()=>fn(active.controller.signal,active))).catch(async e=>{
      await this.store.write(d=>{if(kind==='batch'){if(d.batches[id].items.every(i=>i.adoption||retired(i)))return;d.batches[id].error=safeError(e);d.batches[id].state='NEEDS_ATTENTION';}else if(d.operations?.[id]&&!d.operations[id].retirement)Object.assign(d.operations[id],{state:'FAILED',error:safeError(e)});});
    }).finally(()=>this.catalogActive.delete(id));
  }
  async accountOperation(c){
    if(!WAREHOUSES.includes(c.warehouse))throw Error('未知仓库');
    const initial=this.store.read(),epoch=bindingVersion(initial,c.warehouse);
    if(c.action==='accounts.ensure'&&initial.rebindRequired?.[c.warehouse])throw new CatalogError('ACCOUNT_REBIND_REQUIRED','本仓绑定已解除，请在商品资料窗口核验正确公司并确认保存；未自动沿用旧绑定');
    if(['accounts.ensure','accounts.auto'].includes(c.action)&&epoch!==c.expected_version)
      throw new CatalogError('CONFIG_CONFLICT','账号设置已更新，请刷新后重试');
    const id=crypto.randomUUID();await this.store.write(d=>{d.operations||={};d.operations[id]={id,action:c.action,warehouse:c.warehouse,bindingEpoch:epoch,state:'RUNNING',createdAt:now()};});
    this.launch(id,'account',async signal=>{
      const data=this.store.read(),a=data.accounts?.[c.warehouse];let binding,result;
      try{
        if(c.action==='accounts.ensure'&&a){
          validateIdentity(a);
          if(!a.enabled)throw new CatalogError('ACCOUNT_DISABLED','本仓自动同步已停用，保留原设置');
          binding=a.binding;
        }
        else if(['accounts.auto','accounts.ensure'].includes(c.action))binding=await this.driver.automaticBinding(c.warehouse,Object.values(data.accounts||{}).filter(x=>x.warehouse!==c.warehouse),signal);
        else if(c.action==='accounts.probe')binding=await this.driver.binding(c,Object.values(data.accounts||{}).filter(x=>x.warehouse!==c.warehouse));
        else{
          const probe=data.operations?.[c.probe_id];
          if(c.action==='accounts.open_login'&&probe?.warehouse===c.warehouse&&probe.binding)binding=probe.binding;
          else{if(!a)throw Error('该仓尚未绑定，请先核验专用浏览器');binding=a.binding;}
        }
        if(c.action==='accounts.open_login'){await this.driver.page({binding},signal,{loginOnly:true});result={opened:true};}
        else{
          const scope=await this.driver.inspect(binding,c.company||a?.expectedCompany,signal,{waitForLogin:c.action==='accounts.auto'});
          if(a&&['accounts.verify','accounts.auto','accounts.ensure'].includes(c.action))native.requireWarehouseAccount(scope,a);
          result={scope,binding};
        }
        check(signal);
        if(['accounts.auto','accounts.ensure'].includes(c.action)){
          // An unchanged verified binding must not invalidate pending batch versions.
          if(data.rebindRequired?.[c.warehouse]||(c.action==='accounts.auto'&&c.require_confirmation===true)){
            result.requires_confirmation=true;
          }
          else if(a&&sameBinding(a.binding,binding,this.storageAliases)){
            result.account=a;
          }else{
            result.account=await this.configure({action:'accounts.bind',warehouse:c.warehouse,expected_version:c.expected_version,mapping_verified:true},
              {state:'SUCCEEDED',action:c.action,warehouse:c.warehouse,result,finishedAt:now()});
          }
        }
        await this.store.write(d=>Object.assign(d.operations[id],{state:'SUCCEEDED',result,finishedAt:now()}));
      }catch(e){
        await this.store.write(d=>Object.assign(d.operations[id],{state:e.code==='LOGIN_REQUIRED'?'LOGIN_REQUIRED':signal.aborted?'CANCELLED':'FAILED',error:safeError(e),binding,finishedAt:now()}));
      }
    },[c.warehouse],c);return {operation_id:id};
  }
  async start(c){
    if(!/^[a-zA-Z0-9_-]{8,100}$/.test(c.operation_id||'')||!['default_catalog','allocation_baseline','scheduled_replenishment','stockout_analysis'].includes(c.purpose))throw Error('同步意图缺少稳定编号或用途');
    if(!Array.isArray(c.items)||!c.items.length||c.items.length>2||new Set(c.items.map(i=>i.warehouse)).size!==c.items.length)throw Error('请选择一仓或两仓，不可重复');
    const warehouses=c.items.map(i=>i.warehouse);this.requireScope(c,warehouses);
    const allocationPreview=c.allocation_preview===true;
    if(allocationPreview&&(!stockPurposes.has(c.purpose)||warehouses.length!==1))
      throw new CatalogError('REPORT_SCOPE','库存分配预览须按单仓刷新');
    const data=this.store.read(),fingerprint=sha(canonical({operation_id:c.operation_id,purpose:c.purpose,items:c.items,
      ...(allocationPreview?{allocation_preview:true}:{})}));
    const existing=Object.values(data.batches).find(b=>b.operation_id===c.operation_id);
    if(existing){if(existing.fingerprint!==fingerprint)throw Error('同一同步编号对应不同范围');if(existing.items.some(retired))throw new CatalogError('ITEM_RETIRED','原采集已在本地结束，请明确新建采集；未重放旧导出');return {batch_id:existing.id,reused:true};}
    if(c.recover_only)throw new CatalogError('NEEDS_ORIGINAL_TASK','未找到原仓导出任务；本次仅核对原记录');
    if(allocationPreview){
      const warehouse=warehouses[0];
      const pending=pendingStockExports(data,c.items[0],c.purpose);
      if(pending.length>1)
        throw new CatalogError('PENDING_TASK',warehouse+'有多笔未完成的库存采集，请在仓商品资料采集记录核对原任务');
      if(pending.length===1){
        const {batch,item}=pending[0],native=item.native;
        const result=await this.resume({...c,action:'sync.resume',batch_id:batch.id,item_ids:[item.id]});
        return {...result,resumed:true,native_task_ref:native?.nativeTaskRef||null};
      }
    }
    await this.requireSlot(warehouses,!!c.scoped);
    const independent=c.independent_observation===true&&c.purpose!=='allocation_baseline'&&!!this.driver.exportArchive;
    const items=c.items.map((i,index)=>{
      const a=data.accounts?.[i.warehouse];if(!a?.enabled)throw Error(i.warehouse+'尚未启用自动同步');validateIdentity(a);
      if(!independent&&Object.values(data.batches).some(b=>b.items.some(x=>x.account.id===a.id&&unresolved(x))))throw new CatalogError('PENDING_TASK',i.warehouse+'有已受理未决任务，请继续原批次');
      return {id:crypto.randomUUID(),index,account:businessAccount(a),expected_catalog_digest:i.expected_catalog_digest??null,
        ...(this.driver.exportArchive?{sourceFormat:ARCHIVE}:{}),stage:'QUEUED',native:null,receipt:null,adoption:null,observation:null,error:null};
    });
    const id=crypto.randomUUID();await this.store.write(d=>{d.batches[id]={id,operation_id:c.operation_id,fingerprint,purpose:c.purpose,
      ...(allocationPreview?{allocationPreview:true}:{}),state:'QUEUED',createdAt:now(),items};});
    this.launch(id,'batch',(signal,active)=>this.run(id,items.map(i=>i.id),signal,active),warehouses,c);return {batch_id:id};
  }
  async observation(batchId,itemId,signal){
    const token=crypto.randomUUID();await this.patch(batchId,itemId,{stage:'WAIT_HOST',observationRequest:token,observation:null});
    const until=Date.now()+30000;
    while(!this.current(batchId,itemId).observation){check(signal);if(Date.now()>until)throw new CatalogError('HOST_TIMEOUT','主应用未提供查询前库存依据，未提交导出');await new Promise(r=>setTimeout(r,50));}
  }
  async run(batchId,ids,signal,active){
    await this.store.write(d=>{const b=d.batches[batchId];b.items.filter(i=>ids.includes(i.id)).forEach(requireLive);b.state='RUNNING';b.error=null;});
    const items=this.store.batch(batchId).items.filter(i=>ids.includes(i.id)&&!i.adoption&&!retired(i));
    if(active.scoped&&items.length>1)await Promise.allSettled(items.map(i=>this.runItem(batchId,i,signal,active))).then(results=>{
      const failed=results.find(r=>r.status==='rejected');if(failed)throw failed.reason;
    });
    else for(const item of items)await this.runItem(batchId,item,signal,active);
    await this.store.write(d=>{const b=d.batches[batchId];b.state=signal.aborted?'STOPPED':b.items.every(i=>i.receipt||i.adoption)?'FILES_READY':'NEEDS_ATTENTION';b.finishedAt=now();});
  }
  async runItem(batchId,initial,signal,active){
    if(signal.aborted)return;
    const id=initial.id,a=initial.account;
    const batch=this.store.batch(batchId);
    const preview=stockPurposes.has(batch.purpose)&&active.allocationPreview;
    const unattended=preview||['scheduled_replenishment','stockout_analysis'].includes(batch.purpose);
    let page,lastPhase='CONNECTING',reentered=false,reconnected=false,remaining=active.recoveryLimit;
    const phase=async(stage,message)=>{
      lastPhase=stage;
      active.phase={phase:stage,message,warehouse:a.warehouse,at:now()};
    };
    const getPage=async()=>{page=null;page=await this.driver.page(a,signal);return page;};
    try{
      if(initial.stopped)await this.patch(batchId,id,{stopped:false});
      for(;;){
        try{
          await this.collectItem(batchId,id,a,signal,phase,getPage,reentered||reconnected);
          return;
        }catch(error){
          check(signal);
          const item=this.current(batchId,id),n=item.native;
          if(!unattended||reconnected||n?.submissions>0&&!n.nativeTaskRef||
              ['SUBMITTING','SUBMISSION_UNKNOWN'].includes(n?.stage))throw error;
          // A timeout of a read before dispatch is different from a timeout
          // while a platform export is being accepted. Never cross that boundary.
          const queryTimeout=preview&&lastPhase==='QUERYING'&&!n?.nativeTaskRef&&
            (error?.code==='QUERY_TIMEOUT'||error?.name==='TimeoutError');
          const fault=(queryTimeout&&!error.pageLocation?'query':browserFault(error,page));
          if(!fault||fault==='query'&&reentered)throw error;
          if(preview){
            active.recoveryUntil??=Date.now()+120000;
            if(remaining--<=0||Date.now()>=active.recoveryUntil)throw error;
          }
          const reconnect=fault==='connection'||reentered;
          if(reconnect&&!this.driver.disconnect)throw error;
          const event={at:now(),step:lastPhase,action:reconnect?'reconnect':'reenter',reason:fault,
            code:fault==='query'?'QUERY_TIMEOUT':safeError(error).code,warehouse:a.warehouse,nativeTaskRef:n?.nativeTaskRef||null};
          await this.patch(batchId,id,{recovery:[...(item.recovery||[]),event].slice(-12)});
          await phase('RECOVERING_BROWSER',a.warehouse+(reconnect?'重新连接本仓专用浏览器':'重新进入原业务页面'));
          check(signal);
          if(reconnect){reconnected=true;await this.driver.disconnect(a);}
          else reentered=true;
        }
      }
    }catch(error){
      const item=this.current(batchId,id);
      const uncertain=item.native?.stage==='SUBMITTING';
      await this.patch(batchId,id,{stage:uncertain?'SUBMISSION_UNKNOWN':item.native?.stage||'QUEUED',
        ...(preview?{failurePhase:lastPhase}:{}),
        connection_state:error.code==='LOGIN_REQUIRED'?'LOGIN_REQUIRED':item.connection_state,
        error:safeError(error),stopped:signal.aborted});
    }
  }
  async collectItem(batchId,id,a,signal,phase,getPage,retrying){
    check(signal);
    let item=this.current(batchId,id);
    const archive=item.sourceFormat===ARCHIVE;
    const accounts=this.store.read().accounts||{};
    const latest=accounts[a.warehouse];
    if(!latest||canonical(businessAccount(latest))!==canonical(a))throw new CatalogError('CONFIG_CHANGED','原任务账号配置已变化，未使用新账号执行');
    if(!latest.enabled)throw new CatalogError('ACCOUNT_DISABLED','本仓自动同步已停用；请先启用本仓再继续原任务，原任务和文件已保留');
    if(archive&&(!item.native?.nativeTaskRef||item.native.scope?.reportScope==='account_default')
      &&Object.values(accounts).some(other=>other.warehouse!==a.warehouse&&other.expectedCoid===a.expectedCoid))
      throw new CatalogError('REPORT_SCOPE','两仓绑定同一聚水潭企业，无法区分默认库存归属，请核验分仓账号');
    if(['SUBMITTING','SUBMISSION_UNKNOWN'].includes(item.native?.stage))throw new CatalogError('SUBMISSION_UNKNOWN','原导出受理不明，请核对原任务，不自动重提');
    let validFile=false;
    if(item.native?.file)validFile=await fs.readFile(item.native.file).then(b=>sha(b)===item.native.sha256,()=>false);
    if(!validFile){
      await phase('CONNECTING','连接'+a.warehouse+'专用浏览器');const page=await getPage();check(signal);
      await this.patch(batchId,id,{connection_state:'READY',error:null});
      if(item.native?.nativeTaskRef){
        if(archive||retrying){
          const identity=await this.driver.query(page,a);check(signal);
          native.requireWarehouseAccount(identity.scope,a);
        }
        await phase('RECOVERING','恢复原任务 '+item.native.nativeTaskRef);
        const receive=archive?this.driver.recoverArchive:this.driver.recover;
        const received=await receive.call(this.driver,page,{recordId:item.native.nativeTaskRef,scope:item.native.scope,
          expectedRows:item.native.scope.expectedRows,output:path.join(this.stateRoot,'downloads',batchId,id),
          expectedPath:item.native.nativeFilePath?new URL(item.native.nativeFilePath).pathname:undefined,signal,onProgress:phase});
        if(item.native.sha256&&item.native.sha256!==received.sha256)
          throw new CatalogError('FILE_IDENTITY','原库存文件摘要不一致，未采用，请核对原文件');
        await this.patch(batchId,id,{native:{...item.native,...received,stage:'DOWNLOADED',nativeFilePath:received.nativePath},stage:'DOWNLOADED'});
      }else{
        if(item.native?.submissions>0)throw new CatalogError('SUBMISSION_UNKNOWN','缺少原任务号，禁止再次提交');
        if(!retrying||!item.observation)await this.observation(batchId,id,signal);
        check(signal);
        await phase('QUERYING','查询'+a.warehouse+'全部商品');const queried=await this.driver.query(page,a);check(signal);
        native.requireWarehouseAccount(queried.scope,a);
        const exportFile=archive?this.driver.exportArchive:this.driver.export;
        await exportFile.call(this.driver,page,{...a,queried,output:path.join(this.stateRoot,'downloads',batchId,id),signal,onProgress:phase,
          onManifest:async native=>{await this.patch(batchId,id,{native,stage:native.stage});}});
      }
    }
    item=this.current(batchId,id);check(signal);
    if(!item.native?.file||!item.native.scope?.expectedRows)throw Error('缺少原文件或平台计数证据');
    let receipt=item.receipt;
    if(!receipt||await fs.readFile(receipt.candidate).then(b=>sha(b)!==receipt.candidate_sha256,()=>true)){
      await phase('VALIDATING','校验'+a.warehouse+'文件与商品字段');
      receipt=await this.driver.validate(item.native.file,{expectedRows:item.native.scope.expectedRows,warehouse:a.warehouse,output:path.dirname(item.native.file),signal,
        evidence:archive?item.native.scope:undefined});
    }
    if(receipt.source_sha256!==item.native.sha256||receipt.warehouse!==a.warehouse)throw Error('校验回执与原任务不一致');
    if(archive&&(receipt.source_format!==ARCHIVE||receipt.raw_rows!==item.native.scope.expectedRows))
      throw Error('全商品档案可用及待核条数与平台回执不一致');
    await this.patch(batchId,id,{receipt,stage:'READY_TO_ADOPT',error:null});
  }
  close({disconnectTimeout=3000}={}){
    if(this.closePromise)return this.closePromise;
    this.shuttingDown=true;for(const item of this.allActive())item.controller.abort();
    this.closePromise=Promise.resolve().then(async()=>{
      // A pending Promise alone does not keep Node alive after stdin is gone.
      // Keep the transport alive until its safe drain has actually completed.
      const keepAlive=setInterval(()=>{},1000);
      try{
        await this.controlTail.catch(()=>{});
        const active=this.allActive();for(const item of active)item.controller.abort();
        try{await Promise.allSettled(active.map(item=>item.promise));}
        finally{
          // No timeout applies to a running task or state commit. Only idle
          // disconnect cleanup is bounded; failures cannot skip store release.
          try{await disconnectBounded(()=>this.driver.close(),disconnectTimeout);}
          finally{await this.store.close();}
        }
      }finally{clearInterval(keepAlive);}
    });return this.closePromise;
  }
}
