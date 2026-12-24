from contextlib import closing
from decimal import Decimal
from pathlib import Path
import copy
import sqlite3
import tempfile
import unittest

from openpyxl import Workbook
import catalog_sync as sync
import catalog_sync_validation as validation
import work_repository
import warehouse_catalog as wc
from operating_data.audit import ReviewRequired
from operating_data.receipts import jst_event
from operating_data.store import Center
from operating_data import warehouses


def make_catalog(root,warehouse='山东仓',*,quantity=10,command='qa',purpose='allocation_baseline',count=1,quarantine=0,stamp='2026-02-28T10:00:00+08:00'):
    p=root/'jst_catalog_sync/downloads'/command/'item'/'源.xlsx'
    p.parent.mkdir(parents=True)
    book=Workbook()
    fields=list(dict.fromkeys([*wc.ARCHIVE_REQUIRED,'首次入库时间','采购在途','标准装箱数量','商品条码']))
    book.active.append(fields)
    row={'商品编码':'00123','产品分类':'测试','基本售价':2,'出库箱规':1,'启用':'启用',
         '可用数':quantity,'商品名':'合成品','商品创建日期':'2024-12-01','商品标签':'常规',
         '主仓实际库存':quantity,'首次入库时间':'2024-12-02','采购在途':0,'标准装箱数量':1,'商品条码':'00123'}
    for index in range(count):
        current=row if count==1 else dict(row,商品编码=f'{index+100:07}')
        if index>=count-quarantine:
            current={'商品编码':current['商品编码'],'启用':'备用','可用数':0}
        book.active.append([current.get(k) for k in fields])
    book.save(p)
    book.close()
    t=stamp
    a=dict(expectedUid='2',expectedCoid='1',warehouse=warehouse)
    scope=dict(kind='jst_full_archive',coid='1',uid='2',warehouse=warehouse,company='测试',
               queriedAt=t,exportedAt=t,taskId='125',reportScope='account_default',expectedRows=count,
               query=dict(sales='unlimited',enabled='all',excludeZero=False,excludeCancelledBeforeShipment=True))
    receipt=validation.validate(dict(schema=1,file=str(p),warehouse=warehouse,sha256=validation.digest(p),
              candidate=str(p.with_suffix('.json')),expected_rows=count,evidence=scope))
    item=dict(id='item',receipt=receipt,account=a,expected_catalog_digest=None,
              native=dict(file=str(p),sha256=receipt['source_sha256'],scope=scope,nativeTaskRef='125',
                          completedAt=t,expectedRows=count,bytes=p.stat().st_size))
    batch=dict(id=command,operation_id='task-'+command,purpose=purpose,items=[item])
    return batch,item,p


