import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {historyAccess,ownsRun,verifyReceiptLink,verifyHistoryRun,verifyHistoryQuery} from '../src/purchase-history.mjs';
import {PurchaseCreates} from '../src/purchase-create-ledger.mjs';
import {checkPurchaseConfiguration} from '../src/purchase-create-artifacts.mjs';
import {mappingVersion} from '../src/machine-commands.mjs';
import {PurchaseReceiptService} from '../src/purchase-receipt-service.mjs';

test('a stalled warm page identity read enters finite read-only recovery',async()=>{
  const {SITE}=await import('../src/common.mjs');
  const {PurchaseUI}=await import('../src/purchase-ui.mjs');
  const ctx={pendingReceipts:[],activate:async()=>{},identity,loginReadUrl:'fixture',timeoutMs:10,
    page:{url:()=>SITE+'/#/chain/order/purchase',locator:()=>({isVisible:async()=>true}),
      context:()=>({request:{get:async()=>{throw Object.assign(new Error('timeout'),{name:'TimeoutError'});}}})}};
  await assert.rejects(PurchaseUI.prototype.open.call(ctx,identity,{reuseExistingPage:true}),
    {code:'IDENTITY_RESPONSE_TIMEOUT'});
});

const identity={accountId:'A',merchantCode:'M'},actor={accountId:'B',merchantCode:'M'};
const target={buyerWarehouseCode:'S',displayName:'原门店'};
const basis={store:'S',oid:'O',number:'BH',revision:2,warehouse:'山东仓'};
const config={enabled:true,tenantBinding:identity,targets:[target]};
const p={id:'x',identity,target,basis,supplierCode:'V',mappingVersion:mappingVersion(config)};
const readConfig={...config,tenantBinding:actor,targets:[{...target,displayName:'新名称'}]};
const h={...historyAccess(p,readConfig),orderId:'PO',createdDay:'2026-11-28',platformKey:'PK'};
const q={identity:actor,warehouseCode:'S',total:1,orderIds:['PO'],orderSkuCounts:{PO:2},
  orderFacts:{PO:{key:'PK',merchant:'M',supplier:'V',createdDay:'2026-11-28'}}};
const scope={orderId:'PO',store:'S',supplier:'V',identity,createdDay:h.createdDay};
const ready={id:'x',scope,basis,manifest:{sha256:'abc'},state:'READY',summary:{skuCount:2}};
const created={id:'x',state:'BOUND',intent:p,binding:{orderId:'PO',taskId:'T'},receipt:{taskId:'T'},evidence:{platformKey:'PK'}};

test('history reads accept a different operator, changed directory or missing mapping without weakening upload',()=>{
  checkPurchaseConfiguration(p,config);
  for(const current of [readConfig,{...config,targets:[target,{buyerWarehouseCode:'UNRELATED'}]},
    {...config,targets:[]},{...config,targets:[{...target,displayName:'新名称'}]}]){
    assert.equal(historyAccess(p,current).store,'S');
    assert.throws(()=>checkPurchaseConfiguration(p,current),{code:'PURCHASE_CONFIGURATION_CHANGED'});
  }
  assert.equal(h.actor.accountId,'B');assert.equal(p.identity.accountId,'A');assert.equal(h.name,'新名称');
  assert.throws(()=>historyAccess(p,{...readConfig,tenantBinding:{...actor,merchantCode:'other'}}),{code:'PURCHASE_MERCHANT_CHANGED'});
  assert.throws(()=>historyAccess(p,{...config,targets:[target,target]}),{code:'PURCHASE_HISTORY_SCOPE'});
  assert.throws(()=>historyAccess(p,{...config,enabled:false}),{code:'PURCHASE_ACCESS_REQUIRED'});
  assert.equal(historyAccess(p,{...config,enabled:false},true).requireVisibility,true);
  assert.throws(()=>checkPurchaseConfiguration(p,{...config,enabled:false}),{code:'PURCHASE_CONFIGURATION_CHANGED'});
});

