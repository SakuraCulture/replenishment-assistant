import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {CatalogService} from '../src/service.mjs';
import {CatalogError,sha,check} from '../src/common.mjs';
import {nativeTaskId,nativeFileUrl} from '../src/product-export.mjs';

const warehouses=['山东仓','河北仓'];
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function fixture(t){
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'catalog-service-')),counts={exports:[],recovers:[],queries:[]},failure={};let number=100;
  const scope=a=>({company:a.expectedCompany,coid:a.expectedCoid,uid:a.expectedUid,expectedRows:1,statuses:['启用','备用','禁用']});
  const download=async(o,recordId)=>{await fs.mkdir(o.output,{recursive:true});const file=path.join(o.output,'source.xlsx');const bytes=Buffer.from('synthetic offline file');await fs.writeFile(file,bytes);return {file,recordId:String(recordId),sha256:sha(bytes),nativePath:'https://jstzbstatic.erp321.com/export/abc.xlsx'};};
  const driver={
    page:async a=>{if(failure[a.warehouse]==='login')throw new CatalogError('LOGIN_REQUIRED','login');return a;},
    query:async(p,a)=>{counts.queries.push(a.warehouse);return {scope:scope(a),frame:{}};},
    export:async(p,o)=>{counts.exports.push(p.warehouse);const n={scope:scope(p),submissions:1,stage:'SUBMITTING'};await o.onManifest(n);
      if(failure[p.warehouse]==='unknown')throw Error('lost response');
      n.nativeTaskRef=String(++number);n.stage='ACCEPTED';await o.onManifest(n);
      if(failure[p.warehouse]==='download')throw Error('download failed');
      Object.assign(n,await download(o,n.nativeTaskRef),{stage:'DOWNLOADED'});await o.onManifest(n);return n;
    },
    recover:async(p,o)=>{counts.recovers.push([p.warehouse,o.recordId]);return download(o,o.recordId);},
    validate:async(file,o)=>{check(o.signal);const candidate=path.join(o.output,'candidate.json');const body=Buffer.from('{}');await fs.writeFile(candidate,body);return {status:'VALIDATED',source_sha256:sha(await fs.readFile(file)),warehouse:o.warehouse,candidate,candidate_sha256:sha(body),rows:1};},
    close:async()=>{},
  };
  const service=await CatalogService.open({stateRoot:root,driver});
  await service.store.write(d=>{d.accounts=Object.fromEntries(warehouses.map((w,i)=>[w,{id:i?'hb':'sd',warehouse:w,expectedCompany:'company'+i,expectedCoid:String(i+1),expectedUid:'99',enabled:true,mappingVerified:true,bindingVersion:1,binding:{profile:'test'+i,userDataRoot:path.join(root,'profile'+i)}}]));});
  t.after(async()=>{await service.close();await fs.rm(root,{recursive:true,force:true});});return {service,counts,failure,root};
}
const request=(operation='operation_1',order=warehouses)=>({action:'sync.start',operation_id:operation,purpose:'default_catalog',items:order.map(warehouse=>({warehouse,expected_catalog_digest:null}))});
const allocation=(operation,warehouse)=>({...request(operation,[warehouse]),allocation_preview:true,independent_observation:true});

// Use the independent full-archive path used by the desktop allocation preview.
async function archiveFixture(t){
  const f=await fixture(t),s=f.service,validate=s.driver.validate;
  s.driver.exportArchive=s.driver.export;
  s.driver.recoverArchive=s.driver.recover;
  s.driver.validate=async(...args)=>({...await validate(...args),source_format:'jst_full_archive',raw_rows:1});
  return f;
}
async function adopt(s,batch,warehouse){
  const item=batch.items.find(i=>i.account.warehouse===warehouse);
  await s.command({action:'sync.acknowledge_adoption',batch_id:batch.id,item_id:item.id,
    receipt:{warehouse,source_sha256:item.receipt.source_sha256,purpose:batch.purpose}});
}

