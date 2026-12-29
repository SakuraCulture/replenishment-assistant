"""Independent and shared-SKU frozen synthetic samples in the real workbench."""
from collections import Counter
from contextlib import closing
from decimal import Decimal
from unittest.mock import patch
import copy
import json
import sqlite3

from PySide6.QtWidgets import QTableView,QAbstractButton

from allocation_recovery_smoke import connection,snapshot,vector
from allocation_refresh_smoke import menu_action,quiet
from daily_safety_smoke import counts
from daily_continuity_smoke import visible,require,stamp


def check_dialog(w,dialog):
    name=dialog.windowTitle()
    table=dialog.findChild(QTableView)
    m=table.model()
    rows=[[m.index(i,j).data() for j in range(m.columnCount())] for i in range(m.rowCount())]
    w.result.setdefault('dialogs',{})[name]=rows
    w.shot(dialog,name)
    if name=='确认一键分配下单':
        w.mark('逐仓单授权范围明确，操作前没有本轮提交',len(rows)==w.n and
               sum('分配并导入' in r[-1] for r in rows)==w.n-int(w.scenario=='alloc-except')
               and all('本批已刷新库存' in r[-1] or '资料待核' in r[-1] for r in rows)
               and not counts(w).get('order.import'),
               count=len(rows),first=rows[:2],calls=counts(w))
        return w.press(visible(dialog,'确认本次作业'),decision=True)
    w.press(next(btn for btn in dialog.findChildren(QAbstractButton) if btn.isVisible() and
                 '关闭' in (btn.text()+btn.toolTip()+btn.accessibleName())))


def results(w):
    with closing(connection(w)) as db:
        db.execute('BEGIN')
        current=" WHERE oid NOT LIKE 'qa-profile-%'"
        rows=[vector(json.loads(p)) for p, in db.execute('SELECT payload FROM jst_generations'+current+' ORDER BY rowid')]
        ids={p['gid'] for p in rows}
        held={(gid,sku):Decimal(q) for gid,sku,q in db.execute('SELECT gid,sku,quantity FROM jst_reservations') if gid in ids}
        events=[id_ for id_, in db.execute("SELECT json_extract(detail,'$.gid') FROM jst_events"+current+" AND action='生成聚水潭订单' ORDER BY id")]
        auto=[list(r) for r in db.execute('SELECT gid,online,stage,internal FROM jst_auto_orders'+current)]
    w.result.update(rows=rows,events=events,files=auto)
    expected={(p['gid'],line['sku']):Decimal(line['quantity']) for p in rows for line in p['lines'] if Decimal(line['quantity'])>0}
    w.mark('逐仓单唯一，业务事件和逐商品占用与生成明细一致',
           len(rows)==len({p['oid']+'|'+p['warehouse'] for p in rows})==len(ids)==len(events)
           and set(events)==ids and held==expected,count=len(ids),reserves=len(held))
    different=[]
    for p in rows:
        key=p['store']+'|'+p['warehouse']
        original=w.orders[key]
        if Decimal(p['quantity'])!=original['allocated'] or Decimal(p['amount'])!=Decimal(original['amount']):
            different.append((p['number'],p['quantity'],p['amount'],original['allocated'],original['amount']))
        for line in p['lines']:
            orig=original['lines'][line['sku']]
            if (Decimal(line['quantity'])!=orig.get('allocated',orig['qty']) or Decimal(line['price'])!=Decimal(orig['price'])
                  or Decimal(line['amount'])!=Decimal(line['quantity'])*Decimal(orig['price'])):
                different.append((p['number'],line['sku'],line['quantity'],orig['qty']))
    w.mark('独立对照冻结明细的数量、单价与金额',not different,differences=different)
    return rows,auto


