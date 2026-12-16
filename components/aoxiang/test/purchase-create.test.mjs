import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {StateStore} from '../src/state.mjs';
import {PurchaseCreates,purchasePublic} from '../src/purchase-create-ledger.mjs';
import {MachinePurchaseCreate} from '../src/machine-purchase-create.mjs';
import {PurchaseCreateService} from '../src/purchase-create-service.mjs';
import {IMPORT_CODE,validatePurchaseIntent,checkCreatedPurchase,decimal,sum,roundedPurchaseRow,PRICE_POLICY,PURCHASE_LIST_SOURCE} from '../src/purchase-create-contract.mjs';
import {sha256} from '../src/common.mjs';
import {exportMigration} from '../src/migration.mjs';
import {PurchaseReceiptService} from '../src/purchase-receipt-service.mjs';
import {PurchaseReceipts} from '../src/purchase-receipt-ledger.mjs';

const h='a'.repeat(64);
test('HALF_UP price cents, fractional quantity amount, and exact rational boundaries',()=>{
  for(const [q,a,unitPrice,amount,roundingDelta] of [
    ['1','1.005','1.01','1.01','0.005'],['1','1.0049','1.00','1.00','-0.0049'],
    ['2','5.35','2.68','5.36','0.01'],['3','10','3.33','9.99','-0.01'],
    ['7','0.99','0.14','0.98','-0.01'],['0.5','0.005','0.01','0.01','0.005'],
    ['10000','1','0.00','0.00','-1'],['2','0','0.00','0.00','0'],['200','201','1.01','202.00','1']]){
    assert.deepEqual(roundedPurchaseRow(q,a),{unitPrice,amount,roundingDelta});
  }
  assert.equal(roundedPurchaseRow('1','1.004'+'9'.repeat(80)).unitPrice,'1.00');
});
test('rounded intent validates original payment, all row deltas and strict native procurement amounts',()=>{
  const p=intent();p.pricePolicy=PRICE_POLICY;
  p.rows=p.rows.map(r=>({...r,paymentAmount:r.amount,...roundedPurchaseRow(r.quantity,r.amount)}));
  p.totalAmount='3.01';p.paymentTotalAmount='3';p.roundingDelta='0.01';
  assert.equal(validatePurchaseIntent(p),p);
  const e=evidence(p);e.main.amount='3.01';assert.equal(checkCreatedPurchase(p,receipt(p),e).orderId,'PO-1');
  e.main.amount='3';assert.throws(()=>checkCreatedPurchase(p,receipt(p),e),{code:'PURCHASE_CREATED_MISMATCH'});
  for(const mutate of [x=>x.rows[0].unitPrice='0.495',x=>x.rows[0].unitPrice='0.49',x=>x.rows[0].amount='0.99',x=>x.rows[0].roundingDelta='0',x=>x.paymentTotalAmount='3.01',x=>x.roundingDelta='0',x=>x.pricePolicy='unknown']){
    const x=structuredClone(p);mutate(x);assert.throws(()=>validatePurchaseIntent(x));
  }
});
function intent(id='create-one'){
  const marker='AX_CREATE:'+id;
  return {schema:1,operation:'purchase.create',id,identity:{accountId:'A',merchantCode:'M'},mappingVersion:h,
    basis:{number:'BH-01',warehouse:'河北仓',store:'001',planFingerprint:h,paymentVersion:1,paymentDigest:h},
    target:{buyerWarehouseCode:'001',displayName:'合成店'},supplierCode:'2078246',marker,note:marker+' 本地单:BH-01',createExternalOrder:false,postCreationState:'待提交',
    file:{path:path.resolve('sample.xlsx'),sha256:h,bytes:300},template:{recordFile:path.resolve('template.json'),sha256:h,attemptId:'get-one'},
    rows:[{sku:'000123456789012345678',name:'合成商品甲',quantity:'2.00',amount:'0.99'},{sku:'0002',name:'合成商品乙',quantity:'3',amount:'2.01'}],totalQuantity:'5',totalAmount:'3.00'};
}
function receipt(p){return {intentId:p.id,taskId:'GEI@'+IMPORT_CODE+'@261101173932@7114',code:IMPORT_CODE,fileSha256:p.file.sha256,exactSourceBytesPresent:true,importRequests:1,requestSha256:h};}
function evidence(p,r=receipt(p)){
  const orderId='PO-1';return {identity:p.identity,task:{taskId:r.taskId,code:IMPORT_CODE,status:'FINISHED',successCount:'2',failCount:'0'},candidates:[orderId],
    main:{orderId,store:p.basis.store,supplier:p.supplierCode,status:'待提交',externalOrderId:'',marker:p.note,quantity:'5.00',amount:'3',skuCount:'2'},
    rows:p.rows.map(s=>({...s,orderId,store:p.basis.store,supplier:p.supplierCode,status:'待提交',note:p.note})),
    files:['D16','D17'].map(source=>({source,sha256:h,file:path.resolve(source+'.xlsx')})),observedAt:'2026-11-02T00:00:00Z'};
}

