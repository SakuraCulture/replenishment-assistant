"""UI exercise with a strictly isolated daily fixture and transaction-boundary faults.

The external driver checks both the launch pid and the frozen marker before
interrupting this instance. No real session, order import, or payment.
"""
from collections import Counter
from contextlib import closing,contextmanager
from decimal import Decimal
import json
import os
import sqlite3
import threading
import time
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from aoxiang_directory import atomic_json
from daily_continuity_smoke import require,stamp
from daily_safety_smoke import counts

KILLS=('load-kill','publish-kill','allocate-kill')


def connection(w,timeout=1):
    return sqlite3.connect(w.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=timeout)


def snapshot(w,*,timeout=1):
    with closing(connection(w,timeout)) as db:
        db.execute('BEGIN')
        names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        def rows(table,columns='*',tail=''):
            if table not in names:
                return []
            return [list(row) for row in db.execute(f'SELECT {columns} FROM {table} {tail}')]
        events=rows('jst_events',"id,oid,warehouse,json_extract(detail,'$.gid')","WHERE action='生成聚水潭订单' ORDER BY id")
        return dict(
            at=stamp(),events=events,
            batches=rows('jst_batches',"batch_id,status,epoch,json_extract(payload,'$.authorization.runid')"),
            members=rows('jst_batch_members','position,oid,warehouse,status,message','ORDER BY position'),
            stock=rows('jst_batch_stock'),reservations=rows('jst_reservations','gid,sku,quantity','ORDER BY gid,sku'),
            active=rows('jst_active'),steps=rows('jst_steps','operation,runid','ORDER BY rowid'),
            imported=rows('jst_auto_orders','gid,online,stage,sequence,internal,file_sha'),
            generations=rows('jst_generations',"gid,operation,oid,revision,warehouse,digest,json_extract(payload,'$.summary.quantity'),json_extract(payload,'$.summary.amount')","ORDER BY rowid"),
            runs=rows('jst_runs','runid,digest')
        )


def vector(p):
    h=p['head']
    return dict(oid=h['oid'],warehouse=h['warehouse'],number=h['number'],store=h['store'],
                revision=h['revision'],position=p['position'],bid=p['bid'],gid=p['gid'],operation=p['operation'],
                quantity=p['summary']['quantity'],amount=p['summary']['amount'],
                lines=[{k:r.get(k) for k in ('sku','stock','before','after','demand','quantity','price','amount','issue','reason')} for r in p['rows']])


def preview(w,d):
    if getattr(w,'special_allocation',None):
        return w.special_allocation(w,d)
    v=d.plan['payload']
    w.result['allocation']=dict(batch=v['batch_id'],run=v['runid'],plans=[vector(p) for p in v['plans']])
    w.mark('预览未写入占用与单据',not snapshot(w)['steps'] and len(v['plans'])==w.n,
           batch=v['batch_id'],run=v['runid'],count=len(v['plans']))
    w.press(d.generate_btn,decision=True)
    if w.scenario in KILLS:
        w.wait(w.barrier.is_set,'到达指定事务边界',180)
        actual=snapshot(w)
        target=w.stop_at-int(w.scenario=='load-kill')
        w.mark('中断前独立读连接核实提交边界',
               len(actual['steps'])==len(actual['events'])==len(actual['active'])==target
               and actual['batches'][0][1]=='active' and not actual['imported'],target=target,actual=actual)
        w.shot(d,'中断前分配提交边界')
        identity=w.cut
        atomic_json(w.root/'exercise-result.json',{**w.result,'interrupted':True,
                    'interrupted_at':stamp(),'committed':identity,'before':actual})
        atomic_json(w.root/'ready-kill.json',{'pid':os.getpid(),'identity':identity})
        w.wait(lambda:False,'等待独立驱动中止本隔离进程',35)
    elif w.scenario=='alloc-pause':
        w.wait(lambda:w.barrier.is_set() and d.stop_btn.isEnabled(),'前序已保存，可以停止后续')
        w.shot(d,'停止前')
        w.press(d.stop_btn)
        w.release.set()
        w.wait(lambda:not d.worker,'等待停止生效',25)
        state=snapshot(w)
        w.mark('人工停止保留首张及占用',len(state['steps'])==1 and state['batches'][0][1]=='paused',
               actual=state)
        w.shot(d if d.isVisible() else w.win,'停止后')
        w.result['before']=state
    elif w.scenario=='alloc-double':
        w.wait(w.barrier.is_set,'首个保存尚未提交',20)
        for _ in range(2):
            QTest.mouseClick(d.generate_btn,Qt.LeftButton)
            w.result.setdefault('repeat_clicks',[]).append(dict(at=stamp(),enabled=d.generate_btn.isEnabled()))
        w.mark('连续两次再点击不会新建分配',not d.generate_btn.isEnabled() and len(snapshot(w)['batches'])==1)
        w.shot(d,'连点保存')
        w.release.set()
        w.wait(lambda:not d.worker,'提交完成',70)
        verified(w)
    else:
        raise AssertionError(w.scenario)


