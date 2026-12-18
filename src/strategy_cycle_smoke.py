"""Windows UI acceptance for the decision loop. Only reached from the isolated strategy smoke."""
from collections import Counter
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from time import perf_counter as clock
import csv
import json

from PySide6.QtCore import QTimer, Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QMessageBox, QLineEdit

from app_defaults import WAREHOUSES
from batch_service import calculate_store
from configuration_home import open_view
from engine import config
from product_strategies_smoke import example, stores
from product_strategy_ui import TAB
from result_semantics import order_quantity
from strategy_job import ADD, ADJUST, TEMP, ARCHIVE, TABLE, load_job, drafts, pair_of, unpack
from warehouse_catalog import revision
from work_repository import read_connection

CLICK=Qt.MouseButton.LeftButton
NONE=Qt.KeyboardModifier.NoModifier


def catalog_sample(wh,day,products):
    data=example(wh,day,len(products))
    for i,x in enumerate(products,1):
        item=data['items'][f'{i:06}']
        item.update({'商品名称':f'样品 {i:03}（{x["unit"]}）','商品单位':x['unit'],'商品条码':f'6900900{i:06}',
                     '基本售价':float(x['sale']),'采购单价':float(x['price']),'出库箱规':x['step'],
                     '标准装箱数量':x['box'],'商品标签':'经营试算','分类':'脱敏样品'})
    data['revision']=revision(data['items'])
    return data


def prepare_inputs(products,names,meta,day):
    # First six sales/stock vectors are de-identified observations. Remaining vectors
    # and the common date, routing, pricing and assortment are a controlled fixture.
    normalized=[]
    for i,(s,display) in enumerate(names.items()):
        for t,x in enumerate(products,1):
            k=f'{t:06}'
            h,week,month,stock,transit=x['sales'][i%6]
            if i>=6:
                stock=max(-2,stock+(i*7+t*3)%23-7)
                transit=transit+(i+3*t)%4
                week+=i%4
                month+=t%11
            wh=x['wh']
            row=dict(A=display,B=s,D=f'样品 {t:03}（{x["unit"]}）',E=k,G=x['unit'],H=h,I=week,J=month,K=stock,
                     L=transit,N=0,O=x['step'],V=float(x['sale']),S='启用',U='快销',AU=wh,AB=.2,AC=.4,AD=.3,
                     _source='资料匹配',AT='无有效拒收记录')
            extra=dict(match='商品编码精确匹配',blocking=[],notes=[],category='快销',warehouse_available=5000,
                       product_tags='经营试算',product_tags_known=True,export_status='正常',export_row=t+1,
                       routing={'assigned':wh},product_revision=meta[wh]['revision'])
            normalized.append((row,extra))
    loaded=dict(normalized=normalized,config=config(),stores=names,hashes={},
                import_audit={'files':[{'verified_stores':{s:{'days':[day]} for s in names}}]})
    settings=dict(warehouses={w:(8,5) for w in WAREHOUSES},exception=True,budget=None)
    return loaded,settings


def trace(root,text):
    with (root/'trace.txt').open('a',encoding='utf8') as file:
        print(f'{clock():.3f}',text,file=file)


