from contextlib import closing
from pathlib import Path
from unittest.mock import patch
import copy
import sqlite3
import tempfile
import unittest

import catalog_sync as sync
import work_repository
from operating_data.audit import ReviewRequired
from operating_data.receipts import jst_event
from operating_data.store import Center
from operating_data import warehouses,inventory
from test_operating_warehouses import make_catalog


class InventoryTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.s=Path(t.name)/'settings'
        self.path=work_repository.Repository(self.s).path
        self.c=Center.create(self.s)
        self.b,self.i,self.p=make_catalog(self.s,purpose='default_catalog')
        self.b['allocationPreview']=True
        self.v=jst_event(self.b,self.i)
        self.assertEqual(self.v.access.purpose,'allocation_baseline')
        self.i['observation']=sync.stock_observation(self.path,'山东仓')
        self.ad=sync.Adoptions(self.s,self.path,self.s/'jst_catalog_sync')
        self.enable(capture=True,allocation=True)

    def enable(self,**flags):
        self.c.configure(self.v.access,flags,actor='qa',reason='t')

    def test_wire_preview_stays_default_but_not_a_product_receipt(self):
        ack=self.ad.apply(self.b,self.i)
        self.assertEqual('default_catalog',ack['purpose'])
        c=self.ad.catalogs.catalogs()
        v=c['山东仓']
        self.assertEqual('allocation',v['operating']['use'])
        self.assertEqual(self.c.reference(self.v),v['operating']['ref'])
        self.assertNotIn('operating',warehouses.published(self.s,c,'daily',print,None)['山东仓'])
        self.enable(daily=True,scheduled=True)
        import json
        folder=self.s/'jst_catalog_sync'
        with self.assertRaises(ReviewRequired):
            warehouses.published(self.s,c,'daily',print,None)
        (folder/'store.guard.json').write_text(json.dumps(dict(storeId='test')))
        path=folder/'jobs.json'
        def bind(**override):
            a=dict(self.i['account'],enabled=True,mappingVerified=True)
            a.update(override)
            path.write_text(json.dumps(dict(schemaVersion=1,storeId='test',accounts={'sd':a})))
        for replacement in [dict(expectedUid='changed'),dict(expectedCoid='changed'),
                            dict(enabled=False),dict(warehouse='河北仓'),dict(mappingVerified=False)]:
            bind(**replacement)
            with self.assertRaises(ReviewRequired):
                warehouses.published(self.s,c,'daily',print,None)
        bind()
        new=warehouses.published(self.s,c,'daily',print,None)['山东仓']
        self.assertEqual(v['operating']['ref'],new['operating']['ref'])
        self.assertEqual('daily',new['operating']['use'])
        self.assertEqual('allocation',v['operating']['use'])
        with self.assertRaises(ReviewRequired):
            warehouses.published(self.s,c,'scheduled',print,None,continuing=True)
        with self.assertRaises(ReviewRequired):
            warehouses.published(self.s,c,'allocation',print,None)
        with self.assertRaises(ReviewRequired):
            warehouses.preview(self.path,{'山东仓':dict(catalog=new)},{'山东仓':ack},print,None)
        v['source_observation']['company']='未核实'
        with self.assertRaises(ReviewRequired):
            warehouses.published(self.s,c,'daily',print,None)

    def test_apply_recovery_only_acknowledges_the_existing_published_version(self):
        with patch.object(self.ad,'mark',side_effect=OSError('interrupt')):
            with self.assertRaises(OSError):
                self.ad.apply(self.b,self.i)
        original=self.ad.catalogs.current_digest('山东仓')
        self.assertIsNotNone(original)
        with self.c.reader() as db:
            self.assertEqual(['RESERVED'],[r[0] for r in db.execute('select state from binding')])
        self.assertEqual('APPLIED',self.ad.recover()[0]['state'])
        self.assertEqual([],self.ad.recover())
        self.ad.apply(self.b,self.i)
        self.assertEqual(original,self.ad.catalogs.current_digest('山东仓'))
        with self.c.reader() as db:
            self.assertEqual(['APPLIED'],[r[0] for r in db.execute('select state from binding')])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(1,db.execute('select count(*) from odc_receipts').fetchone()[0])
            db.execute('delete from odc_receipts')
            db.commit()
        with self.assertRaises(ReviewRequired):
            self.ad.apply(self.b,self.i)
        self.assertEqual(original,self.ad.catalogs.current_digest('山东仓'))

    def test_candidate_absent_needs_equality_confirmation_and_immutable_projection(self):
        self.c.capture(self.v,self.p)
        cp=self.p.with_suffix('.json')
        self.p.rename(self.p.with_suffix('.held'))
        saved=cp.rename(self.p.with_suffix('.candidate'))
        def read():
            return warehouses.candidate(self.s,self.b,self.i,print,None)
        with self.assertRaises(ReviewRequired):
            read()
        saved.rename(cp)
        old=read()
        cp.rename(saved)
        self.assertEqual(old,read())
        with self.c.writer('qa') as db:
            db.execute("update catalog_check set projection_sha='changed'")
        with self.assertRaises(ReviewRequired):
            read()

    def test_batch_ledger_rejects_missing_reference_or_changed_stock(self):
        ack=self.ad.apply(self.b,self.i)
        data=self.ad.catalogs.catalogs()['山东仓']
        spec=dict(batch_id='batch',preview_digest='d'*64,states={'山东仓':['bid']})
        stock=dict(catalog=data,batch_id='batch',bid='bid',warehouse='山东仓')
        stocks={'山东仓':stock}
        with self.assertRaises(ReviewRequired):
            inventory.batch(self.path,spec,stocks,print,None)
        warehouses.preview(self.path,stocks,{'山东仓':ack},print,None)
        self.assertEqual(stock['stock_apply_id'],ack['apply_id'])
        mark=inventory.batch(self.path,spec,stocks,print,None)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            mark.attach(db)
        mark.acknowledge()
        spec['stocks']=stocks
        self.assertEqual(inventory.verify_batch(self.path,spec),{'山东仓':data['operating']['ref']})
        bad=copy.deepcopy(spec)
        bad['stocks']['山东仓']['catalog']['operating']['ref']['event']='x'
        with self.assertRaises(ReviewRequired):
            inventory.verify_batch(self.path,bad)
        spec.pop('operating')
        with self.assertRaises(ReviewRequired):
            inventory.verify_batch(self.path,spec)
