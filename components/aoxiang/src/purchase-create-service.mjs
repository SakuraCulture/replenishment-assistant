import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {readJson,writeJson,fail,now,businessDate,sameIdentity,sha256} from './common.mjs';
import {loadConfig,validateConfig} from './config.mjs';
import {assertHandoff} from './preflight.mjs';
import {checkPurchaseConfiguration,checkPurchaseInput} from './purchase-create-artifacts.mjs';
import {historyAccess,ownsRun} from './purchase-history.mjs';
import {PurchaseCoordinator} from './purchase-coordinator.mjs';
import {requireHostOrder,requireUnretired,captureOwnedFiles} from './order-retirement.mjs';
import {purchaseContract,purchaseScopeHash} from './purchase-contract.mjs';
import {validateWorkbook} from './workbook-validator.mjs';
import {importResult,importSettled,sameImportResult,requireCompletedImport} from './purchase-import-result.mjs';
import {checkHostDispatch,abortHostDispatch} from './purchase-host-guard.mjs';
import {errorInfo} from './machine-runtime.mjs';
import {checkCreatedPurchase,PURCHASE_LIST_SOURCE} from './purchase-create-contract.mjs';
import {evidenceFromPurchaseDetail,evidenceFromPurchaseList} from './purchase-detail-proof.mjs';

const TRANSIENT_READS=new Set(['IDENTITY_RESPONSE_TIMEOUT','PURCHASE_QUERY_TIMEOUT','TASK_LIST_TIMEOUT','TASK_NOT_FOUND','DOWNLOAD_TIMEOUT']);
const USE_NATIVE_FILES=new Set(['PURCHASE_DETAIL_PAGE_UNAVAILABLE','PURCHASE_VERIFY_TIMEOUT','PURCHASE_RESPONSE_LOST','PURCHASE_CREATED_MISMATCH',
  'PURCHASE_DETAIL_MISMATCH','PURCHASE_DECIMAL','INVALID_COUNT','PURCHASE_SKU_COUNT']);
const LIST_INCOMPLETE=new Set([...USE_NATIVE_FILES,'PURCHASE_LIST_PROOF_INCOMPLETE']);

export async function retryPurchaseRead(stage,action,{signal,progress=()=>{},backoff=[400,1200]}={}){
  for(let attempt=0;;attempt++){
    if(signal?.aborted)fail('PAUSED','采购核对已暂停，原任务保留');
    try{return await action();}
    catch(error){
      const temporary=TRANSIENT_READS.has(error.code)||error.name==='TimeoutError'||
        (error.code==='BROWSER_OPERATION_FAILED'&&/超时|timeout|timed out/i.test(error.message));
      if(!temporary||signal?.aborted)throw error;
      if(attempt===backoff.length)fail(error.code==='TASK_NOT_FOUND'?'TASK_NOT_FOUND':'PURCHASE_VERIFY_TIMEOUT',
        stage+'未完成，已重查 '+attempt+' 次；原采购任务保留',
        {...error.details,stage,attempts:attempt+1,lastError:error.code||error.name});
      progress(stage+'暂未完成，正在重查原任务 '+(attempt+1)+'/'+backoff.length);
      await delay(backoff[attempt],undefined,{signal});
    }
  }
}

export async function nativeCreationEvidence(p,task,candidate,coordinator,run){
  if(run.status!=='SUCCEEDED'||run.orderId!==candidate.supplyOrderId||run.query.orderIds.join(',')!==candidate.supplyOrderId)fail('PURCHASE_PROOF_SCOPE','采购核验文件不属于唯一候选采购单');
  const values={},files=[];
  for(const source of ['D16','D17']){
    const file=await coordinator.sourceFile(run,source),contract=purchaseContract(source);
    contract.captureColumns1Based=source==='D16'?{orderId:1,status:2,store:4,supplier:6,skuCount:7,quantity:8,amount:9,externalOrderId:10}:
      {orderId:1,status:2,store:8,supplier:10,sku:13,unit:16,quantity:19,price:23,amount:27,note:37};
    contract.captureSourceRow=true;
    values[source]=await validateWorkbook(file,{contract,warehouseCode:p.basis.store,expectedRows:run.exports[source].asset.rows,maxCompressedBytes:67108864});
    if(values[source].sha256!==run.exports[source].asset.sha256)fail('PURCHASE_PROOF_CHANGED','采购核验文件发生变化');
    files.push({source,file,sha256:values[source].sha256});
  }
  if(values.D16.capturedRows.length!==1)fail('PURCHASE_PROOF_SCOPE','采购主单不是恰好一张');
  return {identity:p.identity,task,candidates:[candidate.supplyOrderId],main:{...values.D16.capturedRows[0],marker:candidate.buyerMessage},rows:values.D17.capturedRows,files,observedAt:now()};
}

