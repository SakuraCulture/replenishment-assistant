import test from 'node:test';
import assert from 'node:assert/strict';
import {CatalogService} from '../src/service.mjs';

const online='BH'+'A'.repeat(24);
const warehouse='河北仓';
const account={id:'hb',warehouse,expectedCompany:'合成河北仓',expectedCoid:'123',expectedUid:'45',
  mappingVerified:true,bindingVersion:2};
const shop='合成店铺';
const spec={warehouse,shop,online,internal:'802'};

function setup(){
  const calls=[];
  const data={accounts:{[warehouse]:{...account}},batches:{},operations:{}};
  const driver={
    page:async a=>{calls.push(['page',a.warehouse]);return {};},
    query:async()=>({scope:{company:account.expectedCompany,coid:account.expectedCoid,uid:account.expectedUid}}),
  };
  const orderPages={
    openImport:async()=>{calls.push(['open']);return {shop_id:'100'};},
    preview:async()=>{calls.push(['preview']);return {shop_id:'100',online,shop,lines:[],amount:'1',contact_ok:true};},
    lookup:async()=>({found:true,shop_id:'100',online,shop,internal:'802',status:'awaiting'}),
    finishImport:async()=>{calls.push(['submit']);},
    finishAudit:async()=>{calls.push(['audit']);},
  };
  const service=new CatalogService({store:{read:()=>data},driver,orderPages});
  return {service,calls,data,driver,orderPages};
}

test('default component checks actual account identity and the exact shop on preview',async()=>{
  const {service,calls,driver}=setup();
  assert.equal((await service.command({action:'order.capabilities'})).preview,true);
  const r=await service.command({action:'order.probe',spec});
  assert.equal(r.binding.warehouse,warehouse);
  assert.equal(r.binding.shop_id,'100');
  const p=await service.command({action:'order.preview',spec});
  assert.equal(p.binding.shop_id,'100');
  await assert.rejects(service.command({action:'order.stage_import',spec:{...spec,binding:{...p.binding,shop_id:'101'}}}),{code:'ACCOUNT_CHANGED'});
  driver.query=async()=>({scope:{company:'另一个公司',coid:'123',uid:'45'}});
  await assert.rejects(service.command({action:'order.stage_import',spec}),{code:'ACCOUNT_CHANGED'});
  assert.equal(calls.filter(([op])=>op==='submit'||op==='audit').length,0);
});

test('simulation accepts one release of the exact import and ordinary audit',async()=>{
  const {service,calls}=setup();
  const p=await service.command({action:'order.stage_import',spec});
  await service.command({action:'order.import',warehouse,online,permit:p.permit});
  await assert.rejects(service.command({action:'order.import',warehouse,online,permit:p.permit}),{code:'PREVIEW_CHANGED'});
  const p2=await service.command({action:'order.stage_audit',spec:{...spec,binding:p.binding}});
  await service.command({action:'order.audit',warehouse,online,internal:'802',permit:p2.permit});
  assert.equal(calls.filter(([op])=>op==='submit').length,1);
  assert.equal(calls.filter(([op])=>op==='audit').length,1);
});

test('account changes, wrong internal number and lease release invalidate permits',async()=>{
  const {service,data,calls}=setup();
  let p=await service.command({action:'order.stage_import',spec});
  data.accounts[warehouse].bindingVersion++;
  await assert.rejects(service.command({action:'order.import',warehouse,online,permit:p.permit}),{code:'ACCOUNT_CHANGED'});
  p=await service.command({action:'order.stage_audit',spec});
  await assert.rejects(service.command({action:'order.audit',warehouse,online,internal:'803',permit:p.permit}),{code:'PREVIEW_CHANGED'});
  p=await service.command({action:'order.stage_import',spec});
  assert.equal((await service.command({action:'session.release'})).idle,true);
  await assert.rejects(service.command({action:'order.import',warehouse,online,permit:p.permit}),{code:'PREVIEW_CHANGED'});
  assert.equal(calls.filter(([op])=>op==='submit'||op==='audit').length,0);
});

test('only a matching unused expired permit proves that this import was not sent',async()=>{
  const {service,calls}=setup();
  const staged=await service.command({action:'order.stage_import',spec});
  service.orders.permits.get(staged.permit).expires=0;
  const request={action:'order.import',warehouse,online,permit:staged.permit};
  const result=await service.command(request);
  assert.equal(result.dispatched,false);
  assert.equal(result.not_sent.permit,staged.permit);
  assert.deepEqual(result.not_sent.binding,staged.binding);
  await assert.rejects(service.command(request),{code:'PREVIEW_CHANGED'});
  assert.equal(calls.filter(([op])=>op==='submit').length,0);
});

test('an active native order action makes the shared browser busy',async()=>{
  const {service,orderPages}=setup();
  let waiting,release;
  const started=new Promise(resolve=>{waiting=resolve;});
  orderPages.preview=async()=>{waiting();return new Promise(resolve=>{release=resolve;});};
  const running=service.command({action:'order.preview',spec});
  await started;
  const status=await service.command({action:'sync.status'});
  assert.equal(status.active.kind,'order');
  const stopped=await service.command({action:'sync.stop'});
  assert.equal(stopped.still_running,true);
  release({shop_id:'100',online});
  await assert.rejects(running,{code:'CANCELLED'});
  assert.equal((await service.command({action:'session.release'})).idle,true);
});

