"""Two workbenches, mixed authorities, accepted scheduled and manual inputs."""
from contextlib import closing
from pathlib import Path
import json
import shutil
import tempfile
import unittest

from operating_data.receipts import ax_event
from operating_data.store import Center
from operating_data.readers import paths_for
from test_scheduled_replenishment import fixture, sr
import prep_policy as policy


def adopt(root,data,day,use='scheduled'):
    """Turn the same two original files into separate, issued local receipts."""
    center=Center.create(root)
    cid='qa-preparation'
    account=dict(merchant_code='demo',account_id='tester')
    files=data['files']
    codes=[f['warehouse_code'] for f in files]
    cmd=dict(protocol_version=1,operation='replenishment.export',command_id=cid,account_binding=account,
             scope=dict(warehouse_codes=codes))
    ctx=dict(day=day,stores=[dict(buyerWarehouseCode=c,buyerWarehouseName='测试'+c) for c in codes])
    cfg=root/'aoxiang/component-state/config/portable.config.json'
    cfg.parent.mkdir(parents=True,exist_ok=True)
    cfg.write_text(json.dumps(dict(enabled=True,tenantBinding=dict(merchantCode='demo',accountId='tester'),
                                   targets=ctx['stores'])),'utf8')
    results=[]
    for i,f in enumerate(files):
        path=root/'aoxiang/component-state/command-files'/cid/f"{i}-{f['sha256']}.xlsx"
        path.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(f['file'],path)
        f.update(file=str(path),index=i,account_binding=account,rows=2,columns=11,run_id='r',task_id='t'+str(i),
                 bytes=path.stat().st_size,collected_at=day+'T08:00:00+08:00')
        results.append(dict(state='SUCCEEDED',index=i,warehouse_code=codes[i],task_id=f['task_id'],run_id='r',result=dict(f)))
    from aoxiang_jobs import Jobs,fingerprint
    rec=dict(id=cid,request=cmd,items=results,state='SUCCEEDED',sequence=1,fingerprint=fingerprint(cmd))
    jobs=Jobs(root/'aoxiang/jobs.sqlite3')
    jobs.register(cmd,ctx)
    jobs.observe(cid,rec)
    for i,f in enumerate(files):
        event=ax_event(dict(id=cid,context=ctx,command=cmd,record=rec),i)
        center.configure(event.access,dict(capture=True,scheduled=True,daily=True),actor='QA',reason='允许正式读取')
        f['operating']=dict(mode='active',ref=center.capture(event,Path(f['file'])),use=use)
    data.update(command_id=cid,request=cmd,context=ctx)
    return data


class ReadPolicy(unittest.TestCase):
    def test_bounds_applied_to_every_file(self):
        for rows in (None,True,0,-2,20001,2.0):
            self.assertFalse(policy.bounded([(rows,10)]))
        for cols in (None,'2',False,0,-1,65):
            self.assertFalse(policy.bounded([(1,cols)]))
        self.assertEqual(policy.bounded([]),0)
        self.assertEqual(policy.bounded([(1,1)]),1)
        self.assertEqual(policy.bounded([(1,1),(19999,64)]),20000)
        self.assertEqual(policy.bounded([(2,1),(19999,64)]),0)

    def test_explicit_independent_concurrent_setting(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        path=fixture(root)[0].path
        before=policy.read(path)
        self.assertEqual(before[1:3],(True,True))
        policy.save(path,before,True,False,'测试')
        self.assertFalse(policy.enabled(path,'scheduled'))
        self.assertTrue(policy.enabled(path,'manual'))
        with self.assertRaises(policy.wr.Conflict):
            policy.save(path,before,False,True,'测试')
        policy.save(path,policy.read(path),False,True,'测试二')
        self.assertFalse(policy.enabled(path,'manual'))
        self.assertTrue(policy.enabled(path,'scheduled'))

    def test_index_can_only_refine_expansion_after_the_actual_file_is_eligible(self):
        from unittest.mock import patch
        from prep_budget import Capacity,MIB
        from types import SimpleNamespace
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        info=adopt(root,fixture(root)[-1],sr.stamp().date().isoformat())
        paths=paths_for(info)
        path=paths[0]
        files={path:info['files'][0]['sha256']}
        scopes={path:{'A'}}
        effective={}
        args=(root,'A',files,scopes,paths.choices,'scheduled')
        with patch('operating_data.store_head.allocation_rows',return_value=1) as probe:
            self.assertFalse(policy.independent(*args,dimensions={},effective=effective))
            self.assertFalse(effective)
            probe.assert_not_called()
            self.assertEqual(policy.independent(*args,effective=effective),2)
            self.assertEqual(effective,{'A':1})
        from scheduled_reads import Request,read_sales
        sources=((path,files[path],frozenset({'A'}),json.dumps(paths.choices[path])),)
        grouped,_=read_sales(Request('A',str(root),sources))
        count=len(grouped['selected'])
        self.assertGreater(count,0)
        with self.assertRaisesRegex(ValueError,'去重后商品数与版本索引不一致'):
            read_sales(Request('A',str(root),sources,effective=count+1))
        self.assertEqual(len(read_sales(Request('A',str(root),sources,effective=count))[0]['selected']),count)
        source=SimpleNamespace(sizes={'A':15000},effective_sizes={'A':1875})
        amount=Capacity(None,source,{},None).estimate('A')
        self.assertEqual(amount,(128*MIB+15000*24*1024)*6//5+256*MIB)
        source.effective_sizes={}
        self.assertEqual(Capacity(None,source,{},None).estimate('A'),384*MIB+15000*96*1024)

    def test_per_store_path_coverage(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        info=adopt(root,fixture(root)[-1],sr.stamp().date().isoformat())
        paths=paths_for(info)
        path=paths[0]
        files={path:info['files'][0]['sha256']}
        scopes={path:{'A'}}
        sources=paths.choices
        pre=policy.independent
        self.assertEqual(pre(root,'A',files,scopes,sources,'scheduled'),2)
        self.assertFalse(pre(root,'A',files,scopes,sources,'daily'))
        self.assertFalse(pre(root,'A',files,scopes,{},'scheduled'))
        self.assertFalse(pre(root,'A',files,scopes,dict(sources,**{path:dict(sources[path],mode='shadow')}),'scheduled'))
        self.assertFalse(pre(root,'A',files,{path:{'A','B'}},sources,'scheduled'))
        self.assertFalse(pre(root,'A',{},scopes,sources,'scheduled'))
        self.assertFalse(pre(root,'A',files,scopes,sources,'scheduled',dimensions={}))
        self.assertFalse(pre(root,'A',{**files,'missing':'hash'},scopes,sources,'scheduled'))
