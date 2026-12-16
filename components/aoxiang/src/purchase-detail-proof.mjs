import {SITE,countValue,fail,now,parseResponse,sameIdentity} from './common.mjs';
import {purchaseBody} from './purchase-response.mjs';
import {decimal,PURCHASE_DETAIL_SOURCE,PURCHASE_LIST_SOURCE} from './purchase-create-contract.mjs';
import {purchaseSkuCount} from './purchase-contract.mjs';

const origin='https://tc-supply-chain-portal.ele.me';
const prefix='/saas/chain/plan/supply/purchase/order/';
const mainKeys=['supplyOrderId','orderType','buyerMerchantCode','buyerWarehouseCode','sellerMerchantCode',
  'buyerMessage','status','gmtCreate','totalSku','renderSkuTotal','count','totalPrice','outOrderId','executionMainOrderId'];
const rowKeys=['supplyOrderId','supplySubOrderId','buyerMerchantCode','buyerWarehouseCode','sellerMerchantCode','buyerMessage',
  'outOrderId','status','mainOrderStatus','skuCode','count','unitType','unit','inventoryUnit','priceInInventoryUnit','renderPrice'];
const pick=(value,keys)=>Object.fromEntries(keys.filter(k=>Object.hasOwn(value,k)).map(k=>[k,value[k]]));
const unavailable=message=>fail('PURCHASE_DETAIL_PAGE_UNAVAILABLE',message);

// Observe only responses triggered by the normal purchase detail page. Use
// the requested page number as well as the response number to reject stale pages.
export async function readPurchaseDetailPage(ui,{identity,orderId,orderType,expectedRows}){
  if(!sameIdentity(ui.identity,identity))fail('WRONG_IDENTITY','采购详情与原任务账号不一致');
  if(!/^PO\d{18}$/.test(orderId)||orderType!=='3'||!Number.isSafeInteger(expectedRows)||expectedRows<1)
    unavailable('原采购单类型或商品条数无法使用页面明细核验');
  await ui.activate();
  // One bounded probe for the whole PO. On an incomplete page use the
  // original PO's native files, never a second navigation to the same page.
  const until=Date.now()+Math.min(12000,ui.timeoutMs);
  function remaining(){
    const ms=until-Date.now();
    if(ms<=0)unavailable('采购页面明细读取超过核对时限');
    return Math.min(6000,ms);
  }
  async function settled(tasks){
    const all=await Promise.allSettled(tasks);
    const error=all.find(v=>v.status==='rejected')?.reason;
    if(error)throw error;
    return all.map(v=>v.value);
  }
  function waitFor(endpoint,pageIndex=null){
    const timeout=remaining();
    const response=ui.page.waitForResponse(r=>{
      const request=r.request(),url=new URL(request.url());
      if(url.origin!==origin||url.pathname!==prefix+endpoint||request.method()!=='POST')return false;
      try{
        const params=parseResponse(request.postData()||'{}');
        if(params.supplyOrderId!==orderId||params.orderType!==orderType)return false;
        const allowed=pageIndex===null?['supplyOrderId','orderType']:
          ['supplyOrderId','orderType','abnormalTop','pageIndex','pageSize'];
        return Object.keys(params).every(key=>allowed.includes(key))&&
          (pageIndex===null||params.pageIndex===String(pageIndex)&&/^\d+$/.test(params.pageSize));
      }catch{return false;}
    },{timeout}).then(async r=>{
      if(r.status()!==200)unavailable('采购详情未返回成功响应');
      const body=await purchaseBody(r,'采购详情 '+endpoint,remaining());
      let reply;
      try{reply=parseResponse(body);}catch{unavailable('采购详情回包的结构未支持');}
      if(reply?.success!==true||reply.status!==true)unavailable('采购详情回包没有确认成功');
      return {reply,params:parseResponse(r.request().postData())};
    });
    response.catch(()=>{});
    return response;
  }
  const mainTask=waitFor('getMainOrder');
  const firstTask=waitFor('pageQuerySubOrder',1);
  const query=new URLSearchParams({pageType:'DETAIL',supplyOrderId:orderId,orderType});
  const route=SITE+'/#/chain/order/purchaseDetail?'+query;
  const open=ui.page.url()===route?ui.page.reload({waitUntil:'domcontentloaded',timeout:remaining()}):
    ui.page.goto(route,{waitUntil:'domcontentloaded',timeout:remaining()});
  const [header,first]=await settled([mainTask,firstTask,open]);
  if(!header.reply.data||Array.isArray(header.reply.data))unavailable('采购详情主单缺失');
  const pageSize=countValue(first.params.pageSize,'采购明细分页大小');
  if(pageSize<1||pageSize>1000)unavailable('采购明细分页口径未支持');
  const rows=[];
  function includePage(result,index){
    const {reply,params}=result;
    if(countValue(reply.total,'采购明细总行数')!==expectedRows||
      countValue(reply.pageIndex)!==index||countValue(reply.pageSize)!==pageSize||countValue(params.pageSize)!==pageSize||
      !Array.isArray(reply.data)||reply.data.length!==Math.min(pageSize,expectedRows-rows.length)||
      reply.data.some(row=>!row||row.supplyOrderId!==orderId))unavailable('采购明细分页或单号与当前原单不一致');
    rows.push(...reply.data.map(row=>pick(row,rowKeys)));
  }
  includePage(first,1);
  const detail=ui.page.frameLocator('iframe[src*="/order-manage/index.html"][src*="/purchaseDetail"]');
  for(let index=2;rows.length<expectedRows;index++){
    const next=waitFor('pageQuerySubOrder',index);
    const action=ui.click(detail.getByRole('button',{name:new RegExp('^下一页，当前第'+(index-1)+'页$')}).filter({visible:true}),remaining());
    const [page]=await settled([next,action]);
    includePage(page,index);
  }
  return {main:pick(header.reply.data,mainKeys),rows};
}