test('partially received PO uses all original base-unit quantities and amounts',()=>{
  const p=intent(), e=evidence(p);
  e.main.status='部分入库';
  e.listingStatus='2';
  const unit='件';
  const originalUnits=Object.fromEntries(p.rows.map(r=>[r.sku,unit]));
  for(const r of e.rows){r.status='部分入库';r.unit=unit;r.receivedQuantity='1';}
  assert.equal(checkCreatedPurchase(p,receipt(p),e,{originalUnits}).status,'部分入库');
  const changed=structuredClone(e);
  changed.rows[0].quantity=changed.rows[0].receivedQuantity;
  assert.throws(()=>checkCreatedPurchase(p,receipt(p),changed,{originalUnits}),{code:'PURCHASE_DETAIL_MISMATCH'});
  const missing=structuredClone(e);missing.rows.pop();
  assert.throws(()=>checkCreatedPurchase(p,receipt(p),missing,{originalUnits}),{code:'PURCHASE_DETAIL_MISMATCH'});
});

async function fixture(t){
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'ax-create-'));let state=await StateStore.open(root),ledger=await PurchaseCreates.open(state);
  t.after(async()=>{state.close();await fs.rm(root,{recursive:true,force:true});});
  return {get state(){return state;},get ledger(){return ledger;},root,async reopen(){state.close();state=await StateStore.open(root);ledger=await PurchaseCreates.open(state);ledger.recover();}};
}
function reserve(f,p=intent()){f.ledger.reserve(p,sha256(JSON.stringify(p)));return p;}
function sent(f,p){let r=f.ledger.get(p.id);for(const next of ['PREPARING','READY','SUBMITTING'])r=f.ledger.update(r.id,r.sequence,next,next==='SUBMITTING'?{uploadAttempted:true}:{});return r;}
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};}

test('accepted PO keeps its real ledger checkpoint across missing detail, restart and read-only retry',async t=>{
  const f=await fixture(t),p=reserve(f),a=receipt(p),orderId='PO-QA-ORIGINAL',day='2026-12-16';
  const baseline={from:day,orderIds:[]};
  let r=f.ledger.get(p.id);
  for(const state of ['PREPARING','READY','SUBMITTING'])
    r=f.ledger.update(p.id,r.sequence,state,state==='READY'?{baseline}:state==='SUBMITTING'?{uploadAttempted:true}:{});
  r=f.ledger.accepted(a);
  const task={taskId:a.taskId,code:a.code,status:'FINISHED',successCount:'2',failCount:'0'};
  let detail=0,files=0,lookup=0,upload=0;
  for(const verifyOnly of [false,true]){
    const service=new PurchaseCreateService({state:f.state,ledger:f.ledger,coordinatorFactory:({verification})=>({
      run:async scope=>{
        files++;
        assert.equal(verification.importTaskId,a.taskId);
        assert.equal(scope.orderId,orderId);
        throw Object.assign(new Error('offline export pending'),{code:'PURCHASE_TASK_PENDING'});
      }
    })});
    service.context=async()=>({adapter:{
      purchaseImportTask:async q=>{assert.equal(q.taskId,a.taskId);return task;},
      queryCreateOrders:async q=>{
        if(lookup++)assert.equal(q.orderId,orderId);
        return {rows:[{supplyOrderId:orderId,buyerWarehouseCode:p.basis.store,sellerMerchantCode:p.supplierCode,
          buyerMessage:p.note,orderType:'3',status:'0',gmtCreate:String(Date.parse(day+'T11:22:33+08:00'))}]};
      },
      readPurchaseDetail:async()=>{detail++;throw Object.assign(new Error('offline detail missing'),{code:'PURCHASE_RESPONSE_LOST'});},
    }});
    service.upload=async()=>{upload++;throw Error('must never upload');};
    const machine=new MachinePurchaseCreate({ledger:f.ledger,adapter:service});
    machine.start(p.id,{expectedTaskId:a.taskId,verifyOnly});
    await machine.pending;
    await f.reopen();
    r=f.ledger.get(p.id);
    assert.equal(r.error?.code,'PURCHASE_TASK_PENDING');
    assert.equal(r.verification.detailFallback.cause.code,'PURCHASE_RESPONSE_LOST');
    assert.deepEqual([r.verification.orderId,r.verification.taskId,r.verification.day],[orderId,a.taskId,day]);
    assert.deepEqual(r.intent,p);
    assert.deepEqual(r.receipt,a);
    assert.equal(r.binding,null);
    assert.throws(()=>f.ledger.update(p.id,r.sequence,'VERIFYING',{intent:{}}),{code:'PURCHASE_STATE_IMMUTABLE'});
  }
  assert.deepEqual([lookup,detail,files,upload],[2,1,2,0]);
  assert.equal(f.ledger.events(p.id).filter(e=>e.kind==='ORIGINAL_PO_NEEDS_NATIVE_PROOF').length,1);
});

