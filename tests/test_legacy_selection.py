"""Manual disjoint-store work: the second read must be exact or stop."""
from copy import deepcopy
from dataclasses import replace
import json
import pickle
from threading import Event
from unittest.mock import patch

from openpyxl import Workbook

import manual_reads
from operating_data.audit import ReviewRequired
from operating_data.blocks import Reader
from runtime_support import Cancelled
from scheduled_reads import Request,read_sales
from test_operating_store import Fixture,FIELDS,LONG,event


class SelectionTest(Fixture):
    def setUp(self):
        super().setUp()
        book=Workbook()
        page=book.active
        page.title='补货建议'
        page.append([*FIELDS,'原金额','业务日期','单位类型'])
        for i in range(540):
            # Three distinct stock/sales records and hidden physical repeats.
            k=0 if i<262 else 1 if i<518 else 2
            page.append(['0001',[LONG,'0000002','000003'][k],0,None,2,-1+k,0,1,
                         '654321.000000000001','2026-03-31','件'])
        page.row_dimensions[3].hidden=True
        extra=book.create_sheet('附表')
        extra.sheet_state='hidden'
        extra.append(['附页'])
        book.save(self.p)
        book.close()
        self.v=event(self.p,n=540)
        p=self.root/'aoxiang/component-state/command-files'/self.v.operation/('0-'+self.v.source_sha+'.xlsx')
        p.parent.mkdir(parents=True)
        self.p.rename(p)
        self.c.configure(self.a,{'daily':True},actor='QA',reason='scope')
        self.ref=self.c.capture(self.v,p)
        self.choice=dict(ref=self.ref,mode='active',use='daily')
        self.path=str(p)
        p.unlink()
        self.job=Request('0001',str(self.root),((self.path,self.v.source_sha,
                         frozenset({'0001'}),json.dumps(self.choice)),))
        self.loc=self.c.locate(self.v.month)
        # The version in a pre-index monthly partition has neither optional
        # speed-up. Exercise its full validation, not an Excel fallback.
        skip=patch.object(Reader,'sealed',return_value=False)
        self.addCleanup(skip.stop)
        skip.start()

    def preview(self):
        out=manual_reads._preview_old(0,self.path,requests={self.path:self.job},project=True)
        info=out['selection']
        self.assertIsNotNone(info)
        self.assertEqual(info.positions,(2,264,520))
        self.assertNotIn(b'654321.',pickle.dumps(info))
        return replace(self.job,selection=info,manual=dict(path=self.path,head=out['head'],choice=self.choice))

    def test_originals_optional_all_coordinates_and_duplicate_links_unchanged(self):
        from operating_data.compare import merge_links
        full,_=read_sales(self.job)
        req=self.preview()
        self.assertNotIn('selection',req.manual['head'])
        self.assertEqual(537,full['duplicates'])
        self.assertEqual(len(dict(merge_links(full['files'][0]['merged']))),537)
        with patch.object(Reader,'rows',side_effect=AssertionError('second full expansion')):
            actual,_=read_sales(pickle.loads(pickle.dumps(req)))
        self.assertEqual(actual,full)
        with self.assertRaises(Cancelled):
            flag=Event()
            flag.set()
            read_sales(req,cancel=flag)

    def test_changed_description_never_falls_back_to_original(self):
        req=self.preview()
        raw=replace(req,sources=((self.path,self.v.source_sha,frozenset({'0001'}),None),))
        with patch('file_intake.check_file',side_effect=AssertionError('must not parse')):
            with self.assertRaisesRegex(ValueError,'未读取替代文件'):
                read_sales(raw)

    def test_duplicate_row_projection_changed(self):
        req=self.preview()
        with self.c.month_writer(self.loc,'fixture') as db:
            self.assertEqual(1,db.execute("UPDATE source_row SET inbound='99' WHERE sheet=1 AND row_no=3").rowcount)
        with self.assertRaises(ReviewRequired):
            read_sales(req)

    def test_hidden_sheet_changed(self):
        req=self.preview()
        with self.c.month_writer(self.loc,'fixture') as db:
            self.assertEqual(1,db.execute("UPDATE source_block SET data=zeroblob(10) WHERE sheet=2").rowcount)
        with self.assertRaises(ReviewRequired):
            read_sales(req)

    def test_revocation_invalidates_selection(self):
        req=self.preview()
        self.c.configure(self.a,{'daily':False},actor='QA',reason='revoke')
        with self.assertRaises(ReviewRequired):
            read_sales(req)

    def test_reject_other_store_partial_or_spliced_proof(self):
        req=self.preview()
        swap=deepcopy(req)
        swap.manual['head']['report']['verified_stores']['0001']['days']=[]
        for changed in (replace(req,store='0002'),replace(req,manual=None),swap,
                        replace(req,selection=replace(req.selection,positions=(2,264))),
                        replace(req,selection=replace(req.selection,rows='0'*64))):
            with self.subTest(store=changed.store), self.assertRaises(ReviewRequired):
                read_sales(changed)

    def test_before_preflight_validate_even_omitted_rows(self):
        with self.c.month_writer(self.loc,'fixture') as db:
            self.assertEqual(1,db.execute("UPDATE source_row SET stock='999' WHERE sheet=1 AND row_no=3").rowcount)
        with self.assertRaises(ValueError):
            manual_reads._preview_old(0,self.path,requests={self.path:self.job},project=True)

    def test_full_reader_if_insufficient_duplication(self):
        from operating_data.legacy_selection import index
        grouped,_=read_sales(self.job)
        self.assertIsNone(index(self.job,grouped,dict(skus=[LONG],duplicates=0),dict(payload='x')))
        self.assertIsNone(index(self.job,grouped,dict(skus=[LONG],duplicates=4),{}))
