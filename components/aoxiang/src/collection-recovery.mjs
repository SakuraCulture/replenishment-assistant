import {fail,now} from './common.mjs';
import {tenantKey} from './state.mjs';

// An accepted task may outlive a local collection. Its identity is never discarded.
export function resumableTask(attempt){
  return !!(attempt?.runId&&typeof attempt.taskId==='string'&&attempt.taskId&&
    ['ACCEPTED','RUNNING'].includes(attempt.stage)&&!attempt.additionalTaskIds?.length);
}

export function resumableReview(state,item,independent=false){
  const entries=state.getItems(item.run_id);
  if(entries.length!==1)return false;
  const entry=entries[0],attempt=state.getAttempt(entry.attemptId);
  if(!attempt){
    // rc18 could mark an unsent item for review solely because another batch existed.
    return independent&&entry.stage==='PLANNED'&&item.error?.code==='UNRESOLVED_TASK'&&
      !state.db.prepare('SELECT 1 FROM attempts WHERE item_id=?').get(entry.id);
  }
  return !attempt.additionalTaskIds?.length&&
    (attempt.stage==='CANCELLED_BEFORE_SUBMIT'||attempt.taskId&&
      ['ACCEPTED','RUNNING','FINISHED','DOWNLOADED','VALIDATED','PUBLISHING','SUCCEEDED'].includes(attempt.stage));
}

export function latestItemAttempt(state,itemId){
  const row=state.db.prepare("SELECT payload FROM attempts WHERE item_id=? ORDER BY json_extract(payload,'$.createdAt') DESC,rowid DESC LIMIT 1").get(itemId);
  return row?JSON.parse(row.payload):null;
}

export function provenUnsent(attempt){
  return attempt?.stage==='CANCELLED_BEFORE_SUBMIT'&&!attempt.taskId&&!attempt.additionalTaskIds?.length&&
    ['EXPORT_NOT_DISPATCHED','PAUSED_BEFORE_DISPATCH'].includes(attempt.errorCode);
}

export async function recoverExportReceipt({state,adapter,run,attempt,code}){
  const from=Date.parse(attempt.createdAt),baseline=Date.parse(attempt.baseline?.observedAt);
  const through=Date.parse(attempt.submissionUnknownAt||run.updatedAt);
  if(!Array.isArray(attempt.baseline?.taskIds)||!(baseline<=from+1000&&from-baseline<=30000&&from<=through&&through-from<=120000))
    fail('SUBMISSION_UNKNOWN','缺少原导出时点或基线，仍待核对平台受理');
  if(!attempt.submissionUnknownAt){
    attempt={...attempt,submissionUnknownAt:new Date(through).toISOString()};
    state.putAttempt(attempt);
  }
  const candidates=await adapter.originalExportHistory({code,from:Math.floor(Math.max(from,baseline)/1000)*1000,through});
  const current=state.getAttempt(attempt.id);
  // A late native receipt takes precedence over a read-only history search.
  if(current.taskId||current.additionalTaskIds?.length)return current;

  const baselineIds=new Set(attempt.baseline.taskIds),key=tenantKey(attempt);
  const otherClaim=state.db.prepare("SELECT 1 FROM attempts WHERE tenant_key=? AND task_id=? AND id<>? UNION ALL SELECT 1 FROM imported_pending WHERE tenant_key=? AND json_extract(payload,'$.taskId')=? LIMIT 1");
  const possible=candidates.filter(row=>!baselineIds.has(row.taskId)&&!otherClaim.get(key,row.taskId,attempt.id,key,row.taskId)&&
    (!row.scope||row.scope.buyerWarehouseCodeList.includes(attempt.buyerWarehouseCode)));
  if(possible.length!==1||possible[0].scope?.buyerWarehouseCodeList.length!==1||possible[0].scope.extraKeys.length){
    const reviewResult=possible.length?'ambiguous':'not_found';
    const message=possible.length?'历史有候选记录，但无法唯一核实门店或范围':'历史未找到可归属的原任务';
    fail('SUBMISSION_UNKNOWN',message,{reviewResult,checkedAt:now(),knownScope:possible.filter(row=>row.scope).length,unknownScope:possible.filter(row=>!row.scope).length});
  }
  const match=possible[0];
  state.recordReceipt({intentId:attempt.id,taskId:match.taskId,code,scope:match.scope,acceptedAt:match.startedAt,observedAt:now(),source:'history'});
  return state.getAttempt(attempt.id);
}
