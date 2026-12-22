"""Extra UI cases for isolated, fixed synthetic roots. Never dispatched during normal startup."""
from collections import Counter
from contextlib import closing
import json
import os
import time
from pathlib import Path
from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import QApplication,QPushButton,QComboBox,QLineEdit,QMessageBox
from PySide6.QtTest import QTest

from business_ui import Task
from strategy_import_smoke import dump,TITLE
import strategy_job as jobs
import strategy_import as si


def example(ui,file,counts=None,mode=0,*,commit=False,group=None,more=None,label=None,resume=False):
    def preview(d):
        if not resume:
            ui.enter(d,file,mode)
        data=ui.snapshot(d,label or file,counts)
        if group:
            assert data['groups']==group,data
        if more:
            more(d)
        if commit:
            ui.save(d)
        else:
            ui.click(d.exit_btn)
    ui.open(preview,resume)


def bad(ui,file,tip,mode=0):
    def invalid(d):
        ui.enter(d,file,mode)
        assert d.step==1 and tip in d.message.text(),d.message.text()
        ui.image(d,'拦截-'+file)
        ui.report.setdefault('rejected',{})[file]=d.message.text()
        ui.click(d.exit_btn)
    ui.open(invalid)


def locate(ui,d,n,index):
    ui.cell(d.table,n-2)
    def pick(w):
        ui.select(w.findChild(QComboBox),index)
        ui.image(w,'核实原策略')
        ui.click(next(b for b in w.findChildren(QPushButton) if b.text()=='定位这条原策略并重核'))
    ui.modal(lambda:ui.click(d.more),f'原表第 {n} 行 · 待处理',pick)


def repaired(ui,d):
    from openpyxl import load_workbook
    path=ui.root/'原修正.xlsx'
    ui.file(d.export,'经营策略修正表',path)
    assert path.is_file(),d.message.text()
    for op,tip in [('错作业','原作业'),('缺行','缺少'),('重复行','重复'),('改原值','原始内容'),('改版本','修订'),('有效','')]:
        book=load_workbook(path)
        sheet=book['原作业修正']
        if op=='错作业':
            book['交接核验']['B3']='other'
        elif op=='缺行':
            sheet.delete_rows(2)
        elif op=='重复行':
            sheet.append([c.value for c in sheet[2]])
        elif op=='改原值':
            sheet['E2']='00001'
        elif op=='改版本':
            book['交接核验']['B4']=10000
        else:
            for row in range(202,299):
                sheet.cell(row,15,2)
        out=ui.root/(op+'.xlsx')
        book.save(out)
        before=d.j.rev
        ui.file(d.merge,'回填本作业修正表',out)
        ui.image(d,'回填-'+op)
        ui.report.setdefault('repair',{})[op]=d.message.text()
        if tip:
            assert tip in d.message.text() and d.j.rev==before and len(d.review['issues'])==297,d.message.text()
        else:
            assert d.j.rev>before,d.message.text()
            ui.snapshot(d,'有效回填',{'待处理':200,'新增':3000,'更新':1597,'无变化':1000})
            assert all(d.j.row(n)['maximum']==2 for n in range(5702,5799))


def other_window(ui,d,source):
    # A second editor using the same management page and real transactions.
    from strategy_import_ui import Guided
    ui.click(d.next_btn)
    ui.image(d,'窗口一确认-'+source)
    assert d.step==4
    if source=='路由':
        from store_defaults import fallback_preset
        from product_strategy_ui import roster
        shop=roster(ui.m.repo.path)['00001']
        from app_defaults import WAREHOUSES
        other=next(w for w in WAREHOUSES if w!=shop.get('primary'))
        ui.win.work_repository.save_stores({'00001':dict(preset=fallback_preset(),ui={'primary':other})})
        assert roster(ui.m.repo.path)['00001']['primary']==other
    else:
        def second(other):
            ui.enter(other,source)
            ui.snapshot(other,'窗口二-'+source)
            ui.save(other)
        ui.modal(lambda:ui.click(ui.m.import_btn,'窗口二导入'),TITLE,second)
    ui.click(d.next_btn)
    ui.image(d,'旧确认失效-'+source)
    ui.report.setdefault('conflicts',{})[source]=d.message.text()
    assert not d.saved and not d.next_btn.isEnabled() and '变化' in d.message.text(),d.message.text()
    ui.click(d.back)
    ui.click(d.retry)
    ui.snapshot(d,'保留输入-'+source)


