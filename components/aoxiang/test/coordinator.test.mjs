import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {StateStore,assetKey} from '../src/state.mjs';
import {MachineCommands,mappingVersion} from '../src/machine-commands.mjs';
import {Coordinator} from '../src/coordinator.mjs';
import {freshConfig,fieldContract} from '../src/config.mjs';
import {createArchive} from '../src/zip.mjs';
import {sha256,AppError} from '../src/common.mjs';

const identity={accountId:'100',merchantCode:'M',displayName:'测试商家'};
const target={buyerWarehouseCode:'WARE01',displayName:'测试独立仓点',operatingStores:[],mappingSource:'native-selector',mappingVerifiedAt:new Date().toISOString()};
const letter=i=>{let r='';for(i++;i;i=Math.floor((i-1)/26))r=String.fromCharCode(65+(i-1)%26)+r;return r;};
async function context(){
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'ax-engine-'));const state=await StateStore.open(path.join(root,'state'));
  const headers=(await fieldContract()).columns.map(c=>c.rawHeader),values=Array(54).fill('');values[1]='WARE01';values[7]='SKU001';
  const esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;');
  const rows=[headers,values].map((row,i)=>`<row r="${i+1}">${row.map((v,k)=>`<c r="${letter(k)}${i+1}" t="inlineStr"><is><t>${esc(v)}</t></is></c>`).join('')}</row>`).join('');
  const file=path.join(root,'native.xlsx');
  await createArchive(file,[{relativePath:'[Content_Types].xml',buffer:'<Types/>'},{relativePath:'xl/workbook.xml',buffer:'<workbook xmlns:r="urn:r"><sheets><sheet name="商品补货建议V2" r:id="r1"/></sheets></workbook>'},{relativePath:'xl/_rels/workbook.xml.rels',buffer:'<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>'},{relativePath:'xl/worksheets/sheet1.xml',buffer:'<worksheet><sheetData>'+rows+'</sheetData></worksheet>'}]);
  const bytes=await fs.readFile(file);let submits=0,downloads=0;
  const adapter={
    onReceipt:null,
    async verifyIdentity(){return identity;},
    async querySingle(){return {warehouseCode:'WARE01',name:target.displayName,total:1,observedAt:new Date().toISOString(),identity};},
    async prepareExport(){return {taskIds:[],total:0};},
    async submitOnce({intentId}){submits++;const receipt={intentId,taskId:'task123',code:'SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2',scope:{buyerWarehouseCodeList:['WARE01'],extraKeys:[]}};this.onReceipt?.(receipt);return receipt;},
    async findTask(taskId='task123'){return {taskId,taskStatus:'FINISHED',successCount:'1',failCount:'0',code:'SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2',fileUrl:'https://tc-open-gateway-supply-deploy.oss-cn-zhangjiakou.aliyuncs.com/export/task123/file.xlsx?signature=not-a-real-signature'};},
  };
  const args={state,adapter,config:freshConfig(identity,[target]),binding:{outputRoot:path.join(root,'output')},download:async()=>{downloads++;return {file,sha256:sha256(bytes),bytes:bytes.length,taskId:'task123'};}};
  return {root,state,adapter,args,counts:()=>({submits,downloads})};
}
test('明确未派发的菜单失败可继续原作业，原意图留档且不变成受理未知',async t=>{
  const c=await context();t.after(()=>c.state.close());let calls=0;
  const original=c.adapter.submitOnce;
  c.adapter.submitOnce=async function(p){calls++;if(calls===1)throw new AppError('EXPORT_NOT_DISPATCHED','菜单收起，未派发');return original.call(this,p);};
  await assert.rejects(()=>new Coordinator(c.args).run(),{code:'EXPORT_NOT_DISPATCHED'});
  const run=c.state.rows('runs')[0],old=c.state.rows('attempts')[0];
  assert.equal(old.stage,'CANCELLED_BEFORE_SUBMIT');assert.equal(c.state.pending(identity,'WARE01').length,0);
  const done=await new Coordinator(c.args).run({runId:run.id});
  assert.equal(done.status,'SUCCEEDED');assert.equal(c.counts().submits,1);
  assert.equal(c.state.getAttempt(old.id).stage,'CANCELLED_BEFORE_SUBMIT');
});

