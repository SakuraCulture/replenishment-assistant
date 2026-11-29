import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {readJson,writeJson,fail,now,businessDate,sameIdentity,sha256} from './common.mjs';
import {loadConfig,validateConfig} from './config.mjs';
import {assertHandoff} from './preflight.mjs';
import {checkPurchaseConfiguration,checkPurchaseInput} from './purchase-create-artifacts.mjs';
import {PurchaseCoordinator} from './purchase-coordinator.mjs';
import {requireHostOrder,requireUnretired,captureOwnedFiles} from './order-retirement.mjs';
import {purchaseContract,purchaseScopeHash} from './purchase-contract.mjs';
import {validateWorkbook} from './workbook-validator.mjs';
import {importResult,importSettled,sameImportResult,requireCompletedImport} from './purchase-import-result.mjs';
import {checkHostDispatch,abortHostDispatch} from './purchase-host-guard.mjs';
import {errorInfo} from './machine-runtime.mjs';
import {checkCreatedPurchase,PURCHASE_DETAIL_SOURCE} from './purchase-create-contract.mjs';
import {evidenceFromPurchaseDetail} from './purchase-detail-proof.mjs';

const TRANSIENT_READS=new Set(['IDENTITY_RESPONSE_TIMEOUT','PURCHASE_QUERY_TIMEOUT','TASK_LIST_TIMEOUT','TASK_NOT_FOUND','DOWNLOAD_TIMEOUT']);
const USE_NATIVE_FILES=new Set(['PURCHASE_DETAIL_PAGE_UNAVAILABLE','PURCHASE_VERIFY_TIMEOUT','PURCHASE_CREATED_MISMATCH',
  'PURCHASE_DETAIL_MISMATCH','PURCHASE_DECIMAL','INVALID_COUNT','PURCHASE_SKU_COUNT']);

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
  constructor({root,state,ledger,browsers,progress=()=>{},coordinatorFactory=options=>new PurchaseCoordinator(options)}){Object.assign(this,{root,state,ledger,browsers,progress,coordinatorFactory});this.managesSubmissionBoundary=true;}
  async context(p,signal){
    requireUnretired(this.state.db,p.id,p.basis.oid,p.basis.warehouse);requireHostOrder(p.basis.oid,p.basis.warehouse);
    const config=await loadConfig(this.root);checkPurchaseConfiguration(p,config);await assertHandoff(this.root,config.tenantBinding);
    const binding=await validateConfig('machine.binding',await readJson(path.join(this.root,'config/machine.binding.json')));
    const browser=await this.browsers.acquire({state:this.state,config,binding,signal,onProgress:e=>this.progress(e.stage)});
    browser.adapter.onImportReceipt=r=>this.ledger.accepted(r);
    const download=browser.adapter.retirementDownloadBase||browser.adapter.downloadPurchase;
    browser.adapter.retirementDownloadBase=download;
    browser.adapter.downloadPurchase=async(...args)=>{const result=await download(...args);captureOwnedFiles(this.state,p.basis.oid,result,p.basis.warehouse);return result;};
    return {config,binding,adapter:browser.adapter,signal,hostOrderId:p.basis.oid,hostPurchaseId:p.id,hostWarehouse:p.basis.warehouse};
  }
  async preflight(p,{forBinding=false,manual=false}={}){requireUnretired(this.state.db,p.id,p.basis.oid,p.basis.warehouse);requireHostOrder(p.basis.oid,p.basis.warehouse);checkPurchaseConfiguration(p,await loadConfig(this.root));if(!forBinding)checkHostDispatch(p);return checkPurchaseInput(p,{requireRounded:!forBinding,latest:!manual});}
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
  async observe(p,receipt,{signal,retryMainRunId=null,verifyOnly=false}){
    const context=await this.context(p,signal),{adapter}=context;
    let r=this.ledger.get(p.id);
    const read=(stage,action)=>retryPurchaseRead(stage,action,{signal,progress:this.progress});
    this.progress('查询原导入任务 '+receipt.taskId);
    const task=await read('查询原导入任务',()=>adapter.purchaseImportTask({taskId:receipt.taskId,identity:p.identity,reuseExistingPage:true}));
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
        failureFile=await adapter.purchaseImportFailureFile({taskId:receipt.taskId,identity:p.identity,expectedCount:p.rows.length,
          directory:path.join(this.state.root,'purchase-import-failures',sha256(p.id))});
        captureOwnedFiles(this.state,p.basis.oid,failureFile,p.basis.warehouse);
      }catch(error){failureFileError=errorInfo(error);}
      summary={...summary,failureFile:failureFile??null,failureFileError:failureFileError??null};
      recordSummary();
    }
    requireCompletedImport(summary);
    this.progress('查找原采购单号');
    const savedOrderId=r.binding?.orderId||r.verification?.orderId;
    const lookup={identity:p.identity,buyerWarehouseCode:p.basis.store,name:p.target.displayName,dateBasis:'created',reuseExistingPage:true};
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
    const candidates=current.rows.filter(v=>v.buyerMessage===p.note&&!r.baseline.orderIds.includes(v.supplyOrderId));
    if(candidates.length!==1)fail('PURCHASE_NOT_UNIQUE','尚未唯一找到本次新采购单，缺单或意外多单只待核，不重传',{orderIds:candidates.map(v=>v.supplyOrderId)});
    const c=candidates[0];
    if(typeof c.supplyOrderId!=='string'||!c.supplyOrderId.trim())fail('PURCHASE_ORDER_ID_MISSING','已找到原来源标记，但平台采购单号为空；停止关联，原任务保留');
    if(savedOrderId&&c.supplyOrderId!==savedOrderId)
      fail('PURCHASE_SOURCE_CONFLICT','查回的采购单号与原核对记录不同，保留两次证据',{saved:savedOrderId,observed:c.supplyOrderId});
    if(c.buyerWarehouseCode!==p.basis.store||c.sellerMerchantCode!==p.supplierCode||c.outOrderId||c.executionMainOrderId)fail('PURCHASE_CREATED_MISMATCH','找到的原采购单店仓、供应商或外部订单与本次任务不一致，请核对原单');
    if(typeof c.status!=='string'||!c.status)fail('PURCHASE_STATUS_UNSUPPORTED','原采购单查询状态缺失，暂不能核实是否已作废',{status:c.status});
    if(typeof c.gmtCreate!=='string'||!/^\d{13}$/.test(c.gmtCreate))fail('PURCHASE_CREATED_DATE','采购制单时间口径未支持，不按本地时间猜测');
    const day=businessDate(new Date(Number(c.gmtCreate)));
    if(r.state==='VERIFYING'&&r.verification?.orderId!==c.supplyOrderId){
      this.ledger.update(p.id,r.sequence,'VERIFYING',{verification:{orderId:c.supplyOrderId,taskId:receipt.taskId,day}},'ORIGINAL_PO_LOCATED');
    }
    this.progress('核对原采购商品明细 '+c.supplyOrderId);
    const scope={buyerWarehouseCode:p.basis.store,from:day,to:day,dateBasis:'created',orderId:c.supplyOrderId};
    const prior=this.state.rows('purchase_runs').filter(v=>sameIdentity(v.identity,p.identity)&&v.scopeHash===purchaseScopeHash(scope)).at(-1);
    // An older accepted export keeps its own recovery path. New pending drafts
    // can supply exact main and item facts straight from the native detail page.
    if(!retryMainRunId&&(!prior||prior.status==='SUCCEEDED')&&c.status==='0'&&c.orderType==='3'&&adapter.readPurchaseDetail){
      let pageEvidence,manifest;
      try{
        const detail=await read('读取原采购详情',()=>adapter.readPurchaseDetail({
          identity:p.identity,orderId:c.supplyOrderId,orderType:c.orderType,expectedRows:p.rows.length}));
        pageEvidence=evidenceFromPurchaseDetail(p,task,c,detail,day);
        const sha=sha256(JSON.stringify(pageEvidence,null,2)+'\n');
        manifest={source:PURCHASE_DETAIL_SOURCE,file:path.join(this.state.root,'purchase-detail-proofs',sha256(p.id),sha+'.json'),sha256:sha};
        checkCreatedPurchase(p,receipt,{...pageEvidence,files:[manifest]});
      }catch(error){
        if(signal?.aborted||!USE_NATIVE_FILES.has(error.code))throw error;
        pageEvidence=null;
        this.progress('原采购详情未取齐或口径待核，继续核对原单主子文件');
      }
      if(pageEvidence){
        if(signal?.aborted)fail('PAUSED','采购核对已暂停，原任务保留');
        await writeJson(manifest.file,pageEvidence);
        captureOwnedFiles(this.state,p.basis.oid,manifest,p.basis.warehouse);
        return {...pageEvidence,files:[manifest]};
      }
    }
    const verification={importTaskId:receipt.taskId,orderId:c.supplyOrderId,retryRunId:retryMainRunId};
    // Retry read operations inside the existing coordinator. Export acceptance
    // remains fenced by the original intent and can never enter this retry.
    const checkedAdapter={...adapter,
      queryPurchase:query=>read('查询原采购商品明细范围',()=>adapter.queryPurchase({...query,reuseExistingPage:true})),
      purchaseTask:(id,source,query)=>read('查询原采购核对任务 '+source,()=>adapter.purchaseTask(id,source,{...query,reuseExistingPage:true})),
      downloadPurchase:input=>read('读取原采购商品明细 '+input.sourceId,()=>adapter.downloadPurchase({...input,query:{...input.query,reuseExistingPage:true}})),
    };
    const coordinator=this.coordinatorFactory({state:this.state,...context,adapter:checkedAdapter,verification,onProgress:e=>this.progress(e.stage)});
    // One exact PO. The existing coordinator persists D16/D17 intents, task IDs and files;
    // resuming a failed verification follows those tasks, never submits the import again.
    // A completed export may predate a platform void. For an unfinished
    // verification keep its exact scope and saved tasks, including the D16 history.
    const rerun=(verifyOnly||c.status!=='0')&&prior?.status==='SUCCEEDED';
    const run=await coordinator.run({target:p.target,...scope,rerun});
    return {...await nativeCreationEvidence(p,task,c,coordinator,run),listingStatus:c.status};
  }
}