test('allocation skips an old failed warehouse export after a newer adoption, even after retrying the old record',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[sd,hb]=warehouses;
  failure[hb]='download';
  const old=await finish(s,(await s.command(request('old_mixed_pair'))).batch_id);
  delete failure[hb];
  const refresh={...request('manual_refresh',[hb]),independent_observation:true};
  const newer=await finish(s,(await s.command(refresh)).batch_id);
  await adopt(s,newer,hb);
  // A retry updates the old item's timestamp without making its observation newer.
  await s.patch(old.id,old.items[1].id,{error:{code:'TASK_PENDING'}});
  const previous=s.store.batch(old.id);
  const command=allocation('today_preview',hb);
  const fresh=await s.command(command);
  assert.notEqual(fresh.batch_id,old.id);
  assert.ok((await finish(s,fresh.batch_id)).items[0].receipt);
  assert.equal((await s.command(command)).batch_id,fresh.batch_id);
  assert.deepEqual(s.store.batch(old.id),previous);
  assert.deepEqual(counts.exports,[sd,hb,hb,hb]);
  assert.deepEqual(counts.recovers,[]);
  // The other warehouse still owns its original, unacknowledged receipt.
  const other=await s.command(allocation('preview_other',sd));
  assert.equal(other.batch_id,old.id);
  await finish(s,other.batch_id);
  assert.deepEqual(s.store.batch(old.id).items[1],previous.items[1]);
  await s.command({action:'sync.resume',batch_id:old.id,item_ids:[old.items[1].id]});
  await finish(s,old.id);
  assert.deepEqual(counts.recovers,[[hb,old.items[1].native.nativeTaskRef]]);
});

test('a changed warehouse catalog starts a new preview and a second interruption resumes only that preview',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[,hb]=warehouses;
  failure[hb]='download';
  const original=allocation('before_catalog_change',hb);
  original.items[0].expected_catalog_digest=sha('before');
  const old=await finish(s,(await s.command(original)).batch_id);
  const next=allocation('after_catalog_change',hb);
  next.items[0].expected_catalog_digest=sha('published since by another workflow');
  const fresh=await finish(s,(await s.command(next)).batch_id);
  assert.notEqual(fresh.id,old.id);
  delete failure[hb];
  const resumed=await s.command({...next,operation_id:'retry_fresh_preview'});
  assert.equal(resumed.batch_id,fresh.id);
  assert.ok((await finish(s,resumed.batch_id)).items[0].receipt);
  assert.deepEqual(counts.exports,[hb,hb]);
  assert.deepEqual(counts.recovers,[[hb,fresh.items[0].native.nativeTaskRef]]);
  assert.deepEqual(s.store.batch(old.id),old);
});

test('an unknown submission remains protected even across a new catalog publication',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[sd]=warehouses;
  failure[sd]='unknown';
  const old=await finish(s,(await s.command(allocation('unknown_export',sd))).batch_id);
  delete failure[sd];
  const newer=await finish(s,(await s.command({...request('independent_sync',[sd]),independent_observation:true})).batch_id);
  await adopt(s,newer,sd);
  const next=allocation('next_preview',sd);
  next.items[0].expected_catalog_digest=sha('new');
  await assert.rejects(s.command(next),e=>e.code==='SUBMISSION_UNKNOWN'&&e.message.includes(old.id));
  assert.deepEqual(counts.exports,[sd,sd]);
});

test('a validated file can finish a missing host acknowledgement without re-exporting',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd]=warehouses;
  const first=await finish(s,(await s.command(allocation('host_published',sd))).batch_id);
  const next=allocation('missing_host_ack',sd);
  next.items[0].expected_catalog_digest=sha('published');
  const resumed=await s.command(next);
  assert.equal(resumed.batch_id,first.id);
  const recovered=await finish(s,resumed.batch_id);
  assert.deepEqual(recovered.items[0].receipt,first.items[0].receipt);
  assert.deepEqual(counts.exports,[sd]);
});

test('two unfinished observations on the same basis still require an explicit choice',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[,hb]=warehouses;
  failure[hb]='download';
  for(const id of ['first_pending','second_pending']){
    const started=await s.command({...request(id,[hb]),independent_observation:true});
    await finish(s,started.batch_id);
  }
  await assert.rejects(s.command(allocation('preview_ambiguous',hb)),{code:'PENDING_TASK'});
  assert.deepEqual(counts.exports,[hb,hb]);
  assert.deepEqual(counts.recovers,[]);
});

test('allocation preview resumes exactly one warehouse of an older accepted export',async t=>{
  const {service:s,counts,failure}=await fixture(t);
  const [sd,hb]=warehouses;
  failure[sd]='download';
  const {batch_id}=await s.command(request('legacy_warehouse_pair'));
  const first=await finish(s,batch_id);
  const nativeId=first.items[0].native.nativeTaskRef;
  assert.ok(nativeId);
  delete failure[sd];
  const resumed=await s.command(allocation('next_allocation_preview',sd));
  assert.deepEqual(resumed,{batch_id,resumed:true,native_task_ref:nativeId});
  const result=await finish(s,batch_id);
  assert.ok(result.items[0].receipt);
  assert.deepEqual(result.items[1],first.items[1]);
  assert.deepEqual(counts.exports,[sd,hb]);
  assert.deepEqual(counts.recovers,[[sd,nativeId]]);
});

