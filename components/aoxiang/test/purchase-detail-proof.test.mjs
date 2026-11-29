import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {sha256} from '../src/common.mjs';
import {PurchaseCreateService} from '../src/purchase-create-service.mjs';
import {PurchaseReceiptService} from '../src/purchase-receipt-service.mjs';
import {checkCreatedPurchase,IMPORT_CODE,PURCHASE_DETAIL_SOURCE,PURCHASE_LIST_SOURCE} from '../src/purchase-create-contract.mjs';
import {evidenceFromPurchaseDetail,evidenceFromPurchaseList,readPurchaseDetailPage} from '../src/purchase-detail-proof.mjs';
import {PurchaseUI} from '../src/purchase-ui.mjs';
import {purchaseScopeHash} from '../src/purchase-contract.mjs';

const orderId='PO202611291122330001',createdDay='2026-11-29';
function draft(){
  const identity={accountId:'qa',merchantCode:'qa-merchant'};
  const p={id:'purchase-qa',identity,basis:{store:'qa-store'},supplierCode:'qa-supplier',
    note:'AX_CREATE:purchase-qa 本地单:BH-QA',target:{displayName:'合成店'},file:{sha256:'a'.repeat(64)},
    rows:[{sku:'001',quantity:'2',amount:'0.80',unitPrice:'0.40'},{sku:'002',quantity:'3',amount:'3.60',unitPrice:'1.20'}],
    totalQuantity:'5',totalAmount:'4.40'};
  const receipt={intentId:p.id,taskId:'GEI@'+IMPORT_CODE+'@261129112233@1234',code:IMPORT_CODE,fileSha256:p.file.sha256,
    exactSourceBytesPresent:true,importRequests:1,requestSha256:'b'.repeat(64)};
  const task={taskId:receipt.taskId,code:IMPORT_CODE,status:'FINISHED',successCount:'2',failCount:'0'};
  const scope={supplyOrderId:orderId,buyerWarehouseCode:p.basis.store,sellerMerchantCode:p.supplierCode,
    buyerMerchantCode:identity.merchantCode,outOrderId:null};
  const listing={...scope,buyerMessage:p.note,orderType:'3',status:'0',gmtCreate:String(Date.parse(createdDay+'T11:22:33+08:00')),
    totalSku:'2',count:'5',totalAmount:'5',totalPrice:'440',executionMainOrderId:null};
  const main={...listing,totalSku:null,renderSkuTotal:'2'};
  const rows=p.rows.map((r,i)=>({...scope,supplySubOrderId:String(400+i),skuCode:r.sku,status:'1',mainOrderStatus:null,
    unitType:'INVENTORY',unit:'对',inventoryUnit:'对',count:r.quantity,priceInInventoryUnit:i?'120':'40',renderPrice:i?'360':'80'}));
  return {p,receipt,task,listing,detail:{main,rows}};
}

test('list proof normalizes the browser identity and distinguishes the wrong account or merchant from import failure',()=>{
  const {p,receipt,task,listing}=draft();
  const observed={...p.identity,userId:'session-user',displayName:'合成商家'};
  const query={identity:observed,warehouseCode:p.basis.store,orderIds:[orderId],
    orderSkuCounts:{[orderId]:2},observedAt:createdDay+'T03:23:00Z'};
  const proof={...evidenceFromPurchaseList(p,task,listing,query,createdDay),
    files:[{source:PURCHASE_LIST_SOURCE,file:'list.json',sha256:'c'.repeat(64)}]};
  assert.deepEqual(proof.identity,p.identity);
  assert.equal(checkCreatedPurchase(p,receipt,proof).orderId,orderId);
  for(const key of ['accountId','merchantCode']){
    const identity={...observed,[key]:'unrelated'};
    assert.throws(()=>evidenceFromPurchaseList(p,task,listing,{...query,identity},createdDay),{code:'WRONG_IDENTITY'});
    assert.throws(()=>checkCreatedPurchase(p,receipt,{...proof,identity:{...p.identity,[key]:'unrelated'}}),{code:'WRONG_IDENTITY'});
  }
  assert.throws(()=>checkCreatedPurchase(p,receipt,{...proof,task:{...task,status:'PENDING'}}),{code:'PURCHASE_TASK_NOT_COMPLETE'});
});