export class PurchaseCreateService{
  constructor({root,state,ledger,browsers,verifiedReader=()=>false,progress=()=>{},coordinatorFactory=options=>new PurchaseCoordinator(options)}){Object.assign(this,{root,state,ledger,browsers,verifiedReader,progress,coordinatorFactory});this.managesSubmissionBoundary=true;}
  async context(p,signal,{historical=false}={}){
    requireUnretired(this.state.db,p.id,p.basis.oid,p.basis.warehouse);requireHostOrder(p.basis.oid,p.basis.warehouse);
    const config=await loadConfig(this.root);
    const access=historical?historyAccess(p,config,this.verifiedReader(config)):null;
    if(!historical)checkPurchaseConfiguration(p,config);
    await assertHandoff(this.root,config.tenantBinding);
    const binding=await validateConfig('machine.binding',await readJson(path.join(this.root,'config/machine.binding.json')));
    const browser=await this.browsers.acquire({state:this.state,config,binding,signal,onProgress:e=>this.progress(e.stage)});
    browser.adapter.onImportReceipt=r=>this.ledger.accepted(r);
    const download=browser.adapter.retirementDownloadBase||browser.adapter.downloadPurchase;
    browser.adapter.retirementDownloadBase=download;
    browser.adapter.downloadPurchase=async(...args)=>{const result=await download(...args);captureOwnedFiles(this.state,p.basis.oid,result,p.basis.warehouse);return result;};
    return {config,binding,adapter:browser.adapter,signal,hostOrderId:p.basis.oid,hostPurchaseId:p.id,hostWarehouse:p.basis.warehouse,access};
  }
  async preflight(p,{forBinding=false,manual=false}={}){
    requireUnretired(this.state.db,p.id,p.basis.oid,p.basis.warehouse);requireHostOrder(p.basis.oid,p.basis.warehouse);
    const config=await loadConfig(this.root);
    if(forBinding)historyAccess(p,config,this.verifiedReader(config));
    else{checkPurchaseConfiguration(p,config);checkHostDispatch(p);}
    return checkPurchaseInput(p,{requireRounded:!forBinding,latest:!manual&&!forBinding});
  }
  async prepare(p,{signal}){const {adapter}=await this.context(p,signal);return adapter.preparePurchaseCreate(p);}
  async upload(p,baseline,{signal,beforeRelease}){
    const {adapter}=await this.context(p,signal);checkHostDispatch(p);
    const guard=async({requestSha256,isActive=()=>true})=>{
      if(signal?.aborted||!isActive())fail('PAUSED','已停止；原生采购请求尚未放行');
      const config=await loadConfig(this.root);checkPurchaseConfiguration(p,config);await assertHandoff(this.root,config.tenantBinding);
      if(signal?.aborted||!isActive())fail('PAUSED','已停止；原生采购请求尚未放行');
      requireUnretired(this.state.db,p.id,p.basis.oid,p.basis.warehouse);
      checkHostDispatch(p,{consume:true,requestHash:requestSha256});
      // Both durable stores precede route.continue. A crash between them is
      // conservatively reconciled; it never grants permission for an automatic resend.
      try{beforeRelease();}
      catch(error){
        abortHostDispatch(p,requestSha256);
        if(this.ledger.get(p.id).uploadAttempted)this.ledger.refusedBeforeRelease(p.id,requestSha256,errorInfo(error));
        throw error;
      }
      return ()=>{
        abortHostDispatch(p,requestSha256);
        this.ledger.refusedBeforeRelease(p.id,requestSha256,{code:'PAUSED',message:'原生请求放行前已停止，未上传'});
      };
    };
    adapter.beforePurchaseImport=guard;
    try{return await adapter.uploadPurchaseOnce({intent:p,baseline});}
    finally{if(adapter.beforePurchaseImport===guard)adapter.beforePurchaseImport=null;}
  }
  browserProof(p,receipt,observation){
    const source=observation.proofSource;
    const directory=source===PURCHASE_LIST_SOURCE?'purchase-list-proofs':'purchase-detail-proofs';
    const sha=sha256(JSON.stringify(observation,null,2)+'\n');
    const file=path.join(this.state.root,directory,sha256(p.id),sha+'.json');
    const proof={...observation,files:[{source,file,sha256:sha}]};
    checkCreatedPurchase(p,receipt,proof);
    return proof;
  }
  async saveBrowserProof(p,proof,signal){
    if(signal?.aborted)fail('PAUSED','采购核对已暂停，原任务保留');
    const {files,...observation}=proof;
    const [manifest]=files;
    await writeJson(manifest.file,observation);
    captureOwnedFiles(this.state,p.basis.oid,manifest,p.basis.warehouse);
    return proof;
  }
  async observe(p,receipt,{signal,retryMainRunId=null,verifyOnly=false,originalUnits}){
    const context=await this.context(p,signal,{historical:true}),{adapter,access}=context;
    const identity=access?.actor||p.identity;
    let r=this.ledger.get(p.id);
    // Python owns the durable retry queue. One attempt per read, release
    // this browser to the next order rather than sleeping inside the worker.
    const read=async(stage,action)=>{
      const start=Date.now();
      try{return await retryPurchaseRead(stage,action,{signal,progress:this.progress,backoff:[]});}
      finally{this.progress(stage+' · 用时 '+(Date.now()-start)+' 毫秒');}
    };
    this.progress('查询原导入任务 '+receipt.taskId);
    const task=await read('查询原导入任务',()=>adapter.purchaseImportTask({taskId:receipt.taskId,identity,reuseExistingPage:true}));
    let summary=importResult(task,receipt.taskId,p.rows.length);
    const saved=r.importResult;
    if(importSettled(saved)){
      if(!sameImportResult(saved,summary))
        fail('IMPORT_TASK_RESULT_CHANGED','本次回查与已留存的原导入终态不同，原结果保留',{latestImportResult:summary});
      summary={...saved,successCount:saved.successCount??summary.successCount,failCount:saved.failCount??summary.failCount,
        completedAt:saved.completedAt??summary.completedAt};
    }
    const recordSummary=()=>{
      if(['VERIFYING','BOUND'].includes(r.state))
        r=this.ledger.update(p.id,r.sequence,r.state,{importResult:summary},'ORIGINAL_IMPORT_OBSERVED');
    };
    if(JSON.stringify(summary)!==JSON.stringify(saved))recordSummary();
    if(['failed','partial'].includes(summary.kind)&&!summary.failureFile&&task.failureFileAvailable&&adapter.purchaseImportFailureFile){
      let failureFile,failureFileError;
      try{
        failureFile=await adapter.purchaseImportFailureFile({taskId:receipt.taskId,identity,expectedCount:p.rows.length,
          directory:path.join(this.state.root,'purchase-import-failures',sha256(p.id))});
        captureOwnedFiles(this.state,p.basis.oid,failureFile,p.basis.warehouse);
      }catch(error){failureFileError=errorInfo(error);}
      summary={...summary,failureFile:failureFile??null,failureFileError:failureFileError??null};
      recordSummary();
    }
    requireCompletedImport(summary);
    this.progress('查找原采购单号');
    const savedOrderId=r.binding?.orderId||r.verification?.orderId;
    if(r.verification?.taskId&&r.verification.taskId!==receipt.taskId)
      fail('PURCHASE_SOURCE_CONFLICT','留存采购单号与本次原导入任务不一致，停止关联');
    const lookup={identity,buyerWarehouseCode:p.basis.store,name:access?.name||p.target.displayName,dateBasis:'created',reuseExistingPage:true};
    const find=extra=>read('查询原采购单号',()=>adapter.queryCreateOrders({...lookup,...extra}));
    let current;
    if(savedOrderId){
      try{current=await find({queryMode:'order_id',orderId:savedOrderId});}
      catch(error){
        const createdDay=r.binding?.createdDay||r.verification?.day;
        if(!['PURCHASE_EXACT_FILTERS_UNSUPPORTED','PURCHASE_SCOPE_MISMATCH'].includes(error.code)||!createdDay)throw error;
        current=await find({from:createdDay,to:createdDay,orderId:savedOrderId});
      }
    }else{
      current=await find({from:r.baseline.from,to:businessDate()});
    }
    if(access&&(!sameIdentity(current.query?.identity,identity)||current.query?.warehouseCode!==p.basis.store))
      fail('PURCHASE_HISTORY_SCOPE','采购列表商家或门店与原单不符');
    const candidates=current.rows.filter(v=>v.buyerMessage===p.note&&!r.baseline.orderIds.includes(v.supplyOrderId));
    if(candidates.length!==1)fail('PURCHASE_NOT_UNIQUE','尚未唯一找到本次新采购单，缺单或意外多单只待核，不重传',{orderIds:candidates.map(v=>v.supplyOrderId)});
    const c=candidates[0];
    if(c.buyerMerchantCode&&c.buyerMerchantCode!==p.identity.merchantCode)
      fail('PURCHASE_MERCHANT_CHANGED','原采购单业务主体不符，请核对原单');
    const platformKey=c.supplyOrderKey||c.supplyOrderUniqueId||r.evidence?.platformKey;
    if(r.evidence?.platformKey&&platformKey&&platformKey!==r.evidence.platformKey)
      fail('PURCHASE_HISTORY_SCOPE','原采购单在平台中的标识已变化，停止关联');
    const audit={...(access?{readBy:identity}:{}),...(platformKey?{platformKey}:{})};
    if(typeof c.supplyOrderId!=='string'||!c.supplyOrderId.trim())fail('PURCHASE_ORDER_ID_MISSING','已找到原来源标记，但平台采购单号为空；停止关联，原任务保留');
    if(savedOrderId&&c.supplyOrderId!==savedOrderId)
      fail('PURCHASE_SOURCE_CONFLICT','查回的采购单号与原核对记录不同，保留两次证据',{saved:savedOrderId,observed:c.supplyOrderId});
    if(c.buyerWarehouseCode!==p.basis.store||c.sellerMerchantCode!==p.supplierCode||c.outOrderId||c.executionMainOrderId)fail('PURCHASE_CREATED_MISMATCH','找到的原采购单店仓、供应商或外部订单与本次任务不一致，请核对原单');
    if(typeof c.status!=='string'||!c.status)fail('PURCHASE_STATUS_UNSUPPORTED','原采购单查询状态缺失，暂不能核实是否已作废',{status:c.status});
    if(typeof c.gmtCreate!=='string'||!/^\d{13}$/.test(c.gmtCreate))fail('PURCHASE_CREATED_DATE','采购制单时间口径未支持，不按本地时间猜测');
    const day=businessDate(new Date(Number(c.gmtCreate)));
    if((r.binding?.createdDay||r.verification?.day)&&(r.binding?.createdDay||r.verification.day)!==day)
      fail('PURCHASE_HISTORY_SCOPE','原采购制单日发生变化，保留原关系待核');
    if(r.state==='VERIFYING'&&r.verification?.orderId!==c.supplyOrderId){
      r=this.ledger.update(p.id,r.sequence,'VERIFYING',{verification:{orderId:c.supplyOrderId,taskId:receipt.taskId,day}},'ORIGINAL_PO_LOCATED');
    }
    const scope={buyerWarehouseCode:p.basis.store,from:day,to:day,dateBasis:'created',orderId:c.supplyOrderId};
    const prior=this.state.rows('purchase_runs').filter(v=>v.scopeHash===purchaseScopeHash(scope)&&
      (access?ownsRun(v,p):sameIdentity(v.identity,p.identity))).at(-1);
    const pendingDraft=!retryMainRunId&&c.status==='0'&&c.orderType==='3';
    // An old detail check may have stopped after locating the PO. Never
    // downgrade that check to list totals when resuming the same receipt.
    const manual=verifyOnly||originalUnits!==undefined||savedOrderId||r.bindingProposal||r.manualHandoff;
    // Recover existing exports, discrepancies and explicit manual checks using detailed evidence.
    if(pendingDraft&&sameIdentity(identity,p.identity)&&!prior&&!manual&&!r.requiresDetailedVerification&&!r.uploadWarning&&!r.additionalTaskIds?.length){
      let proof;
      try{
        proof=this.browserProof(p,receipt,{...evidenceFromPurchaseList(p,task,c,current.query,day),...audit});
      }catch(error){
        if(signal?.aborted||!LIST_INCOMPLETE.has(error.code))throw error;
        if(r.state==='VERIFYING')r=this.ledger.update(p.id,r.sequence,'VERIFYING',
          {requiresDetailedVerification:true},'DETAILED_VERIFICATION_REQUIRED');
        this.progress('采购列表汇总或来源待核，继续读取原采购明细');
      }
      if(proof){
        this.progress('已核对原导入任务与采购列表 '+c.supplyOrderId);
        return this.saveBrowserProof(p,proof,signal);
      }
    }
    this.progress('核对原采购商品明细 '+c.supplyOrderId);
    if(pendingDraft&&!r.verification?.detailFallback&&(!prior||prior.status==='SUCCEEDED')&&adapter.readPurchaseDetail){
      let proof;
      try{
        const detail=await read('读取原采购详情',()=>adapter.readPurchaseDetail({
          identity,orderId:c.supplyOrderId,orderType:c.orderType,expectedRows:p.rows.length}));
        proof=this.browserProof(p,receipt,{...evidenceFromPurchaseDetail(p,task,c,detail,day),...audit});
      }catch(error){
        if(signal?.aborted||!USE_NATIVE_FILES.has(error.code))throw error;
        if(r.state==='VERIFYING'){
          // Save progress inside the original PO checkpoint. The ledger must
          // still reject arbitrary changes to the frozen purchase intent.
          this.ledger.update(p.id,r.sequence,'VERIFYING',{
            requiresDetailedVerification:true,
            verification:{...r.verification,detailFallback:{at:now(),cause:errorInfo(error)}}
          },'ORIGINAL_PO_NEEDS_NATIVE_PROOF');
        }
        this.progress('原采购详情未取齐或口径待核，继续核对原单主子文件');
      }
      if(proof)return this.saveBrowserProof(p,proof,signal);
    }
    const verification={importTaskId:receipt.taskId,orderId:c.supplyOrderId,retryRunId:retryMainRunId};
    // The coordinator checkpoints receipt, download and validation separately.
    const checkedAdapter={...adapter,
      queryPurchase:query=>read('查询原采购商品明细范围',()=>adapter.queryPurchase({...query,reuseExistingPage:true})),
      purchaseTask:(id,source,query)=>read('查询原采购核对任务 '+source,()=>adapter.purchaseTask(id,source,{...query,reuseExistingPage:true})),
      downloadPurchase:input=>read('读取原采购商品明细 '+input.sourceId,()=>adapter.downloadPurchase({...input,query:{...input.query,reuseExistingPage:true}})),
    };
    const coordinator=this.coordinatorFactory({state:this.state,...context,adapter:checkedAdapter,verification,
      history:access&&{...access,orderId:c.supplyOrderId,platformKey},onProgress:e=>this.progress(e.stage)});
    // One exact PO. The existing coordinator persists D16/D17 intents, task IDs and files;
    // resuming a failed verification follows those tasks, never submits the import again.
    // A completed export may predate a platform void. For an unfinished
    // verification keep its exact scope and saved tasks, including the D16 history.
    const rerun=(verifyOnly||c.status!=='0')&&prior?.status==='SUCCEEDED';
    const run=await coordinator.run({target:p.target,...scope,rerun});
    return {...await nativeCreationEvidence(p,task,c,coordinator,run),listingStatus:c.status,...audit};
  }
}
