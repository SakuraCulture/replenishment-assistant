// Real command journal, deterministic isolated browser adapter. Delays are virtual.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {StateStore} from '../src/state.mjs';
import {freshConfig} from '../src/config.mjs';
import {MachineCommands,mappingVersion} from '../src/machine-commands.mjs';
import {MachineRuntime} from '../src/machine-runtime.mjs';
import {AppError} from '../src/common.mjs';

async function batch(t,style,ms=42440,n=88){
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'stockout-'));
  const codes=Array.from({length:n},(_,i)=>'S'+(i+1));
  const config=freshConfig({accountId:'100',merchantCode:'M',displayName:'测试'},
    codes.map(code=>({buyerWarehouseCode:code,displayName:code,operatingStores:[],mappingSource:'fixture',mappingVerifiedAt:'2026-11-01T00:00:00.000Z'})));
  config.resourceLimits.pollIntervalMs=2;
  const command={protocol_version:1,command_id:'qa-'+style,operation:'replenishment.export',
    account_binding:{account_id:'100',merchant_code:'M'},scope:{warehouse_codes:codes},
    basis_versions:{store_mapping:mappingVersion(config)},policy:{freshness:'refresh'},
    consumer:{purpose:'stockout_analysis',owner:'standalone',independent:true}};
  let state=await StateStore.open(root),commands=new MachineCommands(state),clock=0,busy=false;
  const accepted=new Set(),files=new Set(),log=[],attempts=new Map(),seen=new Set();
  let runtime;
  const id=command.command_id;
  function make(){
    return new MachineRuntime({commands,pipeline:true,executeItem:async({item,phase,onProgress})=>{
      assert.equal(busy,false);busy=true;
      const i=item.index;
      log.push([i,phase,clock,item.task_id||'']);
      try{
        if(phase==='submit'){
          if(style==='unknown'&&i===2)throw new AppError('SUBMISSION_UNKNOWN','确认控件未明确');
          if(style==='unknown'&&i===4)throw new AppError('EMPTY_UNVERIFIED','本店无有效行');
          if(style==='offline'&&i===3&&!seen.has(i)){seen.add(i);throw new AppError('BROWSER_DISCONNECTED','断开');}
          assert.ok(!accepted.has(i),'duplicate dispatch '+i);
          clock+=ms;
          if(style==='pause'&&i===83)runtime.pause(id);
          onProgress({stage:'ACCEPTED',taskId:'T'+i});
          accepted.add(i);
          return {pending:true};
        }
        assert.equal(phase,'collect');
        assert.equal(item.task_id,'T'+i);
        attempts.set(i,(attempts.get(i)||0)+1);
        if(style==='pending'&&i===1&&attempts.get(i)<3)return {pending:true};
        if(style==='missing'&&i===2&&!seen.has(i)){seen.add(i);throw new AppError('TASK_NOT_FOUND','等待原单');}
        assert.ok(!files.has(i),'duplicate collection '+i);
        files.add(i);
        return {file:'asset'+i,warehouse_code:item.warehouse_code};
      }finally{busy=false;}
    }});
  }
  runtime=make();
  t.after(async()=>{await runtime.shutdown();state.close();});
  await commands.reserve(command,config);
  await runtime.run(id);
  const first=commands.get(id);
  if(['pause','offline','missing'].includes(style)){
    if(style==='pause'){
      assert.equal(first.state,'PAUSED');
      assert.equal(accepted.size,84);
      assert.equal(first.items[83].task_id,'T83');
      assert.equal(first.items.filter(i=>i.state==='PENDING').length,4);
    }else assert.equal(first.state,'INTERRUPTED');
    await runtime.shutdown();state.close();
    state=await StateStore.open(root);commands=new MachineCommands(state);
    runtime=make();
    const prior=log.length;
    runtime.resume(id);await runtime.run(id);
    assert.equal(log[prior][1],'collect');
    if(style==='pause')assert.equal(log[prior][0],80);
  }
  const end=commands.get(id);
  if(style==='unknown'){
    assert.equal(end.state,'NEEDS_REVIEW');
    assert.equal(end.items[2].state,'NEEDS_REVIEW');
    assert.equal(end.items[4].state,'FAILED');
    assert.equal(files.size,n-2);
  }else{
    assert.equal(end.state,'SUCCEEDED',JSON.stringify(end.error));
    assert.equal(files.size,n);
  }
  assert.equal(accepted.size,files.size);
  const firstCollect=log.find(r=>r[1]==='collect')[2];
  assert.ok(firstCollect<=4*ms);
  if(style==='pending')assert.equal(attempts.get(1),3);
  const summary={style,n,ms,firstCollect,accepted:accepted.size,files:files.size,first:first.state,last:end.state};
  console.log(JSON.stringify(summary));
  if(process.env.STOCKOUT_TEST_REPORT)await fs.writeFile(path.join(process.env.STOCKOUT_TEST_REPORT,style+'.json'),JSON.stringify({summary,log,items:end.items},null,2));
}
for(const name of ['slow','fast','pause','offline','unknown','missing','pending'])
  test('stockout '+name,t=>batch(t,name,name==='fast'?4380:42440,['slow','fast','pause'].includes(name)?88:9));
