import {SITE,EXPORT_CODE,parseResponse,idValue,countValue,fail,wait,sameIdentity,bounded} from './common.mjs';
import platformProfile from '../assets/platform-profile.json' with {type:'json'};

const LOGIN='/account/session/getLoginInfo';
const QUERY='/saas/chain/plan/replenish/advice/query';
const TASKS='/ebai/gei/task/list';
const CREATE='/ebai/gei/create/export/task';
const REPLENISH=SITE+'/#/replenish/list';
const QUERY_RETRYABLE=new Set(['QUERY_SCOPE_MISMATCH','QUERY_REQUEST_MISSING','UI_ACTION_TIMEOUT','AMBIGUOUS_CONTROL','CONTROL_DISABLED','AMBIGUOUS_TARGET','TimeoutError']);

function historyStart(value){
  const s=String(value??'');
  if(/^\d{13}$/.test(s))return Number(s);
  if(/^\d{10}$/.test(s))return Number(s)*1000;
  if(/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(s))
    return Date.parse(s.replace(' ','T')+'+08:00');
  return /(?:Z|[+-]\d{2}:\d{2})$/.test(s)?Date.parse(s):NaN;
}
function historyScope(value){
  try{
    const params=typeof value==='string'?parseResponse(value):value;
    const query=params?.query??params;
    const scope=typeof query==='string'?parseResponse(query):query;
    const codes=scope?.buyerWarehouseCodeList;
    if(!Array.isArray(codes)||!codes.length||codes.some(code=>typeof code!=='string'||!code))return null;
    return {buyerWarehouseCodeList:codes,extraKeys:Object.keys(scope).filter(k=>k!=='buyerWarehouseCodeList')};
  }catch{return null;}
}

function loginReadFrom(request){
  const method=request.method?.();
  if(!['GET','POST'].includes(method))return null;
  const url=new URL(request.url());
  if(url.pathname!==LOGIN||url.search)return null;
  const body=request.postData?.()?.trim();
  if(method==='POST'&&body&&!/^\{\s*\}$/.test(body))return null;
  return {url:url.href,method};
}

