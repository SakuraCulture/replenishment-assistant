// Exercise the order adapter against local DOM pages, without a real account.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';
import {AccountSessions} from '../src/accounts.mjs';
import {OrderFlow, OrderPages} from '../src/order-import.mjs';
import {sha} from '../src/common.mjs';

const root=fileURLToPath(new URL('../../aoxiang/package.json',import.meta.url));
const require=createRequire(root);
const {chromium}=require('playwright-core');
const edge=process.env.JST_TEST_EDGE||path.join(process.env['ProgramFiles(x86)']||'/missing','Microsoft/Edge/Application/msedge.exe');
const online='BH'+'A'.repeat(24), wh='河北仓', shop='河北合成店铺';
const file=Buffer.from('isolated file fixture');
const contact={buyer:'00010',recipient:'合成收货人',phone:'00000000000',province:'河北省',city:'石家庄市',district:'桥西区',address:'测试路1号'};
const spec={warehouse:wh,shop,online,file:file.toString('base64'),sha:sha(file),contact,lines:[['00001','10']],
  preview_names:{'00001':'合成_x00B0_商品'}};
const formShop = '<span id="shopOrDrpFroms"><input id="shopOrDrpFrom_v" type="hidden"><input id="shopOrDrpFrom" onclick="shops.hidden=false">'+
  '<div id="shops" class="_cbb_items" hidden><div class="_cbb_item"><label class="_cbb_label" value="103">'+shop+'分店</label></div>'+
  '<div class="_cbb_item"><label class="_cbb_label" value="102" onclick="selectShop(this)">'+shop+'</label></div></div></span>';
const fields = Array(20).fill('');
fields[2]=online;
fields[5]=contact.buyer;
fields[7]='已付款待审核';
fields[11]=contact.recipient+' ['+contact.phone+'] '+contact.province+contact.city+contact.district+contact.address;
fields[12]='现场取货';
fields[13]='<span>合成°商品 * 10</span><br>';
fields[17]='￥20.00 ￥0.00';
const confirmation='<span class="btnImport" onclick="Confirm()">确定导入</span>';
const listPath='/app/order/order/list.aspx';
const nativeDialogPath='/epaas-dialog-frame.html';
const successfulReceipt='成功条数：1，失败条数：0';
const pages = {
  '/': '<button id="listTab" role="tab" onclick="selectTab(true)" aria-selected="false">订单</button>'+
    '<button id="importTab" role="tab" onclick="selectTab(false)" aria-selected="true">导入订单</button>'+
    '<iframe id="listing" src="'+listPath+'" hidden></iframe>'+
    '<iframe id="upload" src="/app/order/import/import.aspx"></iframe>'+
    '<iframe id="epaasDialogFrame" src="/empty" style="position:absolute;inset:0;width:100%;height:100%;z-index:-10"></iframe>'+
    '<script>window.statusValue="";window.itemPopoverAvailable=true;window.importCount=0;window.auditCount=0;window.otherAction=0;'+
    'function selectTab(list){listing.hidden=!list;upload.hidden=list;listTab.setAttribute("aria-selected",String(list));'+
    'importTab.setAttribute("aria-selected",String(!list));}</script>',
  '/app/order/import/import.aspx': '<form id="form1" action="import_show.aspx" method="post" enctype="multipart/form-data">'+
    '<label><input id="importbyshop" type="radio" name="mode" checked>按店铺导入</label>'+formShop+
    '<label><input id="MultiCommodity" name="import_formart" value="MultiCommodity" type="radio">多商品</label>'+
    '<label><input id="SingleCommodity" name="import_formart" value="SingleCommodity" type="radio">单商品</label>'+
    '<label><input id="sku_price" type="checkbox">取基本售价</label>'+
    '<label><input id="default_pay_date" type="checkbox">填付款时间</label><input type="file" id="order" name="order">'+
    '<span id="btnImport" onclick="form1.submit()">确认导入订单</span></form>'+
    '<script>function selectShop(e){shopOrDrpFrom.value=e.textContent;shopOrDrpFrom_v.value=e.getAttribute("value");shops.hidden=true;}</script>',
  '/app/order/import/import_show.aspx': '<form id="form1" action="./import_show.aspx" method="post">'+
    '<input type="hidden" id="txt_exception_datas" value="">'+confirmation+
    '<table><tr>'+fields.map(value=>'<td>'+value+'</td>').join('')+'</tr></table>'+confirmation+'</form>'+
    '<script>function Confirm(){parent.importCount++;parent.statusValue="waitconfirm";'+
    'parent.epaasDialogFrame.src="/receipt";parent.epaasDialogFrame.style.zIndex=10;}</script>',
  '/receipt': '<div>成功条数：1，失败条数：0</div><a href="#" onclick="parent.epaasDialogFrame.style.zIndex=-10">关闭</a>',
  [nativeDialogPath]: '<div id="msg_top" hidden><div id="msg_text">'+successfulReceipt+'</div>'+
    '<a id="msg_close" href="javascript:void(0)" onclick="setTimeout(()=>{'+
    'document.querySelector(\'#msg_top\').hidden=true;parent.epaasDialogFrame.style.zIndex=-10;'+
    'parent.fixtureCloseCount=(parent.fixtureCloseCount||0)+1;},100)">关闭</a></div>',
  '/empty': '<div></div>',
  '/filters': '<input id="so_id">'+
    '<input type="checkbox" id="status_waitconfirm" hidden><label for="status_waitconfirm">已付款待审核</label>'+
    '<input type="checkbox" id="status_waitfconfirm" hidden><label for="status_waitfconfirm">已客审待财审</label>'+
    '<input type="checkbox" id="status_delivering" hidden><label for="status_delivering">发货中(打单拣货)</label>'+
    '<input type="checkbox" id="status_sent" hidden><label for="status_sent">已发货</label>'+
    '<span onclick="ClearSearch()">清空</span><span class="btn_search" onclick="FullSearch()">组合查询</span>'+
    '<script>function ClearSearch(){so_id.value="";document.querySelectorAll("input:checked").forEach(e=>e.checked=false);}'+
    'function FullSearch(){const status=document.querySelector("input[id^=status_]:checked");'+
    'parent.findOrder(so_id.value,status?status.id.slice(7):"");}</script>',
  [listPath]: '<iframe id="s_filter_frame"></iframe><div id="results"></div>'+
    '<div id="_jt_pagebar">总共 1 页 0 条记录</div>'+
    '<div id="ToolConfirm_Btn"><span class="ding_db_txt" onclick="audit()">审核</span>'+
    '<span onclick="parent.otherAction++">强制审核</span></div>'+
    '<div class="full_item_table" id="details" hidden><div class="jt_item_row"><span class="sku_id">00001</span>'+
    '<span title="数量">x10</span><span title="单价">￥2.00</span></div></div>'+
    '<script>setTimeout(()=>{s_filter_frame.src="/filters";},250);'+
    'function _ACP(method,cb,oid,full){if(method!=="ReloadOrdersV2"||oid!=="9001"||!full)throw Error("mock callback");'+
    'fetch("/order-facts?status="+parent.statusValue).then(r=>r.json()).then(row=>cb([JSON.stringify({data:row})]));}'+
    'async function findOrder(online,status){'+
    'const filters=[{k:"so_id",c:"@=",v:online}];if(status)filters.push({k:"status",c:"@=",v:status});'+
    'const response=await fetch(location.pathname,{method:"POST",body:new URLSearchParams({__CALLBACKID:"JTable1",'+
    '__CALLBACKPARAM:JSON.stringify({Method:"LoadDataToJSON",Args:["1",JSON.stringify(filters),""]}),fixtureState:parent.statusValue})});'+
    'const callback=JSON.parse((await response.text()).slice(2));const count=JSON.parse(callback.ReturnValue).datas.length;'+
    'results.innerHTML=count?'+JSON.stringify(
      '<div class="_jt_row"><div class="_jt_cell_o_id"><div class="o_id">9001</div></div>'+
      '<div class="_jt_cell_so_id">'+online+'</div><div class="_jt_cell_shop_buyer_id"><span>'+contact.buyer+'</span>'+
      '<div class="shopname">'+shop+'</div></div><div class="_jt_cell_pay_amount">20.00</div>'+
      '<div class="_jt_cell_items" onclick="if(parent.itemPopoverAvailable)details.hidden=false">明细</div>'+
      '<div class="_jt_cell_checked"><input type="checkbox" id="selected"></div></div>')+':"";'+
    'if(count&&parent.statusCell)results.firstChild.insertAdjacentHTML("beforeend",parent.statusCell);'+
    '_jt_pagebar.textContent=count?"共 "+count+"条 1/1页":"总共 1 页 0 条记录";details.hidden=true;}'+
    'function audit(){if(document.querySelectorAll("._jt_row input:checked").length===1&&selected.checked){'+
    'parent.auditCount++;parent.statusValue="waitfconfirm";}}</script>',
};