for(const scenario of ['matched','absent','ambiguous','opaque','unsent','late-conflict']){
  test('单行核对仅按原提交凭据处理 '+scenario,async t=>{
    const c=await context();t.after(()=>c.state.close());const coordinator=new Coordinator(c.args);
    const submit=c.adapter.submitOnce;
    const originalCode='SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2';
    c.adapter.prepareExport=async()=>({taskIds:['baseline'],total:1,observedAt:new Date().toISOString()});
    c.adapter.submitOnce=async()=>{throw new AppError(scenario==='unsent'?'EXPORT_NOT_DISPATCHED':'BROWSER_OPERATION_FAILED','原导出中断');};
    await assert.rejects(()=>coordinator.run({phase:'submit',independent:true}));
    const run=c.state.rows('runs')[0],old=c.state.rows('attempts')[0],calls=[];
    c.adapter.submitOnce=submit;
    c.adapter.originalExportHistory=async criteria=>{
      calls.push(criteria);
      const scope={buyerWarehouseCodeList:['WARE01'],extraKeys:[]};
      const exact={taskId:'task123',scope,startedAt:old.createdAt};
      const other={taskId:'other',scope:{buyerWarehouseCodeList:['OTHER'],extraKeys:[]},startedAt:old.createdAt};
      if(scenario==='absent')return [other];
      if(scenario==='ambiguous')return [exact,{...exact,taskId:'also-matches'}];
      if(scenario==='opaque')return [exact,{...other,scope:null}];
      return [exact,{...exact,taskId:'baseline'},other];
    };
    const retry={runId:run.id,independent:true,reviewOriginal:true,retryId:'row-retry'};
    if(['absent','ambiguous','opaque'].includes(scenario)){
      await assert.rejects(()=>coordinator.run({...retry,phase:'submit'}),error=>
        error.code==='SUBMISSION_UNKNOWN'&&error.details.reviewResult===(scenario==='absent'?'not_found':'ambiguous')&&
        Number.isFinite(Date.parse(error.details.checkedAt)));
      assert.equal(c.state.getAttempt(old.id).stage,'SUBMISSION_UNKNOWN');
      assert.equal(c.state.getAttempt(old.id).taskId,null);
      assert.deepEqual(c.counts(),{submits:0,downloads:0});
    }else{
      assert.equal((await coordinator.run({...retry,phase:'submit'})).pending,true);
      if(scenario==='late-conflict'){
        const find=c.adapter.findTask;
        c.adapter.findTask=async id=>{
          c.state.recordReceipt({intentId:old.id,taskId:'late-different',code:originalCode,scope:{buyerWarehouseCodeList:['WARE01'],extraKeys:[]}});
          return find(id);
        };
        await assert.rejects(()=>coordinator.run({...retry,phase:'collect'}),{code:'SUBMISSION_UNKNOWN'});
        assert.deepEqual(c.state.getAttempt(old.id).additionalTaskIds,['late-different']);
        assert.deepEqual(c.counts(),{submits:0,downloads:0});
      }else{
        assert.equal((await coordinator.run({...retry,phase:'collect'})).status,'SUCCEEDED');
        assert.equal(c.state.getItems(run.id)[0].assetSnapshot.taskId,'task123');
        assert.deepEqual(c.counts(),{submits:scenario==='unsent'?1:0,downloads:1});
        const attempt=c.state.getAttempt(c.state.getItems(run.id)[0].attemptId);
        if(scenario==='unsent')assert.equal(attempt.priorAttemptId,old.id);
        else assert.equal(attempt.id,old.id);
      }
    }
    assert.equal(calls.length,scenario==='unsent'?0:1);
    if(calls.length)assert.equal(calls[0].code,originalCode);
  });
}
test('完整作业只提交一次；当日再次正常运行复用合格资产',async()=>{
  const c=await context();const first=await new Coordinator(c.args).run();assert.equal(first.status,'SUCCEEDED');assert.deepEqual(c.counts(),{submits:1,downloads:1});
  const second=await new Coordinator(c.args).run();assert.equal(second.status,'SUCCEEDED');assert.deepEqual(c.counts(),{submits:1,downloads:1});assert.equal(c.state.getItems(second.id)[0].stage,'REUSED');c.state.close();
});