test('allocation preview retries a definite pre-submit failure on its original batch',async t=>{
  const {service:s,counts,failure}=await fixture(t);
  const [wh]=warehouses;
  failure[wh]='login';
  const {batch_id}=await s.command(allocation('allocate_before_submit',wh));
  assert.equal((await finish(s,batch_id)).items[0].native,null);
  assert.deepEqual(counts.exports,[]);
  delete failure[wh];
  const resumed=await s.command(allocation('allocate_after_login',wh));
  assert.equal(resumed.batch_id,batch_id);
  assert.equal(resumed.resumed,true);
  assert.ok((await finish(s,batch_id)).items[0].receipt);
  assert.deepEqual(counts.exports,[wh]);
});

test('allocation preview holds unknown receipt while the other warehouse can export',async t=>{
  const {service:s,counts,failure}=await fixture(t);
  const [sd,hb]=warehouses;
  failure[sd]='unknown';
  const {batch_id}=await s.command(allocation('allocate_unknown',sd));
  assert.equal((await finish(s,batch_id)).items[0].stage,'SUBMISSION_UNKNOWN');
  await assert.rejects(s.command(allocation('retry_unknown',sd)),e=>e.code==='SUBMISSION_UNKNOWN'&&e.message.includes(batch_id));
  const other=await s.command(allocation('allocate_other_warehouse',hb));
  assert.ok((await finish(s,other.batch_id)).items[0].receipt);
  assert.deepEqual(counts.exports,[sd,hb]);
  assert.deepEqual(counts.recovers,[]);
});

