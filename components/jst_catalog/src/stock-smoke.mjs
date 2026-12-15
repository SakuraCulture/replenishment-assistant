// Offline driver for the desktop's restricted QA87 fixture. No browser or account imports.
import fs from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import {CatalogService} from './service.mjs';
import {CatalogError,sha,safeError} from './common.mjs';
import {validateProductFile} from './product-export.mjs';

const root=path.resolve(process.cwd()), stateRoot=path.join(root,'qa-stock-node');
const read=async name=>JSON.parse(await fs.readFile(path.join(root,name),'utf8'));
const spec=await read('qa-daily-87.json');
if(spec.case!=='daily-continuity'||!spec.synthetic||spec.live_platform!==false||
   path.resolve(process.env.REPLENISHMENT_DATA_DIR)!==path.join(root,'settings')||
   !spec.scenario.startsWith('stock-'))throw Error('Requires isolated QA data');
const {accounts,rows}=await read('qa-stock.json'), sd='山东仓',hb='河北仓';
const scenario=spec.scenario, counts={}, protocol='jst.catalog.v1';
const validator={executable:process.argv[2], prefix:process.argv.slice(3)};
function log(kind,wh,task=null,extra={}){
  const key=wh+'-'+kind, n=counts[key]=(counts[key]||0)+1;
  return fs.appendFile(path.join(root,'stock-events.jsonl'),JSON.stringify({
    at:new Date().toISOString(),kind,wh,n,task,...extra})+'\n').then(()=>n);
}
const fail=(code,message)=>{throw new CatalogError(code,message);};
const download=async(wh,task,o)=>{
  await log('download',wh,task);
  const file=path.join(o.output,'库存.xlsx');
  await fs.mkdir(o.output,{recursive:true});
  await fs.copyFile(path.join(root,wh+'.xlsx'),file);
  return {file,recordId:task,sha256:sha(await fs.readFile(file))};
};
const driver={
  page:async a=>{
    await log('page',a.warehouse);
    if(a.warehouse===sd&&scenario==='stock-login'&&!await fs.stat('login-ready').catch(()=>null))fail('LOGIN_REQUIRED','本仓会话已过期');
    return a;
  },
  disconnect:a=>log('disconnect',a.warehouse),
  query:async(p,a)=>{
    const w=p.warehouse;
    const n=await log('query',w);
    if(scenario==='stock-loc'&&w===sd&&n<=2)fail('CONTROL_NOT_READY','本仓商品页暂未就绪');
    if((['stock-loc','stock-line-hb','stock-ack-busy'].includes(scenario)&&w===hb||scenario==='stock-line'&&w===sd)&&n===1)
      fail('JST_CONNECTION_LOST','本仓连接中断');
    if(scenario==='stock-timeout'&&w===sd)fail('QUERY_TIMEOUT','导出前读取超时');
    await new Promise(r=>setTimeout(r,120));
    return {scope:{company:a.expectedCompany,coid:a.expectedCoid,uid:a.expectedUid,
        expectedRows:rows[w],statuses:['启用','备用','禁用']}};
  },
  export:async(p,o)=>{
    const wh=p.warehouse,task=wh===sd?'76001':'76002';
    const record={stage:'SUBMITTING',scope:o.queried.scope,submissions:1};
    await o.onManifest({...record});
    await log('dispatch',wh);
    if(scenario==='stock-unknown'&&wh===sd)fail('JST_CONNECTION_LOST','未收到是否受理的回执');
    Object.assign(record,{stage:'ACCEPTED',nativeTaskRef:task});
    await o.onManifest({...record});
    await log('accepted',wh,task);
    if(scenario==='stock-transfer'&&wh===sd)fail('JST_CONNECTION_LOST','已受理后断线');
    if(scenario==='stock-transfer'&&wh===hb||scenario==='stock-limit'&&wh===sd)
      fail('DOWNLOAD_TIMEOUT','原文件下载中断');
    const file=await download(wh,task,o);
    await o.onManifest({...record,...file,stage:'DOWNLOADED'});
  },
  recover:async(p,o)=>{
    const wh=p.warehouse;
    await log('lookup',wh,o.recordId);
    if(scenario==='stock-limit'&&wh===sd)fail('DOWNLOAD_TIMEOUT','原文件下载中断');
    return download(wh,o.recordId,o);
  },
  validate:async(file,o)=>{
    const receipt=await validateProductFile(file,{...o,validator});
    await log('validated',o.warehouse,null,{sha:receipt.source_sha256,rows:receipt.rows});
    return receipt;
  },
  close:async()=>{}
};
const service=await CatalogService.open({stateRoot,driver});
await service.store.write(d=>{d.accounts=Object.fromEntries(accounts.map((a,i)=>[a.warehouse,
  {...a,binding:{profile:'qa'+i,userDataRoot:path.join(stateRoot,'qa'+i)}}]));});
const send=obj=>process.stdout.write(JSON.stringify({protocol,...obj})+'\n');
const input=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
send({type:'ready'});
for await(const line of input){
  const request=JSON.parse(line),response={type:'response',request_id:request.request_id};
  try{
    const result=await service.command(request);
    if(request.action==='sync.acknowledge_adoption')
      await log('adopted',request.receipt.warehouse,null,{sha:request.receipt.source_sha256,id:request.receipt.apply_id});
    send({...response,ok:true,result});
    if(request.action==='shutdown')break;
  }catch(error){send({...response,ok:false,error:safeError(error)});}
}
await service.close();