async function openFixture(t,{large=[],split=false,shortShop=false,pinned=false,listBuyer=contact.buyer,
  detailBuyer=contact.buyer,displayBuyer=contact.buyer,detailOverrides={},rejectImport=false,nativeReceipt=null}={}){
  const submittedFormats=[];
  const detailReads=[];
  const listReads=[];
  const nativeItem=(sku,qty)=>({sku_id:sku,qty,price:'2',amount:String(Number(qty)*2)});
  const nativeItems=large.length ? large.map(([sku,qty])=>nativeItem(sku,qty)) : [nativeItem('00001','10')];
  const nativeOrder=state=>({o_id:'9001',so_id:online,shop_name:shop,co_id:'55',shop_id:'102',
    status:{question:'异常',waitconfirm:'已付款待审核',waitfconfirm:'已客审待财审',delivering:'发货中',sent:'已发货',cancelled:'已取消'}[state],
    item_actual_count:nativeItems.length,shop_buyer_id:listBuyer,pay_amount:'20.00',freight:'0'});
  const server=http.createServer(async (req,res)=>{
    if(req.method==='POST' && req.url===listPath) {
      const chunks=[];
      for await(const part of req) chunks.push(part);
      const data=new URLSearchParams(Buffer.concat(chunks).toString());
      const filters=JSON.parse(JSON.parse(data.get('__CALLBACKPARAM')).Args[1]);
      listReads.push(filters);
      const status=filters.find(x=>x.k==='status')?.v;
      const state=data.get('fixtureState');
      const datas=state && (!status || status===state) && filters.some(x=>x.v===online) ? [nativeOrder(state)] : [];
      res.end('0|'+JSON.stringify({IsSuccess:true,ReturnValue:JSON.stringify({dp:{PageIndex:1,IsLast:true},datas})}));
      return;
    }
    const url=new URL(req.url,'http://localhost');
    if(url.pathname==='/order-facts') {
      detailReads.push(url.searchParams.get('status'));
      res.writeHead(200,{'Content-Type':'application/json'});
      res.end(JSON.stringify({...nativeOrder(url.searchParams.get('status')),items:nativeItems,shop_buyer_id:detailBuyer,...detailOverrides}));
      return;
    }
    let html=pages[url.pathname];
    if (rejectImport&&url.pathname.endsWith('/import_show.aspx')) html=html.replace('parent.statusValue="waitconfirm";','');
    if (rejectImport&&url.pathname==='/receipt') html=html.replace('成功条数：1，失败条数：0','成功条数：0，失败条数：1');
    if (nativeReceipt&&url.pathname==='/') html=html.replace('src="/empty"','src="'+nativeDialogPath+'"');
    if (nativeReceipt&&url.pathname.endsWith('/import_show.aspx')) {
      const text=rejectImport?'成功条数：0，失败条数：1':successfulReceipt;
      const update=nativeReceipt==='unchanged'?'':'setTimeout(()=>{doc.querySelector("#msg_text").innerHTML='+
        JSON.stringify(text)+';parent.fixtureReceiptUpdated=true;},350);';
      html=html.replace('parent.epaasDialogFrame.src="/receipt";parent.epaasDialogFrame.style.zIndex=10;',
        'const dialog=parent.epaasDialogFrame,doc=dialog.contentDocument;'+
        'doc.querySelector("#msg_top").hidden=false;dialog.style.zIndex=10;'+update);
    }
    if (pinned&&url.pathname===listPath) {
      // Exact page count, eight reused fixed-column slots and no so_id column.
      html=html.replace('_jt_pagebar.textContent=count?',`
        if (count) {
          const fixed=results.querySelector('._jt_row');
          for(const element of [...fixed.children]) if(!element.matches('._jt_cell_o_id,._jt_cell_checked')) element.remove();
          for(let i=1;i<8;i++) {
            const other=fixed.cloneNode(true);
            other.querySelector('.o_id').textContent=String(9001+i);
            results.appendChild(other);
          }
          if(parent.ambiguous)results.lastChild.querySelector('.o_id').textContent='9001';
        }
        _jt_pagebar.textContent=count?`);
    }
    if (shortShop&&url.pathname===listPath) html=html.replace(shop,'合成简称');
    if (url.pathname===listPath) html=html.replace('<span>'+contact.buyer+'</span>','<span>'+displayBuyer+'</span>');
    if (req.method==='POST') {
      const chunks=[];
      for await(const part of req) chunks.push(part);
      submittedFormats.push(Buffer.concat(chunks).toString().match(/name="import_formart"\r\n\r\n(\w+)/)?.[1]);
    }
    if(large.length&&url.pathname.endsWith('/import_show.aspx')) {
      const cells=[...fields];
      cells[13]=large.map(([sku,qty])=>'<span>商品'+sku+' * '+qty+'</span><br>').join('');
      const row='<tr>'+cells.map(value=>'<td>'+value+'</td>').join('')+'</tr>';
      html=html.replace(/<table>.*<\/table>/,'<table>'+row+(split?row:'')+'</table>');
    }
    res.writeHead(html?200:404,{'Content-Type':'text/html; charset=utf-8'});
    res.end(html||'');
  }).listen(0,'127.0.0.1');
  await new Promise(resolve=>server.once('listening',resolve));
  t.after(()=>new Promise(resolve=>{
    server.close(resolve);
    server.closeAllConnections();
  }));
  const base='http://127.0.0.1:'+server.address().port;
  const browser=await chromium.launch({executablePath:edge,headless:true});
  t.after(()=>browser.close());
  const page=await browser.newPage();
  await page.goto(base);
  const account={warehouse:wh,expectedCoid:'55',expectedUid:'65',expectedCompany:'合成企业',bindingVersion:1};
  let mark='native-session-1';
  const driver={page:async()=>page,orderScope:async()=>({scope:{coid:'55',uid:'65',company:'合成企业'},mark}),
    orderMark:async()=>mark};
  const orderPages=new OrderPages({allowed:url=>url.startsWith(base+'/')&&url!==base+'/'});
  return {page,account,submittedFormats,detailReads,listReads,changeLogin:()=>{mark='native-session-2';},
    flow:new OrderFlow(driver,{pages:orderPages})};
}