test('original receipt binds the order, store, revision, supplier, accepted task and unique key',()=>{
  verifyReceiptLink(ready,created);verifyHistoryQuery(q,h);
  for(const patch of [{orderId:'foreign'},{supplier:'foreign'},{store:'foreign'},{identity:actor}])
    assert.throws(()=>verifyReceiptLink({...ready,scope:{...scope,...patch}},created),{code:'RECEIPT_BINDING_CHANGED'});
  for(const patch of [{basis:{...basis,revision:3}},{platformKey:'other'}])
    assert.throws(()=>verifyReceiptLink({...ready,...patch},created),{code:'RECEIPT_BINDING_CHANGED'});
  assert.throws(()=>verifyReceiptLink(ready,{...created,receipt:{taskId:'T2'}}),{code:'RECEIPT_BINDING_CHANGED'});
  for(const patch of [{identity},{warehouseCode:'X'},{orderIds:['other']},{total:2},{orderIds:['PO','PO']}])
    assert.throws(()=>verifyHistoryQuery({...q,...patch},h),{code:'PURCHASE_HISTORY_SCOPE'});
  for(const patch of [{key:'K2'},{merchant:'X'},{supplier:'Y'},{createdDay:'2026-12-10'}])
    assert.throws(()=>verifyHistoryQuery({...q,orderFacts:{PO:{...q.orderFacts.PO,...patch}}},h),/不一致|不同/);
});

test('saved read stays pinned to original PO, merchant, warehouse and host ID across readers',()=>{
  const r={hostPurchaseId:p.id,hostOrderId:basis.oid,hostWarehouse:basis.warehouse,orderId:'PO',dateBasis:'created',identity,target,query:{...q,identity}};
  assert.equal(ownsRun(r,p),true);verifyHistoryRun(r,h);
  for(const patch of [{hostPurchaseId:'z'},{hostWarehouse:'河北仓'},{hostOrderId:'O2'},{orderId:'other'},
    {dateBasis:'updated'},{identity:{...identity,merchantCode:'X'}}])
    assert.throws(()=>verifyHistoryRun({...r,...patch},h),{code:'PURCHASE_HISTORY_SCOPE'});
  assert.equal(ownsRun({identity,target},p),true);
  assert.equal(ownsRun({identity:actor,target},p),false);
});

test('one merchant cannot attach the same PO twice after a change of account',()=>{
  const db=new DatabaseSync(':memory:');
  try{
    db.exec('CREATE TABLE purchase_creates (id TEXT, platform_order TEXT, payload TEXT)');
    db.prepare('INSERT INTO purchase_creates VALUES(?,?,?)').run('x','PO',JSON.stringify(created));
    const guard=new PurchaseCreates({db});
    guard.requireOriginalOwner(created,'PO');
    assert.throws(()=>guard.requireOriginalOwner({...created,id:'y',intent:{...p,identity:actor}},'PO'),{code:'PURCHASE_HISTORY_SCOPE'});
    guard.requireOriginalOwner({...created,id:'z',intent:{...p,identity:{...actor,merchantCode:'OTHER'}}},'PO');
  }finally{db.close();}
});

test('resuming a final unposted receipt checks visibility without another export',async()=>{
  let value=q,reads=0;
  const service=new PurchaseReceiptService({creates:{get:()=>created},ledger:{get:()=>ready},
    creationService:{context:async(intent,signal,opts)=>{
      assert.equal(opts.historical,true);
      return {access:h,adapter:{queryPurchase:async input=>{reads++;assert.equal(input.orderId,'PO');return value;}}};
    }}});
  assert.deepEqual(await service.checkReader(p.id),{id:'x',orderId:'PO',reader:actor,sha256:'abc'});
  value={...q,total:0};await assert.rejects(service.checkReader('x'),{code:'PURCHASE_NOT_VISIBLE'});
  value={...q,orderSkuCounts:{PO:1}};await assert.rejects(service.checkReader('x'),{code:'PURCHASE_HISTORY_SCOPE'});
  assert.equal(reads,3);
});