test('accepted Excel import resumes with one task read and one list read, and the same PO can be registered for receipt',async t=>{
  const f=await fixture(t),p=reserve(f),accepted=receipt(p);
  const orderId='PO202611291122330001',day='2026-11-29',calls=[];
  const browser={
    purchaseImportTask:async request=>{
      calls.push('read task');
      assert.equal(request.taskId,accepted.taskId);
      return {taskId:accepted.taskId,code:IMPORT_CODE,status:'FINISHED',successCount:'2',failCount:'0'};
    },
    queryCreateOrders:async request=>{
      calls.push('read list');
      assert.equal(request.buyerWarehouseCode,p.basis.store);
      return {query:{identity:{...p.identity,userId:'browser-user',displayName:'合成登录商家'},
        warehouseCode:p.basis.store,orderIds:[orderId],orderSkuCounts:{[orderId]:2},observedAt:day+'T03:23:00Z'},
      rows:[{supplyOrderId:orderId,buyerWarehouseCode:p.basis.store,sellerMerchantCode:p.supplierCode,
        buyerMessage:p.note,orderType:'3',status:'0',gmtCreate:String(Date.parse(day+'T11:22:33+08:00')),
        totalSku:'2',count:'5',totalPrice:'300',outOrderId:null,executionMainOrderId:null}]};
    },
    readPurchaseDetail:async()=>assert.fail('the successful list path must not open details'),
  };
  const makeService=()=>{
    const service=new PurchaseCreateService({state:f.state,ledger:f.ledger,
      coordinatorFactory:()=>assert.fail('the successful list path must not export')});
    service.context=async()=>({adapter:browser});
    service.prepare=async()=>({from:day,orderIds:[]});
    service.upload=async(_intent,_baseline,{beforeRelease})=>{
      calls.push('upload');beforeRelease();return accepted;
    };
    return new MachinePurchaseCreate({ledger:f.ledger,adapter:service,preflight:async()=>{}});
  };
  const submit=makeService();
  submit.start(p.id,{submitOnly:true});
  await submit.pending;
  assert.equal(f.ledger.get(p.id).state,'ACCEPTED');
  await f.reopen();
  const resume=makeService();
  resume.start(p.id,{expectedTaskId:accepted.taskId});
  await resume.pending;
  await f.reopen();
  const bound=f.ledger.get(p.id);
  assert.equal(bound.state,'BOUND');
  assert.equal(bound.binding.orderId,orderId);
  assert.equal(bound.binding.proofSource,PURCHASE_LIST_SOURCE);
  assert.equal(bound.binding.createdDay,day);
  assert.equal(bound.receipt.importRequests,1);
  assert.equal(bound.evidence.rows,undefined);
  assert.deepEqual(bound.evidence.identity,p.identity);
  assert.deepEqual(calls,['upload','read task','read list']);
  const [manifest]=bound.binding.files;
  assert.equal(manifest.source,PURCHASE_LIST_SOURCE);
  assert.equal(sha256(await fs.readFile(manifest.file)),manifest.sha256);
  const receipts=await PurchaseReceipts.open(f.state);
  const service=new PurchaseReceiptService({state:f.state,creates:f.ledger,ledger:receipts});
  const registered=service.register(p.id);
  assert.equal(registered.scope.orderId,orderId);
  assert.equal(registered.scope.createdDay,day);
  assert.deepEqual(service.register(p.id),registered);
  for(const change of [
    ({task})=>task.failCount='1',
    ({main})=>main.skuCount='3',
    ({main})=>main.quantity='4',
    ({main})=>main.amount='3.01',
    ({main})=>main.store='other-store',
    ({main})=>main.supplier='other-supplier',
    ({main})=>main.marker='different-import',
    e=>e.listingStatus='1',
    e=>e.candidates.push('other-PO'),
  ]){
    const proof=structuredClone(bound.evidence);
    change(proof);
    assert.throws(()=>checkCreatedPurchase(p,accepted,proof));
  }
});

