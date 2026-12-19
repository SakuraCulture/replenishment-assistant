"""Closed synthetic receipts for the daily desktop exercise (never live data)."""
import copy
import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import openpyxl
from aoxiang_directory import atomic_json, file_hash
from aoxiang_receipts import checked_json


def configure(w,key):
    ax=w.ax
    receipt=ax.state['receipts'][key]
    if key in getattr(ax,'variants',{}):
        return
    manifest=receipt['manifest']
    raw=checked_json(manifest['file'],manifest['sha256'])
    source=ax.ledger.parent/'receipt-observations'
    source.mkdir(exist_ok=True)
    target=source/(key+'.json')
    if not target.exists():
        atomic_json(target,raw)
    receipt['manifest']=dict(file=str(target),sha256=file_hash(target))
    if not w.scenario.startswith('receipt-') or w.scenario in ('receipt-wait','receipt-rollback'):
        return
    if not hasattr(ax,'variants'):
        ax.variants={}
        ax.index=0
    wh=receipt['basis']['warehouse']
    assert len(raw['rows'])==2
    sequence={'receipt-ux':[(0,0),(400,200),(500,300),(550,400) if wh=='河北仓' else (600,400)],
              'receipt-retry':[(400,200),'failed',(500,300),(750,350) if wh=='河北仓' else (600,400)],
              'receipt-gaps':[(None,None) if wh=='河北仓' else (100,None),(600,400)],
              'receipt-history':[(400,200),(600,400)]}[w.scenario]
    variants=[]
    for index,values in enumerate(sequence):
        if values=='failed':
            rec=copy.deepcopy(variants[-1])
            rec.update(state='NEEDS_REVIEW',sequence=index+1,error=dict(code='BROWSER_DISCONNECTED',message='与翱象连接中断，请稍后沿原采购继续'))
            variants.append(rec)
            continue
        o=copy.deepcopy(raw)
        final=index==len(sequence)-1
        main=o['main']
        rows=sorted(o['rows'],key=lambda v:v['sku'])
        assert [int(Decimal(r['quantity'])) for r in rows]==[600,400]
        status='已完成' if final else '待收货' if values==(0,0) else '部分入库'
        for row,q in zip(rows,values):
            row.update(status=status,receivedQuantity=str(q) if q is not None else None,
                       receivedAmount=f'{q*5:.2f}' if q is not None else None)
        q=sum(values) if None not in values else None
        main.update(status=status,receivedQuantity=str(q) if q is not None else None,
                    receivedAmount=f'{q*5:.2f}' if q is not None else None)
        stamped=f'2026-12-15T{index+1:02d}:00:00Z'
        folder=Path(manifest['file']).parent/str(index)
        folder.mkdir(exist_ok=True)
        files=[]
        for kind,lines in (('D16',[main]),('D17',rows)):
            path=folder/(kind+'.xlsx')
            book=openpyxl.Workbook()
            book.active.append(list(lines[0]))
            for line in lines:
                book.active.append(list(line.values()))
            book.save(path)
            book.close()
            files.append(dict(source=kind,file=str(path),sha256=file_hash(path)))
        run=key+'-'+str(index)
        o.update(main=main,rows=rows,files=files,terminal=final,eligible=final,
                 observedAt=stamped,runId=run,
                 issues=[dict(code='RECEIPT_NUMBER_UNKNOWN',message='原件数量未知')] if q is None else [])
        proof=source/(run+'.json')
        atomic_json(proof,o)
        item=copy.deepcopy(receipt)
        item.update(manifest=dict(file=str(proof),sha256=file_hash(proof)),
                    state='READY' if final else 'IDLE',
                    sequence=index+1,terminal=final,terminalKind='COMPLETED' if final else None,
                    summary=dict(status=status,runId=run,observedAt=stamped,receivedQuantity=main['receivedQuantity'],
                                 receivedAmount=main['receivedAmount']))
        variants.append(item)
    ax.variants[key]=variants
    receipt.update(manifest=None,summary=None,state='IDLE',terminal=False,terminalKind=None,sequence=0)


