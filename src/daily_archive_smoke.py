"""Read-only historical projection and exports for a closed, two-order r95 fixture."""
from pathlib import Path
import json,sqlite3
from contextlib import closing
from unittest.mock import patch

from PySide6.QtTest import QTest
from PySide6.QtCore import QTimer,Qt
import openpyxl


def act(d,b):
    d.log_action(b.text())
    assert b.isEnabled() and b.isVisible(),b.text()
    QTest.mouseClick(b,Qt.LeftButton)
    QTest.qWait(80)


def export_compare(d,page,target):
    from daily_continuity_smoke import visible
    from lifecycle_comparison_ui import Scope
    b=visible(page,'导出')
    menu=b.menu()
    def choose():
        try:
            entry=next(a for a in menu.actions() if a.text()=='导出订单级对比')
            d.log_action(entry.text())
            QTimer.singleShot(180,approve)
            QTest.mouseClick(menu,Qt.LeftButton,pos=menu.actionGeometry(entry).center())
        except Exception as e:
            d.errors.append(repr(e))
            menu.close()
    def approve():
        dlg=d.app.activeModalWidget()
        try:
            assert isinstance(dlg,Scope),repr(dlg)
            assert '2 张' in dlg.scope.currentText(),dlg.scope.currentText()
            d.snap(dlg,'导出核对范围')
            act(d,visible(dlg,'选择保存位置并导出'))
        except Exception as e:
            d.errors.append(repr(e))
            if dlg:
                dlg.reject()
    with patch('export_locations.save_file',return_value=(str(target),'Excel')):
        QTimer.singleShot(150,choose)
        act(d,b)
        d.wait(lambda:target.is_file() and not any(i.worker for i in d.win.production_tasks.items))


def grid(model):
    return [[model.data(model.index(i,j)) for j in range(model.columnCount())] for i in range(model.rowCount())]


def book(path):
    x=openpyxl.load_workbook(path,read_only=True,data_only=True)
    try:
        return {t.title:list(t.values)[:12] for t in x}
    finally:
        x.close()


