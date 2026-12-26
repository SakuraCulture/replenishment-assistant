import crypto from 'node:crypto';
import {browserFault,locationError} from './browser-recovery.mjs';
import {CatalogError, canonical, check, sha} from './common.mjs';
import {activateControl} from './product-export.mjs';
import {LIST_PATH, ordinaryAudit, queryOrder, readImportResult, readNativeOrder, readOrder} from './order-list.mjs';

const IMPORT_PATH = '/app/order/import/import.aspx';
const PREVIEW_PATH = '/app/order/import/import_show.aspx';
const MULTI = 'MultiCommodity';
const SINGLE = 'SingleCommodity';
const PREVIEW_LIFETIME = 45000;
const IMPORT_DIALOG = 'iframe#epaasDialogFrame';
const IMPORT_MESSAGE = '#msg_top #msg_text';
const IMPORT_COUNTS = /^成功条数\s*[：:]\s*(\d+)\s*[，,]\s*失败条数\s*[：:]\s*(\d+)$/;
const same = (a,b) => canonical(a) === canonical(b);
const displayName = value => String(value || '').trim().replace(/\s+/g,' ');
const workbookName = value => displayName(String(value || '').replace(/_x([0-9a-f]{4})_/gi,
  (_,hex)=>String.fromCharCode(Number.parseInt(hex,16))));

function fail(code, message) { throw new CatalogError(code,message); }
function originAllowed(url) {
  try {
    const loc=new URL(url);
    return loc.protocol==='https:' && /(^|\.)erp321\.com$/.test(loc.hostname);
  } catch {
    // Frames can have an empty URL until their native page has loaded.
    return false;
  }
}

async function one(locator, label, code='ORDER_PAGE_CHANGED') {
  const matches=locator.filter({visible:true});
  await matches.first().waitFor({state:'visible',timeout:15000}).catch(()=>{});
  if (await matches.count()!==1) {
    if(code==='ORDER_PAGE_CHANGED')throw locationError('未找到唯一'+label,code);
    fail(code,'未找到唯一'+label);
  }
  return matches;
}

function importCounts(text) {
  const match=text.match(IMPORT_COUNTS);
  const success_count=Number(match?.[1]),fail_count=Number(match?.[2]);
  if (Number.isSafeInteger(success_count)&&Number.isSafeInteger(fail_count)&&success_count+fail_count===1)
    return {success_count,fail_count};
  return null;
}

async function importDialogOpen(page) {
  // Epaas retains the iframe behind the workspace when the dialog is closed.
  return page.locator(IMPORT_DIALOG).filter({visible:true}).evaluateAll(frames=>frames.some(frame=>{
    const {zIndex}=getComputedStyle(frame);
    return zIndex==='auto'||Number(zIndex)>=0;
  }));
}

async function closeImportReceipt(page, expectedText) {
  if (!await importDialogOpen(page)) return true;
  const receipt=page.frameLocator(IMPORT_DIALOG);
  const native=await receipt.locator(IMPORT_MESSAGE).count()>0;
  const summary=(native?receipt.locator(IMPORT_MESSAGE):receipt.getByText(IMPORT_COUNTS)).filter({visible:true});
  if (await summary.count()!==1) return false;
  const text=(await summary.innerText({timeout:1500})).trim();
  if (!importCounts(text)||(expectedText!==undefined&&text!==expectedText)) return false;
  const close=native?receipt.locator('#msg_top #msg_close').filter({hasText:/^\s*关闭\s*$/}):
    receipt.getByRole('link',{name:'关闭',exact:true});
  await activateControl(close,{timeout:1500,beforeDispatch:async()=>{
    if ((await summary.innerText({timeout:1500})).trim()!==text)
      fail('ORDER_PAGE_CHANGED','网页提示已变化，请先处理当前提示');
  }});
  const hidden=await page.waitForFunction(selector=>{
    const frame=document.querySelector(selector);
    return !frame||!frame.getClientRects().length||Number(getComputedStyle(frame).zIndex)<0;
  },IMPORT_DIALOG,{timeout:1500,polling:100});
  await hidden.dispose().catch(()=>{});
  return true;
}

async function chooseShop(frame, name) {
  const menus=frame.locator('select').filter({has:frame.getByRole('option',{name,exact:true})});
  const select=await one(menus,'店铺选择框','SHOP_AMBIGUOUS');
  const choices=await select.locator('option').evaluateAll((nodes, target)=>
    nodes.filter(n=>n.textContent.trim()===target&&!n.disabled).map(n=>n.value),name);
  if (choices.length!==1||!choices[0]) fail('SHOP_AMBIGUOUS','对应店铺不存在或不唯一');
  await select.selectOption({value:choices[0]});
  if (await select.inputValue()!==choices[0]) fail('SHOP_AMBIGUOUS','原生店铺选择未生效');
  return choices[0];
}

