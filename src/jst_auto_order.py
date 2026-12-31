"""Prepare, submit and reconcile exact, warehouse-scoped 聚水潭 order tasks."""
from io_stages import timed
from contextlib import closing, contextmanager
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import base64
import re
import time

import jst_auto_order_store as store
import jst_auto_order_template as template
import jst_order_confirmation as confirmation
import jst_order_payment as order_payment
import jst_order_store as allocations
import lifecycle_store
import payment_shop_names
import work_repository as wr
from catalog_sync_client import ComponentError
from export_progress import RowProgress
from jst_allocation import number
from jst_delivery_profiles import save_profile
from jst_order_guards import require_generation, require_generation_basis, saved_execution_reason, upstream_stamp
from payment_references import HEAD_KEYS, reference_key
from runtime_support import checkpoint, Cancelled
from sqlite_write import begin, commit


class Check(ValueError):
    """Business message without recipient or browser-session data."""


class PlatformCheck(Check):
    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code=code


ORDINARY_AUDIT_DONE = confirmation.AUDITED
SHIPPING_PLATFORM_STATES = confirmation.SHIPPING
REVIEW_PLATFORM_STATES = confirmation.REVERSED
GENERATION_CHANGED = '外部原单已查到，本机原生成版本已变化，请核对关联'


def show_name(head):
    return ' / '.join((head.get('name') or head['store'],head['warehouse'],head['number']))


def load_profiles(path, heads, progress=lambda _:None, cancel=None):
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        return {(h['store'],h['warehouse']):store.profile(db,h['store'],h['warehouse']) for h in heads}


def _shop(db, h):
    from store_links import require
    try:
        require(db, [h['store']])
    except wr.Conflict as exc:
        raise Check(str(exc)) from exc
    row=None
    if payment_shop_names.has(db,'lifecycle_mappings'):
        row=db.execute("SELECT payload FROM lifecycle_mappings WHERE stage='payment' AND name=?",
                       (payment_shop_names.key(h['store'],h['warehouse']),)).fetchone()
    value=wr.loads(row[0]) if row else {}
    if (value.get('store'),value.get('warehouse'))!=(h['store'],h['warehouse']) or not value.get('name') or not value.get('version'):
        raise Check('缺少该仓聚水潭店铺名称，请在“聚水潭店铺名称维护”中补齐')
    return {k:value[k] for k in ('name','version')}


def _online(h):
    # The default for a new task must be stable through previews and reloads.
    return 'BH'+sha256(('replenishment-jst-v1:'+h['number']).encode('utf-8')).hexdigest()[:24].upper()


def _successor_online(db, head):
    from jst_cancellation import redo_case
    case = redo_case(db, head)
    return (case or {}).get('successor')


def _generation_proof(db, generation, digest):
    require_generation(db,generation,digest)
    require_generation_basis(db,generation)
    products=generation.get('signed_products',generation['basis']['products'])
    return {'digest':digest,'bid':generation['bid'],'batch_id':generation.get('batch_id'),
            'legacy_products':generation.get('signed_products',{}),
            'stamp':upstream_stamp(db,generation['head'],products)}


def _require_inputs(db, p):
    proof=p['generation']
    successor = _successor_online(db, p['head'])
    if successor is not None and p['online'] != successor:
        raise Check('仓单执行轮次已变化，请刷新后重新准备下单')
    require_generation(db,{'head':p['head'],'gid':p['gid'],**proof},proof['digest'])
    if upstream_stamp(db,p['head'],proof['legacy_products'])!=proof['stamp']:
        raise Check('门店回传或运营签发已更新，请按有效生成单重新制表')
    if _shop(db,p['head'])!=p['shop'] or store.profile(db,p['head']['store'],p['head']['warehouse'])!=p['profile']:
        raise Check('店铺对应或收货资料已更新，请重新制表并预览')


def _require_plan(db, p):
    from jst_manual_outcome import check_risk
    check_risk(db,p['head'])
    _require_inputs(db,p)
    from store_consumables import require_document
    require_document(db, p['head'], (line[0] for line in p['lines']))
    reason=saved_execution_reason(db,p['head'],allow_redo=True)
    if reason:
        raise Check(reason+'，请核对原订单')


def selection(records, chosen):
    result=[r for r in records if (r['head']['oid'],r['head']['warehouse']) in chosen]
    if not result:
        raise Check('请勾选要制表的仓单')
    for r in result:
        if not r['gid'] or r['state'] != 'ready':
            message = show_name(r['head']) + '：需要当前有效的已保存生成单'
            if r.get('reason'):
                message += '\n' + r['reason']
            if r['state'] == 'pending' and not r['gid']:
                message += ('\n已有聚水潭原单，请先在「自动下单任务」核对。'
                            '已有分配批次时继续原批。首次分配可点「准备新分配批次」。')
            raise Check(message)
    return [{'gid':r['gid'],'head':r['head']} for r in result]


@timed
def _render_native(work, cancel):
    """No browser, live client, allocation or ledger writes in the worker."""
    path, row, order_phone, expected_setup = work
    h=row['head']
    stats={}
    try:
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            generation,digest=allocations.read_generation(db,row['gid'])
            h=generation['head']
            if any(h[k]!=row['head'][k] for k in HEAD_KEYS):
                raise Check('所选仓单已变化，请刷新结果页')
            old = store.read_warehouse_order(db,h)
            if expected_setup is not None and any((old or {}).get(k)!=expected_setup[k] for k in ('online','sequence')):
                raise Check('确认后的原下单任务已变化，请核对原任务')
            if old and (old['stage'] in store.RELEASED or store.manual_pending(old)):
                return {'existing': old['online'], 'head': h, 'sequence': old['sequence'], 'stats': stats}
            successor = _successor_online(db,h) if not old else None
            basis = successor or (_online(h) if not old else None)
            online = old['online'] if old else store.after_withdrawals(db,basis)
            proof=_generation_proof(db,generation,digest)
            reason=saved_execution_reason(db,h,allow_redo=True)
            if reason:
                raise Check(reason+'，请核对原订单')
            shop=_shop(db,h)
            profile=store.profile(db,h['store'],h['warehouse'])
            if expected_setup is not None and (shop!=expected_setup['shop']
                    or (profile or {}).get('version')!=expected_setup['profile_version']):
                raise Check('确认后的配送或店铺资料已变化，请重新核对')
        contacts=(profile or {}).get('values',{})
        if order_phone is not None:
            contacts={**contacts,'phone':order_phone}
        missing=[title for k,(_,title) in template.CONTACT.items() if not contacts.get(k)]
        if missing:
            raise Check('缺少'+'、'.join(missing))
        lines,stats=template.order_lines(generation['rows'],cancel)
        import_format=template.SINGLE if stats['sku_cell_chars']>template.MAX_CELL else template.MULTI
        workbook,template_sha=template.make_file(contacts,online,lines,stats,import_format=import_format,cancel=cancel)
        snapshot={'head':h,'gid':row['gid'],'generation':proof,'online':online,'shop':shop,'profile':profile,
                  'lines':lines,'stats':{**stats,'file_bytes':len(workbook)},'template_sha':template_sha}
        if import_format==template.SINGLE:
            snapshot['import_format']=import_format
        if order_phone is not None:
            snapshot['order_phone']=order_phone
        return {'snapshot': snapshot, 'workbook': workbook, 'stats': stats,
                'head': h, 'sequence': (old or {}).get('sequence'), 'basis': basis, 'successor': successor}
    except ValueError as exc:
        return {'error': str(exc), 'head': h, 'stats': stats}