def intercept(w,key):
    a=w.ax
    r=copy.deepcopy(a.variants[key][a.index])
    if w.scenario=='receipt-retry' and a.index==1 and r['basis']['warehouse']=='河北仓':
        # Nothing new could be stored by the component. Only the host schedule
        # knows why it was unable to refresh the previous valid snapshot.
        from aoxiang_client import ComponentError
        raise ComponentError('BROWSER_DISCONNECTED','收货查询前断线，稍后沿原采购继续')
    a.state['receipts'][key]=r
    a.persist()
    a.calls.append(['receipt.start',key])
    return r


def next_sample(w,index):
    ax=w.ax
    ax.index=index
    if index:
        w.advanced+=7205 if w.scenario=='receipt-retry' and index==2 else 3605
        w.log(f'隔离观察推进至第 {index+1} 轮 · 计划时钟偏移 {w.advanced}')
    def ready():
        rows=w.manager.store.schedules()
        if w.scenario=='receipt-retry' and index==1:
            if w.idle() and len(rows)==w.n and all((r.get('last_error') or {}).get('code')=='BROWSER_DISCONNECTED'
                                               for r in rows):
                return rows
            return
        if w.idle() and len(rows)==w.n and all(r.get('sequence')==index+1 for r in ax.state['receipts'].values()):
            return rows
    rows=w.wait(ready,'本轮两仓收货记录已返回',30)
    w.pump(300)
    w.result.setdefault('receiving_rounds',[]).append([dict(id=r['id'],po=r['order_id'],last=r.get('last_state'),
        error=r.get('last_error'),enabled=r['enabled'],next=r.get('next_at')) for r in rows])


def open_list(w):
    w.press(w.desk.nav['receipt'])
    page=w.desk.pages['receipt']
    w.wait(lambda:page.table.isEnabled() and page.records,'收货核对列表展示',12)
    return page


def table(page):
    t=page.table
    headers=[t.horizontalHeaderItem(i).text() for i in range(t.columnCount())]
    return [{name:t.item(i,k).text() if t.item(i,k) else None for k,name in enumerate(headers)}
             for i in range(t.rowCount())]


def refresh(w,page,phase):
    w.press(page.layout_bridge.buttons['查询'])
    w.wait(lambda:page.table.isEnabled(),'查询本机收货明细',12)
    w.pump(250)
    w.shot(w.win,phase)
    data=table(page)
    w.log(str(data)[:1500])
    w.result.setdefault('receiving',[]).append(dict(round=phase,rows=data))
    return {r['仓']:r for r in data}


def inspect(w):
    next_sample(w,0)
    if w.scenario=='receipt-history':
        historical_variants(w)
    page=open_list(w)
    actual=refresh(w,page,'第一轮收货')
    t,groups=page.table,page.layout_bridge.groups
    fields={t.horizontalHeaderItem(i).text():t.columnViewportPosition(i)+t.columnWidth(i)
            for i in range(t.columnCount()) if not t.isColumnHidden(i)}
    w.mark('收货进度首屏可见且快捷分组无需横滚',
           groups.horizontalScrollBar().maximum()==0 and
           all(0<fields.get(f,0)<=t.viewport().width() for f in ('仓','收货进度','收货状态')),
           columns=fields,viewport=t.viewport().width(),filters=groups.viewport().width(),
           scroll=groups.horizontalScrollBar().maximum())
    w.mark('已关联采购独立显示千件',len(actual)==2 and all(r['采购数量']=='1000' for r in actual.values()),rows=actual)
    inventory(w,page,0,actual)
    for idx in range(1,len(next(iter(w.ax.variants.values())))-1):
        next_sample(w,idx)
        actual=refresh(w,page,'收货阶段'+str(idx+1))
        inventory(w,page,idx,actual)
    w.ax.index+=1
    w.advanced+=3605