test('daily original requires the same enterprise without pinning buyer but keeps account permissions, shop and preflight',async()=>{
  const {service,driver,orderPages,calls}=setup();
  const {binding}=await service.command({action:'order.preview',spec});
  const lookup={action:'order.lookup',spec:{...spec,binding},daily_original:true,identity_only:true};
  const query=driver.query;
  driver.query=async()=>({scope:{uid:account.expectedUid}});
  await assert.rejects(service.command(lookup),{code:'ACCOUNT_CHANGED'});
  driver.query=query;
  orderPages.importResult=async(page,input)=>{
    assert.equal(input.originalRead,true);
    return {online,internal:'802',shop,shop_id:'100',found:true,native_status:'已付款待审核'};
  };
  const found=await service.command(lookup);
  assert.equal(found.internal,'802');
  assert.deepEqual(found.binding,{warehouse,shop,shop_id:'100',coid:account.expectedCoid});
  orderPages.paymentDetail=async()=>({...found,shop_id:found.binding.shop_id,buyer_check:'mismatch',items:[{sku:'extra'}]});
  assert.equal((await service.command({...lookup,action:'order.payment_detail'})).items[0].sku,'extra');
  await assert.rejects(service.command({...lookup,spec:{...spec,binding:{...binding,uid:'987'}},action:'order.stage_import'}),{code:'ACCOUNT_CHANGED'});
  for(const change of [{shop_id:'101'},{shop:'不同店'},{online:online+'0'}]){
    orderPages.importResult=async()=>({...found,shop,shop_id:'100',...change});
    await assert.rejects(service.command(lookup),{code:'ACCOUNT_CHANGED'});
  }
  driver.query=async()=>({scope:{uid:'987'}});
  await assert.rejects(service.command(lookup),{code:'ACCOUNT_CHANGED'});
  assert.equal(calls.filter(([name])=>name==='submit').length,0);
});

test('daily leases permit other warehouse during a slow original but cannot share a submit permit',async()=>{
  const {service,data,orderPages,calls}=setup();
  const sd='山东仓';
  data.accounts[sd]={...account,id:'sd',warehouse:sd,expectedCoid:'124',binding:{userDataRoot:'/sd'}};
  data.accounts[warehouse].binding={userDataRoot:'/hb'};
  service.store.accounts=()=>Object.values(data.accounts);
  service.driver.query=async(page,a)=>({scope:{company:a.expectedCompany,coid:a.expectedCoid,uid:a.expectedUid}});
  const command=(wh,action,key=wh)=>({action:'order.'+action,daily_order_session:true,
    scoped:true,scope:[wh],lease_id:key,spec:{...spec,warehouse:wh}});
  let release,entered;
  const slow=new Promise(r=>{release=r;});
  const started=new Promise(r=>{entered=r;});
  orderPages.importResult=async()=>{entered();await slow;return {online,internal:'802',shop,shop_id:'100',found:true};};
  const job=service.command({...command(sd,'lookup'),identity_only:true});
  await started;
  try {
    await assert.rejects(service.command(command(sd,'preview','other')),{code:'BUSY'});
    const preview=await service.command(command(warehouse,'stage_import'));
    const send={...command(warehouse,'import'),online,warehouse,permit:preview.permit};
    await service.command(send);
    await assert.rejects(service.command(send),{code:'PREVIEW_CHANGED'});
    await assert.rejects(service.command({...command(sd,'preview'),scope:[warehouse]}),{code:'SESSION_CONFLICT'});
    assert.equal(calls.filter(([a])=>a==='submit').length,1);
  }finally{release();await job;}
});

test('employee turnover permits only a same-company same-shop new preview and probe, never an old permit',async()=>{
  const {service,calls,data,driver}=setup();
  const {binding}=await service.command({action:'order.preview',spec});
  const frozen={...spec,binding};
  const staged=await service.command({action:'order.stage_import',spec:frozen});
  const a=data.accounts[warehouse];
  a.expectedUid='71';a.bindingVersion++;
  driver.query=async()=>({scope:{company:a.expectedCompany,coid:a.expectedCoid,uid:a.expectedUid}});
  await assert.rejects(service.command({action:'order.import',warehouse,online,permit:staged.permit}),{code:'ACCOUNT_CHANGED'});
  await assert.rejects(service.command({action:'order.preview',spec:{...spec,allocated_coid:'9'}}),{code:'ACCOUNT_CHANGED'});
  for(const action of ['order.probe','order.preview']){
    assert.equal((await service.command({action,spec:frozen})).binding.uid,'71');
    for(const delta of [{coid:'9'},{coid:''},{shop_id:'999'},{warehouse:'山东仓'}])
      await assert.rejects(service.command({action,spec:{...spec,binding:{...binding,...delta}}}),{code:'ACCOUNT_CHANGED'});
  }
  await assert.rejects(service.command({action:'order.stage_import',spec:frozen}),{code:'ACCOUNT_CHANGED'});
  assert.equal(calls.filter(([name])=>name==='submit').length,0);
});