def _publish_native(path,row,prepared,cancel,progress):
    checkpoint(cancel)
    if 'error' in prepared:
        raise Check(prepared['error'])
    h=prepared['head']
    if any(h[k]!=row['head'][k] for k in HEAD_KEYS):
        raise Check('仓单归属变化，请按签发修订核对')
    if 'existing' in prepared:
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            old=store.read_warehouse_order(db,h)
            if (not old or old['online']!=prepared['existing'] or old['sequence']!=prepared['sequence']
                    or not (old['stage'] in store.RELEASED or store.manual_pending(old))):
                raise Check('原任务已更新，请查看原下单记录')
            return old['online']
    doc=prepared['snapshot']
    if doc['gid']!=row['gid'] or doc['head']!=h:
        raise Check('制表未绑定所选分配结果，未办理')
    if sha256(template.TEMPLATE.read_bytes()).hexdigest()!=doc['template_sha']:
        raise Check('制表时模板发生变化，未采用，请核对模板')
    # Only this caller serializes the final recheck, sequence and workbook.
    from workbench_writer import transaction
    with transaction(path,cancel,operation='jst.prepare',progress=progress) as db:
        _require_plan(db,doc)
        if prepared['sequence'] is None:
            number=store.after_withdrawals(db,prepared['basis'])
            if _successor_online(db,h)!=prepared['successor'] or number!=doc['online']:
                raise Check('撤回记录或线上单号已变化，请按原单核对')
        store.schema(db)
        store.put_prepared(db,doc,prepared['workbook'],prepared['sequence'])
    return doc['online']


def _single_native(work,cancel,progress,started):
    from host_admission import admitted
    from local_io_lanes import Outcome
    for entry,amount in work:
        checkpoint(cancel)
        with admitted('export',amount,cancel,progress):
            started(entry)
            value=_render_native(entry,cancel)
            yield entry, Outcome(value)


def _native_jobs(path,selected,order_phone,expected_setup):
    from host_admission import MIB
    for row in selected:
        with closing(wr.read_connection(path)) as db:
            size=db.execute('SELECT length(CAST(payload AS BLOB)) FROM jst_generations WHERE gid=?',
                            (row['gid'],)).fetchone() if allocations.exists(db) else None
        amount=384*MIB+16*(size[0] if size and size[0] else 0)
        yield (path,{'head':row['head'],'gid':row['gid']},order_phone,expected_setup),amount


@timed
def prepare(path, selected, progress=lambda _:None, cancel=None, *, order_phone=None, expected_setup=None):
    """Freeze one portable native file per valid local warehouse order."""
    from platform_order_scope import require_single
    require_single(path,selected,lambda row:row['head'])
    if order_phone is not None and (len(selected)!=1 or not re.fullmatch(r'[0-9]{11}',order_phone)):
        raise Check('单次测试号码只可用于一张仓单，需填11位数字')
    from fulfillment_io_policy import current as io_options
    from local_io_lanes import ordered, width
    from io_stages import trace
    from work_progress import report
    ready=[];failed=[]
    requested=io_options(path).lanes
    count=len(selected)
    lanes=width(requested,count,threshold=12)
    # Preserve original serial behaviour for retries of one and the same
    # warehouse order within a selection. Never fan out live operations.
    if len({(row['head']['oid'], row['head']['warehouse']) for row in selected})!=count:
        lanes=1
    trace('聚水潭本机制表入队', requested=requested, width=lanes, count=count)
    def started(work):
        progress(RowProgress('制表 '+show_name(work[1]['head']),len(ready)+len(failed),count))
    work=_native_jobs(path,selected,order_phone,expected_setup)
    stream = (_single_native(work,cancel,progress,started) if lanes==1 else
              ordered(work,_render_native,lanes,'export',cancel,progress,
                      label='聚水潭制表',started=started,retain=True))
    with closing(stream):
        for entry, outcome in stream:
            if outcome.error:
                raise outcome.error
            dto=outcome.value
            try:
                online=_publish_native(path,entry[1],dto,cancel,progress)
                ready.append(online)
                trace('聚水潭本机制表已登记', existing='existing' in dto)
            except ValueError as exc:
                h=dto['head']
                failed.append({'order':show_name(h),'warehouse':h['warehouse'],'number':h['number'],
                               'reason':str(exc),'stats':dto['stats']})
            finally:
                report('done',current=len(ready),total=count,label='已备表',
                       text=f'已备表或沿用 {len(ready)}/{count} 张 · 待核 {len(failed)} 张 · 本步不导入')
    trace('聚水潭本机制表完成',ready=len(ready),failed=len(failed))
    return {'ready':ready,'failed':failed}


def export_file(path, online, target, progress=lambda _:None, cancel=None):
    with closing(wr.read_connection(path)) as db:
        row=store.read(db,online,workbook=True)
        from special_plans import exists as has_special
        special=row and has_special(db,'special_packages') and db.execute('SELECT 1 FROM special_packages WHERE online=?',(online,)).fetchone()
        if row and not row.get('historical'):
            head=row['payload']['head']
            from daily_order_rounds import hold
            from jst_manual_outcome import check_risk
            check_risk(db,head)
            if hold(db,row['gid']):
                raise Check('原分配已暂停，待核对新版分配')
            if allocations.allocation_round(db,head) and allocations.active(db,head)!=row['gid']:
                raise Check('库存分配已重做，请用本次分配重新制表')
    if not row or row['stage'] in store.RELEASED:
        raise Check('此任务已有下单动作，请从原任务核对')
    checkpoint(cancel)
    if special:
        from special_native import jst_file
        return jst_file(path,row,target)
    dest=Path(target)
    if not row.get('historical'):
        # Reserve the export before publication. A crash in the filesystem
        # window must not let a local release assume that no XLS escaped.
        with closing(store.connection(path)) as db,db:
            begin(db,cancel)
            current=store.read(db,online)
            if (not current or current.get('historical') or current['sequence']!=row['sequence']
                    or current['file_sha']!=row['file_sha'] or hold(db,row['gid'])):
                raise Check('原任务或分配已变化，停止导出')
            check_risk(db,head)
            allocations.event(db,head,'原生下单文件准备导出',{'gid':row['gid'],'online':online,'sha':row['file_sha']})
            db.commit()
    with dest.open('xb') as stream:
        stream.write(row['workbook'])
    return str(dest)


def _client_error(exc):
    messages={
        'ACCOUNT_UNVERIFIED':'该仓专用浏览器和聚水潭企业尚未绑定核验',
        'LOGIN_REQUIRED':'请登录该仓专用浏览器后，继续原任务',
        'ACCOUNT_CHANGED':'本仓企业、平台店铺或当前登录核验不一致，请按仓重新核验',
        'WRONG_ACCOUNT':'当前登录企业或会话未核实，请检查本仓企业及登录',
        'SHOP_AMBIGUOUS':'平台店铺未唯一匹配，请核对该仓店铺名称和原店铺',
        'SHOP_CONTROL_UNAVAILABLE':'聚水潭导入页的店铺下拉框或店铺标识暂未识别，请查看网页',
        'SHOP_NOT_FOUND':'聚水潭导入页找不到全名一致的店铺，请核对该仓映射',
        'SHOP_DUPLICATE':'聚水潭导入页存在多条同名店铺，尚未选店，请核对店铺',
        'SHOP_SELECTION_FAILED':'聚水潭网页选店未生效或回读不一致，请核对后重试',
        'ORDER_PAGE_CHANGED':'平台页面结构待核，未取得可操作的订单控件',
        'JST_PAGE_LOCATION':'原单查询页的控件未就绪，本仓原单留待继续核对',
        'JST_CONNECTION_LOST':'本仓原单查询连接已断，原单留待继续核对',
        'ORDER_EXISTS':'平台已有相同店铺和线上单号，请核对原单',
        'PREVIEW_ISSUES':'聚水潭预览有异常，请在专用浏览器核对缺货、禁用或地址等提示',
        'PREVIEW_CONTACT':'聚水潭预览的买家或收货资料与本次制表不一致',
        'PREVIEW_CHANGED':'平台预览已变化，请重新核对该仓单',
        'RESPONSE_UNKNOWN':'组件应答超时，请继续核对原任务',
        'ORDER_IMPORT_RECEIPT_UNKNOWN':'聚水潭未返回可核实的本次导入回执，请仅按原线上单号核对',
        'BUSY':'聚水潭正在同步资料或处理原任务，请待当前动作安全结束',
        'SESSION_CONFLICT':'聚水潭本仓操作权待核，请待原操作释放后继续核对',
        'CLOSING':'聚水潭组件正在退出，请在组件就绪后核对原任务',
        'NOT_READY':'聚水潭组件尚未就绪，请在连接就绪后继续核对原任务',
        'STARTUP_UNKNOWN':'聚水潭组件启动结果待核，请检查原组件进程',
        'COMPONENT_EXITED':'聚水潭组件已退出，请连接后继续核对原任务',
        'COMPONENT_MISSING':'聚水潭组件缺失，请使用包含组件的完整程序',
    }
    if exc.code in ('ORDER_PAGE_CHANGED','PREVIEW_CHANGED','PREVIEW_ISSUES') and str(exc):
        return PlatformCheck(str(exc),code=exc.code)
    code = exc.code if isinstance(exc.code,str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,48}',exc.code) else 'FAILED'
    return PlatformCheck(messages.get(code, f'聚水潭原任务结果待核（{code}），请继续核对原单'),code=code)