def group(w,page,key,n):
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt
    from fulfillment_data import GROUPS
    groups=page.layout_bridge.groups
    idx=next(i for i,(name,_) in enumerate(GROUPS['receipt']) if name==key)
    item=groups.item(idx)
    groups.scrollToItem(item)
    pt=groups.visualItemRect(item).center()
    assert groups.itemAt(pt)==item
    QTest.mouseClick(groups.viewport(),Qt.LeftButton,pos=pt)
    w.pump(100)
    w.wait(lambda:page.table.isEnabled() and page.layout_bridge.group_key()==key,'筛选'+item.text(),10)
    w.pump(120)
    w.shot(w.win,'筛选'+key)
    w.mark('收货分组 '+key,len(page.records)==n and page.count==n,shown=item.text(),expected=n,
           rows=table(page))


def watch(w,dialog):
    from daily_continuity_smoke import visible
    from PySide6.QtWidgets import QTableView
    if dialog.windowTitle().startswith('逐款入库进度'):
        w.shot(dialog,'逐款进度')
        model=dialog.findChild(QTableView).model()
        data=[[model.index(i,j).data() for j in range(model.columnCount())] for i in range(model.rowCount())]
        if w.scenario=='correct-bound':
            from PySide6.QtWidgets import QLabel
            notice=' '.join(label.text() for label in dialog.findChildren(QLabel) if label.isVisible())
            w.mark('原采购明细明确保留真实进度及付款待核提示',
                   len(data)==1 and Decimal(str(data[0][3]))==Decimal(str(data[0][4]))==17 and
                   '付款待核' in notice and '实付差额' in notice and '河北仓' in notice,rows=data,note=notice[:260])
        else:
            w.mark('逐款明细合计与列表相同',len(data)==2 and sum(Decimal(str(v[3])) for v in data)==1000
                   and sum(Decimal(str(v[4])) for v in data)==600 and sum(Decimal(str(v[5])) for v in data)==-400,
                   rows=data)
        from PySide6.QtWidgets import QPushButton
        w.press(next(b for b in dialog.findChildren(QPushButton)
                     if b.isVisible() and (b.toolTip()=='关闭' or b.text()=='关闭')))
    else:
        w.shot(dialog,'筛选后导出范围')
        w.press(visible(dialog,'选择保存位置并导出'))


def export(w,page,round_name,expected):
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt,QTimer
    from daily_continuity_smoke import visible
    from unittest.mock import patch
    import export_locations
    target=w.root/('收货进度-'+round_name+'.xlsx')
    btn=visible(page,'导出')
    assert btn
    def select():
        menu=btn.menu()
        try:
            action=next(a for a in menu.actions() if a.text()=='导出收货进度')
            pt=menu.actionGeometry(action).center()
            assert menu.actionAt(pt) is action
            QTest.mouseClick(menu,Qt.LeftButton,pos=pt)
        except Exception as exc:
            w.modal_error=repr(exc)
            menu.close()
    with patch.object(export_locations,'save_file',return_value=(str(target),'Excel')):
        QTimer.singleShot(120,select)
        QTest.mouseClick(btn,Qt.LeftButton)
        w.wait(lambda:target.exists() and w.idle(),'收货进度导出并完成保存',15)
    book=openpyxl.load_workbook(target,read_only=True,data_only=True)
    try:
        it=book['收货进度'].values
        names=next(it)
        data=[dict(zip(names,r)) for r in it]
    finally:
        book.close()
    w.mark('进度 Excel、筛选和列表一致 '+round_name,len(data)==len(expected) and
           all(correct(r,expected[r['仓']]) for r in data),rows=data,path=str(target))
    if round_name=='更正待核':
        w.mark('更正待核仅导出所选范围，原采购未提前登记',
               len(data)==1 and data[0]['仓']=='河北仓' and '付款待核' in data[0]['收货状态']
               and '实付差额' in data[0]['风险及待核'] and data[0]['正式实收']=='未归档',rows=data)
    if round_name=='断线':
        w.mark('两种断线提示与原观察时间一并导出',all('滞后' in r['收货状态'] and '断' in r['风险及待核']
                and r['最近同步时间'] for r in data),rows=data)