def one_click(w):
    w.stage='库存分配'
    w.wait(lambda:w.bridge.next_scope.isVisible() and '库存分配' in w.bridge.next_scope.text()
           and w.bridge.next_scope.isEnabled(),'等待可分配原范围')
    w.press(w.desk.nav['jst'])
    page=w.desk.current
    w.wait(lambda:page.data and quiet(page),'待分配列表')
    if len(page.visible_records())!=w.n:
        menu_action(w,page,page.desk_layout.dates.text(),'今日订单')
        w.wait(lambda:quiet(page) and len(page.visible_records())==w.n,'限定今日批次',10)
    menu_action(w,page,'勾选','勾选筛选结果')
    w.wait(lambda:page.chosen and quiet(page),'全选就绪',8)
    w.mark('本轮仓单全选，不含历史已验证店铺样本',
           len(page.chosen)==w.n and all(not r['gid'] for r in page.visible_records()),
           count=len(page.chosen),selected=sorted(page.chosen))
    w.shot(w.win,'勾选范围')
    menu_action(w,page,'订单生成',page.one_click_btn.text())
    w.wait(lambda:'一键作业结果' in w.result.get('dialogs',{}) and not page.reviewing,'一键订单返回结果',170)
    w.wait(lambda:quiet(page),'作业完成后刷新本轮仓单')
    w.shot(w.win,'一键结果')
    rows,files=results(w)
    fail=w.scenario=='alloc-except'
    target=w.n-int(fail)
    report=w.result['dialogs']['一键作业结果']
    w.mark('一键仅执行已确认且可用的独立仓单',
           counts(w).get('sync.start')==2 and counts(w).get('order.import')==target==len(rows)==len(files)
           and len({x[1] for x in files})==target and all(x[3] for x in files)
           and not w.ax.calls and not w.stage_count('payment') and len(report)==w.n,
           first=report[:3],calls=counts(w),n=len(rows),target=target)
    if fail:
        missing=set(w.orders)-{p['store']+'|'+p['warehouse'] for p in rows}
        w.mark('单张商品资料缺失未排除后下单，完整保留待核原因',missing=={'QA87001|河北仓'} and
               any('QA87001' in r[2] and r[1]=='河北仓' and '资料待核' in r[-1] for r in report),
               missing=sorted(missing),reason=[r for r in report if '资料待核' in r[-1]])


def one_click_through_receipt(w):
    """Keep the originally signed batch selected through all simulated handoffs."""
    one_click(w)
    w.jst.ship()
    w.press(w.desk.nav[None])
    w.wait(lambda:w.desk.stage is None and w.desk.current is w.page and w.page.table.isEnabled(),
           '回到原签发批次')
    w.shot(w.win,'回到原签发批次')
    w.payment(w.n)
    w.authorize(w.n)
    w.receipts(w.n)
    w.verify()


def prepare(w,stack):
    w.jst.catalog_items=copy.deepcopy(w.sample['catalog_items'])
    if w.spec.get('qa_one_click_settlement'):
        require(w.spec['synthetic'] is True and w.spec['live_platform'] is False and
                w.scenario == 'alloc-one' and w.spec.get('prior_sha256') and
                w.sample['profile'] == 'independent' and w.n == 3, '仅限双店隔离平台样本')
        w.jst.stock['河北仓'] = 120
        w.jst.carton = 12
        w.on_operations = one_click_through_receipt
        return
    if w.scenario in ('alloc-except','alloc-unknown','alloc-mixed'):
        del w.jst.catalog_items['河北仓'][w.orders['QA87001|河北仓']['sku']]
    if w.scenario=='alloc-links':
        w.jst.stock['河北仓']=10
    if w.scenario=='alloc-zero':
        w.jst.stock['河北仓']=0
    if w.scenario in ('alloc-one','alloc-except'):
        w.on_operations=one_click
    else:
        w.allocation_stack=stack
        w.special_allocation=check_preview