test('native controls preview, import, reconcile and ordinary audit exactly one order',{skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t);
  const preview=await flow.run('stage_import',{spec},account);
  assert.deepEqual(preview.lines,[['00001','10']]);
  assert.equal(preview.amount,'20.00');
  assert.equal(await page.evaluate(()=>importCount),0);
  assert.equal(await page.locator('#epaasDialogFrame').filter({visible:true}).count(),1);
  await page.frameLocator('#upload').locator('span.btnImport').last().evaluate(e=>e.hidden=true);
  await page.frameLocator('#upload').locator('table tr').evaluate(row=>{
    row.cells[5].textContent='平台显示的买家';
    row.cells[11].textContent='合成收货人 000****0000 平台格式地址';
    row.cells[17].textContent='￥25.00 ￥0.00';
  });
  const imported=await flow.run('import',{warehouse:wh,permit:preview.permit,online},account);
  assert.ok(imported.dispatched,imported.not_sent?.reason);
  assert.equal(imported.receipt.success_count,1);
  const bound={...spec,binding:preview.binding};
  const found=await flow.run('lookup',{spec:bound},account);
  assert.equal(found.internal,'9001');
  assert.equal(found.status,'awaiting');
  const exact={...bound,internal:found.internal};
  const next=await flow.run('stage_audit',{spec:exact},account);
  await flow.run('audit',{warehouse:wh,permit:next.permit,online,internal:found.internal},account);
  const verified=await flow.run('lookup',{spec:{...exact,phase:'AUDIT_UNKNOWN'}},account);
  assert.equal(verified.status,'audited');
  assert.equal(verified.native_status,'已客审待财审');
  const payment=await flow.run('payment_detail',{spec:exact},account);
  assert.equal(payment.detail_count,1);
  assert.equal(payment.native_status,'已客审待财审');
  assert.deepEqual(payment.items.map(({sku,qty,price,amount})=>[sku,qty,price,amount]),[['00001','10','2','20']]);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[1,1,0]);
  await assert.rejects(flow.run('stage_import',{spec:bound},account),{code:'ORDER_EXISTS'});
});