class Browser:
    """Only the shared component has access to the warehouse browser."""
    def __init__(self, lease):
        self.lease=lease

    def request(self, action, **values):
        try:
            if getattr(self,'scoped_daily',False):
                values['daily_order_session']=True
            if action in ('lookup','payment_detail') and values.get('daily_original'):
                return self._read_original(action,values)
            return self.lease.request('order.'+action,timeout=180,**values)
        except ComponentError as exc:
            raise _client_error(exc) from None

    def _read_original(self,action,values):
        warehouse=values['spec']['warehouse']
        progress=getattr(self,'progress',lambda _:None)
        reentered=reconnected=False
        until=time.monotonic()+35
        while True:
            try:
                return self.lease.request('order.'+action,timeout=max(1,until-time.monotonic()),**values)
            except ComponentError as exc:
                if reconnected or time.monotonic()>=until:
                    raise
                location=exc.code in ('JST_PAGE_LOCATION','CONTROL_NOT_READY')
                if location and not reentered:
                    progress(warehouse+' · 重新进入原单页面，只查原单')
                    values={**values,'reenter_page':True}
                    reentered=True
                    continue
                if not location and exc.code not in ('JST_CONNECTION_LOST','CONNECTION_NOT_ESTABLISHED'):
                    raise
                progress(warehouse+' · 仅重连本仓，沿原号继续')
                self.lease.reconnect(warehouse)
                reconnected=True

    def action(self, action, order, **extra):
        p=order['payload']
        spec={'warehouse':p['head']['warehouse'],'shop':p['shop']['name'],'online':p['online'],
               'internal':order['internal'],'phase':order['stage'],
              'binding':(order['proof'] or {}).get('binding')}
        if (action=='payment_detail' or action=='lookup' and extra.get('identity_only')) and confirmation.daily_read(order):
            extra['daily_original']=True
        elif action=='payment_detail' or action=='lookup' and extra.get('identity_only'):
            spec['contact']={'buyer':p['profile']['values']['buyer']}
        elif action in ('preview','lookup','stage_import','stage_audit'):
            spec['contact']=p['profile']['values']
            if 'order_phone' in p:
                spec['contact']={**spec['contact'],'phone':p['order_phone']}
            spec['lines']=p['lines']
            if p.get('import_format')==template.SINGLE:
                spec['import_format']=template.SINGLE
        if action=='preview':
            if order.get('allocated_coid'):
                spec['allocated_coid']=order['allocated_coid']
            if not spec['binding'] and order.get('expected_shop'):
                spec['binding']=order['expected_shop']
        if action in ('preview','stage_import'):
            spec['file']=base64.b64encode(order['workbook']).decode('ascii')
            spec['sha']=order['file_sha']
            spec['preview_names']=order['preview_names']
        return self.request(action, spec=spec, **extra)


def _issues(result):
    labels={'STOCK_SHORT':'库存不足','PRODUCT_MISSING':'商品资料缺失','PRODUCT_DISABLED':'商品禁用或停采',
            'ADDRESS_INVALID':'地址待核','PRICE_DIFF':'价格或金额待核','OTHER':'平台异常待核'}
    issues=result.get('issues')
    return '、'.join(labels.get(x,labels['OTHER']) for x in issues) if isinstance(issues,list) else labels['OTHER'] if issues else ''


def _preview_evidence(order, result, *, verify_original_buyer=True):
    p=order['payload'];binding=result.get('binding') or {}
    if result.get('exists'):
        raise Check('平台已有同店铺同线上单号，请核对原平台订单')
    if (result.get('online')!=order['online'] or binding.get('warehouse')!=p['head']['warehouse']
            or binding.get('shop')!=p['shop']['name'] or not all(binding.get(k) for k in ('company','coid','uid','shop_id'))):
        raise Check('预览中的企业、店铺或线上单号无法核对')
    issues=_issues(result)
    if issues:
        raise Check('聚水潭预览待核：'+issues)
    if verify_original_buyer and result.get('contact_ok') is not True:
        raise Check('聚水潭原单买家身份待核')
    expected={sku:Decimal(qty) for sku,qty,_ in p['lines']}
    seen=set()
    for row in result.get('lines',[]):
        if not isinstance(row,(tuple,list)) or len(row)<2:
            raise Check('平台商品明细缺少编码或数量')
        sku,qty=row[:2]
        if sku not in expected or sku in seen or number(qty,'平台数量')!=expected[sku]:
            raise Check('平台 SKU 或逐项数量与已保存生成单不一致')
        seen.add(sku)
    if seen!=expected.keys():
        raise Check('平台商品范围与已保存生成单不一致')
    try:
        amount=template.decimal_text(number(result.get('amount'),'平台金额'))
    except ValueError:
        amount=None
    return {'binding':binding,'amount':amount,'file_sha':order['file_sha']}


def _preview_for_submit(order, result):
    evidence=_preview_evidence(order,result,verify_original_buyer=False)
    # A second preview (including the separate task window) is not consent.
    if (order.get('proof') or {}).get('one_click_review'):
        evidence['one_click_review'] = order['sequence'] + 1
    if order['payload'].get('import_format')==template.SINGLE:
        if result.get('order_count')!=1 or result.get('import_format')!=template.SINGLE or evidence['amount'] is None:
            raise Check('单商品模式缺少一张整单及金额的完整平台预览，请核对原文件')
        evidence['import_format']=template.SINGLE
    return evidence


def _same_order(evidence, original):
    if evidence['binding']!=original['binding'] or evidence['file_sha']!=original['file_sha']:
        return False
    if evidence.get('import_format')==template.SINGLE:
        return original.get('import_format')==template.SINGLE and evidence['amount']==original['amount']
    return True


def _preview_names(db, order):
    payload=order['payload']
    bid=payload['generation']['bid']
    baseline=allocations.decode(db.execute('SELECT payload,digest FROM jst_baselines WHERE bid=?',(bid,)).fetchone())
    items=(baseline or {}).get('catalog',{}).get('items',{})
    names={sku:items.get(sku,{}).get('商品名称') for sku,_,_ in payload['lines']}
    if any(not name for name in names.values()):
        generation,_=allocations.read_generation(db,order['gid'])
        fallback={row['sku']:row.get('name') for row in generation['rows']}
        names={sku:name or fallback.get(sku) for sku,name in names.items()}
    return names


def allocation_company(db,generation):
    """Use only an unambiguous original warehouse receipt, never today's catalog."""
    catalog=generation.get('catalog') or {}
    wh=generation['head']['warehouse']
    sha=catalog.get('source_sha256')
    if not sha or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_sync_applies'").fetchone():
        return None
    companies=set()
    for raw, in db.execute("""SELECT payload FROM catalog_sync_applies WHERE warehouse=? AND
                            source_sha=? AND state='APPLIED' """,(wh,sha)):
        data=wr.loads(raw)
        ack=data.get('ack') or {}
        if ack.get('revision')!=catalog.get('revision'):
            continue
        account=data.get('account') or {}
        coid=account.get('expectedCoid')
        if (account.get('warehouse')!=wh or account.get('mappingVerified') is not True
                or not re.fullmatch('[1-9][0-9]*',str(coid)) or ack.get('source_sha256')!=sha
                or ack.get('warehouse')!=wh):
            raise Check('原分配仓资料的企业ID未核实，保留分配，请查原采集记录')
        companies.add(coid)
    if len(companies)>1:
        raise Check('原仓资料存在不同企业ID，请核对原采集记录')
    return next(iter(companies),None)


