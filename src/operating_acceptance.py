"""Assertions for closed daily continuity fixtures. Never activate features here."""
from __future__ import annotations

from operating_data.identity import Access
from operating_data.store import Center


def verify_absent(root,spec,sample,name,digest):
    file=sample/name
    ref=spec['odc']['versions'][name]
    if (not file.resolve().is_relative_to(sample) or file.exists() or ref['source_sha']!=digest
            or ('ax' if name.startswith('sales/') else 'jst')!=ref['access']['platform']):
        raise ValueError('无原件样本路径、来源或摘要不符')
    Center(root/'settings').verify(ref,Access(**ref['access']),'history')


def verify_adoption(walk):
    loaded=walk.win.loaded
    cfg=walk.spec['odc']
    expected=[v for k,v in cfg['versions'].items() if k.startswith('sales/')]
    actual=[f.get('operating',{}).get('ref') for f in loaded['intake']['files']]
    if cfg['mode']=='shadow':
        ok=not any(actual) and bool(getattr(loaded,'secondary',None))
    else:
        ok=(len(actual)==len(expected)>0 and all(expected.count(v)==1 for v in actual)
            and len(set(v['dataset'] for v in actual))==len(actual))
    walk.mark('采用清单逐店核对原采集版本',ok,expected=len(expected),
              mode=cfg['mode'],actual=[v['dataset'] if v else None for v in actual])


def update(driver,before,old):
    import json
    from unittest.mock import patch
    from aoxiang_jobs import Jobs
    from store_resume_smoke import TT
    from store_resume_cases import ready,no_change,verify_difference,save_draft
    from store_resume_evidence import documents,save
    d=driver
    h=d.h
    cfg=json.loads((d.root/'odc.json').read_text('utf-8'))
    missing=d.case=='odcMissing'
    if missing:
        d.require(len(before)==25 and TT not in before and d.v.counts['资料就绪']==25,
                  '25 家已有结果，只有目标门店待补',counts=d.v.counts)
    if d.case=='odcForty':
        d.require(len(before)==40 and any(set(x.get('verified_stores',{}))=={TT,'D03'}
                  for x in h.loaded['intake']['files']),'40 家中两店原来共用一份资料')
    with patch.object(Jobs,'dispatch',side_effect=AssertionError('禁止额外派发导出')) as send:
        d.click(d.v.version_button)
        d.settled()
        reports=h.loaded['intake']['files']
        refs=[x['operating'] for x in reports if x.get('operating')]
        d.require(len(refs)==1 and refs[0]==dict(mode='active',use='update',ref=cfg['ref'])
                  and len(d.report['reads'])==1 and len(d.report['reads'][0])==1,
                  '只读取并采用所选原采集版本',actual=refs)
        ready(d,before)
        after=d.observe('after')
        no_change(d,before,after,[TT])
        if not missing:
            verify_difference(d,before,after)
        d.require(send.call_count==0,'本地采用没有派发新导出',dispatches=send.call_count)
        save_draft(d)
    afterdocs=documents(h.work_repository.path)
    save(d.out/'documents-after.json',afterdocs)
    d.require(old==afterdocs,'原单、付款、采购及履约版本保持原值')


def fresh_schedule(walk,manager,catalogs,files,calls):
    """Leave first-time verification inside the worker's ordinary sales step."""
    from scheduled_smoke import SyntheticPlatforms
    from aoxiang_acquisition import manifest
    from aoxiang_jobs import Jobs
    from time import perf_counter
    cfg=walk.spec['odc']
    specs=[r for k,r in cfg['versions'].items() if k.startswith('sales/')]
    provisional={'files':[dict(file=str(p),warehouse_code=p.stem) for p in files]}
    folder=walk.path.parent/'aoxiang'
    converted={k:(dict(v,operating=dict(v['operating'],use='scheduled'))
                  if v.get('operating') else v) for k,v in catalogs.items()}

    class LocalReceipts(SyntheticPlatforms):
        def sales(self,runner,basis):
            start=perf_counter()
            job=Jobs(folder/'jobs.sqlite3').get(cfg.get('command','qa-frozen-ax'))
            trace=[]
            def progress(text):
                trace.append([round(perf_counter()-start,4),str(text)])
                runner.progress(text)
            result=manifest(job,folder/'component-state',use='scheduled',cancel=self.cancel,progress=progress)
            refs=[item['operating']['ref'] for item in result['files']]
            if len(refs)!=len(specs) or not specs or any(
                    ref.get(key)!=value for ref,spec in zip(refs,specs) for key,value in spec.items()):
                raise ValueError('定时任务未沿同一冻结样本完整入库')
            calls['first_intake']=dict(seconds=perf_counter()-start,steps=trace,refs=refs)
            return result

    return lambda cancel:LocalReceipts(manager.repo,converted,provisional,cancel,calls)