test('confirmed import reuses the same preview and still checks for an existing online order',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,submittedFormats,listReads,flow}=await openFixture(t);
  const first=await flow.run('preview',{spec},account);
  flow.permits.clear(); // A normal UI click has already released the preview lease.
  const bound={...spec,binding:first.binding};
  const staged=await flow.run('stage_import',{spec:bound},account);
  assert.equal(staged.amount,first.amount);
  assert.equal(submittedFormats.length,1);
  assert.deepEqual(listReads,Array.from({length:2},()=>[{k:'so_id',c:'@=',v:online}]));
  assert.equal(await page.evaluate(()=>importCount),0);
  const applied=await flow.run('import',{warehouse:wh,online,permit:staged.permit},account);
  assert.equal(applied.dispatched,true);
  await assert.rejects(flow.run('import',{warehouse:wh,online,permit:staged.permit},account),{code:'PREVIEW_CHANGED'});
  await assert.rejects(flow.run('stage_import',{spec:bound},account),{code:'ORDER_EXISTS'});
  assert.equal(await page.evaluate(()=>importCount),1);
  assert.equal(submittedFormats.length,1);
});

test('stale native preview is rebuilt once and a changed session cannot use a staged preview',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,submittedFormats,listReads,changeLogin,flow}=await openFixture(t);
  const first=await flow.run('preview',{spec},account);
  const bound={...spec,binding:first.binding};
  await page.frameLocator('#upload').locator('#txt_exception_datas').evaluate(e=>{e.value='stale';});
  await flow.run('stage_import',{spec:bound},account);
  assert.equal(submittedFormats.length,2);
  assert.equal(listReads.length,2);
  await flow.run('preview',{spec:bound},account);
  const staged=await flow.run('stage_import',{spec:bound},account);
  assert.equal(submittedFormats.length,3);
  changeLogin();
  const blocked=await flow.run('import',{warehouse:wh,online,permit:staged.permit},account);
  assert.equal(blocked.dispatched,false);
  assert.match(blocked.not_sent.reason,/账号会话已变化/);
  assert.equal(await page.evaluate(()=>importCount),0);
});

test('each warehouse keeps its own verified portal page and a changed login is checked again',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const browser=await chromium.launch({executablePath:edge,headless:true});
  t.after(()=>browser.close());
  const portal='https://www.erp321.com/epaas';
  const warehouses=[
    {warehouse:'山东仓',expectedCompany:'合成山东',expectedCoid:'55',expectedUid:'65',bindingVersion:1},
    {warehouse:'河北仓',expectedCompany:'合成河北',expectedCoid:'56',expectedUid:'66',bindingVersion:1},
  ];
  const fixtures=new Map();
  for (const account of warehouses) {
    const context=await browser.newContext();
    const fixture={context,visits:0,queries:0};
    await context.route('**/*',async route=>{
      if (route.request().url()!==portal) return route.abort();
      fixture.visits++;
      return route.fulfill({contentType:'text/html; charset=utf-8',
        body:'<!doctype html><div id="root"><div>'+account.expectedCompany+'[合成操作员]</div><a class="menuItem1">订单</a></div>'});
    });
    await context.addCookies([{name:'fixture_session',value:'first',url:portal}]);
    fixture.page=await context.newPage();
    fixtures.set(account,fixture);
  }
  const sessions=new AccountSessions({});
  sessions.connect=async account=>({page:fixtures.get(account).page});
  const read=async account=>{
    const fixture=fixtures.get(account);
    const page=await sessions.page(account,undefined,{reuseOrderPage:true});
    const observed=await sessions.orderScope(page,account,{},async()=>{
      fixture.queries++;
      return {scope:{coid:account.expectedCoid,uid:account.expectedUid,company:account.expectedCompany}};
    });
    assert.equal(observed.scope.uid,account.expectedUid);
  };
  for (const account of [...warehouses,...warehouses]) await read(account);
  assert.deepEqual([...fixtures.values()].map(({visits,queries})=>[visits,queries]),[[1,1],[1,1]]);
  await fixtures.get(warehouses[1]).context.addCookies([{name:'fixture_session',value:'new',url:portal}]);
  for (const account of warehouses) await read(account);
  assert.deepEqual([...fixtures.values()].map(({visits,queries})=>[visits,queries]),[[1,1],[1,2]]);
});