test('同店的新命令独立提交，晚来的旧文件只进入旧批次',async t=>{
  const c=await context();t.after(()=>c.state.close());
  const commands=new MachineCommands(c.state),config=c.args.config;
  const reserve=async(id,freshness)=>{
    const response=await commands.reserve({protocol_version:1,command_id:id,operation:'replenishment.export',
      account_binding:{account_id:identity.accountId,merchant_code:identity.merchantCode},
      scope:{warehouse_codes:[target.buyerWarehouseCode]},basis_versions:{store_mapping:mappingVersion(config)},
      policy:{freshness}},config);
    return response.record.items[0].run_id;
  };
  const coordinator=new Coordinator(c.args),old=await reserve('old','refresh');
  const original=c.adapter.submitOnce;let serial=0;
  c.adapter.submitOnce=async function(p){
    const callback=this.onReceipt;
    this.onReceipt=r=>callback({...r,taskId:'fixture-'+serial});
    try{return {...await original.call(this,p),taskId:'fixture-'+serial};}
    finally{this.onReceipt=callback;}
  };
  serial=1;await coordinator.run({runId:old,phase:'submit',independent:true});
  const replacement=await reserve('fresh','refresh');
  serial=2;await coordinator.run({runId:replacement,independent:true});
  await coordinator.run({runId:old,phase:'collect',independent:true});
  const first=c.state.getItems(old)[0].assetSnapshot,next=c.state.getItems(replacement)[0].assetSnapshot;
  assert.notEqual(first.relativePath,next.relativePath);
  assert.deepEqual([first.taskId,next.taskId],['fixture-1','fixture-2']);
  assert.equal(c.state.getAsset(assetKey(next)).runId,replacement);
  const reuse=await reserve('reuse','reuse');
  await coordinator.run({runId:reuse,independent:true});
  assert.equal(c.state.getItems(reuse)[0].assetSnapshot.taskId,next.taskId);
  assert.deepEqual(c.counts(),{submits:2,downloads:2});
});

test('提交阶段不等待或下载，轮询未完成立即返回；恢复只取原任务且文件字节一致',async()=>{
  const c=await context(),coordinator=new Coordinator(c.args);let ready=false,lookups=0;
  const original=c.adapter.findTask;
  c.adapter.findTask=async id=>{lookups++;assert.equal(id,'task123');const t=await original();return {...t,taskStatus:ready?'FINISHED':'RUNNING'};};
  const submitted=await coordinator.run({phase:'submit'});
  assert.equal(submitted.pending,true);assert.equal(lookups,0);assert.deepEqual(c.counts(),{submits:1,downloads:0});
  const polled=await coordinator.run({runId:submitted.id,phase:'collect'});
  assert.equal(polled.pending,true);assert.equal(lookups,1);
  await coordinator.run({runId:submitted.id,phase:'submit'});assert.deepEqual(c.counts(),{submits:1,downloads:0});
  ready=true;const done=await coordinator.run({runId:submitted.id,phase:'collect'});
  assert.equal(done.status,'SUCCEEDED');assert.equal(lookups,2);assert.deepEqual(c.counts(),{submits:1,downloads:1});
  const asset=c.state.rows('assets')[0];assert.deepEqual(await fs.readFile(path.join(c.args.binding.outputRoot,asset.relativePath)),await fs.readFile(path.join(c.root,'native.xlsx')));c.state.close();
});
for(const changed of [false,true]){
  test('到期地址只回查原任务，刷新'+(changed?'后拒绝变化的行数':'后使用同一文件对象'),async t=>{
    const c=await context();t.after(()=>c.state.close());
    const find=c.adapter.findTask,download=c.args.download;
    const lookups=[],downloads=[];
    c.adapter.findTask=async (taskId,{refresh=false}={})=>{
      lookups.push({taskId,refresh});
      const task=await find(taskId);
      if(lookups.length===1)return task;
      return {...task,successCount:changed?'2':task.successCount,fileUrl:task.fileUrl.replace('not-a-real-signature','refreshed-signature')};
    };
    c.args.download=async args=>{
      downloads.push(args);
      if(downloads.length===1)throw new AppError('RESULT_LINK_EXPIRED_OR_DENIED','fixture 403');
      return download(args);
    };
    const coordinator=new Coordinator(c.args),submitted=await coordinator.run({phase:'submit'});
    const collecting=coordinator.run({runId:submitted.id,phase:'collect'});
    if(changed)await assert.rejects(()=>collecting,{code:'TASK_RESULT_CHANGED'});
    else assert.equal((await collecting).status,'SUCCEEDED');
    assert.deepEqual(lookups,[{taskId:'task123',refresh:false},{taskId:'task123',refresh:true}]);
    assert.equal(c.counts().submits,1);
    assert.equal(downloads.length,changed?1:2);
    if(!changed)assert.equal(downloads[0].object,downloads[1].object);
  });
}