function storeSelection({expected}={}){
  const select=document.querySelector('#buyerWarehouseCodeList')?.closest('.ant-select');
  if(!select)return null;
  const names=[];
  for(const tag of select.querySelectorAll('.ant-select-selection-item')){
    const overflow=tag.closest('.ant-select-selection-overflow-item-rest');
    if(overflow){
      if(overflow.getBoundingClientRect().height&&getComputedStyle(overflow).opacity!=='0')names.push(null);
      continue;
    }
    names.push((tag.querySelector('.ant-select-selection-item-content')||tag).textContent.trim());
  }
  return expected?names.length===expected.length&&names.every((name,index)=>name===expected[index]):names;
}
function identityDetails(error,phase,timeoutMs){
  const diagnostic=String(error.message||error).replace(/https?:\/\/[^\s]+/g,value=>{try{const u=new URL(value);return u.origin+u.pathname;}catch{return '[页面地址]';}}).slice(0,1800);
  return {phase,cause:error.name||'Error',timeout_ms:timeoutMs,diagnostic};
}
export async function guardedClick(locator,timeout=15000){
  try{
  let matches=await locator.count();
  if(matches>1)fail('AMBIGUOUS_CONTROL','页面控件未唯一定位，停止操作',{control:locator.toString(),matches});
  await locator.waitFor({state:'visible',timeout});
  matches=await locator.count();
  if(matches!==1)fail('AMBIGUOUS_CONTROL','页面控件未唯一定位，停止操作',{control:locator.toString(),matches});
  if(!await locator.isEnabled())fail('CONTROL_DISABLED','页面控件暂不可用');
  // UI.activate keeps only the tool-owned target's rendering active. A failed
  // click is never automatically replayed: the coordinator preserves UNKNOWN.
  await locator.click({timeout});
  }catch(e){if(e.name==='TimeoutError')fail('UI_ACTION_TIMEOUT','页面控件点击超时，可能未就绪、菜单收起或被遮挡；原任务已保留，结果待核时不会重发',{control:locator.toString(),diagnostic:e.message.replace(/\x1b\[[0-9;]*m/g,'')});throw e;}
}
// The only write is dispatched synchronously after the final visibility check.
// An exception after entering evaluate is ambiguous and must NEVER authorize replay.
export async function dispatchExportOption(locator,timeout=15000){
  try{
    await locator.waitFor({state:'visible',timeout});
    if(await locator.count()!==1)fail('AMBIGUOUS_CONTROL','导出选项不唯一，未提交');
    if(!await locator.isEnabled())fail('CONTROL_DISABLED','导出选项不可用，未提交');
  }catch(e){fail('EXPORT_NOT_DISPATCHED','导出菜单尚未就绪，本次未点击提交；可以继续原采集任务',{cause:e.code||e.name});}
  const dispatched=await locator.evaluate(e=>{
    const r=e.getBoundingClientRect(),s=getComputedStyle(e);
    if(!e.isConnected||!r.width||!r.height||s.visibility==='hidden'||s.display==='none'||e.matches(':disabled')||e.closest('[aria-disabled="true"]'))return false;
    const top=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
    if(!top||!e.contains(top))return false; // Never click through another dialog.
    e.dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true,view:window}));return true;
  });
  if(!dispatched)fail('EXPORT_NOT_DISPATCHED','导出菜单已收起，本次未点击提交；可以继续原采集任务');
}
export function identityFrom(j) {
  if(j.status!==true||j.success!==true||!j.data?.account||!j.data?.user)fail('WAIT_LOGIN','请在所选Edge配置中完成翱象登录');
  const a=j.data.account,u=j.data.user;
  const accountId=idValue(a.accountId,'账号ID');
  if(accountId!==idValue(u.accountId,'用户账号ID'))fail('IDENTITY_INCONSISTENT','平台返回的账号隔离域不一致');
  return {accountId,userId:idValue(u.userId,'用户ID'),merchantCode:idValue(u.merchantCode,'商家编码'),displayName:String(u.merchantName||a.accountName||u.merchantCode)};
}
export function safeTask(t) {
  let fileObject=null;try {const u=new URL(t.fileUrl);fileObject=u.origin+u.pathname;}catch{}
  let downloadHost=null;try{downloadHost=new URL(t.fileUrl).host;}catch{}
  return {taskId:String(t.taskId),taskStatus:t.taskStatus,successCount:t.successCount??null,failCount:t.failCount??null,startTime:t.startTime??null,doneTime:t.doneTime??null,code:t.code??t.taskCode??null,downloadHost,fileObject};
}
export class AoxiangUI {
  constructor(page,{timeoutMs=30000,focusSession=null,onPhase=()=>{}}={}){
    this.page=page;this.identity=null;this.lastIdentityError=null;this.taskCache=new Map();this.lastQuery=null;this.observations=[];this.receipts=[];this.spentIntents=new Set();this.requestIntents=new WeakMap();
    this.timeoutMs=timeoutMs;page.setDefaultTimeout(timeoutMs);page.setDefaultNavigationTimeout(timeoutMs);
    this.focusSession=focusSession;
    this.onPhase=onPhase;
    this.exportNotice=page.getByRole('dialog').filter({hasText:/正在导出数据|请点击\s*历史记录\s*查看结果/});
    this.noticeDismissals=0;
    this.requestListener=r=>{
      if(!this.isBusinessResponse(r,CREATE))return;
      this.requestIntents.set(r,this.activeIntentId||null);
      if(this.activeIntentId)this.activeIntentDispatched=true;
    };
    page.on('request',this.requestListener);
    this.listener=async r=>{
      try {
        const u=new URL(r.url());
        for(const p of [LOGIN,QUERY,TASKS,CREATE])if(u.pathname.endsWith(p))this.observations.push({host:u.host,path:u.pathname,status:r.status()});
        if(this.isBusinessResponse(r,CREATE)){
          const response=parseResponse(await r.text()),request=parseResponse(r.request().postData()||'{}');
          if(response.success===true&&response.data?.taskId){
            let scope;try{scope=typeof request.query==='string'?parseResponse(request.query):request.query;}catch{}
            const safeScope={buyerWarehouseCodeList:Array.isArray(scope?.buyerWarehouseCodeList)?scope.buyerWarehouseCodeList:[],extraKeys:Object.keys(scope||{}).filter(k=>k!=='buyerWarehouseCodeList')};
            const receipt={intentId:this.requestIntents.get(r.request())||null,taskId:String(response.data.taskId),code:request.code,scope:safeScope,acceptedAt:new Date().toISOString()};
            this.receipts.push(receipt);this.onReceipt?.(receipt);
          }
        }
        if(this.isBusinessResponse(r,QUERY)){
          const j=parseResponse(await r.text());this.lastObservedQuery={request:parseResponse(r.request().postData()||'{}'),status:j.status??j.success,total:j.total};
        }
        if(!this.isBusinessResponse(r,LOGIN))return;
        try{this.identity=identityFrom(parseResponse(await r.text()));this.lastIdentityError=null;}catch(e){this.identity=null;this.lastIdentityError=e;}
      }catch{}
    };page.on('response',this.listener);
  }
  isBusinessResponse(r,p){try{const u=new URL(r.url());return platformProfile.businessOrigins.includes(u.origin)&&u.pathname.endsWith(p);}catch{return false;}}
  waitResponse(p,timeout=this.timeoutMs,match=()=>true){const w=this.page.waitForResponse(r=>this.isBusinessResponse(r,p)&&match(r),{timeout});w.catch(()=>{});return w;}
  async identityAfter(action){
    const sent=this.page.waitForRequest(r=>this.isBusinessResponse(r,LOGIN),{timeout:this.timeoutMs}).catch(error=>{
      fail('IDENTITY_RESPONSE_TIMEOUT','当前页面未发出新的登录身份查询，尚未完成核验；未创建本次导出',identityDetails(error,'等待身份请求',this.timeoutMs));
    });sent.catch(()=>{});
    // Consume the exact observed response immediately, before the navigation/action
    // completes: Chromium can discard its body on a subsequent redirect/reload.
    const identity=sent.then(async request=>{
      const response=await bounded(request.response(),this.timeoutMs,'IDENTITY_RESPONSE_TIMEOUT','本次身份查询没有取得响应');
      if(!response)fail('IDENTITY_RESPONSE_TIMEOUT','本次身份查询失败');
      const identity=identityFrom(parseResponse(await bounded(response.text(),this.timeoutMs,'IDENTITY_RESPONSE_TIMEOUT','本次身份响应未读取完成')));
      const url=request.method?.()==='GET'?new URL(request.url()):null;
      this.loginReadUrl=url&&!url.search?url.href:null;
      this.loginRead=loginReadFrom(request);
      return identity;
    }).catch(error=>{
      if(error.code==='IDENTITY_RESPONSE_TIMEOUT'&&!error.details)
        fail(error.code,error.message,identityDetails(error,'读取身份响应',this.timeoutMs));
      throw error;
    });identity.catch(()=>{});
    await action();return identity;
  }
  async open(expected){
    await this.activate();
    this.identity=null;this.lastIdentityError=null;this.loginRead=null;this.lastQuery=null;this.taskCache=new Map();
    const target=REPLENISH,navigation={waitUntil:'domcontentloaded',timeout:this.timeoutMs};
    try{
      let sameDocument=false;
      try{const current=new URL(this.page?.url?.()||''),destination=new URL(target);sameDocument=current.origin===destination.origin&&current.pathname===destination.pathname&&current.search===destination.search;}catch{}
      this.onPhase?.(sameDocument?'当前页面已打开，正在刷新页面并读取当前登录身份；尚未创建导出':'正在打开补货建议页并读取当前登录身份；尚未创建导出');
      // A hash-only SPA navigation does not request getLoginInfo again. Reload
      // the already-open document under a fresh listener instead of waiting for
      // an identity request that will never be sent. No cached identity is used.
      if(sameDocument&&this.page.url()!==target)await this.page.goto(target,navigation);
      this.identity=await this.identityAfter(()=>sameDocument?this.page.reload(navigation):this.page.goto(target,navigation));
    }catch(e){if(e.code)throw e;fail('IDENTITY_CHECK_FAILED','打开翱象页面或读取当前登录身份未完成；原连接保留，未创建本次导出',identityDetails(e,'页面导航或身份响应读取',this.timeoutMs));}
    if(expected&&!sameIdentity(this.identity,expected))fail('WRONG_IDENTITY','当前Edge登录的翱象账号/商家与配置不符');
    this.onPhase?.('已读取当前登录，正在等待补货建议页加载；尚未创建导出');
    try{await this.page.locator('#buyerWarehouseCodeList').waitFor({state:'visible',timeout:this.timeoutMs});}
    catch(e){fail('IDENTITY_CHECK_FAILED','已读取登录身份，但补货建议页面尚未就绪；请检查页面加载或访问权限，未创建本次导出',identityDetails(e,'补货建议页就绪',this.timeoutMs));}
    return this.identity;
  }
  async verifyIdentity(expected=this.identity,{preserveHistory=false}={}){
    if(this.page.url()!==REPLENISH||!await this.page.locator('#buyerWarehouseCodeList').isVisible())
      return this.open(expected);
    // This endpoint reads identity. The native page may issue an empty JSON
    // POST; reuse that contract and let Edge supply the current credentials.
    const body=this.loginRead?await this.page.evaluate(async ({url,method,timeout})=>{
      try{
        const json=method==='POST'?{headers:{'Content-Type':'application/json'},body:'{}'}:{};
        const response=await fetch(url,{method,...json,credentials:'include',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(timeout)});
        return response.ok?await response.text():null;
      }catch{return null;}
    },{...this.loginRead,timeout:this.timeoutMs}).catch(()=>null):null;
    if(this.page.url()!==REPLENISH)return this.open(expected);
    if(body===null){
      this.taskCache.clear();
      if(preserveHistory)
        fail('IDENTITY_CHECK_FAILED','历史记录内未能核验当前登录。原任务已保留，请核验翱象连接后继续');
      return this.open(expected);
    }
    this.identity=null;
    this.identity=identityFrom(parseResponse(body));
    if(expected&&!sameIdentity(this.identity,expected))fail('WRONG_IDENTITY','翱象账号/商家发生变化');
    return this.identity;
  }
  async inspect(){
    return this.page.evaluate(()=>{
      const container=document.querySelector('#suggestTable');
      return {route:location.hash,ready:document.readyState,
        inputs:[...document.querySelectorAll('input')].filter(e=>e.getBoundingClientRect().width).map(e=>({id:e.id,type:e.type,placeholder:e.placeholder,value:/^buyerWarehouse/.test(e.id)?e.value:'[未采集]',checked:e.checked})),
        buttons:container?[...container.querySelectorAll('button')].map(e=>({text:e.innerText.trim(),disabled:e.disabled})):[],
        tabs:container?[...container.querySelectorAll('.ant-tabs-tab')].map(e=>({text:e.innerText.trim(),active:e.classList.contains('ant-tabs-tab-active')})):[],
        dialogs:[...document.querySelectorAll('[role=dialog]')].filter(e=>e.getBoundingClientRect().width).map(e=>e.getAttribute('aria-label')||e.querySelector('.ant-modal-title')?.textContent||''),
        headers:container?[...container.querySelectorAll('thead th')].map(e=>e.innerText.trim()):[]};
    });
  }
  historyDialog(){return this.page.getByRole('dialog',{name:'历史记录',exact:true});}
  firstHistoryPage(modal){return modal.locator('.ant-pagination-item-1:not(.ant-pagination-item-active)');}
  async history({firstPage=true}={}){
    await this.activate();
    if(!this.identity)fail('WAIT_LOGIN','尚未核验翱象身份');
    const modal=this.historyDialog();
    if(!await modal.isVisible()){
      this.taskCache.clear();
      return this.readHistoryPage(modal,this.page.locator('#suggestTable').getByRole('button',{name:'历史记录',exact:true}));
    }
    const first=this.firstHistoryPage(modal);
    const count=firstPage?await first.count():0;
    if(count>1)fail('AMBIGUOUS_CONTROL','历史记录第一页入口不唯一，未继续');
    return this.readHistoryPage(modal,count===1?first:modal.getByRole('button',{name:'刷新列表',exact:true}));
  }
  async readHistoryPage(modal,control){
    const response=this.waitResponse(TASKS);
    await this.click(control);
    const raw=await response;
    const j=parseResponse(await raw.text());
    if(j.success===false||j.status===false||!Array.isArray(j.data))fail('TASK_LIST_FAILED','未取得有效导出历史');
    await modal.waitFor({state:'visible',timeout:15000});
    for(const t of j.data)this.taskCache.set(String(t.taskId),t);
    return {data:j.data,total:countValue(j.total,'历史任务数'),request:parseResponse(raw.request().postData()||'{}')};
  }
  async originalExportHistory({code,from,through},expectedIdentity=this.identity){
    await this.verifyIdentity(expectedIdentity,{preserveHistory:true});
    const modal=this.historyDialog(),seen=new Set(),candidates=[];
    let page=await this.history(),previous=Infinity;
    const total=page.total;
    for(let pages=1;pages<=100;pages++){
      if(total!==page.total||(!page.data.length&&seen.size<total))break;
      for(const task of page.data){
        const id=String(task.taskId||''),started=historyStart(task.startTime);
        if(!id||seen.has(id)||!Number.isFinite(started)||started>previous)
          fail('SUBMISSION_UNKNOWN','历史记录分页或时间无法完整核对，保留原导出待核');
        seen.add(id);previous=started;
        if(started>=from&&started<=through&&(task.code||task.taskCode)===code){
          const nativeNumber=/^\d+$/.test(id);
          const typedId=id.startsWith('GEI@'+code+'@')&&/^GEI@[A-Z0-9-]+@\d{12}@\d+$/.test(id);
          if(!nativeNumber&&!typedId)
            fail('SUBMISSION_UNKNOWN','历史记录任务编号无法核实，保留原导出待核');
          candidates.push({taskId:id,scope:historyScope(task.params),startedAt:new Date(started).toISOString()});
        }
      }
      if(seen.size===total||previous<from)return candidates;
      const next=modal.locator('.ant-pagination-next:not(.ant-pagination-disabled)');
      if(pages===100||await next.count()!==1)break;
      page=await this.readHistoryPage(modal,next);
    }
    fail('SUBMISSION_UNKNOWN','历史记录未覆盖原导出时段，保留原导出待核');
  }
  async findTask(taskId,expectedIdentity=this.identity,{refresh=false}={}){
    idValue(taskId,'任务ID');
    await this.verifyIdentity(expectedIdentity,{preserveHistory:true});
    const modal=this.historyDialog(),first=this.firstHistoryPage(modal);
    const covered=this.taskCache.get(taskId);
    if(!refresh&&covered?.taskStatus==='FINISHED'&&covered.fileUrl&&await modal.isVisible())return covered;
    let {data,total}=await this.history({firstPage:false});let seen=data.length,pages=1;
    let found=data.find(t=>String(t.taskId)===taskId);
    // Check the open page first. If the task moved or is elsewhere, search from
    // page one inside the same dialog so earlier pages cannot be missed.
    if(!found&&await first.count()){
      ({data,total}=await this.readHistoryPage(modal,first));
      seen=data.length;found=data.find(t=>String(t.taskId)===taskId);
    }
    while(!found&&seen<total&&pages<100){
      const next=modal.locator('.ant-pagination-next:not(.ant-pagination-disabled)');if(await next.count()!==1)break;
      ({data,total}=await this.readHistoryPage(modal,next));
      if(!data.length)break;
      pages++;seen+=data.length;found=data.find(t=>String(t.taskId)===taskId);
    }
    if(!found)fail('TASK_NOT_FOUND','历史记录中尚未定位原任务；不能据此重新提交',{taskId,pages,seen,total});
    if(!sameIdentity(this.identity,expectedIdentity))fail('WRONG_IDENTITY','历史记录登录身份变化，保留原任务');
    return found;
  }
  async click(locator,timeout=this.timeoutMs){await this.activate();return guardedClick(locator,timeout);}
  async closeHistory(){const modal=this.historyDialog();this.taskCache.clear();if(await modal.isVisible()){await this.click(modal.getByRole('button',{name:'Close',exact:true}));await modal.waitFor({state:'hidden',timeout:15000});}}
  async activate(){
    if(!this.focusSession){
      this.focusSession=await this.page.context().newCDPSession(this.page);
      await this.focusSession.send('Emulation.setFocusEmulationEnabled',{enabled:true});
    }
    if(!this.noticeGuardInstalled){
      // A receipt can arrive before React mounts its post-export notice. Handle
      // that known notice during actionability checks, including late overlays.
      // Export confirmations and unrelated dialogs never match this locator.
      await this.page.addLocatorHandler(this.exportNotice,async notice=>{
        await guardedClick(notice.getByRole('button',{name:/^我\s*知\s*道\s*了$/}),this.timeoutMs);
        this.noticeDismissals++;
      });
      this.noticeGuardInstalled=true;
    }
  }
  async querySingle(code,name,expectedIdentity=this.identity){
    if(code!==null)idValue(code,'接收仓编码');if(typeof name!=='string'||!name)fail('TARGET_NAME_MISSING','请指定已核对的仓店名称');
    this.lastQuery=null;
    await this.verifyIdentity(expectedIdentity);
    let firstFailure;
    for(let attempt=0;;attempt++){
      try{return await this.queryStore(code,name);}
      catch(e){
        const cause=e.code||e.name;
        if(!QUERY_RETRYABLE.has(cause))throw e;
        const detail={cause,...e.details};
        if(attempt)fail('QUERY_NOT_DISPATCHED','门店筛选或查询重试后仍未核验通过，尚未提交导出；可沿原采集重试该店',
          {name,expectedStoreCode:code,firstFailure,retryFailure:detail});
        firstFailure=detail;
        this.onPhase?.(name+'筛选或查询未核验通过，正在重新进入补货建议页，只重试查询一次');
        await this.open(expectedIdentity);
      }
    }
  }
  async waitForStoreSelection(expected){
    try{await this.page.waitForFunction(storeSelection,{expected},{timeout:Math.min(4000,this.timeoutMs)});}
    catch(e){
      if(e.name!=='TimeoutError')throw e;
      fail('QUERY_SCOPE_MISMATCH','门店筛选未达到预期',{expectedStores:expected,actualStores:await this.page.evaluate(storeSelection)});
    }
  }
  async filterButton(form,name){
    const local=form.getByRole('button',{name});
    return await local.count()?local:this.page.getByRole('button',{name});
  }
  async queryStore(code,name){
    await this.closeHistory();
    const input=this.page.locator('#buyerWarehouseCodeList');
    await input.waitFor({state:'visible'});
    const form=input.locator('xpath=ancestor::form[1]');
    const reset=await this.filterButton(form,/^重\s*置$/);
    if(await reset.count()===1)await this.click(reset);
    else{
      const selector=input.locator('xpath=ancestor::*[contains(concat(" ",normalize-space(@class)," ")," ant-select ")][1]');
      const remove=selector.locator('.ant-select-selection-item-remove').filter({visible:true});
      // Some layouts omit Reset. Use only the native remove controls in this
      // selector, with the original number of values as the action bound.
      const values=await this.page.evaluate(storeSelection);
      for(let remaining=values?.length||0;remaining>0&&await remove.count();remaining--)await this.click(remove.first());
    }
    await this.waitForStoreSelection([]);
    await this.click(input);
    // On a cold entry the selector's directory and the reset render can lag
    // behind the input. Wait for real native choices before applying the search.
    await input.fill('');await this.page.locator('.ant-select-tree-treenode').filter({visible:true}).first().waitFor({state:'visible',timeout:this.timeoutMs});
    const group=[...name.matchAll(/[（(]([^（）()]+)[）)]/g)].at(-1)?.[1];
    const searchTerm=group?.replace(/(?:门店|店|仓)$/,'')||name;await input.fill(searchTerm);
    const escape=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
    const title=this.page.locator('.ant-select-tree-title').filter({hasText:new RegExp('^'+escape(name)+'$')});
    await title.first().waitFor({state:'visible',timeout:this.timeoutMs});
    if(await title.count()!==1)fail('AMBIGUOUS_TARGET','仓店名称未唯一匹配，不能选择第一个候选');
    const node=title.locator('xpath=ancestor::*[contains(@class,"ant-select-tree-treenode")][1]');
    const check=node.locator('.ant-select-tree-checkbox');
    if(!(await check.getAttribute('class')||'').includes('checkbox-checked'))await this.click(check);
    await input.press('Escape');
    if(!await this.allProductsActive())await this.click(this.page.locator('#suggestTable').getByRole('tab',{name:'全部商品',exact:true}));
    await this.waitForStoreSelection([name]);
    // Capture the actual submitted scope, including a wrong one, before
    // waiting for its response. No request is a different failure.
    const sent=this.page.waitForRequest(r=>r.method()==='POST'&&this.isBusinessResponse(r,QUERY),{timeout:this.timeoutMs})
      .catch(e=>{if(e.name!=='TimeoutError')throw e;fail('QUERY_REQUEST_MISSING','已点击查询，但页面没有发出补货建议查询；尚未提交导出');});
    sent.catch(()=>{});
    await this.click(await this.filterButton(form,/^查\s*询$/));
    const nativeRequest=await sent;
    let request;
    try{request=parseResponse(nativeRequest.postData()||'{}');}catch{}
    if(!request||typeof request!=='object'||Array.isArray(request))
      fail('QUERY_SCOPE_MISMATCH','无法核验页面实际查询范围',{expectedStoreCode:code});
    const extras=Object.entries(request).filter(([k,v])=>!['buyerWarehouseCodeList','pageIndex','pageSize'].includes(k)&&v!==null&&v!==''&&v!==undefined&&!(Array.isArray(v)&&!v.length));
    if(code===null&&Array.isArray(request.buyerWarehouseCodeList)&&request.buyerWarehouseCodeList.length===1)code=idValue(request.buyerWarehouseCodeList[0]);
    if(code===null||JSON.stringify(request.buyerWarehouseCodeList)!==JSON.stringify([code])||extras.length)
      fail('QUERY_SCOPE_MISMATCH','页面实际查询范围不是约定的单仓全部商品',{expectedStoreCode:code,actualStoreCodes:request.buyerWarehouseCodeList,extraFilters:extras.map(([key])=>key)});
    const r=await bounded(nativeRequest.response(),this.timeoutMs,'QUERY_TIMEOUT','本次查询响应超时，未提交导出');
    if(!r)fail('QUERY_FAILED','本次查询请求没有取得响应');
    const j=parseResponse(await r.text());
    if(j.status!==true&&j.success!==true)fail('QUERY_FAILED','补货建议查询没有成功');
    if(!await this.allProductsActive())fail('QUERY_SCOPE_MISMATCH','未处于全部商品页签');
    const total=countValue(j.total,'补货建议行数');
    this.lastQuery={warehouseCode:code,name,total,request,filterState:await this.readFilterState(),observedAt:new Date().toISOString(),identity:{...this.identity}};
    return this.lastQuery;
  }
  async allProductsActive(){
    const tabs=await this.page.locator('#suggestTable .ant-tabs-tab-active').allTextContents();
    return tabs.length===1&&tabs[0].trim()==='全部商品';
  }
  async warehouseOptions(term){
    await this.closeHistory();await this.activate();const input=this.page.locator('#buyerWarehouseCodeList');await this.click(input);await input.fill(term);
    await wait(400);
    return this.page.locator('.ant-select-tree-treenode').evaluateAll(nodes=>nodes.filter(n=>n.getBoundingClientRect().height&&n.querySelector('.ant-select-tree-checkbox')).map(n=>({name:n.querySelector('.ant-select-tree-title')?.textContent?.trim()||n.innerText.trim(),level:n.getAttribute('aria-level')||null,expandable:!!n.querySelector('.ant-select-tree-switcher:not(.ant-select-tree-switcher-noop)')})));
  }
  async preflightScope(expected){
    if(!this.lastQuery||this.lastQuery.warehouseCode!==expected.warehouseCode)fail('QUERY_REQUIRED','必须先核对本项查询范围');
    if(!sameIdentity(this.identity,expected.identity||this.lastQuery.identity))fail('WRONG_IDENTITY','身份不一致');
    if(!await this.page.evaluate(storeSelection,{expected:[expected.name]}))fail('QUERY_SCOPE_MISMATCH','页面仓点选择已变化，停止提交');
    if(expected.filterState&&JSON.stringify(await this.readFilterState())!==JSON.stringify(expected.filterState))fail('QUERY_SCOPE_MISMATCH','查询后筛选表单发生变化，停止提交');
    if(!await this.allProductsActive())fail('QUERY_SCOPE_MISMATCH','全部商品页签已变化');
  }
  async readFilterState(){return this.page.locator('#buyerWarehouseCodeList').evaluate(e=>{
    const form=e.closest('form');if(!form)throw Error('补货建议筛选表单结构发生变化');
    return {inputs:[...form.querySelectorAll('input[id],textarea[id]')].map(n=>({id:n.id,type:n.type,value:n.value,checked:n.type==='checkbox'?n.checked:false})),selections:[...form.querySelectorAll('.ant-select-selection-item')].filter(n=>!n.closest('.ant-select-selection-overflow-item-rest')).map(n=>n.textContent.trim())};
  });}
  async prepareExport(expected){
    await this.preflightScope(expected);
    const baseline=await this.history();await this.closeHistory();
    await this.page.locator('#suggestTable').getByRole('button',{name:/^导出/}).hover({timeout:10000});
    const option=this.page.getByText('全部信息导出',{exact:true}).filter({visible:true});
    await option.waitFor({state:'visible',timeout:10000});
    return {taskIds:baseline.data.map(t=>String(t.taskId)),total:baseline.total,observedAt:new Date().toISOString(),option:'全部信息导出'};
  }
  async submitOnce({intentId,expected}){
    idValue(intentId,'提交意图ID');if(this.spentIntents.has(intentId))fail('INTENT_ALREADY_DISPATCHED','同一意图已经执行，不能重复点击');
    await this.preflightScope(expected);this.spentIntents.add(intentId);this.activeIntentId=intentId;this.activeIntentDispatched=false;
    try{
    const response=this.waitResponse(CREATE,this.timeoutMs,r=>this.requestIntents.get(r.request())===intentId);
    const receiptCount=this.receipts.length;
    // prepareExport returns across IPC and durable intent writes. Its hover may
    // already have disappeared; reopen now, without retrying a write click.
    try{
      await this.activate();
      await this.page.locator('#suggestTable').getByRole('button',{name:/^导出/}).hover({timeout:10000});
    }catch(e){fail('EXPORT_NOT_DISPATCHED','未能展开导出菜单，本次未点击提交；请继续原采集任务',{cause:e.code||e.name});}
    await dispatchExportOption(this.page.getByText('全部信息导出',{exact:true}).filter({visible:true}),this.timeoutMs);
    // Current UI may either accept at the menu item or show a confirmation.
    // Keep one response listener and click a confirmation only if it actually exists.
    const confirm=this.page.locator('.ant-modal-confirm').filter({visible:true}).filter({hasText:'确认现在导出吗？'}).getByRole('button',{name:/^确\s*认$/});
    const outcome=await Promise.race([response.then(r=>({response:r})),confirm.waitFor({state:'visible',timeout:10000}).then(()=>({confirm:true})).catch(()=>({none:true}))]);
    let raw=outcome.response;
    if(!raw){
      if(!outcome.confirm)fail('SUBMISSION_UNKNOWN','未观察到明确受理或确认界面，保留未决状态');
      await this.click(confirm);raw=await response;
    }
    const j=parseResponse(await raw.text()),request=parseResponse(raw.request().postData()||'{}');
    const taskId=j.data?.taskId?String(j.data.taskId):null;
    if(j.success!==true||!taskId)fail('SUBMISSION_UNKNOWN','未取得明确受理ID',{taskId});
    let scope;try{scope=typeof request.query==='string'?parseResponse(request.query):request.query;}catch{}
    const ok=platformProfile.exportCodes.includes(request.code)&&JSON.stringify(scope)===JSON.stringify({buyerWarehouseCodeList:[expected.warehouseCode]});
    if(!ok)fail('WRONG_SCOPE_ACCEPTED','平台已接受不同范围任务，保存真实任务ID并停止',{taskId,code:request.code,actualScope:{buyerWarehouseCodeList:scope?.buyerWarehouseCodeList,extraKeys:Object.keys(scope||{}).filter(k=>k!=='buyerWarehouseCodeList')}});
    // The notice may not exist yet. The registered guard closes it before the
    // next actionable history click; do not treat an immediate isVisible=false
    // as proof that the modal will not appear.
    return {taskId,code:request.code,scope,acceptedAt:new Date().toISOString(),receiptCountBefore:receiptCount};
    }catch(e){
      if(e.code==='EXPORT_NOT_DISPATCHED'&&this.activeIntentDispatched)
        fail('SUBMISSION_UNKNOWN','已观察到导出请求，但尚未取得可靠回执；保留原意图，禁止重发');
      throw e;
    }finally{this.activeIntentId=null;}
  }
  async dispose(){this.page.off('request',this.requestListener);this.page.off('response',this.listener);if(this.noticeGuardInstalled){try{await this.page.removeLocatorHandler(this.exportNotice);}catch{}this.noticeGuardInstalled=false;}if(this.focusSession){try{await this.focusSession.detach();}catch{}this.focusSession=null;}}
}
