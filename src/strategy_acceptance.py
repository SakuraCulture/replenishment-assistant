"""Isolated Windows acceptance through the actual V2 pages. No live platform."""
import json
import time
from datetime import date,timedelta
from contextlib import closing
from decimal import Decimal

from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QMessageBox
from strategy_job import (ADD,ADJUST,STOP,RESUME,TEMP,CLEAR,drafts,load_job,ARCHIVE,unpack,pair_of)
from product_strategies import active_range,grouped
from work_repository import read_connection


def exercise_v2(win,m,repo,day,root,modal,check,wait,shot,report,abc,mode):
    a,b,c=abc
    s='QA01'
    wait(lambda:m.ready,'策略管理工作台就绪')
    shot('01-管理入口')
    def tick(widget,key):
        model=widget.rows
        idx=model.index(model.identities.index(key),0)
        widget.setCurrentIndex(idx)
        assert model.setData(idx,Qt.CheckState.Checked,Qt.ItemDataRole.CheckStateRole)
    def start(kind,handler,key=None,tab=0):
        if m.mode!=tab:
            m.tabs[tab].click()
        wait(lambda:m.ready,'读取最新正式策略')
        m.reset_checks()
        if key:
            tick(m.table,key)
        modal(m.action_btn[kind].click,'strategyConfiguration',handler)
        wait(lambda:m.ready,'管理页更新',180)
    def choose(d,shops,skus):
        def st(x):
            x.picker.select(shops)
            x.apply()
        def sku(x):
            wait(lambda:not x.browser.query_pending and bool(x.browser.keys),'公用商品选择器就绪')
            x.browser.check(skus)
            x.choose.click()
        modal(d.store_btn.click,'选择门店',st)
        wait(lambda:not d.resolving,'门店确认完成')
        modal(d.product_btn.click,'sharedProductPicker',sku)
        wait(lambda:not d.resolving,'商品确认完成')
        check(len(d.j.active)==len(shops)*len(skus),f'带入 {len(shops)} 店 × {len(skus)} 款')
    def fill(d,qty='',hi=''):
        if d.simple:
            for control,value in ((d.lo,qty),(d.hi,hi)):
                if value!='':
                    control.setFocus()
                    control.selectAll()
                    QTest.keyClicks(control,str(value))
        else:
            d.lo.setText(str(qty))
            d.hi.setText(str(hi))
            d.apply.click()
    def updated(d,timeout=35):
        wait(lambda:d.review is not None or '计算失败' in d.fin.original and '部分' not in d.fin.original,'测算完成',timeout)
        if not d.review:
            raise AssertionError(d.note.text())
        return d.review
    def save(d,name='',page=0,timeout=35,*,selected=False):
        r=updated(d,timeout)
        check(d.save.isEnabled(),d.note.text())
        if name:
            shot(name,d)
        def confirm(x):
            x.tabs.setCurrentIndex(page)
            if name=='15-提交四组保留两组':
                x.find.setText('QA02')
                check(x.tabs.widget(0).rows.rowCount()==2 and len(r['proposal']['changes'])==4,
                      'B09 正式确认内搜索只见两行，固定清单仍是四组')
                shot('15-检索两条仍提交四组',x)
                x.find.clear()
            if name:
                shot(name+'-确认',x)
            x.save.click()
        modal(d.save_marked.click if selected else d.save.click,'productStrategyPreview',confirm)
        if not d.closed:
            raise AssertionError(d.note.text())
        return r
    if mode=='scaleSingle':
        shops=[f'QA{i:02}' for i in range(1,181)]
        def one(d):
            d.who.setText('隔离验收')
            d.reason.setText('单品跨店保障')
            choose(d,shops,[a])
            fill(d,2)
            d.scale.setCurrentIndex(2)
            model=d.table.rows
            for i,key in enumerate(shops[::7]):
                assert model.setData(model.index(model.identities.index(key),6),str(3+i%6),Qt.ItemDataRole.EditRole)
            save(d,'29-单品覆盖180店',1)
        start(ADD,one)
        expected={key:2 for key in shops}
        expected.update({key:3+i%6 for i,key in enumerate(shops[::7])})
        check({p['store']:p['minimum'] for p in repo.list()}==expected,'E03 单品180店，26家差异化调整')
        return
    if mode in ('scaleExcel','excel'):
        excel_case(m,repo,day,root,modal,check,wait,shot,report,updated,save,5797 if mode=='scaleExcel' else 2)
        return
    if mode.startswith('scale'):
        scale_case(win,m,repo,day,root,modal,check,wait,shot,report,start,choose,fill,updated,save,tick,mode)
        return
    def add(d):
        choose(d,[s],[a])
        d.who.setText('隔离验收')
        d.reason.setText('基础陈列')
        def select_amount(p):
            wait(lambda:not p.browser.query_pending and bool(p.browser.keys),'选品时可直接设置下限')
            p.browser.check((a,b))
            p.browser.filters.search.setText(a)
            wait(lambda:not p.browser.query_pending and a in p.browser.in_scope,'选择器筛选完成')
            check(b in p.browser.checked and b not in p.browser.in_scope,'筛选外已选不丢失')
            p.browser.checked.discard(b)
            p.show_selection()
            model=p.selection
            assert model.setData(model.index(model.keys.index(a),4),'12',Qt.ItemDataRole.EditRole)
            shot('02-选品时设量',p)
            p.choose.click()
        modal(d.product_btn.click,'sharedProductPicker',select_amount)
        wait(lambda:not d.resolving,'带回选品数量')
        check(len(d.j.edits)==1,'选品后仅带回已填下限')
        save(d,'02-长期新增')
    start(ADD,add)
    check(m.data[s,a]['new']==(12,None),'A01 下限12，上限未设置')
    shot('03-有效策略')

    test_impact(win,m,repo,day,root,check,wait,shot,report,start,choose,fill,updated,tick)
    def subset(d):
        choose(d,[s],['000012','000013'])
        d.reason.setText('两行只存一行')
        fill(d,8)
        tick(d.table,1)
        check(len(updated(d)['proposal']['changes'])==2 and d.save_marked.isEnabled(),'B06 全部两组或仅保存勾选一组')
        save(d,'04-两行只存勾选的一行',selected=True)
    start(ADD,subset)
    check(len({(s,'000012'),(s,'000013')}&m.ledger.keys())==1,'已写入一行')
    from strategy_job import abandon
    residue=next(load_job(repo,uid) for uid,title,_ in drafts(repo) if '两行只存一行' in title)
    check(len(residue.edits)==1,'另一行单独保留可继续')
    abandon(repo,residue)
    def bound(d):
        check(d.j.original(1)['revision']==1 and d.j.skus==(a,) and d.j.stores==(s,),'E01 勾选自动继承原身份与版本')
        fill(d,12)
        check(not updated(d)['proposal']['changes'] and not d.save.isEnabled(),'A09 相同值不生成版本')
        fill(d,'',60)
        save(d,'04-单店调整')
    start(ADJUST,bound,(s,a))
    old=m.ledger[s,a][0]
    check(old['revision']==2 and old['minimum']==12 and old['maximum']==60 and old['reason']=='基础陈列','A02 修改上限保留下限与原原因')
    end=(date.fromisoformat(day)+timedelta(days=2)).isoformat()
    def temp(d):
        d.reason.setText('节日临时陈列')
        d.start.setText(day)
        d.end.setText(end)
        fill(d,30)
        updated(d)
        d.choose_scope((s,),(b,))
        wait(lambda:not d.resolving,'切换商品')
        check(not d.changes(),'移出后不可提交原商品')
        d.choose_scope((s,),(a,))
        wait(lambda:not d.resolving,'回到原商品')
        shot('05-临时草稿',d)
        d.back()
    start(TEMP,temp,(s,a))
    token=next(uid for uid,title,_ in drafts(repo) if '节日临时陈列' in title)
    def restore(d):
        r=updated(d)
        check((d.j.reason,d.j.start,d.j.end,d.j.kind,d.j.uid)==('节日临时陈列',day,end,TEMP,token)
              and r['proposal']['changes'][0]['values']['minimum']==30,'B01 恢复草稿后期限与数量30、原因一致')
        save(d,'06-恢复临时调整',4)
    def reopen_handler(x):
        model=x.table.rows
        i=next(i for i,k in enumerate(model.identities) if token[:8] in model.values(k)[0])
        x.table.setCurrentIndex(model.index(i,0))
        x.resume.click()
    def restore_job(handler):
        def pick():
            modal(m.reopen.click,'strategyResume',reopen_handler)
        modal(pick,'strategyConfiguration',handler)
        wait(lambda:m.ready,'恢复作业完成')
    restore_job(restore)
    check(len(m.ledger[s,a])==2 and active_range(m.ledger[s,a],end)==(30,60),'A03 E05 临时30与长期12并存')
    following=(date.fromisoformat(end)+timedelta(days=1)).isoformat()
    check(active_range(m.ledger[s,a],following)==(12,60),'A04 截止次日回到长期12')
    overlay=next(p for p in m.ledger[s,a] if p['end'])
    start(STOP,lambda d:save(d,'07-停用临时规则'),(overlay['id'],1),1)
    check(m.data[s,a]['new']==(12,60),'A07 停用临时规则后12、60继续有效')
    start(RESUME,lambda d:save(d,'08-恢复临时规则'),(overlay['id'],2),1)
    check(m.data[s,a]['new']==(30,60),'A08 E07 恢复对应版本并复核上下限')
    def clear(d):
        d.upper.click()
        save(d,'09-清除指定上限')
    start(CLEAR,clear,(old['id'],2),1)
    check(m.data[s,a]['new']==(30,None),'A05 清除最高限制，仍有临时下限30')
    def zero(d):
        choose(d,[s],[b])
        d.reason.setText('停止新增')
        fill(d,'',0)
        save(d,'10-上限为零')
    start(ADD,zero)
    check(m.data[s,b]['new']==(None,0),'A06 上限0有别于未设置')
    def narrow(d):
        shops=(s,'QA02','QA03')
        keys=('000005','000006')
        choose(d,shops,keys)
        d.reason.setText('多店治理')
        d.scale.setCurrentIndex(0)
        fill(d,2)
        shot('11-统一六组',d)
        def cell(mode,key,v):
            d.scale.setCurrentIndex(mode)
            model=d.table.rows
            action=lambda:model.setData(model.index(model.identities.index(key),6),str(v),Qt.ItemDataRole.EditRole)
            if mode in (1,2):
                modal(action,'核对批量范围',lambda x:x.button(QMessageBox.StandardButton.Yes).click())
            else:
                assert action()
        cell(1,keys[0],3)
        shot('12-按商品调整',d)
        cell(2,'QA02',1)
        shot('13-按门店调整',d)
        index={pair_of(d.j.row(n)):n for n in d.j.active}
        key=index['QA02',keys[0]]
        cell(3,key,4)
        before=[d.j.row(index[store,k])['minimum'] for store in shops for k in keys]
        check(list(map(int,before))==[3,2,4,1,3,2],'B04 四种尺度交替，实际 '+str(before))
        tick(d.table,key)
        d.undo_btn.click()
        check(len(d.j.edits)==5 and key not in d.j.edits,'B07 撤销一行，其余五行保留')
        cell(3,key,4)
        updated(d)
        shot('14-逐组合差异',d)
        d.choose_scope(shops[:2],keys)
        wait(lambda:not d.resolving,'范围缩至两店')
        check(len(d.j.edits)==6 and len(d.j.active)==4,'B02 缩至两店，四组在内两组在外')
        d.search.setText('QA02')
        wait(lambda:len(d.allowed)==2,'筛选到门店二')
        check(len(updated(d)['proposal']['changes'])==4,'B06 普通筛选只见两组，全部保存仍含四组')
        d.reset_view.click()
        for i in (1,2,3,0):
            d.view.setCurrentIndex(i)
        check(len(updated(d)['proposal']['changes'])==4,'B03 观察维度切换后仍为4组')
        save(d,'15-提交四组保留两组')
    start(ADD,narrow)
    check({(s1,k):r['new'][0] for (s1,k),r in m.data.items() if k in ('000005','000006')}==
         {(s,'000005'):3,(s,'000006'):2,('QA02','000005'):4,('QA02','000006'):1},'B05 E08 实际仅4组，自动回显3、2、4、1')
    check(len(next(load_job(repo,uid) for uid,title,_ in drafts(repo) if '多店治理' in title).edits)==2,'仅未提交2组保留在草稿')
    before=len(drafts(repo))
    m.tabs[2].click()
    wait(lambda:m.ready,'历史就绪')
    d0=len(m.records)
    shot('16-历史只读')
    m.tabs[0].click()
    wait(lambda:m.ready,'返回有效策略')
    check(before==len(drafts(repo)) and d0==sum(len(repo.history(p['id'])) for p in m.records),'B10 历史查询未增写草稿与正式版本')
    def discard(d):
        choose(d,[s],['000007'])
        fill(d,3)
        wait(lambda:d.j.disk and d.autosave.written==d.autosave.generation,'自动留稿成功')
        check(len(drafts(repo))==before+1,'E10 两个独立作业同时保留')
        modal(d.discard,'放弃配置作业',lambda x:x.button(QMessageBox.StandardButton.Yes).click())
    start(ADD,discard)
    check(before==len(drafts(repo)) and (s,'000007') not in m.ledger,'B08 放弃草稿不影响正式策略')
    def stale(d):
        fill(d,6)
        p=m.ledger[s,'000005'][0]
        prod=m.manager.data.validation({'000005'})
        req=dict(store=s,sku='000005',id=p['id'],expected=p['revision'],minimum=5)
        updated(d)
        repo.save(repo.preview([req],m.stores,prod,day),m.stores,prod,'模拟另一位维护人')
        modal(d.save.click,'productStrategyPreview',lambda x:x.save.click())
        check(not d.closed,'另一窗口抢先保存，原作业仍在')
        d.recheck()
        check('版本变化' in updated(d)['groups'] and not d.save.isEnabled(),'A10 旧版本不能覆盖正式新值5')
        shot('17-版本变化',d)
        d.reject()
    start(ADJUST,stale,(s,'000005'))
    excel_case(m,repo,day,root,modal,check,wait,shot,report,updated,save,2)
    extra_imports(m,repo,day,root,modal,check,wait,shot,updated,save)
    check(not win.run_codes and not win.orders.head(day,s),'未自动签发或启动作业')