def stable_target(old, new):
    # Only historical receipts use this comparison. A live import permit
    # continues to pin the entire current session and the exact preview.
    return bool(old and new and all(old.get(k) and old[k]==new.get(k)
                for k in ('warehouse','coid','shop','shop_id'))
                and all(re.fullmatch('[1-9][0-9]*', str(old[k])) for k in ('coid','shop_id')))


def _event(db, order, title, detail):
    allocations.event(db,order['payload']['head'],title,
                      {'online':order['online'],'gid':order['gid'],**detail})


def _save(path, order, stage, cancel, *, check_plan=False, proof=None, reason=''):
    with closing(store.connection(path)) as db,db:
        begin(db,cancel)
        from daily_order_rounds import require_jst_dispatch, retain_jst_reply
        if not check_plan and stage!='AUDIT_UNKNOWN':
            latest=store.read(db,order['online'])
            if latest and latest.get('historical'):
                return retain_jst_reply(db,latest,proof=proof)
        if check_plan:
            _require_plan(db,order['payload'])
            if stage=='IMPORT_UNKNOWN':
                require_jst_dispatch(db,order)
                from special_native import guard_jst
                guard_jst(db,path,order)
        elif stage=='AUDIT_UNKNOWN' and order['stage']=='IMPORTED':
            require_jst_dispatch(db,order,reuse=True)
        if stage=='PREPARED' and order['stage']=='PREVIEWED' and order['proof']:
            _event(db,order,'重新预览前原凭据',dict(sequence=order['sequence'],proof=order['proof']))
        result=store.update(db,order,stage,proof=proof,reason=reason)
        if stage=='IMPORT_UNKNOWN' and confirmation.daily_read(result):
            from daily_jst_reads import begin_read,finish
            if check_plan:
                begin_read(db,result,'lookup','已登记导入意图，仅按原线上号查回')
            if proof and (proof.get('import_not_sent') or (proof.get('import_receipt') or {}).get('fail_count')):
                finish(db,result,'ENDED','原导入未成功，待核实原预览')
        if stage in store.UNRESOLVED and stage!=order['stage']:
            _event(db,result,'聚水潭自动下单执行意图',{'stage':stage})
        if proof and proof.get('import_receipt') and not (order.get('proof') or {}).get('import_receipt'):
            _event(db,result,'聚水潭原导入回执',{'stage':store.display_stage(stage,proof['import_receipt']),
                                               'receipt':proof['import_receipt'],
                                               'file_sha':result['file_sha']})
        commit(db,cancel)
    return result


def _legacy_audit_not_dispatched(order):
    # The previous adapter emitted this exact failure before selecting a row
    # or dispatching ordinary audit. Other unknown outcomes remain protected.
    return (order['stage']=='AUDIT_UNKNOWN' and order['platform_status']=='awaiting'
            and order['reason']=='原订单商品详情尚未关闭')


def _pending_exception(path, order, result, cancel):
    """Keep a native observation distinct from a verified order/payment binding."""
    from warehouse_execution import validate_visibility
    info = confirmation.observation(result)
    reason = confirmation.exception_note(order, info, '' if confirmation.daily_read(order) else confirmation.buyer_issue(result))
    proof = {**order['proof'], 'original_exception':info}
    if order.get('historical') or order['stage'] == 'CANCELLED':
        raise Check(reason)
    if order['proof'].get('original_exception') == info and order['reason'] == reason:
        return {**order, 'lookup_exception':True}
    head = order['payload']['head']
    with closing(store.connection(path)) as db, db:
        begin(db, cancel)
        validate_visibility(db, head)
        if allocations.active(db, head) != order['gid']:
            raise wr.Conflict(GENERATION_CHANGED)
        # An unverified number must never enter the internal field, a live
        # mapping, a successor or the payment queue.
        stage = 'REVIEW' if order['internal'] else 'IMPORT_UNKNOWN'
        saved = store.update(db, order, stage, proof=proof, status='exception', reason=reason)
        from daily_jst_reads import finish
        finish(db,saved,'REVIEW',reason)
        if order['internal']:
            from jst_fulfillment_store import current as candidate, observe
            confirmation.record(db, saved, info['status'])
            prior = candidate(db, order['online'])
            if prior:
                observe(db, order['online'], 'PAYMENT_SOURCE_PENDING', reason, prior.get('digest'))
        _event(db, saved, '聚水潭原单异常待核', {'observed':info, 'bound':bool(order['internal'])})
        commit(db, cancel)
    return {**saved, 'lookup_exception':True}