def boundary(w,stack):
    import jst_orders
    w.stop_at=37 if w.scenario=='allocate-kill' else w.n if w.scenario=='publish-kill' else 2 if w.scenario=='alloc-pause' else 1
    w.barrier=threading.Event()
    w.release=threading.Event()
    stack.callback(w.release.set)
    original=jst_orders.transaction
    counter=0
    @contextmanager
    def observe(*args,**kw):
        nonlocal counter
        if kw.get('operation')!='jst.allocation':
            with original(*args,**kw) as db:
                yield db
            return
        counter+=1
        hold=counter==w.stop_at
        if hold and w.scenario in ('alloc-double','alloc-pause'):
            w.barrier.set()
            require(w.release.wait(60),'未收到操作')
        with original(*args,**kw) as db:
            yield db
            if hold:
                op=db.execute('SELECT operation,runid FROM jst_steps ORDER BY rowid DESC LIMIT 1').fetchone()
                w.cut=dict(run=op[1],operation=op[0],ordinal=counter,at=stamp(),before_commit=w.scenario=='load-kill')
                if w.scenario=='load-kill':
                    w.barrier.set()
                    require(w.release.wait(65),'中断驱动未响应')
        if hold and w.scenario in ('publish-kill','allocate-kill'):
            w.barrier.set()
            require(w.release.wait(65),'中断驱动未响应')
    stack.enter_context(patch.object(jst_orders,'transaction',observe))


def read_during_commit(w):
    """A probe is not a decision to close the window and cancel the real writer."""
    from sqlite_write import is_busy
    try:
        return snapshot(w,timeout=.025)
    except sqlite3.OperationalError as exc:
        if not is_busy(exc):
            raise
        # The caller still owns the 120 s deadline and checks the complete snapshot.
        # Pump the GUI between probes, releasing the read connection each time.
        w.result.setdefault('read_busy',[]).append(dict(at=stamp(),message=str(exc)))
        return None


def verified(w, *, ready_first=()):
    plan=w.result['allocation']
    def done():
        status=read_during_commit(w)
        if status is None:
            return None
        if status['batches'] and status['batches'][0][1]=='paused':
            raise AssertionError((status['batches'],w.win.jst_generator.note.text(),status['members'][:2]))
        return status if status['batches'] and status['batches'][0][1]=='complete' else None
    actual=w.wait(done,'原批全部落库',120)
    n=len(plan['plans'])
    expected={p['gid']:(p['operation'],p['oid'],p['revision'],p['warehouse'],Decimal(p['quantity']),Decimal(p['amount'])) for p in plan['plans']}
    seen={gid:(op,o,r,h,Decimal(q),Decimal(money)) for gid,op,o,r,h,_,q,money in actual['generations']}
    held={(gid,sku):Decimal(qty) for gid,sku,qty in actual['reservations']}
    expect_held={(p['gid'],line['sku']):Decimal(line['quantity']) for p in plan['plans'] for line in p['lines'] if Decimal(line['quantity'])}
    # Independent steps can publish before the original delayed component.
    # Both waves retain their frozen order. Check the exact sequence, not sets.
    sequence=sorted(plan['plans'],key=lambda p:p['gid'] not in ready_first)
    w.mark('原操作、仓单、顺序、数量、金额、占用和生成事件逐笔一致',
           expected==seen and held==expect_held and len(actual['active'])==len(actual['steps'])==len(actual['events'])==n
           and len(actual['batches'])==len(actual['runs'])==1 and actual['batches'][0][0]==plan['batch']
           and actual['steps']==[[p['operation'],plan['run']] for p in sequence]
           and [r[3] for r in actual['events']]==[p['gid'] for p in sequence],
           count=n,expected_positions=[p['position'] for p in sequence])
    if w.phase=='recover':
        before=w.result['before']
        saved=len(before['steps'])
        w.mark('原提交未重写，未办项按原编号接续',
               before['steps']==actual['steps'][:saved] and before['generations']==actual['generations'][:saved]
               and before['events']==actual['events'][:saved] and before['runs']==actual['runs']
               and not counts(w).get('sync.start'),saved=saved,continued=n-saved)
    w.wait(lambda:counts(w).get('order.preview')==n and w.idle(),'保存后只准备平台预览',180)
    final=w.result['after']=snapshot(w)
    w.mark('每张制表和预览一次，未导入',len(final['imported'])==len({r[1] for r in final['imported']})==n
           and counts(w).get('order.preview')==n and not counts(w).get('order.import') and not w.ax.calls
           and not any(r[4] for r in final['imported']),calls=counts(w))
    w.shot(w.win,'已恢复并完成预览')


