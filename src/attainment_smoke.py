"""Windows opt-in, synthetic data only. AX transport replaced, actual windows/stores/Excel used."""
from collections import Counter
from contextlib import closing
import copy
from datetime import date,timedelta
from decimal import Decimal
import json,os,sqlite3,sys,time,traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from threading import Event

from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import QMessageBox,QInputDialog,QFileDialog
from PySide6.QtTest import QTest
import openpyxl
from app_defaults import WAREHOUSES
from plan_fields_smoke import Replay,dump
from strategy_cycle_smoke import catalog_sample
from product_strategies_smoke import stores
from product_strategy_ui import TAB
from strategy_sources_smoke import Records
from aoxiang_jobs import fingerprint
from aoxiang_directory import file_hash,atomic_json
from work_repository import today
import product_strategies as rules
import strategy_attainment as core


class Transport(Records):
    def __init__(self,win,root,day,n,m,restored=False):
        fake=SimpleNamespace(work_repository=win.work_repository,catalog_repository=win.catalog_repository,
                             loaded={'stores':{f'QA{i:02}':f'核查店{i}' for i in range(1,n+1)}})
        super().__init__(fake,root,day,restored=restored)
        self.config['targets']=[dict(buyerWarehouseCode=c,displayName=t) for c,t in self.stores.items()]
        self.m=m
        self.phase='start'
        self.events=[]
        self.missing={}
        self.requests=Counter()
        self.recovered=[]
        self.frozen=[]
        self.cfg=self.base/'component-state/config/portable.config.json'
        if not restored:
            atomic_json(self.cfg,dict(enabled=True,targets=self.config['targets'],tenantBinding=dict(merchantCode='QA',accountId='QA')))
        if restored and (self.root/'response.json').exists():
            self.active=json.loads((self.root/'response.json').read_text('utf8'))
            if (self.root/'missing.json').exists():self.missing=json.loads((self.root/'missing.json').read_text('utf8'))

    def done(self,cid,it):
        s=it['warehouse_code']
        n=int(s[2:])
        a,t=(3,2) if 37<=n<=44 else (11,3) if n in (45,46) else (6,2)
        if self.phase=='new' and n==1:a=0
        if self.phase=='clock' and n==1:a,t=0,0
        size=self.m-1 if self.phase=='part' and n==2 else self.m
        book=openpyxl.Workbook(write_only=True)
        sheet=book.create_sheet()
        sheet.append(['仓库/门店编码','仓库/门店名称','商品编码','商品名称','日销','周销','月销','可用库存',
                      '在途库存','缺货天数（天）','补货状态','资料日期'])
        for k in range(1,size+1):
            sheet.append([s,self.stores[s],f'{k:06}',f'样品 {k:03}（个）',1,7,30,a,t,0,'正常',self.day])
        file=self.root/'raw'/(cid+'-'+s+'.xlsx')
        file.parent.mkdir(exist_ok=True)
        book.save(file)
        book.close()
        sha=file_hash(file)
        target=self.base/'component-state'/'command-files'/cid/(str(it['index'])+'-'+sha+'.xlsx')
        target.parent.mkdir(parents=True,exist_ok=True)
        if self.phase=='missing' and n==50:self.missing[s]=[str(file),str(target)]
        else:target.write_bytes(file.read_bytes())
        it.update(state='SUCCEEDED',error=None,result=dict(sha256=sha,bytes=file.stat().st_size,file=str(target),
              account_binding=self.config['account_binding'],warehouse_code=s,run_id=it['run_id'],task_id=it['task_id']))
        if self.operating:
            it['result'].update(rows=size,columns=12,acquisition_date=self.day,reused=False,
                                semantic_version='1',collected_at=self.day+'T08:00:00+08:00')
        if self.phase=='clock':
            if n==2:
                it['result'].pop('collected_at',None)
            elif n==3:
                it['result'].update(stock_at=self.day+'T00:15:00+08:00',
                                    inventory_at=self.day+'T00:16:00+08:00')
        self.frozen.append([self.phase,cid,s,a,t,size,sha])

    def receipt(self,cmd):
        cid=cmd['command_id']
        rec=self.active[cid]=dict(id=cid,request=cmd,state='SUCCEEDED',sequence=1,fingerprint=fingerprint(cmd),items=[])
        for i,s in enumerate(cmd['scope']['warehouse_codes']):
            n=int(s[2:])
            it=dict(index=i,warehouse_code=s,run_id='run-'+s+'-'+cid,task_id='task-'+s+'-'+cid)
            rec['items'].append(it)
            self.requests[s]+=1
            if self.phase=='missing' and n in (47,48,49) or self.phase=='part' and n==1:
                rec['state']='NEEDS_REVIEW'
                err={47:'CONNECTION_LOST',48:'SUBMISSION_UNKNOWN',49:'EXPORT_NOT_DISPATCHED'}.get(n,'CONNECTION_LOST')
                if n in (48,49):it['task_id']=None
                it.update(state='INTERRUPTED' if n==47 else 'NEEDS_REVIEW',error=dict(code=err,message=err))
            else:self.done(cid,it)
        dump(self.root/'response.json',self.active)
        dump(self.root/'missing.json',self.missing)
        return rec

    def request(self,action,**kw):
        cid=kw.get('command_id') or kw.get('command',{}).get('command_id')
        self.events.append([self.phase,action,cid,kw.get('indices',[])])
        dump(self.root/'calls.json',self.events)
        if action=='status' and self.phase=='recover' and cid in self.active:
            rec=self.active[cid]
            for x in rec['items']:
                if x['warehouse_code']=='QA48' and x['state']!='SUCCEEDED':
                    x['task_id']='recovered-QA48'
                    self.done(cid,x)
                    rec['sequence']+=1
        if action=='collection.retry_selected':
            rec=self.active[cid]
            assert kw['sequence']==rec['sequence']
            for i in kw['indices']:
                it=rec['items'][i]
                assert it['state']!='SUCCEEDED'
                if not it.get('task_id'):
                    assert it['error']['code']=='EXPORT_NOT_DISPATCHED'
                    it['task_id']='proved-unsent-'+it['warehouse_code']
                self.recovered.append([cid,it['warehouse_code'],it['task_id']])
                self.done(cid,it)
            rec['sequence']+=1
            rec['state']='SUCCEEDED' if all(x['state']=='SUCCEEDED' for x in rec['items']) else 'NEEDS_REVIEW'
            dump(self.root/'response.json',self.active)
            return copy.deepcopy(rec)
        return super().request(action,**kw)


