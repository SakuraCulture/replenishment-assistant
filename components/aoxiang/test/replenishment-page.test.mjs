import test from 'node:test';
import assert from 'node:assert/strict';
import {chromium} from 'playwright-core';
import {AoxiangUI} from '../src/aoxiang-ui.mjs';
import {exportCode,merchant,routeCollection,stores} from './replenishment-page.fixture.mjs';

const [yiyuan,yanjiao]=stores;
async function fixture(t,options){
  const browser=await chromium.launch({channel:'msedge',headless:true,args:['--host-resolver-rules=MAP * ~NOTFOUND']});
  t.after(()=>browser.close());
  const page=await browser.newPage();
  const result=await routeCollection(page,options);
  const ui=new AoxiangUI(page,{timeoutMs:2200});
  t.after(()=>ui.dispose());
  await ui.open(merchant);
  return {...result,backend:result,ui,page,query:({buyerWarehouseCode,displayName})=>ui.querySingle(buyerWarehouseCode,displayName,merchant),
    byKind:kind=>result.events.filter(event=>event.kind===kind)};
}

for(const [kind,expected] of [['clean',[[yiyuan],[yanjiao]]],['resetMissing',[[yiyuan],[yanjiao]]],
  ['stuckReset',[[yiyuan],[yanjiao]]],['wrongPayloadOnce',[[yiyuan],[yiyuan,yanjiao],[yanjiao]]]]){
  test('隔离 Edge，沂源切燕郊 '+kind,{timeout:25000},async t=>{
    const f=await fixture(t,{kind});
    assert.equal((await f.query(yiyuan)).warehouseCode,yiyuan.buyerWarehouseCode);
    assert.equal((await f.query(yanjiao)).warehouseCode,yanjiao.buyerWarehouseCode);
    assert.deepEqual(f.byKind('query').map(e=>e.storeCodes),expected.map(items=>items.map(store=>store.buyerWarehouseCode)));
    assert.equal(f.byKind('document').length,['clean','resetMissing'].includes(kind)?1:2);
    assert.deepEqual(f.byKind('export'),[]);
    assert.deepEqual(f.byKind('blocked'),[]);
  });
}
test('筛选范围连续错误只重新进入一次，并清掉上次查询凭据',{timeout:25000},async t=>{
  const f=await fixture(t,{kind:'wrongPayload'});
  await f.query(yiyuan);
  await assert.rejects(()=>f.query(yanjiao),error=>error.code==='QUERY_NOT_DISPATCHED'&&
    error.details.expectedStoreCode===yanjiao.buyerWarehouseCode&&error.details.retryFailure.actualStoreCodes.length===2);
  assert.equal(f.byKind('document').length,2);
  assert.equal(f.byKind('query').length,3);
  assert.equal(f.ui.lastQuery,null);
  assert.deepEqual(f.byKind('export'),[]);
});

test('历史弹窗保留当前页，跨页按原号定位，当前页刷新及切回首页均不刷整页',{timeout:25000},async t=>{
  const history=['page1-a','page1-b','yiyuan-original','yanjiao-original'].map(taskId=>({taskId,code:exportCode,taskStatus:'FINISHED'}));
  const f=await fixture(t,{history:()=>history});
  for(const taskId of ['yiyuan-original','yanjiao-original','page1-a'])
    assert.equal((await f.ui.findTask(taskId,merchant)).taskId,taskId);
  assert.deepEqual(f.byKind('history').map(({page,action})=>[page,action]),[[1,'open'],[2,'next'],[2,'refresh'],[2,'refresh'],[1,'first']]);
  assert.equal(f.byKind('document').length,1);
  assert.deepEqual(f.byKind('export'),[]);
  f.backend.merchant={...merchant,merchantCode:'OTHER'};
  await assert.rejects(()=>f.ui.findTask('yiyuan-original',merchant),{code:'WRONG_IDENTITY'});
  assert.equal(f.byKind('history').length,5);
});