def facts(d):
    path=d.win.work_repository.path
    result={}
    for name,db,tables in [
        ('host',path,['normal_orders','lifecycle_versions','lifecycle_events','jst_auto_orders','jst_events',
                      'warehouse_actions','warehouse_action_receipts','warehouse_stage_heads','purchase_dispatch_guards']),
        ('ax',path.parent/'aoxiang/component-state/state.sqlite',['purchase_creates','purchase_receipts']),
        ('jobs',path.parent/'aoxiang/workflows.sqlite3',[])]:
        with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as cx:
            import hashlib
            names=[r[0] for r in cx.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
            for k in tables or names:
                if k not in names:continue
                records=cx.execute('select * from "'+k.replace('"','""')+'"').fetchall()
                result[name+'-'+k]=[len(records),hashlib.sha256(repr(sorted(records,key=repr)).encode()).hexdigest()]
    return result


def historical(d):
    from receipt_progress_smoke import table
    win=d.win
    root=d.root
    data=json.loads((root/'fixture.json').read_text('utf8'))
    assert data.get('origin')=='r95b1-258f49a5-source' and data.get('live_platform') is False
    assert win.aoxiang_workflows.stopping and win.jst_generator.stopped
    with closing(sqlite3.connect(win.work_repository.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        assert set(db.execute('SELECT DISTINCT store FROM normal_orders'))=={('T',)}
        assert [list(v) for v in db.execute('select stage, warehouse, version, digest from lifecycle_versions order by 1,2,3')]==data['versions']
    before=facts(d)
    act(d,win.navigation.buttons['tracking'])
    desk=win.fulfillment
    act(d,desk.nav['payment'])
    page=desk.pages['payment']
    d.wait(lambda:page.table.isEnabled() and page.layout_bridge.groups.count()>0)
    box=page.layout_bridge.groups
    n=next(i for i in range(box.count()) if box.item(i).text().startswith('本环节全部'))
    pt=box.item(n)
    box.scrollToItem(pt)
    QTest.qWait(100)
    d.log_action(pt.text())
    QTest.mouseClick(box.viewport(),Qt.LeftButton,pos=box.visualItemRect(pt).center())
    d.wait(lambda:page.table.isEnabled() and box.currentRow()==n)
    QTest.qWait(350)
    d.snap(win,'旧版付款与采购')
    rows=table(page)
    d.log_action(str(rows))
    d.measure['list']=rows
    d.log_action(str([(p.get('warehouse'),p.get('payment_state'),p.get('note')) for p in page.records])[:500])
    export_compare(d,page,root/'订单对比.xlsx')
    d.measure['comparison']=book(root/'订单对比.xlsx')
    tab=win.tracking_tabs.tabBar()
    w=win.analytics
    i=win.tracking_tabs.indexOf(w)
    d.log_action('订单跟踪 → 经营分析')
    QTest.mouseClick(tab,Qt.LeftButton,pos=tab.tabRect(i).center())
    d.wait(lambda:w.query_btn.isVisible() and w.query_btn.isEnabled())
    stamp=data['heads'][0]['number'].split('-')[1]
    day=f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}'
    for v in (w.start,w.end):
        v.selectAll()
        QTest.keyClicks(v,day)
    act(d,w.query_btn)
    d.wait(lambda:w.report is not None and w.export_btn.isEnabled())
    d.log_action(w.note.text())
    i=w.tabs.tabBar()
    QTest.mouseClick(i,Qt.LeftButton,pos=i.tabRect(2).center())
    QTest.qWait(300)
    d.snap(win,'经营分析与原单')
    d.measure['orders']=[w.models['order'].headers,*grid(w.models['order'])]
    for kind in ('analysis','analysis_detail'):
        w.export_kind.setCurrentIndex(w.export_kind.findData(kind))
        path=root/(kind+'.xlsx')
        with patch('export_locations.save_file',return_value=(str(path),'Excel')):
            act(d,w.export_btn)
            d.wait(lambda:not w.worker)
            d.log_action(w.note.text())
            assert w.export_btn.isEnabled() and path.is_file(),(kind,w.note.text(),w.note.toolTip())
        d.measure[kind]=book(path)
    d.log_action('准入待核 → 两仓原始实际数量和金额')
    QTest.mouseClick(i,Qt.LeftButton,pos=i.tabRect(4).center())
    d.wait(lambda:w.models['pending'].rowCount()==4 and not w.worker)
    QTest.qWait(200)
    pending=w.tables['pending']
    model=w.models['pending']
    d.measure['skus']=[model.headers,*grid(model)]
    index=model.headers.index('确认实付数量')
    pending.scrollTo(model.index(0,index))
    d.snap(win,'历史四行经营明细')
    d.measure=json.loads(json.dumps(d.measure,default=str))
    after=facts(d)
    d.measure.update(before=before,after=after)
    assert before==after,(before,after)
    assert len(rows)==2,rows
    for r in rows:
        assert r['付款状态']==data['expected'][r['仓']],r
        assert r['原单金额']=='未留存' and r['采购状态']=='已关联',r
        good=r['仓']=='河北仓'
        assert r['实付金额']==('34.00' if good else '—'),r
        assert r['待核']==('—' if good else '待核'),r
        assert r['下一步']==('核对收货' if good else '核对付款凭据'),r
    check=d.measure['comparison']
    for key in ('订单级对比','实际付款金额'):
        for line in check[key][1:]:
            entry=dict(zip(check[key][0],line))
            good=entry['仓']=='河北仓'
            assert entry['付款核对状态']==data['expected'][entry['仓']],entry
            if key=='订单级对比':
                assert entry['确认实付合计（元）']==(34 if good else None),entry
                assert entry['聚水潭原单金额（元）']=='未留存',entry
                assert '待导入' not in (entry['资料提示'] or ''),entry
            else:
                assert entry['来源单行金额合计（含待核）']==34,entry
                assert entry['已知实际付款金额']==(34 if good else None),entry
    assert before['ax-purchase_creates'][0]==2
    grid_rows=d.measure['skus']
    detail=d.measure['analysis_detail']['SKU完整明细']
    sheet={(v[0],v[2]):dict(zip(detail[6],v)) for v in detail[7:]}
    assert len(sheet)==len(grid_rows)-1==4
    for v in grid_rows[1:]:
        x=dict(zip(grid_rows[0],v))
        code=x['商品编码']
        y=sheet[(x['补货单号'],code)]
        good=x['供货仓']=='河北仓'
        q=(17 if code=='00000' else 0) if good else None
        amount=2*q if good else None
        for key,item in (('确认实付数量',q),('实付商品金额',amount)):
            assert y[key]==item,(key,y[key],item)
            column='付款实际行金额' if key=='实付商品金额' else key
            assert x[column]==('未确认' if item is None else str(item)),(column,x[column],item)
        assert x['聚水潭实际商品金额']==y['聚水潭实际商品金额']=='未留存'
        assert x['实付差异']==(y['实付差异'] or '')
        if good:
            assert ('减少' if code=='00000' else '缺行') in x['实付差异'],x
        assert x['有效分配数量']==x['实际下单数量']==str(y['实际下单量'])==str(y['实际分配量'])
        assert x['正式实收入库额']=='未确认' and y['正式实收入库额'] is None
    return dict(count=len(rows),expected=data['expected'])
