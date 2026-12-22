"""Offline UI coverage for read-only evidence, history and explicitly authorised supplements."""
from datetime import date, timedelta
from unittest.mock import patch

from PySide6.QtWidgets import QComboBox
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt
import storage_chunks as chunks
from scheduled_replenishment import Repository as Scheduled
from strategy_admission_smoke import prepare
from strategy_cycle_smoke import Driver,plain
from strategy_fetch import scopes
from strategy_impact_smoke import reopen,apply_all,measure,write
from strategy_job import drafts
from strategy_sources import counts,TITLES
from strategy_tables import Table
from strategy_trial_store import signature
import work_repository as wr


def install(win,repo,day):
    """22 live, 3 other scheduled, 1 saved daily, 34 stock, 46 historical, 14 missing."""
    scheduled=Scheduled(repo.path)
    scheduled.ensure()
    rid='qa-own-'+day
    data,results=win.loaded,win.results
    names=data['stores']
    def source(s):
        return [item for item in data['normalized'] if item[0]['B']==s]
    def audit(s,d):
        return {'files':[{'path':'QA/'+s,'verified_stores':{s:{'days':[d]}}}]}
    stores=[]
    with scheduled.db(True) as db:
        def put(k,v):
            p=chunks.prepare(v)
            db.execute('INSERT INTO scheduled_values VALUES(?,?,?,?)',(rid,k,p.digest,chunks.put(db,p)))
        from warehouse_catalog import metadata
        from batch_service import calculate_store
        catalogs=win.catalog_repository.catalogs()
        wh=next(iter(catalogs))
        for site,cat in catalogs.items():
            put('catalog:'+site,cat)
        put('basis',dict(warehouses=list(catalogs),profile=win.profile))
        for s in ('QA23','QA24','QA25','QA119'):
            inp=dict(name=names[s],config=dict(data['config'],category_profiles={}),files=audit(s,day)['files'],
                   headers=[],hashes={},source_hashes={},rows=4,selected=4,blocked={},local=0,
                   duplicates=0,conflicts=0,warehouse_rows={site:4 for site in catalogs})
            stores.append(dict(code=s,state='RUNNING' if s=='QA119' else 'READY',input=inp))
            part=dict(normalized=source(s),warehouse_rows={site:[(r,dict(m,product_revision=cat['revision']))
                                  for r,m in source(s)] for site,cat in catalogs.items()})
            put('input:'+s,part)
            info=dict(data,**part,import_audit=audit(s,day),catalogs={k:metadata(c) for k,c in catalogs.items()})
            settings=dict(results[s]['effective_settings'],supply_route=dict(primary=wh,secondary=None))
            put('result:'+s,calculate_store(info,s,settings,win.profile))
        run=dict(id=rid,day=day,updated=wr.now(),state='RUNNING',stores=stores)
        db.execute('INSERT INTO scheduled_runs VALUES(?,?,?,?,?)',(rid,rid,day,run['state'],wr.dumps(run)))
    def persist(d,ids):
        subset={s:names[s] for s in ids}
        raw=dict(data,stores=subset,normalized=[i for s in ids for i in source(s)],
                 import_audit={'files':[audit(s,d)['files'][0] for s in ids]})
        rows={s:dict(results[s],import_audit=audit(s,d)) for s in ids}
        win.work_repository.save_job(d,dict(schema=1,day=d,model_version='QA',loaded=raw,input_dirty=False,
             profile=win.profile,states={s:dict(name=names[s],state='已完成') for s in ids},results=rows))
    persist(day,['QA26'])
    for age,stops in enumerate([(61,84),(84,107)],1):
        persist(str(date.fromisoformat(day)-timedelta(days=age)),[f'QA{i:02}' for i in range(*stops)])
    for s in list(results):
        n=int(s[2:])
        if 27<=n<=60:
            results[s]=dict(results[s],effective_settings={})
        elif n>22:
            del results[s]
    return rid