def test_impact(win,m,repo,day,root,check,wait,shot,report,start,choose,fill,updated,tick):
    from product_stock_limits_smoke import calculation
    from product_catalog_price import Price
    from app_defaults import WAREHOUSES
    from copy import deepcopy
    s='QA01'
    a,b,c='000001','000002','000003'
    def counts():
        with closing(read_connection(repo.path)) as db:
            names=[r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
            return {name:db.execute('SELECT count(*) FROM "'+name+'"').fetchone()[0]
                    for name in names if any(x in name for x in ('order','allocat','reserve','stock_lock','purchase','product_holding','platform_'))}
    before=counts()
    frozen=calculation(win,day,m.manager.data)
    win.results={s:frozen}
    baseline=deepcopy(frozen['effective_settings'])
    def review(d, *, missing):
        # Keep the original four-item negative case. An unknown item prevents
        # a whole-store exact result. Exercise numeric deltas on a second
        # fully covered proposal with the original three known items.
        choose(d,[s],[a,b,c,'000008'] if missing else [a,b,c])
        d.reason.setText('联合经营测算')
        d.name.setText('专项保障')
        keys={d.j.row(n)['sku']:n for n in d.j.active}
        def change(k,side,v):
            model=d.table.rows
            assert model.setData(model.index(model.identities.index(keys[k]),side),str(v),Qt.ItemDataRole.EditRole)
        change(a,6,12)
        change(b,7,0)
        change(c,6,96)
        if missing:
            change('000008',6,5)
        r=updated(d)
        assert r['phase']=='quick' and not r['summary']['cost_known']
        d.measure.click()
        wait(lambda:d.review and d.review['phase']=='exact','主动运行精算')
        r=d.review
        lines=r['details']
        output='impact' if missing else 'covered_impact'
        report[output]={'details':{k:row for (_,k),row in lines.items()},'summary':r['summary'],'stores':r['stores'],'skus':r['skus'],
                          'errors':r['model_errors'],'version':frozen.get('version')}
        report[output]=json.loads(json.dumps(report[output],default=str,ensure_ascii=False))
        for i,name in ((1,'18-按门店汇总'),(2,'19-按商品汇总'),(3,'20-店品明细')):
            d.view.setCurrentIndex(i)
            shot(name if missing else name+'-完整输入',d)
        d.view.setCurrentIndex(0)
        check(lines[s,a]['gap']==0 and lines[s,a]['position']==12,'C01 C02 可用8+在途4抵扣下限12，缺口0')
        if missing:
            check(lines[s,'000008']['gap'] is None and lines[s,'000008'].get('cost') is None,'C06 缺失库存待核')
            check(all(lines[s,key].get('increase') is None for key in (a,b,c,'000008'))
                  and not r['summary'].get('increase_known'),'整店缺依据，增量不可当作零')
            d.reject()
            return
        check(lines[s,a].get('increase')==0,'C03 原建议覆盖，不重复加量')
        check(lines[s,a].get('price')==Decimal('2.1') and lines[s,c].get('price')==Decimal('2.3'),'C04 河北2.10 山东2.30')
        check(lines[s,b]['decrease']>0 and lines[s,b]['saving']==lines[s,b]['decrease']*Decimal('2.1'),'C07 减量及资金单列')
        inc=lines[s,c]['increase']
        check(inc>0 and inc*Decimal('2.3')==r['stores'][s]['cost']==r['skus'][c]['cost']==r['summary']['cost'],'C08 店、品、明细相符')
        # Published catalogs are immutable. Exercise a new publication through
        # the catalog-change handler, keeping the old price available for audit.
        prior=d.catalog
        refreshed=deepcopy(prior)
        refreshed.products[c].sites[WAREHOUSES[1]].purchase=Price()
        change(c,6,108)
        check(d.review is None and not d.save.isEnabled(),'C09 编辑即失效')
        d.catalog_change(refreshed)
        new=updated(d)['details'][s,c]
        report['missing_price_observation']=dict(row=json.loads(json.dumps(new,default=str)),
                                                 save=d.save.isEnabled(),note=d.note.text())
        check(new['gap']==108 and new.get('cost') is None and new.get('gap_cost') is None
              and d.save.isEnabled(),'C05 缺采购价待核，不阻断可保存的策略')
        check(new.get('price') is None and prior.products[c].sites[WAREHOUSES[1]].purchase.amount==Decimal('2.3'),
              '新档案缺采购价，原档案价格保留')
        shot('21-采购成本待核',d)
        d.reject()
    start(ADD,lambda d:review(d,missing=True))
    check(before==counts() and frozen['effective_settings']==baseline and not win.orders.head(day,s)
          and len(repo.list())==1,'整店缺依据未生成单据或改写有效策略')
    start(ADD,lambda d:review(d,missing=False))
    report['effect_counts']={'before':before,'after':counts()}
    check(before==counts() and frozen['effective_settings']==baseline and not win.orders.head(day,s) and len(repo.list())==1,
          'C10 模型对照未生成正式单，原作业与正式策略未改变')
    win.results={}
    win.loaded=None


def legacy_sheet(m,repo,day):
    # Exercise the saved pre-wizard editor with its original assertions.
    # The guided import button has its own Windows suite in strategy_import_smoke.
    from PySide6.QtWidgets import QFileDialog
    from strategy_job import sheet_job,save_job,load_job
    path,_=QFileDialog.getOpenFileName(m,'批量导入商品经营策略','','Excel (*.xlsx)')
    job=sheet_job(path,repo,day)
    save_job(repo,job)
    m.open_job(load_job(repo,job.uid))


def excel_case(m,repo,day,root,modal,check,wait,shot,report,updated,save,count):
    import openpyxl
    from hashlib import sha256
    from product_strategies_io import SHEET,COLUMNS
    path=root/'原始维护表.xlsx'
    book=openpyxl.Workbook(write_only=True)
    sheet=book.create_sheet(SHEET)
    sheet.append([name for name,_ in COLUMNS])
    small=count==2
    for i in range(count):
        shop=f'QA{1+i//500:02}'
        sku=f'{(i%500)+10 if small else (i%500)+1+int((i%500)>=3):06}'
        sheet.append([shop,sku,None,2+(i%13),None,None,'维持陈列',None,'季度调整',None,None,
                      '新增' if small and i==0 else '启用',None])
    book.save(path)
    def file(x):
        from PySide6.QtWidgets import QLineEdit
        x.setDirectory(str(path.parent))
        x.findChild(QLineEdit,'fileNameEdit').setText(path.name)
        assert x.selectedFiles() and path.samefile(x.selectedFiles()[0])
        x.accept()
    def form(d):
        d.who.setText('隔离验收')
        first=updated(d,180)
        wrong=count-1 if small else count
        check(len(first['groups'].get('缺少原策略或版本',()))==wrong and not d.save.isEnabled(),
              f'D02 D03 D05 发现 {wrong} 条缺原策略或版本，未部分保存')
        d.issue.setCurrentIndex(d.issue.findData('缺少原策略或版本'))
        shot('22-异常分组',d)
        t=time.perf_counter()
        d.select_all()
        d.fix_field.setCurrentText('操作')
        d.fix_value.setText('新增')
        d.fix_btn.click()
        review=updated(d,180)
        report['fix_seconds']=round(time.perf_counter()-t,3)
        check(len(review['proposal']['changes'])==count and not review['issues'],'D04 E06 明确改为新增，重新校验成功')
        save(d,'23-修正后核对')
    def launch():
        modal(lambda:legacy_sheet(m,repo,day),'批量导入商品经营策略',file)
    modal(launch,'strategyConfiguration',form)
    wait(lambda:m.ready,'导入自动刷新',180)
    with closing(read_connection(repo.path)) as db:
        log=next(u for _,v in db.execute(f'SELECT stamp,details FROM {ARCHIVE}') if (u:=unpack(v)).get('file'))
        blob=db.execute('SELECT content FROM source_files WHERE sha=?',(log['file']['sha'],)).fetchone()[0]
    check(sha256(blob).digest()==sha256(path.read_bytes()).digest() and len(log['corrections'])==(1 if small else count)
          and len(log['submitted'])==len(log['saved'])==count and {i[0] for i in log['saved']}==set(range(2,count+2)),
          'D01 D06 模板原件完全一致，原行、修正和正式保存数核对完成')
    report['excel']={'file':log['file'],'submitted':len(log['submitted']),'corrections':len(log['corrections']),
                     'saved':len(log['saved']),'first':log['saved'][0],'last':log['saved'][-1]}



def peak_mb():
    import ctypes as c
    class Counters(c.Structure):
        _fields_=[('cb',c.c_ulong),('faults',c.c_ulong)]+[(n,c.c_size_t) for n in
            ('peak','working','a','b','c','d','e','f')]
    counters=Counters()
    counters.cb=c.sizeof(counters)
    if c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1),c.byref(counters),counters.cb):
        return round(counters.peak/1048576,2)