class WarehouseRead(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.s=Path(t.name)/'settings'
        self.path=work_repository.Repository(self.s).path
        self.c=Center.create(self.s)
        self.b,self.i,self.p=make_catalog(self.s)
        self.v=jst_event(self.b,self.i)
        self.i['observation']=sync.stock_observation(self.path,'山东仓')
        self.ad=sync.Adoptions(self.s,self.path,self.s/'jst_catalog_sync')

    def enable(self,**flags):
        self.c.configure(self.v.access,flags,actor='qa',reason='t')

    def test_order_sequence_shadow_preserves_original_decisions_and_has_no_reservations(self):
        self.enable(capture=True,shadow=True)
        notes=[]
        ack=self.ad.apply(self.b,self.i,notes.append)
        self.assertTrue(any('双路核对通过' in v for v in notes))
        catalog=self.ad.catalogs.catalogs()['山东仓']
        self.assertNotIn('operating',catalog)
        stocks={'山东仓':dict(catalog=catalog)}
        for order,expected in [((8,6),['8','2']),((6,8),['6','4'])]:
            parallel=warehouses.preview(self.path,stocks,{'山东仓':ack},notes.append,None)
            balance={'00123':Decimal('10')}
            got=[]
            for n in order:
                out=parallel.apply('山东仓',[dict(sku='00123',base_quantity=n)],balance,False)
                got.append(out[0]['quantity'])
            self.assertEqual(expected,got)
            self.assertEqual(Decimal('10'),balance['00123'])
        with closing(sqlite3.connect(self.path)) as db:
            for name in ['jst_reservations','jst_locks','jst_batches']:
                if db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(name,)).fetchone():
                    self.assertEqual(0,db.execute('SELECT count(*) FROM '+name).fetchone()[0])

    def test_analytics_and_reference_keep_signed_fields_without_binary_copies(self):
        from order_analytics import Evidence
        import source_archive
        self.enable(capture=True,history=True,allocation=True)
        self.c.capture(self.v,self.p)
        self.p.rename(self.p.with_suffix('.held'))
        self.ad.apply(self.b,self.i)
        self.p.with_suffix('.json').rename(self.p.with_suffix('.validated'))
        catalog=self.ad.catalogs.catalogs()['山东仓']
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(source_archive.read(db,catalog['source_sha256']))
            evidence=Evidence(db)
            facts=evidence.source(catalog)
            self.assertTrue(facts['present'])
            self.assertEqual(facts['items']['00123']['可用数'],10)
            self.assertEqual(facts['items']['00123']['source_row'],2)
            # A cache hit by byte digest alone must not admit a different binding.
            forged=copy.deepcopy(catalog)
            forged['operating']['ref']['dataset']='0'*64
            with self.assertRaises(ReviewRequired):
                evidence.source(forged)
            with self.assertRaises(ReviewRequired):
                Evidence(db).source({**catalog,'warehouse':'河北仓'})
            self.enable(history=False)
            self.assertFalse(Evidence(db).source(catalog)['present'])

    def test_old_layout_keeps_exact_revision_and_unchanged_raw_details(self):
        current=validation.candidate(self.i['receipt'])
        old=copy.deepcopy(current)
        old.pop('catalog_details')
        old.pop('purchase_price_fields')
        current['catalog_details']=['商品属性']
        current['items']['00123']['商品属性']='新增列'
        current['revision']=wc.revision(current['items'])
        warehouses.compare_catalog(old,current)
        self.assertEqual('新增列',current['items']['00123']['商品属性'])
        self.assertEqual(old,warehouses.projection(old,current))
        current['items']['00123']['基本售价']=0
        with self.assertRaises(ReviewRequired):
            warehouses.compare_catalog(old,current)

    def test_verified_without_raw_keeps_receipt_and_rejects_other_warehouse(self):
        self.enable(capture=True,allocation=True)
        self.c.capture(self.v,self.p)
        self.p.rename(self.p.with_suffix('.held'))
        ack=self.ad.apply(self.b,self.i)
        old=self.ad.catalogs.catalogs()['山东仓']
        self.assertEqual(self.c.reference(self.v),old['operating']['ref'])
        self.assertEqual(ack,self.ad.apply(self.b,self.i))
        stocks={'山东仓':dict(catalog=old)}
        parallel=warehouses.preview(self.path,stocks,{'山东仓':ack},lambda _:None,None)
        self.assertIsNone(parallel)
        self.assertEqual(old,stocks['山东仓']['catalog'])
        with self.assertRaises(ReviewRequired):
            wc.import_catalog(self.p,'河北仓',operating=old['operating'],root=self.s)
        wrong=copy.deepcopy(stocks)
        wrong['山东仓']['catalog']['items']['00123']['可用数']=42
        with self.assertRaises(ReviewRequired):
            warehouses.preview(self.path,wrong,{'山东仓':ack},lambda _:None,None)
        self.enable(allocation=False)
        with self.assertRaises(ReviewRequired):
            warehouses.preview(self.path,stocks,{'山东仓':ack},lambda _:None,None)
