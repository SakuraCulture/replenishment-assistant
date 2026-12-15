"""Controlled transport interruption and stale-version checks on the real daily desktop."""
import json
import os
import threading
import time
from contextlib import closing
import sqlite3

from PySide6.QtTest import QTest
from PySide6.QtCore import Qt

from aoxiang_directory import atomic_json
import jst_auto_order_store as saved


def after_transport(w,action,key,reply):
    if w.scenario=='order-restart' and w.phase=='exercise' and action=='order.import' and len(w.jst.orders)==2:
        # The platform already processed the second import. The desktop has only
        # its durable intent at the point the isolated harness ends the process.
        atomic_json(w.jst.snapshot,w.jst.orders)
        # The transport thread may beat the GUI's second click. Keep the
        # response withheld until the click has actually been observed.
        if not w.duplicate_observed.wait(10):
            raise AssertionError('隔离强退前没有记录到重复点击验证')
        rows=read(w)
        assert len(rows['current'])==2 and any(x[0]==key and x[2]=='IMPORT_UNKNOWN' for x in rows['current']),rows
        atomic_json(w.root/'exercise-result.json',{**w.result,'committed':key,'interrupted':True,
                    'interruption':'platform_accepted_before_import_reply','at':time.time(),'pre':rows,
                    'external':{k:v['internal'] for k,v in w.jst.orders.items()}})
        atomic_json(w.root/'ready-kill.json',dict(pid=os.getpid(),identity=key))
        threading.Event().wait(55)
        raise TimeoutError('隔离程序未按故障注入约定结束')
    if (w.scenario=='order-late' and action=='order.lookup' and reply.get('found')
            and reply['binding']['warehouse']=='河北仓' and not getattr(w,'replaced_order',None)):
        from allocation_scope_smoke import replace_operations
        with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
            old=saved.read(db,key)
        assert old['stage']=='IMPORT_UNKNOWN' and not old['internal']
        w.replaced_order=key
        w.result['old_read']=dict(key=key,gid=old['gid'],internal=reply['internal'],at=time.time())
        try:
            replace_operations(w,old['payload']['head'],'return')
        except BaseException:
            import traceback
            w.result['operations_error']=traceback.format_exc()
            raise
        w.result['new_basis']=read(w)
    return reply