def scheduled_inputs(walk,catalogs):
    from aoxiang_jobs import Jobs
    from aoxiang_acquisition import manifest
    cfg=walk.spec['odc']
    folder=walk.path.parent/'aoxiang'
    job=Jobs(folder/'jobs.sqlite3').get(cfg.get('command','qa-frozen-ax'))
    value=manifest(job,folder/'component-state',use='scheduled')
    refs=[f['operating']['ref'] for f in value['files']]
    expected=[r for k,r in cfg['versions'].items() if k.startswith('sales/')]
    walk.mark('定时本轮采用原采集号和逐店版本',refs==expected and len(refs)>0,
              ids=[v['dataset'] for v in refs])
    return {k:(dict(v,operating=dict(v['operating'],use='scheduled'))
               if v.get('operating') else v) for k,v in catalogs.items()},value


def scheduled_result(walk,run):
    from operating_data.schedules import check
    check(walk.win.scheduled.repo,run)
    plan=walk.spec['odc']
    actual=run.get('operating',{})
    if plan['mode']=='active':
        expected={'sales'}
        for key,ref in plan['versions'].items():
            code=ref['access']['scope']
            if key.startswith('sales/'):
                expected.update(['input:'+code,'result:'+code])
            elif key.startswith('catalogs/'):
                expected.add('catalog:'+code)
        walk.mark('定时逐店验收、输入、结果的采用回执完整',set(actual)==expected,receipts=actual)
    else:
        walk.mark('对照侧无定时采用回执',not actual)


def archive_sample(path,warehouse,products,stock,carton=1):
    """Closed synthetic data only. Catalog rows as returned by the native full report."""
    import openpyxl
    import warehouse_catalog as wc
    workbook=openpyxl.Workbook()
    sheet=workbook.active
    sheet.title='商品主题分析'
    fields=list(dict.fromkeys([*wc.ARCHIVE_REQUIRED,'首次入库时间','采购在途','标准装箱数量',
                                '商品条码','库存单位','订单占有数','补充观察']))
    sheet.append(fields)
    for sku,price in products.items():
        values={'商品编码':sku,'产品分类':'测试','基本售价':float(price),'出库箱规':carton,
                '启用':'启用','可用数':stock,'商品名':'合成商品'+warehouse,'商品创建日期':'2024-12-01',
                '商品标签':'','主仓实际库存':stock,'首次入库时间':'2024-12-02','采购在途':0,
                '标准装箱数量':carton,'商品条码':'00690'+sku,'库存单位':'件','订单占有数':0,
                '补充观察':'离线合成'}
        sheet.append([values[k] for k in fields])
    workbook.save(path)
    workbook.close()


def native_item(source,batch,item,at,number,count):
    import catalog_sync_validation as validation
    wh=item['account']['warehouse']
    account=item['account']
    scope=dict(kind='jst_full_archive',coid=account['expectedCoid'],uid=account['expectedUid'],
               warehouse=wh,company=account['expectedCompany'],queriedAt=at,exportedAt=at,
               taskId=str(number),reportScope='account_default',expectedRows=count,
               query=dict(sales='unlimited',enabled='all',excludeZero=False,excludeCancelledBeforeShipment=True))
    sha=validation.digest(source)
    item['receipt']=validation.validate(dict(schema=1,file=str(source),warehouse=wh,sha256=sha,
            expected_rows=count,candidate=str(source.with_suffix('.json')),evidence=scope))
    item.update(stage='READY_TO_ADOPT',native=dict(file=str(source),sha256=sha,scope=scope,
            nativeTaskRef=str(number),completedAt=at,expectedRows=count,bytes=source.stat().st_size))


def stock_fixture(client,batch,item,observation):
    """Simulated platform side only. Production code still checks and publishes this result."""
    import time
    from datetime import datetime
    from jst_one_click_fixture import SKUS
    from aoxiang_directory import atomic_json
    cfg=client.operating_test
    dest=client.folder/'downloads'/batch['id']/item['id']
    if dest.resolve()!=dest or dest.parent.parent!=client.folder/'downloads':
        raise ValueError('隔离采集目录错误')
    dest.mkdir(parents=True)
    wh=item['warehouse']
    path=dest/'库存.xlsx'
    products=getattr(client,'catalog_items',{}).get(wh) or {SKUS[wh]:2}
    archive_sample(path,wh,products,client.stock[wh],getattr(client,'carton',1))
    batch.update(operation_id=batch['id'],allocationPreview=True)
    item.update(observation=observation)
    at=datetime.now().astimezone().isoformat()
    number=100000+int(batch['id'][:8],16)
    native_item(path,batch,item,at,number,len(products))
    gate=client.folder.parent.parent/'qa-stock-gates'
    gate.mkdir(exist_ok=True)
    if cfg.get('absent'):
        from operating_data.receipts import jst_event
        from operating_data.warehouses import candidate
        center=Center(client.folder.parent)
        event=jst_event(batch,item)
        center.capture(event,path)
        # Freeze exactly the typed projection and verify it against the
        # validator before the external fault test removes all raw copies.
        catalog=candidate(center.root,batch,item,lambda _:None,None)
        if catalog.get('operating',{}).get('mode')!='active':
            raise ValueError('无原件实验未取得活动版本')
    atomic_json(gate/(batch['id']+'.json'),dict(batch=batch,sha=item['native']['sha256'],
                when=at,path=str(path),absent=cfg.get('absent',False)))
    if cfg.get('absent'):
        end=time.monotonic()+55
        while not (gate/(batch['id']+'.ready')).exists():
            if time.monotonic()>end:
                raise TimeoutError('未完成隔离原件步骤')
            time.sleep(.04)
        if path.exists():
            raise ValueError('源表仍在，不能验证缺件办理')
    return {}