def _record_found(path, order, result, cancel, *, identity_only=False, manual_proof=None):
    from jst_cancellation import CANCELLED, PAYMENT_REVIEW, record as record_cancellation
    not_dispatched=_legacy_audit_not_dispatched(order)
    if result.get('found') is not True:
        if (order.get('proof') or {}).get('original_exception'):
            return {**order,'lookup_missing':True,
                    'reason':'本次未查到原号，保留上次异常记录，请核对合并或拆分去向。'}
        if not_dispatched:
            return {**order,'reason':'尚未查到唯一原单，请继续核对'}
        if order['stage'] in ('IMPORT_UNKNOWN','IMPORT_FAILED'):
            return {**order,'lookup_missing':True,'reason':'本次查询尚未查到唯一原单'}
        saved = _save(path,order,order['stage'],cancel,reason='按原线上单号尚未查到唯一订单，保留原状态，请继续核对')
        return {**saved,'lookup_missing':True}
    proof=manual_proof if manual_proof is not None else order['proof']
    daily = identity_only and manual_proof is None and confirmation.daily_read(order)
    if daily and not confirmation.same_original(order,result):
        raise Check('原线上单号、仓或店铺标识不符，或查到多张候选，请核对原单')
    if not daily and (result.get('binding')!=proof['binding'] or result.get('online')!=order['online']):
        raise Check('回查的企业、店铺或线上单号与原任务不同')
    if not identity_only:
        _preview_evidence(order, {**result,'exists':False,'issues':[]})
    internal=result.get('internal')
    if not isinstance(internal,str) or not re.fullmatch(r'[1-9][0-9]{0,39}',internal) or order['internal'] not in (None,internal):
        raise Check('原线上单号尚未对应唯一的聚水潭内部订单号')
    observed = proof.get('original_exception')
    if observed and observed.get('internal') != internal:
        raise Check('本次内部单号与原异常记录不同，请沿原线上单号核对合并或拆分去向，不自动换号')
    reported_state=result.get('status')
    native_status=result.get('native_status')
    if identity_only and not daily and native_status not in confirmation.PAYMENT_STATES | confirmation.REVERSED:
        raise Check('已查到原单，平台状态仍待核')
    if native_status in confirmation.EXCEPTION_STATES:
        if manual_proof is not None:
            raise Check(confirmation.exception_note(order, confirmation.observation(result)))
        return _pending_exception(path, order, result, cancel)
    if observed:
        if daily and native_status in confirmation.PAYMENT_STATES:
            pass  # Same original identity, and the split/merge condition has cleared.
        elif native_status in confirmation.PAYMENT_STATES and identity_only and manual_proof is None:
            details = result.get('payment_receipt') or result
            if details.get('native_status') != native_status:
                raise Check('原异常单状态发生变化，请继续核对原单')
            order_payment.verify_details({**order, 'internal':internal}, details, cancel)
            if not proof.get('manual_binding') and not confirmation.buyer_issue(details):
                order_payment.verify_import_items(order, details, cancel)
        elif native_status != CANCELLED and manual_proof is None:
            raise Check('原单异常尚未核清，请按原线上单号继续核对，不重复导入')
        proof = {k:v for k,v in proof.items() if k != 'original_exception'}
    identity_basis = 'warehouse_shop_exact_online_unique' if daily else None
    if identity_only and not daily:
        buyer_problem = confirmation.buyer_issue(result)
        if buyer_problem:
            if result.get('buyer_check') != 'unavailable':
                raise Check(buyer_problem)
            if manual_proof is not None:
                identity_basis = 'manual_exact_online_and_confirmed_items'
            elif confirmation.bound_cancelled_order(order, result):
                identity_basis = 'bound_internal_and_native_status'
            elif proof.get('manual_binding') and native_status in confirmation.PAYMENT_STATES:
                order_payment.verify_details(order,result,cancel)
                identity_basis = 'manual_binding_and_native_items'
            elif native_status in confirmation.PAYMENT_STATES or native_status == CANCELLED:
                if not observed or native_status == CANCELLED:
                    order_payment.verify_import_items(order, result, cancel)
                identity_basis = 'original_preview_and_item_details'
            else:
                hint = f'聚水潭原单当前为“{native_status}” · {buyer_problem}'
                raise Check(hint+(f" · {result['detail_error']}" if result.get('detail_error') else ''))
    state='review' if native_status == CANCELLED else reported_state
    confirmed=identity_only and native_status in confirmation.PAYMENT_STATES
    if confirmed:
        state='audited' if native_status==confirmation.AUDITED else 'awaiting' if native_status==confirmation.AWAITING else 'ordered'
    elif daily or native_status in SHIPPING_PLATFORM_STATES:
        state='review'
    elif reported_state in ('audited','review'):
        state='audited' if native_status==ORDINARY_AUDIT_DONE else 'review'
    stage={'awaiting':'IMPORTED','ordered':'IMPORTED','audited':'AUDITED','exception':'REVIEW','review':'REVIEW'}.get(state)
    if stage is None:
        raise Check('已查到原单，平台状态仍待核')
    if (stage=='IMPORTED' and order['stage']=='AUDIT_UNKNOWN' and state=='awaiting'
            and not (not_dispatched or result.get('audit_rejected'))):
        stage='AUDIT_UNKNOWN'
    if order['stage']=='AUDITED' and stage=='IMPORTED' and not confirmed:
        stage='REVIEW'
    issues='' if daily else _issues(result)
    if issues:
        stage='REVIEW'
    reason={'IMPORTED':'已按线上单号核对原单，导入完成','AUDITED':'普通审核已完成，聚水潭状态为'+ORDINARY_AUDIT_DONE,
            'AUDIT_UNKNOWN':'普通审核结果待核，请继续核对原单',
            'REVIEW':issues or '聚水潭显示缺货、异常或待人工审核，请查看原订单'}[stage]
    if stage=='IMPORTED' and result.get('audit_rejected'):
        reason='上次普通审核未通过，请查看平台原单提示后继续处理'
    elif stage=='IMPORTED' and not_dispatched:
        reason='上次审核在发送前中止，已核对原单仍待审核'
    elif stage=='AUDIT_UNKNOWN' and native_status==confirmation.AWAITING:
        reason=f'原单仍显示“{native_status}”，普通审核结果有待确认'
    if stage=='REVIEW':
        if native_status in SHIPPING_PLATFORM_STATES:
            reason=f'聚水潭已进入后续发货环节（{native_status}），请核对原单'
        elif native_status in REVIEW_PLATFORM_STATES:
            reason='聚水潭状态为'+native_status
        elif reported_state=='audited' and not issues:
            reason='未核实聚水潭普通审核的完成状态，请核对原单'
        if issues and reason!=issues:
            reason+=' · '+issues
    if confirmed and stage in ('IMPORTED','AUDITED'):
        reason=f'已核对原单，聚水潭当前为“{native_status}”'
    if identity_basis == 'original_preview_and_item_details':
        reason=f'已按原导入凭据和逐项商品数量核对原单，聚水潭当前为“{native_status}”'
    if native_status == CANCELLED:
        stage, state = 'CANCELLED', 'cancelled'
        reason = PAYMENT_REVIEW+'；可沿原仓单重做'
    elif order['stage'] == 'CANCELLED':
        raise Check('本次未读到原单已取消的确切状态，请继续核对原单')
    h=order['payload']['head']
    with closing(store.connection(path)) as db,db:
        begin(db,cancel)
        latest = store.read(db, order['online'])
        if latest and latest.get('historical'):
            # The reply belongs to the earlier online number. It cannot change
            # the successor's state, reference, payment or inventory.
            from daily_order_rounds import retain_jst_reply
            return retain_jst_reply(db,latest,proof=proof,internal=internal,status=state,stage=stage)
        active_gid = allocations.active(db,h)
        detached = active_gid != order['gid']
        allocation_round = None
        if detached:
            if latest and latest.get('stage')=='CANCELLED' and native_status==CANCELLED and latest.get('internal')==internal:
                from special_plans import exists as has_special,latest as last_special
                if has_special(db,'special_packages'):
                    original=last_special(db,h['oid'],'原单')
                    if original and original['body']['status']=='已取消' and original['body']['gid']==order['gid']:
                        return latest
            allocation_round = allocations.allocation_round(db,h)
            if not (identity_only and stage == 'CANCELLED' and order['internal'] == internal
                    and active_gid and allocation_round and allocation_round[0] == active_gid):
                raise wr.Conflict(GENERATION_CHANGED)
        if detached or identity_basis or manual_proof is not None:
            from warehouse_execution import validate_visibility
            validate_visibility(db, h)
            generation, digest = allocations.read_generation(db, order['gid'])
            if digest != order['payload']['generation']['digest'] or any(generation['head'].get(k) != h[k] for k in HEAD_KEYS):
                raise wr.Conflict('原仓单签发修订或生成单摘要已变化，请核对原关联')
        current=store.update(db,order,stage,proof=proof,internal=internal,status=state,reason=reason)
        # A cancellation from an earlier allocation must never restore its live links.
        if not detached:
            _bind_current_order(db, current, result, stage, native_status)
        if daily:
            from daily_jst_reads import begin_read,finish
            if not detached and stage in ('IMPORTED','AUDITED','AUDIT_UNKNOWN'):
                begin_read(db,current,'detail','已回绑，正在读取平台明细')
            else:
                finish(db,current,'ENDED',reason)
        detail={'internal':internal,'stage':stage}
        if detached:
            detail['retained_allocation']=active_gid
        if identity_basis:
            detail['identity_basis']=identity_basis
        if native_status in (ORDINARY_AUDIT_DONE,'已付款待审核',*SHIPPING_PLATFORM_STATES,*REVIEW_PLATFORM_STATES):
            detail['native_status']=native_status
        if manual_proof is not None:
            detail['manual_binding']=manual_proof['manual_binding']['digest']
            confirmation.record(db,current,native_status,rows=manual_proof['manual_binding']['rows'])
        elif (stage=='AUDITED' and not identity_only) or native_status in confirmation.REVERSED:
            confirmation.record(db,current,native_status)
        if stage == 'CANCELLED':
            from jst_fulfillment_store import current as payment_candidate, observe
            record_cancellation(db,current,payment_through=allocation_round[1] if detached else None)
            candidate = payment_candidate(db,current['online']) or {}
            observe(db,current['online'],'PAYMENT_SOURCE_PENDING',reason,candidate.get('digest'))
        _event(db,current,'聚水潭原单核对',detail)
        commit(db,cancel)
    return current


def _bind_current_order(db, order, result, stage, native_status):
    from daily_order_rounds import bind_jst
    from special_native import remember_jst

    h=order['payload']['head']
    gid, internal = order['gid'], order['internal']
    bind_jst(db,order,{'internal':internal,'status':native_status,'stage':stage})
    remember_jst(db,order,result)
    lock=allocations.locked(db,h)
    if lock and lock!=gid:
        raise wr.Conflict('已存在其他生成版本的下单标记，请核对')
    if not lock:
        db.execute('INSERT INTO jst_locks VALUES(?,?,?,?,?,?) ON CONFLICT(oid,warehouse) DO UPDATE SET gid=excluded.gid,locked=1,at=excluded.at,reason=excluded.reason',
                   (h['oid'],h['warehouse'],gid,1,wr.now(),'聚水潭自动下单已按原单回查'))
    lifecycle_store.schema(db)
    ref=reference_key(h)
    registered=db.execute("SELECT payload FROM lifecycle_mappings WHERE stage='payment' AND name=?",(ref,)).fetchone()
    if registered and wr.loads(registered[0]).get('number')!=internal:
        raise wr.Conflict('本机登记的聚水潭内部订单号不同，请核对原关联')
    if not registered:
        lifecycle_store.save_mapping(db,'payment',ref,{'head':{k:h[k] for k in HEAD_KEYS},'number':internal,
                                                       'saved':wr.now(),'source':'聚水潭自动下单'})