class Driver:
    def __init__(self,root,report,modal,check,wait,shot):
        self.root,self.report,self.modal,self.check=root,report,modal,check
        self.spans=report['spans']=[]
        def measured(fn,kind,label):
            def perform(*a,**kw):
                t=clock()
                result=fn(*a,**kw)
                self.measure(t,kind,a[label])
                return result
            return perform
        self.wait=measured(wait,'等待条件',1)
        self.shot=measured(shot,'截图取证',0)
        self.log=report['events']=[]
        self.times=report['timings']={}
        self.started=clock()
        self.ticks=[]
        self.heartbeat=QTimer()
        self.heartbeat.setInterval(50)
        self.heartbeat.timeout.connect(lambda:self.ticks.append(clock()))
        self.heartbeat.start()

    def measure(self,t,kind,name):
        self.spans.append(dict(kind=kind,name=name,start=round(t-self.started,4),end=round(clock()-self.started,4)))

    def event(self,caption,kind='点击',count=1):
        self.log.append(dict(t=round(clock()-self.started,4),name=caption,action=kind,clicks=count))
        trace(self.root,caption)

    def click(self,b,caption=None):
        assert b.isVisible() and b.isEnabled(),(caption or b.text(),'不可操作')
        title=caption or b.text()
        self.event(title)
        t=clock()
        QTest.mouseClick(b,CLICK)
        self.measure(t,'控件响应（含弹窗内操作）',title)

    def typed(self,c,text,caption):
        self.click(c,caption)
        QTest.keyClick(c,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        if text:
            QTest.keyClicks(c,str(text))
        else:
            QTest.keyClick(c,Qt.Key.Key_Backspace)
        self.event(str(text),'键盘',0)
        assert c.text()==str(text),(c.text(),text)

    def tab(self,d,i):
        self.event(d.view.tabText(i))
        QTest.mouseClick(d.view,CLICK,NONE,d.view.tabRect(i).center())
        assert d.view.currentIndex()==i

    def tick(self,table,i):
        idx=table.rows.index(i,0)
        table.scrollTo(idx)
        box=table.visualRect(idx)
        pt=QPoint(box.left()+10,box.center().y())
        self.event('勾选 '+str(table.rows.key_at(i)))
        QTest.mouseClick(table.viewport(),CLICK,NONE,pt)
        assert idx.data(Qt.ItemDataRole.CheckStateRole)==Qt.CheckState.Checked, (idx.row(),table.rows.key_at(i))

    def header(self,table,label):
        header=table.horizontalHeader()
        k=table.rows.headers.index(label)
        table.scrollTo(table.rows.index(0,k))
        point=QPoint(header.sectionViewportPosition(k)+header.sectionSize(k)//2,header.height()//2)
        self.event('按'+label+'排序')
        QTest.mouseClick(header.viewport(),CLICK,NONE,point)
        assert table.last==k

    def double(self,table,i,col,caption):
        point=table.visualRect(table.rows.index(i,col)).center()
        assert table.viewport().rect().contains(point),(point,table.viewport().rect())
        self.event(caption,'双击',2)
        QTest.mouseClick(table.viewport(),CLICK,NONE,point)
        QTest.mouseDClick(table.viewport(),CLICK,NONE,point)

    def direct(self,table,i,col,value):
        table.scrollTo(table.rows.index(i,col))
        trace(self.root,'编辑前 · 活动窗口 '+str(table.isActiveWindow())+' · 焦点 '+type(QApplication.focusWidget()).__name__)
        self.double(table,i,col,'直接修改'+table.rows.headers[col])
        focus=QApplication.focusWidget()
        trace(self.root,'双击后 · 活动窗口 '+str(table.isActiveWindow())+' · 焦点 '+type(focus).__name__)
        assert isinstance(focus,QLineEdit) and table.isAncestorOf(focus),str(focus)
        QTest.keyClick(focus,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        QTest.keyClicks(focus,str(value))
        QTest.keyClick(focus,Qt.Key.Key_Return)
        self.event('键入 '+str(value)+' 回车','键盘',0)

    def ready(self,d,label,timeout=360):
        t=clock()
        self.wait(lambda:bool(d.review) or d.fin.original.startswith('计算失败'),label,timeout)
        self.times[label]=round(clock()-t,4)
        self.event(label,'测算就绪',0)
        if not d.review:
            raise AssertionError(d.note.original)
        return d.review

    def exact(self,d,label):
        r=self.ready(d,label+' · 库存')
        if r['phase']!='exact':
            self.click(d.measure)
            self.wait(lambda:d.review and d.review['phase']=='exact' and not d.trial_active,label,480)
        return d.review

    def enter(self,w,caption):
        button=next((b for b in w.findChildren(QPushButton) if b.isVisible() and b.text()==caption),None)
        assert button is not None, (caption, [b.text() for b in w.findChildren(QPushButton) if b.isVisible()][:30])
        self.click(button)

    def choose_all(self,d,total,count):
        def select(x):
            self.click(x.picker.all_matches)
            self.enter(x,'确认选择')
        self.modal(lambda:self.click(d.store_btn),'选择门店',select)
        self.wait(lambda:not d.resolving and len(d.j.stores)==total,'所选门店已接入')
        def products(x):
            self.wait(lambda:not x.browser.query_pending and len(x.browser.keys)==count,'商品目录已就绪')
            self.enter(x,'勾选筛选')
            self.click(x.choose)
        self.modal(lambda:self.click(d.product_btn),'sharedProductPicker',products)
        self.wait(lambda:not d.resolving and len(d.j.active)==total*count,'选品后完整范围',70)
        self.check(len(d.j.rows)==total*count,f'治理范围 {total} 店 × {count} 款')

    def all_written(self,d):
        self.wait(lambda:d.autosave.written==d.autosave.generation and bool(d.j.disk) or d.autosave.failed,
                  '最后一次自动保存已落库',45)
        assert not d.autosave.failed,d.autosave.failed

    def finish(self):
        self.heartbeat.stop()
        gaps=sorted(round((b-a)*1000,2) for a,b in zip(self.ticks,self.ticks[1:]))
        self.report['heartbeat']={'samples':len(gaps),'interval_ms':50,'maximum_ms':max(gaps,default=None),
                                    'p95_ms':gaps[int(.95*len(gaps))] if gaps else None}
        trace_path=self.root/'heartbeat.csv'
        if trace_path.exists():
            trace_path=self.root/(self.report['mode']+'-heartbeat.csv')
        with trace_path.open('x',encoding='utf-8-sig',newline='') as file:
            out=csv.writer(file)
            out.writerow(('相对秒','前台定时器间隔毫秒'))
            out.writerows((round(b-self.started,4),round((b-a)*1000,3)) for a,b in zip(self.ticks,self.ticks[1:]))
        self.report['clicks']=sum(e['clicks'] for e in self.log)
        self.report['elapsed_seconds']=round(clock()-self.started,4)


def plain(data):
    return json.loads(json.dumps(data,default=str,ensure_ascii=False))


def cycle(ui,win,m,repo,day,products,full):
    shops,items=(40,500) if full else (4,24)
    total=shops*items
    expected={(f'QA{i:02}',f'{j:06}'):24 for i in range(1,shops+1) for j in range(1,items+1)}
    series=ui.report['trials']=[]
    audit=[]
    jobs=set()

    def compare(d,r,stage):
        started=clock()
        ui.check(set(r['details'])==expected.keys() and len(d.j.active)==total,stage+' 全局范围保持')
        actual={pair_of(d.j.row(n)):int(d.j.row(n)['minimum']) for n in d.j.active}
        assert actual==expected,[(p,v,actual.get(p)) for p,v in expected.items() if actual.get(p)!=v][:8]
        a=r['summary']
        assert not r['issues'] and not r['model_errors'],(list(r['issues'].items())[:5],list(r['model_errors'].items())[:2])
        assert a['cost_known']==total,(a,list(Counter(f['pending'] for f in r['details'].values()).items())[:6])
        spend=Decimal(0)
        reduced=Decimal(0)
        for (s,k),row in r['details'].items():
            x=products[int(k)-1]
            assert row['price']==Decimal(str(x['price'])),(s,k,row.get('price'),x['price'])
            assert row['wh']==x['wh'] and row['new'][0]==expected[s,k]
            delta=row['proposed']-row['original']
            change=(delta*Decimal(x['price'])).quantize(Decimal('.01'))
            assert change==row['net'] and max(change,0)==row['cost'] and max(-change,0)==row['saving']
            spend+=max(change,0)
            reduced+=max(-change,0)
        assert a['cost']==spend and a['saving']==reduced and spend>0
        for key in ('cost','net','saving','increase','decrease','gap_cost','gap','target'):
            for axis in ('stores','skus'):
                assert sum(x[key] for x in r[axis].values())==a[key],(stage,key,axis)
        ui.check(len(jobs)==1 and d.j.uid in jobs,stage+' 原作业、店汇总、商品汇总和明细逐项相符')
        series.append(dict(stage=stage,uid=d.j.uid,revision=d.j.rev,token=r['token'],summary=plain(a),
                           stores=plain(r['stores']),skus=plain(r['skus'])))
        trace(ui.root,f"{stage} {a['cost']}")
        ui.measure(started,'验收对账',stage)

    def select_combo(combo,i,caption):
        ui.click(combo,'打开选择 · '+caption)
        view=combo.view()
        assert view.isVisible(),caption
        QTest.keyClick(view,Qt.Key.Key_Home)
        for _ in range(i):
            QTest.keyClick(view,Qt.Key.Key_Down)
        QTest.keyClick(view,Qt.Key.Key_Return)
        ui.event(caption,'键盘选择',0)
        assert not view.isVisible() and combo.currentIndex()==i

    def local(d,axis,n,qty):
        key=d.drill[1]
        ui.check(len(d.filtered)==(items if axis==0 else shops),('门店' if axis==0 else '商品')+'下钻，仅包含原范围')
        select_combo(d.focus_filter,1,'筛选预计增购')
        ui.header(d.table,'预计增购金额')
        picked=d.table.rows.identities[:n]
        for i in range(len(picked)):
            ui.tick(d.table,i)
        assert len(picked)==n
        for line in picked:
            pair=pair_of(d.j.row(line))
            assert pair[axis]==key
            audit.append([*pair,expected[pair],qty])
            expected[pair]=qty
        ui.typed(d.lo,str(qty),'输入降低后的下限')
        ui.wait(lambda:'覆盖已有设置' in d.guide.original,'局部批量范围、字段和覆盖提示已展示')
        ui.click(d.apply)
        r=ui.exact(d,'门店局部重算' if not axis else '跨店局部重算')
        ui.check(len(d.j.active)==total and set(d.j.edits)==d.j.active,'局部观察没有缩减完整提交清单')
        ui.shot('03-单店降低部分商品' if not axis else '05-单品跨店差异化',d)
        ui.click(d.cancel_marks)
        ui.click(d.return_summary)
        assert d.view.currentIndex()==axis+1 and not d.drill
        return r

    def configure(d):
        jobs.add(d.j.uid)
        ui.report['job']=d.j.uid
        ui.typed(d.who,'QA93','首次填写经办人')
        ui.typed(d.reason,'PLAN-40','填写经营原因')
        ui.choose_all(d,shops,items)
        select_combo(d.scale,1,'按商品设量')
        ui.typed(d.lo,'24','设置初始下限')
        ui.wait(lambda:'覆盖已有设置' in d.guide.original,'初始批量范围及字段已展示')
        ui.shot('01-按商品设置完整范围',d)
        ui.click(d.apply)
        ui.tab(d,1)
        initial=ui.exact(d,'初始全量测算')
        compare(d,initial,'初始')
        ui.header(d.matrix,'预计增购金额')
        best=d.matrix.rows.identities[0]
        assert initial['stores'][best]['cost']==max(x['cost'] for x in initial['stores'].values())
        ui.report['top_store']=best
        ui.shot('02-先找投入最高门店',d)
        ui.double(d.matrix,0,0,'双击最高投入门店')
        assert d.drill==(0,best)
        first=local(d,0,3,2)
        compare(d,first,'单店调整')
        assert d.matrix.desc and d.matrix.last==2
        assert initial['stores'][best]['cost']>first['stores'][best]['cost']
        ui.shot('04-全局金额与调整前对照',d)
        ui.tab(d,2)
        select_combo(d.focus_filter,1,'按商品只看预计增购')
        ui.header(d.matrix,'预计增购金额')
        rank=7 if full else 0
        if full:
            for _ in range(5):
                QTest.keyClick(d.matrix.verticalScrollBar(),Qt.Key.Key_Down)
            ui.event('滚动商品汇总五行','键盘',0)
        sku=d.matrix.rows.identities[rank]
        assert first['skus'][sku]['cost']==sorted((x['cost'] for x in first['skus'].values()),reverse=True)[rank]
        ui.report['top_item']=sku
        before=d.matrix.position()
        assert not full or before['y']>0
        ui.double(d.matrix,rank,0,'双击高投入商品')
        assert d.drill==(1,sku)
        second=local(d,1,2,1)
        QTest.qWait(80)
        after=d.matrix.position()
        ui.report['restored_position']=[before,after]
        ui.check(d.focus_filter.currentIndex()==1 and all(before[k]==after[k] for k in ('column','descending','x','y')),
                 'D04 返回同一商品汇总，保留增购筛选、降序与滚动位置')
        compare(d,second,'跨店调整')
        assert second['skus'][sku]['cost']<first['skus'][sku]['cost']
        ui.tab(d,3)
        ui.header(d.matrix,'增购金额')
        pair=d.matrix.rows.identities[0]
        assert expected[pair]==24 and d.matrix.rows.can_edit(pair,2)
        audit.append([*pair,expected[pair],0])
        expected[pair]=0
        rev=d.j.rev
        ui.direct(d.matrix,0,2,0)
        ui.wait(lambda:d.j.rev>rev,'回车提交到同一草稿')
        third=ui.exact(d,'店品明细重算')
        compare(d,third,'明细调整')
        assert third['summary']['cost']<second['summary']['cost']
        ui.shot('06-明细直接改量',d)
        ui.tab(d,0)
        ui.check(len(d.j.active)==len(d.changes())==total and len(d.filtered)==total,'返回全局后完整保留全部待改')
        ui.report['changes']=audit
        ui.times['离开前总时长']=round(clock()-ui.started,4)
        ui.click(d.quit_btn)
    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',configure)
    assert len(drafts(repo))==1 and not repo.list()
    ui.click(win.navigation.buttons['product-catalog'],'转到商品目录')
    browser=win.configuration_scenes['product-catalog'].browser
    ui.wait(lambda:bool(browser.keys) and not browser.query_pending,'独立业务模块正常打开')
    ui.typed(browser.filters.search,'6900900000001','按完整条码核对另一个商品')
    ui.wait(lambda:not browser.query_pending and list(browser.keys)==['000001'],'条码检索完成')
    ui.click(win.navigation.buttons['parameters'],'回补货策略中心')
    ui.wait(lambda:m.ready and m.isVisible(),'管理工作台自动恢复')
    t=clock()

    def resume(d):
        ui.times['草稿恢复至可编辑']=round(clock()-t,4)
        assert d.j.uid in jobs and d.who.text()=='QA93' and d.reason.text()=='PLAN-40'
        r=ui.exact(d,'恢复后重新核对')
        compare(d,r,'恢复')
        assert series[-1]['summary']==series[-2]['summary']
        assert series[-1]['skus']==series[-2]['skus'] and series[-1]['stores']==series[-2]['stores']
        ui.tab(d,1)
        ui.shot('08-恢复原作业和全部金额',d)
        ui.report['submission']=r['token']
        out_start=clock()
        body=ui.root/'逐店逐款试算.csv'
        with body.open('w',encoding='utf-8-sig',newline='') as f:
            out=csv.writer(f)
            fields=('wh','available','transit','month','position','step','price','gap','gap_cost','original','proposed',
                    'increase','decrease','cost','saving','net','unit','box','revision','sale','target')
            out.writerow(('门店','商品','初始下限','最终下限','供货仓','可用','在途','月销','库存位置','出库步长','采购价',
                          '缺口','缺口成本','原建议','拟建议','增购量','减少量','增购金额','减少金额','净采购变动',
                          '单位','箱规','仓资料版本','售价','目标库存货值'))
            for pair,x in sorted(r['details'].items()):
                out.writerow([*pair,24,expected[pair],*(x[k] for k in fields)])

        ui.measure(out_start,'验收对账','导出店品核对记录')
        committed=[]
        def confirm(x):
            rows=x.tabs.widget(0).rows
            ui.check(rows.identities==list(range(total)) and rows.rowCount()==min(total,rows.page_size)
                     and rows.pages==(total+rows.page_size-1)//rows.page_size,'清单与最终拟改条数一致')
            ui.shot('09-一次正式确认',x)
            committed.append(clock())
            ui.click(x.save)
        start=clock()
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
        if not d.closed:
            raise AssertionError(d.note.original)
        ui.times['点击正式确认至写入返回']=round(clock()-committed[0],4)
        ui.times['含核对与正式写入']=round(clock()-start,4)
    def pick():
        def visit(d):
            ui.check(d.table.columnWidth(0)>=500 and d.scope.isVisible() and
                     'PLAN-40' in d.scope.text() and f'{shops} 店 / {items} 款' in d.scope.text()
                     and f'{total:,} 组' in d.scope.text() and ui.report['job'][:8] in d.scope.text(),
                     '未完成作业直接显示原作业编号、原因、范围和待核对数')
            ui.shot('07-继续未完成作业',d)
            ui.click(d.resume)
        ui.modal(lambda:ui.click(m.reopen),'strategyResume',visit)
    ui.modal(pick,'strategyConfiguration',resume)
    ui.wait(lambda:m.ready and len(m.ledger)==total,'管理工作台完成刷新',150)
    ui.finish()
    ui.shot('10-正式生效回执',m)
    assert not drafts(repo)
    rows=repo.list()
    assert len(rows)==total and {pair_of(x):x['minimum'] for x in rows}==expected
    assert all(p['enabled'] and p['maximum'] is None and p['operator']=='QA93' and p['reason']=='PLAN-40'
               and p['revision']==1 and p['start']==day for p in rows)
    with closing(read_connection(repo.path)) as db:
        [(token,blob)]=db.execute(f'SELECT token,details FROM {ARCHIVE}').fetchall()
        record=unpack(blob)
        assert db.execute('SELECT count(*) FROM product_holding_versions').fetchone()[0]==total
        assert token==ui.report['submission'] and record['job'] in jobs and len(record['saved_lines'])==total
        assert record['impact']==series[-1]['summary']
        assert {(ident,rev) for _,ident,rev,_ in record['saved']}=={(p['id'],p['revision']) for p in rows}
    ui.check(not win.run_codes and not any(win.orders.head(day,s) for s in win.results),
             '仅策略版本生效，没有生成补货单')
    ui.check(len(rows)==total,f'{total:,} 条正式策略逐店、逐款、逐版本及保存回执相符')


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    full=mode=='cycle'
    n,k=(3,500) if mode=='paging' else (40,500) if full else (4,24)
    fixture=(root/'anonymous.json').read_bytes()
    products=json.loads(fixture)['goods'][:k]
    report['source_hash']=sha256(fixture).hexdigest()
    stores(win,n)
    win.showMaximized()
    for wh in WAREHOUSES:
        archive=catalog_sample(wh,day,products)
        win.catalog_repository.save(archive)
        win.current_warehouse_adopted(archive)
    open_view(win,'product-catalog')
    browser=win.configuration_scenes['product-catalog'].browser
    wait(lambda:not browser.query_pending and len(browser.keys)==k,'核对隔离商品目录')
    names={f'QA{i:02}':f'门店 {i:02}（验收）' for i in range(1,n+1)}
    loaded,settings=prepare_inputs(products,names,browser.manager.data.meta,day)
    def original(progress,cancel):
        return {s:calculate_store(loaded,s,settings,None,cancel=cancel) for s in names}
    from business_ui import run
    win.loaded=loaded
    win.results=run(win,original,(),'隔离样本 · 固定同源补货输入')
    win.input_dirty=False
    open_view(win,'parameters',TAB)
    m=win.configuration_scenes['parameters'].tabs.views[TAB]
    wait(lambda:m.ready,'策略管理工作台就绪')
    assert not repo.list() and not drafts(repo)
    driver=Driver(root,report,modal,check,wait,shot)
    if mode=='paging':
        return page_checks(driver,m,repo,n,k)
    cycle(driver,win,m,repo,day,products,full)


def page_checks(ui,m,repo,n,k):
    """Exercise non-zero row offsets on all three writable paths."""
    total=n*k
    goal={(f'QA{s:02}',f'{sku:06}'):24 for s in range(1,n+1) for sku in range(1,k+1)}
    def verify(d,label):
        ui.ready(d,label)
        assert {pair_of(d.j.row(i)):int(d.j.row(i)['minimum']) for i in d.j.active}==goal
        assert {p:int(v['new'][0]) for p,v in d.review['details'].items()}==goal
        assert d.review['summary']['count']==total

    def advance(d):
        ui.click(d.pages.forward,'下一页')
        QApplication.processEvents()

    def edit_job(d):
        ui.typed(d.who,'QA-PAGES','经办人')
        ui.typed(d.reason,'PAGES','经营原因')
        ui.choose_all(d,n,k)
        ui.typed(d.lo,24,'设置跨页下限')
        ui.click(d.apply)
        verify(d,'分页初始试算')
        rows=d.table.rows
        ui.check(rows.pages==8 and rows.rowCount()==200 and len(rows.identities)==total
                 and d.pages.isVisible(),'跨 8 页批量设置覆盖 1,500 组')
        chosen=[]
        for page in (1,2):
            if page==2:
                advance(d)
            ui.tick(d.table,0)
            chosen.append(rows.key_at(0))
        assert chosen[0]!=chosen[1] and d.marked==set(chosen)
        for key in chosen:
            goal[pair_of(d.j.row(key))]=2
        ui.typed(d.lo,2,'只改跨页勾选的两组')
        ui.click(d.apply)
        verify(d,'两页勾选改量')
        ui.check(rows.page==2 and len(d.changes())==total and len(d.visible_marks())==2,
                 '跨页仅修改勾选的 2 组，全局 1,500 组未变')
        ui.shot('P-01-跨页两组',d)
        ui.click(d.cancel_marks)
        assert not d.marked and rows.page==2
        # Inject text at the same paste handler without touching the user's clipboard.
        d.table.setCurrentIndex(rows.index(rows.rowCount()-1,6))
        for line,v in zip(rows.identities[399:401],(5,7)):
            goal[pair_of(d.j.row(line))]=v
        ui.modal(lambda:d.table.paste('5\n7'),'核对批量范围',
                 lambda box:ui.click(box.button(QMessageBox.StandardButton.Yes),'确认跨页粘贴'))
        verify(d,'跨页粘贴')
        ui.check(rows.page==2,'第二页末跨至第三页，只有第 400、401 行分别为 5、7')
        ui.tab(d,2)
        ui.header(d.matrix,'预计增购金额')
        advance(d)
        sku=d.matrix.rows.key_at(0)
        assert d.matrix.rows.page==2 and d.matrix.rows.values(sku)[1]==sku
        ui.double(d.matrix,0,0,'下钻第二页首款')
        ui.check(d.drill==(1,sku) and len(d.filtered)==n,'第二页下钻保留排序后的商品身份')
        ui.click(d.return_summary)
        assert d.matrix.rows.page==2 and d.matrix.current()==sku and d.matrix.desc
        ui.shot('P-02-返回商品汇总原页',d)
        ui.tab(d,3)
        advance(d)
        target=d.matrix.rows.key_at(0)
        goal[target]=13
        rev=d.j.rev
        ui.direct(d.matrix,0,2,13)
        ui.wait(lambda:d.j.rev>rev,'跨页单行编辑')
        verify(d,'跨页明细改量')
        assert d.matrix.rows.page==2
        ui.tab(d,0)
        ui.check(d.table.rows.page==2,'明细直接编辑正确对象，返回原配置页')
        ui.report['job']=d.j.uid
        ui.click(d.quit_btn)

    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',edit_job)
    assert len(drafts(repo))==1 and not repo.list()

    def resume(d):
        verify(d,'分页恢复原草稿')
        ui.check(d.j.uid==ui.report['job'] and d.table.rows.page==2,'恢复原作业、原页及全部跨页差异')
        ui.report['submission']=d.review['token']
        def confirm(dialog):
            rows=dialog.tabs.widget(0).rows
            all_lines=[]
            for i in range(1,rows.pages+1):
                if i>1:
                    advance(dialog)
                assert rows.page==i
                all_lines.extend(rows.values(rows.key_at(j))[-1] for j in range(rows.rowCount()))
            ui.check(len(all_lines)==total and set(all_lines)==d.j.active,'确认窗口遍历 8 页，所有行恰好一次')
            ui.shot('P-03-末页保存全量',dialog)
            ui.click(dialog.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
    def enter_job():
        ui.modal(lambda:ui.click(m.reopen),'strategyResume',lambda x:ui.click(x.resume))
    ui.modal(enter_job,'strategyConfiguration',resume)
    ui.wait(lambda:m.ready and len(m.ledger)==total,'分页保存管理台刷新')
    assert len(repo.list())==total and {pair_of(x):x['minimum'] for x in repo.list()}==goal and not drafts(repo)
    advance(m)
    ui.tick(m.table,0)
    assert m.ticked=={m.table.rows.identities[200]}
    ui.check(len(m.visible_policies())==total,'管理台第二页首行命中第201项，完整导出来源仍有 1,500 条')
    page=m.pages.number
    ui.click(page,'输入末页页码')
    QTest.keyClick(page,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(page,'8')
    QTest.keyClick(page,Qt.Key.Key_Return)
    assert m.table.rows.page==8 and m.table.rows.rowCount()==100 and not m.pages.forward.isEnabled()
    ui.click(m.pages.back,'上一页')
    ui.check(m.table.rows.page==7 and m.ticked=={m.table.rows.identities[200]},
             '直接跳至不足整页的最后 100 行再返回，原勾选不丢失')
    ui.shot('P-04-管理台回执',m)
    ui.report['edits']=[(s,k,v) for (s,k),v in sorted(goal.items()) if v!=24]
    ui.finish()



def boundary_inputs(win,day,mode,ui):
    from priority_list import catalog_profile
    goods=[dict(wh=WAREHOUSES[0],unit='个',price='2',sale='3',step=6,box=6,
                sales=[[0,0,1,1,0]]*3) for _ in range(2)]
    catalogs={w:catalog_sample(w,day,goods) for w in WAREHOUSES}
    if mode in ('boundary','guardrails','switch','legacy','lazy'):
        stores(win,3,prefixes=('G1-','G1-','G2-'))
        for data in catalogs.values():
            win.catalog_repository.save(data)
            win.current_warehouse_adopted(data)
    names={f'QA{i:02}':f'门店 {i:02}（验收）' for i in range(1,4)}
    loaded,settings=prepare_inputs(goods,names,catalogs,day)
    profile=catalog_profile(catalogs)
    settings['budget']=36
    win.profile=profile
    win.loaded=loaded
    win.input_dirty=False
    win.results={s:calculate_store(loaded,s,settings,profile) for s in names}
    ui.click(win.navigation.buttons['parameters'],'补货策略中心')
    page=win.configuration_scenes['parameters']
    ui.click(page.tabs.controls[TAB],'商品经营策略')
    m=page.tabs.views[TAB]
    ui.wait(lambda:m.ready and m.manager.data and len(m.manager.data.products)==2 and len(m.stores)==3,'三店两款及门店策略就绪')
    return m


def boundary_checks(ui,win,m,repo,day):
    from datetime import date,timedelta
    from threading import Event
    import strategy_configure
    original=strategy_configure.run_review
    first,unlock,returned=Event(),Event(),Event()
    def delayed(*args,**kw):
        out=original(*args,**kw)
        if not first.is_set():
            first.set()
            unlock.wait(45)
            returned.set()
        return out
    def begin(d):
        ui.typed(d.who,'QA93','本会话经办人')
        ui.typed(d.reason,'SUBSET','经营原因')
        ui.choose_all(d,3,2)
        ui.typed(d.lo,'12','统一下限')
        strategy_configure.run_review=delayed
        try:
            ui.click(d.apply)
            ui.wait(first.is_set,'旧测算已完成，暂缓交付回执')
            prior=d.j.rev
            ui.direct(d.table,0,6,2)
            ui.wait(lambda:d.j.rev>prior,'后台测算期间编辑，旧结果失效')
            r=ui.ready(d,'最新测算先到')
            unlock.set()
            ui.wait(returned.is_set,'旧测算最后返回')
            QTest.qWait(130)
            ui.check(d.review is r and r['key']==(d.j.uid,d.j.rev) and prior<d.j.rev,'A08 迟到回执未替换新测算')
            ui.report['late']={'held_revision':prior,'current_revision':d.j.rev,'shown':r['key'][1]}
        finally:
            unlock.set()
            strategy_configure.run_review=original
        def pair_quantities(report):
            return [int(report['details']['QA01',k]['proposed']) for k in ('000001','000002')]
        r=ui.exact(d,'明确比较整店预算')
        q1=pair_quantities(r)
        assert q1==[6,6],(q1,r['model_errors'])
        ui.direct(d.table,0,6,12)
        ui.wait(lambda:d.j.rev!=r['key'][1],'同店原值恢复')
        r2=ui.exact(d,'完整门店重算')
        q2=pair_quantities(r2)
        ui.check(q2==[12,0],'A09 36元预算、步长6，下限2→12，同店6+6变12+0')
        ui.report['budget']={'budget':36,'price':3,'step':6,'prior':q1,'current':q2,'old_revision':r['key'][1],
                             'current_revision':r2['key'][1]}
        ui.tab(d,3)
        ui.shot('B-01-预算与整箱联动',d)
        ui.tab(d,0)
        # Keep one SKU each in stores 1 and 3; the standalone four-row model must be recomputed.
        targets={('QA01','000002'),('QA02','000001'),('QA02','000002'),('QA03','000001')}
        for i,k in enumerate(d.table.rows.identities):
            if pair_of(d.j.row(k)) in targets:
                ui.tick(d.table,i)
        ui.typed(d.search,'G1','检索两店，隐藏第三店')
        ui.wait(lambda:len(d.filtered)==4,'搜索只见四条')
        ui.check(len(d.changes())==6 and len(d.marked)==4 and len(d.visible_marks())==3 and
                 d.save.isEnabled() and d.save_marked.isEnabled(),'B01 B02 全部6，勾选4，隐藏两行，其中一行已勾选')
        ui.shot('B-02-全局六组勾选四组',d)
        ui.report['selection']={'all':len(d.changes()),'visible':len(d.filtered),'checked':len(d.marked),
                                'visible_checked':len(d.visible_marks()),'targets':sorted(targets)}
        d.actions.menu().actions()[-1].trigger()
        ui.event('更多操作 · 仅精算勾选待改行')
        ui.wait(lambda:bool(d.subset_trial) and not d.trial_active,'勾选四组已独立精算',60)
        assert set(d.subset_trial['keys'])==d.marked and d.subset_trial['summary']['cost']==72
        def submit(x):
            grid=x.tabs.widget(0)
            assert grid.rows.rowCount()==4
            ui.typed(x.find,'QA02','确认页搜索两行')
            ui.check(grid.rows.rowCount()==2,'B06 确认只看两行不改变四条冻结清单')
            ui.shot('B-03-冻结四组只查看两组',x)
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save_marked),'productStrategyPreview',submit)
        assert d.closed,d.note.original
    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',begin)
    ui.wait(lambda:m.ready and len(m.records)==4,'四组已提交')
    rows=repo.list()
    assert sorted([list(pair_of(r)) for r in rows])==[list(t) for t in ui.report['selection']['targets']]
    with closing(read_connection(repo.path)) as db:
        record=unpack(db.execute(f'SELECT details FROM {ARCHIVE}').fetchone()[0])
        # Missing the first SKU in store 1 frees its budget for SKU two. A filtered projection
        # of the original six-row report would incorrectly return zero for that store.
        ui.report['selection']['receipt']=record
        assert len(record['saved_lines'])==4 and Decimal(record['impact']['cost'])==72,record['impact']
    rest=load_job(repo,drafts(repo)[0][0])
    ui.check(len(rest.active)==len(rest.pending())==2 and not rest.marks,'B05 只保留两组待改，未隐式提交')
    ui.report['residue']=rest.uid
    m.reset_checks()

    def temporary(d):
        ui.check(d.who.text()=='QA93','D02 同会话免填经办人')
        ui.choose_all(d,3,2)
        ui.typed(d.reason,'TEMP-LEFT','临时保陈列')
        end=(date.fromisoformat(day)+timedelta(days=6)).isoformat()
        ui.typed(d.start,day,'生效日')
        ui.typed(d.end,end,'截止日')
        ui.typed(d.lo,'18','临时下限')
        ui.click(d.apply)
        ui.ready(d,'六组临时测算')
        ui.tick(d.table,4)
        ui.tick(d.table,5)
        def select_remove():
            menu=d.actions.menu()
            action=next(x for x in menu.actions() if x.text().startswith('移出'))
            ui.event('移出筛选内勾选范围')
            QTest.mouseClick(menu,CLICK,NONE,menu.actionGeometry(action).center())
        QTimer.singleShot(90,d,select_remove)
        ui.click(d.actions)
        ui.wait(lambda:len(d.j.active)==4,'只移出末两条',5)
        ui.ready(d,'移出一店后复算')
        ui.check(len(d.changes())==4 and len(d.j.pending(outside=True))==2,'B03 明确移出一店，四组待改和两组范围外')
        ui.shot('B-04-仅明确移出缩小范围',d)
        ui.report['temporary']={'uid':d.j.uid,'reason':d.j.reason,'start':day,'end':end,'minimum':18}
        ui.click(d.quit_btn)
    ui.modal(lambda:ui.click(m.action_btn[TEMP]),'strategyConfiguration',temporary)
    ui.check(len(drafts(repo))==2 and len(repo.list())==4,'C01 C06 返回自动保留，两份草稿和正式四组分开')
    ui.report['pending_at_exit']=[list(j) for j in drafts(repo,versions=True)]
    ui.shot('C-01-两份未完成作业',m)



def boundaries(win,repo,day,root,modal,check,wait,shot,report,mode):
    win.showMaximized()
    QTest.qWait(100)
    ui=Driver(root,report,modal,check,wait,shot)
    m=boundary_inputs(win,day,mode,ui)
    if mode=='boundary':
        boundary_checks(ui,win,m,repo,day)
    elif mode=='lazy':
        verify_scheduled_cursor(ui,win,m,repo,day)
    elif mode=='guardrails':
        guardrails(ui,win,m,repo)
    elif mode=='switch':
        switch_while_running(ui,win,m,repo)
    elif mode=='legacy':
        resume_legacy(ui,m,repo)
    else:
        continuation(ui,win,m,repo,day,mode)
    ui.finish()


def resume_legacy(ui,m,repo):
    """The input database is seeded by the unmodified r92b1 archive in an isolated directory."""
    [(uid,_,_)]=drafts(repo)
    prior=load_job(repo,uid)
    assert not prior.context and prior.drill==(0,'QA01') and prior.only_marked and prior.marks==(1,)
    assert len(prior.pending())==6 and not repo.list()
    def resume(visit):
        ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',lambda p:ui.click(p.resume)),
                 'strategyConfiguration',visit)
    def first(d):
        ui.ready(d,'核对旧版单店草稿')
        ui.check(d.drill==prior.drill and d.j.uid==uid and len(d.local_seed)==2 and d.filtered==[1]
                 and d.marked=={1} and not d.who.text(),'旧版单店视图、勾选和检索保留，不继承旧经办人')
        ui.shot('L-01-旧草稿恢复到局部',d)
        ui.direct(d.table,0,6,5)
        ui.wait(lambda:d.j.row(1)['minimum']=='5','编辑旧草稿')
        ui.ready(d,'局部调整后测算')
        ui.click(d.undo_btn)
        ui.wait(lambda:d.j.row(1)['minimum']=='12','撤销旧草稿本轮修改')
        ui.ready(d,'回到恢复时数值')
        ui.check(d.j.edits==prior.edits and d.changes()==prior.pending(),'旧草稿 12→5→12，六组原值不变')
        ui.shot('L-02-撤销回到原值12',d)
        ui.direct(d.table,0,6,8)
        ui.wait(lambda:d.j.row(1)['minimum']=='8','关闭前新改量')
        # Deliver the actual Qt close event. QTest key clicks are delivered to a
        # widget and do not go through Windows' Alt+F4 window manager shortcut.
        ui.event('关闭策略配置窗口','Qt 关闭事件',0)
        assert d.autosave.written!=d.autosave.generation
        assert d.close()
        ui.wait(lambda:d.closed,'关闭并完成写入',5)
    resume(first)
    ui.wait(lambda:m.ready and m.reopen.isEnabled(),'未完成作业入口')
    ui.check(load_job(repo,uid).row(1)['minimum']=='8','正常关闭立即刷入新下限8')
    def again(d):
        ui.ready(d,'新草稿再次进入')
        ui.check(d.j.row(1)['minimum']=='8' and d.local_seed[1][0]['minimum']=='12',
                 '继续原作业仍保留进入局部时的撤销依据')
        ui.tick(d.table,0)
        ui.click(d.undo_btn)
        ui.ready(d,'再次撤销')
        ui.check(d.j.edits==prior.edits,'二次进入后撤销到原12')
        ui.click(d.return_all)
        ui.shot('L-03-全局仍是六组',d)
        ui.click(d.quit_btn)
    resume(again)
    after=load_job(repo,uid)
    ui.check(after.edits==prior.edits and len(drafts(repo))==1 and not repo.list(),
             '沿原编号恢复并退出，一份草稿，正式策略零写入')
    ui.report['legacy']=dict(uid=uid,counts=[6,6],local=[12,5,12,8,12],formal=0)



def continuation(ui,win,m,repo,day,mode):
    baseline=json.loads((ui.root/'boundary.json').read_bytes())
    temp=baseline['temporary']
    rest=baseline['residue']

    def find(d,uid):
        table=d.table
        i=next(i for i,k in enumerate(table.rows.identities) if uid[:8] in table.rows.values(k)[0])
        ui.event('选择作业 '+uid[:8])
        QTest.mouseClick(table.viewport(),CLICK,NONE,table.visualRect(table.rows.index(i,0)).center())
        assert table.current()==table.rows.identities[i] and uid[:8] in d.scope.text()
        if mode=='reopen' and 'scope_label' not in ui.report:
            ui.check(table.columnWidth(0)>=500 and d.scope.isVisible() and d.resume.isEnabled()
                     and d.drop.isEnabled(),'C06 两份草稿可直接区分，当前选中范围与作业编号对应')
            ui.report['scope_label']=d.scope.text()
            ui.shot('C-06-双草稿范围和编号',d)

    def reopen(uid,handler):
        def resume(p):
            find(p,uid)
            ui.click(p.resume)
        ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',resume),'strategyConfiguration',handler)
    def drop(uid):
        def discard(p):
            find(p,uid)
            ui.click(p.drop)
        ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',discard),
                 '放弃配置作业',lambda x:ui.click(x.button(QMessageBox.StandardButton.Yes),'确认放弃一份草稿'))

    if mode=='crash':
        # The test runner may terminate this isolated EXE after the marker. Never kill or
        # inspect other workbenches and never alter the shared installation from this test.
        def staged(d):
            import os
            assert d.j.uid==rest and not d.who.text()
            ui.ready(d,'强退前载入两组')
            ui.direct(d.table,0,6,19)
            ui.wait(lambda:any(v.get('minimum')=='19' for v in d.j.edits.values()),'更新草稿至19')
            ui.all_written(d)
            disk=load_job(repo,rest)
            assert any(v.get('minimum')=='19' for v in disk.edits.values())
            ui.shot('C-04-强退前最后已保存19',d)
            data=dict(uid=rest,version=disk.disk,edits=disk.edits,pid=os.getpid(),formal=len(repo.list()))
            ui.direct(d.table,0,6,23)
            ui.wait(lambda:any(v.get('minimum')=='23' for v in d.j.edits.values()),'仅窗口输入23')
            data.update(last_input=23,confirmed=19)
            (ui.root/'interrupt.tmp').write_text(json.dumps(data),'utf8')
            (ui.root/'interrupt.tmp').rename(ui.root/'interrupt.json')
            ui.wait(lambda:False,'未在隔离窗口实施预定强退',12)
        reopen(rest,staged)
        return
    if mode=='recovery':
        interrupted=json.loads((ui.root/'interrupt.json').read_bytes())
        def verify(d):
            assert d.j.uid==rest and d.j.disk==interrupted['version'] and plain(d.j.edits)==interrupted['edits']
            assert not d.who.text()
            r=ui.ready(d,'强退后复核')
            ui.check(any(p['values']['minimum']==19 for p in r['proposal']['changes']) and len(repo.list())==interrupted['formal'],
                     'C04 恢复最后落库的19，未保存23不作恢复承诺，正式策略不变')
            ui.report['recovered']=dict(uid=d.j.uid,disk=d.j.disk,edits=d.j.edits,formal=len(repo.list()))
            ui.shot('C-05-重启恢复19',d)
            ui.click(d.quit_btn)
        reopen(rest,verify)
        return

    assert mode=='reopen'
    ui.check({r[0] for r in drafts(repo)}=={temp['uid'],rest} and len(repo.list())==4,'C03 正常关闭重启，两份原作业均在')
    def inspect_temp(d):
        ui.check(not d.who.text(),'D02 重启未冒用上个会话经办人')
        ui.check(d.j.uid==temp['uid'] and d.j.kind==TEMP and d.j.reason==temp['reason'] and d.j.start==temp['start']
                 and d.j.end==temp['end'] and all(int(v['minimum'])==18 for v in d.j.edits.values())
                 and len(d.j.pending(outside=True))==2,'C05 期限、原因、数量和范围外两组同时恢复')
        ui.ready(d,'原作业按当前正式值重新核对')
        ui.shot('C-02-临时草稿完整恢复',d)
        ui.click(d.quit_btn)
    reopen(temp['uid'],inspect_temp)
    def inspect_rest(d):
        ui.check(d.j.uid==rest and d.j.kind==ADD and len(d.j.active)==len(d.j.edits)==2,'C08 部分保存后正常退出再恢复两组')
        r=ui.ready(d,'剩余范围按已提交四组重算')
        assert not r['issues'] and len(r['proposal']['changes'])==2
        ui.shot('C-03-部分保存后仅剩两组',d)
        ui.click(d.quit_btn)
    reopen(rest,inspect_rest)
    before=repo.list()
    drop(temp['uid'])
    ui.check([t[0] for t in drafts(repo)]==[rest] and before==repo.list(),'C07 仅放弃临时草稿，另一草稿和正式策略未变')

    key=('QA02','000001')
    def single(d):
        assert d.simple and not d.apply.isVisible()
        ui.typed(d.who,'QA94','本会话首次填写经办人')
        ui.typed(d.lo,'2','修改拟定下限')
        r=ui.exact(d,'单行编辑自动预览')
        assert '含 1 组联动' in d.fin.original and r['summary']['indirect']==1
        ui.check(r['details'][key]['proposed']==6 and r['details']['QA02','000002']['indirect']
                 and r['details']['QA02','000002']['proposed']==6,'A09 同店间接受影响的非选中款也重新计算')
        ui.shot('D-01-直接改量',d)
        def accept(x):
            assert x.tabs.widget(0).rows.rowCount()==1
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',accept)
        assert d.closed,d.note.original
    initial=len(ui.log)
    ui.tick(m.table,m.table.rows.identities.index(key))
    ui.modal(lambda:ui.click(m.action_btn[ADJUST]),'strategyConfiguration',single)
    ui.wait(lambda:m.ready and m.ledger[key][0]['minimum']==2,'单行提交已回显')
    ui.report['single']=ui.log[initial:]
    ui.check(len(repo.history(m.ledger[key][0]['id']))==2,'D01 D06 直接修改，只有一次正式确认和一个新版本')

    def stale(d):
        assert d.who.text()=='QA94'
        ui.typed(d.lo,'6','拟改为6')
        ui.ready(d,'进入确认前核对')
        def concurrent(x):
            other=('QA02','000002')
            p=m.ledger[other][0]
            req=dict(store=other[0],sku=other[1],id=p['id'],expected=p['revision'],minimum=7)
            catalog=m.manager.data.validation({other[1]})
            repo.save(repo.preview([req],m.stores,catalog,day),m.stores,catalog,'隔离并发对照')
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',concurrent)
        ui.check(not d.closed and '同店其他策略已变化' in d.note.original and
                 repo.list(['QA02'],sku='000001')[0]['minimum']==2,'B07 其他款版本变化拦截同店旧的资金核对')
        ui.shot('B-07-同店依据变化重新核对',d)
        ui.modal(lambda:ui.click(d.discard_btn),'放弃配置作业',
                 lambda x:ui.click(x.button(QMessageBox.StandardButton.Yes),'放弃本次对照'))
    ui.tick(m.table,m.table.rows.identities.index(key))
    ui.modal(lambda:ui.click(m.action_btn[ADJUST]),'strategyConfiguration',stale)
    ui.check(len(drafts(repo))==1,'原草稿仍可继续')



def guardrails(ui,win,m,repo):
    # The same published shop input has usable inventory and prices but no model input.
    # Deliberately drop one transit value. Unknown is not zero.
    win.loaded=None
    win.results['QA03']['rows'][1]['L']=None

    def exercise(d):
        ui.typed(d.who,'QA-G','填写本轮经办人')
        ui.typed(d.reason,'RANGE','输入经营原因')
        ui.choose_all(d,3,2)
        ui.typed(d.lo,'12','指定下限12')
        ui.click(d.apply)
        r=ui.ready(d,'理论估值')
        x=r['summary']
        missing=r['details']['QA03','000002']
        assert x['gap']==55 and x['gap_cost']==110 and x['gap_known']==5 and missing['gap'] is None
        ui.check(x['cost'] is None and not x['cost_known'] and '仅理论' in d.fin.original,
                 'A10 只计有依据的五组缺口55和估值110，缺在途一组和采购金额均待核')
        ui.report['limited']=plain(x)
        ui.shot('G-01-五组理论一组缺失',d)
        ui.tab(d,1)
        ui.header(d.matrix,'理论缺口')
        d.matrix.setCurrentIndex(d.matrix.rows.index(0,0))
        ui.click(d.adjust)
        assert d.drill==(0,'QA01') and len(d.filtered)==2
        ui.tick(d.table,0)
        ui.typed(d.lo,'7','仅调整第一款')
        ui.click(d.apply)
        ui.ready(d,'局部试算')
        assert len(d.visible_marks())==1
        ui.click(d.undo_btn)
        ui.ready(d,'局部撤销后核对')
        ui.check(all(int(v['minimum'])==12 for v in d.j.edits.values()) and len(d.changes())==6,
                 'A06 B04 局部撤销回到进入时的数量，其余五组未变')
        ui.click(d.return_all)
        ui.check(len(d.filtered)==6,'返回全部配置显示六条')
        ui.tick(d.table,4)
        ui.typed(d.search,'G1','搜索两家门店')
        ui.wait(lambda:len(d.filtered)==4,'全部六组中显示四组')
        ui.check(len(d.marked)==1 and not d.visible_marks() and not d.apply.isEnabled(),
                 '隐藏勾选不得静默改动其他行')
        ui.click(d.cancel_marks)
        ui.check(len(d.changes())==6 and len(d.filtered)==4 and d.save.isEnabled(),'B02 全部保存包含搜索隐藏的两组')
        ui.shot('G-02-只见四组仍保存六组',d)

        def changed(x):
            ui.check(x.tabs.widget(0).rows.rowCount()==6,'核对列表完整六组')
            win.results['QA01']['rows'][0]['K']=8
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',changed)
        ui.check(not d.closed and not repo.list() and '依据已变化' in d.note.original,
                 'B07 确认后相同对象的库存发生变化，拒绝旧依据，正式写入零')
        ui.shot('G-03-核对后库存变化被拦截',d)
        win.results['QA01']['rows'][0]['K']=1
        ui.click(d.recalc)
        ui.ready(d,'恢复原样本后重验')

        def verify(x):
            assert x.tabs.widget(0).rows.rowCount()==6
            ui.typed(x.find,'QA01','确认页仅检索两条')
            assert x.tabs.widget(0).rows.rowCount()==2
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',verify)
        assert d.closed,d.note.original

    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',exercise)
    ui.wait(lambda:m.ready and len(m.records)==6,'六组已回显')
    rows=repo.list()
    with closing(read_connection(repo.path)) as db:
        [(blob,)]=db.execute(f'SELECT details FROM {ARCHIVE}').fetchall()
        record=unpack(blob)
        assert len(record['saved_lines'])==6 and len(record['submitted'])==6
    ui.check(len(rows)==6 and all(r['minimum']==12 and r['revision']==1 for r in rows) and not drafts(repo),
             'B02 B06 全部6，搜索后可见4，确认页可见2，实际6个版本和1份回执')
    ui.report['receipt']=record
    ui.shot('G-04-全部六组已生效',m)



def switch_while_running(ui,win,m,repo):
    """Hold an otherwise normal read while leaving the editor. Isolated, no external actions."""
    from threading import Event
    import strategy_configure
    import strategy_autosave
    from strategy_tables import Table
    arrived,release,returned,fault=Event(),Event(),Event(),Event()
    original=strategy_configure.run_review
    persist=strategy_autosave.save_job

    def held(*args,**kwargs):
        result=original(*args,**kwargs)
        if not arrived.is_set():
            arrived.set()
            release.wait(40)
            returned.set()
        return result

    def failing(*args,**kwargs):
        if not fault.is_set():
            raise OSError('验收注入 · 暂时无法保存草稿')
        return persist(*args,**kwargs)

    def begin(d):
        ui.typed(d.who,'QA-S','会话经办人')
        ui.typed(d.reason,'LEAVE','治理原因')
        ui.choose_all(d,3,2)
        ui.typed(d.lo,'12','初始下限')
        ui.click(d.apply)
        ui.tab(d,1)
        ui.ready(d,'初次试算')
        ui.header(d.matrix,'预计增购金额')
        ui.double(d.matrix,0,0,'进入门店局部配置')
        assert d.drill==(0,'QA01') and not any(a.isVisible() for a in d.range_actions)
        ui.typed(d.search,'000001','查找一款')
        ui.wait(lambda:len(d.filtered)==1,'局部检索')
        ui.all_written(d)
        strategy_configure.run_review=held
        strategy_autosave.save_job=failing
        ui.direct(d.table,0,6,5)
        ui.wait(arrived.is_set,'延迟局部试算回执')
        ui.wait(lambda:d.retry_auto.isVisible() and d.autosave.failed,'自动保存失败提示与重试入口')
        previous=load_job(repo,d.j.uid)
        assert previous.row(1)['minimum']=='12' and d.j.row(1)['minimum']=='5'
        ui.shot('S-01-未落库的改量仍在原作业',d)
        fault.set()
        ui.click(d.retry_auto)
        ui.all_written(d)
        ui.check(load_job(repo,d.j.uid).row(1)['minimum']=='5' and not repo.list(),
                 '失败可原位重试，草稿12→5，正式零写入')
        ui.report['original_job']=d.j.uid
        t=clock()
        ui.click(d.quit_btn)
        ui.times['回执仍未送达时离开编辑器']=round(clock()-t,4)

    try:
        ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',begin)
        ui.click(win.navigation.buttons['product-catalog'],'独立商品目录')
        browser=win.configuration_scenes['product-catalog'].browser
        ui.wait(lambda:bool(browser.keys) and not browser.query_pending,'独立业务已就绪')
        ui.typed(browser.filters.search,'6900900000002','核对另一款条码')
        ui.wait(lambda:not browser.query_pending and list(browser.keys)==['000002'],'仅命中第二款')
        ui.check(arrived.is_set() and not returned.is_set() and not release.is_set(),
                 'C02 旧回执仍未返回，独立业务已查到另一款商品')
        ui.shot('S-02-回执仍未到达时检索商品',win)
        release.set()
        ui.wait(returned.is_set,'迟到回执已释放')
    finally:
        release.set()
        fault.set()
        strategy_autosave.save_job=persist
        strategy_configure.run_review=original
    ui.click(win.navigation.buttons['parameters'],'返回策略中心')
    ui.wait(lambda:m.ready and m.isVisible(),'管理页面正常')
    def more(d,prefix):
        def choose():
            menu=d.actions.menu()
            action=next(x for x in menu.actions() if x.text().startswith(prefix) and x.isVisible())
            ui.event(action.text())
            QTest.mouseClick(menu,CLICK,NONE,menu.actionGeometry(action).center())
        QTimer.singleShot(90,d,choose)
        ui.click(d.actions)
    def reopen(handle):
        ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',lambda x:ui.click(x.resume)),
                 'strategyConfiguration',handle)
    def resume(d):
        ui.check(d.j.uid==ui.report['original_job'] and d.j.row(1)['minimum']=='5' and d.who.text()=='QA-S'
                 and d.search.text()=='000001' and d.drill==(0,'QA01') and d.filtered==[1],
                 'D05 继续时同一作业、门店、查询、数量和经办人')
        ui.ready(d,'局部上下文已恢复')
        ui.shot('S-03-继续原店原款',d)
        ui.tick(d.table,0)
        ui.click(d.undo_btn)
        ui.ready(d,'撤销本店修改')
        ui.check(d.j.row(1)['minimum']=='12','恢复后局部撤销回到进入时的12')
        ui.click(d.return_all)
        ui.tick(d.table,4)
        ui.tick(d.table,5)
        more(d,'移出')
        ui.wait(lambda:len(d.j.active)==4,'移出第三店')
        ui.ready(d,'仅两店重算')
        def confirm(x):
            assert x.tabs.widget(0).rows.rowCount()==4
            ui.shot('S-04-仅提交范围内四组',x)
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
        assert d.closed,d.note.original
    reopen(resume)
    ui.wait(lambda:m.ready and len(m.records)==4,'仅两店四组生效')
    first=repo.list()
    left=load_job(repo,ui.report['original_job'])
    ui.check(len(first)==4 and all(p['store'] in {'QA01','QA02'} for p in first)
             and not left.active and len(left.pending(outside=True))==2,
             'B03 保存全部只写两店，第三店两组保留在原作业范围外')
    def outside(d):
        finished=[]
        def include(x):
            table=x.findChild(Table)
            assert table.rows.rowCount()==2
            ui.tick(table,0)
            ui.enter(x,'重新纳入勾选组合')
            finished.append(True)
        def open_outside():
            more(d,'查看范围外')
            ui.wait(lambda:bool(finished),'从更多操作打开移出清单',4)
        ui.modal(open_outside,'移出的组合 · 勾选后才重新纳入',include)
        ui.ready(d,'仅重新纳入一条')
        ui.check(len(d.changes())==len(d.j.pending(outside=True))==1 and d.j.row(next(iter(d.changes())))['store']=='QA03',
                 '仅明确重新纳入的一条返回作业，另一条仍在范围外')
        ui.shot('S-05-明确重新纳入一组',d)
        ui.click(d.quit_btn)
    reopen(outside)
    left=load_job(repo,ui.report['original_job'])
    assert repo.list()==first and len(left.pending())==len(left.pending(outside=True))==1
    ui.report['result']=dict(written=[pair_of(v) for v in first],retained=sorted(left.pending()),
                             outside=sorted(left.pending(outside=True)),disk=left.disk)


def verify_scheduled_cursor(ui, win, m, repo, day):
    """The same lazy result and digest reader used after adopting a scheduled calculation."""
    from scheduled_replenishment import Repository as Scheduled
    from scheduled_snapshots import Reference,Results
    import storage_chunks
    scheduled=Scheduled(repo.path)
    scheduled.ensure()
    run='qa-scheduled-'+day
    with scheduled.db(True) as db:
        for s, result in win.results.items():
            p=storage_chunks.prepare(result)
            db.execute('INSERT INTO scheduled_values VALUES(?,?,?,?)',
                       (run,'result:'+s,p.digest,storage_chunks.put(db,p)))
    digests=scheduled.digests(run)
    refs={s:Reference(repo.path,run,'result:'+s,digests['result:'+s]) for s in win.results}
    win.results=lazy=Results(refs,{})
    def configure(d):
        ui.typed(d.who,'QA-101','填写经办人')
        ui.typed(d.reason,'FLOOR','填写经营原因')
        ui.choose_all(d,3,2)
        ui.typed(d.lo,'12','下限12')
        ui.click(d.apply)
        quick=ui.ready(d,'读取定时结果')
        assert quick['phase']=='quick' and not quick['summary']['increase_known']
        assert quick['summary']['gap']==66 and quick['summary']['cover_delta']==72
        assert quick['summary']['cover_value']==216 and quick['summary']['gap_cost']==132
        ui.check(lazy.cached_key is None and not lazy.overrides,'未改变日常作业的当前门店或人工层')
        ui.report['quick']=plain(quick['summary'])
        ui.shot('定时接手续算',d)
        ui.click(d.recalc)
        assert ui.ready(d,'定时资料重验')['summary']==quick['summary']
        ui.tick(d.table,0)
        ui.tick(d.table,2)
        ui.click(d.save_draft)
        ui.all_written(d)
        ui.report['uid']=d.j.uid
        ui.click(d.quit_btn)
    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',configure)
    assert not repo.list()
    def resume(d):
        assert d.j.uid==ui.report['uid'] and len(d.marked)==2
        r=ui.ready(d,'重开原作业核对')
        assert d.save_marked.isEnabled() and r['summary']['count']==6
        def confirm(x):
            assert x.tabs.widget(0).rows.rowCount()==2
            ui.shot('定时资料仅保存勾选',x)
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save_marked),'productStrategyPreview',confirm)
        assert d.closed,d.note.original
    ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',lambda x:ui.click(x.resume)),
             'strategyConfiguration',resume)
    ui.wait(lambda:m.ready and len(m.records)==2,'两组已提交')
    rest=load_job(repo,ui.report['uid'])
    ui.check(len(rest.pending())==4,'四组未选待改仍可接续')
    with closing(read_connection(repo.path)) as db:
        audit=unpack(db.execute(f'SELECT details FROM {ARCHIVE} WHERE job=?',(rest.uid,)).fetchone()[0])
    assert not audit['measured'] and len(audit['saved'])==2
    assert audit['impact']['net'] is None and Decimal(audit['impact']['cover_value'])==72
    ui.check(scheduled.digests(run)==digests and win.results is lazy and not lazy.overrides,
             '原运行摘要和日常资料保持不变')
    ui.report.update(original=digests,after=scheduled.digests(run),receipt=audit)