async function chooseImportShop(frame, name) {
  const form=frame.locator('form#form1');
  const widget=form.locator('#shopOrDrpFroms');
  if (!await widget.count()) {
    if (!await form.locator('select').filter({visible:true}).count())
      fail('SHOP_CONTROL_UNAVAILABLE','未识别导入页的店铺下拉框');
    return chooseShop(frame,name);
  }
  const search=await one(widget.locator('input#shopOrDrpFrom'),'店铺搜索框','SHOP_CONTROL_UNAVAILABLE');
  const selection=widget.locator('input#shopOrDrpFrom_v');
  if (await selection.count()!==1)
    fail('SHOP_CONTROL_UNAVAILABLE','导入页缺少唯一的店铺标识字段');
  if (await search.inputValue()) {
    await search.press('Control+a',{timeout:8000});
    await search.press('Backspace',{timeout:8000});
  }
  const list=widget.locator('div._cbb_items');
  if (await list.count()!==1)
    fail('SHOP_CONTROL_UNAVAILABLE','导入页店铺选项容器无法识别');
  if (!await list.isVisible()) await search.click({timeout:8000});
  const labels=(await one(list,'店铺下拉列表','SHOP_CONTROL_UNAVAILABLE'))
    .locator('div._cbb_item > label._cbb_label').filter({visible:true});
  const matches=await labels.evaluateAll((nodes,target)=>nodes
    .filter(node=>node.textContent.trim()===target).map(node=>node.getAttribute('value')),name);
  if (!matches.length) fail('SHOP_NOT_FOUND','导入页未找到全名一致的店铺');
  if (matches.length!==1) fail('SHOP_DUPLICATE','导入页存在多条同名店铺');
  const [id]=matches;
  if (!/^[1-9]\d*$/.test(id||'')) fail('SHOP_CONTROL_UNAVAILABLE','店铺选项缺少可核验的标识');
  const option=labels.and(list.locator(`label._cbb_label[value="${id}"]`));
  if (await option.count()!==1||((await option.textContent({timeout:8000}))||'').trim()!==name)
    fail('SHOP_SELECTION_FAILED','点击前店铺选项已变化');
  try {
    await option.click({timeout:8000});
  } catch {
    fail('SHOP_SELECTION_FAILED','导入页未能选中该店铺');
  }
  // The visible text is searchable. The paired value is what the form submits.
  if (await search.inputValue()!==name||await selection.inputValue()!==id)
    fail('SHOP_SELECTION_FAILED','已选店铺名称或提交标识与目标不一致');
  return id;
}

async function tab(page, name) {
  const tabs=page.getByRole('tab',{name,exact:true}).filter({visible:true});
  if (await tabs.count()!==1) {
    await activateControl(await one(page.locator('a[class^="menuItem"]').filter({hasText:/^订单$/}),'订单菜单'));
    const entries=page.locator('div[class^="title"]').filter({visible:true})
      .filter({has:page.getByText(name,{exact:true})}).or(page.locator('div[class^="title"]').filter({visible:true}).filter({
        hasText:new RegExp('^'+name+'$')}));
    // The captured ERP menu renders two matching labels. The second is the
    // clickable sub-menu in that known structure.
    const count=await entries.count();
    if (count!==1&&count!==2) throw locationError('未定位原生'+name+'入口','ORDER_PAGE_CHANGED');
    await activateControl(entries.nth(count-1));
  }
  const target=await one(tabs,name+'标签');
  if (await target.getAttribute('aria-selected')!=='true') await activateControl(target);
  if (await target.getAttribute('aria-selected')!=='true')
    throw locationError(name+'标签尚未激活','ORDER_PAGE_CHANGED');
}

async function findOrderFrame(page, signature, allowed) {
  const found=[];
  for (const frame of page.frames()){
    if (frame.isDetached()||!allowed(frame.url())) continue;
    try {
      if (await signature(frame)) found.push(frame);
    } catch (error) {
      // The ERP can replace a loading iframe after changing tabs.
      if (!frame.isDetached()) throw error;
    }
  }
  if (found.length>1) throw locationError('订单页面不唯一','ORDER_PAGE_CHANGED');
  return found[0];
}