def check_preview(w,d):
    v=d.plan['payload']
    w.result['allocation']=dict(batch=v['batch_id'],run=v['runid'],plans=[vector(p) for p in v['plans']])
    if w.scenario in ('alloc-dual','alloc-ready'):
        return preserve(w,d)
    if w.scenario=='alloc-mixed':
        return mixed(w,d,v)
    if w.scenario=='alloc-stale':
        return stale(w,d,v)
    if w.scenario in ('alloc-links','alloc-busy','alloc-stock','alloc-change'):
        return verify_recovery(w,d,v)
    if w.scenario in ('alloc-unknown','alloc-zero'):
        return verify_short(w,d,v)
    require(w.scenario=='alloc-normal',w.scenario)
    w.press(d.generate_btn,decision=True)
    w.wait(lambda:counts(w).get('order.preview')==w.n and w.idle(),'分配并完成聚水潭预览',150)
    rows,files=results(w)
    w.mark('普通分配各仓刷新一次，准备全部平台预览，未确认导入',
           counts(w).get('sync.start')==2 and len(rows)==len(files)==w.n and not counts(w).get('order.import')
           and not any(x[3] for x in files),calls=counts(w))
    w.shot(w.win,'待聚水潭授权')


def verify_short(w,d,v):
    unknown=w.scenario=='alloc-unknown'
    affected=[p for p in v['plans'] if p['head']['warehouse']=='河北仓' and
              (not unknown or p['head']['store']=='QA87001')]
    require(affected and len(v['plans'])==w.n, v['skipped'])
    w.mark('仓资料缺项与确认库存为零分别展示',
           all(bool(p['summary']['issues'])==unknown and not p['summary']['positive'] for p in affected)
           and all(Decimal(r['quantity'])==0 and bool(r['issue'])==unknown
                   and (r.get('stock') is None if unknown else Decimal(r['stock'])==0)
                   for p in affected for r in p['rows']),
           orders=[vector(p) for p in affected])
    if unknown:
        require(d.accept_issues.isVisible() and not d.accept_issues.isChecked(),'未显示本次排除确认')
        w.press(d.generate_btn)
        w.wait(lambda:w.result.get('unknown_warning'),'待核排除须人工确认')
        w.mark('未确认时没有分配、预览与下单',not snapshot(w)['batches'] and
               not counts(w).get('order.preview') and not counts(w).get('order.import'),calls=counts(w))
        w.press(d.accept_issues,decision=True)
    w.press(d.generate_btn,decision=True)
    target=w.n-len(affected)
    w.wait(lambda:counts(w).get('order.preview')==target and w.idle(),'正常项预览就绪',95)
    final=w.result['after']=snapshot(w)
    rows,files=results(w)
    excluded={p['head']['oid']+'|'+p['head']['warehouse'] for p in affected}
    with closing(connection(w)) as db:
        gaps=[list(r) for r in db.execute("SELECT oid,warehouse,detail FROM jst_events WHERE action='库存不足未生成'")]
    w.mark('未生成仓单留痕，无占用，无平台提交',
           len(final['steps'])==w.n and len(rows)==len(files)==target
           and {o+'|'+wh for o,wh,_ in gaps}==excluded and not counts(w).get('order.import')
           and all(p['oid']+'|'+p['warehouse'] not in excluded for p in rows),calls=counts(w),gaps=gaps)
    w.shot(w.win,'缺口与正常分配')


