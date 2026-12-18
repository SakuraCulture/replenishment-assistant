"""Window exercises. Only the data-isolated product strategy test entry imports this module."""
import json
import contextlib
from hashlib import sha256
from threading import Event
from unittest.mock import patch

from joined_filter import Rule, Group
from strategy_cycle_smoke import QTest, read_connection, ARCHIVE, unpack, ADD, drafts, plain, Driver, boundary_inputs


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    case = mode.removeprefix('review')
    win.showMaximized()
    QTest.qWait(100)
    ui = Driver(root,report,modal,check,wait,shot)
    m = boundary_inputs(win,day,'guardrails',ui)
    exercise_review(ui,win,m,repo,case)
    ui.finish()


def exercise_review(ui,win,m,repo,case):
    import strategy_configure as conf
    import strategy_job as job
    import strategy_trial_queue as task
    events=ui.report['supplemental']=[]
    def log(**k):events.append(plain(k))
    calls=[]
    if case=='history':
        from datetime import date,timedelta
        day=(date.fromisoformat(win.job_day)-timedelta(days=2)).isoformat()
        def audit(s):return {'files':[{'path':'QA/'+s,'verified_stores':{s:{'days':[day]}}}]}
        data=win.loaded
        raw=dict(data,import_audit={'files':[audit(s)['files'][0] for s in win.results]})
        saved_rows={s:dict(v,import_audit=audit(s)) for s,v in win.results.items()}
        win.work_repository.save_job(day,dict(schema=1,day=day,model_version='QA',loaded=raw,input_dirty=False,
            profile=win.profile,states={s:dict(name=n,state='已完成') for s,n in data['stores'].items()},results=saved_rows))
    if case in ('blank','history'):
        win.loaded=None;win.results={}
    if case=='limits':
        win.loaded=None
        def row(shop,sku):return next(r for r in win.results[shop]['rows'] if r['E']==sku)
        row('QA01','000001').update(K=3,L=2)
        row('QA01','000002').update(K=-3,L=2)
        row('QA02','000001').update(K=0,L=0)
        row('QA02','000002').update(K=1,L=None)
        row('QA03','000001').update(K=None,L=0)
        row('QA03','000002').update(K=1,L=2,BD=None)
    original=conf.run_review
    def measure(*args,**kw):
        calls.append((args[0].rev,len(args[1]),bool(kw.get('exact'))))
        return original(*args,**kw)
    def inspect_records():
        with contextlib.closing(read_connection(repo.path)) as db:
            records=[unpack(row[0]) for row in db.execute(f'SELECT details FROM {ARCHIVE}')]
        return records
    def exercise(d):
        ui.typed(d.who,'QA-extra','填写经办人')
        ui.typed(d.reason,'floor','配置理由')
        ui.choose_all(d,3,2)
        def set_to(low,high=None):
            ui.typed(d.lo,str(low),'输入下限')
            if high is not None:ui.typed(d.hi,str(high),'输入上限')
            ui.click(d.apply)
        def done(title='点击最终确认'):
            def confirm(x):
                ui.shot(case+'-核对范围',x)
                ui.click(x.save,title)
            ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
            assert d.closed,d.note.original
        if case in ('history','expired'):
            set_to(8)
            r=ui.ready(d,'先核资料')
            if case=='history':
                from strategy_sources import counts,TITLES
                assert counts(r).get(TITLES[2])==3,counts(r)
                def panel(v):
                    ui.modal(lambda:ui.click(v.historical),'strategyHistoryStock',lambda view:(ui.shot('历史库存',view),view.accept()))
                    v.accept()
                ui.modal(lambda:ui.click(d.sources),'strategyTrialSources',panel)
                log(history=day,counts=counts(r))
            else:
                r=ui.exact(d,'完成原方案精算')
                assert len(r['complete'])==3
                log(before_net=r['summary']['net'])
                win.results={}
                win.loaded=None
                ui.click(d.recalc)
                r=ui.ready(d,'依据不足，原结果失效')
            ui.check(not r['complete'] and r['summary']['net'] is None and r['summary']['stock_unknown']==6 and d.save.isEnabled(),
                     '不沿用历史金额或过期精算金额，合法配置仍可保存')
            done()
            result=inspect_records()
            ui.check(len(result)==1 and len(repo.list())==6 and result[0]['impact']['net'] is None and not result[0]['measured'],
                     '回执不写失效金额，保存六条有效策略')
            log(impact=result[0]['impact'],measured=result[0]['measured'])
        elif case=='blank':
            set_to(8)
            r=ui.ready(d,'全无资料')
            ui.check(not r['complete'] and not r['issues'] and r['summary']['cover_value'] is None and
                     r['summary']['net'] is None and len(r['pairs'])==3 and r['summary']['stock_unknown']==6 and d.save.isEnabled(),
                     '无日常库存也可核对明确组合，六组金额待核')
            log(summary=plain(r['summary']))
            import product_strategy_ui as pui
            orig=pui.save_checked
            def accepted(*a,**k):
                result=orig(*a,**k)
                log(simulate='数据库已提交，模拟回执丢失')
                raise TimeoutError('已提交后中断回执')
            evidence={}
            commit=conf.commit
            def recorded(*a,**k):
                evidence['args']=a
                return commit(*a,**k)
            with patch.object(pui,'save_checked',accepted),patch.object(conf,'commit',recorded):
                done()
            args=evidence['args']
            before=inspect_records()
            same=job.commit(*args)
            ui.check(len(same[0])==len(repo.list())==6 and len(before)==1 and before==inspect_records(),
                     '原令牌确认只读查回。重放仍为六条策略和一份提交凭据')
            log(token=args[1]['token'],versions=len(repo.list()),ledger=len(before),replay_ledger=len(inspect_records()))
        elif case=='limits':
            set_to(18,20)
            r=ui.ready(d,'初始上限与步长')
            a,b,c,e,f,g=(r['details'][s,k] for s in ('QA01','QA02','QA03') for k in ('000001','000002'))
            log(examples=[plain(z) for z in [a,b,c,e,f,g]])
            ui.check((a['gap'],a['required'],a['capacity'],a['cover'],a['projected'],a['missed'])==(13,18,12,12,17,1) and d.save.isEnabled(),'上限 20 与步长 6，保障量 12，补后 17，缺 1，合法可存')
            ui.check(c['position']==0 and c['gap']==18 and all(z.get('position') is None and z.get('gap') is None for z in [e,f])
                     and g['cover'] is None and g['gap']==15,'库存零值、两侧缺失、缺步长分别保留')
            ui.tab(d,3);ui.shot('上限及未知',d);ui.tab(d,0)
            set_to(6)
            b=ui.ready(d,'负库存缺口')['details']['QA01','000002']
            ui.check((b['position'],b['gap'],b['required'],b['cover'])==(-1,7,12,12),'负库存位置 -1 据实算缺 7，步长 6 需 12')
            set_to(0,0)
            b=ui.ready(d,'零下限与零上限')['details']['QA01','000002']
            ui.check(b['gap']==1 and b['cover']==0 and b['capacity']==0,'零下限不追加，零上限停止追加')
            set_to(18,18)
            r=ui.ready(d,'等值上下限')
            ui.check(not r['issues'] and d.save.isEnabled(),'下限等于上限允许')
            ui.direct(d.table,0,7,12)
            ui.wait(lambda:d.j.rev!=r['key'][1],'一组改为矛盾上限')
            r=ui.ready(d,'冲突依行拦截')
            ui.check(len(r['issues'])==1 and not d.save.isEnabled() and not repo.list(),'仅矛盾组合被列明，禁止全单保存')
            ui.shot('冲突',d)
            ui.tick(d.table,1)
            ui.check(d.save_marked.isEnabled(),'另选合法行可单独核对')
            ui.modal(lambda:ui.click(d.save_marked),'productStrategyPreview',lambda x:ui.click(x.save))
            ui.wait(lambda:len(repo.list())==1,'仅一组用户明确选中且合法的目标生效')
            ui.check(len(inspect_records())==1 and len(drafts(repo))==1,'其他行及矛盾行保留原草稿')
        elif case=='views':
            for z in (2,3,5,8):set_to(z)
            r=ui.ready(d,'最后一次改动才测算')
            log(rapid=calls[:])
            ui.check(len(calls)==1 and all(int(e['minimum'])==8 for e in d.j.edits.values()),'2、3、5、8 连改只跑一次最终校验')
            r=ui.exact(d,'主动精算末值 8')
            n=len(calls)
            sig=lambda:sha256(json.dumps(sorted(d.changes())).encode()).hexdigest()
            orig=sig()
            ui.tick(d.table,0);ui.tick(d.table,5);marks=set(d.marked)
            ui.typed(d.search,'G1','只看 G1')
            ui.wait(lambda:len(d.filtered)==4,'搜索两店')
            bar=d.joined.active
            bar.apply(Group((Rule('sku','in',('000001',)),Rule('minimum','eq',('8',)))))
            ui.wait(lambda:len(d.filtered)==2,'商品与拟下限组合')
            ui.check(len(d.visible_marks())==1 and marks==d.marked and orig==sig(),'组合筛选不改变待改行及勾选')
            ui.shot('组合筛选和跨范围勾选',d)
            bar.undo_last()
            ui.wait(lambda:len(d.filtered)==4,'撤销组合筛选')
            ui.typed(d.search,'','清除检索')
            ui.wait(lambda:len(d.filtered)==6,'完整配置视图')
            for i in (1,2,3,0):ui.tab(d,i)
            ui.header(d.table,'新下限')
            QTest.qWait(730)
            ui.check(len(calls)==n and d.marked==marks and sig()==orig and d.review is r,
                '切汇总、组合筛选、撤销、排序未启动校验，待改行和勾选相同')
            for field,v in [(d.reason,'revised'),(d.name,'activity1'),(d.who,'QA-other')]:
                ui.typed(field,v,v);QTest.qWait(875)
                new=ui.ready(d,'仅改审计信息 '+v)
                log(field=v,phase=new['phase'],measure=new['summary']['net'],calls={s:t['calls'] for s,t in new.get('audit',{}).items()})
                ui.check(all(not t['calls'] for t in new.get('audit',{}).values()) and sig()==orig and marks==d.marked,'只改 '+v+' 没有调用整店模型或改变范围')
                assert new['summary']['net']==r['summary']['net']
            log(first=orig,last=sig(),marked=sorted(marks),calls=calls)
            ui.shot('审计信息变化后',d)
            ui.click(d.cancel_marks)
            done()
        elif case in ('late','running'):
            set_to(8,24)
            r=ui.ready(d,'已核配置')
            unlock=Event();started=Event()
            old=task.Trial.run
            def hold(t):
                started.set()
                if not unlock.wait(75):
                    t.error='测试控制超时';t.finished.set();return
                old(t)
            with patch.object(task.Trial,'run',hold):
                ui.click(d.measure)
                ui.wait(started.is_set,'精算已受理，控制返回时间')
                trial=d.trial
                try:
                    if case=='running':
                        ui.check(d.save.isEnabled() and d.trial_active,'精算尚未返回，合法目标可以单独核对')
                        done()
                        before=inspect_records()
                        ui.check(len(before)==1 and not before[0]['measured'] and before[0]['impact']['net'] is None,
                                 '保存时未把后台未返回金额纳入回执')
                    else:
                        set_to(11)
                        latest=ui.ready(d,'新草稿到达')
                        assert latest['key']!=r['key']
                        trial.update(dict(counts={'running':3},wait='旧进度',done=0,total=3,idle=0,elapsed=0))
                        trial.error='迟到旧任务错误'
                finally:unlock.set()
                ui.wait(trial.finished.is_set,'迟到请求收尾')
                QTest.qWait(400)
            if case=='running':
                ui.check(before==inspect_records() and len(repo.list())==6,'迟到回执不补写审计，无重复策略')
                log(saved=before[0]['stage'],measured=before[0]['measured'],count=len(repo.list()))
            else:
                ui.check(trial.cancel.is_set() and d.review is latest and not d.trial_active and
                         '旧进度' not in d.fin.original and '迟到旧任务错误' not in d.note.original,
                         '旧精算进度和失败均未污染新修订')
                log(cancel=trial.cancel.is_set(),old_rev=trial.rev,current=d.j.rev)
                done()
        elif case=='future':
            from datetime import date,timedelta
            from PySide6.QtWidgets import QLabel
            tomorrow=(date.fromisoformat(d.j.day)+timedelta(days=4)).isoformat()
            d.dates.setCurrentIndex(2)
            ui.typed(d.start,tomorrow,'将来生效')
            set_to(12)
            r=ui.exact(d,'本例只看当前日，不能代表未来日')
            assert r['summary']['net']==0 and not r['issues']
            def confirm(x):
                reminders=[getattr(w,'original',w.text()) for w in x.findChildren(QLabel) if '生效日' in getattr(w,'original',w.text())]
                log(today=d.j.day,effective=tomorrow,reminder=reminders,now=r['summary']['net'])
                ui.check(any('今日数值无法代表未来采购影响' in t for t in reminders),'当前日 0 变化有未来日影响提示')
                ui.shot('未来生效核对',x)
                ui.click(x.save)
            ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
            assert d.closed,d.note.original
            ui.check(len(repo.list())==6 and all(u['start']==tomorrow for u in repo.list()),'六组保存到将来指定生效日')
        else:raise ValueError(case)
    ui.report['case101']=case
    ui.report['entry_proof']='隔离业务窗口自动回放。中断与迟到由测试注入，未接入平台。'
    with patch.object(conf,'run_review',measure):
        ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',exercise)
    ui.wait(lambda:m.ready and (case=='future' or len(m.records)>0),'核对管理台账')
    log(formal=len(repo.list()),drafts=len(drafts(repo)),receipts=len(inspect_records()),reviews=calls)