async function orderFrame(page, signature, allowed, title, timeout=12000) {
  const deadline=Date.now()+timeout;
  while (Date.now()<deadline) {
    const frame=await findOrderFrame(page,signature,allowed);
    if (frame) return frame;
    await new Promise(resolve=>setTimeout(resolve,200));
  }
  if (process.env.JST_AUTO_ORDER_DIAGNOSTIC==='1')
    console.error('订单页面诊断 '+JSON.stringify({phase:title,paths:page.frames().map(f=>f.url().split(/[?#]/)[0]),
      tabs:await page.getByRole('tab').evaluateAll(nodes=>nodes.map(n=>[n.textContent.trim(),n.getAttribute('aria-selected')]))}));
  throw locationError('未取得聚水潭'+title+'的可核验控件','ORDER_PAGE_CHANGED');
}

async function visible(frame) {
  const element=await frame.frameElement();
  return element.isVisible();
}

async function importForm(frame) {
  const {pathname,searchParams}=new URL(frame.url());
  return pathname===IMPORT_PATH && !searchParams.has('source')
    && await frame.locator('form#form1 input#order[type=file]').count()===1 && await visible(frame);
}

async function importPreview(frame) {
  return new URL(frame.url()).pathname===PREVIEW_PATH
    && await frame.locator('form#form1 input#txt_exception_datas').count()===1 && await visible(frame);
}

async function previewStamp(form) {
  const current=await form.evaluate(node=>[performance.timeOrigin,node.action,node.method,
    Array.from(node.elements,field=>[field.id,field.name,field.type,field.value,field.checked,field.disabled])]);
  return sha(canonical(current));
}

function issueCode(message) {
  if (/缺货|库存不足/.test(message)) return 'STOCK_SHORT';
  if (/手机号.*(?:格式|错误|无效)/.test(message)) return 'PHONE_INVALID';
  if (/禁用|停采/.test(message)) return 'PRODUCT_DISABLED';
  if (/商品.*不存在|商品资料|未匹配/.test(message)) return 'PRODUCT_MISSING';
  if (/地址|地区/.test(message)) return 'ADDRESS_INVALID';
  if (/金额|价格|单价/.test(message)) return 'PRICE_DIFF';
  return 'OTHER';
}

function quantityText(value) {
  if (!/^\d+(?:\.\d+)?$/.test(value)) fail('PREVIEW_CHANGED','平台预览数量无法识别');
  return value.replace(/^0+(?=\d)/,'').replace(/(\.\d*?)0+$/,'$1').replace(/\.$/,'');
}

async function readPreview(form, spec) {
  const facts = await form.evaluate(f=>{
    const text = element => (element?.textContent || '').trim();
    const rows = Array.from(f.querySelectorAll('tr'));
    const orders = rows.filter(r=>r.cells.length===20 && r.cells[2].tagName==='TD'
      && text(r.cells[2]) && text(r.cells[2])!=='线上订单号');
    const exceptions = rows.filter(r=>r.cells.length===4 && /^BH[A-F0-9]{24}$/.test(text(r.cells[2])))
      .map(r=>text(r.cells[3]));
    const cells = orders.length===1 ? orders[0].cells : [];
    return {
      action:new URL(f.action).pathname,count:orders.length,online:text(cells[2]),
      status:text(cells[7]),courier:text(cells[12]),
      items:cells[13] ? Array.from(cells[13].querySelectorAll('span'),text) : [],
      invalidItems:!!cells[13]?.querySelector('.no_in_itemsku'),
      exceptionData:f.querySelector('#txt_exception_datas')?.value,exceptions,
      amounts:text(cells[17]).match(/[￥¥]\s*[\d,]+(?:\.\d+)?/g)||[],
    };
  });
  const issues = new Set(facts.exceptions.map(issueCode));
  if (facts.invalidItems) issues.add('PRODUCT_MISSING');
  if (typeof facts.exceptionData!=='string') fail('ORDER_PAGE_CHANGED','预览缺少异常校验字段');
  if (facts.exceptionData && !issues.size) issues.add('OTHER');
  const evidence = {online:spec.online,shop:spec.shop,lines:[],amount:null,issues:[...issues]};
  if (issues.has('PHONE_INVALID'))
    fail('PREVIEW_ISSUES','聚水潭提示手机号不符合格式，请核对本仓买家和收货资料');
  if (issues.size) {
    if (process.env.JST_AUTO_ORDER_DIAGNOSTIC==='1') {
      const summarize = value => {
        let text=String(value||'');
        for (const secret of Object.values(spec.contact).filter(Boolean).sort((a,b)=>b.length-a.length))
          text=text.replaceAll(secret,'[已隐藏]');
        return text.replace(/\d{7,}/g,'[已隐藏]').slice(0,240);
      };
      let format='text';
      try {
        const value=JSON.parse(facts.exceptionData);
        format=Array.isArray(value) ? 'array:'+value.length : value===null ? 'null' : typeof value;
      } catch {}
      console.error('订单页面诊断 '+JSON.stringify({phase:'preview-issues',issues:[...issues],
        detail:facts.exceptions.slice(0,5).map(summarize),rows:facts.count,
        renderedItems:facts.items.length,invalidItems:facts.invalidItems,hiddenLength:facts.exceptionData.length,format}));
    }
    return evidence;
  }
  const single=spec.import_format===SINGLE;
  if (single && facts.count!==1)
    fail('PREVIEW_CHANGED','单商品格式预览识别到 '+facts.count+' 张订单，整单必须只生成一张，未提交');
  if (facts.action!==PREVIEW_PATH || facts.count!==1 || facts.online!==spec.online
      || facts.status!=='已付款待审核' || facts.courier!=='现场取货')
    fail('PREVIEW_CHANGED','预览订单号、订单数、付款状态或取货方式不符');
  if (facts.items.length!==spec.lines.length)
    fail('PREVIEW_CHANGED','平台预览商品款数与原生成单不同');
  const observed = new Map();
  for (const raw of facts.items) {
    const item=displayName(raw).match(/^(.*) \* ([\d,]+(?:\.\d+)?)$/);
    if (!item) fail('PREVIEW_CHANGED','平台预览商品数量格式无法识别');
    const key=JSON.stringify([item[1],quantityText(item[2].replace(/,/g,''))]);
    observed.set(key,(observed.get(key)||0)+1);
  }
  // The native preview may sort rows. Match the displayed names and quantities
  // as a multiset, with exact SKU verification on the resulting order.
  const missing=[];
  const names=new Set();
  for (const [sku,qty] of spec.lines) {
    const name=workbookName(spec.preview_names?.[sku]);
    if (single && name && names.has(name))
      fail('PREVIEW_CHANGED','整单含同名商品，平台预览无法按名称区分编码，未提交');
    if (single) names.add(name);
    const amount=quantityText(qty);
    const key=JSON.stringify([name,amount]);
    const count=observed.get(key)||0;
    if (!name || !count) missing.push([sku,name,amount]);
    else if (count===1) observed.delete(key);
    else observed.set(key,count-1);
    evidence.lines.push([sku,amount]);
  }
  if (missing.length) {
    if (process.env.JST_AUTO_ORDER_DIAGNOSTIC==='1')
      console.error('订单页面诊断 '+JSON.stringify({phase:'preview-quantity',missing:missing.length,
        sample:missing.slice(0,3),unexpected:[...observed.keys()].slice(0,3).map(key=>JSON.parse(key))}));
    fail('PREVIEW_CHANGED','平台预览有'+missing.length+'款商品或数量与原生成单不同');
  }
  evidence.amount = facts.amounts[0]?.replace(/[￥¥,\s]/g,'') ?? null;
  if (single) {
    if (evidence.amount===null) fail('PREVIEW_CHANGED','整单预览未返回可核验的金额，未提交');
    evidence.import_format=SINGLE;
    evidence.order_count=facts.count;
  }
  return evidence;
}

export class OrderPages {
  constructor({allowed=originAllowed}={}) {
    this.allowed=allowed;
  }

  async openImport(page, spec) {
    const signature=async f=>await importForm(f)||await importPreview(f);
    let frame=await findOrderFrame(page,signature,this.allowed);
    if (!frame) {
      await tab(page,'导入订单');
      frame=await orderFrame(page,signature,this.allowed,'导入表单');
    }
    if (new URL(frame.url()).pathname===PREVIEW_PATH) {
      // The portal can leave an old, unsubmitted preview in this tab.
      // Return to a fresh form with GET. Never invoke the preview confirmation.
      const target=new URL(IMPORT_PATH,frame.url());
      if (!this.allowed(target.href)) fail('ORDER_PAGE_CHANGED','导入表单地址无法核验');
      await frame.goto(target.href,{waitUntil:'domcontentloaded',timeout:12000});
      frame=await orderFrame(page,importForm,this.allowed,'导入表单');
    }
    const mode=await one(frame.locator('#importbyshop'),'按店铺导入选项');
    if (!await mode.isChecked()) await mode.check({timeout:8000});
    if (!await mode.isChecked()) fail('ORDER_PAGE_CHANGED','未选中按店铺导入');
    const shop_id=await chooseImportShop(frame,spec.shop);
    return {frame,shop_id};
  }

  async orderList(page) {
    const signature=async frame=>{
      if (new URL(frame.url()).pathname!==LIST_PATH || !await visible(frame)) return false;
      const filterFrame=frame.locator('#s_filter_frame');
      if (await filterFrame.count()!==1) return false;
      const filters=filterFrame.contentFrame();
      return await filters.locator('input#so_id').count()===1
        && await filters.locator('span.btn_search[onclick="FullSearch()"]').count()===1;
    };
    const current=await findOrderFrame(page,signature,this.allowed);
    if (current) return current;
    await tab(page,'订单');
    return orderFrame(page,signature,this.allowed,'订单列表',30000);
  }

  async lookup(page, spec, signal, pendingOnly, nativeOnly=false) {
    const shop_id = spec.binding?.shop_id;
    if (!/^[1-9]\d*$/.test(shop_id||'')) fail('ACCOUNT_CHANGED','原任务未保存已核对的店铺标识');
    const frame = await this.orderList(page);
    return {...await readOrder(page,frame,spec,{pendingOnly,nativeOnly},signal),shop_id};
  }

  async paymentDetail(page,spec,signal) {
    if(!/^[1-9]\d*$/.test(spec.internal||'')||!/^[1-9]\d*$/.test(spec.binding?.shop_id||''))
      fail('ACCOUNT_CHANGED','缺少已绑定的店铺和内部订单号');
    return readNativeOrder(page,await this.orderList(page),spec,{payment:true},signal);
  }

  async importResult(page,spec,signal,options) {
    if (!/^[1-9]\d*$/.test(spec.binding?.shop_id||'')) fail('ACCOUNT_CHANGED','原任务未保存已核对的店铺标识');
    return readImportResult(page,await this.orderList(page),spec,signal,options);
  }

  async reusePreview(page,spec,signal,previous) {
    const {frame,stamp,shop_id,expires,facts}=previous;
    if (expires<=Date.now()||frame.isDetached()||!this.allowed(frame.url())
        ||new URL(frame.url()).pathname!==PREVIEW_PATH) return null;
    try {
      if (!await importPreview(frame)) await tab(page,'导入订单');
      if (await findOrderFrame(page,importPreview,this.allowed)!==frame) return null;
      const preview=frame.locator('form#form1').filter({visible:true});
      if (await preview.count()!==1||await previewStamp(preview)!==stamp) return null;
      const result=await readPreview(preview,spec);
      if (!same(result,facts)||await previewStamp(preview)!==stamp||expires<=Date.now()) return null;
      return {...result,shop_id,preview,page,frame,stamp,reusedPreview:true};
    } catch (error) {
      check(signal);
      if (browserFault(error,page)==='connection') throw error;
      return null;
    }
  }

  async preview(page,spec,signal,previous) {
    const list=await this.orderList(page);
    if (await queryOrder(page,list,spec,null,signal)) fail('ORDER_EXISTS','该店铺与线上单号已存在，需核对原单');
    check(signal);
    const file=Buffer.from(spec.file||'','base64');
    if (!file.length||file.length>3000000||sha(file)!==spec.sha) fail('ORDER_FILE','制表文件摘要或大小不符');
    const format=spec.import_format??MULTI;
    if (format!==MULTI && format!==SINGLE) fail('ORDER_FILE','聚水潭导入格式无法核验');
    if (previous) {
      const retained=await this.reusePreview(page,spec,signal,previous);
      if (retained) return retained;
    }
    const {frame,shop_id}=await this.openImport(page,spec);
    if (spec.binding && shop_id!==spec.binding.shop_id) fail('ACCOUNT_CHANGED','原任务店铺标识已变化');
    const options=['#importbyshop','#'+format,'#sku_price','#default_pay_date'];
    for (const selector of options.slice(1)) await frame.locator(selector).check({timeout:8000});
    const filename=spec.online+'.xls';
    await frame.locator('input#order[type=file]').setInputFiles({
      name:filename,mimeType:'application/vnd.ms-excel',buffer:file});
    const pane=frame.locator('form#form1');
    const button=pane.locator('span#btnImport').filter({hasText:/^确认导入订单$/});
    const navigation=frame.waitForURL(url=>this.allowed(url.href)&&url.pathname===PREVIEW_PATH,
      {waitUntil:'domcontentloaded',timeout:35000});
    navigation.catch(()=>{});
    await activateControl(button,{beforeDispatch:async()=>{
      const selected=await pane.evaluate((f,opts)=>{
        const files=f.querySelector('input#order')?.files;
        return {shop:f.querySelector('#shopOrDrpFrom')?.value,id:f.querySelector('#shopOrDrpFrom_v')?.value,
          checked:opts.every(v=>f.querySelector(v)?.checked),count:files?.length,
          name:files?.[0]?.name,size:files?.[0]?.size,path:new URL(f.action).pathname,method:f.method,
          format:f.querySelector('input[name="import_formart"]:checked')?.value};
      },options);
      if (selected.shop!==spec.shop || selected.id!==shop_id || !selected.checked || selected.count!==1
          || selected.name!==filename || selected.size!==file.length || selected.path!==PREVIEW_PATH || selected.method!=='post'
          || (format===SINGLE&&selected.format!==SINGLE))
        fail('PREVIEW_CHANGED','聚水潭预览前文件、店铺或导入选项已变化');
      check(signal);
    }});
    await navigation.catch(()=>fail('ORDER_PAGE_CHANGED','聚水潭没有返回当前文件的预览'));
    const preview=await one(pane,'聚水潭订单预览');
    const result=await readPreview(preview,spec);
    return {...result,shop_id,preview,page,frame,stamp:await previewStamp(preview)};
  }

  async dispatchImport(staged, spec, signal, beforeClick) {
    const {preview,page}=staged;
    const controls=preview.locator('span.btnImport').filter({hasText:/^确定导入$/,visible:true});
    const actions=await controls.evaluateAll(nodes=>nodes.map(n=>n.getAttribute('onclick')));
    // The single preview can show the same native action above and below the table.
    if (![1,2].includes(actions.length) || actions.some(action=>action!=='Confirm()'))
      fail('ORDER_PAGE_CHANGED','未找到可核验的单张订单最终导入控件');
    if (await importDialogOpen(page))
      fail('ORDER_PAGE_CHANGED','已有平台回执窗口，未发起本次导入');
    const receiptFrame=page.locator(IMPORT_DIALOG);
    const summaryText=receiptFrame.contentFrame().getByText(IMPORT_COUNTS);
    let previous=null,newReceipt=null;
    try {
      await activateControl(controls.first(),{
        beforeDispatch:async()=>{
          if (staged.reusedPreview&&await previewStamp(preview)!==staged.stamp)
            fail('PREVIEW_CHANGED','最终导入前原预览页面已变化');
          const {amount,...scope}=await readPreview(preview,spec);
          if (!same(scope,staged.evidence)||((spec.import_format===SINGLE||staged.reusedPreview)&&amount!==staged.amount))
            fail('PREVIEW_CHANGED','最终导入前预览内容已变化');
          if (await importDialogOpen(page))
            fail('ORDER_PAGE_CHANGED','已有平台回执窗口，未发起本次导入');
          previous=await page.evaluateHandle(({frameSelector,messageSelector})=>{
            const message=document.querySelector(frameSelector)?.contentDocument?.querySelector(messageSelector);
            return message?{message,child:message.firstChild,text:message.textContent}:null;
          },{frameSelector:IMPORT_DIALOG,messageSelector:IMPORT_MESSAGE});
          if (await previous.evaluate(value=>value===null)) {
            await previous.dispose();
            previous=null;
            if (await receiptFrame.count()===1&&await summaryText.count()>0) {
              const priorFrame=await (await receiptFrame.elementHandle()).contentFrame();
              if (priorFrame) {
                newReceipt=page.waitForEvent('framenavigated',{predicate:frame=>frame===priorFrame,timeout:15000});
                newReceipt.catch(()=>{});
              }
            }
          }
          check(signal);
          beforeClick();
        }});
      return {previous,newReceipt,summaryText};
    } catch (error) {
      await previous?.dispose().catch(()=>{});
      throw error;
    }
  }

  async finishImport(staged, spec, signal) {
    let mayHaveClicked=false;
    let response;
    try {
      response=await this.dispatchImport(staged,spec,signal,()=>{mayHaveClicked=true;});
    } catch (error) {
      if (mayHaveClicked) throw error;
      fail('ORDER_IMPORT_NOT_DISPATCHED',error instanceof CatalogError ? error.message : '最终导入页面未就绪');
    }
    const {previous,newReceipt,summaryText}=response;
    let text;
    if (previous) {
      try {
        const current=await staged.page.waitForFunction(({previous,frameSelector,messageSelector,pattern})=>{
          const iframe=document.querySelector(frameSelector);
          if (!iframe?.getClientRects().length||Number(getComputedStyle(iframe).zIndex)<0) return false;
          const message=iframe.contentDocument?.querySelector(messageSelector);
          if (!message?.getClientRects().length) return false;
          // Epaas rewrites the message HTML in place even when two receipts both say 1/0.
          if (message===previous.message&&message.firstChild===previous.child&&message.textContent===previous.text) return false;
          const text=message.innerText.trim();
          return new RegExp(pattern).test(text)&&text;
        },{previous,frameSelector:IMPORT_DIALOG,messageSelector:IMPORT_MESSAGE,pattern:IMPORT_COUNTS.source},
        {timeout:15000,polling:100});
        try { text=await current.jsonValue(); }
        finally { await current.dispose().catch(()=>{}); }
      } catch {
        fail('ORDER_IMPORT_RECEIPT_UNKNOWN','未读到本次导入的新回执，请核对原线上单号');
      } finally {
        await previous.dispose().catch(()=>{});
      }
    } else {
      if (newReceipt) await newReceipt.catch(()=>fail('ORDER_IMPORT_RECEIPT_UNKNOWN','未读到本次导入的新回执，请核对原线上单号'));
      const summary=await one(summaryText,'本次导入回执','ORDER_IMPORT_RECEIPT_UNKNOWN');
      if (!await importDialogOpen(staged.page))
        fail('ORDER_IMPORT_RECEIPT_UNKNOWN','未显示本次导入的新回执，请核对原线上单号');
      text=(await summary.innerText()).trim();
    }
    const counts=importCounts(text);
    if (!counts)
      fail('ORDER_IMPORT_RECEIPT_UNKNOWN','聚水潭回执张数与本次单张导入不符，请核对原线上单号');
    const result={...counts,text,observed_at:new Date().toISOString()};
    // Retain the verified receipt even if the browser cannot dismiss its dialog.
    await closeImportReceipt(staged.page,text).catch(()=>false);
    return result;
  }

  async dismissImportReceipt(page) {
    const closed=await closeImportReceipt(page).catch(error=>{
      if (browserFault(error,page)==='connection') throw error;
      return false;
    });
    if (!closed) fail('ORDER_PAGE_CHANGED','聚水潭有提示窗口未关闭，请处理网页提示后再按原线上单号核对');
  }

  async finishAudit(staged, spec, signal) {
    await ordinaryAudit(staged,spec,signal);
  }
}

export class OrderFlow {
  constructor(driver,{pages=new OrderPages()}={}) {
    this.driver=driver;this.pages=pages;
    this.permits=new Map();
    this.previews=new WeakMap();
  }
  async run(action, input, account, signal, onPage) {
    check(signal);
    if (action==='import'||action==='audit'){
      const hold=this.permits.get(input.permit);
      this.permits.delete(input.permit);
      if (!hold||hold.action!==action||hold.spec.online!==input.online
          ||(action==='audit'&&(hold.spec.internal!==input.internal||hold.expires<Date.now())))
        fail('PREVIEW_CHANGED','原预览或普通审核许可已失效');
      if (hold.spec.warehouse!==account?.warehouse||hold.binding.coid!==account.expectedCoid||
          hold.binding.uid!==account.expectedUid||hold.binding.company!==account.expectedCompany
          ||hold.binding.version!==account.bindingVersion)
        fail('ACCOUNT_CHANGED','聚水潭仓账号绑定已变化');
      if (action==='import'){
        try {
          if (hold.expires<Date.now()) fail('ORDER_IMPORT_NOT_DISPATCHED','本次预览许可已到期');
          if (hold.staged.reusedPreview
              && hold.mark!==await this.driver.orderMark(hold.staged.page,account).catch(()=>null))
            fail('ORDER_IMPORT_NOT_DISPATCHED','本仓账号会话已变化，请重新预览');
          const receipt=await this.pages.finishImport(hold.staged,hold.spec,signal);
          return {dispatched:true,...(receipt?{receipt:{...receipt,online:hold.spec.online,binding:hold.binding}}:{})};
        } catch (error) {
          if (error.code!=='ORDER_IMPORT_NOT_DISPATCHED') throw error;
          return {dispatched:false,not_sent:{permit:input.permit,online:hold.spec.online,binding:hold.binding,
            file_sha:hold.spec.sha,reason:error.message,observed_at:new Date().toISOString()}};
        }
      }
      await this.pages.finishAudit(hold.staged,hold.spec,signal);
      return {dispatched:true};
    }
    this.permits.clear();
    // The relaxed comparison is read-only. Never trust a spec flag on a
    // preview, an authorization, an audit, or a manual replacement.
    const originalRead=input.daily_original===true&&
      (action==='payment_detail'||action==='lookup'&&input.identity_only===true);
    const spec=input.spec&&{...input.spec,originalRead};
    if (!spec||!/^BH[A-F0-9]{24}$/.test(spec.online||'')||spec.warehouse!==account?.warehouse||
        typeof spec.shop!=='string'||!spec.shop.trim()) fail('ACCOUNT_UNVERIFIED','缺少原订单和已核验仓账号');
    const page=await this.driver.page(account,signal,{reuseOrderPage:!(originalRead&&input.reenter_page),
      retainedOnly:action==='payment_detail'&&input.retained_only===true});
    onPage?.(page);
    const lastPreview=this.previews.get(page);
    this.previews.delete(page);
    const {scope,mark}=this.driver.orderScope
      ? await this.driver.orderScope(page,account,{fresh:action==='probe'||action==='preview'||action==='stage_import'||action==='stage_audit',readOriginal:originalRead})
      : await this.driver.query(page,account);
    if (scope.uid!==account.expectedUid||scope.coid!==account.expectedCoid||(!originalRead&&scope.company!==account.expectedCompany))
      fail('ACCOUNT_CHANGED','浏览器企业或用户身份与原仓账号不同');
    if(spec.allocated_coid!==undefined&&spec.allocated_coid!==scope.coid)
      fail('ACCOUNT_CHANGED','企业ID与原分配不一致，不得预览');
    if((originalRead || spec.binding) && (spec.binding?.coid!==scope.coid ||
        spec.binding.warehouse!==spec.warehouse || spec.binding.shop!==spec.shop ||
        !/^[1-9]\d*$/.test(spec.binding.shop_id||'')))
      fail('ACCOUNT_CHANGED','原企业ID、仓或平台店铺未核实，未继续办理');
    check(signal);
    await this.pages.dismissImportReceipt?.(page);
    check(signal);
    const scoped=originalRead?{warehouse:account.warehouse,shop:spec.shop,coid:scope.coid}:{warehouse:spec.warehouse,shop:spec.shop,company:scope.company,
      coid:scope.coid,uid:scope.uid,version:account.bindingVersion};
    if (action==='probe') {
      const {shop_id}=await this.pages.openImport(page,spec);
      if(!/^[1-9]\d*$/.test(shop_id||'') || spec.binding && shop_id!==spec.binding.shop_id)
        fail('ACCOUNT_CHANGED','平台店铺ID与原店铺不同或未核实');
      return {binding:{...scoped,shop_id}};
    }
    if(action==='payment_detail') {
      const binding={...scoped,shop_id:spec.binding?.shop_id};
      if(!originalRead&&!same(binding,spec.binding)) fail('ACCOUNT_CHANGED','核验店铺与原付款资料的绑定不同');
      const {frame,row,native,buyer,lines,...facts}=await this.pages.paymentDetail(page,spec,signal);
      if(originalRead&&facts.found&&(facts.internal!==spec.internal||facts.online!==spec.online||
          facts.shop!==spec.shop||String(facts.shop_id??native?.shop_id)!==spec.binding.shop_id))
        fail('ACCOUNT_CHANGED','订单明细所属仓、店铺或单号与原任务不同');
      return {...facts,binding,online:spec.online,internal:spec.internal};
    }
    let observed;
    if (action==='lookup'&&input.identity_only===true)
      observed=await this.pages.importResult(page,spec,signal,{includePayment:input.include_payment===true});
    else if (['lookup','stage_audit'].includes(action)) observed=await this.pages.lookup(page,spec,signal,action==='stage_audit');
    else {
      const previous=action==='stage_import'&&mark&&lastPreview?.mark===mark
        && spec.sha===lastPreview.sha&&(spec.import_format??MULTI)===lastPreview.format
        && lastPreview.facts.online===spec.online&&same(lastPreview.binding,spec.binding) ? lastPreview : undefined;
      observed=await this.pages.preview(page,spec,signal,previous);
    }
    check(signal);
    const {frame,row,detail,preview,page:previewPage,shop_id,buyer,stamp,reusedPreview,payment_receipt:payment,...facts}=observed;
    const binding={...scoped,shop_id};
    if (!/^[1-9]\d*$/.test(shop_id||'')||(originalRead?
       shop_id!==spec.binding.shop_id||facts.found&&(facts.shop!==spec.shop||facts.online!==spec.online):
       spec.binding&&(action==='preview'?shop_id!==spec.binding.shop_id:!same(binding,spec.binding))))
      fail('ACCOUNT_CHANGED','核验店铺与本次目标或原任务不同');
    if (action==='preview'&&mark&&this.driver.orderMark&&stamp&&!facts.issues?.length) {
      this.previews.set(page,{frame,stamp,shop_id,binding,mark,sha:spec.sha,format:spec.import_format??MULTI,
        facts,expires:Date.now()+PREVIEW_LIFETIME});
    }
    if (action==='lookup'||action==='preview')
      return payment ? {...facts,binding,payment_receipt:{...payment,binding}} : {...facts,binding};
    if (action==='stage_audit'&&(!facts.found||facts.status!=='awaiting'||facts.internal!==spec.internal))
      fail('PREVIEW_CHANGED','原订单当前不处于可普通审核状态');
    const permit=crypto.randomUUID();
    const staged={frame,row,detail,preview,page:previewPage,internal:facts.internal,stamp,reusedPreview,amount:facts.amount,evidence:{
      online:facts.online,shop:facts.shop,lines:facts.lines,issues:facts.issues}};
    if (action==='stage_import'&&spec.import_format===SINGLE) {
      if (facts.order_count!==1||facts.import_format!==SINGLE||facts.amount==null)
        fail('PREVIEW_CHANGED','单商品格式缺少一张整单的预览凭据，未提交');
      staged.evidence.order_count=facts.order_count;
      staged.evidence.import_format=facts.import_format;
    }
    const expires=reusedPreview ? lastPreview.expires : Date.now()+PREVIEW_LIFETIME;
    this.permits.set(permit,{action:action==='stage_import'?'import':'audit',spec,binding,staged,mark,expires});
    return {...facts,binding,permit};
  }
}