test('提交结果未知不可重放；正面受理已记录时可恢复同任务',async()=>{
  const c=await context();let calls=0;
  c.adapter.submitOnce=async()=>{calls++;throw new AppError('WORKER_RESPONSE_UNKNOWN','模拟已发送但响应丢失');};
  await assert.rejects(()=>new Coordinator(c.args).run(),{code:'WORKER_RESPONSE_UNKNOWN'});
  const unknownRun=c.state.rows('runs')[0];assert.equal(c.state.rows('attempts')[0].stage,'SUBMISSION_UNKNOWN');
  await assert.rejects(()=>new Coordinator(c.args).run({runId:unknownRun.id}),{code:'SUBMISSION_UNKNOWN'});assert.equal(calls,1);c.state.close();
  const d=await context();const normal=d.adapter.submitOnce;
  d.adapter.submitOnce=async function(p){await normal.call(this,p);throw new AppError('UI_ACK_TIMEOUT','受理已观察到，界面应答超时');};
  await assert.rejects(()=>new Coordinator(d.args).run(),{code:'UI_ACK_TIMEOUT'});
  const known=d.state.rows('runs')[0];assert.equal(d.state.rows('attempts')[0].stage,'ACCEPTED');
  await new Coordinator(d.args).run({runId:known.id});assert.deepEqual(d.counts(),{submits:1,downloads:1});d.state.close();
});

