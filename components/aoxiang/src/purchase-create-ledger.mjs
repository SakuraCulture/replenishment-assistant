import path from 'node:path';
import fs from 'node:fs/promises';
import {DatabaseSync,backup} from 'node:sqlite';
import {canonical,sha256,now,uid,fail} from './common.mjs';
import {orderKey,validatePurchaseIntent,checkImportReceipt,checkCreatedPurchase,canBind,bindingEligible,checkedBinding} from './purchase-create-contract.mjs';
import {requireUnretired,requireHostOrder,retiredRecord,lateRetiredReceipt} from './order-retirement.mjs';
import {requireAbortedDispatch} from './purchase-host-guard.mjs';
import {requireReplaceable} from './purchase-replacement.mjs';

const transitions={
  RESERVED:['PREPARING','PAUSED','CANCELLED_BEFORE_UPLOAD','MANUAL_HANDOFF'],PREPARING:['READY','PAUSED','FAILED_PRECHECK'],
  READY:['SUBMITTING','PAUSED','FAILED_PRECHECK'],PAUSED:['PREPARING','CANCELLED_BEFORE_UPLOAD','MANUAL_HANDOFF'],
  FAILED_PRECHECK:['PREPARING','CANCELLED_BEFORE_UPLOAD','MANUAL_HANDOFF'],SUBMITTING:['ACCEPTED','NEEDS_REVIEW'],
  ACCEPTED:['VERIFYING','NEEDS_REVIEW','MANUAL_HANDOFF'],VERIFYING:['VERIFYING','ACCEPTED','BOUND','NEEDS_REVIEW'],
  NEEDS_REVIEW:['ACCEPTED','VERIFYING','NEEDS_REVIEW','MANUAL_HANDOFF'],BOUND:['BOUND','NEEDS_REVIEW'],
  MANUAL_HANDOFF:['NEEDS_REVIEW'],CANCELLED_BEFORE_UPLOAD:[]
};
export class PurchaseCreates{
  static async open(state){
    const db=state.db,tables=['purchase_creates','purchase_create_events'],present=tables.filter(t=>db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name=?").get(t)),marker=db.prepare("SELECT value FROM metadata WHERE key='purchaseCreateProtocol'").get();
    if(!marker&&!present.length){
      const file=path.join(state.root,'recovery','before-purchase-create-'+uid()+'.sqlite');await fs.mkdir(path.dirname(file),{recursive:true});await backup(db,file);
      const saved=new DatabaseSync(file,{readOnly:true});try{if(saved.prepare('PRAGMA quick_check').get().quick_check!=='ok')fail('STATE_BACKUP_FAILED','采购任务升级前备份校验失败');}finally{saved.close();}
      state.write(()=>db.exec(`CREATE TABLE purchase_creates(id TEXT PRIMARY KEY,order_key TEXT NOT NULL,identity_key TEXT NOT NULL,request_hash TEXT NOT NULL,state TEXT NOT NULL,sequence INTEGER NOT NULL,platform_order TEXT,payload TEXT NOT NULL);
        CREATE UNIQUE INDEX purchase_create_order ON purchase_creates(order_key) WHERE state<>'CANCELLED_BEFORE_UPLOAD';
        CREATE UNIQUE INDEX purchase_create_platform ON purchase_creates(identity_key,platform_order) WHERE platform_order IS NOT NULL;
        CREATE TABLE purchase_create_events(id TEXT NOT NULL,sequence INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(id,sequence),FOREIGN KEY(id) REFERENCES purchase_creates(id));
        INSERT INTO metadata VALUES('purchaseCreateProtocol','1');`));
    }else if(marker?.value!=='1'||present.length!==tables.length)fail('PURCHASE_CREATE_STATE_CORRUPT','采购创建记录结构缺失或版本不符，不能重建后再次建单');
    for(const name of ['purchase_create_order','purchase_create_platform'])if(!db.prepare("SELECT name FROM sqlite_master WHERE type='index' AND name=?").get(name))fail('PURCHASE_CREATE_STATE_CORRUPT','采购重复建单保护索引缺失，停止新提交');
    return new PurchaseCreates(state);
  }
  constructor(state){this.state=state;this.db=state.db;}
  requireOriginalOwner(record,orderId){
    // The legacy unique index includes accountId. An operator change must not
    // let an already linked PO become a second local purchase in this merchant.
    const other=this.db.prepare(`SELECT id FROM purchase_creates WHERE platform_order=? AND id<>?
      AND json_extract(payload,'$.intent.identity.merchantCode')=?
      AND json_extract(payload,'$.intent.identity.accountId') IS NOT ? LIMIT 1`)
      .get(orderId,record.id,record.intent.identity.merchantCode,record.intent.identity.accountId);
    if(other)fail('PURCHASE_HISTORY_SCOPE','同一商家的该采购单已有其他关联，保留原记录待核');
  }
  get(id){const r=this.db.prepare('SELECT payload FROM purchase_creates WHERE id=?').get(id);if(!r){const gone=retiredRecord(this.db,id);if(gone)return gone;fail('PURCHASE_CREATE_NOT_FOUND','未找到采购创建记录');}return JSON.parse(r.payload);}
  list(){return this.db.prepare('SELECT payload FROM purchase_creates ORDER BY rowid').all().map(r=>JSON.parse(r.payload));}
  events(id){return this.db.prepare('SELECT payload FROM purchase_create_events WHERE id=? ORDER BY sequence').all(id).map(r=>JSON.parse(r.payload));}
  reserve(intent,requestHash){
    requireUnretired(this.db,intent.id,intent.basis?.oid,intent.basis?.warehouse);requireHostOrder(intent.basis?.oid,intent.basis?.warehouse);
    validatePurchaseIntent(intent);const key=orderKey(intent);
    return this.state.write(()=>this.reserveWithin(intent,requestHash,key));
  }
  reserveWithin(intent,requestHash,key=orderKey(intent),rebuild={}){
      const existing=this.db.prepare('SELECT request_hash FROM purchase_creates WHERE id=?').get(intent.id);
      if(existing){if(existing.request_hash!==requestHash)fail('PURCHASE_INTENT_CHANGED','同一采购命令不能替换付款依据或文件');return {created:false,record:this.get(intent.id)};}
      const prior=this.db.prepare("SELECT id FROM purchase_creates WHERE order_key=? AND state NOT IN ('CANCELLED_BEFORE_UPLOAD','SUPERSEDED')").get(key);
      if(prior)fail('PURCHASE_ALREADY_RESERVED','此订单已有采购任务；付款变化也不能自动重建，请先核对原任务',{id:prior.id});
      // Login observation may change the operator account. The same merchant's
      // original local order still owns its reservation, including unknown uploads.
      const otherAccount=this.db.prepare(`SELECT id FROM purchase_creates WHERE state NOT IN ('CANCELLED_BEFORE_UPLOAD','SUPERSEDED')
        AND json_extract(payload,'$.intent.identity.merchantCode')=?
        AND json_extract(payload,'$.intent.basis.number')=?
        AND json_extract(payload,'$.intent.basis.warehouse')=?
        AND json_extract(payload,'$.intent.basis.store')=? LIMIT 1`).get(intent.identity.merchantCode,intent.basis.number,intent.basis.warehouse,intent.basis.store);
      if(otherAccount)fail('PURCHASE_ALREADY_RESERVED','同一商家的这张订单已有原采购任务；换登录人不会解除防重，请核对原采购结果',{id:otherAccount.id});
      for(const previous of this.previousAttempts(intent))requireReplaceable(this.db,previous);
      const at=now(),r={id:intent.id,intent:structuredClone(intent),requestHash,state:'RESERVED',sequence:1,createdAt:at,updatedAt:at,uploadAttempted:false,receipt:null,binding:null,error:null,...rebuild};
      this.db.prepare('INSERT INTO purchase_creates VALUES(?,?,?,?,?,?,?,?)').run(r.id,key,sha256(canonical(intent.identity)),requestHash,r.state,r.sequence,null,JSON.stringify(r));this.event(r,'RESERVED');return {created:true,record:r};
  }
  previousAttempts(intent){
    const {basis,identity,id}=intent;
    return this.db.prepare(`SELECT payload FROM purchase_creates WHERE id<>?
      AND json_extract(payload,'$.intent.basis.warehouse')=?
      AND ((? IS NOT NULL AND json_extract(payload,'$.intent.basis.oid')=?)
           OR (json_extract(payload,'$.intent.basis.number')=? AND json_extract(payload,'$.intent.basis.store')=?
               AND json_extract(payload,'$.intent.identity.merchantCode')=?))`)
      .all(id,basis.warehouse,basis.oid??null,basis.oid??null,basis.number,basis.store,identity.merchantCode)
      .map(r=>JSON.parse(r.payload));
  }
  rebuild(id,sequence,intent,requestHash,operationId,reason,unsubmittedOnly=false){
    requireUnretired(this.db,id);requireUnretired(this.db,intent.id,intent.basis?.oid,intent.basis?.warehouse);requireHostOrder(intent.basis?.oid,intent.basis?.warehouse);validatePurchaseIntent(intent);
    if(id===intent.id)fail('PURCHASE_REBUILD_SCOPE','重建必须生成新的采购命令，不能覆盖原记录');
    return this.state.write(()=>{
      const row=this.db.prepare('SELECT payload FROM purchase_creates WHERE id=?').get(id);
      if(!row)fail('PURCHASE_ORIGINAL_UNRESOLVED','原任务记录缺失，无法证明未上传；请核对原采购',{id});
      const old=JSON.parse(row.payload);
      const successor=this.db.prepare('SELECT payload FROM purchase_creates WHERE id=?').get(intent.id);
      if(successor){
        const known=JSON.parse(successor.payload);
        if(known.rebuildOf!==id||known.rebuildOperationId!==operationId)fail('PURCHASE_REBUILD_STALE','已有新任务的重建关系不同，不能覆盖');
        requireReplaceable(this.db,old);
        return this.reserveWithin(intent,requestHash);
      }
      if(old.state==='SUPERSEDED'){
        if(old.successorId!==intent.id||old.rebuildOperationId!==operationId)fail('PURCHASE_REBUILD_STALE','原任务已重建，请打开已有后继任务');
        requireReplaceable(this.db,old);
        return this.reserveWithin(intent,requestHash);
      }
      if(old.sequence!==sequence)fail('PURCHASE_STATE_CONFLICT','原采购状态已更新，请刷新后再确认重建');
      if(!old.intent.basis.oid||old.intent.identity.merchantCode!==intent.identity.merchantCode||
        ['oid','number','store','warehouse'].some(k=>old.intent.basis[k]!==intent.basis[k]))fail('PURCHASE_REBUILD_SCOPE','只能为同一商家、同一本机原仓单重建，不能换绑其他订单');
      const also=[],candidates=this.db.prepare(`SELECT payload FROM purchase_creates WHERE state NOT IN ('CANCELLED_BEFORE_UPLOAD','SUPERSEDED')
        AND json_extract(payload,'$.intent.identity.merchantCode')=? AND json_extract(payload,'$.intent.basis.number')=?
        AND json_extract(payload,'$.intent.basis.store')=? AND json_extract(payload,'$.intent.basis.warehouse')=?`).all(intent.identity.merchantCode,intent.basis.number,intent.basis.store,intent.basis.warehouse).map(r=>JSON.parse(r.payload));
      if(!candidates.some(r=>r.id===old.id))candidates.push(old);
      for(const extra of candidates){
        if(extra.intent.basis.oid!==intent.basis.oid)continue;
        if(unsubmittedOnly&&(extra.id!==id||extra.state!=='RESERVED'||extra.uploadAttempted!==false||
          extra.receipt||extra.binding||extra.verification?.orderId||extra.additionalTaskIds?.length))
          fail('PURCHASE_ORIGINAL_UNRESOLVED','仅可自动更新该仓单未上传的预览，请核对原采购');
        if(['PREPARING','READY','SUBMITTING','VERIFYING'].includes(extra.state))fail('PURCHASE_CREATE_BUSY','同一原仓单还有动作未安全退出');
        requireReplaceable(this.db,extra);
        // Rotate only the retired reservation key; preserve frozen intent,
        // platform-order uniqueness and every historical event.
        const replaced={...extra,state:'SUPERSEDED',supersededFromState:extra.state,successorId:intent.id,rebuildOperationId:operationId,rebuildReason:reason,sequence:extra.sequence+1,updatedAt:now()};
        this.db.prepare('UPDATE purchase_creates SET order_key=?,state=?,sequence=?,payload=? WHERE id=?')
          .run(sha256(canonical({retiredOrderKey:orderKey(extra.intent),id:extra.id})),replaced.state,replaced.sequence,JSON.stringify(replaced),extra.id);
        this.event(replaced,extra.id===id?'OPERATOR_REBUILD':'OPERATOR_REBUILD_RELATED');if(extra.id!==id)also.push(extra.id);
      }
      return this.reserveWithin(intent,requestHash,orderKey(intent),{rebuildOf:id,rebuildAlso:also,rebuildOperationId:operationId,
        previousOrderId:old.binding?.orderId||null,previousTaskId:old.receipt?.taskId||null});
    });
  }
  event(r,kind){this.db.prepare('INSERT INTO purchase_create_events VALUES(?,?,?)').run(r.id,r.sequence,JSON.stringify({id:r.id,sequence:r.sequence,state:r.state,at:r.updatedAt,kind,error:r.error,taskId:r.receipt?.taskId||null,orderId:r.binding?.orderId||null,
    ...(kind==='ORIGINAL_IMPORT_OBSERVED'?{importResult:r.importResult}:{}),
    ...(kind==='OPERATOR_IMPORT_HANDOFF'?{manualHandoff:r.manualHandoff}:{}),
    ...(kind==='ORIGINAL_FILE_EXPORTED'?{export:r.originalExports.at(-1)}:{}),
    ...(r.rebuildOperationId?{rebuildOperationId:r.rebuildOperationId,rebuildOf:r.rebuildOf,successorId:r.successorId,reason:r.rebuildReason}:{}),
    ...(r.bindingProposal?{proposalId:r.bindingProposal.id,proposalState:r.bindingProposal.state,proofSha256:r.bindingProposal.manifest?.sha256||null,proposalError:r.bindingProposal.error}:{} )}));}
  update(id,sequence,next,changes={},kind=next){
    return this.state.write(()=>{
      const old=this.get(id);if(old.sequence!==sequence)fail('PURCHASE_STATE_CONFLICT','采购任务已更新，请读取原记录');
      requireUnretired(this.db,id,old.intent?.basis?.oid);
      if(!transitions[old.state]?.includes(next))fail('PURCHASE_STATE_TRANSITION','采购任务不允许从 '+old.state+' 进入 '+next);
      if(next==='SUBMITTING'){
        if(old.manualHandoff||old.bindingProposal?.request?.operator&&old.bindingProposal.state==='READY')
          fail('PURCHASE_MANUAL_HANDOFF','本单已转人工处理，自动采购未提交');
        // Also protect successors reserved by an older build and recheck
        // late receipts immediately before recording this request's dispatch.
        for(const previous of this.previousAttempts(old.intent))requireReplaceable(this.db,previous);
      }
      if(Object.keys(changes).some(k=>!['baseline','uploadAttempted','receipt','binding','error','evidence','additionalTaskIds','uploadWarning','verification','importResult','manualHandoff','requiresDetailedVerification'].includes(k)))fail('PURCHASE_STATE_IMMUTABLE','不能修改采购冻结依据');
      if(Object.hasOwn(changes,'requiresDetailedVerification')&&
        (typeof changes.requiresDetailedVerification!=='boolean'||old.requiresDetailedVerification&&!changes.requiresDetailedVerification))
        fail('PURCHASE_STATE_IMMUTABLE','原采购任务已要求明细核对');
      if(changes.importResult&&(!old.receipt||changes.importResult.taskId!==old.receipt.taskId||changes.importResult.code!==old.receipt.code))
        fail('IMPORT_TASK_SCOPE','导入结果与原受理回执不符');
      if(old.uploadAttempted&&changes.uploadAttempted===false)fail('PURCHASE_STATE_IMMUTABLE','已进入上传边界，不能清除提交事实');
      if(old.receipt&&changes.receipt?.taskId&&old.receipt.taskId!==changes.receipt.taskId)fail('PURCHASE_RECEIPT_CONFLICT','原导入任务号不能覆盖');
      const r={...old,...structuredClone(changes),state:next,sequence:sequence+1,updatedAt:now()};
      if(changes.binding)this.requireOriginalOwner(r,changes.binding.orderId);
      this.db.prepare('UPDATE purchase_creates SET state=?,sequence=?,platform_order=?,payload=? WHERE id=?').run(r.state,r.sequence,r.binding?.orderId||null,JSON.stringify(r),id);this.event(r,kind);return r;
    });
  }
  recordExport(id,sequence,receipt){
    return this.state.write(()=>{
      const r=this.get(id);
      requireUnretired(this.db,id,r.intent?.basis?.oid,r.intent?.basis?.warehouse);
      if(r.sequence!==sequence)fail('PURCHASE_STATE_CONFLICT','原件所属采购已变化，请按同一文件重试');
      const next={...r,sequence:sequence+1,updatedAt:now(),originalExports:[...(r.originalExports||[]),receipt]};
      this.db.prepare('UPDATE purchase_creates SET sequence=?,payload=? WHERE id=?').run(next.sequence,JSON.stringify(next),id);
      this.event(next,'ORIGINAL_FILE_EXPORTED');return next;
    });
  }
  accepted(receipt){
    if(lateRetiredReceipt(this.db,receipt))return this.get(receipt.intentId);
    const r=this.get(receipt.intentId);checkImportReceipt(r.intent,receipt);
    if(r.state==='SUPERSEDED'){
      if(!r.uploadAttempted)fail('UNEXPECTED_IMPORT_RECEIPT','原任务未进入上传边界，不能接受意外受理记录');
      if(r.receipt?.taskId===receipt.taskId||(r.additionalTaskIds||[]).includes(receipt.taskId))return r;
      return this.state.write(()=>{
        const current=this.get(r.id),next={...current,sequence:current.sequence+1,updatedAt:now(),
          ...(current.receipt?{additionalTaskIds:[...(current.additionalTaskIds||[]),receipt.taskId]}:{receipt})};
        this.db.prepare('UPDATE purchase_creates SET sequence=?,payload=? WHERE id=?').run(next.sequence,JSON.stringify(next),r.id);
        this.event(next,'LATE_RECEIPT_AFTER_REBUILD');return next;
      });
    }
    if(r.receipt?.taskId===receipt.taskId)return r;
    if(r.receipt){return this.update(r.id,r.sequence,'NEEDS_REVIEW',{additionalTaskIds:[...new Set([...(r.additionalTaskIds||[]),receipt.taskId])],error:{code:'MULTIPLE_IMPORT_TASKS',message:'发现不同导入任务号，禁止自动关联或重传'}},'CONFLICTING_RECEIPT');}
    if(!r.uploadAttempted)fail('UNEXPECTED_IMPORT_RECEIPT','未进入上传边界却收到受理记录');
    if(r.state==='BOUND'&&r.binding.method==='operator_confirmed_exact_native_rows'){
      return this.state.write(()=>{
        const current=this.get(r.id);if(current.sequence!==r.sequence)fail('PURCHASE_STATE_CONFLICT','原采购记录已变化');
        const next={...current,receipt:structuredClone(receipt),sequence:current.sequence+1,updatedAt:now()};
        this.db.prepare('UPDATE purchase_creates SET sequence=?,payload=? WHERE id=?').run(next.sequence,JSON.stringify(next),r.id);
        this.event(next,'LATE_RECEIPT_AFTER_MANUAL_BIND');return next;
      });
    }
    return this.update(r.id,r.sequence,'ACCEPTED',{receipt,error:null},'ACCEPTED');
  }
  refusedBeforeRelease(id,requestHash,error){
    const original=this.get(id);requireAbortedDispatch(original.intent,requestHash);
    return this.state.write(()=>{
      const old=this.get(id);requireUnretired(this.db,id,old.intent?.basis?.oid,old.intent?.basis?.warehouse);
      if(old.receipt||old.state!=='SUBMITTING')fail('HOST_SUBMISSION_REVIEW','已有受理记录或状态变化，不能清除提交事实');
      const r={...old,state:error.code==='PAUSED'?'PAUSED':'FAILED_PRECHECK',uploadAttempted:false,error,sequence:old.sequence+1,updatedAt:now()};
      this.db.prepare('UPDATE purchase_creates SET state=?,sequence=?,payload=? WHERE id=?').run(r.state,r.sequence,JSON.stringify(r),id);
      this.event(r,'PROVEN_BLOCKED_BEFORE_RELEASE');return r;
    });
  }
  putBindingProposal(id,sequence,proposal,kind){
    requireUnretired(this.db,id);
    return this.state.write(()=>{
      const r=this.get(id);
      if(r.sequence!==sequence)fail('PURCHASE_STATE_CONFLICT','采购记录已变化，请重新核对');
      // A late original receipt may supersede a running read-only proof. Retire
      // only that exact proposal; this exception cannot create or alter evidence.
      const retiring=!bindingEligible(r)&&r.bindingProposal?.state==='RUNNING'&&proposal.state==='SUPERSEDED'&&
        canonical({...proposal,state:null,error:null})===canonical({...r.bindingProposal,state:null,error:null});
      if(!retiring)canBind(r);
      const phase=proposal.state==='READY'&&proposal.request.operator?'MANUAL_HANDOFF':r.state;
      const next={...r,state:phase,bindingProposal:structuredClone(proposal),sequence:r.sequence+1,updatedAt:now()};
      this.db.prepare('UPDATE purchase_creates SET state=?,sequence=?,payload=? WHERE id=?').run(next.state,next.sequence,JSON.stringify(next),id);
      this.event(next,kind);return next;
    });
  }
  confirmBinding(id,sequence,proof,proposalId,proofHash){
    requireUnretired(this.db,id);
    return this.state.write(()=>{
      const r=this.get(id);
      if(r.sequence!==sequence||r.bindingProposal?.id!==proposalId||r.bindingProposal.state!=='READY'||r.bindingProposal.manifest.sha256!==proofHash)fail('BINDING_PREVIEW_STALE','关联核对期间记录已更新，请重新预览');
      const binding={...checkedBinding(r,proof),proposalId,proofSha256:proofHash};
      this.requireOriginalOwner(r,binding.orderId);
      const next={...r,state:'BOUND',binding,evidence:{manual:true,manifest:r.bindingProposal.manifest},error:null,sequence:r.sequence+1,updatedAt:now(),bindingProposal:{...r.bindingProposal,state:'CONFIRMED'}};
      this.db.prepare('UPDATE purchase_creates SET state=?,sequence=?,platform_order=?,payload=? WHERE id=?').run(next.state,next.sequence,binding.orderId,JSON.stringify(next),id);
      this.event(next,'OPERATOR_CONFIRMED_NATIVE_BINDING');return next;
    });
  }
  bind(id,evidence,{originalUnits}={}){
    requireUnretired(this.db,id);
    const r=this.get(id);if(r.additionalTaskIds?.length)fail('MULTIPLE_IMPORT_TASKS','导入任务不唯一，需人工核对');
    const binding=checkCreatedPurchase(r.intent,r.receipt,evidence,{originalUnits});
    if(r.binding&&(r.binding.orderId!==binding.orderId||r.binding.status==='已作废'&&binding.status!=='已作废'))
      fail('PURCHASE_SOURCE_CONFLICT','原采购单号或已作废状态与本次回查冲突；保留原关联');
    if(originalUnits===undefined&&r.binding?.unitDifferences)binding.unitDifferences=r.binding.unitDifferences;
    return this.update(id,r.sequence,'BOUND',{binding,evidence,error:null},'EXACT_ORDER_BOUND');
  }
  recover(){
    for(const r of this.list()){
      if(['PREPARING','READY'].includes(r.state))this.update(r.id,r.sequence,'PAUSED',{error:{code:'PROCESS_INTERRUPTED',message:'准备阶段中断，尚未进入上传'}});
      if(r.state==='SUBMITTING')this.update(r.id,r.sequence,'NEEDS_REVIEW',{error:{code:'SUBMISSION_UNKNOWN',message:'上传期间中断，只核对原任务，禁止重传'}});
      if(r.state==='VERIFYING')this.update(r.id,r.sequence,'ACCEPTED',{error:{code:'VERIFY_INTERRUPTED',message:'结果核对中断，可继续查询原任务'}});
      const latest=this.get(r.id);
      if(latest.bindingProposal?.state==='RUNNING')this.putBindingProposal(r.id,latest.sequence,{...latest.bindingProposal,state:bindingEligible(latest)?'PAUSED':'SUPERSEDED',error:{code:'BINDING_INTERRUPTED',message:'关联核对中断；保留原采购与下载任务，请刷新本单记录继续原任务'}},'BINDING_RECOVERED');
    }
  }
}
export function bindingView(proposal){
  if(!proposal?.request?.operator)return proposal||null;
  const {original_units,host_facts,...request}=proposal.request;
  return {...proposal,request};
}

export function purchasePublic(r){
  if(r.state==='RETIRED')return {id:r.id,state:'RETIRED',sourceDeleted:true,uploadAttempted:r.uploadAttempted,taskIds:r.taskIds};
  let binding=r.binding;
  if(binding?.manualRevision){
    const {rows,...summary}=binding.manualRevision;
    binding={...binding,manualRevision:{...summary,rowCount:rows.length}};
  }
  if(binding?.unitDifferences){
    const {unitDifferences,...summary}=binding;
    binding={...summary,unitDifferenceCount:unitDifferences.length};
  }
  return {id:r.id,state:r.state,sequence:r.sequence,createdAt:r.createdAt,updatedAt:r.updatedAt,
    basis:r.intent.basis,target:r.intent.target,supplierCode:r.intent.supplierCode,rows:r.intent.rows.length,totalQuantity:r.intent.totalQuantity,totalAmount:r.intent.totalAmount,
    uploadAttempted:r.uploadAttempted,taskId:r.receipt?.taskId||null,binding,candidateOrderId:r.verification?.orderId||null,error:r.error,uploadWarning:r.uploadWarning||null,additionalTaskIds:r.additionalTaskIds||[],
    confirmedImportRequests:r.receipt?.importRequests??(r.uploadAttempted?null:0),
    originalFile:{file:r.intent.file.path,sha256:r.intent.file.sha256},
    ...(r.manualHandoff?{manualHandoff:r.manualHandoff}:{}),
    ...(r.importResult?{importResult:r.importResult}:{}),
    ...(r.rebuildOperationId?{rebuildOperationId:r.rebuildOperationId,rebuildOf:r.rebuildOf,rebuildAlso:r.rebuildAlso,successorId:r.successorId,previousOrderId:r.previousOrderId,previousTaskId:r.previousTaskId}:{}),
    ...(r.bindingProposal?{bindingProposal:bindingView(r.bindingProposal)}:{})};
}