def read(w):
    with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        rows=lambda name:list(map(list,db.execute('select online,warehouse,stage,internal,gid from '+name+' order by online')))
        names={r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        amounts=[]
        for wh,stage,v,b in db.execute("SELECT warehouse,stage,version,payload FROM lifecycle_versions WHERE stage IN ('jst_order','payment') ORDER BY 1,2,3"):
            doc=json.loads(b)
            amounts.append([wh,stage,v,doc['basis']['dependencies']['return'],[(r['sku'],r['base_quantity'],r['amount']) for r in doc['rows']]])
        held={}
        for gid,body in db.execute('SELECT gid,payload FROM jst_headers'):
            header=json.loads(body)
            if header.get('hold_since'):
                held[gid]=[header['hold_token'],header['hold_since'],header['hold_reason']]
        return dict(current=rows('jst_auto_orders'),history=rows(saved.HISTORY) if saved.HISTORY in names else [],
                    amounts=amounts,held=held,
                    versions=list(map(list,db.execute('select warehouse,stage,version,digest from lifecycle_versions order by 1,2,3'))),
                    reads=list(map(list,db.execute("select online,phase,tries,outcome from daily_jst_original_reads order by online"))))


def delayed_details(w):
    """Observe the actual next-at timer, without driving it or forcing a refresh."""
    before=read(w)
    by_wh={r[1]:r for r in before['current']}
    hb,sd=(by_wh[k][0] for k in ('河北仓','山东仓'))
    w.mark('原单号已回填，河北明细等待、山东已完成，尚未确认付款',
           all(r[2]=='IMPORTED' and r[3] for r in by_wh.values()) and
           [hb,'detail',0,'WAIT'] in before['reads'] and [sd,'detail',0,'DONE'] in before['reads']
           and not w.stage_count('payment'),snapshot=before)
    w.shot(w.win,'已关联待明细')
    clicks=len(w.result['steps'])
    w.wait(lambda:[hb,'detail',1,'DONE'] in read(w)['reads'],'等待后台按河北原单号核回明细',45)
    after=read(w)
    def queries(action):
        return sorted(row['key'] for row in w.result['platform_times'] if row['action']==action)
    w.mark('等到河北明细后仍沿两张原单，山东未重查、未重复导入、无需点击',
           before['current']==after['current'] and after['history']==before['history']
           and len(w.result['steps'])==clicks and queries('order.payment_detail')==sorted([hb,hb,sd])
           and queries('order.import')==sorted([hb,sd]) and not w.stage_count('payment')
           and w.stage_count('jst_order')==2,snapshot=after,detail_queries=queries('order.payment_detail'))
    w.shot(w.win,'原单明细自动恢复')


def resume(w):
    w.stage='查回原聚水潭单'
    prior=json.loads((w.root/'exercise-result.json').read_text('utf8'))
    assert prior['interrupted'] and prior['exe_sha256']==w.result['exe_sha256']
    key=prior['committed']
    w.press(w.win.navigation.buttons['tracking'])
    w.shot(w.win,'重开核对原订单导入意图')
    w.wait(lambda:w.stage_count('jst_order')==w.n and w.idle(),'自动核实两个原号的下单商品',40)
    w.press(w.desk.nav['payment'])
    w.wait(lambda:w.desk.current.table.isEnabled() and len(w.desk.current.records)==2,'本轮实付待办两单',20)
    w.wait(lambda:all(d.title!='聚水潭原单结果待核' for d in w.board.decisions.values()) and any(
        d.title=='等待财务付款单' and d.scope.startswith('2 张仓单') for d in w.board.decisions.values()),
        '首页接手范围同步为两张待实付',14)
    w.pump(350)
    current=read(w)
    before=prior['platform_times']
    after=w.result['platform_times']
    calls=lambda data,action:[r['key'] for r in data if r['action']==action]
    w.mark('重开后原单双仓单号完整，每仓一个下单版本，额外导入和重复绑定均为零',
           sorted(calls(before,'order.import'))==sorted(prior['external']) and not calls(after,'order.import')
           and calls(after,'order.lookup')==[key] and not current['history']
           and {v[0]:v[3] for v in current['current']}==prior['external']
           and sorted((r[0],r[2]) for r in current['versions'] if r[1]=='jst_order')==[('山东仓',1),('河北仓',1)]
           and prior['double_click']['new_triggers']==0
           and not w.stage_count('payment') and not w.ax.state['uploads'],
           before=prior['pre'],external=prior['external'],actual=current,click=prior['double_click'])
    w.shot(w.win,'沿原号查回后等待实付')


def duplicate(w,button):
    old=len(w.ledger)
    w.duplicate_observed=threading.Event()
    w.press(button,decision=True)
    observed={'at':time.time(),'accepted_click':old+1,'second_visible':button.isVisible(),'second_enabled':button.isEnabled()}
    before=len(w.ledger)
    signals=[]
    button.clicked.connect(lambda *_:signals.append(1))
    QTest.mouseClick(button,Qt.LeftButton)
    observed['new_triggers']=len(signals)
    assert not signals and len(w.ledger)==before
    w.result['double_click']=observed
    w.log('同一确认按钮连续点击两次 · 第二次未重复受理')
    w.duplicate_observed.set()


def late(w):
    w.wait(w.idle,'原查单及同期回传更正均结束',45)
    state=read(w)
    w.shot(w.win,'回传更正时原聚水潭回执迟到')
    old=w.result.get('old_read',{})
    key=old['key']
    assert 'new_basis' in w.result,w.result.get('operations_error','没有触发回传更正')
    earlier=w.result['new_basis']
    stable=lambda x:[r for r in x['versions'] if r[:2]==['河北仓','return']]
    active=state['current']
    previous=[r for r in active if r[0]==key]
    # On the production pre-round schema a changed return freezes the original
    # allocation until its external outcome is handed over. Test the dependency
    # on the original return, not just the table name the receipt is saved in.
    first,second=stable(earlier)
    assert first[2]==1 and second[2]==2 and first[3]!=second[3]
    bound=[r for r in state['amounts'] if r[0]=='河北仓']
    w.wait(lambda:not w.win.home_tasks.busy and not w.win.home_console.summary_reader,'核实首页待办与新回传',15)
    w.pump(300)
    w.shot(w.win,'两仓分别等待更正和实付')
    pending=[(d.title,d.scope) for d in w.board.decisions.values()]
    w.mark('回传更正为第二版，迟到订单号只归河北旧分配，山东照常回绑',
           stable(state)==stable(earlier) and len(stable(state))==2
           and len(previous)==1 and previous[0][3:]==[old['internal'],old['gid']]
           and len(active)==2 and all(r[3]==w.jst.orders[r[0]]['internal'] for r in active)
           and earlier['held']==state['held'] and list(state['held'])==[old['gid']]
           and len(bound)==1 and bound[0][1:4]==['jst_order',1,{'version':1,'digest':first[3]}]
           and sorted((t,s.split(' · ')[0]) for t,s in pending)==sorted([('等待财务付款单','1 张仓单'),('运营需求待确认','1 张仓单')])
           and sum(x[0]=='order.import' for x in w.jst.calls)==2 and not w.stage_count('payment'),
           before=earlier,returned=old,state=state,pending=pending)


def modified(w):
    from PySide6.QtCore import QTimer
    from daily_continuity_smoke import visible
    from daily_safety_smoke import click_at
    from jst_auto_order_ui import Orders
    w.wait(lambda:len(w.ax.state['records'])==w.n and w.idle(),'财务付款后未上传预览已准备',45)
    w.stage='付款后平台调价'
    before=read(w)
    key,= [k for k,o in w.jst.orders.items() if o['binding']['warehouse']=='河北仓']
    order=w.jst.orders[key]
    assert len(order['items'])==1 and order['items'][0]['qty']=='17' and order['amount']=='34',order
    order['items'][0].update(price='3',amount='51')
    order['amount']='51'
    w.result['platform_edit']=dict(key=key,before='34',after='51',at=time.time())
    w.press(w.desk.nav['payment'])
    p=w.desk.current
    w.wait(lambda:p.table.isEnabled() and len(p.records)==2,'两张原付款单',15)
    control=visible(p,'环节工具')
    menu=control.menu()
    def choose():
        try:
            item=next(x for x in menu.actions() if x.text()=='自动下单任务')
            click_at(w,menu,menu.actionGeometry(item).center(),item.text())
        except BaseException:
            import traceback
            w.modal_error=traceback.format_exc()
            menu.close()
    QTimer.singleShot(150,control,choose)
    click_at(w,control,control.rect().center(),'环节工具')
    d=w.wait(lambda:w.view(Orders),'按原聚水潭单号重新核对',12)
    if len(d.selected())!=2:
        w.press(visible(d,'勾选当前列表'))
    assert len(d.selected())==2
    w.shot(d,'平台调价后核对原单')
    w.press(d.buttons['recover'])
    w.wait(lambda:not d.busy,'读回原单最新明细',24)
    w.pump(600)
    w.shot(d if w.view(Orders) else w.win,'平台调价回查结果')
    prior=lambda records,stage:[x for x in records['versions'] if x[1]==stage]
    now=read(w)
    payment=prior(before,'payment')
    current=prior(now,'jst_order')
    amounts=[(item[1],item[2],item[4][0][2]) for item in now['amounts'] if item[0]=='河北仓']
    w.mark('平台调价保留两张原凭据，只追加河北聚水潭明细，无额外下单及采购上传',
           len(payment)==2 and payment==prior(now,'payment') and len(current)==3
           and amounts==[('jst_order',1,'34.00'),('jst_order',2,'51.00'),('payment',1,'34')]
           and sum(x[:3]==['河北仓','jst_order',2] for x in current)==1
           and all(r in current for r in prior(before,'jst_order'))
           and not w.ax.state['uploads'] and sum(x[0]=='order.import' for x in w.jst.calls)==2,
           before=before,after=now)