def mixed(win,repo,day,ui,d,rid):
    pre=signature(win.results,win.loaded)
    original=apply_all(ui,d,12,24)
    c=original['coverage']
    ui.report['coverage']=plain(c)
    write(ui.root/'coverage.json',ui.report['coverage'])
    ui.check([counts(original).get(t,0) for t in TITLES]==[26,34,46,14],
              '120 店四类互斥 26/34/46/14，60 店今日可算库存')
    assert all(c[s]['origin']['number']==rid for s in ('QA23','QA24','QA25'))
    assert c['QA26']['origin']['kind']=='daily' and not c['QA119'].get('origin')
    ui.check(sum(v['known'] for v in c.values())==120,'今日 120 组，未完成定时任务和历史未计入')
    def history(view):
        table,detail=view.findChildren(Table)
        info=[table.rows.values(k) for k in table.rows.identities]
        ui.report['history']=info
        assert len(info)==2 and sum(v[1] for v in info)==46 and sum(v[3] for v in info)==92,info
        assert all(day in v[-1] and v[0]<day for v in info) and len(detail.rows.identities)==92
        ui.shot('资料-02-历史按日分列',view)
        combo=view.findChild(QComboBox)
        QTest.keyClick(combo,Qt.Key.Key_Down)
        ui.check(len(table.rows.identities)==1 and len(detail.rows.identities)==46,
                 '历史按单日查看，分开本次估价日与历史库存日')
        view.accept()
    def panel(v):
        for b,n in zip(v.counters,[120,26,34,46,14]):
            ui.click(b)
            assert len(v.table.rows.identities)==n
        ui.click(v.counters[0])
        ui.shot('资料-01-本批依据',v)
        ui.modal(lambda:ui.click(v.historical),'strategyHistoryStock',history)
        def preview(p):
            assert len(p.data)==n and not p.run.isEnabled()
            assert len(p.ready)==min(60,n)
            ui.click(p.pick)
            assert p.run.isEnabled() and len(p.marked)==min(60,n)
            ui.shot('资料-03-补取范围'+str(n),p)
            ui.report.setdefault('previews',[]).append([n,len(p.ready),p.caption.original])
            ui.click(p.clear)
            assert not p.run.isEnabled()
            p.reject()
        for i,n in enumerate((14,60,94)):
            ui.modal(lambda:ui.click(v.supplement[i]),'strategySupplement',preview)
        ui.check([len(ids) for ids in v.batches]==[14,60,94],'补取三入口 14/60/94，库存齐全的 34 店仅查缺项')
        v.accept()
    with patch('strategy_fetch.control',side_effect=AssertionError('不应联外')) as control:
        ui.modal(lambda:ui.click(d.sources),'strategyTrialSources',panel)
        assert not control.called
    assert d.review['summary']==original['summary']
    r=measure(ui,d,'current26')
    ui.check(set(r['complete'])=={f'QA{i:02}' for i in range(1,27)} and len(r['model_errors'])==94,
             '仅 26 店精算，保留不同仓与原任务，94 店指明缺项')
    assert signature(win.results,win.loaded)==pre
    row=next(x for x in win.results['QA27']['rows'] if x['E']=='000001')
    row['L']=None
    ui.click(d.recalc)
    after=ui.ready(d,'部分明细缺失')
    ui.check(after['coverage']['QA27']['missing']==1 and len(scopes(after)[1])==61,
             '一行在途缺失，单独标记并纳入今日缺项，不抹掉已知项目')
    ui.shot('资料-04-有缺行',d)


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    ui=Driver(root,report,modal,check,wait,shot)
    data=mode=='impactsources'
    m=prepare(win,repo,day,ui,120 if data else 7,restored=mode=='impactfetchresume')
    rid=install(win,repo,day) if data else None
    if not data:
        win.results={'QA01':win.results['QA01']}
    def visit(d):
        if data:
            mixed(win,repo,day,ui,d,rid)
        elif mode=='impactfetchresume':
            resume_fetch(win,repo,day,ui,d)
        else:
            supplement(win,repo,day,ui,d,mode)
        ui.all_written(d)
        ui.click(d.quit_btn)
    try:
        reopen(ui,m,visit)
        ui.check(not repo.list() and len(drafts(repo))==1,'仅保留草稿，不写正式策略')
    finally:
        ui.finish()


