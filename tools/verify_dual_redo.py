"""Isolated, two-warehouse cancellation tests. Uses only synthetic responses."""
import argparse
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from threading import Event

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tests')]
from verify_order_redo_exe import seed, read, sha
from aoxiang_directory import atomic_json as write


@contextmanager
def laboratory(folder,component):
    wire=folder/'laboratory'
    wire.mkdir(exist_ok=True)
    for name in ('ready','stop'):
        (wire/name).unlink(missing_ok=True)
    env={**os.environ,'REPLENISHMENT_BUSINESS_DB':str(folder/'settings/workbench.sqlite3')}
    with (folder/'lab.log').open('ab') as log:
        process=subprocess.Popen([str(component/'runtime/node.exe'),str(ROOT/'tools/dual_redo_lab.mjs'),str(folder)],
            env=env,cwd=component,stdout=log,stderr=log,creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            limit=time.monotonic()+30
            while not (wire/'ready').is_file():
                if process.poll() is not None or time.monotonic()>limit:
                    raise RuntimeError((folder/'lab.log').read_text('utf8')[-1600:])
                time.sleep(.05)
            yield
        finally:
            (wire/'stop').write_text('1')
            process.wait(20)


def seed_pair(folder,wh,variant,component):
    import purchases
    from aoxiang_workflows import Workflows
    from aoxiang_workflow_runner import Runner
    from dual_redo_fixture import ControlledAx
    from test_order_redo_p1 import Dual
    assert not folder.exists()
    spec=seed(folder,('redo',wh,''),None,component,mapping_version='f'*64)
    p=spec['old_preview']
    spec.update(case='daily-dual-redo',kind='dual',scenario=variant,decision='reuse',
                oid=p['intent']['basis']['oid'],original_id=p['id'],redo_quantity=spec['quantity'][wh])
    data=read(folder/'controlled-jst.json')
    data[spec['originals'][wh]['online']].update(native_status='已付款待审核',status='awaiting')
    write(folder/'controlled-jst.json',data)
    write(folder/'synthetic.json',spec)
    case=Dual.__new__(Dual)
    case.path=folder/'settings/workbench.sqlite3'
    case.heads={h['warehouse']:h for h in purchases.targets(case.path)}
    case.workflow=Workflows(case.path.parent/'aoxiang',business_path=case.path)
    with laboratory(folder,component):
        api=ControlledAx(folder,spec,component,'seed')
        api.start()
        api.request('purchase.reserve',package_file=p['package_file'],package_sha256=p['package_sha256'])
        # Populate the original batch with its frozen preview, like the runner.
        # A legacy ledger may have no original financial summary.
        if variant=='legacy':
            queued=case.queue(wh,p)
        else:
            intent=p['intent']
            summary=dict(quantity=intent['totalQuantity'],amount=intent['totalAmount'],
                         sku_count=len(intent['rows']),supplier=intent['supplierCode'],
                         payment_amount=intent['paymentTotalAmount'],rounding_delta=intent['roundingDelta'])
            preview=case.workflow.prepare([case.heads[wh]])
            preview=case.workflow.update(preview['id'],state='READY',position=0,changes={
                'state':'PREPARED','summary':summary,
                'package':{k:p[k] for k in ('id','package_file','package_sha256','plan_file','plan_sha256')}})
            queued=case.workflow.upload(preview['id'],[0],preview['sequence'])
        runner=Runner(case.workflow,api,component,case.path,cancel=Event(),delay=.01,verification_wait=1,verification_interval=.01)
        original=runner.run(queued['id'])
        item=original['items'][0]
        assert item['state']=='BOUND', (item.get('error'),(folder/'lab.log').read_text('utf8')[-800:])
        spec.update(upload=queued['id'],old_po=item['result']['binding']['orderId'])
        records=api.request('purchase.list')['items']
        assert len(records)==1
        if variant in ('partial','legacy'):
            api.request('lab.observe',purchase_id=p['id'],nativeStatus='部分入库')
        record=api.request('receipt.status',purchase_id=p['id'])
        case.workflow.configure_schedules(records,60,False)
        case.workflow.observe_schedule(p['id'],record)
        api.close()
    if variant=='legacy':
        # Preserve the immutable observation files and old run log. Drop only
        # the new fields which pre-trail releases did not save in the ledger.
        ledger=case.path.parent/'aoxiang/component-state/state.sqlite'
        with closing(sqlite3.connect(ledger)) as db,db:
            row=json.loads(db.execute('SELECT payload FROM purchase_receipts WHERE id=?',(p['id'],)).fetchone()[0])
            row.pop('receiptTrailVersion')
            row.pop('receivingEvidence')
            db.execute('UPDATE purchase_receipts SET payload=? WHERE id=?',(json.dumps(row),p['id']))
    spec['heads']=case.heads
    write(folder/'synthetic.json',spec)
    return spec


def exercise(folder,exe,phase,component):
    if phase in ('cancel','reject'):
        spec=read(folder/'synthetic.json')
        data=read(folder/'controlled-jst.json')
        data[spec['originals'][spec['warehouse']]['online']].update(native_status='已取消',status='review')
        write(folder/'controlled-jst.json',data)
    env=os.environ.copy()
    for key in ('QT_PLUGIN_PATH','PYTHONHOME','PYTHONPATH','REPLENISHMENT_PORTABLE_PATHS','QT_QPA_PLATFORM'):
        env.pop(key,None)
    env.update(LOCALAPPDATA=str(folder/'test-appdata'),APPDATA=str(folder/'test-roaming'),
               REPLENISHMENT_DATA_DIR=str(folder/'settings'),PYTHONUTF8='1',PYTHONHASHSEED='0')
    if exe:
        env['PATH']=os.pathsep.join((str(Path(env['WINDIR'])/'System32'),env['WINDIR']))
        command=[str(exe)]
    else:
        command=[sys.executable,'-B',str(ROOT/'src/app.py')]
        env['QT_QPA_PLATFORM']='offscreen'
    command+=['--dual-redo-smoke',str(folder),phase]
    with laboratory(folder,component),(folder/(phase+'-process.log')).open('xb') as log:
        tick=time.monotonic()
        proc=subprocess.Popen(command,cwd=folder,env=env,stdout=log,stderr=log,creationflags=subprocess.CREATE_NO_WINDOW)
        try:code=proc.wait(135)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(10)
            raise
    report=folder/(phase+'-report.json')
    result=read(report) if report.exists() else {}
    write(folder/(phase+'-entry.json'),dict(pid=proc.pid,argv=command,rc=code,seconds=round(time.monotonic()-tick,3),
        exe_sha256=sha(exe) if exe else None,phase=phase,report=report.name))
    assert code==0 and result.get('passed'),(phase,code,result.get('error'),str(report))
    assert result['frozen_exe']==bool(exe) and result['synthetic'] and not result['live_platform']
    if exe:
        info=read(exe.parent/'_internal/build_info.json')
        assert all(result['build'][k]==info[k] for k in ('source_commit','build_id','source_archive_sha256'))
    return result


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--out',type=Path,required=True)
    a.add_argument('--exe',type=Path)
    a.add_argument('--warehouse',choices=['河北仓','山东仓'],default='河北仓')
    a.add_argument('--variant',choices=['dual','jst','ax','partial','disconnect','late','unknown','legacy'],default='dual')
    a.add_argument('--only',nargs='+')
    a.add_argument('--queue-lock',action='store_true',help='Block the first recovery read of a new preview in the isolated queue')
    args=a.parse_args()
    root=args.out.resolve()
    exe=args.exe.resolve() if args.exe else None
    component=(exe.parent/'_internal' if exe else ROOT)/'components/aoxiang'
    os.environ.update(REPLENISHMENT_DATA_DIR=str(root/'settings'),LOCALAPPDATA=str(root/'test-appdata'),APPDATA=str(root/'test-roaming'))
    if root.exists():
        assert args.only and (root/'synthetic.json').is_file()
        data=read(root/'synthetic.json')
        assert data['case']=='daily-dual-redo' and data['synthetic'] is True and data['live_platform'] is False
    else:
        root.parent.mkdir(parents=True,exist_ok=True)
        data=seed_pair(root,args.warehouse,args.variant,component)
        if args.queue_lock:
            data['queue_lock_probe']=True
            write(root/'synthetic.json',data)
        print('sealed',data['warehouse'],data['old_po'],flush=True)
    phases=args.only or {
        'dual':['void','cancel','allocate','recover','prepay','review','rebuild','verify'],
        'disconnect':['void','cancel','allocate','recover','prepay','review','ax-drop','ax-resume','verify'],
        'jst':['cancel','allocate','recover','review','guard'],
        'ax':['void','rebuild','verify'],
        'partial':['void','guard','reject'],
        'legacy':['void','guard','reject'],
        'late':['void','ax-late','recheck'],
        'unknown':['void','ax-unknown','recheck'],
    }[data['scenario']]
    for phase in phases:
        if phase=='seed':continue
        print('start',phase,flush=True)
        r=exercise(root,exe,phase,component)
        print('pass',phase,r['steps'],flush=True)


if __name__=='__main__':
    main()