class Audit(Replay):
    def init(self,n,m,restored=False):
        win=self.win
        self.n,self.size=n,m
        self.day=today()
        self.repo=rules.Repository(self.work.path)
        self.ax=Transport(win,self.out,self.day,n,m,restored)
        if not restored:
            goods=[dict(wh=WAREHOUSES[i%2],unit='个',price='2',sale='3',step=6,box=12,sales=[[1,7,30,6,2]]*6) for i in range(m)]
            stores(win,n)
            self.goods=goods
            self.cats={}
            for wh in WAREHOUSES:
                cat=catalog_sample(wh,self.day,goods)
                from warehouse_catalog import revision
                for i,v in enumerate(cat['items'].values(),2):v['_row']=i
                cat['revision']=revision(cat['items'])
                self.cats[wh]=cat
                win.catalog_repository.save(cat)
                win.current_warehouse_adopted(cat)
            products={f'{k:06}':dict(name=f'样品 {k:03}（个）',unit='个') for k in range(1,m+1)}
            requests=[dict(store=s,sku=k,minimum=8,maximum=12,reason='陈列',start=self.day) for s in self.ax.stores for k in products]
            proposal=rules.prepare([],requests,self.ax.stores,products,self.day)
            assert not proposal['notices'],str(proposal['notices'][:2])
            self.repo.save(proposal,self.ax.stores,products,'隔离验收')
            dump(self.out/'policies.json',self.repo.list())
        win.showMaximized()
        self.app.processEvents()
        win.navigation.buttons['parameters'].click()
        win.configuration_scenes['parameters'].tabs.controls[TAB].click()
        self.m=win.configuration_scenes['parameters'].tabs.views[TAB]
        self.bar=self.m.stock_bar
        def info():
            dumps=dict(ready=self.m.ready,count=len(self.m.manager.data.products) if self.m.manager.data else None,
                       message=self.m.note.toolTip(),errors=self.errors,progress=self.m.metrics.text())
            dump(self.out/'ready.json',dumps)
            self.snap('entry',self.win)
        QTimer.singleShot(14000,info)
        self.wait(lambda:self.m.ready and self.m.manager.data and len(self.m.manager.data.products)==m,115)
        self.wait(lambda:self.m.ready and self.bar.isEnabled())
        self.bar.setFocus()

    def stat(self,t,expected):
        counts=self.bar.metrics
        v=[counts[k] for k in ('met','low','high','pending')]
        dump(self.out/(t+'.json'),dict(day=self.day,metrics=counts,updates=self.m.stock['updates'],
              rows=self.m.stock['rows'],stamp=self.m.stock['stamp'],snapshot=self.m.stock['snapshot']))
        dump(self.out/'inputs.json',self.ax.frozen)
        dump(self.out/'summary.json',dict(requests=self.ax.requests,recovered=self.ax.recovered))
        self.snap(t,self.win)
        self.check(t,v==expected,dict(counts=counts,expected=expected,heading=self.bar.title.text(),rows=len(self.m.lookup),
                                state=Counter(i['state'] for i in self.m.stock['updates'].values())))
        assert sum(v)==self.n*self.size

    def reload(self):
        self.click(self.bar,'刷新本地显示')
        self.wait(lambda:self.m.ready,180)

    def action(self,n,label):
        start=time.monotonic()
        self.ax.phase=n
        clicked=[]
        timer=QTimer()
        seen=[]
        def handle():
            w=self.app.activeModalWidget()
            if not w or w in seen:return
            if w.objectName()=='attainmentConfirm':
                seen.append(w)
                self.snap('confirm-'+n,w)
                if n=='cancel':w.reject()
                else:
                    clicked.append(n)
                    self.tick('点击','确认更新')
                    QTimer.singleShot(10,w.accept)
            elif isinstance(w,QMessageBox):
                self.errors.append(w.text())
                w.reject()
        timer.timeout.connect(handle)
        timer.start(40)
        try:self.click(self.bar,label)
        finally:timer.stop()
        self.wait(lambda:self.m.ready,80)
        self.tick('耗时',[n,round(time.monotonic()-start,3)])
        if self.errors:raise AssertionError(self.errors)
        if not clicked and n not in ('none','cancel'):raise AssertionError((n,self.m.note.toolTip()))
        return clicked

    def flow(self):
        bar=self.bar
        n,m=self.n,self.size
        self.stat('D01',[0,0,0,n*m])
        assert not self.ax.events
        if self.mode=='full':
            from strategy_cycle_smoke import prepare_inputs
            import batch_service as service
            from priority_list import catalog_profile
            data,params=prepare_inputs(self.goods,dict(list(self.ax.stores.items())[:10]),self.cats,self.day)
            for v,_ in data['normalized']:v.update(K=6,L=2)
            self.win.loaded=data
            self.win.input_dirty=False
            self.win.results={}
            params['budget']=2000
            for s in data['stores']:
                daily=service.calculate_store(data,s,params,catalog_profile(self.cats))
                daily.update(account_binding=self.ax.config['account_binding'])
                self.win.results[s]=daily
                self.ax.frozen.append(['daily','daily',s,6,2,m,core.signature(daily['rows'])])
            self.keep=core.signature(self.win.results)
            self.reload()
            assert not self.ax.events
        else:
            self.m.ticked.update((s,'000001') for s in list(self.ax.stores)[:min(10,n)])
            self.m.show_checks()
            self.action('start','更新勾选门店')
        self.stat('D02',[min(10,n)*m,0,0,max(n-10,0)*m])
        if n<50:return
        self.m.reset_checks()
        self.action('missing','仅补取缺失资料')
        self.stat('D04',[36*m,8*m,2*m,4*m])
        initial=40 if self.mode=='full' else 50
        assert all(x==1 for x in self.ax.requests.values()) and len(self.ax.requests)==initial
        self.click(bar,'查看未达成明细')
        self.check('D05',len(self.m.lookup)==10*m and bar.metrics['shortage']==24*m and bar.metrics['excess']==4*m,bar.metrics)
        self.snap('D05',self.win)
        self.views()
        self.m.reset()
        for src,dst in self.ax.missing.values():Path(dst).write_bytes(Path(src).read_bytes())
        self.action('recover','仅补取缺失资料')
        self.stat('D06',[40*m,8*m,2*m,0])
        assert len(self.ax.recovered)==2 and sum(self.ax.requests.values())==initial
        self.action('none','仅补取缺失资料')
        assert sum(self.ax.requests.values())==initial
        self.action('cancel','一键更新达成情况')
        assert sum(self.ax.requests.values())==initial
        self.action('new','一键更新达成情况')
        self.stat('D07',[39*m,9*m,2*m,0])
        assert sum(self.ax.requests.values())==initial+50
        self.m.reset_checks()
        self.m.ticked.update([('QA01','000001'),('QA02','000001'),('QA02','000002')])
        self.m.show_checks()
        self.m.search.setText('QA01')
        self.m.render()
        self.action('part','更新勾选门店')
        self.stat('D19',[39*m-1,8*m,2*m,m+1])
        assert sum(self.ax.requests.values())==initial+52
        self.check('D08',self.ax.requests['QA01']==self.ax.requests['QA02']==(2 if self.mode=='full' else 3),self.ax.requests)
        if self.mode=='full':assert core.signature(self.win.results)==self.keep
        self.check('D29',json.loads((self.out/'policies.json').read_text('utf8'))==self.repo.list(),len(self.repo.list()))

    def views(self):
        m=self.m
        from strategy_attainment_ui import output
        if self.mode=='full':
            for tag,i in [('all',0),('filtered',1)]:
                p=self.out/(tag+'.xlsx')
                with patch.object(QInputDialog,'getItem',side_effect=lambda *args:(args[3][i],True)),patch.object(
                       QFileDialog,'getSaveFileName',return_value=(str(p),'')):
                    self.click(self.bar,'导出达成情况')
                assert p.exists()
        self.click(self.bar,'未达下限')
        m.table.rows.show_page(2)
        m.search.setText('QA37')
        m.render()
        self.check('D09',len(m.lookup)==self.size and self.bar.metrics['total']==50*self.size,self.bar.metrics)
        m.search.clear()
        self.click(self.bar,'清除状态筛选')

    def boundaries(self):
        from strategy_stock import facts_for
        from strategy_import_files import load
        from strategy_attainment_ui import output
        from catalog_write_lock import lock_file
        self.init(3,5)
        day=self.day
        future=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
        yesterday=(date.fromisoformat(day)-timedelta(days=1)).isoformat()
        std=self.repo.list()[0]
        s,k=std['store'],std['sku']
        def rule(lo,hi,**kw):
            return dict(dict(std,minimum=lo,maximum=hi,start=yesterday),**kw)
        entries=[rule(5,15),rule(8,12,end=day),rule(10,10,enabled=False),rule(6,14,start=(date.fromisoformat(future)+timedelta(days=1)).isoformat()),rule(None,None)]
        dates=[core.bounds(entries,d)[s,k] for d in (yesterday,day,future)]
        self.check('D10',[(x['low'],x['high']) for x in dates]==[(8,12),(8,12),(5,15)] and not core.bounds([entries[-1]],day),dates)
        def check(lo,hi,a,t,**kw):
            v=core.bounds([rule(lo,hi)],day)[s,k]
            f=dict(available=a,transit=t,unit='个')
            f.update(kw)
            return core.check(v,f)
        first=[check(8,None,8,0),check(None,12,12,0),check(None,0,0,0),check(None,0,1,0)]
        self.check('D11',[v['state'] for v in first]==[core.OK]*3+[core.HIGH] and first[-1]['over']==1 and first[0]['over'] is None,first)
        neg=[check(5,None,-3,1),check(8,None,0,8),check(8,None,2,3)]
        self.check('D12',[v['gap'] for v in neg]==[7,0,3] and neg[0]['position']==-2 and '依赖在途' in neg[1]['flags'],neg)
        blanks=[check(5,None,0,0),check(5,None,None,0),check(5,None,0,None),core.check(first[0])]
        self.check('D13',[v['gap'] for v in blanks]==[5,None,None,None] and all(v['state']==core.UNKNOWN for v in blanks[1:]),blanks)
        errors=[check(12,8,9,2),check(2,8,1,2,unit='箱'),check(2,8,None,None,stock_issue='本店身份待核')]
        self.check('D14',all(v['state']==core.UNKNOWN for v in errors),errors)
        r1=dict(B=s,E=k,K=3,L=2,_source='资料匹配',G='个',J=6,BD=1,AU=WAREHOUSES[0])
        r2=dict(r1,AU=WAREHOUSES[1])
        results=[]
        for r in (r2,dict(r2,K=4,L=1)):
            data=core.evidence(dict(rows=[r1,r],import_audit={'files':[dict(verified_stores={s:dict(days=[day])})]}),
                               s,{k},self.m.manager.data,day,Event())
            results.append(core.check(first[0],data[k]))
        self.check('D15',results[0]['position']==5 and results[1]['state']==core.UNKNOWN,results)
        q=check(8,12,6,2,denied='不准入')
        self.check('D16',q['state']==core.OK and all(t in q['flags'] for t in ('缺售价','缺采购价','缺箱规','采购受限')),q)
        a=dict(at='08:00',digest='a',label='日常模型')
        b=dict(at='09:00',digest='b',label='补货建议')
        self.check('D17',core.resolve([a,b])[0]==b and core.resolve([dict(a,at='09:00'),b])[0] is None and
                   core.resolve([dict(a,at=''),b])[0] is None,[a,b])
        assert core.stock_time(day,yesterday+'T21:00:00+08:00')==''
        future_result=core.load(self.repo,future,self.m.manager.data,{},lambda s:None,Event())
        self.check('D18',all(v['state']==core.UNKNOWN for v in future_result['rows']) and not self.ax.events,
                   core.metrics(future_result['rows']))
        n=core.metrics([q]*24999+[blanks[-1]])
        self.check('D26',n['pending']==1 and n['known']==24999 and n['coverage']=='100.00%' and
                   core.metrics([])['coverage']=='—' and core.metrics([blanks[-1]])['rate']=='—',n)
        # Long text, zero, absent side and unknown. Never use an export as a strategy import.
        trial=[dict(x,sku=str(1234567890123456789+i),prior=None,source='隔离',at=core.NO_TIME,command='',task='',proof='') for i,x in enumerate([*first,*blanks])]
        trial[1]['unit']='箱'
        dest=self.out/'check.xlsx'
        output(dest,self.m.stock,trial,list(map(core.row_key,trial)),{},'特殊值',lambda s:None,Event())
        book=openpyxl.load_workbook(dest,read_only=True)
        line=list(book['店品达成'].values)
        book.close()
        assert line[1][1]=='1234567890123456789' and line[1][6]=='未设置' and line[3][6]==0 and line[-1][11]=='待核'
        try:load(dest.read_bytes(),False,'',lambda s:None,Event())
        except ValueError as e:self.check('D27','只读' in str(e),str(e))
        else:raise AssertionError('核查表被误用')
        ax=self.ax
        manager=self.win.aoxiang_workflows
        with patch.object(manager.session,'lease',ax.lease),patch.object(manager,'ensure_owner',ax.ensure_owner):
            scope=core.prepare(self.repo,self.m.stock,'一键更新达成情况',set(ax.stores),lambda _:None,Event())
            def invoke(report):
                return core.update(self.repo,report,'一键更新达成情况',scope,manager,self.m.manager.data,{},lambda _:None,Event())
            stale=self.m.stock
            with lock_file(self.work.path.parent/'strategy-stock-review.lock'):
                try:invoke(stale)
                except TimeoutError:pass
                else:raise AssertionError('未拦截并发')
            self.check('D21',not ax.events,'另一窗口占用时未新取')
            ax.config['account_binding']['merchant_code']='wrong'
            result=invoke(stale)
            self.check('D22',sum(ax.requests.values())==0 and core.metrics(result['rows'])['pending']==15,ax.events)
            ax.config['account_binding']['merchant_code']='QA'
            try:invoke(stale)
            except ValueError:pass
            else:raise AssertionError('迟到窗口覆盖新结果')
            self.reload()
            # A late platform receipt cannot overwrite edited thresholds.
            original=ax.receipt
            def new_rules(cmd):
                response=original(cmd)
                old=self.repo.list()
                catalog={p['sku']:dict(name=p['product'],unit=p['unit']) for p in old}
                catalog['999999']=dict(name='新',unit='个')
                changes=[dict(id=old[0]['id'],expected=1,minimum=9),dict(id=old[1]['id'],expected=1,enabled=False),
                         dict(store=s,sku='999999',minimum=4,reason='隔离')]
                plan=rules.prepare(old,changes,ax.stores,catalog,day)
                assert not plan['notices'],plan['notices']
                self.repo.save(plan,ax.stores,catalog,'隔离')
                return response
            with patch.object(ax,'receipt',new_rules):
                self.action('late','一键更新达成情况')
            counts=self.bar.metrics
            self.check('D20',counts['total']==15 and counts['pending']==1 and counts['low']==1,counts)
            self.snap('D20-late',self.win)
            self.check('D03',not self.win.results and not self.work.list_jobs() and counts['known']==14,'无日常精算作业，直接核对库存')
            self.check('D23',sum(ax.requests.values())==3,ax.events)
            self.m.sku_set=('000001',)
            self.m.render()
            original={core.row_key(v):v for v in self.m.stock['rows']}
            self.action('new','一键更新达成情况')
            for key,v in self.m.data.items():
                if key[1]!='000001':assert v['position']==original[key]['position'],key
            self.check('D08',self.bar.metrics['total']==3 and len(self.m.data)==15,self.bar.metrics)
            self.m.reset()
            self.snap('D08-scope',self.win)

    def interruption(self):
        where=self.mode.split('-')[1]
        restart=self.mode.startswith('inspect')
        self.init(3,8,restart)
        manager=self.win.aoxiang_workflows
        with patch.object(manager.session,'lease',self.ax.lease),patch.object(manager,'ensure_owner',self.ax.ensure_owner):
            if restart:
                assert len(self.ax.active)==1
                saved=core.history(self.repo.path,'QA',self.day)
                if where!='after':
                    assert saved[0][-1]==0
                    self.action('recover','仅补取缺失资料')
                self.action('none','仅补取缺失资料')
                assert not self.ax.requests
                saved=core.history(self.repo.path,'QA',self.day)
                self.stat('D25',[24,0,0,0])
                self.check('D24',len(saved)==1 and saved[0][-1]==1 and len(self.ax.active)==1,saved)
                return
            def stop():
                dump(self.out/'point.json',dict(pid=os.getpid(),phase=where))
                time.sleep(55)
                raise TimeoutError('未中断')
            def hook(*a,**kw):
                if where=='after':original(*a,**kw)
                stop()
            obj,method=(core.Observer,'capture') if where=='receipt' else (core,'publish')
            original=getattr(obj,method)
            with patch.object(obj,method,hook):
                self.action('fault','一键更新达成情况')
            raise AssertionError('未中断')

    def execute(self):
        self.setup()
        if self.mode=='strategy-metrics':
            from strategy_metrics_smoke import exercise
            return exercise(self)
        if self.mode=='rules':return self.boundaries()
        if self.mode=='clock':
            self.init(3,5)
            manager=self.win.aoxiang_workflows
            with patch.object(manager.session,'lease',self.ax.lease),patch.object(manager,'ensure_owner',self.ax.ensure_owner):
                self.action('clock','一键更新达成情况')
                self.stat('clock-1',[0,5,0,10])
                self.reload()
                self.stat('clock-2',[0,5,0,10])
                assert all(v['position']==(0 if v['store']=='QA01' else None) for v in self.m.stock['rows'])
                assert sum(self.ax.requests.values())==3 and not self.win.results and not self.work.list_jobs()
            return
        if self.mode.startswith(('inspect-','crash-')):return self.interruption()
        n,m={'small':(3,5),'quick':(50,4),'one':(1,500),'ten':(10,500),'full':(50,500)}[self.mode]
        self.init(n,m)
        manager=self.win.aoxiang_workflows
        with patch.object(manager.session,'lease',self.ax.lease),patch.object(manager,'ensure_owner',self.ax.ensure_owner):
            self.flow()


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    if (Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=root/'settings' or
        win.work_repository.path.resolve()!=root/'settings'/'workbench.sqlite3' or
        json.loads((root/'synthetic.json').read_text(encoding='utf8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('仅支持独立合成资料')
    driver=Audit(app,win,root,args[1] if len(args)>1 else 'small')
    driver.started=time.monotonic()
    def action():
        old=sys.excepthook
        sys.excepthook=lambda *args:driver.errors.append(''.join(traceback.format_exception(*args)))
        try:
            driver.execute()
            if driver.errors:raise AssertionError(driver.errors)
            driver.result['passed']=True
        except BaseException:
            driver.result['error']=traceback.format_exc()
            driver.result['uncaught']=driver.errors
        finally:
            sys.excepthook=old
            driver.finish()
    QTimer.singleShot(400,action)