def scale_case(win,m,repo,day,root,modal,check,wait,shot,report,start,choose,fill,updated,save,tick,mode):
    import os
    import csv
    import hashlib
    from time import perf_counter as clock
    from app_defaults import WAREHOUSES
    n=int(mode.removeprefix('scale'))
    assert n in (1,10,40,180)
    count=n*500
    shops=tuple(f'QA{i:02d}' for i in range(1,n+1))
    skus=tuple(f'{k:06}' for k in range(1,502) if k!=4)
    expected={(s,k):(2,50) for s in shops for k in skus}
    # Each shop/SKU has distinct inventory. Use the actual catalog revision and warehouse.
    def inventory(i,s):
        rows=[]
        for j,k in enumerate(skus):
            w=WAREHOUSES[(i+j)%2]
            rows.append(dict(B=s,E=k,G='瓶',AU=w,K=(i*5+j)%33-2,L=(i*3+j)%6,J=1+j%120,BD=6,
                       _source='资料匹配',_meta={'routing':{'assigned':w},'product_revision':m.manager.data.meta[w]['revision']}))
        return {'import_audit':{'files':[{'verified_stores':{s:{'days':[day]}}}]},'rows':rows}
    win.input_dirty=False
    win.loaded=None
    win.results={s:inventory(i,s) for i,s in enumerate(shops)}
    metrics={'stores':n,'skus':500,'pairs':count,'timings':{},'cpu_count':os.cpu_count(),
             'sample':'隔离合成，按供货仓实价和有差异的店品库存核理论缺口，未提供可重放的模型资料'}
    report['performance']=metrics
    marks=metrics['timings']
    approvals=metrics['draft_authorizations']=[]
    def approve(operation,size):
        t=clock()
        modal(operation,'核对批量范围',lambda x:x.button(QMessageBox.StandardButton.Yes).click())
        approvals.append({'groups':size,'seconds_including_application':round(clock()-t,4)})
    pulse=QTimer(win)
    times=[]
    pulse.timeout.connect(lambda:times.append(clock()))
    def log(name,t):
        marks[name]=round(clock()-t,4)
        QApplication.processEvents()
        with (root/'timings.log').open('a',encoding='utf8') as out:
            print(name,marks[name],peak_mb(),file=out)
    def form(d):
        d.who.setText('隔离验收')
        d.reason.setText('全店季节陈列保障')
        begin=clock()
        choose(d,shops,skus)
        log('选店选品到首屏',begin)
        t=clock()
        d.search.setText('000501')
        wait(lambda:len(d.filtered)==n,'按商品筛选')
        log('筛选',t)
        t=clock()
        d.reset_view.click()
        log('恢复范围',t)
        t=clock()
        d.table.order_by(2)
        log('按编码排序',t)
        t=clock()
        d.scale.setCurrentIndex(0)
        log('全部统一',t)
        t=clock()
        fill(d,2,50)
        log('批量设置上下限',t)
        t=clock()
        d.scale.setCurrentIndex(1)
        log('按商品',t)
        def edit(key,col,value):
            model=d.table.rows
            assert model.setData(model.index(model.identities.index(key),col),str(value),Qt.ItemDataRole.EditRole)
        t=clock()
        d.table.setCurrentIndex(d.table.rows.index(0,6))
        items=list(d.table.rows.identities)
        paste=lambda:d.table.paste('\n'.join(f'{2+j%11}\t{40+j%7}' for j in range(500)))
        approve(paste,count)
        for s in shops:
            for j,k in enumerate(items):
                expected[s,k]=2+j%11,40+j%7
        log('粘贴500行双列并准备核对',t)
        t=clock()
        d.scale.setCurrentIndex(2)
        log('按门店',t)
        for i,s in enumerate(shops):
            if i%5==1:
                approve(lambda:edit(s,6,1+i%4),len(skus))
                for k in skus:
                    expected[s,k]=(1+i%4,expected[s,k][1])
        t=clock()
        d.scale.setCurrentIndex(3)
        log('逐组合',t)
        key=d.table.rows.identities[0]
        pair=pair_of(d.j.row(key))
        t=clock()
        tick(d.table,key)
        d.undo_btn.click()
        check(len(d.changes())==count-1,'局部撤销仅减少一条')
        log('局部撤销',t)
        edit(key,7,1)
        edit(key,6,99)
        QTest.qWait(390)
        t=clock()
        edit(key,6,97)
        log('测算中编辑',t)
        check(d.review is None and not d.save.isEnabled(),'E09 编辑后旧测算失效')
        t=clock()
        review=updated(d,420)
        log('含冲突检查',t)
        check('上下限冲突' in review['groups'] and not d.save.isEnabled(),'阻断下限97上限1')
        shot('24-下限超过上限',d)
        t=clock()
        edit(key,6,4)
        edit(key,7,16)
        expected[pair]=(4,16)
        review=updated(d,420)
        log('修正并完成测算',t)
        summary=review['summary']
        metrics['summary']=json.loads(json.dumps(summary,default=str))
        check(len(review['details'])==count and summary['gap_known']==count and summary['gap_cost_known']==count,
              '库存与缺口成本依据逐行可追溯')
        target=Decimal(0)
        for i,s in enumerate(shops):
            for j,k in enumerate(skus):
                gap=max(0,expected[s,k][0]-((i*5+j)%33-2+(i*3+j)%6))
                target+=gap*Decimal('2.3' if (i+j)%2 else '2.1')
        check(target==summary['gap_cost'] and summary['cost'] is None,'缺口成本独立复算一致，模型增购仍待核')
        d.view.setCurrentIndex(1)
        shot('25-核对各店资金',d)
        d.view.setCurrentIndex(2)
        shot('26-核对各款影响',d)
        d.view.setCurrentIndex(0)
        shot('27-大范围确认前',d)
        def confirm(x):
            t=clock()
            x.save.click()
            marks['按下确认']=t
        modal(d.save.click,'productStrategyPreview',confirm)
        if not d.closed:
            raise AssertionError(d.note.original)
        log('正式写入至回执',marks['按下确认'])
    started=clock()
    cpu=time.process_time()
    times.append(started)
    pulse.start(50)
    try:
        start(ADD,form)
    finally:
        pulse.stop()
        times.append(clock())
        metrics['elapsed']=round(clock()-started,4)
        metrics['cpu_seconds']=round(time.process_time()-cpu,4)
        metrics['cpu_pct']=round(metrics['cpu_seconds']/metrics['elapsed']/os.cpu_count()*100,3)
        metrics['peak_working_set_MiB']=peak_mb()
        latencies=sorted(round(1000*(b-a),2) for a,b in zip(times,times[1:]))
        metrics['heartbeat_ms']={'max':latencies[-1],'p95':latencies[int(.95*len(latencies))],'samples':len(latencies)}
        (root/'pulse_ms.json').write_text(json.dumps([round((t-started)*1000,2) for t in times]),encoding='utf8')
    log('确认至台账更新',marks.pop('按下确认'))
    check(len(m.lookup)==count,'实际生效组合数量正确')
    shot('28-大范围正式结果')
    records=repo.list()
    actual={(r['store'],r['sku']):(r['minimum'],r['maximum']) for r in records}
    check(actual==expected and len(records)==count and all(r['revision']==1 for r in records),'全部正式记录逐店逐款核对通过')
    path=root/'逐店逐款对账.csv'
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f)
        w.writerow(['店','商品编码','预期下限','预期上限','正式下限','正式上限','正式记录','版本','库存位置','理论缺口','采购价','缺口成本','结果'])
        for r in records:
            p=pair_of(r)
            item=m.data[p]
            w.writerow([*p,*expected[p],*actual[p],r['id'],r['revision'],item['position'],item['gap'],item['price'],item['gap_cost'],'一致'])
    metrics['sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    win.results={}



def extra_imports(m,repo,day,root,modal,check,wait,shot,updated,save):
    import openpyxl
    from PySide6.QtWidgets import QLineEdit
    def load(name,head,rows,handler):
        path=root/name
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.title='商品经营策略'
        sheet.append(head)
        for row in rows:
            sheet.append(row)
        book.save(path)
        def file(x):
            x.setDirectory(str(root))
            x.findChild(QLineEdit,'fileNameEdit').setText(name)
            x.accept()
        modal(lambda:modal(lambda:legacy_sheet(m,repo,day),'批量导入商品经营策略',file),'strategyConfiguration',handler)
        wait(lambda:m.ready,'完成该表校验')
    def stale(d):
        r=updated(d)
        check('版本变化' in r['groups'] and not d.save.isEnabled(),'D07 原表旧版本未通过重验')
        shot('30-旧版本阻断',d)
        d.reject()
    p=m.ledger['QA01','000005'][0]
    assert p['revision']==2
    basic=['门店编码','商品编码','最低持有量','经营原因','截止日期']
    load('原版本已变化.xlsx',basic+['策略编号','版本','操作'],[['QA01','000005',21,'旧维护记录',None,p['id'],1,'修改']],stale)
    check(repo.list(['QA01'],sku='000005')[0]['minimum']==5,'旧版本未改写已生效记录')
    load('旧模板.xlsx',basic,[['QA02','000015',12,'旧表兼容',day]],lambda d:save(d,'31-旧版表头兼容'))
    check(m.ledger['QA02','000015'][0]['end']==day and m.data['QA02','000015']['new']==(12,None),'D08 截止日期别名和旧版无上限表正确')
    def duplicates(d):
        d.issue.setCurrentIndex(0)
        check('缺少原策略或版本' in updated(d)['groups'],'修正前缺编号')
        d.select_all()
        d.fix_field.setCurrentText('操作')
        d.fix_value.setText('新增')
        d.fix_btn.click()
        r=updated(d)
        check('重复记录' in r['groups'] and '上下限冲突' in r['groups'] and not d.save.isEnabled(),'D04 改为新增后仍拦截重复及上下限冲突')
        shot('32-修正后重验冲突',d)
        d.reject()
    line=['QA02','000017',8,'重复行',None,'启用',16]
    load('同批冲突.xlsx',basic+['操作','最高持有量'],[line,line,['QA02','000018',18,'冲突行',None,'启用',2]],duplicates)