test('a list discrepancy keeps the original task on detail verification after disconnect and restart',async t=>{
  const f=await fixture(t),p=reserve(f),accepted=receipt(p);
  const orderId='PO202611291122330001',day='2026-11-29',calls=[];
  let amount='301';
  f.ledger.update(p.id,1,'PREPARING');
  let r=f.ledger.get(p.id);
  r=f.ledger.update(p.id,r.sequence,'READY',{baseline:{from:day,orderIds:[]}});
  f.ledger.update(p.id,r.sequence,'SUBMITTING',{uploadAttempted:true});
  f.ledger.accepted(accepted);
  const makeMachine=()=>{
    const service=new PurchaseCreateService({state:f.state,ledger:f.ledger,
      coordinatorFactory:()=>assert.fail('disconnected detail must wait for resume')});
    service.upload=async()=>assert.fail('accepted import cannot upload again');
    service.context=async()=>({adapter:{
      purchaseImportTask:async ({taskId})=>{
        assert.equal(taskId,accepted.taskId);calls.push('task');
        return {taskId,code:IMPORT_CODE,status:'FINISHED',successCount:2,failCount:0};
      },
      queryCreateOrders:async ({buyerWarehouseCode,orderId:requestedId})=>{
        calls.push('list');assert.equal(buyerWarehouseCode,p.basis.store);
        if(calls.length>2)assert.equal(requestedId,orderId);
        return {query:{identity:p.identity,warehouseCode:p.basis.store,orderIds:[orderId],
          orderSkuCounts:{[orderId]:2},observedAt:day+'T03:23:00Z'},
          rows:[{supplyOrderId:orderId,buyerWarehouseCode:p.basis.store,sellerMerchantCode:p.supplierCode,
            buyerMessage:p.note,orderType:'3',status:'0',gmtCreate:String(Date.parse(day+'T11:22:33+08:00')),
            totalSku:'2',count:'5',totalPrice:amount,outOrderId:null,executionMainOrderId:null}]};
      },
      readPurchaseDetail:async ()=>{
        calls.push('detail');throw Object.assign(new Error('simulated disconnect'),{code:'BROWSER_DISCONNECTED'});
      },
    }});
    return new MachinePurchaseCreate({ledger:f.ledger,adapter:service});
  };
  const before=makeMachine();
  before.start(p.id,{expectedTaskId:accepted.taskId});
  await before.pending;
  assert.equal(f.ledger.get(p.id).requiresDetailedVerification,true);
  await f.reopen();
  amount='300';
  const after=makeMachine();
  after.start(p.id,{expectedTaskId:accepted.taskId});
  await after.pending;
  const recovered=f.ledger.get(p.id);
  assert.equal(recovered.state,'ACCEPTED');
  assert.equal(recovered.error.code,'BROWSER_DISCONNECTED');
  assert.equal(recovered.receipt.taskId,accepted.taskId);
  assert.equal(recovered.receipt.importRequests,1);
  assert.deepEqual(calls,['task','list','detail','task','list','detail']);
});

test('reopened accepted task retains unit differences on the original PO without another upload',async t=>{
  const f=await fixture(t),p=reserve(f),accepted=receipt(p);
  sent(f,p);f.ledger.accepted(accepted);
  let current=f.ledger.get(p.id);
  current=f.ledger.update(p.id,current.sequence,'VERIFYING',{});
  f.ledger.update(p.id,current.sequence,'NEEDS_REVIEW',{error:{code:'PURCHASE_DETAIL_MISMATCH'}});
  await f.reopen();
  const native=evidence(p);
  native.rows[0].unit='箱';
  native.rows[1].unit='包';
  let observations=0,uploads=0;
  const adapter={
    prepare:async()=>assert.fail('accepted task attempted to prepare a new upload'),
    upload:async()=>{uploads++;assert.fail('accepted task attempted another upload');},
    observe:async(_,original)=>{observations++;assert.equal(original.taskId,accepted.taskId);return native;},
  };
  const machine=new MachinePurchaseCreate({ledger:f.ledger,adapter});
  machine.start(p.id,{verifyOnly:true,originalUnits:{[p.rows[0].sku]:'件'}});
  await machine.pending;
  await f.reopen();
  const saved=f.ledger.get(p.id);
  assert.equal(saved.state,'BOUND');
  assert.equal(saved.binding.orderId,'PO-1');
  assert.equal(saved.receipt.taskId,accepted.taskId);
  assert.deepEqual(saved.binding.unitDifferences.map(d=>[d.originalUnit,d.platformUnit]),[['件','箱'],[null,'包']]);
  assert.equal(purchasePublic(saved).binding.unitDifferenceCount,2);
  assert.deepEqual(saved.evidence.rows,native.rows);
  assert.equal(observations,1);
  assert.equal(uploads,0);
  assert.equal(saved.receipt.importRequests,1);
});

test('decimal facts retain precision and reject null/number/exponent/negative',()=>{
  assert.equal(sum(['0.1','0.2','9999999999999999999999.99']),'10000000000000000000000.29');
  for(const x of [null,0,'','1e2','-1','NaN'])assert.throws(()=>decimal(x));
  assert.equal(decimal('000.000'),'0');
  const p=intent();validatePurchaseIntent(p);p.rows[1].sku=p.rows[0].sku;assert.throws(()=>validatePurchaseIntent(p));
});
test('reserve idempotent; changed payment and different ID cannot duplicate an order',async t=>{
  const f=await fixture(t),p=reserve(f);assert.equal(f.ledger.reserve(p,sha256(JSON.stringify(p))).created,false);
  assert.throws(()=>f.ledger.reserve(p,'b'.repeat(64)),{code:'PURCHASE_INTENT_CHANGED'});
  const q=intent('different-id');q.basis.paymentVersion=2;assert.throws(()=>reserve(f,q),{code:'PURCHASE_ALREADY_RESERVED'});
  assert.equal(f.ledger.events(p.id).length,1);assert.equal(purchasePublic(f.ledger.get(p.id)).rows,2);
});

