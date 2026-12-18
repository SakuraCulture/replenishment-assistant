import concurrent.futures
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from operating_data.audit import file_digest,token,ReviewRequired
from operating_data.identity import Access,Event
from operating_data.store import Center
from operating_data.workbook import CODEC,PARSER

FIELDS=['仓库/门店编码','商品编码','日销','周销','月销','可用库存','在途库存','缺货天数（天）']
LONG='0001234567890123456789012'


def sample(path,*,n=3,code='0001',sku=LONG,missing=False,formula=False,stock=-1):
    book=Workbook()
    sheet=book.active
    sheet.title='补货建议'
    header=FIELDS+['新列','毛利','毛利','毛利','原金额','错误值']
    if missing:
        header[4]='？'
    sheet.append(header)
    for i in range(n):
        sheet.append([code,sku if i<2 else str(i),0,None,2,stock,0,1,'=1+1' if formula else '',
                      11,22,33,'654321.000000000001','#DIV/0!'])
    sheet.row_dimensions[3].hidden=True
    extra=book.create_sheet('说明')
    extra.sheet_state='hidden'
    extra.append(['附页'])
    extra['B4']='尾行'
    book.save(path)
    book.close()


def event(path,cmd='fixed-job',day='2026-03-31',n=3,access=None):
    a=access or Access('ax',token('企业A'),'0001','replenishment')
    t=day+'T00:00:01+08:00'
    return Event(a,cmd,'0','T001',day,t,t,file_digest(path),path.stat().st_size,token('request',cmd),n)


class Fixture(unittest.TestCase):
    def setUp(self):
        area=tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root=Path(area.name)/'settings'
        self.root.mkdir()
        with closing(sqlite3.connect(self.root/'workbench.sqlite3')) as db:
            db.execute('create table old_orders(id integer primary key)')
        self.c=Center.create(self.root)
        self.p=self.root.parent/'原表.xlsx'
        sample(self.p)
        self.v=event(self.p)
        self.a=self.v.access

    def counts(self):
        with self.c.reader() as db:
            return {t:db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                    for t in ('intake_event','dataset','incident','operation','partition')}


