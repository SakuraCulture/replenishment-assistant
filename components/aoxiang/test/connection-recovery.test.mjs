import test from 'node:test';
import assert from 'node:assert/strict';
import {BoundBrowser} from '../src/bound-browser.mjs';
import {BrowserClient} from '../src/worker-client.mjs';
import {EventEmitter} from 'node:events';
import {AppError} from '../src/common.mjs';
import {validateRequest} from '../src/machine-protocol.mjs';

const identity={accountId:'a',merchantCode:'shop'};
function fixture(t,{wrong=false}={}){
  const calls=[],clients=[];
  const binding={enabled:true,actualProfilePath:'C:/fixture',edgeExecutable:'C:/edge.exe'};
  class Client{
    constructor(){clients.push(this);this.connectionState='NOT_CONNECTED';}
    async connect(params){
      calls.push('connect');this.connectionState='CONNECTED';
      assert.deepEqual(params.expectedIdentity,identity);
      return {identity:wrong?{...identity,merchantCode:'other'}:identity,facts:{actualProfilePath:binding.actualProfilePath}};
    }
    async stop(){this.closed=true;calls.push('stop');}
    async purchaseImportTask(data){calls.push(data.taskId);return data.taskId;}
  }
  const browser=new BoundBrowser({binding,state:{root:''},config:{tenantBinding:identity,resourceLimits:{}},Client,
    discoverEnvironment:async()=>({profiles:[binding],installations:[{executable:binding.edgeExecutable}]})});
  browser.client=new Client();browser.client.connectionState='CONNECTED';browser.connected={identity};
  return {browser,calls,clients};
}
import os from 'node:os';
import fs from 'node:fs/promises';
import path from 'node:path';
async function isolated(t,opts){
  const c=fixture(t,opts),root=await fs.mkdtemp(path.join(os.tmpdir(),'continuity-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));c.browser.state.root=root;
  await fs.mkdir(path.join(root,'config'));return c;
}
test('exact receipt query after a disconnect reconnects once and keeps the task id',async t=>{
  const {browser,calls,clients}=await isolated(t);
  browser.client.purchaseImportTask=async p=>{calls.push(p.taskId);throw new AppError('BROWSER_DISCONNECTED','simulated');};
  assert.equal(await browser.adapter.purchaseImportTask({taskId:'same'}),'same');
  assert.deepEqual(calls,['same','stop','connect','same']);assert.equal(clients.length,2);
});
test('only a job page closed: retain original Edge worker and verify identity',async t=>{
  const {browser,calls,clients}=await isolated(t);
  Object.assign(browser.client,{connectionState:'DISCONNECTED',disconnectReason:'JOB_PAGE_CLOSED'});
  assert.equal(await browser.adapter.purchaseImportTask({taskId:'T001'}),'T001');
  assert.equal(clients.length,1);assert.deepEqual(calls,['connect','T001']);
});
test('wrong merchant after reconnect prevents any receipt query',async t=>{
  const {browser,calls}=await isolated(t,{wrong:true});browser.client.closed=true;
  await assert.rejects(browser.adapter.purchaseImportTask({taskId:'T001'}),{code:'WRONG_IDENTITY'});
  assert.deepEqual(calls,['stop','connect']);
});
test('submission errors never enter read recovery or a different page',async t=>{
  for(const method of ['submitOnce','submitPurchase','uploadPurchaseOnce']){
    const {browser,calls}=await isolated(t);
    browser.client[method]=async()=>{calls.push(method);throw new AppError('BROWSER_DISCONNECTED','lost');};
    await assert.rejects(browser.adapter[method]({}),{code:'BROWSER_DISCONNECTED'});
    browser.client.closed=true;
    await assert.rejects(browser.adapter[method]({}),{code:'BROWSER_DISCONNECTED'});
    assert.deepEqual(calls,[method]);
  }
});
test('active abort prevents read retry; a second read failure cannot loop',async t=>{
  const {browser,calls}=await isolated(t);
  browser.client.findTask=async()=>{calls.push('read');browser.signal={aborted:true};throw new AppError('BROWSER_DISCONNECTED','lost');};
  await assert.rejects(browser.adapter.findTask('task'),{code:'PAUSED'});
  assert.deepEqual(calls,['read']);
  const c=await isolated(t);
  c.browser.Client.prototype.purchaseImportTask=async()=>{c.calls.push('read');throw new AppError('READ_WORKER_TIMEOUT','slow');};
  await assert.rejects(c.browser.adapter.purchaseImportTask({taskId:'T002'}),{code:'READ_WORKER_TIMEOUT'});
  assert.deepEqual(c.calls,['read','stop','connect','read']);
});
test('stalled read gets a grace period; write timeout stays unknown and stops once',async()=>{
  for(const [method,code] of [['findTask','READ_WORKER_TIMEOUT'],['uploadPurchaseOnce','WORKER_RESPONSE_UNKNOWN']]){
    const events=[],child=new EventEmitter();child.send=()=>{};
    const client=Object.assign(Object.create(BrowserClient.prototype),{child,pending:new Map(),trace:event=>events.push(event),stop:()=>events.push('stop')});
    await assert.rejects(client.call(method,{},18),{code});
    assert.deepEqual(events,method==='findTask'?['read_grace','timeout','stop']:['timeout','stop']);
  }
});
test('automatic restore cannot contain any order id, upload intent or scope',()=>{
  const req={action:'setup.restore_login',protocol_version:1,request_id:'test'};
  assert.equal(validateRequest(req).action,'setup.restore_login');
  assert.throws(()=>validateRequest({...req,purchase_id:'po'}),{code:'REQUEST_SCHEMA'});
});