test('changing login account cannot bypass same-merchant unknown-upload reservation',async t=>{
  const f=await fixture(t),p=reserve(f);sent(f,p);
  let r=f.ledger.get(p.id);f.ledger.update(p.id,r.sequence,'NEEDS_REVIEW',{error:{code:'SUBMISSION_UNKNOWN'}});
  const changed=intent('new-login');changed.identity.accountId='CURRENT-LOGIN';
  assert.throws(()=>reserve(f,changed),{code:'PURCHASE_ALREADY_RESERVED'});
  assert.equal(f.ledger.get(p.id).uploadAttempted,true);assert.equal(f.ledger.get(p.id).intent.identity.accountId,'A');
  const nextDay=intent('new-day');nextDay.identity.accountId='CURRENT-LOGIN';nextDay.basis.number='BH-NEXT-DAY';nextDay.note=nextDay.marker+' 本地单:BH-NEXT-DAY';
  assert.equal(f.ledger.reserve(nextDay,sha256(JSON.stringify(nextDay))).created,true);
  const other=intent('other-merchant');other.identity.merchantCode='OTHER-MERCHANT';assert.equal(f.ledger.reserve(other,sha256(JSON.stringify(other))).created,true);
});
test('pre-upload cancel releases reservation; post-boundary cancel cannot release it',async t=>{
  const f=await fixture(t),p=reserve(f),controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{}});
  controller.cancelBeforeUpload(p.id);const q=reserve(f,intent('second'));sent(f,q);
  assert.throws(()=>controller.cancelBeforeUpload(q.id),{code:'SUBMISSION_UNKNOWN'});
  assert.throws(()=>reserve(f,intent('third')),{code:'PURCHASE_ALREADY_RESERVED'});
});
test('crash before upload pauses; crash after boundary needs review and never retries',async t=>{
  const f=await fixture(t),p=reserve(f);f.ledger.update(p.id,1,'PREPARING');await f.reopen();assert.equal(f.ledger.get(p.id).state,'PAUSED');
  sent(f,p);await f.reopen();assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');
  const c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{upload(){assert.fail('must not retry');}}});
  assert.throws(()=>c.start(p.id),{code:'SUBMISSION_UNKNOWN'});
  f.ledger.accepted(receipt(p));await f.reopen();assert.equal(f.ledger.get(p.id).state,'ACCEPTED');
});
test('known terminal import facts, failed rows and the original receipt survive later stale results and restart',async t=>{
  const f=await fixture(t),p=reserve(f),original=receipt(p);
  let uploads=0,reads=0,downloads=0,lastTask={taskId:original.taskId,code:IMPORT_CODE,status:'PART_FAILED',
    successCount:'1',failCount:'1',failureFileAvailable:true,doneTime:'2026-11-25T12:15:17Z'};
  const controller=()=>{
    const adapter={
      purchaseImportTask:async({taskId})=>{assert.equal(taskId,original.taskId);reads++;return lastTask;},
      purchaseImportFailureFile:async({taskId,directory})=>{
        assert.equal(taskId,original.taskId);downloads++;
        const file=path.join(directory,'synthetic-failed-rows.xlsx'),bytes=Buffer.from('controlled failure bytes');
        await fs.mkdir(directory,{recursive:true});await fs.writeFile(file,bytes);
        return {taskId,file,sha256:sha256(bytes),bytes:bytes.length};
      },
      queryCreateOrders:async()=>assert.fail('must not bind a partial or contradictory result'),
    };
    const service=new PurchaseCreateService({state:f.state,ledger:f.ledger});
    service.context=async()=>({adapter});
    return new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),
      upload:async()=>{uploads++;return original;},observe:service.observe.bind(service)}});
  };
  let c=controller();
  assert.throws(()=>c.start(p.id,{expectedTaskId:original.taskId}),{code:'PURCHASE_RECEIPT_CONFLICT'});
  c.start(p.id);await c.pending;
  const first=c.status(p.id),known=first.importResult;
  assert.equal(first.error.code,'IMPORT_TASK_PARTIAL');
  assert.equal(known.successCount,1);assert.equal(known.failCount,1);assert.equal(first.confirmedImportRequests,1);
  assert.equal(sha256(await fs.readFile(known.failureFile.file)),known.failureFile.sha256);
  await f.reopen();c=controller();
  assert.deepEqual(c.status(p.id).importResult,known);
  c.start(p.id,{submitOnly:true});assert.equal(c.pending,null);
  lastTask={...lastTask,status:'RUNNING',doneTime:null};
  c.start(p.id,{expectedTaskId:original.taskId});await c.pending;
  assert.equal(c.status(p.id).error.code,'IMPORT_TASK_RESULT_CHANGED');
  assert.deepEqual(c.status(p.id).importResult,known);
  lastTask={...lastTask,status:'FINISHED',successCount:'2',failCount:'0'};
  c.start(p.id,{expectedTaskId:original.taskId});await c.pending;
  assert.equal(c.status(p.id).error.code,'IMPORT_TASK_RESULT_CHANGED');
  assert.deepEqual(c.status(p.id).importResult,known);
  assert.deepEqual([uploads,reads,downloads],[1,3,1]);
});
test('pause during preparation never uploads; retry uses original intent safely',async t=>{
  const f=await fixture(t),p=reserve(f),d=deferred();let uploads=0;
  const c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:()=>d.promise,upload:async()=>{uploads++;return receipt(p);},observe:async()=>evidence(p)}});
  c.start(p.id);await new Promise(r=>setImmediate(r));c.pause(p.id);d.resolve({orderIds:[]});await c.pending;
  assert.equal(f.ledger.get(p.id).state,'PAUSED');assert.equal(uploads,0);
  c.start(p.id);await c.pending;assert.equal(uploads,1);assert.equal(f.ledger.get(p.id).state,'BOUND');
  c.start(p.id);assert.equal(uploads,1); // repeated action after success is a read
});
test('pause in upload persists returned receipt; next start only observes it',async t=>{
  const f=await fixture(t),p=reserve(f),d=deferred();let uploads=0,observes=0;
  const c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),upload:()=>{uploads++;return d.promise;},observe:async()=>{observes++;return evidence(p);}}});
  c.start(p.id);await new Promise(r=>setImmediate(r));assert.equal(f.ledger.get(p.id).state,'SUBMITTING');
  c.pause(p.id);d.resolve(receipt(p));await c.pending;assert.equal(f.ledger.get(p.id).state,'ACCEPTED');assert.equal(observes,0);
  c.start(p.id);await c.pending;assert.equal(uploads,1);assert.equal(observes,1);assert.equal(f.ledger.get(p.id).binding.orderId,'PO-1');
});