def verified_stock(ui,wh,bid,item,native,sample,progress,cancel,*,stock=10):
    """Closed platform fixture. Exercise the actual receipt validator, adoption,
    stock lock and version reader instead of injecting a pre-approved balance.
    """
    from datetime import datetime
    from catalog_sync import Adoptions,adopt_allocation_stock
    from jst_one_click_fixture import Component
    from warehouse_catalog import Repository
    from operating_data.receipts import jst_event
    if not ui.spec.get('synthetic') or ui.spec.get('live_platform') is not False:
        raise ValueError('仅限离线合成回执')
    root=ui.path.parent
    c=Center(root)
    client=Component(root/'jst_catalog_sync')
    account=next(a for a in client.accounts if a['warehouse']==wh)
    item.update(account=account,expected_catalog_digest=Repository(root).current_digest(wh))
    b=dict(id=bid,operation_id=bid,purpose='default_catalog',items=[item],allocationPreview=True)
    p=client.folder/'downloads'/bid/item['id']/'库存.xlsx'
    if p.resolve()!=p or p.exists() or not p.is_relative_to(client.folder/'downloads'):
        raise ValueError('重复获取或隔离样本路径异常')
    p.parent.mkdir(parents=True,exist_ok=True)
    products={s:2 for s in sample['items']}
    archive_sample(p,wh,products,stock)
    native_item(p,b,item,datetime.now().astimezone().isoformat(),native,len(products))
    a=jst_event(b,item).access
    if ('shadow' if ui.spec.get('allocation_shadow') else 'allocation') not in c.features(a):
        raise ValueError('隔离场景未预先授权本仓分配读取')
    import copy
    state=copy.deepcopy(dict(batches=[b],accounts=client.accounts))
    service=Adoptions(root,ui.path,client.folder,state_reader=lambda _:state)
    client.batches[bid]=b
    client.start()
    try:
        ack=adopt_allocation_stock(service,b,item,progress or (lambda _:None),cancel,client=client)
    finally:
        client.close(timeout=3)
    item.update(adoption=ack,stage='APPLIED')
    return dict(batch=b,stopped=False)


def shadow_preview(session):
    """Observe the ordinary comparison once for each warehouse order."""
    from unittest.mock import patch
    from operating_data.warehouses import Balances
    previous=Balances.check
    pairs=[]
    session.report['balances']=pairs
    def observed(self,warehouse,first,second,remainder):
        previous(self,warehouse,first,second,remainder)
        if second is not None:
            pairs.append(dict(warehouse=warehouse,quantity=second[0]['quantity'],remaining=dict(remainder)))
    with patch.object(Balances,'check',observed):
        session.stock()


def check_preview(session,plans):
    from contextlib import closing
    from work_repository import read_connection
    sequence=session.spec['order']
    shadow=session.spec.get('allocation_shadow')
    expected=[8,2] if sequence==['T','U'] else [6,4]
    for wh in ('河北仓','山东仓'):
        observed=[p['head']['store'] for p in plans if p['head']['warehouse']==wh]
        if observed!=sequence:
            raise AssertionError(('分配顺序',observed,sequence))
        if shadow:
            actual=[int(float(p['quantity'])) for p in session.report['balances'] if p['warehouse']==wh]
            if actual!=expected:
                raise AssertionError(('影子分配',actual,expected))
    with closing(read_connection(session.path)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        counts={name:db.execute('SELECT count(*) FROM '+name).fetchone()[0] if name in tables else 0
                for name in ('jst_reservations','jst_locks','jst_batches','jst_generations','jst_active',
                             'jst_runs','jst_steps','jst_auto_orders','odc_receipts')}
    session.log('预览尚未确认，核对正式占用与引用',counts=counts,order=sequence,shadow=shadow)
    for name,n in counts.items():
        if n and (shadow or name!='odc_receipts'):
            raise AssertionError(('预览产生额外业务效果',name,n))
