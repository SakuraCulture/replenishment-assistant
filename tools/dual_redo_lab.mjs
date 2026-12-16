// Test-only synthetic transport. No browser or network. Run outside the package,
// importing the exact frozen runtime's ledgers and consuming its real dispatch guard.
import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
import {setTimeout as wait} from 'node:timers/promises';
const root=path.resolve(process.argv[2]),wire=path.join(root,'laboratory');
const load=file=>JSON.parse(fs.readFileSync(file,'utf8'));
const spec=load(path.join(root,'synthetic.json'));
assert.equal(spec.case,'daily-dual-redo');
assert.equal(spec.synthetic,true);
assert.equal(spec.live_platform,false);
assert.equal(spec.ax_config.account?.merchantCode??'M','M');
assert.equal(path.resolve(process.env.REPLENISHMENT_BUSINESS_DB),path.join(root,'settings/workbench.sqlite3'));
const lib=file=>import(pathToFileURL(path.resolve('src/'+file+'.mjs')));
const {StateStore}=await lib('state');
const {PurchaseCreates,purchasePublic}=await lib('purchase-create-ledger');
const {PurchaseReceipts}=await lib('purchase-receipt-ledger');
const {receiptObservation}=await lib('purchase-receipts');
const {IMPORT_CODE}=await lib('purchase-create-contract');
const {checkHostDispatch}=await lib('purchase-host-guard');
const {sha256,canonical}=await lib('common');
const folder=path.join(root,'settings/aoxiang/component-state');
const log=entry=>fs.appendFileSync(path.join(root,'adapter.jsonl'),JSON.stringify({...entry,at:new Date().toISOString()})+'\n');
const save=(file,obj)=>{fs.writeFileSync(file+'.tmp',JSON.stringify(obj));fs.renameSync(file+'.tmp',file);};
function scope(p){
  assert.equal(p.identity.merchantCode,'M');assert.equal(p.basis.store,'T');
  assert.equal(p.basis.oid,spec.oid);assert.equal(p.basis.warehouse,spec.warehouse);
  assert.equal(p.createExternalOrder,false);
}
async function handle({action,args:a,phase}){
  const state=await StateStore.open(folder);
  try{
    const ledger=await PurchaseCreates.open(state),receipts=await PurchaseReceipts.open(state);
    const id=a.purchase_id;
    if(action==='purchase.list'||action==='receipt.list'){
      const list=action==='purchase.list'?ledger.list().map(purchasePublic):receipts.list();
      return {items:list.slice(a.offset??0,(a.offset??0)+(a.limit??100)),total:list.length};
    }
    if(action==='purchase.reserve'||action==='purchase.rebuild'){
      const file=path.resolve(a.package_file);
      assert(file.startsWith(path.join(root,'settings/aoxiang/purchase-packages')+path.sep));
      const bytes=fs.readFileSync(file);assert.equal(sha256(bytes),a.package_sha256);
      const p=JSON.parse(bytes.toString('utf8'));scope(p);
      const hash=sha256(canonical(p));
      const result=action==='purchase.rebuild'?ledger.rebuild(id,a.sequence,p,hash,a.operation_id,a.reason):ledger.reserve(p,hash);
      return {...result,record:purchasePublic(result.record)};
    }
    let r=ledger.get(id);
    const p=r.intent;scope(p);
    if(action==='purchase.status'||action==='purchase.pause')return purchasePublic(r);
    if(action==='purchase.submit'){
      assert.equal(r.uploadAttempted,false);
      const n=ledger.list().filter(i=>i.uploadAttempted).length+1;
      if(phase==='ax-late'){
        const prior=ledger.get(r.rebuildOf);
        const late={...prior.receipt,taskId:prior.receipt.taskId.replace(/@\d+$/,'@9999')};
        const conflict=ledger.accepted(late);
        assert.equal(ledger.accepted(late).sequence,conflict.sequence);
        log({action:'late.conflict',phase,id:prior.id,taskId:late.taskId,successor:id});
      }
      for(const stage of ['PREPARING','READY','SUBMITTING'])
        r=ledger.update(id,r.sequence,stage,stage==='SUBMITTING'?{uploadAttempted:true}:{});
      checkHostDispatch(p,{consume:true,requestHash:r.requestHash});
      const taskId='GEI@'+IMPORT_CODE+'@261213120000@'+(7110+n);
      log({action:'native.import',phase,id,taskId,number:p.basis.number,warehouse:p.basis.warehouse,
        payment:p.basis.paymentVersion,amount:p.totalAmount,quantity:p.totalQuantity,lines:p.rows});
      if(phase==='ax-unknown'){
        const error={code:'SUBMISSION_UNKNOWN',message:'隔离故障 · 未取得唯一受理回执'};
        r=ledger.update(id,r.sequence,'NEEDS_REVIEW',{error});
        return purchasePublic(r);
      }
      r=ledger.accepted({intentId:id,taskId,code:IMPORT_CODE,fileSha256:p.file.sha256,
        exactSourceBytesPresent:true,importRequests:1,requestSha256:r.requestHash});
      if(phase==='ax-drop')throw Object.assign(Error('隔离故障 · 受理后断开'),{code:'RESPONSE_UNKNOWN'});
      return purchasePublic(r);
    }
    if(action==='purchase.start'){
      if(r.state==='BOUND')return purchasePublic(r);
      assert.equal(r.state,'ACCEPTED');
      if(phase==='ax-resume'||a.expected_task_id)assert.equal(a.expected_task_id,r.receipt.taskId);
      log({action:'native.verify',phase,id,taskId:r.receipt.taskId,expected:a.expected_task_id});
      const orderId='PO-QA86-'+r.receipt.taskId.split('@').at(-1);
      r=ledger.update(id,r.sequence,'VERIFYING');
      r=ledger.update(id,r.sequence,'BOUND',{binding:{orderId,status:'待提交',taskId:r.receipt.taskId}});
      receipts.register(r,'2026-12-13');
      return purchasePublic(r);
    }
    if(action==='receipt.status'||action==='receipt.pause')return receipts.get(id);
    if(action==='receipt.host_void_conflict')return receipts.hostVoidConflict(id,a.reason);
    if(action==='receipt.start'||action==='lab.observe'){
      const status=a.nativeStatus??(phase==='partial'?'部分入库':'已作废');
      const attrs={status,orderId:r.binding.orderId,supplier:p.supplierCode,store:p.basis.store};
      const received=status==='部分入库';
      const facts={receivedQuantity:received?'1':'',receivedAmount:received?p.rows[0].unitPrice:''};
      const rows=p.rows.map((i,n)=>({...i,...attrs,unit:'件',...facts}));
      const main={...attrs,skuCount:String(rows.length),quantity:p.totalQuantity,amount:p.totalAmount,
        receivedSkuCount:received?'1':'',...facts};
      const runId='qa-'+phase+'-'+id+'-'+receipts.get(id).sequence;
      const o=receiptObservation(p,r.binding,runId,[{source:'D16',rows:[main]},{source:'D17',rows}]);
      const file=path.join(folder,'receipt-observations',runId+'.json');
      fs.mkdirSync(path.dirname(file),{recursive:true});save(file,o);
      receipts.begin(id);receipts.run(id,runId);
      const end=receipts.finish(id,o,{file,sha256:sha256(fs.readFileSync(file))});
      log({action:'native.observe',phase,id,status,orderId:r.binding.orderId,state:end.state,summary:end.summary});
      return end;
    }
    throw Error('Unexpected synthetic operation '+action);
  } finally {state.close();}
}
fs.writeFileSync(path.join(wire,'ready'),'1');
while(!fs.existsSync(path.join(wire,'stop'))){
  const requests=fs.readdirSync(wire).filter(n=>n.endsWith('.req'));
  for(const name of requests){
    const filename=path.join(wire,name),req=load(filename);
    fs.renameSync(filename,filename+'.used');
    let result;
    try{result={value:await handle(req)};}
    catch(e){result={error:{code:e.code||'FIXTURE_ERROR',message:e.message,trace:e.stack}};}
    log({action:req.action,phase:req.phase,id:req.args.purchase_id,answer:result.value?.state,
      error:result.error,expected:req.args.expected_task_id});
    save(filename+'.out',result);
  }
  await wait(25);
}
