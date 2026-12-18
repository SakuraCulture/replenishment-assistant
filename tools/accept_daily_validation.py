"""Create only private test directories. Never run the application on the supplied database."""
import sys
import os
from pathlib import Path
from contextlib import closing
import platform
import json
import time
import sqlite3
import hashlib
import copy
import subprocess
import shutil

repo = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(repo/f) for f in ('src','tests','tools','.')]


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def write(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,default=str),'utf8')


def prepare_following_day(folder, path, case, info):
    """Only the previous day is seeded. The new job starts in the desktop."""
    import datetime
    from unittest.mock import patch
    import openpyxl
    import warehouse_catalog
    import warehouse_execution as we
    import operations_flow as ops
    import work_repository as wr
    import order_lifecycle as lc
    import test_lifecycle
    import jst_batches as batch
    from test_jst import catalog
    day=datetime.date.fromisoformat(info['day'])
    prior=(day-datetime.timedelta(days=1)).isoformat()
    info['previous_day']=prior
    if case.startswith('after_'):
        f=test_lifecycle.LifecycleTests()
        with patch.object(wr,'today',return_value=prior):
            f.setUp()
        try:
            with closing(sqlite3.connect(f.path)) as src,closing(sqlite3.connect(path)) as target:
                src.backup(target)
            f.path=path
            f.root=folder
            with closing(sqlite3.connect(path)) as db,db:
                we.publish(db,f.h['oid'],1,f.h['digest'],wr.now(),f.payload,['河北仓','山东仓'])
                ops.schema(db)
                db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',(f.h['oid'],1))
            f.h=next(x for x in lc.current_targets(f.path) if x['warehouse']=='河北仓')
            assert f.h['day']==prior
            f.save('return',[{'门店确认数量':100,'单据日期':prior}])
            ops.adopt(path,[f.h])
            stock=60 if case.endswith(('transit','partial')) else 0
            batch.execute(path,batch.preview_new(path,[f.h],{'河北仓':catalog(stock=stock)}))
            info.update(previous_head=f.h,previous_demand=100,previous_allocation=stock)
            if '_policy_' in case:
                import policy_progress, special_plans, test_daily_policy, daily_policy
                from special_fixture import definition,scope
                special_plans.set_enabled(path,'policy',True)
                for kind in ('新增数量','持有下限'):
                    plan=definition('次日验收'+kind,['T'],[dict(store='T',sku='0001',id='T-0001',target='100',goal_type=kind)],
                                    mode=special_plans.LINE_PLAN,execution='daily')
                    plan.update(scope=scope('河北仓'),start=prior+'T00:00:00+08:00',
                                end=(day+datetime.timedelta(days=7)).isoformat()+'T00:00:00+08:00')
                    special_plans.publish(path,plan,'隔离验收')
                with closing(sqlite3.connect(path)) as db,db:
                    lines=policy_progress.freeze(db,['T'],prior)['T']
                    result=test_daily_policy.result(*lines)
                    result['store']='T'
                    result['rows'][0].update(E='0001',AU='河北仓',K=4,L=2,BD=1)
                    policy_progress.publish(db,daily_policy.apply(result),[f.h],prior)
                    events=list(policy_progress.head_events(db,f.h,{}))
                    info['previous_events']=[(e[3],e[4],str(e[5])) for e in events]
                    assert len(events)==2 and all(e[3]=='实配' and int(e[5])==stock for e in events)
        finally:
            f.tearDown()
    repo=warehouse_catalog.Repository(path.parent)
    repo.save(catalog(stock=2000))
    repo.save_route('T',{'primary':'河北仓','secondary':None})
    daily,available,transit={'self':(2,13,0),'sales':(5,2,0),'transit':(8,4,60)}.get(case.split('_')[-1],(2,4,2))
    inputs=['测试店','T','0001','测试商品','件',daily,daily*7,daily*30,available,transit,0,'正常']
    book=openpyxl.Workbook()
    book.active.title='补货建议'
    book.active.append(['仓库/门店名称','仓库/门店编码','商品编码','商品名称','单位类型','日销','周销','月销','可用库存','在途库存','缺货天数（天）','补货状态'])
    book.active.append(inputs)
    book.save(folder/'本日.xlsx')
    book.close()
    info.update(inputs=inputs,source_sha256=digest(folder/'本日.xlsx'))