test('one shared machine accepts nine ordered imports before observing any platform task',async t=>{
  const f=await fixture(t),uploads=[];let observations=0;
  const controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{
    prepare:async()=>({orderIds:[]}),
    upload:async p=>{uploads.push(p.id);return {...receipt(p),taskId:receipt(p).taskId.replace('@7114','@'+(7114+uploads.length))};},
    observe:async()=>{observations++;assert.fail('submitOnly must not wait for platform import/proof');}
  }});
  const ids=[];
  for(let n=0;n<9;n++){
    const p=intent('uncapped-'+n);p.basis.number='BH-'+n;p.note=p.marker+' 本地单:'+p.basis.number;reserve(f,p);ids.push(p.id);
    controller.start(p.id,{submitOnly:true});await controller.pending;
    assert.equal(controller.busy,false);assert.equal(f.ledger.get(p.id).state,'ACCEPTED');
  }
  assert.deepEqual(uploads,ids);assert.equal(observations,0);
  assert.equal(f.ledger.list().filter(r=>r.state==='ACCEPTED').length,9);
  // Resuming submission follows the existing receipt and does not upload twice.
  controller.start(ids[0],{submitOnly:true});await controller.pending;assert.deepEqual(uploads,ids);
  await controller.close();
});
test('timeout no receipt forbids replay; late exact receipt can recover',async t=>{
  const f=await fixture(t),p=reserve(f);let uploads=0;
  const c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),upload:async()=>{uploads++;throw Object.assign(Error('timeout'),{code:'WORKER_RESPONSE_UNKNOWN'});},observe:async()=>evidence(p)}});
  c.start(p.id);await c.pending;assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');assert.throws(()=>c.start(p.id));
  c.receipt(receipt(p));c.start(p.id);await c.pending;assert.equal(uploads,1);assert.equal(f.ledger.get(p.id).state,'BOUND');
});
test('strict per-SKU proof catches equal-total swaps, wrong scope, null, split, status and external order',()=>{
  const p=intent(),r=receipt(p);assert.equal(checkCreatedPurchase(p,r,evidence(p)).orderId,'PO-1');
  for(const mutate of [e=>e.rows[0].quantity='3',e=>{[e.rows[0].amount,e.rows[1].amount]=[e.rows[1].amount,e.rows[0].amount];},e=>e.rows[0].amount=null,e=>e.rows[1].sku=e.rows[0].sku,e=>e.main.supplier='other',e=>e.candidates.push('PO-2'),e=>e.main.status='已完成',e=>e.rows[0].status='已完成',e=>e.main.externalOrderId='external',e=>e.task.failCount='1',e=>e.task.successCount='1',e=>e.files=[]]){
    const x=evidence(p);mutate(x);assert.throws(()=>checkCreatedPurchase(p,r,x));
  }
});
test('receipt identity cannot change; conflicting task retained for review',async t=>{
  const f=await fixture(t),p=reserve(f);sent(f,p);const r=receipt(p);f.ledger.accepted(r);
  assert.throws(()=>f.ledger.accepted({...r,fileSha256:'b'.repeat(64)}));
  const other={...r,taskId:r.taskId.replace('@7114','@7115')};f.ledger.accepted(other);
  assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');assert.equal(f.ledger.get(p.id).receipt.taskId,r.taskId);
  assert.deepEqual(f.ledger.get(p.id).additionalTaskIds,[other.taskId]);
});
test('recovered verification repeats read-only observation and protects unique platform order',async t=>{
  const f=await fixture(t),p=reserve(f);sent(f,p);f.ledger.accepted(receipt(p));let r=f.ledger.get(p.id);f.ledger.update(p.id,r.sequence,'VERIFYING');await f.reopen();
  assert.equal(f.ledger.get(p.id).state,'ACCEPTED');r=f.ledger.get(p.id);f.ledger.update(p.id,r.sequence,'VERIFYING');f.ledger.bind(p.id,evidence(p));
  const q=intent('other-order');q.basis.number='BH-02';q.note=q.marker+' 本地单:BH-02';reserve(f,q);sent(f,q);f.ledger.accepted(receipt(q));r=f.ledger.get(q.id);f.ledger.update(q.id,r.sequence,'VERIFYING');
  assert.throws(()=>f.ledger.bind(q.id,evidence(q)));assert.equal(f.ledger.get(q.id).state,'VERIFYING');
});
test('missing durable table or duplicate protection index fails closed and keeps backup',async t=>{
  const f=await fixture(t);assert.ok((await fs.readdir(path.join(f.root,'recovery'))).some(n=>n.startsWith('before-purchase-create-')));
  f.state.db.exec('DROP INDEX purchase_create_order');await assert.rejects(()=>PurchaseCreates.open(f.state),{code:'PURCHASE_CREATE_STATE_CORRUPT'});
});

