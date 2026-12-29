"""Opt-in tests in the isolated workbench. UI actions, observable state and explicit fault barriers."""
from collections import Counter
from pathlib import Path
import json
import os
import time

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QPushButton, QTableView
from PySide6.QtTest import QTest

from strategy_import_smoke import Route, dump, TITLE
from product_strategy_ui import TAB


def control(parent,name):
    candidates=[x for x in parent.findChildren(QPushButton) if x.isVisible() and (x.text() or x.accessibleName())==name]
    assert len(candidates)==1,(name,[x.text() for x in parent.findChildren(QPushButton) if x.isVisible()])
    return candidates[0]


class Stores(Route):
    def barrier(self, **extra):
        dump(self.root/'barrier.json',dict(stage=self.case,pid=os.getpid(),at=time.time(),**extra))
        # Stop only from an external controller after it verifies the process, command and QA path.
        for _ in range(600):
            time.sleep(.1)
        raise RuntimeError('隔离故障注入超时')

    def sheet(self,btn,name):
        def enter(dialog):
            self.file(control(dialog,'选择文件'),'选择文件',self.root/'in'/(name+'.xlsx'))
            self.click(dialog.go)
        self.modal(lambda:self.click(btn),'选择翱象门店目录',enter)

    def sync(self,name):
        page=self.page
        def visit(dialog):
            def choose():
                self.sheet(control(dialog,'导入目录并同步'),name)
            if name=='dirMinus':
                self.select(dialog.mode,1)
                self.modal(choose,'interactionReview',lambda d:self.click(control(d,'确认完整同步')))
            else:
                choose()
            self.image(dialog,name)
            self.log('目录',name,note=dialog.result.original)
            self.click(control(dialog,'关闭'))
        self.modal(lambda:self.click(control(page,'同步门店目录')),'storeDirectorySync',visit)
        snap=page.snapshot
        rec=dict(directory=len(snap['directory']),profiles=len(snap['profiles']),configs=len(snap['configs']),
                 pending=len(snap['pending']),name=snap['directory'].get('0001'),
                 revision={k:p['revision'] for k,p in snap['profiles'].items()},
                 result=snap['association']['result'],version=(snap['directory_file'] or {}).get('version',''))
        self.report.setdefault('synced',[]).append(rec)
        return rec

    def dialog_rows(self,action,title,label):
        def observe(dialog):
            table=dialog.findChild(QTableView)
            self.image(dialog,label)
            model=table.model()
            self.report[label]=[[str(model.index(i,j).data() or '') for j in range(model.columnCount())]
                                for i in range(model.rowCount())]
            self.click(control(dialog,'关闭'))
        self.modal(action,title,observe)

    def detail(self,code,*,orders=False,enter=False):
        page=self.page
        self.fill(page.filters['query'],code,'搜索门店')
        self.wait(lambda:len(page.board.model.keys)==1 and code in page.board.model.keys,code)
        self.cell(page.table)
        assert page.board.current()==code
        def observe(dialog):
            self.report['profile']=dict(code=dialog.code,revision=dialog.profile['revision'],note=dialog.identity.text())
            self.image(dialog,'完整档案')
            if orders:
                title='本店订单与履约进度'
                self.dialog_rows(lambda:self.click(control(dialog,'订单与履约进度')),title,'本店订单')
                assert self.report['本店订单'],code
            for title in ('补货配置','商品经营与准入','履约资料','经营档案'):
                self.click(dialog.tabs.controls[title],title)
                self.image(dialog,title)
            self.click(control(dialog,'查看商品经营策略' if enter else '关闭'))
        self.modal(lambda:self.click(page.detail_button),'storeCompleteProfile',observe)
        if enter:
            self.wait(lambda:'parameters' in self.win.configuration_scenes and TAB in self.win.configuration_scenes['parameters'].tabs.views,'从档案进入本店策略')
            self.m=self.win.configuration_scenes['parameters'].tabs.views[TAB]
            self.wait(lambda:self.m.ready and self.m.manager.data and not self.m.manager.loading,'本机目录就绪',120)
            self.image(self.win,'本店商品策略')

    def timing(self):
        page=self.page
        records=[]
        for i in range(4):
            start=time.perf_counter()
            self.click(control(page,'刷新本地'))
            self.app.processEvents()
            records.append(('本地刷新',(time.perf_counter()-start)*1000))
        for n in range(40):
            idx=page.table.model().index(n,1)
            page.table.scrollTo(idx)
            box=page.table.visualRect(idx)
            self.focus(page.table,'切换门店')
            start=time.perf_counter()
            QTest.mouseClick(page.table.viewport(),Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,box.center())
            self.app.processEvents()
            records.append((page.board.current(),(time.perf_counter()-start)*1000))
        self.report['响应毫秒']=records
        assert len(set(s for s,_ in records[4:]))==40,records

    def profiles(self):
        import store_reconcile
        case=self.case
        self.click(self.win.navigation.buttons['stores'],'门店档案')
        page=self.page=self.win.store_profile_scene
        self.wait(lambda:page.snapshot,'档案就绪',60)
        self.image(self.win,'初始状态')
        if case=='Sequence':
            a=self.sync('dirFirst')
            assert a['profiles']==a['result']['created']==2 and not a['configs']
            b=self.sync('dirFirst')
            assert b['revision']==a['revision'] and b['result']['created']==0
            c=self.sync('dirPlus')
            assert c['result']['created']==1 and c['profiles']==3
            renamed=self.sync('dirRename')
            assert renamed['revision']==c['revision'] and renamed['name']=='甲店新名'
            removed=self.sync('dirMinus')
            assert removed['pending']==1 and removed['profiles']==3 and removed['directory']==2
            back=self.sync('dirRename')
            assert back['revision']==c['revision'] and not back['pending']
            bad=self.sync('dirBroken')
            message=next(x['note'] for x in reversed(self.events) if x['action']=='目录')
            assert bad==back and '失败' in message,self.events[-5:]
            self.image(self.win,'保护原目录')
        elif case in ('Paused','NoProfile'):
            original=store_reconcile._project
            def inject(db,item,*rest):
                if case=='NoProfile':
                    raise RuntimeError('隔离注入 · 关联暂不可写')
                if item['code']=='X0161':
                    self.barrier(item=item['code'])
                return original(db,item,*rest)
            store_reconcile._project=inject
            try:
                snap=self.sync('dirFirst' if case=='NoProfile' else 'dirLarge')
                assert case=='NoProfile' and not snap['profiles'] and snap['directory']==2
                self.detail('0001',enter=True)
                assert self.report['profile']['revision']==0
                def audit(d):
                    self.enter(d,'identity',reason='')
                    self.snapshot(d,'经营字段缺失仍可建策略',{'新增':1})
                    self.save(d)
                self.open(audit)
            finally:
                store_reconcile._project=original
        else:
            expected={'Upgrade':179,'Reload':333,'AfterProfile':2,'AfterRename':3,'Old':179}[case]
            def ready():
                if len(page.snapshot['profiles'])>=expected and page.snapshot.get('association',{}).get('result',{}).get('done'):
                    return True
                return False
            limit=time.monotonic()+110
            while not ready() and time.monotonic()<limit:
                QTest.qWait(850)
                if not self.win.isEnabled():continue
                self.click(control(page,'刷新本地'))
            assert ready(),page.directory_note.original
            self.report['summary']=dict(adoption=page.snapshot['association']['result'],
                directory=len(page.snapshot['directory']),profiles=len(page.snapshot['profiles']),outside=len(page.snapshot['pending']),
                configs=len(page.snapshot['directory'].keys() & page.snapshot['configs'].keys()))
            self.image(self.win,'自动关联完成')
            self.dialog_rows(lambda:self.click(control(page,'查看关联结果')),'门店资料关联结果','关联结果')
            if case=='Upgrade':
                self.timing()
                self.detail('CXTYX20260915',orders=True,enter=True)
            if case in ('AfterProfile','AfterRename'):
                if case=='AfterProfile':
                    assert self.sync('dirRename')['profiles']==3
                self.detail('0001',enter=True)
                self.proof()
            if case=='Reload':
                assert self.report['summary']['adoption']['created']==333

    def inspect(self,d,title):
        self.image(d,title)
        assert d.review and d.step in (3,4),(title,d.message.text())
        r=d.review
        p=r.get('division') or r['store_partition']
        data=dict(token=r['token'],job=d.j.uid,active=len(d.j.active),original=len(d.j.rows),
                  approved=len(p['keys']),normal=len(p['stores']),held=p['held'],blocked=len(p['errors']),
                  waiting=p['delayed'],counts=dict(r['counts']),issues=len(r['issues']),message=d.message.text(),
                  text=d.info.text(),mode=d.step,phase=r['phase'],sealed=r['seal'])
        assert sum(data['counts'].values())==len(r['keys'])
        assert data['approved']+data['blocked']+data['waiting']==data['active']
        self.reviews[title]=data
        dump(self.root/(self.case+'-'+title+'.json'),dict(data,ledger=r['ledger'],edits=d.j.edits))
        return data

    def confirm(self,d,repeat=False):
        assert d.step==4 and d.next_btn.isEnabled(),d.message.text()
        if repeat:
            def double():
                self.report['second_locked']=not d.next_btn.isEnabled()
                QTest.mouseClick(d.next_btn,Qt.MouseButton.LeftButton)
            QTimer.singleShot(1,double)
        self.click(d.next_btn)
        if not d.saved:self.image(d,'保存受阻')
        assert d.saved,d.message.text()
        if repeat:assert self.report['second_locked']
        self.report['receipt']=self.m.receipt



    def protect_directory(self):
        self.click(self.win.navigation.buttons['stores'],'门店档案')
        page=self.page=self.win.store_profile_scene
        self.wait(lambda:page.snapshot,'打开门店档案')
        self.sync('dirPlus')
        self.sync('one')
        snap=page.snapshot
        assert len(snap['directory'])==3 and snap['directory']['0001']=='甲店新名'
        self.image(self.win,'单店增量表外保留')

        def change(dialog):
            def complete():
                self.sheet(control(dialog,'导入目录并同步'),'one')
            def preview(confirmation, click):
                table=confirmation.findChild(QTableView)
                assert table.model().rowCount()==2
                self.image(confirmation,click+'影响')
                self.click(control(confirmation,click))
            self.select(dialog.mode,1)
            self.modal(complete,'interactionReview',lambda d:preview(d,'取消'))
            assert len(page.snapshot['directory'])==3
            self.modal(complete,'interactionReview',lambda d:preview(d,'确认完整同步'))
            assert len(page.snapshot['directory'])==1 and len(page.snapshot['pending'])==2
            self.image(dialog,'明确同步一店')
            def restore(d):
                self.image(d,'恢复范围')
                self.click(control(d,'恢复上次目录'))
            self.modal(lambda:self.click(dialog.restore),'interactionReview',restore)
            assert page.snapshot['directory']==snap['directory']
            assert page.snapshot['profiles']==snap['profiles']
            self.report['restored']=dict(size=len(page.snapshot['directory']),
                                         revisions={c:p['revision'] for c,p in page.snapshot['profiles'].items()})
            self.image(dialog,'恢复目录档案不改')
            self.click(control(dialog,'关闭'))
        self.modal(lambda:self.click(control(page,'同步门店目录')),'storeDirectorySync',change)

    def historical(self, case):
        """Drive existing widgets on a signed-off, isolated regression fixture."""
        from PySide6.QtWidgets import QLineEdit
        proof = json.loads((self.root/'history.json').read_text('utf8'))
        if case in ('HistoryList','HistoryReopen'):
            self.click(self.win.navigation.buttons['stores'],'门店档案')
            page=self.page=self.win.store_profile_scene
            self.wait(lambda:page.snapshot,'打开门店档案')
            limit=time.monotonic()+45
            while len(page.snapshot['profiles']) < proof['profile'] and time.monotonic()<limit:
                QTest.qWait(500)
                self.click(control(page,'刷新本地'))
            snap=page.snapshot
            self.report['projection']=dict(directory=len(snap['directory']),profiles=len(snap['profiles']),
                local=sorted(c for c,i in snap['continuity'].items() if i.get('local')),
                pending=[i['code'] for i in snap['pending']],status=page.directory_note.original)
            self.image(self.win,'本机历史补档')
            assert len(snap['profiles'])==proof['profile'],self.report['projection']
            assert len(snap['directory'])==1
            self.dialog_rows(lambda:self.click(control(page,'查看关联结果')),'门店资料关联结果','补档依据')
            return
        self.click(self.win.navigation.buttons['parameters'],'补货策略中心')
        page=self.win.configuration_scenes['parameters']
        self.click(page.tabs.controls[TAB],'商品经营策略')
        self.m=page.tabs.views[TAB]
        self.wait(lambda:self.m.ready and self.m.manager.data and not self.m.manager.loading,'有效策略',150)
        self.image(self.win,'有效策略')
        if case=='HistoryCheck':
            self.proof()
            return

        def skip(d,reason,count):
            self.click(d.none_btn)
            self.select(d.group,d.group.findData(reason))
            assert len(d.visible_keys)==count,(reason,len(d.visible_keys))
            self.click(d.all_btn)
            self.select(d.action,1)
            def hold(w):
                edit=w.findChild(QLineEdit)
                self.fill(edit,'本机回归保留原值，待核'+reason,'原店原品保护')
                self.image(w,'独立跳过'+reason)
                QTest.keyClick(edit,Qt.Key.Key_Return)
            self.modal(lambda:self.click(d.apply),d.action.currentText(),hold)

        def visit(d):
            if case in ('HistoryRepeat','HistoryMix','HistoryLate'):
                self.enter(d,'repeat',reason='本机隔离验收')
                r=self.inspect(d,'重导对照')
                if case=='HistoryRepeat':
                    assert r['counts']=={'无变化':19461},r
                if case=='HistoryLate':
                    assert r['counts']=={'更新':12,'无变化':19449},r
                if case=='HistoryMix':
                    assert r['counts']=={'新增':779,'更新':64,'待处理':32,'无变化':12},r
                    self.dialog_rows(lambda:self.click(d.store_issues),'按店核对待处理原因','原表异常')
                    skip(d,'商品身份',30)
                    skip(d,'上下限冲突',2)
                    self.click(d.next_btn)
                    self.inspect(d,'两表同店交集')
                    self.confirm(d,True)
                    return
                self.click(d.exit_btn)
                return
            assert d.j.uid==proof['uid'] and d.j.source['file']['sha']==proof['digest']
            assert not (self.root/'in/repeat.xlsx').exists()
            first=self.inspect(d,'重启读回')
            assert first['original']==proof['size']
            self.click(d.retry)
            again=self.inspect(d,'原位重新核对')
            assert first['counts']==again['counts']
            assert not any(x['group']=='门店身份' for x in d.review['ledger'].values())
            if case=='HistoryBlock':
                self.click(d.exit_btn)
                return
            if case=='HistorySmall':
                assert again['counts']=={'待处理':835,'更新':52},again
                self.click(d.back)
                self.fill(d.fields['reason'],'本机隔离验收','隔离统一经营原因')
                self.click(d.next_btn)
                checked=self.inspect(d,'保留真实异常')
                assert checked['counts']=={'待处理':32,'新增':803,'更新':52},checked
                self.dialog_rows(lambda:self.click(d.store_issues),'按店核对待处理原因','按店看原因')
                reasons=self.report['按店看原因']
                assert len(reasons)<10 and sum(int(r[2]) for r in reasons)==32
                skip(d,'商品身份',30)
                skip(d,'上下限冲突',2)
                small=self.inspect(d,'保留冲突原值')
                assert small['counts']=={'跳过':32,'新增':803,'更新':52},small
                self.click(d.exit_btn)
                return
            if case=='HistorySave':
                assert again['counts']=={'跳过':32,'新增':803,'更新':52},again
                assert len(d.j.edits)==32
            elif case=='HistoryLarge':
                assert again['counts']=={'新增':18390,'更新':1071},again
                assert d.review['rescheduled']==1071
                self.select(d.group,d.group.findData('改期'))
                self.image(d,'保留原编号更新期间')
                self.select(d.group,0)
            else:
                raise AssertionError(case)
            self.click(d.next_btn)
            self.inspect(d,'确认全表')
            self.confirm(d,True)
        self.open(visit,case not in ('HistoryRepeat','HistoryMix','HistoryLate'))

    def imports(self):
        case=self.case
        self.click(self.win.navigation.buttons['parameters'],'补货策略中心')
        page=self.win.configuration_scenes['parameters']
        self.click(page.tabs.controls[TAB],'商品经营策略')
        self.m=page.tabs.views[TAB]
        self.wait(lambda:self.m.ready and self.m.manager.data and not self.m.manager.loading,'进入策略列表',150)
        self.image(self.win,'策略清单')
        if case=='Recovered':
            return self.proof()
        big=case in ('Part','Finish','Fresh','Reapply','Inspect')
        config=json.loads((self.root/'frozen_m.json').read_text('utf8'))
        def run(d):
            if case=='Finish':
                r=self.inspect(d,'重开剩余')
                assert r['active']==config['pending'] and len(r['held'])==2,r
                def seen(w):
                    self.image(w,'已办回执')
                    self.click(control(w,'返回管理'))
                self.modal(lambda:self.click(d.handled),'原导入回执 · 已正式保存',seen)
                self.sheet(d.directory,'dirAll')
                r=self.inspect(d,'补齐目录后')
                assert r['active']==r['approved']==config['pending'] and not r['issues'],r
                self.click(d.next_btn)
                self.inspect(d,'核对剩余门店')
                self.confirm(d,True)
                return
            if case=='Transfer':
                self.enter(d,'wrong',mode=5,run=False)
                self.fill(d.fields['scope'],'企业不符隔离','不同企业')
                self.click(d.next_btn)
                self.report['blocked']=d.message.text()
                assert d.step==1 and not d.saved and '企业' in d.message.text(),d.message.text()
                self.image(d,'企业不符')
                self.click(d.exit_btn)
                return
            if case not in ('Continue','ResumeBefore'):
                name={'Change':'later','Again':'small','Fresh':'big','Reapply':'big','Inspect':'big'}.get(case,'big' if big else 'small')
                self.enter(d,name,reason='')
            if case in ('Reapply','Again'):
                self.image(d,'查原作业')
                self.report['blocked']=d.message.text()
                assert d.step==1 and not d.saved and '原表已办理' in d.message.text(),d.message.text()
                self.click(d.exit_btn)
                return
            if case=='Identity':
                info=self.inspect(d,'冲突隔离')
                assert 'S001' in info['held'] and 'S003' not in info['held'],info
                assert any(r['group']=='门店身份' for r in d.review['ledger'].values())
                self.click(d.exit_btn)
                return
            if case in ('Change','Fresh'):
                info=self.inspect(d,'正常预览')
                assert not info['issues']
                self.click(d.next_btn)
                self.confirm(d)
                return
            first=self.inspect(d,'待核清单')
            if case=='Continue':
                assert first['active']==2 and first['blocked']==1 and first['waiting']==1
                self.click(d.exit_btn)
                return
            if big:
                assert first['original']==19461 and first['blocked']==config['pending'] and first['normal']==40,first
            else:
                assert (first['approved'],first['held'],first['blocked'],first['waiting'])==(2,['S002'],1,1),first
            self.select(d.group,d.group.findData('待核门店'))
            assert len(d.visible_keys)==first['blocked']+first['waiting']
            self.image(d,'同店暂缓')
            self.click(d.partial)
            scope=self.inspect(d,'正常门店')
            assert d.step==4 and not scope['issues'] and not any(row['store'] in first['held'] for row in d.review['ledger'].values()),scope
            if case=='Double':
                def second(other):
                    self.enter(other,'small',reason='')
                    self.click(other.partial)
                    self.inspect(other,'窗口二')
                    self.confirm(other)
                self.modal(lambda:self.click(self.m.import_btn,'第二窗口核对'),TITLE,second)
                self.click(d.next_btn)
                self.image(d,'并发保护')
                self.report['conflict']=d.message.text()
                assert '原表已办理' in d.message.text() and not d.saved,d.message.text()
                self.click(d.exit_btn)
                return
            if case in ('Before','After'):
                import strategy_job
                import strategy_store_scope
                target,key=(strategy_store_scope,'advance') if case=='Before' else (strategy_job,'commit')
                original=getattr(target,key)
                dump(self.root/'precommit.json',self.report)
                def stop(*args,**kwargs):
                    value=original(*args,**kwargs)
                    self.barrier(token=scope['token'],job=scope['job'])
                    return value
                setattr(target,key,stop)
                try:self.confirm(d)
                finally:setattr(target,key,original)
                return
            if case=='Split':
                self.click(d.back)
                again=self.inspect(d,'返回完整范围')
                assert again['active']==first['active'] and d.step==3
                self.click(d.partial)
                self.inspect(d,'二次确认范围')
            if case=='Inspect':
                self.click(d.exit_btn)
                return
            self.confirm(d,True)
        self.open(run,case in ('Continue','Finish','ResumeBefore'))
        if case not in ('Again','Reapply','Continue','Transfer','Identity','Inspect'):
            self.proof()


def exercise(app,win,root,case,report,modal,wait,shot):
    assert (root/'in').is_dir() and (root/'frozen_m.json').is_file()
    win.showMaximized()
    ui=Stores(app,win,root,case,report,modal,wait,shot)
    try:
        if case=='SafeCatalog':
            ui.protect_directory()
        elif case.startswith('History'):
            ui.historical(case)
        elif case in ('Sequence','Paused','NoProfile','Upgrade','Reload','AfterProfile','AfterRename','Old'):
            ui.profiles()
        else:
            ui.imports()
    finally:
        ui.tick.stop()
        report.update(seconds=round(time.perf_counter()-ui.t0,3),pulse_ms=ui.gaps,
                      dpi=win.devicePixelRatioF(),day=win.job_day)