test('order account checks use native login identity when the browser cache is invalid',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const browser=await chromium.launch({executablePath:edge,headless:true});
  t.after(()=>browser.close());
  const context=await browser.newContext();
  const portal='https://www.erp321.com/epaas';
  const account={warehouse:wh,expectedCompany:'合成企业',expectedCoid:'55',expectedUid:'65',bindingVersion:1};
  const verified={company:account.expectedCompany,coid:'55',uid:'65'};
  let identityReads=0, inventoryReads=0, status=200, activeUid=65;
  await context.route('**/*',route=>{
    const request=route.request();
    if (request.url()===portal) return route.fulfill({contentType:'text/html; charset=utf-8',
      body:'<!doctype html><div id="root"><div>合成企业[合成操作员]</div><a class="menuItem1">订单</a></div>'});
    if (request.url()!=='https://api.erp321.com/erp/webapi/UserApi/Passport/GetUserInfo') return route.abort();
    const headers={'access-control-allow-origin':'https://www.erp321.com','access-control-allow-credentials':'true',
      'access-control-allow-headers':'content-type','access-control-allow-methods':'POST'};
    if (request.method()==='OPTIONS') return route.fulfill({status:204,headers});
    assert.equal(request.method(),'POST');
    assert.deepEqual(request.postDataJSON(),{data:{}});
    identityReads++;
    return route.fulfill({status,headers,json:{code:0,act:0,data:{companyName:'合成企业',coId:55,uid:activeUid}}});
  });
  const page=await context.newPage();
  await page.goto(portal);
  const sessions=new AccountSessions({});
  const read=(fresh=false)=>sessions.orderScope(page,account,{fresh},async()=>{
    inventoryReads++;
    return {scope:verified};
  });
  const login=value=>context.addCookies([{name:'fixture_session',value,url:portal}]);
  await login('first');
  assert.deepEqual((await read()).scope,verified);
  assert.deepEqual((await read()).scope,verified);
  assert.equal(identityReads,1);
  await login('rotated');
  assert.deepEqual((await read()).scope,verified);
  assert.deepEqual((await read(true)).scope,verified);
  assert.deepEqual([identityReads,inventoryReads],[3,0]);
  activeUid=999;
  await assert.rejects(read(true),{code:'WRONG_ACCOUNT'});
  status=401;
  await assert.rejects(read(true),{code:'LOGIN_REQUIRED'});
  assert.equal(inventoryReads,0);
  status=503;
  assert.deepEqual((await read(true)).scope,verified);
  assert.equal(inventoryReads,1);
});

test('pinned view matches only one bound internal ID on reads and cannot grant a write permit',
  {skip:!fs.existsSync(edge),timeout:90000},async t=>{
  const {page,account,flow}=await openFixture(t,{pinned:true,listBuyer:'00***10',detailBuyer:'00***10'});
  const preview=await flow.run('preview',{spec},account);
  await page.evaluate(()=>{statusValue='waitconfirm';});
  const bound={...spec,binding:preview.binding};
  const lookup=async value=>flow.run('lookup',{spec:value,identity_only:true,include_payment:true},account);
  const found=await lookup(bound);
  assert.equal(found.online,online);
  assert.equal(found.internal,'9001');
  assert.equal(found.native_status,'已付款待审核');
  assert.deepEqual(found.payment_receipt.lines,[['00001','10','2']]);
  await assert.rejects(lookup({...bound,internal:'9999'}),{code:'ORDER_PAGE_CHANGED'});
  await assert.rejects(flow.run('stage_audit',{spec:{...bound,internal:'9001'}},account),{code:'ORDER_PAGE_CHANGED'});
  await page.evaluate(()=>{window.ambiguous=true;});
  await assert.rejects(lookup(bound),{code:'ORDER_PAGE_CHANGED'});
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('a single exact lookup supplies the original and payment facts with a masked buyer',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,detailReads,listReads,flow}=await openFixture(t,{listBuyer:'00***10'});
  const preview=await flow.run('preview',{spec},account);
  await page.evaluate(()=>{statusValue='waitconfirm';});
  const found=await flow.run('lookup',{spec:{...spec,binding:preview.binding},identity_only:true,include_payment:true},account);
  assert.equal(found.internal,'9001');
  assert.equal(found.buyer_check,'verified');
  const payment=found.payment_receipt;
  assert.equal(payment.internal,found.internal);
  assert.deepEqual(payment.binding,found.binding);
  assert.equal(payment.amount,'20.00');
  assert.deepEqual(payment.items.map(({sku,qty,amount})=>[sku,qty,amount]),[['00001','10','20']]);
  assert.deepEqual(listReads.slice(1),[[{k:'so_id',c:'@=',v:online}]]);
  assert.deepEqual(detailReads,['waitconfirm']);
  assert.equal(await page.evaluate(()=>importCount),0);
});

test('wrong-shop detail leaves a verified list result and a separate payment error',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,detailReads,listReads,flow}=await openFixture(t,{detailOverrides:{shop_id:'999'}});
  const preview=await flow.run('preview',{spec},account);
  await page.evaluate(()=>{statusValue='waitconfirm';});
  const found=await flow.run('lookup',{spec:{...spec,binding:preview.binding},identity_only:true,include_payment:true},account);
  assert.equal(found.internal,'9001');
  assert.equal(found.buyer_check,'verified');
  assert.equal(found.payment_receipt.items,undefined);
  assert.match(found.payment_receipt.detail_error,/店铺或原单身份不同/);
  assert.equal(listReads.length,2);
  assert.equal(detailReads.length,1);
});

test('an open receipt blocks dispatch and a closed receipt is replaced on the next import',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t);
  const staged=await flow.run('stage_import',{spec},account);
  const dialog=page.frameLocator('#epaasDialogFrame');
  await page.locator('#epaasDialogFrame').evaluate(frame=>{
    frame.src='/receipt';
    frame.style.zIndex=10;
  });
  const summary=dialog.getByText('成功条数：1，失败条数：0',{exact:true});
  await summary.waitFor();
  const blocked=await flow.run('import',{warehouse:wh,permit:staged.permit,online},account);
  assert.equal(blocked.dispatched,false);
  assert.match(blocked.not_sent.reason,/已有平台回执窗口/);
  assert.equal(await page.evaluate(()=>importCount),0);

  await dialog.getByRole('link',{name:'关闭',exact:true}).click();
  assert.equal(await summary.count(),1);
  const retry=await flow.run('stage_import',{spec},account);
  const imported=await flow.run('import',{warehouse:wh,permit:retry.permit,online},account);
  assert.ok(imported.dispatched,imported.not_sent?.reason);
  assert.equal(imported.receipt.success_count,1);
  assert.equal(await page.evaluate(()=>importCount),1);
});