test('detail evidence compares cents, base quantities and SKU identity exactly',()=>{
  const {p,receipt,task,listing,detail}=draft();
  const proof=(candidate=listing,source=detail)=>({...evidenceFromPurchaseDetail(p,task,candidate,source,createdDay),
    files:[{source:PURCHASE_DETAIL_SOURCE,file:'native.json',sha256:'c'.repeat(64)}]});
  const evidence=proof();
  assert.equal(evidence.main.amount,'4.4');
  assert.deepEqual(evidence.rows.map(r=>[r.sku,r.quantity,r.amount]),[['001','2','0.8'],['002','3','3.6']]);
  assert.equal(checkCreatedPurchase(p,receipt,evidence).createdDay,createdDay);
  // Aggregate equality is insufficient when two line amounts have been swapped.
  const swapped=structuredClone(detail);
  [swapped.rows[0].renderPrice,swapped.rows[1].renderPrice]=[swapped.rows[1].renderPrice,swapped.rows[0].renderPrice];
  assert.throws(()=>checkCreatedPurchase(p,receipt,proof(listing,swapped)),{code:'PURCHASE_DETAIL_MISMATCH'});
  for(const change of [{unitType:'PURCHASE'},{sellerMerchantCode:'wrong'},{buyerMessage:'different'},
    {supplyOrderId:'wrong'},{supplySubOrderId:detail.rows[1].supplySubOrderId}]){
    const wrong=structuredClone(detail);Object.assign(wrong.rows[0],change);
    assert.throws(()=>proof(listing,wrong),{code:'PURCHASE_DETAIL_PAGE_UNAVAILABLE'});
  }
  assert.throws(()=>proof({...listing,totalPrice:'441'}),{code:'PURCHASE_DETAIL_PAGE_UNAVAILABLE'});
  assert.throws(()=>proof(listing,{...detail,rows:detail.rows.slice(1)}),{code:'PURCHASE_DETAIL_PAGE_UNAVAILABLE'});
});

test('a prior detail discrepancy and an explicit recheck preserve the full proof of the same PO',async t=>{
  const {p,receipt,task,listing,detail}=draft();
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'ax-detail-proof-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  let r={id:p.id,state:'VERIFYING',sequence:1,baseline:{from:createdDay,orderIds:[]},
    error:{code:'PURCHASE_DETAIL_MISMATCH'}};
  const queried=[],originalTasks=[];
  const ledger={get:()=>r,update:(id,sequence,state,changes)=>{
    assert.equal(sequence,r.sequence);r={...r,...changes,state,sequence:sequence+1};return r;
  }};
  const service=new PurchaseCreateService({state:{root,rows:()=>[]},ledger,
    coordinatorFactory:()=>assert.fail('native exports must be skipped after complete page proof')});
  service.context=async()=>({adapter:{
    purchaseImportTask:async q=>{originalTasks.push(q.taskId);return task;},
    queryCreateOrders:async q=>{queried.push(q);return {rows:[listing],query:{
      identity:p.identity,warehouseCode:p.basis.store,orderIds:[orderId],
      orderSkuCounts:{[orderId]:2},observedAt:createdDay+'T03:23:00Z'}};},
    readPurchaseDetail:async q=>{assert.deepEqual(q,{identity:p.identity,orderId,orderType:'3',expectedRows:2});return detail;},
    uploadPurchaseOnce:async()=>assert.fail('an accepted import must never be uploaded again'),
  }});
  const first=await service.observe(p,receipt,{});
  const evidence=await service.observe(p,receipt,{verifyOnly:true});
  assert.equal(queried[0].from,createdDay);
  assert.equal(queried[1].queryMode,'order_id');
  assert.equal(queried[1].orderId,orderId);
  assert.equal(queried[1].from,undefined);
  assert.deepEqual(originalTasks,[receipt.taskId,receipt.taskId]);
  for(const proof of [first,evidence]){
    assert.equal(proof.files.length,1);
    const bytes=await fs.readFile(proof.files[0].file);
    assert.equal(sha256(bytes),proof.files[0].sha256);
    assert.deepEqual(JSON.parse(bytes.toString('utf8')).rows,proof.rows);
  }
  const binding=checkCreatedPurchase(p,receipt,evidence);
  const receiptService=new PurchaseReceiptService({creates:{get:()=>({state:'BOUND',binding,evidence})},
    ledger:{register:(c,day)=>({orderId:c.binding.orderId,day})}});
  assert.deepEqual(receiptService.register(p.id),{orderId,day:createdDay});
});