def correct(row,expected):
    keys=('已入库数量','平台入库金额','收货进度','待入库数量','最终少收数量')
    def tidy(v):
        return str(v).replace(',','').removesuffix('.00')
    return tuple(tidy(row[k]) for k in keys)==tuple(map(str,expected))


def facts(w):
    import hashlib
    with closing(sqlite3.connect(w.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        values={}
        for table_name in ('lifecycle_versions','normal_orders','jst_generations','jst_reservations'):
            if db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(table_name,)).fetchone():
                rows=db.execute('SELECT * FROM '+table_name).fetchall()
                values[table_name]=[len(rows),hashlib.sha256(repr(rows).encode()).hexdigest()]
    values['po']={key:[v['binding'],v['taskId'],v['basis'],v['intent']['rows']] for key,v in w.ax.state['records'].items()}
    return values


def inventory(w,page,idx,actual):
    start=len(w.result['platform_times'])
    snap=facts(w)
    base=w.result.setdefault('unchanged',snap)
    w.mark('观察期间付款、签发、分配、采购未变且未归档 '+str(idx+1),base==snap and
           not w.stage_count('receipt') and not w.ax.state['acknowledged'],digest=snap)
    if w.scenario=='receipt-ux':
        expected=[(0,0,'0%',1000,'—'),(600,3000,'60%',400,'—'),(800,4000,'80%',200,'—')][idx]
        w.mark('按原采购取本轮最新入库数量 '+str(idx+1),len(actual)==2 and all(
               correct(row,expected) for row in actual.values()),expected=expected,rows=actual)
        group(w,page,'missing' if idx==0 else 'partial',2)
        if idx==1:
            w.press(page.layout_bridge.detail.receipt_diff_btn)
            export(w,page,'部分',dict.fromkeys(actual,expected))
            stats=page.layout_bridge.report['fulfillment']['receiving']
            w.mark('两仓汇总不重复',Decimal(stats['rate'])==60 and stats['known']==2 and stats['closed']==0,stats=stats)
        group(w,page,'all',2)
    if w.scenario=='receipt-retry':
        expected=(800,4000,'80%',200,'—') if idx==2 else (600,3000,'60%',400,'—')
        fields=['收货状态','资料提示','最近同步时间']
        w.mark('断线保留或恢复 '+str(idx+1),len(actual)==2 and all(correct(row,expected) for row in actual.values())
               and all(('滞后' in row['收货状态'])==(idx==1) for row in actual.values()),
               expected=expected,shown=[[r[k] for k in fields] for r in actual.values()])
        if idx==1:
            before=w.result['receiving'][0]['rows']
            assert set(r['最近同步时间'] for r in before)==set(r['最近同步时间'] for r in actual.values())
            group(w,page,'receipt_review',2)
            export(w,page,'断线',dict.fromkeys(actual,expected))
            group(w,page,'all',2)
    if w.scenario=='receipt-history':
        w.mark('旧采购已取消、作废、替换和不同签发版本不计进新单',len(actual)==2
               and all(row['翱象采购单号'].startswith('PO-EXE-') and correct(row,(600,3000,'60%',400,'—'))
                       and row['收货状态']=='部分入库·未最终结算' for row in actual.values()),
               rows=actual,legacy=w.result['receipt_history'])
    if w.scenario=='receipt-gaps':
        w.mark('未知和缺项不按零计算',actual['河北仓']['已入库数量']=='2 款待核' and
               actual['山东仓']['已入库数量']=='已知 100 · 1 款待核' and
               all(v['收货进度']=='待核' and v['待入库数量']=='待核' for v in actual.values()),rows=actual)
    w.mark('打开、查看明细和分组未重复查平台 '+str(idx+1),start==len(w.result['platform_times']),
           new_calls=w.result['platform_times'][start:])


def check_final(w):
    page=w.desk.pages['receipt']
    group(w,page,'all',2)
    actual=refresh(w,page,'本轮最终入库')
    complete=(1000,5000,'100%',0,0)
    if w.scenario=='receipt-ux':
        expected={'河北仓':(950,4750,'95%',0,50),'山东仓':complete}
        group(w,page,'received_short',1)
        group(w,page,'received_all',1)
        group(w,page,'all',2)
        export(w,page,'完成',expected)
    elif w.scenario=='receipt-retry':
        expected={'河北仓':(1100,5500,'110%',0,50),'山东仓':complete}
        group(w,page,'received_extra',1)
        group(w,page,'received_short',1)
    else:
        expected=dict.fromkeys(actual,complete)
    w.mark('最终按商品单独核定少收',len(actual)==2 and all(correct(row,expected[wh]) for wh,row in actual.items()),
           expected=expected,rows=actual)
    if w.scenario=='receipt-history':
        archived_conflicts(w,page)


def archived_conflicts(w,page):
    """Replace synthetic component responses temporarily. Never touch the host's receipt."""
    assert w.spec['synthetic'] and not w.spec['live_platform'] and (w.root/'synthetic.json').is_file()
    assert w.ax.ledger.resolve().is_relative_to(w.root.resolve())
    original=facts(w)
    calls=len(w.result['platform_times'])
    variants={}
    def check(name):
        w.press(page.layout_bridge.buttons['查询'])
        w.wait(lambda:page.table.isEnabled(),'读取本地采购关联',12)
        w.pump(250)
        w.shot(w.win,name)
        actual={r['仓']:r for r in table(page)}
        variants[name]=actual
        return actual
    with closing(sqlite3.connect(w.ax.ledger)) as db:
        saved={}
        for key,r in w.ax.state['records'].items():
            assert r['basis']['store'].startswith('QA87')
            raw=db.execute('SELECT state,payload FROM purchase_creates WHERE id=?',(key,)).fetchone()
            rec=db.execute('SELECT payload FROM purchase_receipts WHERE id=?',(key,)).fetchone()[0]
            saved[key]=(*raw,rec)
        try:
            for n,name in enumerate(('已归档后版本冲突与采购取消','已归档后单位待核与原单替换')):
                with db:
                    for key,(state,payload,receipt) in saved.items():
                        p=json.loads(payload)
                        record=json.loads(receipt)
                        if p['intent']['basis']['warehouse']=='河北仓':
                            if n==0:
                                p['intent']['basis']['executionEpoch']=90909
                            else:
                                p['binding']['unitDifferences']=[{'sku':p['intent']['rows'][0]['sku']}]
                        elif n==0:
                            record['summary']['status']='已取消'
                        else:
                            state=p['state']='SUPERSEDED'
                        db.execute('UPDATE purchase_creates SET state=?,payload=? WHERE id=?',(state,json.dumps(p),key))
                        db.execute('UPDATE purchase_receipts SET payload=? WHERE id=?',(json.dumps(record),key))
                rows=check(name)
                w.mark(name+'不能用历史正式实收填当前进度',len(rows)==2 and
                       ('版本待核','单位待核')[n] in rows['河北仓']['收货状态'] and
                       '原采购已失效' in rows['山东仓']['收货状态'] and all(
                           row['收货进度']=='待核' and row['已入库数量']=='待核' and row['最终少收数量']=='—'
                           for row in rows.values()) and facts(w)==original,rows=rows)
        finally:
            with db:
                for key,(state,payload,receipt) in saved.items():
                    db.execute('UPDATE purchase_creates SET state=?,payload=? WHERE id=?',(state,payload,key))
                    db.execute('UPDATE purchase_receipts SET payload=? WHERE id=?',(receipt,key))
    after=check('还原隔离采购关联后')
    w.mark('历史正式结果保留，普通刷新不查平台',len(after)==2 and
           all(correct(row,(1000,5000,'100%',0,0)) for row in after.values())
           and facts(w)==original and calls==len(w.result['platform_times']),rows=after,changes=variants)


def opening_group(w,qty):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from fulfillment_data import GROUPS
    parent=w.win
    parent.resize(1710,900)
    QTest.mouseClick(parent.navigation.buttons['tracking'],Qt.LeftButton)
    w.wait(lambda:parent.fulfillment.isVisible())
    desk=parent.fulfillment
    QTest.mouseClick(desk.nav['receipt'],Qt.LeftButton)
    page=desk.pages['receipt']
    w.wait(lambda:page.table.isEnabled())
    w.log_action('订单跟踪 / 收货核对 / 新店开业')
    page.order_kind.setCurrentIndex(page.order_kind.findData('opening'))
    w.wait(lambda:page.table.isEnabled())
    groups=page.layout_bridge.groups
    idx=next(i for i,(name,_) in enumerate(GROUPS['receipt']) if name=='all')
    item=groups.item(idx)
    groups.scrollToItem(item)
    QTest.mouseClick(groups.viewport(),Qt.LeftButton,pos=groups.visualItemRect(item).center())
    w.wait(lambda:page.table.isEnabled() and page.layout_bridge.group_key()=='all')
    QTest.qWait(500)
    w.snap(parent,'同一采购分包明细')
    rows=table(page)
    (w.root/'合并采购进度.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),'utf8')
    w.log_action('合并原采购可见 '+str(len(rows))+' 张仓单')
    assert len(rows)==4 and sorted(Decimal(r['采购数量']) for r in rows)==[5,45,800,800],str(rows)[:1000]
    assert sum(Decimal(r['已入库数量']) for r in rows)==qty
    assert sum(Decimal(r['平台入库金额'].replace(',','')) for r in rows)==2*qty
    assert sum(Decimal(r['最终少收数量']) for r in rows)==1650-qty


def historical_variants(w):
    """Seed only the isolated component ledger; never alter the live UI selection."""
    import json
    saved=[]
    ax=w.ax
    assert (w.root/'synthetic.json').is_file() and w.spec['synthetic'] and not w.spec['live_platform']
    with closing(sqlite3.connect(ax.ledger)) as db,db:
        for key,current in ax.state['records'].items():
            assert current['basis']['store'].startswith('QA87')
            for idx,(state,status,rstate) in enumerate((('SUPERSEDED','部分入库','IDLE'),('BOUND','已取消','IDLE'),
                                                        ('BOUND','已作废','VOIDED'),('BOUND','部分入库','IDLE'))):
                task=f'{key}-old-{idx}'
                po=f'OLD{idx}-'+current['binding']['orderId']
                purchase=copy.deepcopy(current)
                if idx==3:
                    purchase['intent']['basis']['revision']+=10
                    purchase['intent']['basis']['signedDigest']='0'*64
                purchase['intent']['id']=task
                purchase['intent']['rows'][0]['quantity']='700'
                purchase['intent']['totalQuantity']='1100'
                purchase.update(id=task,state=state,taskId='old-'+task)
                purchase['binding'].update(orderId=po,status=status)
                rec=copy.deepcopy(ax.state['receipts'][key])
                rec['scope']['orderId']=po
                rec.update(id=task,state=rstate,manifest=None,basis=purchase['intent']['basis'],
                           terminal=rstate=='VOIDED',receiptTrailVersion=1,
                           summary=dict(status=status,receivedQuantity=999 if idx in (0,3) else 0))
                db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)',
                           (task,state,po,json.dumps(purchase,ensure_ascii=False)))
                db.execute('INSERT INTO purchase_receipts VALUES(?,?)',(task,json.dumps(rec,ensure_ascii=False)))
                saved.append(dict(task=task,number=po,status=status,state=state,revision=purchase['intent']['basis']['revision']))
    w.result['receipt_history']=saved