test('an identical JST receipt updated in place is closed and reconciled after one submission',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{nativeReceipt:'updated'});
  const staged=await flow.run('stage_import',{spec},account);
  const receiptFrame=page.locator('#epaasDialogFrame');
  const observed=await flow.run('import',{warehouse:wh,permit:staged.permit,online},account);
  assert.ok(observed.dispatched,observed.not_sent?.reason);
  assert.equal(observed.receipt.text,successfulReceipt);
  assert.deepEqual([observed.receipt.success_count,observed.receipt.fail_count],[1,0]);
  assert.equal(await receiptFrame.getAttribute('src'),nativeDialogPath);
  assert.deepEqual(await page.evaluate(()=>[importCount,fixtureReceiptUpdated,fixtureCloseCount]),[1,true,1]);
  assert.equal(await receiptFrame.evaluate(frame=>getComputedStyle(frame).zIndex),'-10');

  const bound={...spec,binding:staged.binding};
  const found=await flow.run('lookup',{spec:bound,identity_only:true},account);
  assert.equal(found.internal,'9001');
  await assert.rejects(flow.run('stage_import',{spec:bound},account),{code:'ORDER_EXISTS'});
  await assert.rejects(flow.run('import',{warehouse:wh,permit:staged.permit,online},account),{code:'PREVIEW_CHANGED'});
  assert.equal(await page.evaluate(()=>importCount),1);
});

test('a reopened old 1/0 without a new message remains unknown and only original-order lookup closes it',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{nativeReceipt:'unchanged'});
  const staged=await flow.run('stage_import',{spec},account);
  await assert.rejects(flow.run('import',{warehouse:wh,permit:staged.permit,online},account),
    {code:'ORDER_IMPORT_RECEIPT_UNKNOWN'});
  assert.equal(await page.evaluate(()=>window.fixtureCloseCount??0),0);
  await assert.rejects(flow.run('import',{warehouse:wh,permit:staged.permit,online},account),{code:'PREVIEW_CHANGED'});

  const found=await flow.run('lookup',{spec:{...spec,binding:staged.binding},identity_only:true},account);
  assert.equal(found.internal,'9001');
  assert.deepEqual(await page.evaluate(()=>[importCount,fixtureCloseCount]),[1,1]);
});

test('an unrelated native prompt is left open and never triggers an import',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{nativeReceipt:'updated'});
  await page.locator('#epaasDialogFrame').evaluate(frame=>{
    frame.contentDocument.querySelector('#msg_text').textContent='请核实账号权限';
    frame.contentDocument.querySelector('#msg_top').hidden=false;
    frame.style.zIndex=10;
  });
  await assert.rejects(flow.run('stage_import',{spec},account),{code:'ORDER_PAGE_CHANGED'});
  assert.deepEqual(await page.evaluate(()=>[importCount,window.fixtureCloseCount??0]),[0,0]);
  assert.equal(await page.locator('#epaasDialogFrame').evaluate(frame=>getComputedStyle(frame).zIndex),'10');
});

test('changed preview cannot release the order',{skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t);
  const preview=await flow.run('stage_import',{spec},account);
  await page.frameLocator('#upload').locator('table tr td').nth(13).locator('span').evaluate(e=>e.textContent='合成°商品 * 9');
  const result=await flow.run('import',{warehouse:wh,permit:preview.permit,online},account);
  assert.equal(result.dispatched,false);
  assert.deepEqual([result.not_sent.online,result.not_sent.binding,result.not_sent.file_sha,result.not_sent.permit],
    [online,preview.binding,spec.sha,preview.permit]);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('missing receipt after dispatch keeps the original outcome unknown',{skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t);
  const staged=await flow.run('stage_import',{spec},account);
  await page.route('**/receipt',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:'<div>处理中</div>'}));
  await assert.rejects(flow.run('import',{warehouse:wh,permit:staged.permit,online},account),
    {code:'ORDER_IMPORT_RECEIPT_UNKNOWN'});
  assert.equal(await page.evaluate(()=>importCount),1);
});

test('the native rejection receipt reports 0/1; later lookup and retry never confirm a second import',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{rejectImport:true});
  const staged=await flow.run('stage_import',{spec},account);
  const result=await flow.run('import',{warehouse:wh,permit:staged.permit,online},account);
  assert.equal(result.receipt.online,online);
  assert.deepEqual(result.receipt.binding,staged.binding);
  assert.equal(result.receipt.success_count,0);assert.equal(result.receipt.fail_count,1);
  for(let n=0;n<2;n++){
    const found=await flow.run('lookup',{spec:{...spec,binding:staged.binding}},account);
    assert.equal(found.found,false);
    await assert.rejects(flow.run('import',{warehouse:wh,permit:staged.permit,online},account),{code:'PREVIEW_CHANGED'});
  }
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[1,0,0]);
});