test('an incomplete page uses the original export path and an outstanding export keeps its own task',async t=>{
  const {p,receipt,task,listing,detail}=draft();
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'ax-incomplete-proof-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const scope={buyerWarehouseCode:p.basis.store,from:createdDay,to:createdDay,dateBasis:'created',orderId};
  const saved={identity:p.identity,scopeHash:purchaseScopeHash(scope),status:'NEEDS_ATTENTION'};
  let prior=null,detailReads=0,exports=0;
  const r={id:p.id,state:'VERIFYING',sequence:1,baseline:{from:createdDay,orderIds:[]},
    verification:{orderId,day:createdDay,taskId:receipt.taskId},importResult:null};
  const sentinel=Error('original coordinator reached');
  const service=new PurchaseCreateService({state:{root,rows:()=>prior?[prior]:[]},ledger:{get:()=>r,update:()=>r},
    coordinatorFactory:({verification})=>({run:async ({orderId:found,from,to})=>{
      exports++;assert.equal(verification.importTaskId,receipt.taskId);assert.deepEqual([found,from,to],[orderId,createdDay,createdDay]);
      throw sentinel;
    }})});
  service.context=async()=>({adapter:{purchaseImportTask:async()=>task,
    queryCreateOrders:async q=>{assert.equal(q.orderId,orderId);return {
      rows:[{...listing,totalPrice:'441'}],query:{identity:p.identity,warehouseCode:p.basis.store,orderIds:[orderId],
        orderSkuCounts:{[orderId]:2},observedAt:createdDay+'T03:23:00Z'}};},
    readPurchaseDetail:async()=>{detailReads++;return {...detail,rows:[]};},
    uploadPurchaseOnce:async()=>assert.fail('recovery is read-only with respect to the import')}});
  await assert.rejects(()=>service.observe(p,receipt,{}),error=>error===sentinel);
  prior=saved;
  await assert.rejects(()=>service.observe(p,receipt,{}),error=>error===sentinel);
  assert.equal(detailReads,1);
  assert.equal(exports,2);
});

test('native detail reader waits for the requested page and reads all rows',async()=>{
  const {p,detail}=draft();
  const routes=[],waiting=[];
  const prefix='https://tc-supply-chain-portal.ele.me/saas/chain/plan/supply/purchase/order/';
  function send(endpoint,params,body){
    const full=prefix+endpoint;
    const reply={request:()=>({url:()=>full,method:()=> 'POST',postData:()=>JSON.stringify(params)}),
      status:()=>200,text:async()=>JSON.stringify({success:true,status:true,...body})};
    const i=waiting.findIndex(pending=>pending.match(reply));
    if(i<0)return false;
    waiting.splice(i,1)[0].resolve(reply);return true;
  }
  const query={supplyOrderId:orderId,orderType:'3'};
  const pageFor=(n,row)=>send('pageQuerySubOrder',{...query,pageIndex:n,pageSize:1},{data:[row],total:2,pageIndex:n,pageSize:1});
  const page={
    url:()=> 'https://saas-retail.ele.me/#/chain/order/purchase',
    waitForResponse:match=>new Promise(resolve=>waiting.push({match,resolve})),
    goto:async url=>{
      routes.push(url);
      assert.equal(send('getMainOrder',{...query,supplyOrderId:'unrelated'},{data:detail.main}),false);
      assert.equal(send('getMainOrder',query,{data:detail.main}),true);
      assert.equal(pageFor(1,detail.rows[0]),true);
    },
    frameLocator:()=>({getByRole:(_role,q)=>({filter:()=>q})}),
  };
  const ui={identity:p.identity,page,activate:async()=>{},timeoutMs:1500,click:async q=>{
    assert.match('下一页，当前第1页',q.name);
    assert.equal(pageFor(1,detail.rows[0]),false);
    assert.equal(pageFor(2,detail.rows[1]),true);
  }};
  const result=await readPurchaseDetailPage(ui,{identity:p.identity,orderId,orderType:'3',expectedRows:2});
  assert.deepEqual(result.rows.map(r=>r.skuCode),['001','002']);
  assert.equal(routes.length,1);
  assert.match(routes[0],/purchaseDetail\?pageType=DETAIL/);
});

test('verified exact-query filters are reused for a fresh same-order request',async()=>{
  const {p}=draft();
  const actions=[];
  let activeId=orderId,dirty=false;
  const request=()=>({orderType:'3',merchantSubBizType:'CONSIGNEE',supplyOrderId:activeId,pageIndex:'1'});
  const input={identity:p.identity,buyerWarehouseCode:p.basis.store,orderId,queryMode:'order_id',reuseExistingPage:true};
  const ui=Object.assign(Object.create(PurchaseUI.prototype),{
    identity:p.identity,open:async()=>{},closeHistory:async()=>{},readFilterState:async()=>({activeId,dirty}),
    page:{getByRole:(_role,o)=>o.name,locator:selector=>selector==='#supplyOrderId'?
      {fill:async value=>{activeId=value;actions.push('fill');}}:{count:async()=>0}},
    click:async name=>{actions.push(name);if(name==='重置'){activeId='';dirty=false;}},
    queryAction:async action=>{await action();return {request:request(),rows:[{
      supplyOrderId:activeId,buyerWarehouseCode:p.basis.store,totalSku:'2'}],total:1};},
    lastQuery:{request:request(),identity:p.identity,filterState:{activeId,dirty}},
  });
  await ui.queryPurchase(input);
  assert.deepEqual(actions.splice(0),['查询']);
  await ui.queryPurchase({...input,orderId:'PO202611291122330002'});
  assert.deepEqual(actions.splice(0),['fill','查询']);
  dirty=true;
  await ui.queryPurchase(input);
  assert.deepEqual(actions,['重置','fill','查询']);
});
