import test from 'node:test';
import assert from 'node:assert/strict';
import {chromium} from 'playwright-core';
import {AoxiangUI} from '../src/aoxiang-ui.mjs';
import {downloadHost,exportCode,merchant,routeCollection,stores} from './replenishment-page.fixture.mjs';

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
    const f=await fixture(t,{kind,loginMethod:kind==='clean'?'GET':'POST'});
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

const completeTask=taskId=>({taskId,code:exportCode,taskStatus:'FINISHED',fileUrl:'https://'+downloadHost+'/export/'+taskId+'/original.xlsx'});

test('原生 POST 核验，历史弹窗跨页读原号，已读的完成记录可复用',{timeout:25000},async t=>{
  const history=['page1-a','page1-b','yiyuan-original','yanjiao-original'].map(completeTask);
  const f=await fixture(t,{history:()=>history});
  assert.equal((await f.ui.findTask('yiyuan-original',merchant)).taskId,'yiyuan-original');
  assert.equal((await f.ui.findTask('yanjiao-original',merchant)).taskId,'yanjiao-original');
  assert.equal(f.byKind('history').length,2);
  assert.equal((await f.ui.findTask('yiyuan-original',merchant,{refresh:true})).taskId,'yiyuan-original');
  assert.equal((await f.ui.findTask('page1-a',merchant,{refresh:true})).taskId,'page1-a');
  assert.deepEqual(f.byKind('history').map(({page,action})=>[page,action]),[[1,'open'],[2,'next'],[2,'refresh'],[2,'refresh'],[1,'first']]);
  assert.equal(f.byKind('document').length,1);
  assert.ok(f.byKind('login').every(event=>event.method==='POST'));
  assert.deepEqual(f.byKind('export'),[]);
  f.backend.loginAvailable=false;
  await assert.rejects(()=>f.ui.findTask('yiyuan-original',merchant),{code:'IDENTITY_CHECK_FAILED'});
  assert.equal(f.byKind('document').length,1);
  assert.equal(await f.ui.historyDialog().isVisible(),true);
  f.backend.loginAvailable=true;
  f.backend.merchant={...merchant,merchantCode:'OTHER'};
  await assert.rejects(()=>f.ui.findTask('yiyuan-original',merchant),{code:'WRONG_IDENTITY'});
  assert.equal(f.byKind('history').length,5);
});

test('29 个已完成原任务共用六页记录，沿原号逐个读取且不重复刷新历史',{timeout:45000},async t=>{
  const original=Array.from({length:29},(_,index)=>completeTask('task-'+(index+1)));
  const f=await fixture(t,{pageSize:5,history:()=>[...original].reverse()});
  for(const task of original)assert.equal((await f.ui.findTask(task.taskId,merchant)).fileUrl,task.fileUrl);
  assert.deepEqual(f.byKind('history').map(e=>e.page),[1,2,3,4,5,6]);
  assert.equal(f.byKind('document').length,1);
  assert.deepEqual(f.byKind('export'),[]);
});

test('核对原历史支持翱象数字任务号，查到后沿原号读取',{timeout:25000},async t=>{
  const scope={buyerWarehouseCodeList:[yiyuan.buyerWarehouseCode]};
  const original={...completeTask('12690001'),taskId:12690001,startTime:'2026-11-29 14:40:36',params:JSON.stringify(scope)};
  const history=[
    {...completeTask('12690004'),startTime:'2026-11-29 14:42:00'},
    {...completeTask('12690003'),startTime:'2026-11-29 14:41:12'},
    original,
    {...completeTask('12690000'),startTime:'2026-11-29 14:22:00',params:JSON.stringify(scope)},
  ];
  const f=await fixture(t,{history:()=>history});
  const result=await f.ui.originalExportHistory({code:exportCode,from:Date.parse('2026-11-29T06:40:35Z'),
    through:Date.parse('2026-11-29T06:41:05Z')},merchant);
  assert.deepEqual(result,[{taskId:'12690001',scope:{...scope,extraKeys:[]},startedAt:'2026-11-29T06:40:36.000Z'}]);
  assert.equal(String((await f.ui.findTask(result[0].taskId,merchant)).taskId),'12690001');
  assert.deepEqual(f.byKind('history').map(e=>e.page),[1,2]);
  assert.deepEqual(f.byKind('export'),[]);
});
