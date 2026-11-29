export const stores=[
  {buyerWarehouseCode:'TBBLYY20260923',displayName:'淘宝便利店（沂源店）'},
  {buyerWarehouseCode:'TBBLYJ20260927',displayName:'淘宝便利店（燕郊店）'},
];
export const merchant={accountId:'101',userId:'201',merchantCode:'COLLECTION-QA',displayName:'隔离采集合成商家'};
export const exportCode='SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2';
const origin='https://saas-retail.ele.me';
const identityPath='/account/session/getLoginInfo';
const identityOrigin='https://tc-supply-chain-portal.ele.me';
export const pageUrl=origin+'/#/replenish/list';
export const downloadHost='tc-open-gateway-supply-deploy.oss-cn-zhangjiakou.aliyuncs.com';

const html=(kind,loginUrl,loginMethod)=>'<!doctype html><meta charset="utf-8"><style>button{margin:5px} [hidden]{display:none!important}</style>'+
  '<form><div class="ant-select"><div id="tags"></div><input id="buyerWarehouseCodeList"></div>'+
  '<div id="choices" hidden></div><input id="sku"><button type="button" id="reset">重置</button><button type="button" id="query">查询</button></form>'+
  '<main id="suggestTable"><div class="ant-tabs-tab-active" role="tab">全部商品</div>'+
  '<button id="history">历史记录</button><button id="export">导出</button><button id="menu" hidden>全部信息导出</button></main>'+
  '<section role="dialog" aria-label="历史记录" id="dialog" hidden><button aria-label="Close">关闭</button>'+
  '<button id="refresh">刷新列表</button><div id="list"></div><div id="pages"></div></section>'+
  '<script>('+function(storeRows,kind,loginUrl,loginMethod){
    const byId=id=>document.getElementById(id);
    const post=(path,body)=>fetch(path,{method:'POST',body:JSON.stringify(body)}).then(response=>response.json());
    const [,other]=storeRows;
    const input=byId('buyerWarehouseCodeList'),choices=byId('choices');
    let checked=[],pageNumber=1;
    function render(){
      byId('tags').innerHTML=checked.map(s=>'<span class="ant-select-selection-item"><span class="ant-select-selection-item-content">'+s.displayName+
        '</span><button type="button" class="ant-select-selection-item-remove" data-code="'+s.buyerWarehouseCode+'">×</button></span>').join('');
      choices.innerHTML=storeRows.filter(s=>s.displayName.includes(input.value)).map(s=>
        '<div class="ant-select-tree-treenode" data-code="'+s.buyerWarehouseCode+'">'+
        '<button class="ant-select-tree-checkbox'+(checked.includes(s)?' checkbox-checked':'')+'" type="button">选</button>'+
        '<span class="ant-select-tree-title">'+s.displayName+'</span></div>').join('');
    }
    choices.onclick=e=>{
      const code=e.target.closest('[data-code]')?.dataset.code,s=storeRows.find(row=>row.buyerWarehouseCode===code);
      if(s)checked=checked.includes(s)?checked.filter(c=>c!==s):[...checked,s];
      render();
    };
    input.onclick=()=>{choices.hidden=false;render();};
    input.oninput=render;
    input.onkeydown=e=>{if(e.key==='Escape'){choices.hidden=true;input.value='';}};
    byId('tags').onclick=e=>{checked=checked.filter(s=>s.buyerWarehouseCode!==e.target.dataset.code);render();};
    byId('reset').hidden=kind==='resetMissing';
    byId('reset').onclick=()=>{
      if(kind==='stuckReset'&&checked.includes(storeRows[0])&&!sessionStorage.getItem('fault-reset')){
        sessionStorage.setItem('fault-reset','true');return;
      }
      checked=[];input.value='';byId('sku').value='';render();
    };
    byId('query').onclick=()=>{
      const payload={buyerWarehouseCodeList:checked.map(s=>s.buyerWarehouseCode),pageIndex:1,pageSize:20};
      if(checked.includes(other)&&(kind==='wrongPayload'||kind==='wrongPayloadOnce'&&!sessionStorage.getItem('fault-query'))){
        payload.buyerWarehouseCodeList.unshift(storeRows[0].buyerWarehouseCode);sessionStorage.setItem('fault-query','true');
      }
      if(byId('sku').value)payload.skuCodeList=[byId('sku').value];
      post('/saas/chain/plan/replenish/advice/query',payload);
    };
    byId('export').onmouseenter=()=>{byId('menu').hidden=false;};
    byId('menu').onclick=()=>{
      byId('menu').hidden=true;
      post('/ebai/gei/create/export/task',{code:'SAAS-CHAIN-PLAN-REPLENISH-ADVICE-EXPORT-V2',query:JSON.stringify({buyerWarehouseCodeList:checked.map(s=>s.buyerWarehouseCode)})});
    };
    function readPage(number,action){
      pageNumber=number;
      return post('/ebai/gei/task/list',{pageIndex:number,action}).then(j=>{
        byId('list').textContent=j.data.map(row=>row.taskId).join(' / ');
        byId('pages').innerHTML=
          '<button class="ant-pagination-item-1'+(number===1?' ant-pagination-item-active':'')+'">1</button>'+
          '<button class="ant-pagination-next'+(number>=Math.ceil(j.total/j.pageSize)?' ant-pagination-disabled':'')+'">下一页</button>';
        byId('pages').querySelector('.ant-pagination-item-1').onclick=()=>readPage(1,'first');
        byId('pages').querySelector('.ant-pagination-next').onclick=()=>readPage(number+1,'next');
      });
    }
    byId('history').onclick=()=>{byId('menu').hidden=true;byId('dialog').hidden=false;return readPage(1,'open');};
    byId('dialog').querySelector('[aria-label=Close]').onclick=()=>{byId('dialog').hidden=true;};
    byId('refresh').onclick=()=>readPage(pageNumber,'refresh');
    const loginBody=loginMethod==='POST'?{headers:{'Content-Type':'application/json'},body:'{}'}:{};
    fetch(loginUrl,{method:loginMethod,...loginBody,credentials:'include'});
    render();
  }.toString()+')('+[stores,kind,loginUrl,loginMethod].map(value=>JSON.stringify(value)).join(',')+');</script>';