test('allocation retries only a confirmed unsent item in the original batch',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd]=warehouses;
  const query=s.driver.query;let tries=0;
  s.driver.query=async(p,a)=>{if(++tries===1)throw new CatalogError('HOST_TIMEOUT','test');return query(p,a);};
  const batch=await finish(s,(await s.command(allocation('host_retry',sd))).batch_id);
  const id=batch.items[0].id;
  const cmd={action:'sync.retry_unsubmitted',allocation_preview:true,batch_id:batch.id,item_ids:[id]};
  assert.equal(batch.items[0].stage,'QUEUED');assert.equal(counts.exports.length,0);
  await s.patch(batch.id,id,{stage:'SUBMISSION_UNKNOWN'});
  await assert.rejects(s.command(cmd),{code:'SUBMISSION_UNKNOWN'});
  await s.patch(batch.id,id,{stage:'QUEUED',native:{stage:'INTENT_RECORDED'}});
  await assert.rejects(s.command(cmd),{code:'SUBMISSION_UNKNOWN'});
  assert.equal(counts.exports.length,0);
  await s.patch(batch.id,id,{native:null});
  const reply=await s.command(cmd);assert.equal(reply.batch_id,batch.id);
  assert.equal((await finish(s,batch.id)).state,'FILES_READY');
  await assert.rejects(s.command(cmd),{code:'SUBMISSION_UNKNOWN'});
  assert.equal(tries,2);assert.deepEqual(counts.exports,[sd]);
});
test('allocation uses the original job and only reopens the affected warehouse',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd,hb]=warehouses;
  const reset=[],query=s.driver.query;let tries=0;
  s.driver.disconnect=async a=>reset.push(a.warehouse);
  s.driver.query=async(p,a)=>{
    if(a.warehouse===sd&&++tries<=2)throw new CatalogError('CONTROL_NOT_READY','page');
    return query(p,a);
  };
  const first=await finish(s,(await s.command(allocation('clean_hb',hb))).batch_id);
  const batch=await finish(s,(await s.command(allocation('recover_sd',sd))).batch_id);
  assert.equal(batch.state,'FILES_READY');
  assert.deepEqual(reset,[sd]);assert.equal(tries,3);
  assert.deepEqual(batch.items[0].recovery.map(e=>[e.action,e.warehouse,e.code]),
    [['reenter',sd,'CONTROL_NOT_READY'],['reconnect',sd,'CONTROL_NOT_READY']]);
  assert.equal(first.items[0].recovery,undefined);
  assert.deepEqual(counts.exports,[hb,sd]);
});
test('allocation retries a read timeout once and never sends an unverified export',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd]=warehouses;
  let tries=0;
  s.driver.query=async()=>{tries++;throw new CatalogError('QUERY_TIMEOUT','test');};
  const batch=await finish(s,(await s.command(allocation('timeout_sd',sd))).batch_id);
  assert.equal(tries,2);assert.equal(counts.exports.length,0);
  assert.equal(batch.items[0].failurePhase,'QUERYING');
  assert.deepEqual(batch.items[0].recovery.map(e=>e.action),['reenter']);
});
test('allocation only recovers the native task after a broken connection',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd]=warehouses;
  const reset=[];
  s.driver.disconnect=async a=>reset.push(a.warehouse);
  s.driver.exportArchive=async(p,o)=>{
    counts.exports.push(p.warehouse);
    await o.onManifest({stage:'ACCEPTED',submissions:1,nativeTaskRef:'9911',scope:{coid:p.expectedCoid,uid:p.expectedUid,expectedRows:1}});
    throw new CatalogError('JST_CONNECTION_LOST','disconnected');
  };
  const batch=await finish(s,(await s.command(allocation('connection_sd',sd))).batch_id);
  assert.equal(batch.state,'FILES_READY');
  assert.deepEqual(reset,[sd]);assert.deepEqual(counts.exports,[sd]);assert.deepEqual(counts.recovers,[[sd,'9911']]);
  await assert.rejects(s.command({action:'sync.retry_unsubmitted',batch_id:batch.id,item_ids:[batch.items[0].id]}),
    {code:'SUBMISSION_UNKNOWN'});
});
test('allocation never re-enters a dispatch of unknown outcome and never crosses accounts',async t=>{
  const {service:s,counts}=await archiveFixture(t),[sd,hb]=warehouses;
  const reset=[];
  s.driver.disconnect=async a=>reset.push(a.warehouse);
  s.driver.exportArchive=async(p,o)=>{
    counts.exports.push(p.warehouse);
    await o.onManifest({stage:'SUBMITTING',submissions:1});
    throw new CatalogError('JST_CONNECTION_LOST','disconnected');
  };
  const batch=await finish(s,(await s.command(allocation('ambiguous_sd',sd))).batch_id);
  assert.equal(batch.items[0].stage,'SUBMISSION_UNKNOWN');
  await assert.rejects(s.command(allocation('again_sd',sd)),{code:'SUBMISSION_UNKNOWN'});
  s.driver.query=async()=>{throw new CatalogError('WRONG_ACCOUNT','wrong account');};
  const other=await finish(s,(await s.command(allocation('wrong_hb',hb))).batch_id);
  assert.equal(other.items[0].error.code,'WRONG_ACCOUNT');
  assert.deepEqual(reset,[]);assert.deepEqual(counts.exports,[sd]);
});
test('scheduled pair reopens the failing page first, then resets only its warehouse',async t=>{
  const {service:s,counts}=await fixture(t);
  const reset=[],query=s.driver.query;let misses=0;
  s.driver.disconnect=async a=>reset.push(a.warehouse);
  s.driver.query=async(p,a)=>{
    if(a.warehouse===warehouses[0]&&misses++<2)throw new CatalogError('CONTROL_NOT_READY','未找到商品控件');
    return query(p,a);
  };
  const r={...request(),scoped:true,lease_id:'scheduled',scope:warehouses,purpose:'scheduled_replenishment'};
  const {batch_id}=await s.command(r);
  const batch=await finish(s,batch_id);
  assert.equal(batch.state,'FILES_READY');
  assert.deepEqual(reset,[warehouses[0]]);
  assert.deepEqual(batch.items[0].recovery.map(e=>e.action),['reenter','reconnect']);
  assert.equal(batch.items[1].recovery,undefined);
  assert.deepEqual(counts.exports.sort(),[...warehouses].sort());
});
test('accepted export loses connection and recovers only its original receipt',async t=>{
  const {service:s,counts}=await fixture(t);
  const reset=[],sent=s.driver.export;
  s.driver.disconnect=async a=>reset.push(a.warehouse);
  s.driver.export=async(p,o)=>{
    if(p.warehouse===warehouses[1])return sent(p,o);
    counts.exports.push(p.warehouse);
    await o.onManifest({stage:'ACCEPTED',submissions:1,nativeTaskRef:'7878',scope:{coid:p.expectedCoid,uid:p.expectedUid,expectedRows:1}});
    throw Error('Target page, context or browser has been closed');
  };
  const r={...request(),purpose:'scheduled_replenishment'};
  const {batch_id}=await s.command(r),batch=await finish(s,batch_id);
  assert.equal(batch.state,'FILES_READY');
  assert.deepEqual(reset,[warehouses[0]]);
  assert.deepEqual(counts.recovers,[[warehouses[0],'7878']]);
  assert.deepEqual(counts.exports,warehouses);
  assert.equal((await s.command(r)).batch_id,batch_id);
});
test('scheduled browser failure after dispatch without receipt stays unknown',async t=>{
  const {service:s}=await fixture(t);let submits=0,resets=0;
  s.driver.disconnect=async()=>{resets++;};
  s.driver.export=async(_,o)=>{
    submits++;
    await o.onManifest({stage:'SUBMITTING',submissions:1});
    throw Error('Target page, context or browser has been closed');
  };
  const {batch_id}=await s.command({...request('scheduled_unknown',[warehouses[0]]),purpose:'scheduled_replenishment'});
  const [item]=(await finish(s,batch_id)).items;
  assert.equal(item.stage,'SUBMISSION_UNKNOWN');
  await s.command({action:'sync.resume',batch_id,item_ids:[item.id]});
  await finish(s,batch_id);
  assert.equal(submits,1);assert.equal(resets,0);
});
test('shared enterprise with two operators cannot claim two default warehouse inventories',async t=>{
  const {service:s,counts}=await fixture(t);
  s.driver.exportArchive=s.driver.export;
  await s.store.write(d=>{
    d.accounts['河北仓'].expectedCoid=d.accounts['山东仓'].expectedCoid;
    d.accounts['河北仓'].expectedUid='198';
  });
  const {batch_id}=await s.command(request('same_company_1'));
  const batch=await finish(s,batch_id);
  assert.deepEqual(counts.exports,[]);
  assert.ok(batch.items.every(i=>i.error.code==='REPORT_SCOPE'&&!i.native&&!i.receipt));
});
test('scheduled catalogs have separate adoption scope and durable replay',async t=>{
  const {service:s,counts}=await fixture(t),r={...request('scheduled_1'),purpose:'scheduled_replenishment'};
  const x=await s.command(r);const b=await finish(s,x.batch_id);
  assert.equal(b.purpose,'scheduled_replenishment');assert.deepEqual(counts.exports,warehouses);
  const i=b.items[0];await s.command({action:'sync.acknowledge_adoption',batch_id:b.id,item_id:i.id,receipt:{warehouse:i.account.warehouse,source_sha256:i.receipt.source_sha256,purpose:r.purpose,run_id:'local_run'}});
  assert.equal((await s.command(r)).batch_id,b.id);assert.equal(counts.exports.length,2);
});
test('stockout analysis owns native receipts and cannot replay as default catalog',async t=>{
  const {service:s,counts}=await fixture(t),r={...request('analysis_1'),purpose:'stockout_analysis'};
  const x=await s.command(r),b=await finish(s,x.batch_id);
  assert.equal(b.purpose,'stockout_analysis');assert.deepEqual(counts.exports,warehouses);
  for(const i of b.items)await s.command({action:'sync.acknowledge_adoption',batch_id:b.id,item_id:i.id,
    receipt:{warehouse:i.account.warehouse,source_sha256:i.receipt.source_sha256,purpose:'stockout_analysis',run_id:'analysis_run'}});
  assert.equal((await s.command(r)).batch_id,b.id);
  await assert.rejects(s.command({...r,purpose:'default_catalog'}),/不同范围/);
  assert.equal(counts.exports.length,2);
});
async function finish(s,bid){
  const until=Date.now()+4000;
  while(s.status(bid).running){
    for(const i of s.store.batch(bid).items)if(i.stage==='WAIT_HOST'&&!i.observation)
      await s.command({action:'sync.provide_observation',batch_id:bid,item_id:i.id,token:i.observationRequest,observation:{state:null,included:[]}});
    if(Date.now()>until)throw Error('test worker timeout');await sleep(5);
  }
  return s.store.batch(bid);
}
test('same driver handles both accounts in user order and repeated intent never resubmits',async t=>{
  const {service:s,counts}=await fixture(t),r=request('operation_1',[...warehouses].reverse());
  const x=await s.command(r),duplicate=await s.command(r);assert.equal(duplicate.batch_id,x.batch_id);
  const b=await finish(s,x.batch_id);assert.deepEqual(counts.exports,[...warehouses].reverse());assert.ok(b.items.every(i=>i.stage==='READY_TO_ADOPT'));
  await assert.rejects(s.command({...r,purpose:'allocation_baseline'}),/不同范围/);
  const again=await s.command(r);assert.equal(again.batch_id,b.id);assert.equal(counts.exports.length,2);
});
test('separate verified warehouse scopes can overlap and only release their own work',async t=>{
  const {service:s,counts}=await fixture(t),[sd,hb]=warehouses;
  const scoped=(w,lease_id)=>({scoped:true,scope:[w],lease_id});
  const one=await s.command({...request('scope_sd_1',[sd]),...scoped(sd,'sd')});
  await assert.rejects(s.command({...request('scope_sd_2',[sd]),...scoped(sd,'sd-other')}),{code:'BUSY'});
  await s.store.write(d=>{d.accounts[hb].binding.userDataRoot=d.accounts[sd].binding.userDataRoot;});
  await assert.rejects(s.command({...request('scope_hb_1',[hb]),...scoped(hb,'hb')}),{code:'ACCOUNT_ISOLATION'});
  await s.store.write(d=>{d.accounts[hb].binding.userDataRoot+='-independent';});
  const two=await s.command({...request('scope_hb_1',[hb]),...scoped(hb,'hb')});
  assert.ok(s.status(one.batch_id).running&&s.status(two.batch_id).running);
  await assert.rejects(s.command({action:'sync.resume',batch_id:two.batch_id,...scoped(sd,'sd')}),{code:'BUSY'});
  assert.deepEqual(await s.command({action:'session.release',...scoped(sd,'sd')}),{idle:false});
  const b=await finish(s,two.batch_id);await finish(s,one.batch_id);
  assert.equal(b.items[0].stage,'READY_TO_ADOPT');assert.deepEqual(counts.exports,[hb]);
});
test('a retained original does not hold the other independent catalog slot',async t=>{
  const {service:s,counts}=await fixture(t),[sd,hb]=warehouses;
  const scoped=(w,lease_id)=>({scoped:true,scope:[w],lease_id});
  const read={...scoped(sd,'sd-reader'),action:'order.payment_detail',retained_only:true,spec:{warehouse:sd}};
  const waiting=Promise.withResolvers(),entered=Promise.withResolvers();
  s.orders.run=async (action,input,a,signal)=>{
    assert.equal(action,'payment_detail');assert.equal(a.warehouse,sd);
    entered.resolve(signal);await waiting.promise;return {online:'original-1'};
  };
  assert.equal((await s.command({action:'capabilities'})).background_payment_slot,true);
  await assert.rejects(s.command({...read,scope:[hb]}),{code:'SESSION_CONFLICT'});
  await assert.rejects(s.command({...read,action:'order.import'}),{code:'SESSION_CONFLICT'});
  await assert.rejects(s.command({...read,action:'session.reset',warehouse:hb}),{code:'SESSION_CONFLICT'});
  const original=s.command(read);
  const timer=setTimeout(()=>waiting.resolve(),4000);
  try{
    const signal=await entered.promise;
    await assert.rejects(s.command({...request('same_sd_1',[sd]),...scoped(sd,'scheduled-sd')}),{code:'BUSY'});
    await assert.rejects(s.command({...scoped(sd,'reset-sd'),action:'session.reset',warehouse:sd}),{code:'BUSY'});
    await assert.rejects(s.command({...read,...scoped(hb,'hb-reader'),spec:{warehouse:hb}}),{code:'BUSY'});
    await s.store.write(d=>{d.accounts[hb].binding.userDataRoot=d.accounts[sd].binding.userDataRoot;});
    await assert.rejects(s.command({...request('shared_hb_1',[hb]),...scoped(hb,'hb')}),{code:'ACCOUNT_ISOLATION'});
    await s.store.write(d=>{d.accounts[hb].binding.userDataRoot+='-independent';});
    const selected=await s.command({...request('independent_hb_1',[hb]),...scoped(hb,'hb')});
    await finish(s,selected.batch_id);
    assert.deepEqual(counts.exports,[hb]);
    assert.deepEqual(await s.command({action:'session.release',...scoped(hb,'hb')}),{idle:true});
    assert.equal(signal.aborted,false);assert.equal(s.ordersActive.owner,'sd-reader');
  }finally{
    clearTimeout(timer);waiting.resolve();
  }
  assert.deepEqual(await original,{online:'original-1'});
  const second=await s.command({...request('same_sd_1',[sd]),...scoped(sd,'scheduled-sd')});
  await finish(s,second.batch_id);assert.deepEqual(counts.exports,[hb,sd]);
});