def fault(ui,d,case):
    # Freeze in the requested transaction gap. The external fixture controller
    # terminates only the specific isolated test process whose marker it sees.
    def barrier():
        dump(ui.root/'barrier.json',dict(stage=case,token=d.review['token'],job=d.j.uid,
                                      pid=os.getpid(),at=time.time(),clicks=ui.clicks))
        for _ in range(600):
            time.sleep(.1)
        raise RuntimeError('未收到隔离中断信号')
    orig=jobs.persist if case=='Before' else jobs.commit
    def hook(*args,**kwargs):
        result=orig(*args,**kwargs)
        barrier()
        return result
    if case=='Before':
        jobs.persist=hook
    else:
        jobs.commit=hook
    try:
        dump(ui.root/'precommit.json',ui.report)
        ui.save(d)
    finally:
        if case=='Before':
            jobs.persist=orig
        else:
            jobs.commit=orig


def extra(ui,case):
    def batch(file,*args,**kw):
        return example(ui,file,*args,**kw)
    if case=='Reject':
        for file,tip in (('G0','失败记录'),('有效结果','有效结果'),('缺列','商品编码'),('重列','重复')):
            bad(ui,file,tip)
        batch('精度',{'新增':1,'待处理':3},group={'单元格错误':3})
    elif case=='Legacy':
        for label,group in [('启用','恢复无目标'),('停用','未找到原策略'),('仅版本','引用残缺'),('新增带版本','引用残缺')]:
            batch('旧表'+label,{'待处理':5797},group={group:5797})
    elif case=='Edge':
        batch('数值',{'更新':3,'待处理':3},group={'上下限冲突':1,'两侧均清除':1,'数量或格式':1})
        batch('原记录',{'无变化':1})
        batch('旧引用',{'待处理':3},group={'版本变化':1,'引用残缺':1,'恢复无目标':1})
        batch('相反',{'待处理':2},group={'同表冲突':2})
        batch('旧维护',{'更新':1},commit=True)
    elif case=='Dates':
        batch('期间',{'更新':1,'待处理':5},group={'多条候选':1,'原策略已停用':1,'期间待核':1,'待生效':1,'已到期':1})
        batch('明日冲突',{'待处理':1},group={'上下限冲突':1})
        batch('状态',{'无变化':1,'恢复':1,'待处理':4},4,group={'多条候选':2,'恢复无目标':1,'已到期':1})
        batch('停用',{'停用':2},3,commit=True)
        batch('停用',{'无变化':2},3,label='重复停用')
        batch('停用',{'恢复':2},4,label='恢复',commit=True)
        batch('停用',{'无变化':2},4,label='重复恢复')
    elif case=='Defaults':
        def check(d):
            ui.enter(d,'统一',reason='统一原因',run=False)
            ui.fill(d.fields['start'],'2026-12-23','统一生效日')
            ui.fill(d.fields['end'],'2026-12-31','统一失效日')
            ui.click(d.next_btn)
            ui.snapshot(d,'统一',{'新增':2,'更新':1})
            a,b,c=[d.review['ledger'][i]['new'] for i in (2,3,4)]
            assert (a['reason'],b['reason'],c['reason'])==('单独原因','统一原因','回归样本')
            assert (a['start'],b['start'],c['start'])==('2026-12-22','2026-12-23','2026-12-21')
            ui.click(d.back)
            ui.select(d.mode,1)
            ui.image(d,'切换仍有输入')
            ui.click(d.next_btn)
            ui.snapshot(d,'仅新增',{'新增':2,'跳过':1})
            ui.click(d.exit_btn)
        ui.open(check)
    elif case=='OnlyAdd':
        batch('意图',{'新增':1,'跳过':2,'待处理':1},1)
    elif case=='OnlyEdit':
        def resolve(d):
            locate(ui,d,5,1)
            ui.snapshot(d,'明确目标',{'更新':2,'无变化':1,'待处理':1})
        batch('意图',{'更新':1,'无变化':1,'待处理':2},2,more=resolve)
    elif case=='Same':
        batch('不同',{'待处理':2},group={'同表冲突':2})
        batch('重复',{'新增':1,'跳过':1},commit=True)
    elif case=='CrossErrors':
        bad(ui,'改动清单','内容或核验',5)
        batch('异常交接',{'更新':1,'待处理':9},5,group={'门店身份':2,'商品身份':2,'单位差异':1,'来源已停用':1,
                                                       '来源已到期':1,'来源期间':1,'多条候选':1})
    elif case=='OldList':
        batch('Export',{'无变化':5794,'待处理':3},5,group={'本机后改':3})
    elif case=='AgainBad':
        batch('G1',{'待处理':297,'无变化':5500},group={'多条候选':200,'已修正原表':97})
    elif case=='Repair':
        batch('G1',{'新增':3000,'更新':1500,'无变化':1000,'待处理':297},more=lambda d:repaired(ui,d))
    elif case=='Hold':
        batch('G1',{'新增':3000,'更新':1500,'无变化':1000,'待处理':297})
    elif case in ('Before','After'):
        batch('简表',{'新增':1},more=lambda d:fault(ui,d,case))
    elif case=='ResumeBefore':
        batch('简表',{'新增':1},resume=True,commit=True)
    elif case=='ResumeAfter':
        ui.proof()
        ui.proof()
        batch('简表',{'无变化':1})
    elif case=='Simple':
        batch('简表',{'新增':1},commit=True)
    elif case=='Race':
        for source in ('改值','隔壁','路由'):
            batch('简表',more=lambda d:other_window(ui,d,source),label='窗口一'+source)
    elif case=='Cancel':
        def cancel(d):
            ui.enter(d,'G1',run=False)
            def stop():
                w=QApplication.activeModalWidget()
                if isinstance(w,Task):
                    ui.click(w.cancel_btn)
                    ui.image(w,'安全取消')
            QTimer.singleShot(30,stop)
            ui.click(d.next_btn)
            assert '取消' in d.message.text() and not d.j,d.message.text()
            ui.image(d,'已取消')
            ui.click(d.exit_btn)
        ui.open(cancel)
    else:
        additional(ui,case)


