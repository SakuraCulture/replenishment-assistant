// Offline adapter exercised only by --daily-continuity-smoke. A new process for
// each verification read forces the real coordinator to reload both receipts.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import {StateStore} from './state.mjs';
import {freshConfig} from './config.mjs';
import {createArchive} from './zip.mjs';
import {fileHash} from './workbook-validator.mjs';
import {purchaseContract,PURCHASE_CODES,dateBounds,exportScope} from './purchase-contract.mjs';
import {PurchaseCreateService} from './purchase-create-service.mjs';
import {checkCreatedPurchase,IMPORT_CODE} from './purchase-create-contract.mjs';
import {createHash} from 'node:crypto';

const root=process.cwd(),settings=path.join(root,'settings');
const read=async f=>JSON.parse(await fs.readFile(f,'utf8'));
const spec=await read(path.join(root,'qa-daily-87.json'));
assert(spec.synthetic===true&&spec.live_platform===false&&spec.scenario==='export-cut');
assert.equal(path.resolve(process.env.REPLENISHMENT_DATA_DIR),settings);
const [key,seq,taskId]=process.argv.slice(2);
assert(/^purchase-[0-9a-f]{32}$/.test(key)&&/^[12]$/.test(seq));
const sub=path.join(settings,'aoxiang','purchase-packages',key);
const p=await read(path.join(sub,'采购任务.json'));
assert(p.id===key&&p.basis.store==='QA87001'&&p.identity.accountId==='A'&&p.identity.merchantCode==='M');
assert.equal(path.dirname(p.file.path),sub);
assert.equal(await fileHash(p.file.path),p.file.sha256);
const target={...p.target,operatingStores:[],mappingSource:'offline',mappingVerifiedAt:'2026-12-15T00:00:00Z'};
const scope=path.join(root,'native-check',seq),po='PO-EXE-00'+seq,day='2026-12-15',store=p.basis.store;
const state=await StateStore.open(path.join(scope,'state'));
await state.enablePurchases();
const events=[],record=(action,extra={})=>events.push({at:Date.now(),action,...extra});
const date='2026-12-15 12:00:00',request={storeCodeList:[store],orderType:'3',merchantSubBizType:'CONSIGNEE',
  supplyOrderId:po,pageIndex:'1',pageSize:'30',sort:'main_order_gmt_create',...dateBounds(day,day)};
const meta={identity:p.identity,warehouseCode:store,name:target.displayName,total:1,request,orderIds:[po],orderSkuCounts:{[po]:p.rows.length}};
const receipt={intentId:key,taskId,code:IMPORT_CODE,fileSha256:p.file.sha256,exactSourceBytesPresent:true,importRequests:1,
  requestSha256:createHash('sha256').update(taskId+p.file.sha256).digest('hex')};
const candidate={supplyOrderId:po,buyerWarehouseCode:store,sellerMerchantCode:p.supplierCode,buyerMessage:p.note,
  status:'0',gmtCreate:String(Date.parse(day+'T12:00:00+08:00')),outOrderId:null,executionMainOrderId:null,orderType:'3'};