const isEmpty=v=>v===null||v==='';
function yuan(cents){
  if(typeof cents!=='string'||!/^\d{1,100}$/.test(cents))unavailable('采购金额未返回受支持的整数分口径');
  const padded=cents.padStart(3,'0');
  return decimal(padded.slice(0,-2)+'.'+padded.slice(-2));
}

function listingTotals(candidate){
  return {skuCount:String(purchaseSkuCount(candidate.totalSku)),
    quantity:decimal(candidate.count),amount:yuan(candidate.totalPrice)};
}

export function evidenceFromPurchaseList(p,task,candidate,query,createdDay){
  const id=candidate.supplyOrderId,observed=query?.identity;
  if(observed&&!sameIdentity(observed,p.identity))
    fail('WRONG_IDENTITY','采购列表账号或商家与原导入任务不一致，保留原任务待核');
  if(!/^PO\d{18}$/.test(id)||candidate.orderType!=='3'||candidate.status!=='0'||
    !isEmpty(candidate.outOrderId)||!isEmpty(candidate.executionMainOrderId)||
    !observed||query.warehouseCode!==p.basis.store||
    !Array.isArray(query.orderIds)||query.orderIds.filter(value=>value===id).length!==1||
    !Number.isFinite(Date.parse(query.observedAt)))
    fail('PURCHASE_LIST_PROOF_INCOMPLETE','缺少本次采购列表的单号、店仓或状态凭据');
  const totals=listingTotals(candidate);
  if(purchaseSkuCount(query.orderSkuCounts?.[id])!==Number(totals.skuCount))
    fail('PURCHASE_LIST_PROOF_INCOMPLETE','列表查询与原采购单的商品款数不一致');
  const {accountId,merchantCode}=observed;
  return {proofSource:PURCHASE_LIST_SOURCE,createdDay,identity:{accountId,merchantCode},task,candidates:[id],
    listingStatus:candidate.status,observedAt:query.observedAt,
    main:{orderId:id,store:candidate.buyerWarehouseCode,supplier:candidate.sellerMerchantCode,
      status:'待提交',...totals,externalOrderId:candidate.outOrderId??'',marker:candidate.buyerMessage}};
}

export function evidenceFromPurchaseDetail(p,task,candidate,detail,createdDay){
  const main=detail?.main,id=candidate.supplyOrderId;
  const sameOrder=row=>row?.supplyOrderId===id&&row.buyerMerchantCode===p.identity.merchantCode&&
    row.buyerWarehouseCode===p.basis.store&&row.sellerMerchantCode===p.supplierCode&&isEmpty(row.outOrderId);
  if(!sameOrder(main)||!isEmpty(main.executionMainOrderId)||main.buyerMessage!==p.note||
    main.orderType!=='3'||main.status!=='0'||candidate.status!=='0'||main.gmtCreate!==candidate.gmtCreate)
    unavailable('采购页面主单归属、来源或状态与原任务不一致');
  const totals=listingTotals(candidate),skus=Number(totals.skuCount);
  const mainCount=main.totalSku??main.renderSkuTotal;
  if(purchaseSkuCount(mainCount)!==skus||decimal(main.count)!==totals.quantity||yuan(main.totalPrice)!==totals.amount||
    !Array.isArray(detail.rows)||detail.rows.length!==skus)unavailable('采购主单与详情的款数、数量或金额不一致');
  const subOrders=new Set(),expected=new Map(p.rows.map(row=>[row.sku,row]));
  const rows=detail.rows.map((row,index)=>{
    if(!sameOrder(row)||typeof row.supplySubOrderId!=='string'||!/^\d+$/.test(row.supplySubOrderId)||subOrders.has(row.supplySubOrderId)||
      row.status!=='1'||(row.mainOrderStatus!=null&&row.mainOrderStatus!=='0')||
      (row.buyerMessage!=null&&row.buyerMessage!==''&&row.buyerMessage!==main.buyerMessage)||
      row.unitType!=='INVENTORY'||typeof row.inventoryUnit!=='string'||!row.inventoryUnit.trim()||row.unit!==row.inventoryUnit)
      unavailable('采购子单重复、归属不一致或基础单位口径未支持');
    const price=yuan(row.priceInInventoryUnit),basis=expected.get(row.skuCode);
    if(basis?.unitPrice!==undefined&&decimal(basis.unitPrice)!==price)unavailable('采购商品基础单位单价与付款依据不一致');
    subOrders.add(row.supplySubOrderId);
    // The details response identifies the exact parent for every item. Its
    // buyer note may be empty on individual lines, so keep the verified parent note.
    return {_sourceRow:index+1,orderId:id,store:main.buyerWarehouseCode,supplier:main.sellerMerchantCode,
      status:'待提交',sku:row.skuCode,unit:row.inventoryUnit,quantity:decimal(row.count),price,amount:yuan(row.renderPrice),
      note:main.buyerMessage,subOrderId:row.supplySubOrderId};
  });
  return {proofSource:PURCHASE_DETAIL_SOURCE,createdDay,identity:p.identity,task,candidates:[id],listingStatus:'0',
    main:{orderId:id,store:main.buyerWarehouseCode,supplier:main.sellerMerchantCode,status:'待提交',
      ...totals,externalOrderId:'',marker:main.buyerMessage},
    rows,observedAt:now()};
}