class Records:
    """Replace transport only. Jobs, manifest, XLSX, application inventory and UI are genuine."""
    def __init__(self,win,root,day,*,restored=False):
        from aoxiang_jobs import Jobs
        self.base=win.work_repository.path.parent/'aoxiang'
        self.day=day
        self.jobs=Jobs(self.base/'jobs.sqlite3')
        self.config=dict(configured=True,enabled=True,account_binding=dict(account_id='QA',merchant_code='QA'),
                    store_mapping_version='a'*64,targets=[dict(buyerWarehouseCode=c,displayName=t)
                        for c,t in win.loaded['stores'].items() if c!='QA07'])
        self.active={}
        self.calls=[]
        self.root=root
        self.session=self
        self.stores=win.loaded['stores']
        self.originals={}
        self.operating=(root/'operating.json').is_file()
        if self.operating and not restored:
            from operating_data.store import Center
            from operating_data.identity import Access
            from operating_data.audit import token
            center=Center.create(self.base.parent)
            for code in self.stores:
                a=Access('ax',token(self.config['account_binding']),code,'replenishment')
                center.configure(a,{'capture':True,'strategy':True},actor='隔离验收',reason='策略库存证据')
        from app_defaults import WAREHOUSES
        if not restored:
            for code in self.stores:
                win.catalog_repository.save_route(code,dict(primary=WAREHOUSES[0],secondary=WAREHOUSES[1]))

    def done(self,cid,it):
        from aoxiang_directory import file_hash
        import openpyxl
        c=it['warehouse_code']
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.append(['仓库/门店编码','仓库/门店名称','商品编码','商品名称','日销','周销','月销',
                      '可用库存','在途库存','缺货天数（天）','补货状态','资料日期'])
        for k in range(1,5):
            sheet.append([c,self.stores[c],f'{k:06}',f'样品 {k:03}（个）',1,7,30,4,2,0,'正常',self.day])
        file=self.root/(cid+'-'+c+'.xlsx')
        book.save(file)
        book.close()
        sha=file_hash(file)
        target=self.base/'component-state'/'command-files'/cid/(str(it['index'])+'-'+sha+'.xlsx')
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(file.read_bytes())
        it.update(state='SUCCEEDED',error=None,result=dict(sha256=sha,bytes=file.stat().st_size,file=str(target),
              account_binding=self.config['account_binding'],warehouse_code=c,run_id=it['run_id'],task_id=it['task_id']))
        if self.operating:
            it['result'].update(rows=4,columns=12,acquisition_date=self.day,reused=False,
                                semantic_version='1',collected_at=self.day+'T08:00:00+08:00')

    def receipt(self,cmd):
        from aoxiang_jobs import fingerprint
        cid=cmd['command_id']
        rec=self.active[cid]=dict(id=cid,request=cmd,state='SUCCEEDED',sequence=1,
                                  fingerprint=fingerprint(cmd),items=[])
        for i,c in enumerate(cmd['scope']['warehouse_codes']):
            it=dict(index=i,warehouse_code=c,run_id='run-'+c,task_id='task-'+c)
            rec['items'].append(it)
            if c in ('QA03','QA04'):
                rec['state']='NEEDS_REVIEW'
                it.update(state='INTERRUPTED',error=dict(code='TASK_NOT_FOUND',message='原导出暂未完成'))
                if c=='QA04':
                    it.update(state='NEEDS_REVIEW',task_id=None,error=dict(code='SUBMISSION_UNKNOWN',message='受理结果未明'))
            else:
                self.done(cid,it)
        return rec

    def seed(self):
        from aoxiang_acquisition import prepare
        for s in ('QA02','QA03','QA04','QA05'):
            job=prepare(self.jobs,self.config,[s],'reuse',day=self.day)
            self.originals[s]=job['id']
            if s!='QA05':
                self.jobs.observe(job['id'],self.receipt(job['command']))

    def ensure_owner(self):pass
    def lease(self,**kw):return self
    def start(self):pass
    def close(self,**kw):return True

    def request(self,action,**kw):
        from aoxiang_client import ComponentError
        import copy
        self.calls.append([action,kw])
        if action=='configuration':
            return self.config
        if action=='reserve':
            cmd=kw['command']
            assert cmd['command_id'] not in self.active
            return dict(record=copy.deepcopy(self.receipt(cmd)))
        cid=kw['command_id']
        if action=='status':
            if cid not in self.active:
                raise ComponentError('COMMAND_NOT_FOUND','已核实未派发')
            return copy.deepcopy(self.active[cid])
        assert action=='collection.retry_selected' and cid==self.originals['QA03']
        rec=self.active[cid]
        assert kw['sequence']==1 and kw['indices']==[0] and rec['items'][0]['task_id']=='task-QA03'
        self.done(cid,rec['items'][0])
        rec.update(sequence=2,state='SUCCEEDED')
        return copy.deepcopy(rec)