def lookup_scoped(browser, order, *, allow_unbound=True):
    """Resolve the saved warehouse and shop, then look up only the original order."""
    proof = dict(order['proof'] or {})
    binding = proof.get('binding')
    if not binding and allow_unbound:
        binding = browser.action('probe', order).get('binding')
    daily=confirmation.daily_read(order)
    if (not binding or binding.get('warehouse') != order['payload']['head']['warehouse']
            or binding.get('shop') != order['payload']['shop']['name']
            or not binding.get('shop_id')
            or not daily and (not all(binding.get(k) for k in ('company', 'coid', 'uid'))
                              or binding.get('version') is None)):
        raise Check('缺少原仓企业和店铺绑定凭据')
    row = {**order, 'proof': {**proof, 'binding': binding, 'file_sha': order['file_sha']}}
    result = browser.action('lookup', row, identity_only=True)
    if not confirmation.same_original(row,result):
        raise Check('回查的企业、店铺或线上单号与原任务不同')
    return row, result


def _review(path, browser, order, cancel, *, identity_only=False, include_payment=False):
    options={'identity_only':True} if identity_only else {}
    daily = identity_only and confirmation.daily_read(order)
    if identity_only and not daily and (include_payment or (order.get('proof') or {}).get('original_exception')):
        options['include_payment']=True
    result=browser.action('lookup',order,**options)
    from work_progress import report
    report('query')
    saved=_record_found(path,order,result,cancel,identity_only=identity_only)
    receipt=result.get('payment_receipt')
    if include_payment and not daily and isinstance(receipt,dict):
        return {**saved,'payment_receipt':receipt}
    return saved


def _send_intent(path,browser,intent,action,permit,**extra):
    try:
        return browser.request(action,permit=permit,online=intent['online'],
                               warehouse=intent['payload']['head']['warehouse'],**extra)
    except ValueError as exc:
        try:
            _save(path,intent,intent['stage'],None,reason=str(exc))
        except wr.Conflict:
            pass  # A newer observation already superseded this intent.
        raise


def _audit(path, browser, order, cancel):
    # Verify current platform facts again, and use this exact pending order only.
    order=_review(path,browser,order,cancel)
    if order['stage']!='IMPORTED':
        return order
    result=browser.action('stage_audit',order)
    if result.get('internal')!=order['internal'] or not result.get('permit'):
        raise Check('未取得原订单的普通审核入口')
    if not _same_order(_preview_evidence(order,result),order['proof']):
        raise Check('普通审核前原订单内容已变化，请继续核对')
    intent=_save(path,order,'AUDIT_UNKNOWN',cancel,reason='已记下原单，正在核对普通审核结果')
    _send_intent(path,browser,intent,'audit',result['permit'],internal=order['internal'])
    return _review(path,browser,intent,cancel)