for(const [error,taskCounts] of [['TASK_HAS_FAILURES',{failCount:'1'}],['ROW_COUNT_MISMATCH',{successCount:'2'}]]){
  test(`显式重试可重取已确认失败的原导出 ${error}，同一重试只派发一次`,async t=>{
    const c=await context(),coordinator=new Coordinator(c.args);t.after(()=>c.state.close());
    const submit=c.adapter.submitOnce,find=c.adapter.findTask;
    c.adapter.submitOnce=async function(params){
      const handler=this.onReceipt;
      const tag=receipt=>({...receipt,taskId:'attempt-'+c.counts().submits});
      this.onReceipt=receipt=>handler(tag(receipt));
      try{return tag(await submit.call(this,params));}finally{this.onReceipt=handler;}
    };
    c.adapter.findTask=async id=>({...await find(id),...(id==='attempt-1'?taskCounts:{})});
    await assert.rejects(()=>coordinator.run({mode:'rerun',independent:true}),{code:error});
    const run=c.state.rows('runs')[0],old=c.state.rows('attempts')[0];
    await assert.rejects(()=>coordinator.run({runId:run.id,independent:true}),{code:error});
    assert.equal(c.counts().submits,1);
    const retry={runId:run.id,independent:true,phase:'submit',retryId:'one-retry',retryError:error};
    await coordinator.run(retry);
    const current=c.state.getAttempt(c.state.getItems(run.id)[0].attemptId);
    assert.equal(current.priorAttemptId,old.id);
    assert.equal(current.taskId,'attempt-2');
    c.state.recordReceipt({...old.receipt});
    assert.equal(c.state.getAttempt(old.id).stage,old.stage);
    assert.equal(c.state.getItems(run.id)[0].attemptId,current.id);
    await coordinator.run(retry);
    assert.equal(c.counts().submits,2);
    const done=await coordinator.run({...retry,phase:'collect'});
    assert.equal(done.status,'SUCCEEDED');
    assert.equal(c.state.getItems(run.id)[0].assetSnapshot.taskId,'attempt-2');
    assert.equal(c.state.getAttempt(old.id).taskId,'attempt-1');
  });
}
test('已下载后本地保存失败，恢复不再访问浏览器或重新下载',async()=>{
  const c=await context();
  await assert.rejects(()=>new Coordinator({...c.args,publish:async()=>{throw new AppError('SAVE_BLOCKED','模拟文件占用');}}).run(),{code:'SAVE_BLOCKED'});
  const run=c.state.rows('runs')[0];
  const offlineAdapter=new Proxy({},{get(){throw Error('本地恢复不得访问浏览器');}});
  await new Coordinator({...c.args,adapter:offlineAdapter,download:async()=>{throw Error('不得重新下载');}}).run({runId:run.id});assert.deepEqual(c.counts(),{submits:1,downloads:1});c.state.close();
});
test('已验收文件丢失时下载原任务；当前查询变动不改写原快照',async()=>{
  const c=await context();await new Coordinator(c.args).run();const a=c.state.rows('assets')[0];await fs.unlink(path.join(c.args.binding.outputRoot,a.relativePath));
  const original=c.adapter.querySingle;c.adapter.querySingle=async()=>({...await original(),total:2});
  await new Coordinator(c.args).run();assert.deepEqual(c.counts(),{submits:1,downloads:2});assert.equal(c.state.rows('assets')[0].rows,1);assert.equal(c.state.rows('assets')[0].collectedAt,a.collectedAt);c.state.close();
});
test('错误范围的受理记录立即阻断，即使工作进程随后失去应答',async()=>{
  const c=await context();c.adapter.submitOnce=async function(p){this.onReceipt({intentId:p.intentId,taskId:'wrong123',code:'SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2',scope:{buyerWarehouseCodeList:['WARE01'],extraKeys:['skuCodeList']}});throw new AppError('WORKER_RESPONSE_UNKNOWN','模拟错误范围受理后断开');};
  await assert.rejects(()=>new Coordinator(c.args).run());assert.equal(c.state.rows('attempts')[0].stage,'WRONG_SCOPE_ACCEPTED');const r=c.state.rows('runs')[0];await assert.rejects(()=>new Coordinator(c.args).run({runId:r.id}),{code:'SUBMISSION_UNKNOWN'});c.state.close();
});
test('派发前明确暂停可继续；未把未发送意图当成已提交任务重放',async()=>{
  const c=await context(),control=new AbortController();await assert.rejects(()=>new Coordinator({...c.args,signal:control.signal,onProgress:e=>{if(e.stage==='INTENT_RECORDED')control.abort();}}).run(),{code:'PAUSED'});
  assert.equal(c.state.rows('attempts')[0].stage,'CANCELLED_BEFORE_SUBMIT');assert.deepEqual(c.counts(),{submits:0,downloads:0});
  const r=c.state.rows('runs')[0];await new Coordinator(c.args).run({runId:r.id});assert.deepEqual(c.counts(),{submits:1,downloads:1});c.state.close();
});

test('stockout stages timed across submit and original collection',async t=>{
  const {planReplenishmentRun,insertRunPlan}=await import('../src/run-plan.mjs');
  const c=await context(),events=[];
  t.after(()=>c.state.close());
  const plan=planReplenishmentRun(c.args.config,{mode:'normal',batchId:'default',warehouseCode:'WARE01'});
  plan.run.consumer={purpose:'stockout_analysis',owner:'isolation',independent:true};
  c.state.write(()=>insertRunPlan(c.state.db,plan));
  const coordinator=new Coordinator({...c.args,onProgress:e=>events.push(e)});
  const params={runId:plan.run.id,independent:true};
  await coordinator.run({...params,phase:'submit'});
  await coordinator.run({...params,phase:'collect'});
  assert.deepEqual(c.counts(),{submits:1,downloads:1});
  for(const stage of ['QUERY_VERIFIED','MENU_READY','ACCEPTED','SAVED']){
    const e=events.find(evt=>evt.stage===stage);
    assert.ok(e&&e.duration_ms>=0&&e.phase_ms>=e.duration_ms,stage);
  }
  console.log('timings',events.filter(e=>e.duration_ms!==undefined).map(e=>[e.stage,e.duration_ms,e.phase_ms]));
});
