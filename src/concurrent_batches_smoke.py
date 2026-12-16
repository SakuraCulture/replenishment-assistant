"""Keep the first allocation sealed while a second store is being handled."""
from contextlib import closing
import json
import sqlite3
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest


def retained(w):
    from allocation_scope_smoke import replace_operations
    def read():
        with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('BEGIN')
            rows=[json.loads(payload) for payload, in db.execute('SELECT payload FROM jst_generations ORDER BY rowid')]
            holds=[]
            for gid,header in db.execute('SELECT gid,payload FROM jst_headers'):
                item=json.loads(header)
                if item.get('hold_token'):
                    holds.append((gid,item['hold_token'],item['hold_reason']))
            counts=dict((gid,qty) for gid,qty in db.execute('select gid,quantity from jst_reservations'))
            proofs=list(map(list,db.execute('select online,stage,gid from jst_auto_orders')))
            return rows,holds,counts,proofs
    def ready():
        return w.idle() and w.bridge.next_scope.isEnabled() and '核对并下单' in w.bridge.next_scope.text()
    w.jst.stock={'河北仓':17,'山东仓':32}
    first,second=list(w.store_files.values())
    w.selection=first
    w.feedback(len(first))
    w.wait(ready,'第一批已分配并完成预览',50)
    a,holds,orig,refs=read()
    assert len(a)==2 and not holds and len(refs)==2
    hb,=[r for r in a if r['head']['warehouse']=='河北仓']
    assert hb['head']['store']=='QA87001'
    w.shot(w.win,'首批原库存分配')
    replace_operations(w,hb['head'],'return')
    old,holds,before,old_refs=read()
    assert old==a and len(holds)==1 and holds[0][0]==hb['gid'] and orig==before
    w.selection=second
    w.feedback(len(second),second=True)
    w.wait(ready,'第二批按剩余库存准备，第一批待交接',50)
    w.shot(w.win,'后批不超占')
    actual,kept,after,current=read()
    last=actual[-1]
    item,=last['rows']
    w.mark('首批河北12件保持待交接，第二批库存17扣12只可配5，山东仍15',
           actual[:2]==a and len(actual)==len(after)==3 and kept==holds
           and all(after[g]==q for g,q in before.items()) and after[hb['gid']]=='12'
           and item['quantity']=='5' and item['before']=='5' and item['demand']=='13'
           and item['amount']=='10' and item['after']=='0' and sorted(after.values())==['12','15','5']
           and last['batch_id']!=hb['batch_id'] and last['head']['store']=='QA87002'
           and len({r[0] for r in current})==3 and all(r[1]=='PREVIEWED' for r in current)
           and not w.jst.orders and not w.ax.state['uploads'],before=before,holds=kept,after=after,
           orders=current,plans=[(r['head']['number'],r['gid'],r['batch_id'],r['rows']) for r in actual])


def exercise(w,d,count):
    from daily_safety_smoke import click_at
    grid=d.grid
    def observe():
        return dict(query=d.search.text(),current=grid.currentRow(),scroll=grid.verticalScrollBar().value(),
                    visible=sorted(d.visible),checked=sorted(d.chosen),focus=d.search.hasFocus(),
                    confirmed=d.complete.isChecked(),active=w.app.activeWindow()==d)
    # Edit a separate unpaid batch while the platform is still resolving the first.
    d.search.setFocus()
    QTest.keyClicks(d.search,'QA87')
    w.pump(200)
    grid.setFocus()
    QTest.keyClick(grid,Qt.Key_End,Qt.ControlModifier)
    QTest.keyClick(grid,Qt.Key_Home)
    w.pump(240)
    current=grid.item(grid.currentRow(),0)
    assert grid.verticalScrollBar().maximum()>0 and len(d.chosen)==count
    def toggle():
        index=grid.indexFromItem(current)
        rect=grid.visualRect(index)
        click_at(w,grid.viewport(),QPoint(rect.left()+9,rect.center().y()),'更改第二批勾选')
    toggle()
    d.search.setFocus()
    w.pump(160)
    before=observe()
    assert len(before['checked'])==count-1 and before['scroll']>0 and before['focus'] and not before['confirmed'],before
    w.shot(d,'后批编辑中暂不选末张')
    w.ax.proceed.set()
    w.wait(lambda:len(w.ax.state['acknowledged'])==w.n-count,'前批平台核实并同步完毕',72)
    w.pump(780)
    after=observe()
    w.shot(d,'前批结束后保留末行与筛选')
    w.mark('第一批结束仍保持第二批焦点、勾选、滚动与筛选，未自动确认',
           after==before and d.isVisible() and w.stage_count('payment')==w.n-count,
           before=before,after=after,first=len(w.ax.state['acknowledged']))
    toggle()
    assert len(d.chosen)==count
    d.search.setFocus()
