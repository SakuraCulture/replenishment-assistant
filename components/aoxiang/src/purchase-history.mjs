import {canonical,fail,sameIdentity} from './common.mjs';

const valid=s=>typeof s==='string'&&!!s.trim()&&s===s.trim();
export const sameMerchant=(a,b)=>valid(a?.merchantCode)&&a.merchantCode===b?.merchantCode;

// Read capability only. Never use this for a new template, intent or upload.
// The saved identity remains the author of the original command and its evidence.
export function historyAccess(p,config,freshReader=false){
  const actor=config?.tenantBinding,b=p.basis,original=p.identity;
  if(valid(actor?.merchantCode)&&!sameMerchant(original,actor))
    fail('PURCHASE_MERCHANT_CHANGED','业务主体与原采购单不同，请切换到原商家有权限的账号，原任务保留');
  if((!config?.enabled&&!freshReader)||!valid(actor?.accountId)||!valid(actor?.merchantCode))
    fail('PURCHASE_ACCESS_REQUIRED','请登录有原采购单查询权限的翱象账号，原任务保留');
  if(!valid(p.id)||!valid(b?.store)||!valid(b.number)||!valid(b.warehouse)||p.target?.buyerWarehouseCode!==b.store||!valid(p.supplierCode))
    fail('PURCHASE_HISTORY_SCOPE','原采购单、仓、门店或供应商依据不完整，需核对原单');
  const matches=(config.targets||[]).filter(t=>t.buyerWarehouseCode===b.store);
  if(matches.length>1)fail('PURCHASE_HISTORY_SCOPE','门店编码重复，请先核对原店与采购单');
  // A catalogue can be incomplete. A code-only lookup is allowed, but only
  // a platform response for this merchant, store and order proves access.
  return {actor:{accountId:actor.accountId,merchantCode:actor.merchantCode},
    store:b.store,supplier:p.supplierCode,name:matches[0]?.displayName||p.target.displayName,
    purchase:p.id,oid:b.oid,warehouse:b.warehouse,original,requireVisibility:!matches.length||!config.enabled,
    loginVerified:freshReader};
}

export function ownsRun(r,p){
  if(!sameMerchant(r?.identity,p.identity)||r.target?.buyerWarehouseCode!==p.basis.store)return false;
  if(!r.hostPurchaseId&&!r.hostOrderId&&!r.hostWarehouse)return sameIdentity(r.identity,p.identity);
  return r.hostPurchaseId===p.id&&r.hostOrderId===p.basis.oid&&r.hostWarehouse===p.basis.warehouse;
}

export function verifyHistoryRun(r,h){
  if(!h)return;
  if(!valid(h.orderId)||r.orderId!==h.orderId||r.target?.buyerWarehouseCode!==h.store||
      r.dateBasis!=='created'||!sameMerchant(r.identity,h.actor)||
      !ownsRun(r,{identity:h.original,id:h.purchase,basis:{store:h.store,oid:h.oid,warehouse:h.warehouse}}))
    fail('PURCHASE_HISTORY_SCOPE','原采购查询与当前仓单、商家、门店或采购单不一致，已停止');
  if(r.query)verifyHistoryQuery(r.query,h,r.query.identity);
}

export function verifyHistoryQuery(q,h,expected=h.actor){
  if(!sameMerchant(expected,h.actor)||!sameIdentity(q?.identity,expected)||!valid(expected?.accountId)||
      q.warehouseCode!==h.store||q.total!==1||q.orderIds?.length!==1||q.orderIds[0]!==h.orderId)
    fail('PURCHASE_HISTORY_SCOPE','未唯一核实原商家、门店及采购单，已停止核对');
  const fact=q.orderFacts?.[h.orderId];
  if(fact?.merchant&&fact.merchant!==h.actor.merchantCode)
    fail('PURCHASE_MERCHANT_CHANGED','原采购主体不一致，请切换到原商家有权限的账号');
  if(fact?.supplier&&fact.supplier!==h.supplier)
    fail('PURCHASE_SUPPLIER_CHANGED','原采购单供应商编码不一致，请核对原单');
  if(h.platformKey&&fact?.key&&fact.key!==h.platformKey)
    fail('PURCHASE_HISTORY_SCOPE','平台采购记录标识与原采购不同，请核对原单');
  if(h.createdDay&&fact?.createdDay&&fact.createdDay!==h.createdDay)
    fail('PURCHASE_HISTORY_SCOPE','原采购单平台制单日不一致，请核对原单');
}

export function verifyReceiptLink(record,c){
  const p=c?.intent,b=c?.binding,s=record?.scope;
  if(!b||c.state!=='BOUND'||!s||!valid(s.orderId)||record.id!==p.id||c.id!==p.id||
      s.orderId!==b.orderId||s.store!==p.basis.store||s.supplier!==p.supplierCode||
      !sameIdentity(s.identity,p.identity)||canonical(record.basis)!==canonical(p.basis)||
      (b.taskId&&b.taskId!==c.receipt?.taskId)||(c.verification?.orderId&&c.verification.orderId!==b.orderId)||
      (record.platformKey&&c.evidence?.platformKey&&record.platformKey!==c.evidence.platformKey))
    fail('RECEIPT_BINDING_CHANGED','原采购单、原任务与签发修订依据不一致，请核对原单');
}