test('native single-SKU rows preserve a 2000-item order and reopen a stale preview without importing',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const lines=Array.from({length:2000},(_,i)=>[String(i).padStart(20,'0'),String(i%3+1)]);
  const local={...spec,import_format:'SingleCommodity',lines,
    preview_names:Object.fromEntries(lines.map(([sku])=>[sku,'商品'+sku]))};
  const {page,account,flow,submittedFormats}=await openFixture(t,{large:lines});
  await page.frameLocator('#upload').locator('form').waitFor();
  await page.locator('#upload').evaluate(e=>e.src='/app/order/import/import_show.aspx');
  await page.frameLocator('#upload').locator('#txt_exception_datas').waitFor({state:'attached'});
  const preview=await flow.run('preview',{spec:local},account);
  assert.deepEqual(preview.lines,lines);
  assert.equal(preview.order_count,1);
  assert.equal(preview.import_format,'SingleCommodity');
  assert.deepEqual(submittedFormats,['SingleCommodity']);
  const staged=await flow.run('stage_import',{spec:{...local,binding:preview.binding}},account);
  await page.frameLocator('#upload').locator('table tr td').nth(17).evaluate(e=>e.textContent='￥21.00 ￥0.00');
  const result=await flow.run('import',{warehouse:wh,permit:staged.permit,online},account);
  assert.equal(result.dispatched,false);
  assert.match(result.not_sent.reason,/预览内容已变化/);
  const checked=await flow.run('stage_import',{spec:{...local,binding:preview.binding}},account);
  await flow.run('import',{warehouse:wh,permit:checked.permit,online},account);
  const found=await flow.run('lookup',{spec:{...local,binding:preview.binding}},account);
  assert.equal(found.internal,'9001');
  assert.deepEqual(found.lines.map(row=>row.slice(0,2)),lines);
  const audit=await flow.run('stage_audit',{spec:{...local,binding:preview.binding,internal:found.internal}},account);
  await flow.run('audit',{warehouse:wh,permit:audit.permit,online,internal:found.internal},account);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[1,1,0]);
});

test('single-SKU rows split by the platform are blocked before import',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const lines=[['00001','10'],['00002','20'],['00003','30'],['00004','40']];
  const {page,account,flow}=await openFixture(t,{large:lines,split:true});
  await assert.rejects(flow.run('stage_import',{spec:{...spec,import_format:'SingleCommodity',lines}},account),
    /识别到 2 张订单/);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('recover and audit an existing 232-item order without a product popover or reimport',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const lines=Array.from({length:232},(_,i)=>[String(i+1).padStart(5,'0'),i<165?'21':'20']);
  const {page,account,flow}=await openFixture(t,{large:lines});
  await page.evaluate(()=>{statusValue='waitconfirm';itemPopoverAvailable=false;});
  // No import_format is stored for the existing multi-product task.
  const bound={...spec,lines,phase:'IMPORT_UNKNOWN',binding:{warehouse:wh,shop,coid:account.expectedCoid,
    uid:account.expectedUid,company:account.expectedCompany,version:account.bindingVersion,shop_id:'102'}};
  const found=await flow.run('lookup',{spec:bound},account);
  assert.equal(found.internal,'9001');
  assert.deepEqual(found.lines.map(row=>row.slice(0,2)),lines);
  assert.equal(found.status,'awaiting');
  const exact={...bound,internal:found.internal};
  const detailUrl='**/order-facts?*';
  await page.route(detailUrl,async route=>{
    const response=await route.fetch();
    const order=await response.json();
    order.items.pop();
    await route.fulfill({response,json:order});
  });
  await assert.rejects(flow.run('stage_audit',{spec:exact},account),/原生整单明细没有完整商品范围/);
  await page.unroute(detailUrl);
  const next=await flow.run('stage_audit',{spec:exact},account);
  await flow.run('audit',{warehouse:wh,permit:next.permit,online,internal:exact.internal},account);
  const audited=await flow.run('lookup',{spec:{...exact,phase:'AUDIT_UNKNOWN'}},account);
  assert.equal(audited.internal,exact.internal);
  assert.equal(audited.status,'audited');
  assert.equal(audited.native_status,'已客审待财审');
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,1,0]);
});

test('waiting for merge is evidence only on the exact abnormal order and visible status cell',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{listBuyer:'***',detailBuyer:'***'});
  const bound={...spec,phase:'IMPORT_UNKNOWN',binding:{
    warehouse:wh,shop,coid:account.expectedCoid,uid:account.expectedUid,
    company:account.expectedCompany,version:account.bindingVersion,shop_id:'102'}};
  const status='<div class="_jt_cell_status">异常<br>等待订单合并</div>';
  for (const [state,cell,expected] of [
    ['question',status,'waiting_merge'],
    ['question','<div class="_jt_cell_status">异常<span hidden>等待订单合并</span></div>',undefined],
    ['question','<div class="_jt_cell_note">等待订单合并</div>',undefined],
    ['question','<div class="_jt_cell_status">异常<br>等待订单合并已处理</div>',undefined],
    ['waitconfirm',status,undefined],
  ]) {
    await page.evaluate(([s,c])=>{window.statusValue=s;window.statusCell=c;},[state,cell]);
    const result=await flow.run('lookup',{spec:bound,identity_only:true,include_payment:true},account);
    assert.equal(result.internal,'9001');
    assert.equal(result.online,online);
    assert.equal(result.exception_kind,expected);
    assert.equal(result.native_status,state==='question'?'异常':'已付款待审核');
  }
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('shipping status is recorded for review without importing or auditing',{skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t);
  const bound={...spec,phase:'AUDIT_UNKNOWN',internal:'9001',binding:{warehouse:wh,shop,coid:account.expectedCoid,
    uid:account.expectedUid,company:account.expectedCompany,version:account.bindingVersion,shop_id:'102'}};
  for (const [state,native] of [['delivering','发货中(打单拣货)'],['sent','已发货']]) {
    await page.evaluate(value=>{statusValue=value;},state);
    const found=await flow.run('lookup',{spec:bound},account);
    assert.equal(found.internal,bound.internal);
    assert.equal(found.status,'review');
    assert.equal(found.native_status,native);
  }
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('exact import and full payment read work before audit under the frozen native shop',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow}=await openFixture(t,{shortShop:true});
  const preview=await flow.run('stage_import',{spec},account);
  await flow.run('import',{warehouse:wh,permit:preview.permit,online},account);
  const bound={...spec,phase:'IMPORT_UNKNOWN',binding:preview.binding};
  const result=await flow.run('lookup',{spec:bound,identity_only:true},account);
  assert.equal(result.internal,'9001');
  assert.equal(result.native_status,'已付款待审核');
  assert.equal(result.contact_ok,true);
  const exact={...bound,internal:result.internal};
  const awaiting=await flow.run('payment_detail',{spec:exact},account);
  assert.equal(awaiting.native_status,'已付款待审核');
  assert.deepEqual(awaiting.items.map(({sku,qty,price,amount})=>[sku,qty,price,amount]),[['00001','10','2','20']]);
  await page.evaluate(()=>{statusValue='sent';});
  const shipped=await flow.run('payment_detail',{spec:exact},account);
  assert.equal(shipped.native_status,'已发货');
  assert.deepEqual(shipped.items,awaiting.items);
  await assert.rejects(flow.run('payment_detail',{spec:{...exact,internal:'9002'}},account),/内部单号与原单不同/);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[1,0,0]);
});