export async function routeCollection(target,{kind='clean',history=()=>[],onEvent=()=>{},selectFileUrl,loginMethod='POST',pageSize=2}={}){
  const events=[];
  const add=e=>{events.push(e);onEvent(e);};
  const record={merchant:{...merchant},events,tasks:[],loginAvailable:true};
  const loginUrl=(loginMethod==='POST'?identityOrigin:origin)+identityPath;
  let historyReads=0,documents=0;
  await target.route('**/*',async route=>{
    const request=route.request(),url=new URL(request.url()),pathname=url.pathname;
    const json=body=>route.fulfill({json:body});
    if(url.hostname==='127.0.0.1'&&/^\/(?:bind|job)\//.test(pathname))return route.continue();
    if(url.href===loginUrl){
      const headers={'access-control-allow-origin':origin,'access-control-allow-credentials':'true',
        'access-control-allow-methods':'GET, POST, OPTIONS','access-control-allow-headers':'content-type'};
      if(request.method()==='OPTIONS')return route.fulfill({status:204,headers});
      if(request.method()!==loginMethod||(loginMethod==='POST'&&request.postData()!=='{}')){
        add({kind:'blocked',host:url.host,path:pathname});return route.abort('blockedbyclient');
      }
      add({kind:'login',method:request.method(),host:url.host});
      const body={status:true,success:true,data:{account:{accountId:record.merchant.accountId},user:record.merchant}};
      return route.fulfill({status:record.loginAvailable?200:503,json:body,headers});
    }
    if(url.origin!==origin){add({kind:'blocked',host:url.host,path:pathname});return route.abort('blockedbyclient');}
    if(pathname==='/'&&request.isNavigationRequest()){
      add({kind:'document',index:++documents});
      return route.fulfill({status:200,contentType:'text/html; charset=utf-8',body:html(kind,loginUrl,loginMethod)});
    }
    if(pathname==='/favicon.ico')return route.fulfill({status:204,body:''});
    const payload=request.postDataJSON();
    if(pathname==='/saas/chain/plan/replenish/advice/query'){
      add({kind:'query',storeCodes:payload.buyerWarehouseCodeList,documents});
      return json({status:true,total:2});
    }
    if(pathname==='/ebai/gei/create/export/task'){
      const scope=JSON.parse(payload.query).buyerWarehouseCodeList;
      const taskId='qa-export-'+scope[0],fileUrl='https://'+downloadHost+'/export/'+taskId+'/result.xlsx';
      const task={taskId,code:exportCode,taskStatus:'FINISHED',successCount:2,failCount:0,fileUrl};
      record.tasks.unshift(task);
      add({kind:'export',taskId,storeCodes:scope});
      return json({success:true,data:{taskId}});
    }
    if(pathname==='/ebai/gei/task/list'){
      const all=history(record.tasks,++historyReads);
      const {pageIndex,action}=payload;
      const data=all.slice((pageIndex-1)*pageSize,pageIndex*pageSize).map(task=>selectFileUrl?{...task,fileUrl:selectFileUrl(task)}:task);
      add({kind:'history',action,page:pageIndex,tasks:data.map(row=>row.taskId)});
      return json({success:true,data,total:all.length,pageSize});
    }
    add({kind:'blocked',host:url.host,path:pathname});
    return route.abort('blockedbyclient');
  });
  return record;
}
