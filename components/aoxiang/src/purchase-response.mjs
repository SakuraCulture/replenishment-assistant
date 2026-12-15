import {bounded,fail,parseResponse} from './common.mjs';

// Both the durable receipt observer and the click continuation see the same
// Response. Start reading in the response event; never read it again after a
// navigation has retired its protocol resource. Do not retain page bodies in logs.
const bodies=new WeakMap();
export function purchaseBody(response,stage,timeout=10000){
  if(!bodies.has(response)){
    const pending=(async()=>{
      try{
        return await bounded(response.text(),Math.min(10000,timeout),'PURCHASE_RESPONSE_TIMEOUT','采购页面响应读取超时');
      }catch(error){
        const lost=/Network\.getResponseBody|No resource with given identifier|navigated away from/i.test(String(error?.message));
        fail('PURCHASE_RESPONSE_LOST','采购页面响应未读完整，已保留原任务',{
          stage,cause:lost?'Network.getResponseBody':error.code||error.name||'READ_FAILED'});
      }
    })();
    pending.catch(()=>{});
    bodies.set(response,pending);
  }
  return bodies.get(response);
}

export async function readAfterAction(ui,endpoint,stage,action){
  const timeout=Math.min(ui.timeoutMs,10000);
  // Bind to the request issued by this action, not a previous page's late response.
  const sent=ui.page.waitForRequest(r=>ui.isBusinessResponse(r,endpoint),{timeout});
  const reading=sent.then(async request=>{
    const response=await bounded(request.response(),timeout,'PURCHASE_QUERY_TIMEOUT','采购查询未取得响应');
    if(!response)fail('PURCHASE_RESPONSE_LOST','采购查询中断，保留原任务',{stage});
    const body=await purchaseBody(response,stage,timeout);
    if(response.status()!==200)fail('PURCHASE_QUERY_FAILED','采购查询响应异常',{stage,status:response.status()});
    return {request,response,j:parseResponse(body)};
  });
  const [clicked,seen]=await Promise.allSettled([Promise.resolve().then(action),reading]);
  if(clicked.status==='rejected')throw clicked.reason;
  if(seen.status==='rejected')throw seen.reason;
  return seen.value;
}