const escape=v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;');
function col(i){let s='';for(i++;i;i=Math.floor((i-1)/26))s=String.fromCharCode(65+(i-1)%26)+s;return s;}
async function workbook(file,source){
  const contract=purchaseContract(source),blank=()=>Array(contract.columns.length).fill('');
  const lines=source==='D16'?[Object.assign(blank(),{0:po,1:'待提交',3:store,5:p.supplierCode,6:p.rows.length,7:p.totalQuantity,8:p.totalAmount})]:
    p.rows.map(r=>Object.assign(blank(),{0:po,1:'待提交',7:store,9:p.supplierCode,12:r.sku,15:'件',18:r.quantity,22:r.unitPrice,26:r.amount,36:p.note,40:date,41:date}));
  const data=[contract.columns.map(c=>c.rawHeader),...lines];
  const xml=data.map((r,i)=>'<row r="'+(i+1)+'">'+r.map((v,j)=>'<c r="'+col(j)+(i+1)+'" t="inlineStr"><is><t>'+escape(v)+'</t></is></c>').join('')+'</row>').join('');
  await createArchive(file,[{relativePath:'[Content_Types].xml',buffer:'<Types/>'},
    {relativePath:'xl/workbook.xml',buffer:'<workbook xmlns:r="urn:r"><sheets><sheet name="'+contract.nativeSheetName+'" r:id="r1"/></sheets></workbook>'},
    {relativePath:'xl/_rels/workbook.xml.rels',buffer:'<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>'},
    {relativePath:'xl/worksheets/sheet1.xml',buffer:'<worksheet><sheetData>'+xml+'</sheetData></worksheet>'}]);
}
const adapter={
  purchaseImportTask:async q=>{
    assert.equal(q.taskId,taskId);record('import.lookup',{taskId});
    return {taskId,code:IMPORT_CODE,status:'FINISHED',successCount:String(p.rows.length),failCount:'0'};
  },
  queryCreateOrders:async q=>{if(q.orderId)assert.equal(q.orderId,po);record('order.lookup',{po});return {rows:[candidate]};},
  readPurchaseDetail:async()=>{record('detail.lost');throw Object.assign(new Error('synthetic body unavailable'),{code:'PURCHASE_RESPONSE_LOST'});},
  queryPurchase:async q=>{assert.equal(q.orderId,po);record('scope.lookup',{po});return structuredClone(meta);},
  preparePurchase:async()=>({taskIds:[]}),
  submitPurchase:async({intentId,sourceId})=>{
    const accepted={intentId,code:PURCHASE_CODES[sourceId],scope:exportScope(request),taskId:'GEI@'+PURCHASE_CODES[sourceId]+'@261215120000@'+seq+(sourceId==='D16'?'1':'2')};
    // Log every dispatch, even if a second accidental dispatch returned the same ID.
    record('export.submit',{sourceId,taskId:accepted.taskId,intentId});
    state.recordPurchaseReceipt(accepted);
    record('transport.lost',{sourceId,taskId:accepted.taskId});
    throw Object.assign(new Error('synthetic disconnect after export acceptance'),{code:'PURCHASE_RESPONSE_LOST'});
  },
  purchaseTask:async(id,sourceId)=>{
    record('export.lookup',{sourceId,taskId:id});
    return {taskId:id,taskCode:PURCHASE_CODES[sourceId],taskStatus:'FINISHED',successCount:sourceId==='D16'?1:p.rows.length,failCount:0};
  },
  downloadPurchase:async({directory,taskId:id,sourceId})=>{
    record('export.download',{sourceId,taskId:id});
    await fs.mkdir(directory,{recursive:true});const file=path.join(directory,sourceId+'.xlsx');
    await workbook(file,sourceId);
    return {taskId:id,file,sha256:await fileHash(file)};
  }
};
const facts=path.join(scope,'local.json');
let prior;
try{prior=await read(facts);}catch(e){if(e.code!=='ENOENT')throw e;}
let item=prior??{id:key,baseline:{from:day,orderIds:[]},requiresDetailedVerification:true,state:'VERIFYING',sequence:1};
const ledger={get:id=>{assert.equal(id,key);return item;},update:(id,n,status,changes)=>{
  assert.equal(n,item.sequence);item={...item,...changes,state:status,sequence:n+1};return item;
}};
const service=new PurchaseCreateService({root:scope,state,ledger,progress:text=>record('phase',{text})});
service.context=async()=>({config:freshConfig({...p.identity,displayName:'合成商家'},[target]),binding:{outputRoot:path.join(scope,'out')},
  adapter,hostOrderId:p.basis.oid,hostPurchaseId:key,hostWarehouse:p.basis.warehouse});
let verified=null,failed=null;
try{
  const result=await service.observe(p,receipt,{});
  verified=checkCreatedPurchase(p,receipt,result);
}catch(e){
  if(e.code!=='PURCHASE_RESPONSE_LOST'||!events.some(e=>e.action==='transport.lost'))throw e;
  failed={code:e.code,message:e.message};
}finally{
  await fs.writeFile(facts,JSON.stringify(item));
  const runs=state.rows('purchase_runs');
  state.close();
  console.log(JSON.stringify({key,taskId,po,events,verified,failed,candidate:item.verification,
    runs:runs.map(v=>({id:v.id,status:v.status,exports:Object.fromEntries(Object.entries(v.exports).map(([s,e])=>[s,{stage:e.stage,id:e.taskId,sha:e.asset?.sha256}]))}))}));
}
