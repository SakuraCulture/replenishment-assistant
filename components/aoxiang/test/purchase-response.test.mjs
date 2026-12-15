import test from 'node:test';
import assert from 'node:assert/strict';
import {purchaseBody,readAfterAction} from '../src/purchase-response.mjs';
import {readPurchaseDetailPage} from '../src/purchase-detail-proof.mjs';
import {setTimeout as delay} from 'node:timers/promises';

test('浏览器翻页前缓存，两个观察者只读一次正文',async()=>{
  let sent,reads=0,retired=false;
  const raw={status:()=>200,text:async()=>{
    reads++;
    if(retired)throw Error('Network.getResponseBody: No resource with given identifier found');
    return '{"success":true,"data":[{"id":"yt"}]}';
  }};
  const page={waitForRequest:()=>new Promise(resolve=>{sent=resolve;})};
  const result=await readAfterAction({page,timeoutMs:500},'query','采购历史',async()=>{
    sent({response:async()=>raw});await delay(5);retired=true;
  });
  assert.equal(result.j.data[0].id,'yt');
  await purchaseBody(raw,'回执');
  assert.equal(reads,1);
});
test('页面已失效时还原读取阶段，不能伪造空结果',async()=>{
  const error=new Error('response.text: Protocol error (Network.getResponseBody): No resource with given identifier found');
  await assert.rejects(()=>purchaseBody({text:async()=>{throw error;}},'采购列表'),
    e=>e.code==='PURCHASE_RESPONSE_LOST'&&e.details.stage==='采购列表'&&e.details.cause==='Network.getResponseBody');
});
test('详情缺主单时也等明细监听收尾，一次导航，两处等待均有上限',async()=>{
  const identity={accountId:'a',merchantCode:'b'};
  let calls=0,opens=0,settled=false;
  const page={url:()=>'',goto:async()=>{opens++;},waitForResponse:async(_,options)=>{
    assert.ok(options.timeout<=6000);
    if(++calls===2){await delay(10);settled=true;}
    throw Object.assign(new Error('timed out'),{name:'TimeoutError'});
  }};
  await assert.rejects(()=>readPurchaseDetailPage({page,identity,activate:async()=>{},timeoutMs:30000},
    {orderId:'PO209901010000000001',orderType:'3',identity,expectedRows:193}),{name:'TimeoutError'});
  assert.equal(settled,true);assert.equal(opens,1);
});