test('legacy component migration cannot silently omit a reserved or submitted creation identity',async t=>{
  const f=await fixture(t);reserve(f);
  await assert.rejects(()=>exportMigration({state:f.state,config:{},output:path.join(f.root,'unsafe.zip'),sourceStopped:true}),{code:'INTEGRATED_PURCHASE_MIGRATION_REQUIRED'});
  await assert.rejects(()=>fs.stat(path.join(f.root,'unsafe.zip')),{code:'ENOENT'});
});

test('immediate close before preparation microtask pauses without upload or lost task',async t=>{
  const f=await fixture(t),p=reserve(f),c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:()=>assert.fail('must not start'),upload:()=>assert.fail('must not upload')},onFatal:e=>assert.fail(e)});
  c.start(p.id);await c.close();assert.equal(f.ledger.get(p.id).state,'PAUSED');assert.equal(f.ledger.get(p.id).uploadAttempted,false);
});

test('native Excel whole-valued decimal SKU count binds without weakening quantity or amount checks',()=>{
  const p=intent(),r=receipt(p);
  for(const count of ['2','2.0','2.00']){
    const e=evidence(p);e.main.skuCount=count;
    assert.equal(checkCreatedPurchase(p,r,e).orderId,'PO-1');
    assert.equal(e.main.skuCount,count); // Preserve raw native evidence.
  }
  for(const count of [null,'','2.1','2e0','-2','1.0','3.0','9007199254740992.0']){
    const e=evidence(p);e.main.skuCount=count;assert.throws(()=>checkCreatedPurchase(p,r,e));
  }
  for(const field of ['amount','quantity']){
    const e=evidence(p);e.main.skuCount='2.0';e.rows[0][field]='0';assert.throws(()=>checkCreatedPurchase(p,r,e));
  }
});

function voidEvidence(p){
  const e=evidence(p);e.main.status='已作废';e.rows.forEach(r=>r.status='已作废');e.listingStatus='synthetic-nonpending';return e;
}

test('blocked extra request after a durable receipt continues full original-task proof, never uploads twice',async t=>{
  const f=await fixture(t),p=reserve(f);let uploads=0,reads=0;
  const controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{
    prepare:async()=>({orderIds:[]}),
    upload:async()=>{uploads++;f.ledger.accepted(receipt(p));throw Object.assign(new Error('blocked'),{code:'IMPORT_SIDE_EFFECT_BLOCKED',details:{blocked:[{method:'POST',host:'saas-retail.ele.me',path:'/unknown/read'}]}});},
    observe:async(original,r)=>{reads++;assert.equal(r.taskId,receipt(p).taskId);assert.deepEqual(original,p);return evidence(p,r);}
  }});
  controller.start(p.id);await controller.pending;
  assert.equal(uploads,1);assert.equal(reads,1);assert.equal(f.ledger.get(p.id).state,'BOUND');
  assert.equal(purchasePublic(f.ledger.get(p.id)).uploadWarning.code,'IMPORT_SIDE_EFFECT_BLOCKED');
  controller.start(p.id);assert.equal(uploads,1);await f.reopen();assert.equal(f.ledger.get(p.id).binding.orderId,'PO-1');
});