test('a retained read must not share an active catalog warehouse',async t=>{
  const {service:s}=await fixture(t),[sd,hb]=warehouses;
  const batch=await s.command({...request('sd_first_1',[sd]),scoped:true,scope:[sd],lease_id:'scheduled-sd'});
  const read={scoped:true,scope:[sd],lease_id:'late-reader',action:'order.payment_detail',spec:{warehouse:sd}};
  s.orders.run=async (action,input,a)=>({wh:a.warehouse});
  await assert.rejects(s.command(read),{code:'BUSY'});
  assert.deepEqual(await s.command({...read,scope:[hb],spec:{warehouse:hb}}),{wh:hb});
  assert.ok(s.status(batch.batch_id).running);
  await finish(s,batch.batch_id);
});

test('login required only pauses one account; resume does not export successful account again',async t=>{
  const {service:s,counts,failure}=await fixture(t);failure['山东仓']='login';const {batch_id}=await s.command(request());let b=await finish(s,batch_id);
  assert.equal(b.items[0].connection_state,'LOGIN_REQUIRED');assert.equal(b.items[1].stage,'READY_TO_ADOPT');
  delete failure['山东仓'];await s.command({action:'sync.resume',batch_id,item_ids:[b.items[0].id]});b=await finish(s,batch_id);
  assert.deepEqual(counts.exports,['河北仓','山东仓']);assert.ok(b.items.every(i=>i.receipt));
});
test('accepted download failure resumes the original task number',async t=>{
  const {service:s,counts,failure}=await fixture(t);failure['山东仓']='download';const {batch_id}=await s.command(request());let b=await finish(s,batch_id);const id=b.items[0].native.nativeTaskRef;
  delete failure['山东仓'];await s.command({action:'sync.resume',batch_id,item_ids:[b.items[0].id]});b=await finish(s,batch_id);
  assert.deepEqual(counts.exports,warehouses);assert.deepEqual(counts.recovers,[['山东仓',id]]);assert.equal(b.items[0].native.nativeTaskRef,id);
});
test('legacy accepted task with zero submission counter still blocks a new export',async t=>{
  const {service:s,counts,failure}=await fixture(t);failure['山东仓']='download';
  const {batch_id}=await s.command(request('legacy_1',['山东仓']));let b=await finish(s,batch_id);
  await s.store.write(d=>{d.batches[batch_id].items[0].native.submissions=0;});
  await assert.rejects(s.command(request('legacy_2',['山东仓'])),/未决/);
  delete failure['山东仓'];await s.command({action:'sync.resume',batch_id});b=await finish(s,batch_id);
  assert.deepEqual(counts.exports,['山东仓']);assert.equal(counts.recovers.length,1);assert.ok(b.items[0].receipt);
});
test('unknown acceptance blocks new intent and resume; other account still completes',async t=>{
  const {service:s,counts,failure}=await fixture(t);failure['山东仓']='unknown';const {batch_id}=await s.command(request());let b=await finish(s,batch_id);
  assert.equal(b.items[0].stage,'SUBMISSION_UNKNOWN');assert.ok(b.items[1].receipt);
  await assert.rejects(s.command(request('operation_2')),/未决/);
  await s.command({action:'sync.resume',batch_id,item_ids:[b.items[0].id]});b=await finish(s,batch_id);assert.deepEqual(counts.exports,warehouses);assert.equal(b.items[0].error.code,'SUBMISSION_UNKNOWN');
});
test('stop responds while work waits, starts no additional accounts, later resume works',async t=>{
  const {service:s,counts}=await fixture(t);const {batch_id}=await s.command(request());await sleep(20);
  const start=Date.now();const stopped=await s.command({action:'sync.stop',batch_id});assert.equal(stopped.stop_requested,true);assert.ok(Date.now()-start<100);
  await finish(s,batch_id);assert.equal(counts.exports.length,0);
  await s.command({action:'sync.resume',batch_id});await finish(s,batch_id);assert.deepEqual(counts.exports,warehouses);
});
test('observation token and adopted hash cannot target another item',async t=>{
  const {service:s}=await fixture(t);const {batch_id}=await s.command(request());await sleep(20);let b=s.store.batch(batch_id);
  await assert.rejects(s.command({action:'sync.provide_observation',batch_id,item_id:b.items[0].id,token:'stale',observation:{}}),/已变化/);
  b=await finish(s,batch_id);await assert.rejects(s.command({action:'sync.acknowledge_adoption',batch_id,item_id:b.items[0].id,receipt:{warehouse:'河北仓',source_sha256:b.items[0].receipt.source_sha256}}),/不符/);
});
test('concurrent starts cannot launch two browser workers',async t=>{
  const {service:s,counts}=await fixture(t);const r=await Promise.allSettled([s.command(request()),s.command(request('operation_2'))]);
  assert.equal(r.filter(x=>x.status==='fulfilled').length,1);await finish(s,r[0].value.batch_id);assert.equal(counts.exports.length,2);
});
test('task IDs and download paths are strict; URLs with secrets are not task IDs',()=>{
  assert.equal(nativeTaskId({taskId:123}), '123');assert.throws(()=>nativeTaskId({id:1,taskId:2}));assert.throws(()=>nativeTaskId('https://example.test/file'));
  assert.equal(nativeFileUrl('https://jstzbstatic.erp321.com/export/abc.xlsx').pathname,'/export/abc.xlsx');
  assert.throws(()=>nativeFileUrl('https://evil.test/export/abc.xlsx'));assert.throws(()=>nativeFileUrl('http://jstzbstatic.erp321.com/export/abc.xlsx'));
});