def verify_recovery(w,d,v):
    import jst_orders
    import threading
    import time
    from allocation_recovery_smoke import verified
    faults=w.result['injections']=[]
    first=next(p for p in v['plans'] if p['head']['warehouse']=='河北仓')
    if w.scenario=='alloc-busy':
        acquired=threading.Event()
        def hold():
            with closing(sqlite3.connect(w.path,timeout=3)) as db:
                db.execute('BEGIN IMMEDIATE')
                faults.append([stamp(),'持有同一业务库写锁'])
                acquired.set()
                time.sleep(1.5)
                db.rollback()
                faults.append([stamp(),'释放写锁'])
        t=threading.Thread(target=hold)
        t.start()
        require(acquired.wait(5),'隔离库未获得写锁')
        w.press(d.generate_btn,decision=True)
        w.pump(220)
        w.mark('真实同库写锁等待无提前回执',len(faults)==1 and not snapshot(w)['steps']
               and not counts(w).get('order.preview'),status=d.status.text())
        w.shot(d,'等写锁')
        t.join(3)
    else:
        original=jst_orders.put_generation
        def stall(db,p):
            if p['gid']==first['gid'] and len(faults)<2:
                faults.append([stamp(),p['operation'],p['head']['number']])
                raise sqlite3.OperationalError('database is locked')
            return original(db,p)
        w.allocation_stack.enter_context(patch.object(jst_orders,'put_generation',stall))
        w.press(d.generate_btn,decision=True)
        w.wait(lambda:len(faults)==2 and not d.worker,'两次提交前异常，已让出写锁',28)
        partial=w.result['partial']=snapshot(w)
        seen={gid for gid,*_ in partial['generations']}
        allowed={p['gid'] for p in v['plans'] if p['head']['warehouse']=='山东仓'
                 or p['head']['store']=='QA87005' or (w.scenario!='alloc-links' and p!=first)}
        w.mark('等待期间保留直接和间接依赖，无依赖项已保存',seen==allowed
               and partial['batches'][0][1]=='active',allowed=sorted(allowed),seen=sorted(seen),
               tasks=w.win.jst_generator.note.text(),status=d.status.text(),members=partial['members'])
        w.shot(d if d.isVisible() else w.win,'按依赖保留原位')
        if w.scenario in ('alloc-stock','alloc-change'):
            return changed(w,d,v,first,partial)
    verified(w,ready_first=allowed if w.scenario!='alloc-busy' else ())
    rows,files=results(w)
    if w.scenario=='alloc-links':
        first_sku=[(p['store'],r['demand'],r['quantity']) for p in rows if p['warehouse']=='河北仓'
                   for r in p['lines'] if r['sku']=='00011']
        w.mark('原库存十件，按原顺序先八后两，同仓其他商品及另一仓未等待',
               first_sku==[('QA87001','8','8'),('QA87002','6','2')],lines=first_sku)
    w.mark('恢复使用原库存，不新建平台导出或导入',counts(w).get('sync.start')==2
           and not counts(w).get('order.import'),calls=counts(w))


def replace_operations(w,head,stage="operations"):
    """Second clerk submits a genuinely changed sheet via the normal import service."""
    import openpyxl
    import lifecycle_io as io
    import order_lifecycle as lifecycle
    original=w.orders[head['store']+'|'+head['warehouse']]
    fields=io.fields(stage)
    book=openpyxl.Workbook()
    sh=book.active
    sh.append(fields)
    lines=original['lines'] if 'lines' in original else {original['sku']:dict(qty=original['requested'])}
    for sku,source in lines.items():
        record={'补货单号':head['number'],'签发修订':head['revision'],'门店编码':head['store'],
                '供货仓':head['warehouse'],'商品编码':sku,'商品名称':'合成商品'+sku,
                '数量单位':'库存单位',io.QUANTITIES[stage]:source['qty']-1,
                io.DOCNUM[stage]:'QA-SECOND',io.DOCDATE[stage]:head['day']}
        sh.append([record.get(k) for k in fields])
    path=w.root/('第二窗口运营调整.xlsx' if stage=='operations' else '第二窗口门店回传调整.xlsx')
    book.save(path)
    book.close()
    file,=io.inspect([path])
    spec=file['sheets'][0]
    scanned=io.scan(stage,[{**file,**spec,'mapping':{k:i for i,k in enumerate(spec['headers'])}}])
    applied=lifecycle.commit(w.path,lifecycle.prepare_numbered(w.path,scanned,head))
    w.result['operations_update']=applied
    return applied