def prepare(folder, case, base=None, *, order=None):
    import test_lifecycle
    import normal_orders as no
    import work_repository as wr
    import order_lifecycle as lc
    import operations_flow as ops
    path = folder/'settings/workbench.sqlite3'
    info = dict(case=case, isolated=True, synthetic=base is None, live_platform=False, day=wr.today())
    callbacks = {}
    if base is not None:
        assert case=='census' and not path.exists() and not Path(str(base)+'-wal').exists()
        info.update(day='2026-12-12', snapshot_sha256=digest(base))
        shutil.copyfile(base,path)
        assert digest(path)==info['snapshot_sha256']
        return info, callbacks
    if case in ["fresh_self","after_self","fresh_sales","after_sales","fresh_transit","after_transit","after_policy_zero","after_policy_partial"]:
        prepare_following_day(folder,path,case,info)
        return info,callbacks
    if case=='purchase_scope':
        from test_order_redo_p1 import Dual
        c=Dual(folder,operations=True)
        gids=c.begin()
        info.update(heads=c.heads,packages={})
        for wh,gid in gids.items():
            online=c.order(wh,gid)
            c.pay(online)
            if wh=='河北仓':
                import jst_fulfillment as fulfillment
                c.jst.orders[online]['native_status']='发货中(打单拣货)'
                verified,=fulfillment.pull_order_payment(path,[online],c.jst)
                assert verified['payment_locked'],verified
                info['original_verified']=True
            package=c.make_package(wh)
            info['packages'][wh]={k:package[k] for k in ('id','package_file','package_sha256','plan_file','plan_sha256')}
        return info,callbacks
    if case=='scheduled_yield':
        from test_order_redo_p1 import Dual
        c=Dual(folder,operations=True)
        gids=c.begin()
        info['online']={wh:c.order(wh,gids[wh]) for wh in ('山东仓','河北仓')}
        return info,callbacks
    if case=='actions':
        from test_order_redo_p1 import Dual
        c=Dual(folder,operations=True)
        info['gids']=c.begin()
        info['heads']=c.heads
        return info, callbacks
    if case=='parallel':
        from test_order_redo_p1 import Dual,signing_fixture
        import normal_delivery
        c=Dual(folder,operations=True)
        gids=c.begin()
        info['online']=c.order('河北仓',gids['河北仓'],disconnect=True)
        info['heads']=c.heads
        payload=signing_fixture([('U',('山东仓',),12)],count=125)
        payload['lifecycle_flow']=2
        for r in payload['results']['U']['rows']:
            r['_meta']['export_status']='正常'
        job=normal_delivery.job_head(c.work,payload['day'])
        c.repo.confirm(payload,['U'],job['revision'] if job else None,{'U':None},
                       headers_only=True,warehouses={'U':['山东仓']})
        f=test_lifecycle.LifecycleTests()
        f.setUp()
        f.path=path
        f.root=folder
        f.h=next(h for h in lc.current_targets(path) if h['store']=='U')
        def correct(qty):
            f.save('return',[{'门店编码':'U','供货仓':'山东仓','商品编码':'00000','门店确认数量':qty}])
            ops.adopt(path,[f.h])
        correct(12)
        callbacks['并行同单更正']=lambda:correct(9)
        f.tearDown()
        return info,callbacks
    if case=='redo':
        import test_jst as t
        import jst_batches as batch
        import warehouse_catalog
        c=t.Service()
        c.setUp()
        try:
            heads=[c.h]+[c.second_store(f'U{n:02}',f'隔离门店{n}') for n in range(1,52)]
            for part in (heads[:26],heads[26:]):
                p=batch.preview_new(c.path,part,{'河北仓':t.catalog(stock=4000)},manual_order=True)
                receipt=batch.execute(c.path,p)
                assert len(receipt['generated'])==26 and not receipt['errors']
            with closing(sqlite3.connect(c.path)) as src, closing(sqlite3.connect(path)) as db:
                src.backup(db)
            warehouse_catalog.Repository(path.parent).save(t.catalog(stock=7000))
            info['heads']=[h['number'] for h in heads]
            return info,callbacks
        finally:
            c.tearDown()
    f = test_lifecycle.LifecycleTests()
    f.setUp()
    try:
        with closing(sqlite3.connect(f.path)) as src,closing(sqlite3.connect(path)) as target:
            src.backup(target)
        f.path = path
        f.root = folder
        if case in ('save_before','save_after','save_subset','read_subset','return_evidence','two_windows','mixed_zero'):
            import openpyxl
            import lifecycle_io as io
            with closing(sqlite3.connect(path)) as db,db:
                ops.schema(db)
                db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',('oid',1))
                if case=='return_evidence':
                    import test_archive_orders as samples
                    snapshot=copy.deepcopy(f.payload)
                    rows=snapshot['result']['rows']
                    for sku in ('0003','0004'):
                        r=copy.deepcopy(rows[0])
                        r['E']=sku
                        r['_meta']['export_row']=len(rows)+2
                        rows.append(r)
                    snapshot['result']['summary']=samples.sem.summarize(rows)
                    db.execute('UPDATE normal_revisions SET digest=?,payload=? WHERE oid=?',
                               (no.fingerprint(snapshot['result']),no.encode(snapshot,db),'oid'))
            def book(name,rows):
                wb=openpyxl.Workbook();ws=wb.active
                ws.title='门店回传'
                ws.append(io.fields('return'))
                for wh,sku,quantity in rows:
                    fields={'补货单号':'BH-T-ZC-'+('HB' if wh=='河北仓' else 'SD'),'签发修订':1,
                            '门店编码':'T','供货仓':wh,'商品编码':sku,'商品名称':'测试商品','数量单位':'库存单位',
                            io.QUANTITIES['return']:quantity,io.DOCNUM['return']:'QR-01',io.DOCDATE['return']:wr.today()}
                    ws.append([fields.get(k) for k in io.fields('return')])
                wb.save(folder/name);wb.close()
                info.setdefault('samples',{})[name]=dict(rows=rows,sha256=digest(folder/name))
            hb='河北仓';sd='山东仓'
            if case=='return_evidence':
                book('回传改正.xlsx',[(hb,'0001',9),(hb,'0003',6),(hb,'0004',2)])
                book('运营零.xlsx',[(hb,'0001',0),(hb,'0003',0),(hb,'0004',0)])
                book('三种零.xlsx',[(hb,'0001',None),(hb,'0003',0)])
                book('清单外.xlsx',[(hb,'0001',0),(hb,'9999',3)])
            else:
                book('双仓回传.xlsx',[(hb,'0001',11),(sd,'0002',5)])
                if case=='mixed_zero':
                    book('仅河北清零.xlsx',[(hb,'0001',0)])
                    book('一零一正.xlsx',[(hb,'0001',0),(sd,'0002',8)])
                if case=='two_windows':
                    book('单仓更正.xlsx',[(hb,'0001',9)])
                    book('单仓旧版.xlsx',[(hb,'0001',11)])
            return info,callbacks
        if case in ('publish','edited_file'):
            return info,callbacks
        combined = case in ('dual_direct','dual_takeover','dual_retry','dual_busy','dual_unknown','dual_strategy','dual_visual')
        stores = ['T','U'] if combined or case in ('stock','stale','missing','restored','auto_fetch') else ['T','U','V'] if case=='census' else ['T']+['T%02d'%n for n in range(1,27)]
        with closing(sqlite3.connect(path)) as db,db:
            ops.schema(db)
            for store in stores:
                oid = 'oid-'+store.lower() if store!='T' else f.h['oid']
                if store!='T':
                    p = copy.deepcopy(f.payload)
                    p['result'].update(store=store, store_name='隔离门店'+store)
                    d = no.fingerprint(p['result'])
                    db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',
                               (wr.today(),store,'normal_model',oid,f'BH-{store}-ZC',1))
                    db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,d,wr.now(),no.encode(p, db)))
                db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',(oid,1))

        def receive(h, qty=100):
            f.h=h
            f.save('return',[{'门店编码':h['store'],'供货仓':h['warehouse'],'商品编码':next(iter(h['products'])),
                              '门店确认数量':qty}])

        heads=lc.current_targets(path)
        if case=='census':
            chosen = [h for h in heads if h['store']=='T']
            for h in chosen:
                receive(h)
            ops.adopt(path,chosen)
        elif combined or case in ('stock','stale','missing','restored','auto_fetch'):
            import warehouse_catalog
            import test_jst as tj
            ordered=sorted(heads,key=lambda h:(h['warehouse'],h['store']))
            if case=='dual_visual':
                for h in ordered:
                    receive(h,8 if h['store']=='T' else 6)
            elif combined:
                import openpyxl
                import lifecycle_io as io
                wb=openpyxl.Workbook()
                ws=wb.active
                ws.title='门店回传'
                ws.append(io.fields('return'))
                info['scope']=[]
                for h in ordered:
                    q=8 if h['store']=='T' else 6
                    sku=next(iter(h['products']))
                    fields={'补货单号':h['number'],'签发修订':1,'门店编码':h['store'],'供货仓':h['warehouse'],
                            '商品编码':sku,'商品名称':'测试商品','数量单位':'库存单位',io.QUANTITIES['return']:q,
                            io.DOCNUM['return']:'QR-01',io.DOCDATE['return']:wr.today()}
                    ws.append([fields.get(k) for k in io.fields('return')])
                    info['scope'].append(dict(number=h['number'],warehouse=h['warehouse'],sku=sku,requested=q))
                book=folder/'双仓回传.xlsx'
                wb.save(book)
                wb.close()
                info['book_sha256']=digest(book)
            else:
                for h in ordered:
                    receive(h,8 if h['store']=='T' else 6)
                if order:
                    from unittest.mock import patch
                    for i,shop in enumerate(order):
                        with patch.object(wr,'now',return_value=info['day']+f'T08:0{i}:00+08:00'):
                            ops.adopt(path,[h for h in ordered if h['store']==shop])
                else:
                    ops.adopt(path,ordered)
            for wh in ('河北仓','山东仓'):
                data=tj.catalog(wh,stock=10)
                if wh=='山东仓' and case!='missing':
                    data['items']={'0002':{**data['items']['0001'],'商品编码':'0002'}}
                    data['revision']=warehouse_catalog.revision(data['items'])
                warehouse_catalog.Repository(path.parent).save(data)
            if case=='stale':
                first=next(h for h in heads if h['warehouse']=='河北仓' and h['store']=='T')
                def correct():
                    receive(first,6)
                    ops.adopt(path,[first])
                callbacks['前序改为6']=correct
        elif case=='scope':
            hb = [h for h in heads if h['warehouse']=='河北仓']
            for h in hb[:26]:
                receive(h)
            info.update(stale=hb[25]['number'],missing=hb[26]['number'])
            callbacks['上游更正'] = lambda:receive(hb[25],83)
            callbacks['补回传'] = lambda:receive(hb[26],66)
        else:
            raise KeyError(case)
        info['heads'] = [h['number'] for h in heads]
        return info, callbacks
    finally:
        f.tearDown()