test('both allocation routes preserve purpose, original id and one shared recovery limit',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[sd,hb]=warehouses;
  const direct={...allocation('one_click_1',sd),purpose:'allocation_baseline'};
  const query=s.driver.query;let tries=0;
  s.driver.query=async(p,a)=>{
    if(a.warehouse===sd&&++tries===1)throw new CatalogError('JST_CONNECTION_LOST','dropped');
    return query(p,a);
  };
  s.driver.disconnect=async a=>assert.equal(a.warehouse,sd);
  failure[sd]='download';
  const first=await finish(s,(await s.command(direct)).batch_id);
  assert.deepEqual(first.items[0].recovery.map(x=>x.action),['reconnect']);
  const original=first.items[0].native.nativeTaskRef;
  await assert.rejects(s.command(allocation('normal_1',sd)),{code:'PENDING_TASK'});
  const resume={action:'sync.resume',allocation_preview:true,purpose:direct.purpose,
    item_ids:[first.items[0].id],batch_id:first.id,recover_only:true,native_task_ref:original};
  await assert.rejects(s.command({...resume,native_task_ref:'999'}),{code:'REPORT_SCOPE'});
  await assert.rejects(s.command({...resume,purpose:'default_catalog'}),{code:'REPORT_SCOPE'});
  s.driver.query=async()=>{throw new CatalogError('CONTROL_NOT_READY','no reentry');};
  const limited=await finish(s,(await s.command({...resume,recovery_remaining:0})).batch_id);
  assert.equal(limited.items[0].recovery.length,1);
  s.driver.query=query;delete failure[sd];
  const completed=await finish(s,(await s.command(resume)).batch_id);
  assert.ok(completed.items[0].receipt);
  assert.deepEqual(counts.recovers,[[sd,original]]);
  assert.deepEqual(counts.exports,[sd]);
  failure[hb]='unknown';
  const unknown=await finish(s,(await s.command({...allocation('direct_2',hb),purpose:direct.purpose})).batch_id);
  assert.equal(unknown.items[0].stage,'SUBMISSION_UNKNOWN');
  await assert.rejects(s.command(allocation('other_02',hb)),{code:'SUBMISSION_UNKNOWN'});
  assert.deepEqual(counts.exports,[sd,hb]);
});
test('no implicit stock resume after an operator stop; explicit original still works',async t=>{
  const {service:s,counts,failure}=await archiveFixture(t),[sd]=warehouses;
  failure[sd]='download';
  const initial=await finish(s,(await s.command(allocation('stop_testing',sd))).batch_id);
  const id=initial.items[0].id;
  await s.patch(initial.id,id,{stopped:true});
  delete failure[sd];
  await assert.rejects(s.command(allocation('fresh_after_stop',sd)),{code:'PENDING_TASK'});
  assert.deepEqual(counts.recovers,[]);
  const completed=await finish(s,(await s.command({action:'sync.resume',batch_id:initial.id,item_ids:[id]})).batch_id);
  assert.equal(completed.items[0].stopped,false);
  assert.ok(completed.items[0].receipt);
  assert.deepEqual(counts.exports,[sd]);
});