def changed(w,d,v,first,partial):
    head=first['head']
    if w.scenario=='alloc-change':
        replace_operations(w,head)
    else:
        import openpyxl
        import warehouse_catalog as wc
        folder=w.path.parent
        wh=head['warehouse']
        file=w.root/'仓资料更新.xlsx'
        book=openpyxl.Workbook()
        book.active.append(wc.REQUIRED+['商品标签','商品名称'])
        for sku,price in w.jst.catalog_items[wh].items():
            book.active.append([sku,'测试',float(price),1,'启用',3,'','合成商品'+sku])
        book.save(file)
        book.close()
        repo=wc.Repository(folder)
        before=repo.current_digest(wh)
        repo.save(wc.import_catalog(file,wh),expected_digest=before)
        after=repo.current_digest(wh)
        w.mark('等待中同仓已采用新版库存',before!=after,before=before,after=after)
    w.pump(10400)
    actual=w.result['after']=snapshot(w)
    w.shot(w.win,'已保留前序并隔离旧任务')
    title=w.win.jst_generator.note.text()
    detail=next((msg for _,o,wh,state,msg in actual['members'] if
                (o,wh)==(head['oid'],head['warehouse']) and state in ('failed','pending')), '')
    w.mark('恢复时重新验证依据，旧动作未生成，已办结果保持原样',
           all(partial[k]==actual[k] for k in ('generations','events','steps','runs','reservations','active'))
           and '原批待核' in detail and head['number'] in detail and '依据' in detail
           and actual['batches'][0][1]!='active' and counts(w).get('sync.start')==2
           and counts(w).get('order.preview')==w.n-1 and not counts(w).get('order.import'),
           original=first['operation'],current=actual['members'],calls=counts(w),status=title)
    results(w)


def stale(w,d,v):
    before=[vector(p) for p in v['plans']]
    first=next(p for p in v['plans'] if p['head']['warehouse']=='河北仓')
    replace_operations(w,first['head'])
    w.press(d.generate_btn)
    w.wait(lambda:v['skipped'],'直接说明未纳入的旧运营签发仓单')
    w.shot(d,'确认前一张运营调整')
    eligible=[vector(p) for p in v['plans']]
    w.mark('仅移除运营签发变化的仓单，未扩大原授权',
           len(v['skipped'])==1 and v['skipped'][0]['head']['number']==first['head']['number']
           and eligible==[p for p in before if p['gid']!=first['gid']]
           and not snapshot(w)['batches'],summary=d.summary.text(),skipped=v['skipped'])
    w.press(d.generate_btn,decision=True)
    target=w.n-1
    w.wait(lambda:counts(w).get('order.preview')==target and w.idle(),'独立分配完成',60)
    rows,files=results(w)
    w.mark('其他仓单原顺序及单价未变化，同店另一仓正常生成',eligible==rows and
           len(files)==target and counts(w).get('sync.start')==2 and not counts(w).get('order.import'),
           calls=counts(w),ids=[p['number'] for p in rows])
    w.shot(w.win,'单张异常独立办理')


