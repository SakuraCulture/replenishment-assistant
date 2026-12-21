"""Offline Windows acceptance. Exercises the same workbench widgets and storage as the user."""
import copy
import json
import os
import shutil
import sqlite3
import sys
import time
import traceback
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QMessageBox,QPushButton,QDialog
import parameter_presets as pp
import parameter_schema as schema
import replenishment_plans as plans
import plan_parameters as local
import store_parameter_import as spi
from plan_editor import StorePlanEditor,Members,YES
from parameter_maintenance_ui import PatchDialog
from work_repository import Repository
from version_info import diagnostic

S=('warehouses','山东仓',0)
H=('warehouses','河北仓',1)
M=('parameters','moq_days')
F=('profile_parameters','快销','moq_days')
CODES=list('ABCDEFGHIJKLMNOPQRSTUVWXYZ')+['QA%03d'%i for i in range(27,85)]


def dump(p,v):
    p.write_text(json.dumps(v,ensure_ascii=False,indent=2,default=str),encoding='utf8')


def stores(codes):
    records={}
    for i,s in enumerate(codes):
        r=spi.base()
        r['name']={'A':'易县店','B':'长安店','C':'高新店'}.get(s,'同名店' if i<5 else '隔离门店'+s)
        r['ui'].update(mode=1,primary='山东仓' if s!='C' else '河北仓',secondary=None)
        c=r['preset']['config']
        c['warehouses'].update(山东仓={'A':[7,2],'B':[8,1]}.get(s,[5,2]),河北仓={'A':[6,3],'B':[9,2]}.get(s,[8,3]))
        c['parameters']['moq_days']=12
        c.setdefault('profile_parameters',{}).setdefault('快销',{})['moq_days']=9
        if s=='A':c['weight_profiles']['专属']=c['weight_profiles']['快销'].copy()
        records[s]=r
    return records


def preset(work):
    c=schema.standard()
    c['warehouses'].update(山东仓=[6,4],河北仓=[5,2])
    return pp.save(work,'常规线',c)


def value(name,records,pid=None):
    return dict(name=name,note='',parameter_mode=pp.MODE,config=schema.standard(),
                stores=[dict(code=s,name=r['name'],preset_id=pid if s=='B' else None) for s,r in records.items()])


def cycles(plan,work):
    p=pp.freeze(plan,work)
    return {s:v['config']['warehouses'] for s,v in p['_resolved_presets'].items()}