class Intake(Fixture):
    def test_columns_rows_types_auxiliary_and_compatibility(self):
        ref=self.c.capture(self.v,self.p)
        with self.c.open(ref,self.a) as reader:
            self.assertEqual([1,2,3],[r[2] for r in reader.structure['maps'][0]['fields'] if r[1]=='毛利'])
            rows=list(reader.rows(1,verify_projection=True))
            self.assertEqual(4,len(rows))
            self.assertEqual(1,rows[2][1])
            self.assertEqual([10,11,12],[c[0] for c in rows[1][2] if c[2] in ('11','22','33')])
            self.assertEqual({'业务输入':2,'同编码另行':1,'表头':1},reader.structure['maps'][0]['counts'])
            self.assertEqual('e',rows[2][2][-1][1])
            self.assertEqual('hidden',reader.sheets[1]['state'])
            self.assertEqual([1,4],[r[0] for r in reader.rows(2)])
        import engine
        expected=engine.read_identified(self.p,'sales',FIELDS)
        self.p.unlink()
        self.assertEqual(expected,self.c.read_table(ref,self.a,'daily',FIELDS))
        self.assertEqual(6,self.c.verify(ref,self.a)['rows'])

    def test_independent_readback_releases_writer_and_detects_late_corruption(self):
        from operating_data.reference import Reference
        read=Reference.rows
        changed=[]
        def concurrent(book,n):
            if n==2:
                # The first sheet has been fully compared. A second connection
                # can commit now. Tampering must prevent index publication.
                path=self.c.locate(self.v.month)[0]
                with closing(sqlite3.connect(path,timeout=.01)) as db,db:
                    changed.append(db.execute("UPDATE source_row SET row_sha=zeroblob(32) WHERE sheet=1 AND row_no=2").rowcount)
            yield from read(book,n)
        with patch.object(Reference,'rows',concurrent):
            with self.assertRaisesRegex(ReviewRequired,'索引|摘要'):
                self.c.capture(self.v,self.p)
        self.assertEqual([1],changed)
        self.assertFalse(self.c.history(self.a))
        with self.c.reader() as db:
            self.assertEqual('WAITING',db.execute('SELECT state FROM dataset').fetchone()[0])

    def test_revision_receipt_and_scope(self):
        ref=self.c.capture(self.v,self.p)
        self.assertEqual(ref,self.c.capture(self.v,self.p))
        self.assertEqual(ref,self.c.capture(replace(self.v,origin='history'),self.p))
        self.assertNotEqual(ref,self.c.capture(event(self.p,'second'),self.p))
        self.assertEqual({'intake_event':2,'dataset':2,'incident':0,'operation':2,'partition':1},self.counts())
        loc=self.c.locate(self.v.month)
        with self.c.month_reader(loc) as db:
            self.assertEqual(1,db.execute('SELECT count(*) FROM content').fetchone()[0])
        other=replace(self.a,account=token('企业B'))
        self.assertRaises(ReviewRequired,self.c.verify,ref,other)
        self.assertRaises(ReviewRequired,self.c.verify,ref,self.a,'allocation')
        sample(self.p,stock=3)
        self.assertRaises(ReviewRequired,self.c.capture,event(self.p),self.p)
        self.assertEqual(1,self.counts()['incident'])
        for key in ('third','fourth'):
            self.c.capture(event(self.p,key),self.p)
            sample(self.p,stock=8)
        self.c.capture(event(self.p,'fifth','2026-04-01'),self.p)
        self.assertEqual(4,len(self.c.history(self.a,'2026-03-31')))
        self.assertEqual(2,len(self.c.partitions()))
        self.assertEqual(-1,self.c.read_table(ref,self.a,'daily',FIELDS)[2][0]['可用库存'])

    def test_cross_store_long_identifier_missing_column_and_formula_are_review_only(self):
        for i,kw in enumerate([dict(code='1'),dict(sku=12345678901234567),dict(missing=True),dict(formula=True)]):
            sample(self.p,**kw)
            v=event(self.p,str(i))
            self.assertRaises(ReviewRequired,self.c.capture,v,self.p)
            self.assertFalse(self.c.history(self.a))
            self.assertRaises(ReviewRequired,self.c.reference,v)
            ref=self.c.by_id(v.dataset_id(CODEC,PARSER),self.a,review=True)
            with self.c.open(ref,self.a,review=True) as reader:
                self.assertEqual(4,len(list(reader.rows(1))))
            self.assertRaises(ReviewRequired,self.c.verify,ref,self.a,'daily')

    def test_read_corrupt_content_projection_and_absent_partition(self):
        ref=self.c.capture(self.v,self.p)
        loc=self.c.locate(self.v.month)
        with self.c.month_writer(loc,'fixture') as db:
            db.execute("UPDATE source_row SET sku='X' WHERE row_no=2")
        self.assertRaisesRegex(ReviewRequired,'第 2 行',self.c.verify,ref,self.a)
        with self.c.month_writer(loc,'fixture') as db:
            db.execute("UPDATE source_block SET data=zeroblob(10) WHERE sheet=1")
        self.assertRaises(ReviewRequired,self.c.read_table,ref,self.a,'daily',FIELDS)
        loc[0].rename(loc[0].with_suffix('.lost'))
        self.assertRaises(ReviewRequired,self.c.verify,ref,self.a)
        self.assertRaises(ReviewRequired,self.c.capture,self.v,self.p)
        self.assertFalse(loc[0].exists())

    def test_bound_payload_check_includes_hidden_sheet_and_legacy_fallback(self):
        from operating_data.blocks import Reader
        ref=self.c.capture(self.v,self.p)
        with self.c.open(ref,self.a) as book:
            with patch.object(Reader,'_deep',side_effect=AssertionError('不得重复展开已核验内容')):
                book.verify()
            book.structure.pop('payload_sha256_v1')
            with patch.object(Reader,'_deep',wraps=book._deep) as original:
                book.verify()
                original.assert_called_once()
        loc=self.c.locate(self.v.month)
        with self.c.month_writer(loc,'fixture') as db:
            db.execute("UPDATE source_row SET inbound='0' WHERE sheet=2 AND row_no=4")
        self.assertRaisesRegex(ReviewRequired,'第 4 行',self.c.read_table,ref,self.a,'daily',FIELDS)
        self.assertRaisesRegex(ReviewRequired,'第 4 行',self.c.verify,ref,self.a)

    def test_same_semantics_changed_compressed_bytes_cannot_replace_sealed_content(self):
        import zlib
        ref=self.c.capture(self.v,self.p)
        loc=self.c.locate(self.v.month)
        with self.c.month_writer(loc,'fixture') as db:
            raw=db.execute("SELECT data FROM source_block WHERE sheet=1").fetchone()[0]
            changed=zlib.compress(zlib.decompress(raw),0)
            self.assertNotEqual(changed,raw)
            db.execute("UPDATE source_block SET data=? WHERE sheet=1",(changed,))
        self.assertRaisesRegex(ReviewRequired,'摘要已改变',self.c.verify,ref,self.a)

    def test_no_room_then_retry_unchanged(self):
        with patch('operating_data.blocks.require_room',side_effect=ReviewRequired('空间不足')):
            self.assertRaisesRegex(ReviewRequired,'空间',self.c.capture,self.v,self.p)
        self.assertFalse(self.c.history(self.a))
        self.c.capture(self.v,self.p)
        self.assertEqual(1,self.counts()['dataset'])

    def test_resume_and_idempotent_publish(self):
        sample(self.p,n=603)
        for i,fail in enumerate(('after_block','after_month','after_publish')):
            v=event(self.p,fail,n=603,day=f'2026-0{i+3}-01')
            def cut(stage,n):
                if stage==fail:
                    raise SystemExit(17)
            self.assertRaises(SystemExit,self.c.capture,v,self.p,probe=cut)
            reopened=Center(self.root)
            self.assertEqual(int(fail=='after_publish'),len(reopened.history(self.a,v.day)))
            calls=[]
            recovered=reopened.capture(v,self.p,probe=lambda stage,n:calls.append(stage))
            self.assertEqual(606,reopened.verify(recovered,self.a)['rows'])
            self.assertEqual(1,len(reopened.history(self.a,v.day)))
            self.assertEqual(int(fail=='after_block'),calls.count('resume_block'))
            self.assertEqual(3 if fail=='after_block' else 0,calls.count('after_block'))

    def test_concurrent_same_receipt(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:Center(self.root).capture(self.v,self.p),range(8)))
        self.assertTrue(all(r==results[0] for r in results))
        self.assertEqual(1,self.counts()['dataset'])

    def test_flags_default_off_and_unauthorized_usage(self):
        self.assertEqual(set(),self.c.features(self.a))
        self.c.configure(self.a,{'capture':True},actor='QA',reason='R1')
        self.assertEqual({'capture'},self.c.features(self.a))
        self.assertEqual(set(),self.c.features(replace(self.a,scope='0002')))
        with self.assertRaises(ReviewRequired):
            self.c.configure(self.a,{'allocation':True},actor='QA',reason='R1')
