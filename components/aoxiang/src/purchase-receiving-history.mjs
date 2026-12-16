// A later blank void is not proof that a previously observed delivery disappeared.
// Keep the first conflicting observation and its manifest, never a synthetic receipt.
import fs from 'node:fs';
import path from 'node:path';
import {sha256} from './common.mjs';

const fields=['receivedSkuCount','receivedQuantity','receivedAmount'];
const nonzero=row=>row&&fields.some(k=>row[k]!=null&&row[k]!==''&&!/^0+(?:\.0+)?$/.test(String(row[k])));
const delivered=row=>row&&(/部分入库|部分收货|已入库|已收货|已完成/.test(row.status)||nonzero(row));

export function receivingEvidence(o,manifest){
  const main=o.main??o,detail=o.rows?.find(delivered);
  if(!delivered(main)&&!detail)return null;
  const line=detail??main;
  return {runId:o.runId,observedAt:o.observedAt,status:main.status,manifest,
    receivedSkuCount:main.receivedSkuCount,receivedQuantity:main.receivedQuantity,
    receivedAmount:main.receivedAmount,...(detail?{sku:line.sku,detailQuantity:line.receivedQuantity,detailAmount:line.receivedAmount}:{})};
}

// Older releases kept the most recent summary, but each successful observation
// still has its own run and file. Check only this PO and only on upgrade/rebuild.
export function priorReceiving(db,r){
  if(r.receivingEvidence)return r.receivingEvidence;
  if(r.summary){
    const known=receivingEvidence(r.summary,r.manifest);
    if(known)return known;
  }
  if(r.receiptTrailVersion===1)return null;
  if(!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='purchase_receipt_events'").get())
    return {unresolved:true};
  const events=db.prepare('SELECT sequence,payload FROM purchase_receipt_events WHERE id=? ORDER BY sequence').all(r.id);
  const root=path.join(path.dirname(db.location()),'receipt-observations');
  let runId,seen=0,snapshots=0;
  for(const row of events){
    if(row.sequence!==++seen)return {unresolved:true};
    const event=JSON.parse(row.payload);
    if(event.kind==='RUN_ATTACHED')runId=event.runId;
    if(event.kind!=='SNAPSHOT_SAVED')continue;
    snapshots++;
    if(event.state==='VOIDED_REVIEW'||event.state==='SYNCED'||event.state==='READY')
      return {runId,status:event.state,unresolved:true};
    try{
      if(!runId||!/^[-\w.]+$/.test(runId))throw Error();
      const file=[runId+'-status-v2.json',runId+'.json'].map(n=>path.join(root,n)).find(f=>fs.existsSync(f));
      const bytes=fs.readFileSync(file),o=JSON.parse(bytes.toString('utf8'));
      if(o.runId!==runId||o.purchaseId!==r.id||o.orderId!==r.scope.orderId||!o.main||!Array.isArray(o.rows)||!o.rows.length)throw Error();
      if(r.manifest?.file&&path.basename(r.manifest.file)===path.basename(file)&&sha256(bytes)!==r.manifest.sha256)throw Error();
      const evidence=receivingEvidence(o,{file,sha256:sha256(bytes)});
      if(evidence)return evidence;
    }catch{return {runId,unresolved:true};}
  }
  return (seen!==r.sequence||r.summary&&!snapshots)?{unresolved:true}:null;
}
