from copy import deepcopy

from operating_data import picker
import test_operating_bridge as fixtures
from test_operating_store import Fixture
from store_originals import verify_originals


class FrozenUpdate(Fixture):
    def setUp(self):
        super().setUp()
        jobs,cid,rec,event,path=fixtures.Observer._insert(self)
        jobs.observe(cid,rec)
        self.event,self.file=event,path
        self.c.configure(event.access,dict(update=True),actor='qa',reason='demo')
        self.ref=self.c.capture(event,path)
        self.key=str(path)
        info=dict(code=event.access.scope,sha256=event.source_sha,command_id=cid)
        self.request=dict(proof={self.key:info},day=event.day,originals=jobs.path.parent)

    def read(self):
        return verify_originals(self.request,[self.key],lambda _:None,None)

    def test_resume_uses_the_same_item_without_reacquiring(self):
        proof=self.read()
        self.request['proof']=proof
        self.file.rename(self.file.with_suffix('.off'))
        self.assertEqual(proof,self.read())
        self.assertEqual(self.ref,proof[self.key]['operating']['ref'])
        self.c.configure(self.event.access,dict(update=False),actor='qa',reason='demo')
        with self.assertRaises(ValueError):
            self.read()

    def test_wrong_day_or_different_durable_proof_cannot_replace(self):
        proof=self.request['proof']=self.read()
        changed=deepcopy(proof)
        changed[self.key]['operating']['ref']['dataset']='3'*64
        self.request['proof']=changed
        with self.assertRaises(ValueError):
            self.read()
        self.request.update(proof=proof,day='2025-01-02')
        with self.assertRaises(ValueError):
            self.read()

    def test_picker_requires_an_explicit_unique_original_and_unchanged_scope(self):
        day=self.event.day
        def confirm(*rows):
            return picker.confirm(self.root,day,'update',rows,lambda _:None,None)
        (one,),skipped=picker.offers(self.root,day,'update',lambda _:None,None)
        self.assertEqual(0,skipped)
        self.assertEqual(self.ref,confirm(one)['files'][0]['operating']['ref'])
        for rows in [(one,one),(one,dict(one,command='other',scope='XX')),
                     (dict(one,proof=dict(self.ref,owner='other')),)]:
            with self.assertRaises(ValueError):
                confirm(*rows)
