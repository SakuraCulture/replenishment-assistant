"""Prepare a fresh test-only Windows directory and run the application itself."""
from pathlib import Path
import os
import sys
import hashlib
import json
import shutil
import platform
import time
import subprocess
import csv

repo=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(repo/'src'),str(repo/'tests')]


def digest(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def prepare(root,case,freeze,fixtures,n):
    meta=dict(case=case,synthetic=True,live_platform=False)
    if case=='load':
        from test_order_redo_p1 import CONTACT
        import work_repository as wr
        import jst_auto_order
        manifest=json.loads((freeze/'freeze-manifest.json').read_text('utf8'))
        assert manifest['synthetic'] and 0<n<=len(manifest['orders'])
        shutil.copytree(fixtures/'warehouse_catalogs',root/'settings/warehouse_catalogs')
        for name in ('new_product_focus.json','store_supply.json'):
            shutil.copy2(fixtures/name, root/'settings'/name)
        jst_auto_order.save_profile(wr.Repository(root/'settings').path,'ZZQA','河北仓',CONTACT,None)
        meta.update(files=[],orders={})
        for order in manifest['orders'][:n]:
            for f in order['files']:
                p=(freeze/f['path']).resolve()
                assert p.is_relative_to(freeze) and digest(p)==f['sha256']
                meta['files'].append(str(p))
            meta['orders'][order['order']]=order['rows']
    else:
        from test_order_redo_p1 import Dual
        import jst_auto_order as service
        import jst_batches
        from unittest.mock import patch
        from test_order_redo_p1 import signing_fixture
        import openpyxl
        import source_archive
        snapshot=root/'合成原仓档案.xlsx'
        wb=openpyxl.Workbook()
        wb.active.title='原资料'
        wb.active.append(['商品编码','商品状态','虚拟分类'])
        for sku in ('00000','00001'):
            wb.active.append([sku,'启用','普通'])
        wb.save(snapshot)
        wb.close()
        sha=digest(snapshot)
        def fixture(*args,**kwargs):
            payload=signing_fixture(*args,**kwargs)
            for product in payload['results']['T']['rows']:
                product.setdefault('_meta',{})['export_status']='正常'
            payload['catalogs']={wh:dict(source_sha256=sha,sheet='原资料',revision=sha,items={})
                                 for wh in ('山东仓','河北仓')}
            return payload
        with patch('test_order_redo_p1.signing_fixture',fixture):
            c=Dual(root,operations=True)
        source_archive.capture(c.path,snapshot,sha)
        meta.update(heads=c.heads,online={})
        for wh in c.heads:
            qty=100
            c.manual(wh,'return',qty)
            c.manual(wh,'operations',qty)
            stock=0 if case=='zero' and wh=='河北仓' else 60
            c.catalogs[wh]=c.stock(wh,stock)
            if case=='manual':
                gid=c.allocate([wh])[wh]
                result=service.prepare(c.path,[{'gid':gid,'head':c.heads[wh]}])
                assert not result['failed'],result
                meta['online'][wh]=result['ready'][0]
            elif case=='hold':
                gid=c.allocate([wh])[wh]
                c.manual(wh,'operations',80)
                c.catalogs[wh]=c.stock(wh,75)
    return meta


def main():
    entry,root=map(lambda p:Path(p).resolve(),sys.argv[1:3])
    case=sys.argv[3]
    if case in ('reopen','manual_reopen'):
        meta=json.loads((root/'synthetic.json').read_text('utf8'))
        assert meta['case']=={'reopen':'zero','manual_reopen':'manual'}[case] and meta['live_platform'] is False
    else:
        root.mkdir(parents=True,exist_ok=False)
        for d in ('temp','settings','local','roaming'):
            (root/d).mkdir()
    os.environ.update(REPLENISHMENT_DATA_DIR=str(root/'settings'),LOCALAPPDATA=str(root/'local'),
                      APPDATA=str(root/'roaming'),TMP=str(root/'temp'),TEMP=str(root/'temp'),PYTHONUTF8='1')
    if case=='manual':
        import jst_manual_outcome as outcome
        target=root/'program-data'/'日常单经办权限.json'
        assert target.resolve().is_relative_to(root.resolve())
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text(json.dumps({outcome.CANCEL:{'河北仓':[outcome.principal()]},
                                      outcome.ABSENT:{'山东仓':[outcome.principal()]}},ensure_ascii=False),'utf8')
    if case not in ('reopen','manual_reopen'):
        meta=prepare(root,case,*( [Path(sys.argv[4]).resolve(),Path(sys.argv[5]).resolve(),int(sys.argv[6])]
                                       if case=='load' else [None,None,0]))
        if case=='load' and sys.argv[7:]==['--memory-wait']:
            assert len(meta['orders'])==3
            meta['memory_wait']=True
        (root/'synthetic.json').write_text(json.dumps(meta,ensure_ascii=False,default=str,indent=2),'utf8')
    command=([sys.executable,'-B'] if entry.suffix=='.py' else [])+[str(entry),'--daily-flow-smoke',str(root),case]
    record=dict(entry=str(entry),sha256=digest(entry),windows=platform.platform(),case=case,started=time.time())
    from performance_counters import Counters

    ctr=Counters()
    with (root/(case+'-windows.log')).open('wb') as log,(root/(case+'-performance.csv')).open('w',encoding='utf-8-sig',newline='') as fp:
        proc=subprocess.Popen(command,cwd=root,stdout=log,stderr=log)
        record['pid']=proc.pid
        def publish():
            (root/(case+'-launch.json')).write_text(json.dumps(record,ensure_ascii=False,indent=2),'utf8')
        publish()
        write=csv.writer(fp)
        write.writerow(('epoch','physical_free','commit_free','system_cpu','main_pid_metrics'))
        last=None
        while proc.poll() is None:
            try:
                sysstats=ctr.system()
                ticks=sysstats['cpu_idle_ticks'],sysstats['cpu_total_ticks']
                cpu=100*(1-(ticks[0]-last[0])/(ticks[1]-last[1])) if last and ticks[1]>last[1] else None
                last=ticks
                write.writerow([time.time(),sysstats['physical_available_bytes'],
                                sysstats['commit_limit_bytes']-sysstats['commit_total_bytes'],cpu,str(ctr.process(proc.pid,handle=int(proc._handle)))])
                fp.flush()
            except Exception as exc:
                record['sampling_error']=str(exc)
            time.sleep(.5)
            if time.time()-record['started'] > (3000 if case=='load' else 160):
                proc.terminate()
                proc.wait(15)
                record['timeout']=True
        record.update(exitcode=proc.returncode,ended=time.time())
        publish()
        print(record)
        sys.exit(proc.returncode)


if __name__=='__main__':
    main()
