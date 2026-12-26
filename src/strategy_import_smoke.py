"""Windows GUI integration cases. Uses the isolated product strategy test application only."""
from collections import Counter
import json
import time
from PySide6.QtCore import Qt,QTimer,QPoint
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication,QLineEdit,QDialogButtonBox,QComboBox,
                                QPushButton,QMessageBox,QFileDialog,QPlainTextEdit)
from product_strategy_ui import TAB
import strategy_job as jobs
import strategy_import as si
from business_ui import Task

LEFT=Qt.MouseButton.LeftButton
NONE=Qt.KeyboardModifier.NoModifier
TITLE='商品经营策略 · 导入 Excel'


def dump(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,default=str),'utf-8')


class Route:
    def __init__(self,app,win,root,case,report,modal,wait,shot):
        self.app,self.win,self.root,self.case=app,win,root,case
        self.report,self.modal,self.wait,self.shot=report,modal,wait,shot
        self.clicks=0
        self.events=report['events']=[]
        self.reviews=report['reviews']={}
        self.t0=time.perf_counter()
        self.tick=QTimer()
        self.tick.timeout.connect(self.pulse)
        self.last=0
        self.gaps=[]
        self.track=set()
        self.tick.start(40)

    def log(self,action,label,**kw):
        self.events.append(dict(at=round(time.perf_counter()-self.t0,4),action=action,label=label,**kw))
        self.report['clicks']=self.clicks

    def pulse(self):
        t=time.perf_counter()-self.t0
        self.gaps.append(round((t-self.last)*1000,2))
        self.last=t
        x=self.app.activeModalWidget()
        if isinstance(x,Task):
            key=x.windowTitle()
            if key not in self.track:
                self.track.add(key)
                self.log('前台',key)
                x.grab().save(str(self.root/(self.case+'-进度-'+str(len(self.track))+'.png')))

    def focus(self,w,name):
        assert w.isVisible() and w.isEnabled(),(name,'不可操作',w.window().windowTitle())
        self.clicks+=1
        self.log('点击',name)

    def click(self,w,title=None):
        name=title or w.text() or w.accessibleName()
        self.focus(w,name)
        t=time.perf_counter()
        QTest.mouseClick(w,LEFT)
        self.log('返回',name,ms=round((time.perf_counter()-t)*1000,2))

    def fill(self,w,text,title):
        self.click(w,title)
        QTest.keyClick(w,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        event=QInputMethodEvent()
        event.setCommitString(str(text))
        QApplication.sendEvent(w,event)
        assert w.text()==str(text),(title,w.text())
        self.log('键入',title)

    def select(self,w,index):
        assert index>=0
        self.click(w,'展开选择')
        QTest.keyClick(w,Qt.Key.Key_Home)
        for _ in range(index):
            QTest.keyClick(w,Qt.Key.Key_Down)
        QTest.keyClick(w,Qt.Key.Key_Return)
        assert w.currentIndex()==index,(w.currentIndex(),index)
        self.log('键盘选择',w.currentText())

    def cell(self,table,i=0,j=1):
        idx=table.model().index(i,j)
        table.scrollTo(idx)
        box=table.visualRect(idx)
        self.focus(table,'原表或清单行')
        QTest.mouseClick(table.viewport(),LEFT,NONE,QPoint(box.left()+10,box.center().y()))

    def image(self,d,label):
        self.log('截屏',label)
        self.shot(self.case+'-'+label,d)

    def file(self,btn,caption,path):
        assert path.resolve().is_relative_to(self.root)
        if path.parent==self.root/'in':
            assert path.is_file(),path
        def browse(w):
            assert isinstance(w,QFileDialog)
            w.setDirectory(str(path.parent))
            self.fill(w.findChild(QLineEdit,'fileNameEdit'),path.name,'文件名')
            assert w.selectedFiles() and path.resolve()==type(path)(w.selectedFiles()[0]).resolve()
            self.log('文件框选择',path.name)
            self.image(w,'文件框-'+path.stem)
            QTest.keyClick(w,Qt.Key.Key_Return)
            if w.isVisible():
                w.accept()
        self.modal(lambda:self.click(btn),caption,browse)

    def snapshot(self,d,label,expect=None):
        self.image(d,label)
        assert d.step>=3 and d.review, (label,d.message.text())
        r=d.review
        data=dict(counts=r['counts'],groups=Counter(x['group'] for x in r['ledger'].values() if x['group']),
                  job=d.j.uid,rev=d.j.rev,token=r['token'],date=d.j.day,file=d.j.source['file'],scope=len(r['keys']),
                  updates=sum(r['counts'][s] for s in ('新增','更新','恢复','停用')),can_save=d.next_btn.isEnabled(),phase=r['phase'],
                  impact=d.impact.text(),message=d.message.text(),header=d.info.text(),selected=len(d.marked),
                  complete=sorted(r['complete']),errors=r.get('model_errors'))
        self.reviews[label]=data
        dump(self.root/(self.case+'-'+label+'.json'),dict(data,ledger=r['ledger'],edits=d.j.edits))
        if expect is not None:
            assert dict(r['counts'])==expect,(data,expect,r['proposal']['notices'][:2])
        assert d.next_btn.isEnabled()==(not r['issues'])
        assert len(d.j.rows)==sum(data['counts'].values())
        return data

    def enter(self,d,file,mode=0,reason='回归样本',run=True):
        if mode:
            self.select(d.mode,mode)
        self.file(d.pick,'选择经营策略文件',self.root/'in'/(file+'.xlsx'))
        self.fill(d.actor,'隔离验收','经办人')
        if mode==5:
            self.fill(d.fields['scope'],'企业甲','本机企业范围')
        elif mode<3 and reason:
            self.fill(d.fields['reason'],reason,'统一经营原因')
        self.image(d,'选表-'+file)
        if run:
            self.click(d.next_btn)

    def save(self,d,repeat=False):
        self.click(d.next_btn)
        assert d.step==4 and d.next_btn.isEnabled(),d.message.text()
        if len(d.j.rows)>500:
            self.fill(d.find,'PYD0002','确认页筛选')
            self.image(d,'确认页筛选')
            self.click(d.find,'清空检索')
            QTest.keyClick(d.find,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(d.find,Qt.Key.Key_Backspace)
            self.click(d.pager.forward)
        self.image(d,'确认全表')
        if repeat:
            def double_click():
                self.clicks+=1
                self.log('防重','连续第二次确认',locked=not d.next_btn.isEnabled())
                QTest.mouseClick(d.next_btn,LEFT)
            QTimer.singleShot(1,double_click)
        self.click(d.next_btn)
        if not d.saved:
            self.image(d,'保存受阻')
        assert d.saved,d.message.text()
        self.report['receipt']=self.m.receipt

    def open(self,fn,resume=False):
        if resume:
            def recover(d):
                self.cell(d.table,0,0)
                self.image(d,'选择未完成')
                self.click(d.resume)
            def continuation(d):
                self.wait(lambda:d.step==3 or d.message.text()!='','重查续办草稿',80)
                fn(d)
            self.modal(lambda:self.modal(lambda:self.click(self.m.reopen),'strategyResume',recover),TITLE,continuation)
        else:
            self.modal(lambda:self.click(self.m.import_btn),TITLE,fn)
        self.wait(lambda:self.m.ready,'更新管理清单')
        if self.m.receipt:
            self.image(self.win,'管理回执')

    def proof(self):
        def dialog(w):
            self.image(w,'查回回执')
            self.report['token']=si.receipts(self.m.repo)[0]
            self.click(next(b for b in w.findChildren(QPushButton) if b.text()=='返回管理'))
        self.modal(lambda:self.click(self.m.last_import),'最近导入回执 · 已正式保存',dialog)

    def repair(self,d):
        self.select(d.group,d.group.findData('上下限冲突'))
        self.click(d.all_btn)
        assert len(d.marked)==97,len(d.marked)
        self.image(d,'勾选冲突')
        self.select(d.action,0)
        def patch(w):
            vals=w.findChildren(QLineEdit)
            assert len(vals)==5
            self.fill(vals[1],2,'修正上限')
            self.image(w,'批量调整')
            self.click(next(x for x in w.findChildren(QPushButton) if x.text()=='应用并核对'))
        self.modal(lambda:self.click(d.apply),'修改所选值',patch)

    def skip(self,d):
        self.select(d.group,d.group.findData('多条候选'))
        self.click(d.all_btn)
        assert len(d.marked)==200 and len(d.visible_keys)==200
        self.select(d.action,1)
        def keep(w):
            self.fill(w.findChild(QLineEdit),'多条原策略，按本机执行','跳过理由')
            self.image(w,'明确保留')
            QTest.keyClick(w.findChild(QLineEdit),Qt.Key.Key_Return)
        self.modal(lambda:self.click(d.apply),d.action.currentText(),keep)


    def export_scope(self):
        m=self.m
        self.click(m.tabs[1])
        self.wait(lambda:m.ready and len(m.lookup)==5797,'来源原策略')
        self.image(self.win,'全部原记录')
        if self.case=='Export2':
            self.click(next(x for x in m.toolbar.findChildren(QPushButton) if x.text()=='勾选筛选结果'))
            self.click(m.pages.forward)
            assert len(m.ticked)==5797
            self.fill(m.search,'PYD0002','缩小范围')
            self.wait(lambda:len(m.lookup)<5797,'存在筛选外勾选')
            def warn(w):
                assert '筛选外' in w.text()
                self.image(w,'筛选外保护')
                w.accept()
            self.modal(lambda:self.click(m.transfer),'商品经营策略',warn)
            self.click(m.search,'恢复范围')
            QTest.keyClick(m.search,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(m.search,Qt.Key.Key_Backspace)
            self.wait(lambda:len(m.lookup)==5797,'核对全部勾选范围')
        def menu():
            self.click(m.transfer)
        def scope(w):
            self.fill(w.findChild(QLineEdit),'企业甲','来源企业范围')
            self.image(w,'导出范围')
            QTest.keyClick(w.findChild(QLineEdit),Qt.Key.Key_Return)
        def send(w):
            self.fill(w.findChild(QLineEdit,'fileNameEdit'),str(self.root/(self.case+'.xlsx')),'清单名')
            self.image(w,'导出交接')
            w.accept()
        self.modal(lambda:self.modal(menu,'导出可应用策略清单',scope),'可应用策略清单',send)
        assert (self.root/(self.case+'.xlsx')).exists()

    def run(self):
        case=self.case
        if case in ('DateStage','DateSave','DateOriginal','DateRepeat'):
            def dates(d):
                if case=='DateOriginal':
                    self.enter(d,'original',reason='')
                    self.snapshot(d,'真实原表',{'新增':54284,'更新':7872,'待处理':328})
                    assert d.review['rescheduled']==7872 and not d.next_btn.isEnabled()
                    self.click(d.totals['待处理'])
                    self.image(d,'身份待核')
                elif case=='DateRepeat':
                    self.enter(d,'repeat',reason='')
                    self.snapshot(d,'防覆盖')
                    assert not d.review['counts']['新增']
                else:
                    expect={'新增':11589,'更新':7871,'跳过':1}
                    self.snapshot(d,'重开',expect)
                    assert d.j.row(4)['reason']=='保留旧稿修正' and d.j.row(5)['_skip']
                    self.click(d.retry)
                    self.snapshot(d,'原位重核',expect)
                    self.select(d.group,d.group.findData('改期'))
                    assert len(d.visible_keys)==d.review['rescheduled']==7871
                    needed=d.table.fontMetrics().horizontalAdvance('2000-12-31 至 2099-12-31')
                    widths=[d.table.columnWidth(d.table.rows.headers.index(h)) for h in ('原期间','拟定期间')]
                    self.log('完整日期宽度','原期间和拟定期间',widths=widths,text_width=needed)
                    self.image(d,'原编号改期')
                    assert min(widths)>=needed+10
                    self.select(d.group,0)
                    if case=='DateSave':
                        self.save(d,True)
                        return
                self.click(d.exit_btn)
            self.open(dates,case in ('DateStage','DateSave'))
            if case=='DateSave':
                self.proof()
            return
        if case in ('UniqueResume','UniqueRepeat','UniqueConflict','UniqueOriginal'):
            def unique(d):
                if case=='UniqueResume':
                    expect={'新增':1000,'跳过':18461}
                    self.snapshot(d,'续办',expect)
                    assert d.j.row(2)['reason']=='旧稿人工修正' and d.j.row(19462)['_skip']
                    self.click(d.retry)
                    self.snapshot(d,'原位重核',expect)
                else:
                    name={'UniqueRepeat':'real','UniqueOriginal':'original','UniqueConflict':'collision'}[case]
                    self.enter(d,name,1,reason='')
                    if case=='UniqueConflict':
                        self.snapshot(d,'重复及冲突',{'待处理':2,'新增':1,'跳过':1})
                        self.click(d.exit_btn)
                        return
                    if case=='UniqueOriginal':
                        self.snapshot(d,'原表核对',{'跳过':67662,'待处理':378})
                        assert {r['store'] for r in d.review['ledger'].values() if r['state']=='待处理'}=={'TEST'}
                        self.click(d.totals['待处理'])
                        self.image(d,'目录外门店')
                        self.click(d.exit_btn)
                        return
                    self.snapshot(d,'重导',{'跳过':19461})
                self.save(d,True)
            self.open(unique,case=='UniqueResume')
            if case in ('UniqueRepeat','UniqueResume'):
                self.proof()
            return
        if case in ('Export','Export2'):
            return self.export_scope()
        if case=='Proof':
            return self.proof()
        if case=='Setup':
            def first(d):
                self.image(d,'首次引导')
                for i in (1,2,3,4,5,0):
                    self.select(d.mode,i)
                    self.image(d,'方式'+str(i))
                self.file(d.template,'商品经营策略简化模板',self.root/'七列.xlsx')
                assert (self.root/'七列.xlsx').is_file(),d.message.text()
                self.click(d.exit_btn)
            return self.open(first)
        if case in ('G1','Again','Rename','G2','G3','CrossAgain','Cross2','Partial','Resume'):
            def large(d):
                if case!='Resume':
                    cross=case in ('G3','CrossAgain','Cross2')
                    self.enter(d,'Export2' if case=='Cross2' else 'Export' if cross else '换名' if case=='Rename' else 'G1',
                               5 if cross else 0)
                all_same={'无变化':5797}
                if case in ('G2','Partial','Resume'):
                    first={'新增':3000,'更新':1500,'无变化':1000,'待处理':297}
                    repaired={'新增':3000,'更新':1597,'无变化':1000,'待处理':200}
                    if case!='Resume':
                        data=self.snapshot(d,'首轮',first)
                        assert data['groups']=={'上下限冲突':97,'多条候选':200},data
                        self.click(d.all_btn)
                        self.click(d.pager.forward)
                        assert len(d.marked)==5797
                        self.click(d.totals['待处理'])
                        assert len(d.visible_keys)==297 and not d.apply.isEnabled()
                        self.image(d,'跨页保护')
                        self.click(d.none_btn)
                        self.cell(d.table)
                        self.modal(lambda:self.click(d.more),'原表第 5502 行 · 待处理',lambda w:(self.image(w,'原策略'),w.reject()))
                        self.repair(d)
                        self.snapshot(d,'修正',repaired)
                        if case=='Partial':
                            self.click(d.exit_btn)
                            return
                        self.click(d.undo)
                        self.snapshot(d,'撤销',first)
                        self.repair(d)
                    self.snapshot(d,'重核',repaired)
                    self.skip(d)
                    self.snapshot(d,'保留',{'新增':3000,'更新':1597,'无变化':1000,'跳过':200})
                else:
                    expect={'G1':{'新增':5797},'G3':{'新增':5795,'更新':1,'无变化':1}}.get(case,all_same)
                    self.snapshot(d,'预览',expect)
                self.save(d,case=='G1')
            self.open(large,case=='Resume')
            return self.proof()
        from strategy_import_cases import extra
        extra(self,case)


def exercise_import(app,win,root,case,report,modal,wait,shot):
    if not (root/'in').is_dir() or not case.isascii():
        raise ValueError('导入测试需要预置隔离档案')
    win.showMaximized()
    ui=Route(app,win,root,case,report,modal,wait,shot)
    if case in ('Model','Manual'):
        from strategy_cycle_smoke import boundary_inputs
        m=boundary_inputs(win,win.job_day,'boundary',ui)
    else:
        ui.click(win.navigation.buttons['parameters'],'补货策略中心')
        page=win.configuration_scenes['parameters']
        ui.click(page.tabs.controls[TAB],'商品经营策略')
        m=page.tabs.views[TAB]
    wait(lambda:m.ready and m.manager.data and not m.manager.loading,'经营策略与本地目录就绪',45)
    ui.m=m
    ui.image(win,'正常工作台')
    recorder=None
    if case in ('Simple','G2','G1'):
        from confirmation_race_smoke import Recording
        from types import SimpleNamespace
        recorder=Recording(SimpleNamespace(phase=case,root=root,win=win,app=app))
        recorder.timer.setInterval(220)
        report['recording']=recorder.folder.name
    try:
        ui.run()
    finally:
        ui.tick.stop()
        if recorder:
            recorder.finish()
        report['pulse_ms']=ui.gaps
        report['seconds']=round(time.perf_counter()-ui.t0,3)
        report['dpi']=win.devicePixelRatioF()
        report['day']=win.job_day