def preserve(w,d):
    from PySide6.QtCore import QPoint
    from daily_safety_smoke import click_at
    from jst_ui import GenerationDialog
    with closing(connection(w)) as db:
        rows=db.execute('SELECT batch_id,day,length(snapshot) FROM jst_preview_drafts').fetchall()
    w.mark('审批前只保留待确认预览，无分配与占用',
           len(rows)==1 and rows[0][0]==w.result['allocation']['batch']
           and not snapshot(w)['batches'] and counts(w).get('sync.start')==2,drafts=rows)
    w.shot(d,'确认前原预览')
    if w.scenario=='alloc-ready':
        return
    # Same-scope visits join the automatic window. A genuinely overlapping
    # selection can be opened independently in another modeless window.
    w.press(w.desk.nav['jst'])
    page=w.desk.current
    w.wait(lambda:page.data and quiet(page) and len(page.visible_records())==w.n,'分配清单就绪')
    menu_action(w,page,'勾选','勾选筛选结果')
    w.wait(lambda:quiet(page) and len(page.chosen)==w.n,'全选同一范围')
    w.press(page.prepare_btn)
    w.wait(lambda:quiet(page),'原预览已打开')
    def windows():
        return [x for x in w.center.views.values() if isinstance(x,GenerationDialog) and x.isVisible()]
    w.mark('同范围点击合并原作业，未再取库存',windows()==[d] and counts(w).get('sync.start')==2,calls=counts(w))
    action=w.ledger[-1]
    w.mark('原位提示接回同一预览，300 毫秒内可见',
           '接回' in page.status.text() and action.get('feedback_ms',301)<=300
           and '库存分配预览' in action.get('feedback_text',''),action=action,notice=page.status.text())
    w.shot(w.win,'已接回原分配预览')
    menu_action(w,page,'勾选','清空勾选')
    w.wait(lambda:quiet(page) and not page.chosen,'清空上次勾选',8)
    t=page.table
    store=next(t.topLevelItem(i) for i in range(t.topLevelItemCount()) if t.topLevelItem(i).childCount()==2)
    rect=t.visualItemRect(store)
    click_at(w,t.viewport(),QPoint(rect.left()+9,rect.center().y()),'勾选其中一家双仓门店')
    w.wait(lambda:quiet(page) and len(page.chosen)==2,'仅一店两仓',8)
    w.press(page.prepare_btn)
    second=w.wait(lambda:next((x for x in windows() if x is not d and x.generate_btn.isEnabled()),None),'打开独立双仓分配')
    w.shot(second,'两张与三张的交叠范围')
    selected=[vector(p) for p in second.plan['payload']['plans']]
    numbers={p['number'] for p in selected}
    w.mark('两个实际分配窗口有相同的两张仓单',len(windows())==2 and len(numbers)==2
           and numbers.issubset({p['number'] for p in w.result['allocation']['plans']}),other=selected)
    w.press(second.generate_btn,decision=True)
    w.wait(lambda:counts(w).get('order.preview')==2 and w.idle(),'先保存两张')
    saved=snapshot(w)
    w.press(d.generate_btn)
    w.wait(lambda:d.plan and d.plan['payload']['skipped'],'第二窗口重新核对时识别已办',8)
    skipped=d.plan['payload']['skipped']
    w.shot(d,'不重复确认已办仓单')
    w.mark('已办原单不再参与其他窗口的确认。保留其余范围供复核',
           numbers=={r['head']['number'] for r in skipped if '已有分配' in r['reason']}
           and len(snapshot(w)['events'])==2 and len(saved['reservations'])==2
           and not counts(w).get('order.import'),skipped=skipped,status=d.status.text())
    w.wait(lambda:quiet(page) and sum(bool(r.get('gid')) for r in page.records)==2,'回到原清单查到原生成号',16)
    w.shot(w.win,'核实原批分配')
    rows,files=results(w)
    w.mark('原清单查回有效结果，每张仓单一次',
           {r['gid'] for r in page.records if r.get('gid')}=={r['gid'] for r in selected}=={r['gid'] for r in rows}
           and len(files)==2,calls=counts(w))


def reopen(w):
    from jst_ui import GenerationDialog
    original=json.loads((w.root/'exercise-result.json').read_text(encoding='utf8'))
    w.stage='重开未确认库存分配'
    w.press(w.win.navigation.buttons['tracking'])
    w.press(w.wait(lambda:w.desk.nav['jst'] if w.desk.nav['jst'].isVisible() else None,'显示库存分配'))
    page=w.desk.current
    w.wait(lambda:page.data and quiet(page) and len(page.visible_records())==w.n,'本批未分配仓单',35)
    menu_action(w,page,'勾选','勾选筛选结果')
    w.wait(lambda:len(page.chosen)==w.n and quiet(page) and page.prepare_btn.isEnabled(),'勾选原范围')
    w.press(page.prepare_btn)
    d=w.wait(lambda:w.view(GenerationDialog),'打开库存分配')
    w.wait(lambda:d.generate_btn.isEnabled() or ('未完成' in d.scope_hint.text() and not d.stock_busy()),'显示原预览')
    w.shot(d,'核对同一未确认预览')
    require(d.plan,d.status.text())
    v=d.plan['payload']
    allocation=w.result['allocation']=dict(batch=v['batch_id'],run=v['runid'],plans=[vector(p) for p in v['plans']])
    w.mark('同范围恢复原单、序、号、量、金额和仓资料，未自动授权',
           d.plan.get('resumed') and original['allocation']==allocation and not counts(w)
           and not snapshot(w)['batches'] and d.generate_btn.isEnabled(),status=d.status.text(),calls=counts(w))
    w.pump(3400)
    w.mark('定时检查不办理未确认预览',not snapshot(w)['batches'] and not counts(w))


