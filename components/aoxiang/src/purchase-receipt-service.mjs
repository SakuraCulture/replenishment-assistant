import fs from 'node:fs/promises';
import path from 'node:path';
import {fail,sameIdentity,canonical,sha256} from './common.mjs';
import {ownsRun,verifyReceiptLink,verifyHistoryQuery} from './purchase-history.mjs';
import {PurchaseCoordinator} from './purchase-coordinator.mjs';
import {readReceiptSource,receiptObservation} from './purchase-receipts.mjs';
import {runKnownPurchase} from './purchase-known-scope.mjs';
import {dateBounds} from './purchase-contract.mjs';
import {checkCreatedPurchase,PURCHASE_DETAIL_SOURCE,PURCHASE_LIST_SOURCE} from './purchase-create-contract.mjs';

export class PurchaseReceiptService{
  constructor({state,creates,ledger,creationService,progress=()=>{}}){Object.assign(this,{state,creates,ledger,creationService,progress});}
  register(id){
    const c=this.creates.get(id);
    if(c.state!=='BOUND')fail('RECEIPT_NOT_BOUND','必须先核验唯一采购单，才能同步收货');
    this.creates.requireOriginalOwner?.(c,c.binding.orderId);
    const source=c.binding.proofSource;
    if(source===PURCHASE_DETAIL_SOURCE||source===PURCHASE_LIST_SOURCE){
      const {createdDay,orderId,files}=c.binding;
      if(c.evidence?.main?.orderId!==orderId||c.evidence.proofSource!==source||
        c.evidence.createdDay!==createdDay||files?.length!==1||files[0].source!==source)
        fail('RECEIPT_CREATION_PROOF','缺少已关联采购单的页面核验依据');
      if(source===PURCHASE_LIST_SOURCE){
        const proof=checkCreatedPurchase(c.intent,c.receipt,c.evidence);
        if(proof.taskId!==c.binding.taskId||canonical(proof.files)!==canonical(files))
          fail('RECEIPT_CREATION_PROOF','原导入任务或采购列表凭据与已关联采购单不同');
      }
      dateBounds(createdDay,createdDay);
      return this.ledger.register(c,createdDay);
    }
    const files=c.binding.files;
    if(files?.length!==2||!['D16','D17'].every(k=>files.some(f=>f.source===k&&f.sha256)))
      fail('RECEIPT_CREATION_PROOF','原采购单主子原件凭据不完整，需核对原单');
    const original=this.state.rows('purchase_runs').filter(r=>r.status==='SUCCEEDED'&&r.orderId===c.binding.orderId&&
      r.dateBasis==='created'&&files.every(f=>r.exports[f.source]?.asset?.sha256===f.sha256)&&
      (ownsRun(r,c.intent)||(!r.target&&!r.hostOrderId&&!r.hostPurchaseId&&!r.hostWarehouse&&
       sameIdentity(r.identity,c.intent.identity)&&r.query?.orderIds?.length===1&&r.query.orderIds[0]===c.binding.orderId)));
    if(!original.length||new Set(original.map(r=>r.from||r.pairValidation?.createdDay)).size!==1)fail('RECEIPT_CREATION_PROOF','缺少原采购单已验收的制单日与主子原件依据，不按本地日期猜测');
    const registered=this.ledger.register(c,original[0].from||original[0].pairValidation?.createdDay||null);
    if(c.binding.status==='已完成'&&!registered.terminal){
      const main=c.binding.files.find(f=>f.source==='D16');
      return this.ledger.terminal(id,main);
    }
    return registered;
  }
  async checkReader(id){
    // A completed file may be waiting for the host when the operator changes.
    // Recheck visibility of that PO, without starting another export.
    const r=this.ledger.get(id),c=this.creates.get(id);
    verifyReceiptLink(r,c);
    if(r.state!=='READY'||!r.manifest?.sha256)fail('RECEIPT_BINDING_CHANGED','最终实收已变化，请刷新原单');
    this.creates.requireOriginalOwner?.(c,c.binding.orderId);
    const {adapter,access}=await this.creationService.context(c.intent,undefined,{historical:true});
    const h={...access,orderId:c.binding.orderId,platformKey:c.evidence?.platformKey||r.platformKey,createdDay:r.scope.createdDay};
    const input={identity:h.actor,buyerWarehouseCode:h.store,orderId:h.orderId,dateBasis:'created',name:h.name,reuseExistingPage:true};
    let q;
    try{q=await adapter.queryPurchase({...input,queryMode:'order_id',from:null,to:null});}
    catch(e){
      if(e.code!=='PURCHASE_EXACT_FILTERS_UNSUPPORTED'||!h.createdDay)throw e;
      q=await adapter.queryPurchase({...input,from:h.createdDay,to:h.createdDay});
    }
    if(!q.total)fail('PURCHASE_NOT_VISIBLE','当前账号看不到原采购单，请切换到有权限的账号');
    verifyHistoryQuery(q,h);
    if(q.orderSkuCounts?.[h.orderId]!==r.summary?.skuCount)
      fail('PURCHASE_HISTORY_SCOPE','原采购商品款数与待登记原件不一致');
    return {id,orderId:h.orderId,reader:h.actor,sha256:r.manifest.sha256};
  }
  async observe(id,{signal}){
    const record=this.ledger.get(id),c=this.creates.get(id);
    verifyReceiptLink(record,c);
    this.creates.requireOriginalOwner?.(c,c.binding.orderId);
    const context=await this.creationService.context(c.intent,signal,{historical:true});
    const history=context.access&&{...context.access,receipt:true,orderId:record.scope.orderId,
      platformKey:c.evidence?.platformKey||record.platformKey,createdDay:record.scope.createdDay};
    let runId=record.activeRunId;
    if(history&&!runId){
      // A process may have exited between saving the run and attaching it to the receipt.
      const found=this.state.rows('purchase_runs').filter(r=>r.receiptId===id&&r.orderId===history.orderId&&
        !['SUCCEEDED','EMPTY','SUPERSEDED'].includes(r.status));
      if(found.length>1)fail('RECEIPT_RUN_CONFLICT','同一采购有多个未决查询任务，保留原任务待核');
      runId=found[0]?.id;
    }
    if(runId){
      const saved=this.state.getPurchase(runId);
      if(saved?.status==='EMPTY'&&ownsRun(saved,c.intent)&&saved.orderId===record.scope.orderId&&
          ['D16','D17'].every(k=>saved.exports[k]?.stage==='PLANNED'&&!saved.exports[k].taskId&&!saved.exports[k].intentId)){
        this.ledger.change(id,r=>{if(r.activeRunId!==runId)fail('RECEIPT_RUN_CONFLICT','原任务已变化');return {...r,activeRunId:null};},'EMPTY_BEFORE_EXPORT');
        runId=null;
      }
    }
    const engine=new PurchaseCoordinator({state:this.state,...context,history,
      onProgress:e=>{if(e.stage==='PURCHASE_RUNNING')this.ledger.run(id,e.runId,history?.actor);this.progress(e.stage+(e.sourceId?' '+e.sourceId:''));},
      onSourceValidated:async({run,sourceId,file})=>{
        const source=await readReceiptSource(file,sourceId,record.scope,run.exports[sourceId].taskSummary.successCount,run.exports[sourceId].asset?.sha256||run.exports[sourceId].downloaded?.sha256);
        // The latch is written before any following export/download, including D17 failures.
        if(source.rows.some(r=>r.status==='已完成'))this.ledger.terminal(id,source);
      }});
    const run=await runKnownPurchase(engine,this.state,{target:c.intent.target,orderId:record.scope.orderId,rerun:true,...(runId?{runId}:{})},
      {createdDay:record.scope.createdDay,onFallback:async runId=>{this.ledger.change(id,r=>{if(r.activeRunId!==runId)fail('RECEIPT_RUN_CONFLICT','降级查询与原任务不符');return {...r,activeRunId:null};},'QUERY_MODE_FALLBACK_BEFORE_EXPORT');}});
    if(run.status!=='SUCCEEDED')fail('RECEIPT_ORDER_NOT_FOUND','指定采购单本次没有可见完整数据；不记作收货为0');
    const sources=[];
    for(const source of ['D16','D17'])sources.push(await readReceiptSource(await engine.sourceFile(run,source),source,record.scope,run.exports[source].asset.rows,run.exports[source].asset.sha256));
    const revision=c.binding.manualRevision;
    const observedKey=run.query?.orderFacts?.[record.scope.orderId]?.key;
    if(observedKey&&!record.platformKey)this.ledger.change(id,r=>({...r,platformKey:observedKey}),'PLATFORM_PO_IDENTIFIED');
    const purchase=revision?{...c.intent,rows:revision.rows,totalQuantity:revision.totalQuantity,totalAmount:revision.totalAmount}:c.intent;
    const observation=receiptObservation(purchase,c.binding,run.id,sources,revision?.rows||c.evidence?.rows);
    if((revision?.differences||revision?.unverifiedUnits)&&observation.disposition==='RECEIPT'){
      observation.eligible=false;
      observation.issues.push({code:'RECEIPT_MANUAL_PURCHASE_REVIEW',message:'人工关联的采购明细有调整或原基础单位未留存，收货待人工核对'});
    }
    const directory=path.join(this.state.root,'receipt-observations');await fs.mkdir(directory,{recursive:true});
    let file=path.join(directory,run.id+'.json');
    try{const old=JSON.parse(await fs.readFile(file,'utf8'));if(!Object.hasOwn(old,'terminalKind'))file=path.join(directory,run.id+'-status-v2.json');}catch(e){if(e.code!=='ENOENT')throw e;}
    const content=canonical(observation)+'\n';
    // A crash after saving the file but before the ledger update resumes this exact proof.
    let saved=observation;
    try{const h=await fs.open(file,'wx');try{await h.writeFile(content,'utf8');await h.sync();}finally{await h.close();}}
    catch(e){if(e.code!=='EEXIST')throw e;saved=JSON.parse(await fs.readFile(file,'utf8'));
      const stable=o=>{const {observedAt,...rest}=o;return rest;};
      if(canonical(stable(saved))!==canonical(stable(observation)))fail('RECEIPT_PROOF_CHANGED','相同下载任务的收货观察文件已存在但内容不同');}
    const bytes=await fs.readFile(file),manifest={file,sha256:sha256(bytes)};
    verifyReceiptLink(this.ledger.get(id),this.creates.get(id));
    return this.ledger.finish(id,saved,manifest);
  }
}
