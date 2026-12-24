"""Independent analysis task receipts with a non-empty original catalogue."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import copy
import unittest

from test_operating_warehouses import make_catalog
from operating_data.store import Center
from operating_data.receipts import jst_event
import work_repository
import warehouse_catalog as wc
from stockout_task import Bridge


class Publication(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/'settings'
        self.work=work_repository.Repository(self.root)
        self.center=Center.create(self.root)
        self.catalogs=wc.Repository(self.root)
        self.batches={}
        def read(batch_id):
            b=copy.deepcopy(self.batches[batch_id])
            return dict(batches=[b],accounts=[b['items'][0]['account']])
        session=SimpleNamespace(folder=self.root/'jst_catalog_sync',read_status=read)
        host=SimpleNamespace(repository=SimpleNamespace(folder=self.root),work_repository=self.work,
                             catalog_sessions=SimpleNamespace(session=session))
        self.bridge=Bridge(host,Event(),lambda _:None)

    def prepare(self,wh,code,**options):
        _,_,p=make_catalog(self.root,wh,quantity=11,command='prior'+code)
        self.catalogs.save(wc.import_catalog(p,wh))
        before=self.catalogs.current_digest(wh)
        self.assertTrue(before)
        b,i,p=make_catalog(self.root,wh,quantity=27,command=code,purpose='stockout_analysis',**options)
        i.update(stage='READY_TO_ADOPT',observation=dict(warehouse=wh,current_catalog_digest=before))
        self.center.configure(jst_event(b,i).access,dict(capture=True,shadow=True,stockout=True),actor='QA',reason='test')
        self.batches[code]=b
        self.bridge.catalog_batches.add(code)
        return b,i,p

    def test_both_replay_without_mutating_original(self):
        for wh,code in [('山东仓','sd'),('河北仓','hb')]:
            with self.subTest(warehouse=wh):
                b,i,_=self.prepare(wh,code)
                original=copy.deepcopy(b)
                ack=self.bridge.publish_catalog(code,i['id'])
                self.assertTrue(ack['apply_id'])
                self.assertEqual(self.bridge.publish_catalog(code,i['id']),ack)
                self.assertEqual(b,original)
                self.assertEqual(self.catalogs.catalogs()[wh]['items']['00123']['可用数'],27)

    def test_superseded_does_not_overwrite(self):
        b,i,_=self.prepare('山东仓','a')
        _,_,p=make_catalog(self.root,quantity=39,command='new')
        self.catalogs.save(wc.import_catalog(p,'山东仓'))
        self.assertTrue(self.bridge.publish_catalog('a','item')['superseded'])
        self.assertEqual(self.catalogs.catalogs()['山东仓']['items']['00123']['可用数'],39)

    def test_bad_original_never_accepted(self):
        b,i,p=self.prepare('河北仓','b')
        for f in [lambda j:j['native'].update(expectedRows=2),
                  lambda j:j['native']['scope'].update(uid='foreign'),
                  lambda j:j['receipt'].update(source_sha256='0'*64),
                  lambda j:j.update(expected_catalog_digest='changed')]:
            bad=copy.deepcopy(i)
            f(bad)
            with self.assertRaises(ValueError):jst_event(b,bad)
        p.write_bytes(b'changed')
        with self.assertRaises(Exception):self.bridge.publish_catalog('b','item')
        self.assertEqual(self.catalogs.catalogs()['河北仓']['items']['00123']['可用数'],11)
