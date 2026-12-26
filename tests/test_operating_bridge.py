from pathlib import Path
import shutil
from test_operating_store import Fixture
from operating_data.audit import token
from operating_data import bridge,catalog
from operating_data.receipts import ax_event
from aoxiang_jobs import Jobs,fingerprint


class Observer(Fixture):
    def _insert(self):
        jobs=Jobs(self.root/'aoxiang/jobs.sqlite3')
        cid='qa-observe'
        folder=jobs.path.parent/'component-state/command-files'/cid
        folder.mkdir(parents=True)
        path=folder/('0-'+self.v.source_sha+'.xlsx')
        shutil.copyfile(self.p,path)
        binding=dict(merchant_code='qa',account_id='a')
        cmd=dict(protocol_version=1,command_id=cid,account_binding=binding,
                 scope={'warehouse_codes':[self.a.scope]},operation='replenishment.export')
        target=dict(buyerWarehouseCode=self.a.scope, buyerWarehouseName='隔离门店')
        from aoxiang_directory import atomic_json
        config=jobs.path.parent/'component-state/config/portable.config.json'
        config.parent.mkdir(exist_ok=True)
        atomic_json(config,dict(enabled=True,tenantBinding=dict(merchantCode='qa',accountId='a'),
                                targets=[target]))
        job=jobs.register(cmd,dict(day=self.v.day,stores=[target]))
        result=dict(account_binding=binding,warehouse_code=self.a.scope,file=str(path),
                    sha256=self.v.source_sha,bytes=self.v.size,rows=3,columns=14,run_id='r',task_id='t',
                    collected_at=self.v.collected)
        rec=dict(id=cid,request=cmd,state='SUCCEEDED',sequence=1,fingerprint=fingerprint(cmd),items=[
              dict(state='SUCCEEDED',index=0,warehouse_code=self.a.scope,run_id='r',task_id='t',result=result)])
        v=ax_event(dict(job,record=rec),0)
        return jobs,cid,rec,v,path

    def test_observe_when_allowed_only(self):
        jobs,cid,rec,v,path=self._insert()
        jobs.observe(cid,rec)
        self.assertEqual([],self.c.history(v.access))
        self.c.configure(v.access,{'capture':True},actor='a',reason='b')
        bridge.observe_ax(jobs.path,jobs.get(cid),None)
        t=bridge._thread
        if t:
            t.join(20)
        self.assertEqual(1,len(self.c.history(v.access)))
        self.assertEqual('SUCCEEDED',jobs.get(cid)['state'])
        self.assertEqual(self.c.reference(v),self.c.reference(catalog.discover(self.root)[0].event))
        jobs.observe(cid,rec)
        self.assertEqual(1,self.counts()['dataset'])

    def test_shadow_file_mismatch_observable_legacy_not_modified(self):
        jobs,cid,rec,v,path=self._insert()
        self.c.configure(v.access,{'capture':True},actor='a',reason='b')
        path.write_bytes(b'changed')
        jobs.observe(cid,rec)
        t=bridge._thread
        if t:
            t.join(20)
        self.assertIn('原件',bridge.notices()[-1])
        self.assertEqual('SUCCEEDED',jobs.get(cid)['state'])
        self.assertFalse(self.c.history(v.access))
        self.assertEqual(1,self.counts()['incident'])