class Replay:
    def __init__(self,app,win,out,mode):
        self.app,self.win,self.out,self.mode=app,win,out,mode
        self.work=win.work_repository
        self.repo=plans.Repository(self.work.path)
        self.started=time.monotonic()
        self.errors=[]
        self.events=[]
        self.result=dict(version=diagnostic(),frozen=bool(getattr(sys,'frozen',False)),synthetic=True,live_platform=False,
                         scale=win.devicePixelRatioF(),mode=mode,checks=[],events=self.events,screens=[],passed=False)
        self.dialog=None

    def tick(self,kind,label):
        self.events.append([round(time.monotonic()-self.started,3),kind,label])

    def check(self,tag,condition,detail):
        if not condition:raise AssertionError(tag+' '+str(detail))
        self.result['checks'].append([tag,detail])
        self.tick('核对',tag)
        dump(self.out/'checkpoint.json',self.result['checks'])

    def snap(self,name,w=None):
        w=w or self.dialog or self.win
        self.app.processEvents()
        if not w.grab().save(str(self.out/(name+'.png'))):raise AssertionError(name)
        self.result['screens'].append(name)
        self.tick('截图',name)

    def wait(self,cond,limit=38):
        start=time.monotonic()
        while not cond():
            if self.errors:raise AssertionError(self.errors)
            if time.monotonic()-start>limit:raise TimeoutError('等待超时 '+str(self.events[-5:]))
            from PySide6.QtCore import QEventLoop
            loop=QEventLoop()
            QTimer.singleShot(30,loop.quit)
            loop.exec()

    def click(self,d,text):
        b=next((x for x in d.findChildren(QPushButton) if x.text().startswith(text) and x.isVisible()),None)
        if b is None or not b.isEnabled():raise AssertionError('按钮不可用 '+text)
        self.tick('点击',text)
        QTest.mouseClick(b,Qt.MouseButton.LeftButton)
        self.app.processEvents()

    def modal(self,fn,*steps):
        pending=list(steps)
        timer=QTimer()
        seen=[]
        start=time.monotonic()
        def on_dialog():
            if not pending:return
            w=self.app.activeModalWidget()
            if not w or w is self.dialog or w in seen:return
            if w.objectName()=='planReview' or isinstance(w,(Members,PatchDialog,QMessageBox,StorePlanEditor)) or w.windowTitle()=='另存公共参数方案' or w.objectName()=='interactionReview':
                seen.append(w)
                try:
                    self.tick('窗口',w.windowTitle())
                    if not pending:raise AssertionError(('意外窗口',w.windowTitle(),getattr(w,'text',lambda:'' )()))
                    op=pending.pop(0)
                    if not pending:timer.stop()
                    if callable(op):op(w)
                    elif op=='reject':w.reject()
                    elif op=='accept':w.accept()
                    elif op=='yes':w.button(QMessageBox.StandardButton.Yes).click()
                    elif op=='error':
                        assert isinstance(w,QMessageBox),w.windowTitle()
                        self.tick('拦截',w.text())
                        w.reject()
                    else:self.click(w,op)
                except BaseException:
                    self.errors.append(traceback.format_exc())
                    w.reject()
                    for other in seen[:-1]:
                        if other.isVisible():other.reject()
        def fire():
            if time.monotonic()-start>32:
                w=self.app.activeModalWidget()
                if w:self.errors.append('超时 '+w.windowTitle());w.reject()
            else:
                QTimer.singleShot(35,on_dialog)
        timer.timeout.connect(fire);timer.start(35)
        try:fn()
        finally:timer.stop()
        self.app.processEvents()
        if self.errors:raise AssertionError(self.errors)
        if pending:raise AssertionError(('没有进入预期窗口',pending,self.events[-5:]))
        return seen

    def open(self,p=None):
        if self.dialog:self.dialog.reject()
        self.dialog=StorePlanEditor(self.win,p)
        self.dialog.show()
        self.app.processEvents()
        return self.dialog

    def select(self,*codes):
        d=self.dialog
        self.click(d,'清空处理选择')
        for code in codes:
            ix=d.visible.index(code)
            if d.page!=ix//d.PAGE:d.jump(ix//d.PAGE-d.page)
            item=d.table.item(ix%d.PAGE,0)
            assert item.data(Qt.ItemDataRole.UserRole)==code
            d.table.scrollToItem(item)
            pt=d.table.visualItemRect(item).center()
            pt.setX(d.table.visualItemRect(item).left()+10)
            self.tick('点击','调参 '+code)
            QTest.mouseClick(d.table.viewport(),Qt.MouseButton.LeftButton,pos=pt)
            assert code in d.selected
        self.app.processEvents()

    def edit(self,patch,*,also=False,single=None,shot=None,review='应用到计划草稿'):
        d=self.dialog
        def fields(w):
            assert isinstance(w,PatchDialog)
            for f,v in patch.items():
                check,mode,edit=w.controls[f]
                w.table.scrollToItem(w.table.item(w.fields.index(f),1))
                check.click()
                self.tick('点击','修改 '+local.pm.title(f))
                if v is None or v==local.INHERIT:
                    mode.setCurrentIndex(mode.findData('follow' if v is None else 'common'))
                    self.tick('选择',mode.currentText())
                else:
                    edit.setText(str(v))
                    self.tick('输入',edit.text())
            if also:w.also.click()
            if shot:self.snap(shot+'-fields',w)
            self.click(w,'核对调整')
            if w.isVisible():w.reject()
        def checked(w):
            assert w.objectName()=='planReview'
            if shot:self.snap(shot+'-review',w)
            self.click(w,review)
        def launch():
            if single:
                self.tick('点击','查看调整 '+single)
                d.table.cellWidget(d.visible.index(single)%d.PAGE,7).click()
            else:self.click(d,'批量调整参数')
        steps=[fields]
        if review:steps.append('error' if review=='error' else checked)
        self.modal(launch,*steps)

    def choose(self,pid,step='应用到计划草稿'):
        d=self.dialog
        d.batch.setCurrentIndex(d.batch.findData(pid))
        self.tick('选择',d.batch.currentText())
        self.modal(lambda:self.click(d,'应用已有方案'),step)

    def save(self,*,extra=(),shot=None):
        d=self.dialog
        def accept(w):
            if shot:self.snap(shot,w)
            self.click(w,'确认保存计划')
        self.modal(lambda:self.click(d,'核对并保存计划'),accept,*extra)
        if not extra and not d.saved:raise AssertionError(d.feedback.text())
        return d.saved

    def setup(self):
        from configuration_home import open_view
        win=self.win
        win.auto_check.stop()
        win.scheduled.timer.stop()
        win.jst_generator.timer.stop()
        win.aoxiang_workflows.timer.stop()
        self.wait(lambda:not win.scheduled.reader)
        open_view(win,'plans')
        self.library=win.configuration_scenes['plans'].tabs.views['补货计划']
        self.library.entered()
        self.app.processEvents()

    def base(self,size=12):
        self.records=stores(CODES[:size])
        self.work.save_stores(self.records)
        self.raw=self.repo.save(value('周一补货',self.records))
        return self.raw

    def run(self):
        plan=self.base()
        d=self.open(plan)
        self.click(d,'批量调整参数')
        assert '先选择' in d.feedback.text()
        self.select('A')
        self.click(d,'应用已有方案')
        self.check('P02',not d.options and '新建参数方案' in d.feedback.text() and self.repo.list()==[plan],d.feedback.text())
        self.snap('P02-empty')
        self.p=preset(self.work)
        pid=self.p['id']
        self.library.entered()
        d.reject()
        self.dialog=None
        self.snap('P01-library')
        def first(w):
            self.dialog=w
            assert not w.selected
            self.click(w,'选中筛选结果')
            self.click(w,'恢复跟随门店默认')
            assert '12 家设置相同' in w.feedback.text()
            self.snap('P01-unchanged')
            self.select('A','B')
            self.choose(pid)
            self.check('P01','修改 2 家' in w.feedback.text() and self.repo.list()==[plan],w.feedback.text())
            self.snap('P01-changed')
            self.click(w,'清空处理选择')
            self.save(shot='P03-before')
        self.modal(lambda:self.click(self.library,'编辑计划'),first)
        saved=self.dialog.saved
        d=self.open(saved)
        self.check('P03',[r['code'] for r in d.rows]==CODES[:12] and [r['code'] for r in d.rows if r['preset_id']]==['A','B'] and not d.selected,[(i['code'],i['preset_id']) for i in d.rows])
        self.select('A','B','C','D','E')
        d.search.setText('店')
        d.search.setText('无命中')
        self.click(d,'批量调整参数')
        assert not d.targets()
        d.search.clear()
        d.search.setText('同名店')
        # Use column filtering by store names for 3 visible, 2 hidden.
        d.search.clear()
        for item in d.rows:
            if item['code'] in 'ABC':item['name']='东线'+item['name']
        d.fill()
        d.search.setText('东线')
        self.edit({S:9},shot='P04')
        assert len(d.hits)==3 and sum(bool(local.paths(r)) for r in d.rows)==3
        self.snap('P04-visible')
        self.click(d,'撤销上一步')
        d.all.click()
        self.edit({S:9})
        self.check('P04',len(d.rows)==12 and sum(bool(local.paths(r)) for r in d.rows)==5,'0 家时拦截，5 选 3 命中，仅改 3，撤销后明确扩至 5 家')
        self.snap('P04-all')
        self.work.save_stores(stores(CODES))
        big=self.repo.save(value('全门店',stores(CODES)))
        d=self.open(big)
        self.select('D','QA084')
        d.sort.setCurrentIndex(2)
        assert d.selected=={'D','QA084'}
        self.edit({H:5})
        assert [r['code'] for r in d.rows if local.paths(r)]==['D','QA084']
        d.search.setText('隔离门店')
        self.click(d,'选中筛选结果')
        assert len(d.hits)>40 and d.hits<=d.selected
        d.search.clear()
        def move(w):
            w.list.setCurrentRow(1);w.move(-1);w.accept()
        self.modal(d.members,move,'应用到计划草稿')
        self.check('P05',[i['code'] for i in d.rows]==['B','A']+CODES[2:],dict(selected=sorted(d.selected),members=[i['code'] for i in d.rows]))
        self.snap('P05-scope')
        self.main_cases(pid)
        self.other_cases(pid,big)

    def main_cases(self,pid):
        work=self.work
        records=stores('ABC')
        mon=self.repo.save(value('周一ABC',records,pid))
        thu=self.repo.save(value('周四ABC',records))
        self.mon,self.thu=mon,thu
        self.select_cases(mon,pid)
        d=self.open(mon)
        self.select('A','B')
        self.edit({S:10},shot='P08')
        self.snap('P08-draft')
        mon=self.mon=self.save(shot='P08-confirm')
        expected={'A':{'山东仓':[10,2],'河北仓':[6,3]},'B':{'山东仓':[10,4],'河北仓':[5,2]},'C':{'山东仓':[5,2],'河北仓':[8,3]}}
        actual=cycles(mon,work)
        self.check('P08',actual==expected and cycles(thu,work)=={s:r['preset']['config']['warehouses'] for s,r in records.items()},dict(monday=actual,thursday=cycles(thu,work)))
        d=self.open(mon)
        self.select('A')
        self.choose(pid,'返回修改')
        assert d.rows==mon['stores']
        self.choose(pid)
        assert d.rows[0]['preset_id']==pid
        keep=cycles(d.value(),work)['A']
        d.undo()
        d.reset_base.click()
        self.choose(pid)
        clear=cycles(d.value(),work)['A']
        self.check('P13',keep==dict(山东仓=[10,4],河北仓=[5,2]) and clear==dict(山东仓=[6,4],河北仓=[5,2]),[keep,clear])
        d.undo()
        self.select('B')
        self.modal(d.restore,'返回修改')
        assert d.rows==mon['stores']
        self.modal(d.restore,'应用到计划草稿')
        self.check('P14',cycles(d.value(),work)['B']==dict(山东仓=[8,1],河北仓=[9,2]) and d.rows[0]==mon['stores'][0] and not local.paths(d.rows[1]) and not d.rows[1]['preset_id'],d.rows[1])
        self.select('A','B')
        from PySide6.QtWidgets import QLineEdit,QComboBox
        def separate(w):
            self.click(w,'核对新方案')
            box=w.findChild(QComboBox)
            assert box.currentIndex()==-1
            box.setCurrentIndex(box.findData('A'))
            w.findChild(QLineEdit).setText('独立新方案')
            self.snap('P15-independent',w)
            self.click(w,'核对新方案')
        self.modal(d.save_as,separate,'确认另存')
        d.reject()
        data=pp.snapshot(work)
        other=[p for p in pp.visible(data).values() if p['name']=='独立新方案']
        self.check('P15',len(other)==1 and other[0]['config']['warehouses']==expected['A'] and mon in self.repo.list() and pp.resolve(data,pid)['config']==self.p['config'],other[0]['id'])
        # Isolate linked-default writes in a plan with the same three bases.
        pair=self.repo.save(value('联写演练',records,pid))
        d=self.open(pair)
        self.select('A','B')
        self.edit({S:10},also=True,shot='P16')
        prior=pp.snapshot(work)
        self.save(extra=('reject',))
        assert prior==pp.snapshot(work)
        with closing(work.connect()) as db,db:
            db.execute("CREATE TRIGGER qa_fault BEFORE UPDATE ON replenishment_plans BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END")
        self.save(extra=('yes','error'))
        assert prior==pp.snapshot(work)
        with closing(work.connect()) as db,db:db.execute('DROP TRIGGER qa_fault')
        self.save(extra=('yes',))
        assert d.saved
        after=work.stores()
        self.check('P16',all(after[s]['preset']['config']['warehouses']['山东仓']==[10,i] for s,i in [('A',2),('B',1)]) and
                   cycles(d.saved,work)==expected,'取消及保存中断均无变化，确认后两店默认 10/2、10/1，计划 10/2、10/4')
        work.save_stores(records)
        original=pp.freeze(mon,work)
        config=copy.deepcopy(self.p['config'])
        config['warehouses']['山东仓']=[6,5]
        version=pp.save(work,'常规线',config,pid)
        assert cycles(mon,work)['B']['山东仓']==[10,5]
        try:work.archive_preset(pid,version['version'])
        except ValueError as e:self.tick('拦截',str(e))
        else:raise AssertionError('引用未阻止归档')
        try:pp.delete(work,pid,None,pp.snapshot(work))
        except ValueError as e:self.tick('拦截',str(e))
        else:raise AssertionError('引用未拦截')
        pp.delete(work,pid,other[0]['id'],pp.snapshot(work))
        revised=next(p for p in self.repo.list() if p['id']==mon['id'])
        self.check('P17',cycles(original,work)==expected and revised['stores'][1]['preset_id']==other[0]['id']
                   and local.paths(revised['stores'][1])=={S:10},'冻 10/4，新 10/5，停用、无替换删除均拦截，替换保留原指定')
        self.mon=revised
        self.p=preset(work)

    def select_cases(self,mon,pid):
        d=self.open(mon)
        self.select('A','B')
        self.edit({H:4},single='C')
        self.check('P07',cycles(d.value(),self.work)['C']==dict(山东仓=[5,2],河北仓=[8,4]) and d.rows[:2]==mon['stores'][:2],d.rows[2])
        self.select('A')
        def days():
            c=local.effective(d.data,d.rows[0])['config']
            assert c['parameters']['moq_days']==14
            return schema.profile_values(c,'快销')['moq_days']
        self.edit({M:14})
        values=[days()]
        self.edit({F:local.INHERIT})
        values.append(days())
        self.edit({F:None})
        values.append(days())
        self.check('P09',values==[9,14,9] and d.data['mapping']==pp.snapshot(self.work)['mapping'],values)
        before=copy.deepcopy(d.rows)
        for patch in [{S:''},{S:-1},{S:'nan'},{S:'inf'},{S:0,('warehouses','山东仓',1):0},{('parameters','probability'):'100%'},
                      {('weight_profiles','快销','w1'):'80%',('weight_profiles','快销','w2'):'21%'}]:
            self.edit(patch,review='error')
            assert d.rows==before
        self.edit({S:0,('parameters','probability'):'95%'})
        self.check('P10',local.paths(d.rows[0])[S]==0 and local.paths(d.rows[0])[('parameters','probability')]==.95,'七种无效输入拦截，0/2 合法，95% = 0.95')
        d=self.open(mon)
        self.select('A','B')
        field=('profile_parameters','专属','moq_days')
        self.edit({field:11},review='error')
        assert d.rows==mon['stores']
        self.select('A')
        self.edit({field:11})
        self.choose(pid,'error')
        self.check('P11',local.paths(d.rows[0])=={field:11} and not d.rows[0]['preset_id'],'批量缺组和切换后缺组均拒绝，保留专属字段')
        d=self.open(self.thu)
        self.select('A')
        self.edit({S:7},shot='P12')
        fixed=self.save()
        d=self.open(fixed)
        self.select('A')
        self.edit({S:7},review=None)
        d.save()
        assert not d.saved and fixed in self.repo.list()
        r=stores('A')
        r['A']['preset']['config']['warehouses']['山东仓']=[8,2]
        self.work.save_stores(r)
        assert cycles(fixed,self.work)['A']['山东仓']==[7,2]
        d=self.open(fixed)
        self.select('A')
        self.edit({S:None})
        self.thu=self.save()
        self.check('P12',cycles(self.thu,self.work)['A']['山东仓']==[8,2] and self.thu['revision']==3,'固定同值 V2，重复仍 V2，解除后 V3 取 8')
        self.work.save_stores(stores('A'))

    def other_cases(self,pid,big):
        mon=self.mon
        d=self.open(mon)
        self.select('A')
        self.edit({S:11})
        self.edit({H:4})
        self.click(d,'撤销上一步')
        assert local.paths(d.rows[0])=={S:11}
        d.reject()
        d=self.open(mon)
        d.search.setText('长安')
        d.save()
        self.check('P18',not d.saved and '没有变化' in d.feedback.text() and mon in self.repo.list(),d.feedback.text())
        d.reject()
        d=self.dialog=StorePlanEditor(self.win,mon,True)
        d.show()
        self.select('B')
        self.edit({H:7})
        copied=self.save()
        assert copied['id']!=mon['id'] and mon in self.repo.list()
        originals=[]
        for i,key in enumerate([{},dict(parameter_fields=[]),dict(parameter_mode=pp.MODE)]):
            old=value('旧版'+str(i),stores('A'))
            old.pop('parameter_mode')
            old.update(key)
            if i==2:old['stores'][0]['preset_id']='standard'
            old=self.repo.save(old)
            d=self.open(old)
            if i!=2:
                self.modal(d.save,'返回修改')
                assert old in self.repo.list()
                converted=self.save()
                assert converted['parameter_mode']==pp.MODE
            else:assert d.rows[0]['preset_id']=='standard'
            originals.append(old['id'])
        self.check('P19',len(originals)==3 and copied['stores']!=mon['stores'],[originals,copied['id']])
        self.conflicts(mon)
        self.tables()
        self.scale_cases()

    def conflicts(self,plan):
        for field in ['门店','映射','方案','计划']:
            d=self.open(plan)
            self.select('A')
            self.edit({S:17})
            def change(w):
                if field=='计划':
                    self.repo.save({**plan,'note':'第二窗口'},plan)
                elif field=='门店':
                    r=stores('A')
                    r['A']['preset']['config']['warehouses']['山东仓']=[7,4]
                    self.work.save_stores(r)
                elif field=='映射':
                    snap=local.pm.mapping_snapshot(self.work.path)
                    local.pm.save_mapping(self.work.path,snap['mapping'],snap)
                else:
                    p=pp.resolve(pp.snapshot(self.work),plan['stores'][1]['preset_id'])
                    pp.save(self.work,p['name'],p['config'],p['id'])
                self.click(w,'确认保存计划')
            self.modal(d.save,change,'error')
            assert not d.saved and local.paths(d.rows[0])[S]==17
            d.save()
            self.snap('P20-'+field)
            assert d.stale
            self.modal(d.save,'返回修改')
        self.check('P20',not d.saved,'确认窗口打开期间依次变更门店、映射、方案、计划，四次拒绝旧提交，保留输入')

    def tables(self):
        import replenishment_plan_tables as table
        from openpyxl import load_workbook
        names={s:r['name'] for s,r in self.records.items()}
        a=pp.snapshot(self.work)
        a['plans']=[self.mon]
        path=self.out/'plans.xlsx'
        table.export(path,a)
        other=Repository(self.out/'copy')
        other.save_stores({k:v for k,v in self.work.stores().items() if k in 'ABC'})
        for p in pp.visible(a).values():pp.save(other,p['name'],p['config'])
        snap=pp.snapshot(other)
        data=table.read([path])
        edit=table.prepare(data,snap,names)
        table.save(other.path,data,edit,snap)
        imported=plans.Repository(other.path).list()[0]
        assert cycles(imported,other)==cycles(self.mon,self.work)
        bad=[]
        for i in range(5):
            wb=load_workbook(path)
            ws=wb[table.DETAIL]
            if i==0:del wb[table.DETAIL]
            if i==1:ws['B2']='XX'
            if i==2:
                ws.append([c.value for c in ws[2]])
                wb[table.SHEET]['G2']=2
            if i==3:ws['G2']='["parameters","depth"]'
            tmp=self.out/f'bad{i}.xlsx'
            wb.save(tmp)
            wb.close()
            state=pp.snapshot(other)
            if i==4:state['plans']=[imported,imported]
            try:table.prepare(table.read([tmp]),state,names)
            except ValueError as e:bad.append(str(e))
        assert plans.Repository(other.path).list()==[imported]
        self.check('P29',len(bad)==5,bad)
        wb=load_workbook(path)
        del wb[table.DETAIL]
        wb[table.SHEET].delete_cols(7)
        wb[table.SHEET]['D2']=2
        wb[table.SHEET]['D3']=1
        legacy=self.out/'legacy.xlsx'
        wb.save(legacy);wb.close()
        data=table.read([legacy])
        snap=pp.snapshot(other)
        edit=table.prepare(data,snap,names)
        table.save(other.path,data,edit,snap)
        revised=plans.Repository(other.path).list()[0]
        self.check('P28',revised['stores']==[imported['stores'][1],imported['stores'][0],imported['stores'][2]],revised['stores'])

    def scale_cases(self):
        result=[]
        for n in (1,12,84):
            item=self.repo.save(value('人效'+str(n),stores(CODES[:n])))
            d=self.open(item)
            self.app.processEvents()
            for action in ('调一字段','换来源','恢复默认'):
                start=time.monotonic()
                i=len(self.events)
                if action=='调一字段':
                    self.click(d,'选中筛选结果')
                    self.edit({S:10})
                if action=='换来源':self.choose(self.p['id'])
                if action=='恢复默认':self.modal(d.restore,'应用到计划草稿')
                self.app.processEvents()
                counts=[s[1] for s in self.events[i:]]
                result.append([n,action,round(time.monotonic()-start,3),counts.count('点击'),counts.count('输入'),counts.count('选择')])
            self.snap('P31-'+str(n))
            assert d.width()<=d.screen().availableGeometry().width() and d.submit.isVisible()
        self.check('P31',len(result)==9,result)

    def reference(self):
        from plan_replay_reference import compare
        report=compare(self.out/'isolated_reference')
        dump(self.out/'reference.json',report)
        self.check('P27',len(report)==4 and all(len(v)==3 for v in report.values()),list(report))

    def business(self):
        from scheduled_smoke import SyntheticPlatforms,fixture
        import scheduled_ui as ui,scheduled_execution as se
        from replenishment_plan_ui import Library
        win=self.win
        m=win.scheduled
        routing=['A','B','C']
        folder=self.work.path.parent
        original,catalogs,manifest=fixture(folder,routing)
        records=stores('ABC')
        self.work.save_stores(records)
        common=preset(self.work)
        with closing(sqlite3.connect(self.work.path)) as db,closing(sqlite3.connect(self.out/'legacy.sqlite3')) as copydb:
            db.backup(copydb)
        vals=value('周一',records,common['id'])
        vals['stores']=[local.set_fields(x,{S:10}) if x['code']!='C' else x for x in vals['stores']]
        mon=self.repo.save(vals,original)
        bindings={'calls':[], 'missing_store':'B'}
        m.platform=lambda c:SyntheticPlatforms(m.repo,catalogs,manifest,c,bindings)
        win.job_dirty=True
        m.open_history()
        dlg=m.dialog
        self.wait(lambda:not dlg.worker)
        dlg.edit()
        editor=dlg.editor
        editor.name.setText('早班')
        editor.enable.click()
        self.wait(lambda:not editor.worker)
        assert not m.repo.schedules() and 'B' in editor.note.text(),editor.note.text()
        self.snap('P26-missing',editor)
        bindings.pop('missing_store')
        editor.enable.click()
        self.wait(lambda:dlg.editor is None or not editor.worker)
        if dlg.editor is not None:raise AssertionError(editor.note.text())
        dlg.refresh()
        self.wait(lambda:not dlg.worker)
        schedule,=m.repo.schedules()
        assert schedule['plan_id']==mon['id']
        self.snap('P23-scheduled',dlg)
        with patch.object(ui,'ask',lambda *a:True):
            dlg.arrangements.selectRow(0)
            dlg.manual()
            self.wait(lambda:not m.reader)
            m.poll()
            m.timer.start(1600)
            self.wait(lambda:m.worker is None and any(row['event_seq']>1 for row in m.repo.list()['items']),80)
        m.timer.stop()
        self.wait(lambda:not m.reader and not m.publisher)
        dlg.refresh()
        self.wait(lambda:not dlg.worker)
        r=m.repo.list()['items'][0]
        assert r['state']=='COMPLETE',str(r)[:500]
        rid=r['id']
        basis=m.repo.value(rid,'basis')
        dump(self.out/'frozen.json',basis)
        win.job_dirty=False
        dlg.tabs.setCurrentIndex(1)
        dlg.runs.selectRow(0)
        dlg.select()
        self.app.processEvents()
        def close_prompt():
            pending=self.app.activeModalWidget()
            if isinstance(pending,QMessageBox) and pending.windowTitle()=='有未保存的作业变更':
                next(b for b in pending.buttons() if b.text()=='放弃本次变更').click()
        QTimer.singleShot(20,close_prompt)
        dlg.open_result()
        self.wait(lambda:win.loaded and not dlg.worker)
        assert list(win.results)==routing
        for s in routing:assert win.selected_settings(s)['parameter_config']==basis['jobs'][s]['parameter_config']
        self.snap('P25-loaded',win)
        automated=copy.deepcopy(win.results)
        dump(self.out/'automatic.json',{s:automated[s] for s in automated})
        self.work.save_job(r['day'],win.snapshot())
        old_job=self.work.get_job(r['day'])
        def adopt(p,action):
            view=Library(win,True)
            view.show()
            view.table.selectRow(next(i for i,v in enumerate(view.values) if v['id']==p['id']))
            self.modal(view.adopt,action)
            view.reject()
        win.overrides['A']={**win.config_for('A')['warehouses'],'山东仓':[12,2]}
        adopt(mon,'reject')
        assert win.results==automated and win.config_for('A')['warehouses']['山东仓']==[12,2]
        adopt(mon,'采用到本次作业')
        self.check('P25',all(win.states[s]['state']=='待重算' for s in routing) and win.config_for('A')['warehouses']['山东仓']==[10,2],(rid,win.states.copy()))
        win.start_calculation(routing)
        self.wait(lambda:not win.worker,90)
        assert sorted(win.results)==routing and all(win.states[s]['state']=='已完成' for s in routing),str(win.states)
        dump(self.out/'manual.json',{s:win.results[s] for s in win.results})
        compared=[]
        for s in routing:
            current=win.selected_settings(s)
            assert current['parameter_config']==basis['jobs'][s]['parameter_config']
            a,b=automated[s],win.results[s]
            assert a['rows']==b['rows'],[s,[k for k,v in a['rows'][0].items() if v!=b['rows'][0].get(k)]]
            compared.append([s,current['warehouses'],len(b['rows'])])
        self.check('P23',len(compared)==3,dict(details=compared,id=rid))
        self.snap('P23-manual',win)
        thu=self.repo.save(value('周四',records,common['id']))
        win.overrides['A']={**win.config_for('A')['warehouses'],'山东仓':[12,2]}
        records['A']['preset']['config']['warehouses']['山东仓']=[8,3]
        self.work.save_stores({'A':records['A']})
        configs=[win.config_for('A')['warehouses']['山东仓'],cycles(mon,self.work)['A']['山东仓'],cycles(thu,self.work)['A']['山东仓']]
        self.check('P22',configs==[[12,2],[10,3],[8,3]],configs)
        self.check('P30',self.work.get_job(r['day'])==old_job and m.repo.value(rid,'basis')==basis,
                   dict(day=r['day'],before=original['revision'],after=mon['revision'],frozen=basis['jobs']['A']['warehouses']))
        self.resume_cases(m,mon,schedule,catalogs,manifest,bindings,common)
        self.membership(mon,schedule,r['day'])
        m.timer.stop()

    def resume_cases(self,m,mon,schedule,catalogs,manifest,bindings,common):
        from scheduled_smoke import SyntheticPlatforms
        class Halt(SyntheticPlatforms):
            def sales(self,runner,basis):
                from runtime_support import checkpoint
                runner.update('获取补货建议','可中断读数')
                while not self.cancel.wait(.05):pass
                checkpoint(self.cancel)
        m.platform=lambda c:Halt(m.repo,catalogs,manifest,c,bindings)
        self.win.job_dirty=True
        run=m.repo.manual(schedule)
        rid=run['id']
        m.start(run)
        self.wait(lambda:m.repo.get(rid)['stage']=='获取补货建议')
        m.pause(rid)
        self.wait(lambda:m.worker is None)
        m.timer.stop()
        assert m.repo.get(rid)['state']=='PAUSED'
        prior=m.repo.value(rid,'basis')
        fresh=stores('A')
        fresh['A']['preset']['config']['warehouses']['山东仓']=[9,5]
        self.work.save_stores(fresh)
        common['config']['warehouses']['山东仓']=[6,5]
        pp.save(self.work,common['name'],common['config'],common['id'])
        values=copy.deepcopy(mon)
        values['stores'][0]=local.set_fields(values['stores'][0],{S:13})
        self.mon=self.repo.save(values,mon)
        restart=type(m.repo)(m.repo.path)
        current=restart.get(rid)
        m.repo.resume(rid,current['revision'])
        m.platform=lambda c:SyntheticPlatforms(m.repo,catalogs,manifest,c,bindings)
        m.start(m.repo.get(rid))
        self.wait(lambda:not m.worker and not m.publisher and not m.reader,80)
        m.timer.stop()
        current=m.repo.get(rid)
        assert current['state']=='COMPLETE',str(current)[:500]
        recovered=m.repo.value(rid,'basis')
        self.check('P24',prior==recovered and prior['jobs']['A']['warehouses']['山东仓']==[10,3] and
                   cycles(self.mon,self.work)['A']['山东仓']==[13,5],dict(id=rid,prev=prior['jobs']['A']['warehouses'],new=cycles(self.mon,self.work)))

    def membership(self,mon,schedule,day):
        import scheduled_execution as se
        mon=self.mon
        self.work.save_stores(stores('D'))
        folder=self.work.path.parent
        restricted={**schedule,'observation_scope':['B']}
        old=se.freeze(folder,restricted,day)
        se.require_arranged_stores(old,restricted)
        assert list(old['jobs'])==['B']
        d=self.open(mon)
        assert len(d.links)==1,d.links
        def modify(w):
            for i in w.items():
                if i.data(Qt.ItemDataRole.UserRole)=='A':i.setCheckState(Qt.CheckState.Unchecked)
                if i.data(Qt.ItemDataRole.UserRole)=='D':i.setCheckState(YES)
            w.accept()
        self.modal(d.members,modify,'应用到计划草稿')
        d.undo()
        assert d.rows==mon['stores']
        self.modal(d.members,modify,'应用到计划草稿')
        new=self.save(shot='P06-changes')
        self.check('P06',[x['code'] for x in new['stores']]==['B','C','D'] and not local.paths(new['stores'][-1]),
                   dict(schedule=d.links,before=mon['stores'],after=new['stores']))
        failed=[]
        for item in (schedule,restricted):
            try:se.require_arranged_stores(se.freeze(folder,item,day),item)
            except ValueError as e:failed.append(str(e))
        self.check('P26',len(failed)==2 and self.win.scheduled.repo.schedules()==[schedule],failed)

    def interrupt(self):
        new='new' in self.mode
        if self.mode.startswith('inspect-'):
            p=json.loads((self.out/'point.json').read_text('utf8'))
            token=p['op']
            item=local.recover(self.work,token)
            changed=int(self.mode.endswith('after'))
            with closing(sqlite3.connect(self.work.path)) as db:
                assert db.execute("pragma integrity_check").fetchone()==('ok',)
                count=db.execute("SELECT count(*) FROM replenishment_plan_events").fetchone()[0] if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='replenishment_plan_events'").fetchone() else 0
            values=self.repo.list()
            assert count==(0 if new else 1)+changed and len(values)==int(count>0)
            assert bool(item)==bool(changed)
            if values:assert values[0]['revision']==count
            if item:assert values[0]==item['result'] and local.paths(values[0]['stores'][0])[S]==10
            self.setup()
            self.check('P21',True,dict(operation=token,events=count,plans=len(values),receipt=bool(item),saved=values))
            self.snap('P21-'+self.mode)
            return
        records=stores('ABC')
        self.work.save_stores(records)
        d=self.open(None if new else self.repo.save(value('周一',records)))
        if new:
            d.name.setText('新计划')
            def pick(w):
                w.mark(YES)
                w.accept()
            self.modal(d.members,pick,'应用到计划草稿')
        self.select('A')
        self.edit({S:10})
        self.snap('P21-start',d)
        hook='register' if self.mode.endswith('before') else 'commit'
        original=getattr(local,hook)
        def stall(*args,**kwargs):
            original(*args,**kwargs)
            dump(self.out/'point.json',dict(pid=os.getpid(),op=d.op,where=hook))
            time.sleep(55)
            raise TimeoutError('未按期收到外部中断')
        def accept(w):
            d.save()   # same operation while confirmation is up
            self.click(w,'确认保存计划')
        with patch.object(local,hook,stall):
            self.modal(d.save,accept)
        raise AssertionError('强退未生效')

    def finish(self):
        self.result['elapsed']=round(time.monotonic()-self.started,3)
        dump(self.out/'report.json',self.result)
        self.win._discard_close=True
        self.app.exit(0 if self.result['passed'] else 1)


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    if (Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=root/'settings' or
        win.work_repository.path.resolve()!=root/'settings'/'workbench.sqlite3' or
        json.loads((root/'synthetic.json').read_text(encoding='utf8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('仅支持独立合成资料')
    driver=Replay(app,win,root,args[1] if len(args)>1 else 'ui')
    def execute():
        old=sys.excepthook
        sys.excepthook=lambda *args:driver.errors.append(''.join(traceback.format_exception(*args)))
        try:
            if not driver.mode.startswith('inspect-'):driver.setup()
            if driver.mode.startswith(('crash-','inspect-')):driver.interrupt()
            elif driver.mode=='ui':driver.run()
            elif driver.mode=='adopt':driver.business()
            elif driver.mode=='compare':driver.reference()
            else:raise ValueError(driver.mode)
            if driver.errors:raise AssertionError(driver.errors)
            driver.result['passed']=True
        except BaseException:
            driver.result['error']=traceback.format_exc()
            driver.result['uncaught']=driver.errors
        finally:
            sys.excepthook=old
            driver.finish()
    QTimer.singleShot(400,execute)