def supplement(win,repo,day,ui,d,mode):
    transport=Records(win,ui.root,day)
    before=signature(win.loaded,win.results)
    fresh=apply_all(ui,d,12,24)
    assert len(scopes(fresh)[0])==6
    transport.seed()
    def preview(p):
        actions={s:v['action'] for s,v in p.data.items()}
        from strategy_fetch import NEW,PENDING,LOCAL,ISSUE
        assert actions==dict(QA02=LOCAL,QA03=PENDING,QA04=PENDING,QA05=ISSUE,QA06=NEW,QA07=NEW),actions
        assert not transport.calls
        ui.click(p.pick)
        ui.shot('补取-01-办理范围',p)
        ui.click(p.run)
        ui.report.update(actions=actions,calls=transport.calls,fetch=p.data,originals=transport.originals)
        write(ui.root/'supplement.json',ui.report)
        ui.shot('补取-02-按店验收与待核',p)
        assert set(p.approved)=={'QA02','QA03','QA05','QA06'},(p.notice.original,p.data)
        ui.check('未明' in p.data['QA04']['message'] and '权限' in p.data['QA07']['message'],
                 '受理未知只查原记录，未授权店不发出请求，其他门店已核实')
        p.accept()
    def view(v):
        ui.modal(lambda:ui.click(v.supplement[0]),'strategySupplement',preview)
    manager=win.aoxiang_workflows
    with patch.object(manager.session,'lease',transport.lease),patch.object(manager,'ensure_owner',transport.ensure_owner):
        ui.modal(lambda:ui.click(d.sources),'strategyTrialSources',view)
        approved=ui.ready(d,'采用策略独立库存')
        ui.check([counts(approved).get(c,0) for c in TITLES]==[1,4,0,2],
                 '核实 4 份 XLSX 后单独用于策略库存，1 店日常保持，另 2 店待核')
        assert all(approved['details'][s,'000001']['position']==6 for s in ('QA02','QA03','QA05','QA06'))
        seen=list(transport.calls)
        ui.click(d.recalc)
        ui.ready(d,'本地重新测算')
        assert seen==transport.calls
        if transport.operating:
            inventory_trace(ui.root,'before',approved)
        ui.shot('补取-03-库存可用',d)
    checks=[v['command_id'] for a,v in seen if a=='status']
    issued=[v['command'] for a,v in seen if a=='reserve']
    original=transport.originals
    assert len(issued)==2 and {c['scope']['warehouse_codes'][0] for c in issued}=={'QA05','QA06'}
    assert all(len(c['scope']['warehouse_codes'])==1 for c in issued)
    assert any(c['command_id']==original['QA05'] for c in issued)
    assert sorted(checks)==sorted(original[s] for s in ('QA03','QA04','QA05'))
    assert sum(a=='collection.retry_selected' for a,v in seen)==1
    ui.check(signature(win.loaded,win.results)==before,'每日作业和门店资料未被试算接管，刷新零请求')


def inventory_trace(folder,name,data):
    fields=[]
    for (store,sku),row in sorted(data['details'].items()):
        fields.append(dict(store=store,sku=sku,**{k:row.get(k) for k in (
            'position','known','action','status','price','qty','reasons','amount','stock')}))
    write(folder/('inventory-'+name+'.json'),dict(rows=fields,coverage=data['coverage'],counts=counts(data)))


def resume_fetch(win,repo,day,ui,d):
    import json
    from strategy_fetch import PENDING,NEW
    from copy import deepcopy
    original=json.loads((ui.root/'supplement.json').read_text('utf8'))['originals']
    transport=Records(win,ui.root,day,restored=True)
    before=signature(win.loaded,win.results)
    cid=original['QA04']
    previous=transport.jobs.get(cid)
    assert previous['record']['items'][0]['task_id'] is None
    reply=transport.active[cid]=deepcopy(previous['record'])
    reply.update(sequence=2,state='SUCCEEDED')
    it=reply['items'][0]
    it['task_id']='task-QA04'
    transport.done(cid,it)
    def preview(p):
        assert {s:v['action'] for s,v in p.data.items()}=={'QA04':PENDING,'QA07':NEW},p.data
        assert p.data['QA04']['command']==cid and not transport.calls
        ui.click(p.pick)
        ui.click(p.run)
        assert set(p.approved)=={'QA04'},(p.notice.original,p.data)
        assert '权限' in p.data['QA07']['message']
        ui.shot('补取-04-重启查回受理结果',p)
        p.accept()
    def view(v):
        ui.modal(lambda:ui.click(v.supplement[0]),'strategySupplement',preview)
    manager=win.aoxiang_workflows
    with patch.object(manager.session,'lease',transport.lease),patch.object(manager,'ensure_owner',transport.ensure_owner):
        found=ui.ready(d,'恢复已核实资料')
        if transport.operating:
            inventory_trace(ui.root,'reopen',found)
            ui.check(all(found['details'][s,'000001']['position']==6 for s in ('QA02','QA03','QA05','QA06')),
                     '无原始下载时保留四店原选择，未借同日其他版本')
            ui.shot('补取-04A-原采用版本',d)
        ui.check([counts(found).get(c,0) for c in TITLES]==[1,4,0,2] and not transport.calls,
                 '重启核对原件，不重复查询平台，原 4 份资料仍有效')
        ui.modal(lambda:ui.click(d.sources),'strategyTrialSources',view)
        latest=ui.ready(d,'重启续查结果')
        if transport.operating:
            inventory_trace(ui.root,'late',latest)
        ui.check([counts(latest).get(c,0) for c in TITLES]==[1,5,0,1] and latest['details']['QA04','000001']['position']==6,
                 '只核准新返回的一店，权限异常店仍待核')
    ui.report.update(original=cid,calls=transport.calls)
    assert [v['command_id'] for a,v in transport.calls if a=='status']==[cid]
    assert all(a in ('configuration','status') for a,v in transport.calls)
    ui.check(signature(win.loaded,win.results)==before,'按原请求核实，无新增导出，未切换日常作业')
