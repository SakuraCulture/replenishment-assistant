"""Prepare disposable Windows fixtures and accept an unpacked Windows candidate."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]


def write(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2),'utf-8')


def sandbox(root):
    os.environ.update(LOCALAPPDATA=str(root/'local'),APPDATA=str(root/'roaming'),
                      PYTHONUTF8='1',REPLENISHMENT_DATA_DIR=str(root/'settings'))


def seed(root):
    root.mkdir(parents=True,exist_ok=False)
    sandbox(root)
    sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tests')]
    from test_signing_failures import SigningFailures
    from test_preissue import row
    import normal_delivery
    import normal_orders
    import new_product_focus as focus
    import export_settings
    import lifecycle_store
    import purchases
    import result_semantics as sem
    import work_repository as wr
    from aoxiang_workflows import Workflows

    payload=SigningFailures().payload(2)
    first=payload['results']['S1']
    for sku in ('000001','000002'):
        first['rows'].append({**row(sku,q=0,step=1),'H':0,'I':0,'J':0,'K':0,'L':0,'N':0})
    first['rows'][0].update(E='000003',BD=1,AS=8,BV=8,_candidate_qty=8,_candidate_amount=8)
    first['summary']=sem.summarize(first['rows'])
    for result in payload['results'].values():
        for item in result['rows']:
            item.update(A=result['store_name'],C='QA-SUP',F='QA-'+item['E'],AT='正常',AV='普通')
    for state in payload['states'].values():
        state['error']=None
    profile=focus.empty(payload['day'][:7]);profile['items']=[dict(sku='000002',name='本月样本品',focused=True)]
    profile['revision']=focus.revision(profile)
    payload.update(new_focus=profile,loaded=None,catalogs={},profile=None,store_presets={},overrides={},
                   default_by_store={},sales=[],products=None,legacy=True,concurrency=2,exception=False,
                   store_ui={},admission_required=False,lifecycle_flow=2)

    issue=root/'issue';issue.mkdir()
    write(issue/'synthetic.json',{'synthetic':True,'live_platform':False})
    issue_settings=issue/'settings'
    wr.Repository(issue_settings)
    export_settings.save(issue_settings/export_settings.FILENAME,'',monthly_new_sheet_editable=True)
    issued_payload=deepcopy(payload)
    result=issued_payload['results']['S1']
    moving=result['rows'][0]
    moving.update(D='灵芝燕麦黑芝麻坚果谷物营养早餐冲饮复合粉（独立小袋装）低温烘焙家庭分享装每袋三十克合成验收商品',
                  V=2.75,_candidate_amount=22)
    result['rows'].append({**moving,'E':'000004','F':'QA-000004','D':'筛选后隐藏的合成商品',
                           'V':1.25,'AS':3,'BV':3,'_candidate_qty':3,'_candidate_amount':3.75})
    result['summary']=sem.summarize(result['rows'])
    write(issue/'draft.json',issued_payload)
    upload={'000001':7,'000003':9}
    write(issue/'WPS-修改预期.json',upload)

    frozen=root/'frozen';frozen.mkdir()
    work=wr.Repository(frozen/'settings')
    repository=normal_orders.Repository(work)
    (frozen/'seed-export').mkdir()
    normal_delivery.execute_batch(repository,normal_delivery.prepare_batch(repository,payload,['S1','S2']),frozen/'seed-export')
    heads=purchases.targets(work.path)
    assert len(heads)==4
    with closing(work.connect()) as db,db:
        lifecycle_store.schema(db)
        for h in heads:
            db.execute("INSERT INTO lifecycle_events(at,oid,revision,warehouse,stage,version,action,detail) VALUES(?,?,?,?,?,1,'隔离样本',?)",
                       (wr.now(),h['oid'],h['revision'],h['warehouse'],'return',h['number']))
    ax=Workflows(work.path.parent/'aoxiang',business_path=work.path)
    workflow=ax.prepare(heads)
    cache=work.path.parent/'payment_matching/index-v1.sqlite3'
    cache.parent.mkdir()
    cache_keys=[]
    with closing(sqlite3.connect(cache)) as db,db:
        db.execute('CREATE TABLE views(k TEXT PRIMARY KEY,projection TEXT NOT NULL)')
        for h in heads:
            key=wr.dumps([h['oid'],h['warehouse']]);cache_keys.append(key)
            db.execute('INSERT INTO views VALUES(?,?)',(key,wr.dumps(h)))
    metadata=dict(workflow=workflow['id'],cache_keys=sorted(cache_keys),heads=heads,parents=repository.headers())
    write(frozen/'fixture.json',metadata)
    write(frozen/'synthetic.json',{'synthetic':True,'live_platform':False})
    for case in ('legacy','protected','rollback','cancel','incompatible-main','incompatible-ax','baseline'):
        path=root/case
        path.mkdir()
        shutil.copytree(frozen/'settings',path/'settings')
        shutil.copy(frozen/'fixture.json',path/'fixture.json')
        shutil.copy(frozen/'synthetic.json',path/'synthetic.json')
        if case!='legacy':
            guard(path/'settings')
        if case=='rollback':
            with closing(sqlite3.connect(path/'settings/payment_matching/index-v1.sqlite3')) as db,db:
                db.execute("CREATE TRIGGER fail_cache_delete BEFORE DELETE ON views BEGIN SELECT RAISE(ABORT,'QA_CACHE_ROLLBACK'); END")


def guard(settings):
    with closing(sqlite3.connect(settings/'workbench.sqlite3')) as db,db:
        db.execute('CREATE TABLE host_format(version INTEGER PRIMARY KEY,previous_backup TEXT NOT NULL)')
        db.execute("INSERT INTO host_format VALUES(1,'fixture')")
        for table,verb in (('normal_orders','DELETE'),('lifecycle_events','DELETE'),('normal_revisions','DELETE')):
            db.execute(f"CREATE TRIGGER qa_{table} BEFORE {verb} ON {table} "
                       "BEGIN SELECT CASE WHEN host_writer_version()<>1 THEN RAISE(ABORT,'QA_MAIN_GUARD') END; END")
    with closing(sqlite3.connect(settings/'aoxiang/workflows.sqlite3')) as db,db:
        for verb in ('UPDATE','DELETE'):
            db.execute(f"CREATE TRIGGER qa_workflow_{verb} BEFORE {verb} ON ax_workflows "
                       "BEGIN SELECT CASE WHEN daily_writer_version()<>1 THEN RAISE(ABORT,'QA_AX_GUARD') END; END")
    with closing(sqlite3.connect(settings/'payment_matching/index-v1.sqlite3')) as db,db:
        db.execute('CREATE TABLE host_format(version INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO host_format VALUES(1)')
        db.execute("CREATE TRIGGER qa_cache_guard BEFORE DELETE ON views "
                   "BEGIN SELECT CASE WHEN host_writer_version()<>1 THEN RAISE(ABORT,'QA_INDEX_GUARD') END; END")


def baseline(root, source):
    sandbox(root)
    sys.path.insert(0,str(source/'src'))
    import data_maintenance as maintenance
    import purchases
    import work_repository as wr
    path=root/'settings/workbench.sqlite3'
    heads=purchases.targets(path)
    scoped=next(h for h in heads if h['store']=='S1' and h['warehouse']=='河北仓')
    import normal_orders
    parent=next(h for h in normal_orders.Repository.from_existing_work(wr.Repository.open_existing(path)).headers() if h['store']=='S1')
    rows=[]
    for name,target in [('单仓',scoped),('整店',parent)]:
        t=time.perf_counter()
        plan=maintenance.inspect_deletion(path,[target])
        preview=time.perf_counter()-t
        marks=[]
        t=time.perf_counter()
        try:maintenance.execute(path,plan,True,lambda text:marks.append(str(text)))
        except sqlite3.OperationalError as e:
            assert 'no such function: host_writer_version' in str(e),str(e)
            rows.append(dict(case=name,preview_seconds=preview,execute_seconds=time.perf_counter()-t,error=str(e),stages=marks))
        else:raise AssertionError('旧版错误未复现')
        assert heads==purchases.targets(path)
    write(root/'旧版同样本复现.json',rows)


def exercise(root, exe, case):
    profile=root/('local-'+case)
    env={**os.environ,'REPLENISHMENT_DATA_DIR':str(root/'settings'),'LOCALAPPDATA':str(profile),
         'APPDATA':str(root/'roaming'),'PYTHONUTF8':'1'}
    env.pop('QT_QPA_PLATFORM',None)
    command=[str(exe.resolve())] if exe else [sys.executable,str(ROOT/'src/app.py')]
    with (root/(case+'-process.log')).open('wb') as log:
        completed=subprocess.run([*command,'--maintenance-issued-smoke',str(root),case],cwd=root,env=env,
                                 stdout=log,stderr=log,timeout=160)
    report=root/(case+'-ui.json')
    path_exists=report.is_file()
    result=json.loads(report.read_text('utf-8')) if path_exists else {}
    print(case,result.get('passed'),str(result.get('error',''))[-2100:],flush=True)
    if completed.returncode or not result.get('passed') or (exe and not result['frozen']):
        return False
    return True


def main():
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);p.add_argument('--seed',action='store_true')
    p.add_argument('--baseline-source',type=Path);p.add_argument('--exe',type=Path);p.add_argument('--cases',nargs='*')
    a=p.parse_args()
    if a.seed:seed(a.root)
    if a.baseline_source:baseline(a.root/'baseline',a.baseline_source)
    if a.cases:
        verdicts=[exercise(a.root/('issue' if case=='return' else case),a.exe,case) for case in a.cases]
        if not all(verdicts):sys.exit(1)

if __name__=='__main__':main()