test('cancelled original with a masked buyer and unbound internal number returns complete quantities',
  {skip:!fs.existsSync(edge),timeout:60000},async t=>{
  const {page,account,flow,detailReads}=await openFixture(t,{listBuyer:'0***0',detailBuyer:'',
    detailOverrides:{items:[{sku_id:'00001',qty:'10',price:null,amount:null,item_status:'Cancelled'}]}});
  await page.evaluate(()=>{statusValue='cancelled';});
  const bound={...spec,phase:'IMPORT_UNKNOWN',binding:{warehouse:wh,shop,company:account.expectedCompany,
    coid:account.expectedCoid,uid:account.expectedUid,version:account.bindingVersion,shop_id:'102'}};
  const result=await flow.run('lookup',{spec:bound,identity_only:true},account);
  assert.equal(result.internal,'9001');
  assert.equal(result.native_status,'已取消');
  assert.equal(result.buyer_check,'unavailable');
  assert.equal(result.detail_count,1);
  assert.deepEqual(result.items.map(({sku,qty})=>[sku,qty]),[['00001','10']]);
  assert.equal(detailReads.length,1);
  assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
});

test('masked, missing and conflicting buyers on the exact original order',
  {skip:!fs.existsSync(edge),timeout:120000},async t=>{
  const listMask='0***0';
  const swappedBuyer='00020';
  const large=Array.from({length:582},(_,i)=>[String(i+1).padStart(5,'0'),i===581?'45':'18']);
  const scenarios=[
    ['masked list with complete original detail', {listBuyer:listMask,large},'verified','verified',2],
    ['empty list with complete original detail', {listBuyer:null},'verified','verified',2],
    ['masked list and empty detail', {listBuyer:listMask,detailBuyer:''},'unavailable','unavailable',2],
    ['masked detail has conflicting visible digits', {listBuyer:listMask,detailBuyer:'9***0'},'masked_conflict','masked_conflict',2],
    ['masked list and different full detail account', {listBuyer:listMask,detailBuyer:swappedBuyer},'mismatch','mismatch',2],
    ['different full list account', {listBuyer:swappedBuyer},'mismatch','mismatch',0],
    ['complete list account can verify its masked detail', {detailBuyer:listMask},'verified','verified',1],
    ['different full detail account still blocks payment', {detailBuyer:swappedBuyer},'verified','mismatch',1],
    ['detail with a different internal order cannot verify the buyer', {listBuyer:null,detailOverrides:{o_id:'9002'}},'unavailable','unavailable',2],
  ];
  for (const [name,options,lookupBuyer,paymentBuyer,reads] of scenarios) {
    await t.test(name,async sub=>{
      const {page,account,flow,detailReads}=await openFixture(sub,{displayBuyer:listMask,...options});
      await page.evaluate(()=>{statusValue='waitfconfirm';});
      const bound={...spec,phase:'IMPORT_UNKNOWN',binding:{warehouse:wh,shop,company:account.expectedCompany,
        coid:account.expectedCoid,uid:account.expectedUid,version:account.bindingVersion,shop_id:'102'}};
      const found=await flow.run('lookup',{spec:bound,identity_only:true},account);
      assert.equal(found.internal,'9001');
      assert.equal(found.native_status,'已客审待财审');
      assert.equal(found.buyer_check,lookupBuyer);
      assert.equal(found.contact_ok,lookupBuyer==='verified');
      const payment=await flow.run('payment_detail',{spec:{...bound,internal:found.internal}},account);
      assert.equal(payment.buyer_check,paymentBuyer);
      assert.equal(payment.contact_ok,paymentBuyer==='verified');
      if (lookupBuyer==='unavailable'&&!options.detailOverrides) {
        assert.equal(found.detail_count,1);
        assert.deepEqual(found.items,payment.items);
        assert.equal(found.amount,'20.00');
        assert.equal(found.buyer,undefined);
      }
      assert.equal(detailReads.length,reads);
      assert.deepEqual(await page.evaluate(()=>[importCount,auditCount,otherAction]),[0,0,0]);
      if (options.large) {
        assert.equal(payment.detail_count,582);
        assert.equal(payment.items.reduce((n,item)=>n+Number(item.qty),0),10503);
      }
    });
  }
});