def continue_paused(w, original, state):
    """Re-enter a deliberately stopped batch from the normal results list."""
    from allocation_refresh_smoke import quiet
    from daily_safety_smoke import pick
    from jst_ui import GenerationDialog
    page=w.desk.current
    listing=page.desk_layout.batch_list
    batch=original['allocation']['batch']
    def target():
        if quiet(page):
            return next((i+1 for i in range(listing.count())
                         if listing.item(i).data(Qt.ItemDataRole.UserRole)==batch),None)
    index=w.wait(target,'找到原暂停批次',12)-1
    w.stage='明确继续原分配批次'
    pick(w,listing,index,'选择暂停批次')
    w.wait(lambda:page.batch_id==batch and quiet(page) and page.continue_btn.isEnabled(),
           '继续原分配批次可用',12)
    w.shot(w.win,'手动接回原暂停批次')
    w.press(page.continue_btn)
    dialog=w.wait(lambda:w.view(GenerationDialog),'继续原批窗口',10)
    w.wait(lambda:dialog.preview_btn.isEnabled() and not dialog.stock_busy(),'就绪',10)
    w.press(dialog.preview_btn)
    w.wait(lambda:dialog.plan and dialog.generate_btn.isEnabled(),'预览未完成仓单',15)
    payload=dialog.plan['payload']
    plans=[vector(p) for p in payload['plans']]
    previous=original['allocation']['plans'][1]
    w.mark('原批只展示未办仓单，预览沿用原顺序与快照，尚未重新保存',
           payload['batch_id']==batch and len(plans)==1 and
           all(plans[0][key]==previous[key] for key in
               ('oid','warehouse','number','store','revision','position','quantity','amount','lines'))
           and snapshot(w)['steps']==state['steps'] and not counts(w),plans=plans)
    w.shot(dialog,'仅预览原批未完成单')
    w.press(dialog.generate_btn)
    w.wait(lambda:not dialog.worker and dialog.receipt,'接续保存完成',28)
    after=w.result['after']=snapshot(w)
    # The batch retains each original bid. Only the newly saved warehouse
    # advances its reservation serial, once.
    expected_stock=[[*row[:3],row[3]+int(row[1]==previous['warehouse'])] for row in state['stock']]
    w.mark('手动接回后原结果不变，仅保存余单，不重取库存或自行下单',
           len(after['batches'])==1 and after['batches'][0][1]=='complete'
           and len(after['steps'])==len(after['generations'])==len(after['events'])==len(after['active'])==2
           and all(after[k][:1]==state[k] for k in ('steps','generations','events'))
           and after['stock']==expected_stock and not after['imported'] and not counts(w) and not w.ax.calls,
           actual=after)
    w.result['user_resumed']=True
    w.shot(dialog,'手动接回保存完成')
    w.press(dialog.close_button)
    from daily_safety_smoke import navigate
    navigate(w,'home')
    def reconciled():
        items=[(x.title,x.scope) for x in w.board.decisions.values()]
        return (not any(t=='库存待分配' for t,_ in items)
                and any(t=='仓单分配已确认' and s.startswith('2 张仓单') for t,s in items))
    w.wait(reconciled,'首页两张分配已确认，旧待办退出',15)
    w.mark('首页只保留待准备平台预览的两张仓单',reconciled(),
           decisions=[(x.title,x.action,x.scope) for x in w.board.decisions.values()])
    w.shot(w.win,'首页接回后')


def exercise(w,stack):
    if w.scenario =='alloc-ready' and w.phase=='recover':
        from allocation_scope_smoke import reopen
        return reopen(w)
    if w.phase=='recover':
        original=json.loads((w.root/'exercise-result.json').read_text(encoding='utf8'))
        w.result.update(allocation=original['allocation'],before=original['before'])
        w.stage='重启接手库存分配'
        w.press(w.win.navigation.buttons['tracking'])
        w.press(w.wait(lambda:w.desk.nav['jst'] if w.desk.nav['jst'].isVisible() else None,'显示库存分配'))
        w.shot(w.win,'重启原批')
        if w.scenario=='alloc-pause':
            w.pump(7300)
            state=snapshot(w)
            w.mark('重启两轮检查均未绕过人工停止',
                   state['batches'][0][1]=='paused' and state['steps']==original['before']['steps']
                   and state['events']==original['before']['events'] and not counts(w),actual=state)
            w.shot(w.win,'暂停仍然有效')
            return continue_paused(w,original,state)
        return verified(w)
    if w.scenario in KILLS or w.scenario in ('alloc-pause','alloc-double'):
        boundary(w,stack)
    else:
        from allocation_scope_smoke import prepare
        prepare(w,stack)
    return w.feedback(w.n)