test('blocked request without receipt cannot start proof or replay upload',async t=>{
  const f=await fixture(t),p=reserve(f);let uploads=0;
  const controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),
    upload:async()=>{uploads++;throw Object.assign(new Error('blocked'),{code:'IMPORT_SIDE_EFFECT_BLOCKED'});},
    observe:()=>assert.fail('no receipt, no proof')}});
  controller.start(p.id);await controller.pending;assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');
  assert.throws(()=>controller.start(p.id),{code:'SUBMISSION_UNKNOWN'});assert.equal(uploads,1);
});

test('conflicting receipts after upload cannot recover into an automatic binding',async t=>{
  const f=await fixture(t),p=reserve(f);let reads=0;
  const controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),
    upload:async()=>{f.ledger.accepted(receipt(p));f.ledger.accepted({...receipt(p),taskId:receipt(p).taskId.replace('@7114','@7115')});throw Object.assign(new Error('blocked'),{code:'IMPORT_SIDE_EFFECT_BLOCKED'});},
    observe:async()=>{reads++;return evidence(p);}}});
  controller.start(p.id);await controller.pending;assert.equal(reads,0);assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');assert.equal(f.ledger.get(p.id).additionalTaskIds.length,1);
});

test('accepted interrupted upload still rejects every invalid SKU and identity proof',async t=>{
  for(const change of [e=>e.rows[0].amount='9',e=>e.rows[0].quantity='9',e=>e.identity.accountId='OTHER',e=>e.candidates.push('PO-2')]){
    const f=await fixture(t),p=reserve(f);let uploads=0;
    const controller=new MachinePurchaseCreate({ledger:f.ledger,adapter:{prepare:async()=>({orderIds:[]}),
      upload:async()=>{uploads++;f.ledger.accepted(receipt(p));throw Object.assign(new Error('blocked'),{code:'IMPORT_SIDE_EFFECT_BLOCKED'});},
      observe:async()=>{const e=evidence(p);e.identity={...p.identity};change(e);return e;}}});
    controller.start(p.id);await controller.pending;assert.equal(f.ledger.get(p.id).state,'NEEDS_REVIEW');assert.equal(f.ledger.get(p.id).binding,null);assert.equal(uploads,1);
  }
});
test('voided original purchase still needs exact receipt, identity, marker and every native SKU',()=>{
  const p=intent(),r=receipt(p);assert.equal(checkCreatedPurchase(p,r,voidEvidence(p)).status,'已作废');
  for(const change of [e=>e.task.taskId='OTHER',e=>e.task.failCount='1',e=>e.task.successCount='1',
    e=>e.identity={accountId:'OTHER',merchantCode:'M'},e=>e.main.store='OTHER',e=>e.main.supplier='OTHER',
    e=>e.main.marker='OTHER',e=>e.rows[0].note='OTHER',e=>e.main.externalOrderId='EXTERNAL',
    e=>e.candidates.push('PO-2'),e=>e.rows.pop(),e=>e.rows[1].sku=e.rows[0].sku,
    e=>{[e.rows[0].amount,e.rows[1].amount]=[e.rows[1].amount,e.rows[0].amount];},
    e=>e.rows[0].quantity='3',e=>e.rows[0].amount='',e=>e.rows[0].status='待提交',
    e=>e.main.status='已完成',e=>e.main.status='未知',e=>e.listingStatus='0',e=>e.files=[]]){
    const e=voidEvidence(p);change(e);assert.throws(()=>checkCreatedPurchase(p,r,e));
  }
  const e=evidence(p);e.listingStatus='synthetic-nonpending';assert.throws(()=>checkCreatedPurchase(p,r,e),{code:'PURCHASE_STATUS_CHANGED'});
});
test('observing a void retains the original receipt and prevents duplicate upload after restart',async t=>{
  const f=await fixture(t),p=reserve(f);sent(f,p);f.ledger.accepted(receipt(p));let observations=0;
  const c=new MachinePurchaseCreate({ledger:f.ledger,adapter:{
    prepare:()=>assert.fail('must not prepare'),upload:()=>assert.fail('must not upload'),
    observe:async()=>{observations++;return voidEvidence(p);}}});
  c.start(p.id);await c.pending;
  assert.equal(c.status(p.id).binding.status,'已作废');assert.match(c.status(p.id).stage,/已作废/);
  assert.equal(f.ledger.get(p.id).receipt.taskId,receipt(p).taskId);assert.equal(f.ledger.get(p.id).uploadAttempted,true);
  c.start(p.id);assert.equal(observations,1);await f.reopen();
  assert.equal(f.ledger.get(p.id).binding.status,'已作废');
  assert.throws(()=>reserve(f,intent('another-id')),{code:'PURCHASE_ALREADY_RESERVED'});
  assert.throws(()=>f.ledger.get('another-id'),{code:'PURCHASE_CREATE_NOT_FOUND'});
});