def mixed(w,d,v):
    """Competing operations, missing stock identity and a busy writer in the same selection."""
    import jst_orders
    require(w.n==60 and len(v['plans'])==60,'40 店 60 张，原批不完整')
    def order(key):
        return next(p for p in v['plans'] if p['head']['store']+'|'+p['head']['warehouse']==key)
    unknown=order('QA87001|河北仓')
    stale=order('QA87001|山东仓')
    recover=order('QA87002|河北仓')
    all_ids=[p['gid'] for p in v['plans']]
    require(unknown['summary']['issues'] and not unknown['summary']['positive'],'待核库存不应视为有货')
    replace_operations(w,stale['head'])
    w.press(d.generate_btn)
    w.wait(lambda:v['skipped'],'原预览明确显示被替换仓单')
    w.mark('60 张中 1 张运营签发更新，剩余 59 张逐单待确认，尚未写入',
           len(v['skipped'])==1 and v['skipped'][0]['head']['number']==stale['head']['number']
           and [p['gid'] for p in v['plans']]==[x for x in all_ids if x!=stale['gid']]
           and not snapshot(w)['batches'] and d.accept_issues.isVisible() and not d.accept_issues.isChecked(),
           blocked=stale['head']['number'],unknown=unknown['head']['number'],visible=d.scope_hint.text())
    w.shot(d,'签发更新与资料不全')
    w.press(d.accept_issues,decision=True)
    attempts=w.result['injections']=[]
    original=jst_orders.put_generation
    def busy(db,p):
        if p['gid']==recover['gid']:
            attempts.append(dict(at=stamp(),operation=p['operation'],number=p['head']['number']))
            if len(attempts)<=2:
                raise sqlite3.OperationalError('database is locked')
        return original(db,p)
    w.allocation_stack.enter_context(patch.object(jst_orders,'put_generation',busy))
    w.press(d.generate_btn,decision=True)
    w.wait(lambda:len(attempts)>=2 and not d.worker,'当前可保存单已完成，等待原操作自动恢复',100)
    part=w.result['partial']=snapshot(w)
    expected=set(all_ids)-{unknown['gid'],stale['gid']}
    w.mark('写入受阻期间 57 张独立生成，未知库存经确认未安排，已更新仓单不参与',
           len(part['steps'])==58 and {gid for gid,*_ in part['generations']}==expected-{recover['gid']}
           and part['batches'][0][1]=='active',amount=len(part['generations']),members=part['members'])
    w.shot(w.win,'正常单继续办理')
    w.wait(lambda:counts(w).get('order.preview')==58 and w.idle(),'恢复至所有有效单均已制表预览',140)
    rows,files=results(w)
    after=w.result['after']=snapshot(w)
    with closing(connection(w)) as db:
        gaps=[list(r) for r in db.execute("SELECT oid,warehouse,detail FROM jst_events WHERE action='库存不足未生成'")]
    w.mark('60 张逐单对账，58 张生成，1 张人工确认本次不安排，1 张按新签发待分配',
           len(after['steps'])==59 and len(files)==len(rows)==58 and {p['gid'] for p in rows}==expected
           and after['batches'][0][1]=='complete' and len(attempts)==3
           and all(a['operation']==recover['operation'] for a in attempts)
           and len(gaps)==1 and gaps[0][:2]==[unknown['head']['oid'],unknown['head']['warehouse']]
           and counts(w).get('sync.start')==2 and not counts(w).get('order.import')
           and not w.ax.calls and not w.stage_count('payment'),
           calls=counts(w),gaps=gaps,skipped=v['skipped'],attempts=attempts)
    w.shot(w.win,'混合故障恢复完成')