def additional(ui,case):
    if case=='LegacyResume':
        def recover(d):
            ui.cell(d.table,0,0)
            ui.image(d,'旧草稿入口')
            ui.click(d.resume)
        def legacy(d):
            assert d.j.kind=='Excel' and not d.j.form and d.j.source
            ui.image(d,'沿用原草稿')
            ui.click(d.quit_btn)
        ui.modal(lambda:ui.modal(lambda:ui.click(ui.m.reopen),'strategyResume',recover),'strategyConfiguration',legacy)
    elif case=='DailyResume':
        def recovered(d):
            ui.snapshot(d,'跨日自动复核',{'新增':1})
            assert d.j.day==ui.win.job_day and d.j.form['reason']=='回归样本'
        example(ui,'简表',{'新增':1},more=recovered,resume=True)
    elif case=='Draft':
        example(ui,'简表',{'新增':1})
    elif case in ('Model','Manual'):
        compare(ui,case)
    else:
        raise ValueError('无此隔离验收场景')


def compare(ui,case):
    from batch_service import calculate_store
    import product_strategies
    import normal_delivery
    import normal_exports
    from result_semantics import order_quantity,order_amount
    from version_info import MODEL_VERSION
    from hashlib import sha256
    from work_repository import dumps
    win=ui.win
    day=win.job_day
    def prior():
        return dict(order=win.orders.get(day,'S1'),job=win.work_repository.get_job(day),
                    export=sha256((ui.root/'history.xlsx').read_bytes()).hexdigest())
    before=prior()
    assert before['order'] and before['job']
    model={}
    def stats(r):
        assert not r['issues'] and not r['model_errors'] and len(r['complete'])==3,(r['phase'],r['model_errors'],r['coverage'])
        model['estimate']={s+':'+k:{f:data[f] for f in ('original','proposed','new','net','cost','saving')}
                         for (s,k),data in r['details'].items()}
    if case=='Model':
        def exact(d):
            ui.click(d.full)
            ui.snapshot(d,'整店测算',{'新增':6})
            stats(d.review)
        example(ui,'对照',{'新增':6},commit=True,more=exact)
    else:
        def configure(d):
            ui.fill(d.who,'隔离验收','经办人')
            ui.fill(d.reason,'回归样本','经营原因')
            def stores(w):
                ui.click(w.picker.all_matches)
                ui.click(next(b for b in w.findChildren(QPushButton) if b.isVisible() and b.text()=='确认选择'))
            ui.modal(lambda:ui.click(d.store_btn),'选择门店',stores)
            ui.wait(lambda:not d.resolving and len(d.j.stores)==3,'选择门店')
            def skus(w):
                ui.wait(lambda:not w.browser.query_pending and len(w.browser.keys)==2,'两款商品')
                ui.click(next(b for b in w.findChildren(QPushButton) if b.isVisible() and b.text()=='勾选筛选'))
                ui.click(w.choose)
            ui.modal(lambda:ui.click(d.product_btn),'sharedProductPicker',skus)
            ui.wait(lambda:not d.resolving and len(d.j.active)==6,'店品范围')
            ui.fill(d.lo,'12','下限')
            ui.click(d.apply)
            ui.wait(lambda:d.review and len(d.review['proposal']['changes'])==6,'手工方案',60)
            ui.click(d.measure)
            ui.wait(lambda:d.review and d.review['phase']=='exact' and not d.trial_active,'手工测算',90)
            stats(d.review)
            ui.image(d,'手工设量')
            def save(w):
                ui.image(w,'核对手工')
                ui.click(w.save)
            ui.modal(lambda:ui.click(d.save),'productStrategyPreview',save)
            assert d.closed,d.note.original
        ui.modal(lambda:ui.click(ui.m.action_btn[jobs.ADD]),'strategyConfiguration',configure)
    ui.wait(lambda:ui.m.ready and len(ui.m.records)==6,'六条正式规则')
    ui.image(win,'生效策略')
    settings={s:dict(r['effective_settings']) for s,r in win.results.items()}
    with closing(win.work_repository.connect()) as db:
        product_strategies.attach(db,settings,day)
    results={s:calculate_store(win.loaded,s,opt,win.profile) for s,opt in settings.items()}
    model['actual']={s+':'+x['E']:dict(qty=order_quantity(x),money=order_amount(x),
                        why=normal_exports.decision(x),reason=x.get('_product_holding',{}).get('reason'))
                    for s,r in results.items() for x in r['rows']}
    assert len(model['actual'])==6
    for k,x in model['actual'].items():
        assert x['qty']==model['estimate'][k]['proposed'],(x,model['estimate'][k])
    assert before==prior()
    model['history']=before['export']
    model['history_unchanged']=True
    dump(ui.root/'daily.json',model)
    ui.report['daily']=json.loads(json.dumps(model,default=str))
    ui.click(ui.m.tabs[2])
    ui.wait(lambda:ui.m.ready and len(ui.m.lookup)==6,'回看版本')
    ui.image(win,'六条历史')