def main():
    entry, folder = (Path(p).resolve() for p in sys.argv[1:3])
    selected = sys.argv[3]
    sequence=selected in ('odc_reverse','shadow_reverse','shadow_forward','odc_forward')
    case = 'auto_fetch' if sequence else dict(restored_hb='restored',restored_sd='restored',odc_auto='auto_fetch').get(selected,selected)
    folder.mkdir(parents=True, exist_ok=False)
    for k,d in dict(REPLENISHMENT_DATA_DIR='settings',LOCALAPPDATA='local',APPDATA='roaming',
                    TEMP='temp',TMP='temp').items():
        (folder/d).mkdir(exist_ok=True)
        os.environ[k]=str(folder/d)
    os.environ.update(PYTHONUTF8='1',PYTHONDONTWRITEBYTECODE='1')
    order=(('U','T') if selected.endswith('_reverse') else ('T','U')) if sequence else None
    info, callbacks = prepare(folder,case,Path(sys.argv[4]).resolve() if len(sys.argv)>4 else None,order=order)
    if selected!=case:
        assert info['synthetic'] and not info['live_platform'] and len(sys.argv)==4
        from operating_data.store import Center
        from operating_data.receipts import jst_access
        from jst_one_click_fixture import Component
        root=folder/'settings'
        c=Center.create(root)
        shadow=selected.startswith('shadow_')
        if sequence:info.update(order=order,allocation_shadow=shadow)
        for account in Component(root/'jst_catalog_sync').accounts:
            c.configure(jst_access(account,'allocation_baseline'),{'capture':True,'shadow':shadow,'allocation':not shadow},
                        actor='QA',reason='隔离双仓接续')
        info.update(operating_stock=True,failed_warehouse='河北仓' if selected=='restored_hb' else '山东仓')
    write(folder/'validation.json',info)
    if info['synthetic']:
        write(folder/'synthetic.json',dict(synthetic=True,live_platform=False))
    args = ([sys.executable,'-B'] if entry.suffix=='.py' else [])+[str(entry),'--daily-validation-smoke',str(folder)]
    record = dict(argv=args, windows=platform.platform(), started=time.time(), sha256=digest(entry))
    with (folder/'windows.log').open('wb') as log:
        process = subprocess.Popen(args,cwd=folder,stdout=log,stderr=log)
        record['pid']=process.pid
        write(folder/'entry.json',record)
        interrupted=False
        while process.poll() is None:
            is_commit=case in ('save_before','save_after','save_subset','read_subset')
            marker=folder/('提交中断.json' if is_commit else '已发布未登记.json')
            if (is_commit or case in ('publish','edited_file')) and not interrupted and marker.is_file():
                checkpoint=json.loads(marker.read_text('utf8'))
                if is_commit:
                    assert len(checkpoint['entries'])==2
                    record['interruption']=checkpoint
                else:
                    target=Path(checkpoint['path'])
                    assert target.resolve().parent==folder/'签发' and digest(target)==checkpoint['sha256']
                if checkpoint['pid']==process.pid:
                    process.terminate()
                else:
                    # A Windows virtual environment may use a parent launcher.
                    import psutil
                    child, = [p for p in psutil.Process(process.pid).children(recursive=True)
                              if p.pid==checkpoint['pid'] and str(folder) in p.cmdline()
                              and '--daily-validation-smoke' in p.cmdline()]
                    child.terminate()
                interrupted=True
                record['forced_exit']=process.wait(timeout=15)
                assert record['forced_exit']!=0 and (is_commit or digest(target)==checkpoint['sha256'])
                if case=='edited_file':
                    import openpyxl
                    book=openpyxl.load_workbook(target)
                    book.properties.title='独立样本已有人工修改'
                    book.save(target)
                    book.close()
                    assert digest(target)!=checkpoint['sha256']
                process=subprocess.Popen(args,cwd=folder,stdout=log,stderr=log)
                record['reopened_pid']=process.pid
                write(folder/'entry.json',record)
                continue
            for name in list(callbacks):
                if (folder/(name+'.requested')).is_file():
                    callbacks.pop(name)()
                    (folder/(name+'.ready')).touch()
            if time.time()-record['started']>200:
                record['timeout']=True
                process.terminate()
                process.wait(timeout=15)
            time.sleep(.08)
    record.update(ended=time.time(), returncode=process.returncode)
    write(folder/'entry.json',record)
    result=folder/(case+'-result.json')
    checks=json.loads(result.read_text('utf8')) if result.is_file() else {}
    print(folder, process.returncode, checks.get('passed'), str(checks.get('error',''))[-990:])
    sys.exit(process.returncode or (0 if checks.get('passed') else 1))


if __name__=='__main__':
    main()