def _receipt_counts(receipt):
    if not isinstance(receipt,dict):
        return None
    success,failed=(receipt.get(k) for k in ('success_count','fail_count'))
    text=receipt.get('text')
    match=re.fullmatch(r'成功条数\s*[：:]\s*(\d+)\s*[，,]\s*失败条数\s*[：:]\s*(\d+)',
                       text if isinstance(text,str) and len(text)<=80 else '')
    if (type(success) is int and type(failed) is int and (success,failed) in ((1,0),(0,1))
            and match and (int(match[1]),int(match[2]))==(success,failed)
            and isinstance(receipt.get('observed_at'),str)
            and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z',receipt['observed_at'])):
        return success,failed
    return None


def _save_import_receipt(path, order, dispatched, permit):
    if dispatched is not None and not isinstance(dispatched,dict):
        raise Check('聚水潭回执格式无法核实，请继续核对原线上单号')
    if (dispatched or {}).get('dispatched') is False:
        fact=dispatched.get('not_sent')
        if (not isinstance(fact,dict) or dispatched.get('receipt') is not None or fact.get('permit')!=permit
                or fact.get('online')!=order['online'] or fact.get('file_sha')!=order['file_sha']
                or fact.get('binding')!=order['proof']['binding'] or not isinstance(fact.get('reason'),str)
                or not isinstance(fact.get('observed_at'),str)):
            raise Check('未能核实最终导入是否发送，请核对原线上单号')
        saved={k:fact[k] for k in ('online','file_sha','binding','observed_at','reason')}
        return _save(path,order,'IMPORT_UNKNOWN',None,proof={**order['proof'],'import_not_sent':saved})
    receipt=(dispatched or {}).get('receipt')
    if receipt is None:
        return order
    if not isinstance(receipt,dict) or dispatched.get('dispatched') is not True:
        raise Check('聚水潭回执格式无法核实，请继续核对原线上单号')
    counts=_receipt_counts(receipt)
    if (receipt.get('online')!=order['online'] or receipt.get('binding')!=order['proof']['binding']
            or counts is None):
        raise Check('聚水潭回执的仓账号、店铺、线上单号或张数与原任务不符，请继续核对原单')
    saved={k:receipt[k] for k in ('online','success_count','fail_count','text','observed_at')}
    # The platform already answered. Commit this receipt even if the user
    # stopped the work while the response was arriving.
    return _save(path,order,'IMPORT_UNKNOWN',None,proof={**order['proof'],'import_receipt':saved},
                 reason='' if counts==(0,1) else '已取得导入回执，等待核对原线上单号')


def _preview_pending(path,browser,order,cancel):
    proof=order['proof'] or {}
    binding=proof.get('binding')
    if order['internal'] or not binding or proof.get('file_sha')!=order['file_sha']:
        raise Check('原文件或店铺绑定无法核实，请核对原单')
    if proof.get('original_exception'):
        raise Check('已查到平台原单，请点「核对原单」继续，不能再次预览导入')
    lookup=browser.action('lookup',order,identity_only=True)
    if not confirmation.same_original(order,lookup):
        raise Check('本次查询的仓账号、店铺或线上单号与原任务不同')
    if lookup.get('found') is True:
        return _record_found(path,order,lookup,cancel,identity_only=True)
    receipt=proof.get('import_receipt') or {}
    if (_receipt_counts(receipt)==(1,0) or lookup.get('found') is not False
            or lookup.get('exact_absence') is not True):
        raise Check('请继续核对原单及原导入回执')
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        _require_inputs(db,order['payload'])
        order['preview_names']=_preview_names(db,order)
    evidence=_preview_for_submit(order,browser.action('preview',order))
    if evidence['binding']!=binding:
        raise Check('本次预览的仓账号或店铺与原任务不同')
    not_sent=proof.get('import_not_sent') or {}
    rejected=_receipt_counts(receipt)==(0,1) and receipt.get('online')==order['online']
    unsent=(not receipt and not_sent.get('online')==order['online']
            and not_sent.get('file_sha')==order['file_sha'] and not_sent.get('binding')==binding)
    if not (rejected or unsent):
        amount=evidence['amount']
        note='原文件预览通过'+(f'，本次平台预览金额 {amount} 元' if amount is not None else '')
        return {**order,'previewed':True,'reason':note+'。原单精确查询为 0 张，上次发送结果仍待核实'}
    with closing(store.connection(path)) as db,db:
        begin(db,cancel)
        fresh=store.update(db,order,'PREVIEWED',proof=evidence,reason='原单已重新预览，等待确认导入')
        # Perform the ordinary execution checks in the same transaction after
        # clearing this one guarded intent. Every other execution fact still blocks.
        _require_plan(db,order['payload'])
        _event(db,fresh,'聚水潭原单重新预览',{'file_sha':order['file_sha'],'binding':binding,
              'previous_sequence':order['sequence'],'import_receipt':receipt or None,
              'import_not_sent':not_sent or None,'exact_absence':True})
        commit(db,cancel)
    return fresh


def _preview_current(path, browser, order, cancel, progress):
    """Only retry the non-submitting preview of this unchanged local file."""
    warehouse = order['payload']['head']['warehouse']
    reentered = reconnected = False
    while True:
        checkpoint(cancel)
        try:
            return browser.action('preview',order)
        except PlatformCheck as exc:
            location = (exc.code in ('CONTROL_NOT_READY','JST_PAGE_LOCATION') or
                        (exc.code=='ORDER_PAGE_CHANGED' and str(exc)=='聚水潭页或连接响应待核'))
            disconnected = exc.code in ('JST_CONNECTION_LOST','CONNECTION_NOT_ESTABLISHED')
            # A stock, quantity, identity or document error must be handled
            # by the operator. This function never receives a submit permit.
            if (not (location or disconnected) or reconnected or order['stage']!='PREPARED'
                    or order.get('internal') or order.get('historical')):
                raise
            reset = disconnected or reentered
            if reset and not callable(getattr(getattr(browser,'lease',None),'reconnect',None)):
                raise
        checkpoint(cancel)
        if reset:
            progress(warehouse+'预览连接待恢复，仅重新连接本仓并核对原文件')
            try:
                browser.lease.reconnect(warehouse)
            except ComponentError as exc:
                raise _client_error(exc) from None
            reconnected = True
        else:
            progress(warehouse+'预览页面未就绪，重新进入本仓页面核对原文件')
            reentered = True
        checkpoint(cancel)
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            current = store.read(db,order['online'])
            if (not current or current.get('historical') or current.get('internal')
                    or store.manual_pending(current) or current['stage']!='PREPARED'
                    or any(current[k]!=order[k] for k in ('sequence','file_sha','digest','gid'))):
                raise Check('预览任务或原文件已更新，请刷新原任务。')
            _require_plan(db,order['payload'])


def _process(path, browser, order, action, cancel, *, expected_binding=None, include_payment=False,
             progress=lambda _:None, review_account=None):
    if order.get('historical'):
        if action=='recover' and (order.get('proof') or {}).get('binding') and order['stage'] in store.UNRESOLVED:
            from daily_order_rounds import managed
            with closing(wr.read_connection(path)) as db:
                check=managed(db,order['payload']['head'])
            if check:
                return _review(path,browser,order,cancel,identity_only=True)
        if action in ('recover','recover_delete'):
            return order
        raise Check('这是已经结束的历史下单任务，请打开当前任务')
    if store.manual_pending(order):
        raise Check('本次已转人工处理，请按原线上单号核对已有订单')
    if action=='probe':
        observed=browser.action('probe',order)
        binding=(order['proof'] or {}).get('binding')
        if binding and observed.get('binding')!=binding and not (
                confirmation.daily_read(order) and stable_target(binding,observed.get('binding'))):
            raise Check('本次核验的账号或店铺与原任务不同')
        if order['stage']!='PREPARED':
            return {**order,'reason':'已核对本仓企业、店铺和导入入口'}
        return _save(path,order,order['stage'],cancel,reason='已核对本仓企业、店铺和导入入口')
    if action == 'recover_cancelled':
        scoped, result = lookup_scoped(browser, order, allow_unbound=order['stage'] in ('PREPARED', 'PREVIEWED'))
        if result.get('found') is not True or result.get('native_status') != '已取消':
            raise Check('尚未核实聚水潭原单已取消，请先核对平台原单状态')
        return _record_found(path, scoped, result, cancel, identity_only=True)
    if action in ('recover','recover_delete'):
        if order['stage'] not in store.RELEASED:
            raise Check('此任务尚未导入，请先完成预览')
        return _review(path,browser,order,cancel,identity_only=action=='recover',
                       include_payment=include_payment and action=='recover')
    if action=='audit':
        if order['stage']!='IMPORTED':
            raise Check('请先核对原单，确认已导入且待普通审核')
        return _audit(path,browser,order,cancel)
    if action=='preview' and order['stage'] in ('IMPORT_UNKNOWN','IMPORT_FAILED'):
        return _preview_pending(path,browser,order,cancel)
    if store.display_stage(order['stage'],(order['proof'] or {}).get('import_receipt'))=='IMPORT_FAILED':
        return order
    if order['stage'] in store.RELEASED:
        raise Check('此任务已有导入动作，请继续核对原单')
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        _require_plan(db,order['payload'])
        order['preview_names']=_preview_names(db,order)
        company=None
        if confirmation.daily_read(order):
            company=allocation_company(db,allocations.read_generation(db,order['gid'])[0])
    if action=='preview':
        if company:
            if (expected_binding and company!=expected_binding.get('coid')
                    or review_account and company!=review_account.get('coid')):
                raise Check('企业ID与原分配不一致，未发起预览')
            order['allocated_coid']=company
        if expected_binding:
            order['expected_shop']=expected_binding
        evidence=_preview_for_submit(order,_preview_current(path,browser,order,cancel,progress))
        if company and company!=evidence['binding'].get('coid'):
            raise Check('预览企业ID与原分配仓资料不同，未提交')
        prior=(order['proof'] or {}).get('binding')
        if prior and evidence['binding']!=prior and not (
                confirmation.daily_read(order) and stable_target(prior,evidence['binding'])):
            raise Check('本次预览的企业、仓账号或店铺与原任务不同')
        if expected_binding is not None and evidence['binding']!=expected_binding:
            raise Check('本次核验的企业、仓账号或店铺标识与已通过的配置不同，请人工核对')
        if review_account is not None:
            # New shop ID must come from the native preview, under the exact
            # current warehouse session, independent of the stock operator.
            if not review_account or any(evidence['binding'].get(k)!=v for k,v in review_account.items()):
                raise Check('平台预览与本次核验的仓账号不符，请核对本仓连接')
            evidence['one_click_review'] = order['sequence'] + 1
        return _save(path,order,'PREVIEWED',cancel,check_plan=True,proof=evidence,reason='平台预览通过，等待确认导入')
    if company and company!=((order['proof'] or {}).get('binding') or {}).get('coid'):
        raise Check('原预览企业ID与原分配仓资料不同，未提交')
    if action!='submit' or order['stage']!='PREVIEWED':
        raise Check('请先预览并确认本次原文件')
    from daily_order_rounds import require_jst_dispatch
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        require_jst_dispatch(db,order)
        _require_plan(db,order['payload'])
    fresh=browser.action('stage_import',order)
    checked = _preview_for_submit(order,fresh)
    if not _same_order(checked,order['proof']) or not fresh.get('permit'):
        raise Check('平台预览或目标店铺已变化，请重新预览')
    if order['proof'].get('one_click_review') and checked['amount']!=order['proof'].get('amount'):
        raise Check('核对后平台预览金额已变化，未提交。请重新预览并核对')
    intent=_save(path,order,'IMPORT_UNKNOWN',cancel,check_plan=True,reason='已保存导入意图，等待原单回查')
    progress('正在办理聚水潭导入，已保存原编号，尚未核实平台结果')
    dispatched=_send_intent(path,browser,intent,'import',fresh['permit'])
    intent=_save_import_receipt(path,intent,dispatched,fresh['permit'])
    if intent['proof'].get('import_not_sent') or store.display_stage(intent['stage'],intent['proof'].get('import_receipt'))=='IMPORT_FAILED':
        return intent
    progress('正在按原线上单号核对平台回执，请勿重复导入')
    return _review(path,browser,intent,cancel,identity_only=True,include_payment=include_payment)


def process(path, keys, browser, action, progress=lambda _:None, cancel=None, *, approved=None, prepare_payment=None,
            expected_binding=None, review_account=None):
    """Process at most the explicitly confirmed selection, in displayed order."""
    if action=='submit' and len(keys)>1:
        from platform_order_scope import require_single
        with closing(wr.read_connection(path)) as db:
            heads = [order['payload']['head'] for key in keys if (order := store.read(db,key))]
        require_single(path,heads)
    responses=[]
    from work_progress import report
    progress_label='预览就绪' if action=='preview' else '已核回原单' if action in ('submit','recover') else '已检查'
    def seen(key,ok):
        report('order-result',key=key,ok=bool(ok),label=progress_label,total=len(keys),
               only_preview=action=='preview')
    for i,online in enumerate(dict.fromkeys(keys),1):
        checkpoint(cancel)
        with closing(wr.read_connection(path)) as db:
            order=store.read(db,online,workbook=action in ('preview','submit'))
        if not order:
            if len(keys)==1:
                raise Check('原下单任务已找不到，请刷新')
            responses.append(dict(online=online,stage='REVIEW',ok=False,reason='原下单任务已找不到，请刷新'))
            seen(online,False)
            continue
        # A general "submit selected" or an older window holding only a sequence
        # cannot authorize a first/changed one-click delivery preview.
        marked = (order['proof'] or {}).get('one_click_review')
        if action=='submit' and marked:
            expected = (order['sequence'],order['file_sha'])
            if marked!=order['sequence'] or (approved or {}).get(online)!=expected:
                responses.append(dict(online=online,stage=order['stage'],ok=False,
                                      reason='请重新核对本张仓单的店铺、配送资料和平台预览，未重复提交'))
                seen(online,False)
                continue
        elif approved is not None and order['sequence']!=approved.get(online):
            responses.append({'online':online,'stage':order['stage'],'ok':False,
                              'reason':'确认范围内的任务已更新，请刷新后重新核对'})
            seen(online,False)
            continue
        progress(RowProgress(show_name(order['payload']['head']),i-1,len(keys)))
        ok=True
        error_code=None
        try:
            if action=='preview' and order['stage']=='PREVIEWED' and not order.get('historical') and not store.manual_pending(order):
                original_file=order['workbook']
                scope={'binding':(order['proof'] or {}).get('binding'),'file_sha':order['file_sha']}
                if (order['proof'] or {}).get('one_click_review'):
                    scope['one_click_review'] = order['proof']['one_click_review']
                order=_save(path,order,'PREPARED',cancel,proof=scope,reason='重新预览通过后可确认导入')
                order['workbook']=original_file
            result=_process(path,browser,order,action,cancel,expected_binding=expected_binding,review_account=review_account,
                            include_payment=bool(prepare_payment),progress=progress)
            if result.get('lookup_exception'):
                ok=False
        except Cancelled:
            raise
        except ValueError as exc:
            ok=False
            error_code=getattr(exc,'code',None)
            with closing(wr.read_connection(path)) as db:
                current=store.read(db,online)
            read_only=action in ('probe','recover_cancelled') or order['stage'] in ('IMPORT_UNKNOWN','IMPORT_FAILED')
            if (current and current['sequence']==order['sequence'] and not read_only and not current.get('historical')
                    and not store.manual_pending(current) and not _legacy_audit_not_dispatched(current)
                    and (current['stage']!='CANCELLED' or action in ('recover','recover_delete'))):
                try:
                    current=_save(path,current,current['stage'],cancel if action in ('recover','recover_delete') else None,reason=str(exc))
                except wr.Conflict:
                    with closing(wr.read_connection(path)) as db:
                        current=store.read(db,online)
            result={**(current or order),'reason':str(exc)}
        proof=result.get('proof') or {}
        receipt=proof.get('import_receipt')
        stage=result['stage'] if proof.get('original_exception') else store.display_stage(result['stage'],receipt)
        if ok and (action=='probe' or action=='preview' and stage=='IMPORT_UNKNOWN'):
            reason=result['reason']
        else:
            reason=store.display_reason(stage,result['reason'],receipt,proof.get('import_not_sent'),
                                        proof.get('original_exception'))
        response={'online':online,'stage':stage,'reason':reason,
                  'ok':ok and not result.get('lookup_missing') and stage!='IMPORT_FAILED'
                       and not (action=='submit' and proof.get('import_not_sent')),
                  'sequence':result['sequence'],'internal':result.get('internal')}
        if confirmation.daily_read(result) and result.get('internal') and not proof.get('original_exception'):
            response['original_bound'] = result['stage'] in ('IMPORTED','AUDITED')
        if proof.get('original_exception'):
            response['original_exception'] = proof['original_exception']
        if action=='recover_delete':
            response.update(check_reason=result['reason'],check_code=error_code or
                            ('ORIGINAL_NOT_FOUND' if result.get('lookup_missing') else None))
        if action=='preview':
            response['previewed']=ok and (stage=='PREVIEWED' or bool(result.get('previewed')))
        if (action in ('submit','recover') and confirmation.daily_read(result)
                and not result.get('internal') and result['stage']=='IMPORT_UNKNOWN'
                and not result.get('historical') and not proof.get('original_exception')):
            from daily_jst_reads import later,finish,description
            from workbench_writer import transaction
            with transaction(path,cancel,operation='jst.result.wait') as db:
                if result.get('lookup_missing') or error_code in ('JST_PAGE_LOCATION','CONTROL_NOT_READY',
                        'JST_CONNECTION_LOST','ORDER_IMPORT_RECEIPT_UNKNOWN','RESPONSE_UNKNOWN','BUSY',
                        'COMPONENT_EXITED','CONNECTION_NOT_ESTABLISHED','COMPONENT_DISCONNECTED') or action=='submit' and not error_code:
                    later(db,result,'lookup',reason)
                elif not ok:
                    finish(db,result,'REVIEW',reason,phase='lookup')
                response['reason']=description(db,online) or reason
        if (prepare_payment and ok and not result.get('historical') and not result.get('lookup_missing') and action in ('submit','recover','preview') and result.get('internal')
                and result['stage'] in ('IMPORTED','AUDITED','AUDIT_UNKNOWN','REVIEW')):
            receipt=result.get('payment_receipt')
            options={'observation':(result['sequence'],receipt)} if receipt is not None else {}
            payment=prepare_payment(path,[online],browser,progress,cancel,**options)[0]
            response['payment']=payment
            response['stage']=payment.get('order_stage',response['stage'])
        responses.append(response)
        if action=='preview':
            seen(online,response.get('previewed'))
        elif action in ('submit','recover'):
            seen(online,response.get('original_bound') or
                 (response['ok'] and response.get('internal') and response.get('stage') in ('IMPORTED','AUDITED')))
        else:
            seen(online,response['ok'])
    return responses


@contextmanager
def browser_session(owner, progress, cancel, *, queued=False,warehouse=None):
    checkpoint(cancel)
    try:
        lease = (owner.acquire_wait((warehouse,) if warehouse else (), cancel, progress)
                 if queued and hasattr(owner, 'acquire_wait') else owner.acquire())
    except ComponentError as exc:
        raise _client_error(exc) from None
    try:
        try:
            lease.start()
        except ComponentError as exc:
            raise _client_error(exc) from None
        browser=Browser(lease)
        browser.scoped_daily=bool(warehouse and getattr(lease,'scope',None))
        yield browser
    finally:
        while not lease.close(timeout=.5):
            progress('等待聚水潭当前动作安全结束，保留原任务')
            time.sleep(.2)


def run_browser(path, keys, owner, action, approved=None, progress=lambda _:None, cancel=None, *,
                prepare_payment=None, queued=False):
    if action in ('preview','probe','submit','recover'):
        from jst_order_session import grouped
        if action=='submit' and len(keys)>1:
            from platform_order_scope import require_single
            with closing(wr.read_connection(path)) as db:
                require_single(path,[o['payload']['head'] for k in keys if (o:=store.read(db,k))])
        def run(browser,batch):
            return process(path,batch,browser,action,progress,cancel,approved=approved,prepare_payment=prepare_payment)
        return grouped(path,keys,owner,run,progress,cancel,queued=queued)
    with browser_session(owner, progress, cancel, queued=queued) as browser:
        return process(path, keys, browser, action, progress, cancel, approved=approved, prepare_payment=prepare_payment)


def recover_for_deletion(path, pending, owner, progress=lambda _:None, cancel=None):
    """Reconcile the captured tasks using the ordinary read-only platform lookup."""
    progress('查询所选仓单的原单和普通审核状态…')
    results=run_browser(path,list(pending),owner,'recover_delete',pending,progress,cancel)
    checkpoint(cancel)
    return results
