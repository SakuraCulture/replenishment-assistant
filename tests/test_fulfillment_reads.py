"""Raw row reuse never transfers a prior approval. All ledgers are temporary."""
from contextlib import closing
from pathlib import Path
import os
import shutil
import sqlite3
import threading
import unittest
from unittest.mock import patch

import openpyxl

import finance_files
import fulfillment_io_policy as options
import fulfillment_row_cache as cache
import lifecycle_batch
import lifecycle_facts
import lifecycle_file_reads as reads
from runtime_support import Cancelled
import snapshot_json
import storage_chunks
import test_lifecycle as fixtures
import test_fulfillment_signing as signed
import work_repository as wr


class ReRead(unittest.TestCase):
    def setUp(self):
        self.c = fixtures.LifecycleTests()
        self.c.setUp()
        self.addCleanup(self.c.tearDown)
        self.path = self.c.path
        self.root = self.c.root

    def source(self, qty=2):
        return Path(self.c.scan(items=[{'门店确认数量':qty}])['files'][0]['path'])

    def load(self, *paths, **kw):
        return reads.read_for(self.path, paths, 'return', **kw)

    def test_first_pass_reuses_sheet_reader_but_not_decisions(self):
        p = self.source()
        expected = lifecycle_batch.read([p], 'return')
        with patch.object(openpyxl,'load_workbook',wraps=openpyxl.load_workbook) as loader:
            doc = self.load(p)
            self.assertEqual(loader.call_count, 1)
        self.assertEqual(doc, expected)
        doc['documents'][0]['target'] = self.c.h
        doc['documents'][0]['selected'] = False
        doc['documents'][0]['scan']['rows'][0]['quantity'] = '600'
        self.assertEqual(self.load(p), expected)

    @unittest.skipUnless(os.name=='nt','Windows 本地索引')
    def test_rename_restart_and_changed_content(self):
        p = self.source(0)
        other = self.root/'改名.xlsx'
        shutil.copyfile(p, other)
        first = self.load(p, other)
        self.assertEqual(len(first['documents']), 1)
        self.assertEqual(first['documents'][0]['scan']['rows'][0]['quantity_origin'],'zero')
        expected = lifecycle_batch.read([other], 'return')
        with patch.object(reads, '_parse', side_effect=AssertionError('不可重复全表解析')):
            self.assertEqual(self.load(other), expected)
        shutil.copyfile(self.source(None),other)
        with patch.object(reads,'_parse',wraps=reads._parse) as parser:
            changed=self.load(other)
            self.assertEqual(parser.call_count,1)
        self.assertEqual(changed['documents'][0]['scan']['rows'][0]['quantity_origin'],'blank')

    @unittest.skipUnless(os.name=='nt','Windows 本地索引')
    def test_change_one_no_new_reads_for_the_other_fifty_nine(self):
        paths = [self.source(i) for i in range(60)]
        options.save(self.path,options.current(self.path),True,1,True,True,'验收')
        before=self.load(*paths)
        self.assertFalse(before['issues'],before['issues'])
        self.assertEqual(len(before['documents']),60)
        shutil.copyfile(self.source(101),paths[16])
        with patch.object(reads,'_parse',wraps=reads._parse) as parser:
            changed=self.load(*paths)
            self.assertEqual(parser.call_count,1)
            self.assertEqual(parser.call_args.args[0].index,17)
        self.assertEqual(changed,lifecycle_batch.read(paths,'return'))

    @unittest.skipUnless(os.name=='nt','Windows 本地索引')
    def test_corrupt_cross_file_and_physical_copy_read_again(self):
        p = self.source()
        expected = self.load(p)
        side = (self.path.parent/'.fulfillment-reads')
        saved = list(side.glob('*.bin'))
        self.assertTrue(saved)
        parts = [(file,file.read_bytes()) for file in saved]
        for f,data in parts:
            f.write_bytes(data[:-2]+b'x')
        copied = self.root/'独立资料.sqlite3'
        shutil.copyfile(self.path,copied)
        with patch.object(reads,'_parse',wraps=reads._parse) as parser:
            self.assertEqual(self.load(p),expected)
            self.assertEqual(reads.read_for(copied,[p],'return'),expected)
            self.assertEqual(parser.call_count,2)
        a=cache.address(self.path,'finance',1,'a')
        b=cache.address(self.path,'finance',1,'b')
        self.assertTrue(cache.write(a,{'result':2}))
        self.assertEqual(cache.read(a),{'result':2})
        shutil.copyfile(a[0],b[0])
        self.assertIsNone(cache.read(b))

    def test_fallback_and_cancellation(self):
        p=self.source()
        original=self.load(p)
        options.save(self.path,options.current(self.path),True,1,False,True,'验收')
        with patch.object(lifecycle_batch,'read',wraps=lifecycle_batch.read) as old:
            self.assertEqual(self.load(p),original)
            old.assert_called_once()
        stop=threading.Event()
        stop.set()
        with self.assertRaises(Cancelled):self.load(p,cancel=stop)

    def test_hidden_conflicts_formula_no_cache_and_unknown_sheets_not_accepted(self):
        p=self.source()
        book=openpyxl.load_workbook(p)
        book.create_sheet('其他资料').append(['商品编码'])
        book.save(p)
        self.assertEqual(self.load(p),lifecycle_batch.read([p],'return'))
        self.assertTrue(self.load(p)['issues'])
        del book['其他资料']
        sheet=book.active
        col=[c.value for c in sheet[1]].index('门店确认数量')+1
        sheet.cell(2,col,'=1+2')
        book.save(p)
        book.close()
        data=self.load(p)
        self.assertFalse(data['documents'])
        self.assertIn('公式无缓存',data['issues'][0]['message'])

    def test_damaged_sku_blocks_the_entire_source_but_not_an_independent_file(self):
        good = self.source(7)
        bad = self.source(12)
        book = openpyxl.load_workbook(bad)
        sheet = book.active
        col = [c.value for c in sheet[1]].index('商品编码') + 1
        sheet.append([c.value for c in sheet[2]])
        sheet.cell(3, col).value = '00\ufffd1'
        book.save(bad)
        book.close()
        for result in (self.load(bad, good), lifecycle_batch.read([bad, good], 'return')):
            self.assertEqual(len(result['issues']), 1)
            self.assertRegex(result['issues'][0]['message'], r'业务明细 第3行.*商品编码.*损坏')
            self.assertEqual(len(result['documents']), 1)
            self.assertEqual([r['quantity'] for r in result['documents'][0]['scan']['rows']], ['7'])
        self.assertFalse(self.c.view()['present']['return'])

    def test_previous_projection_and_renamed_file_do_not_bypass_sku_checks(self):
        p = self.source(12)
        data = self.load(p)
        scan = data['documents'][0]['scan']
        scan['rows'][0]['sku'] = '\ufffd'
        cached = dict(scans=[scan], unknown=[], sheets=[['return', '业务明细']])
        copy = self.root/'曾读取的回传.xlsx'
        shutil.copyfile(p, copy)
        with patch.object(cache, 'read', return_value=cached), patch.object(reads, '_parse', side_effect=AssertionError):
            result = self.load(copy)
        self.assertFalse(result['documents'])
        self.assertIn('曾读取的回传.xlsx / 业务明细 第2行', result['issues'][0]['message'])
        with self.assertRaisesRegex(ValueError, '商品编码.*损坏'):
            lifecycle_batch.prepare(self.path, data['documents'])

    def test_damaged_v1_preview_cannot_be_saved_or_retried(self):
        # Simulate a real pending checkpoint with intact digests from the old reader.
        import lifecycle_io
        import lifecycle_recovery
        import order_lifecycle
        with patch.object(lifecycle_io, 'checked_sku', side_effect=lambda sku, *args:sku):
            plan = self.c.plan(self.c.scan(items=[{'商品编码':'\ufffd','门店确认数量':12}]))
        item = plan['plans'][0]
        self.assertEqual(item['payload']['extra'], ['\ufffd'])
        self.assertIn('0001', item['payload']['missing'])
        interrupted = lifecycle_recovery.begin(self.path, plan)
        with self.assertRaisesRegex(ValueError, '业务明细 第2行.*商品编码.*损坏'):
            lifecycle_recovery.recover(self.path, interrupted['id'])
        self.assertEqual(lifecycle_recovery.inspect(self.path, interrupted['id'])['action'], 'retry')
        with patch.object(lifecycle_recovery, 'execute', side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, '商品编码.*损坏'):
                order_lifecycle.commit(self.path, plan)
        self.assertFalse(self.c.view()['present']['return'])

    def test_completed_legacy_receipt_is_still_readable_without_new_effects(self):
        import lifecycle_io
        import lifecycle_recovery
        with patch.object(lifecycle_io, 'checked_sku', side_effect=lambda sku, *args:sku):
            self.c.save(items=[{'商品编码':'\ufffd','门店确认数量':12}])
        saved, = lifecycle_recovery.recent(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            before = db.execute('select * from lifecycle_versions').fetchall()
            self.assertEqual(len(before), 1)
            with patch.object(lifecycle_batch.service, 'commit', side_effect=AssertionError):
                status = lifecycle_recovery.recover(self.path, saved['id'])
            self.assertEqual(status['action'], 'completed')
            self.assertTrue(status['receipt'])
            self.assertEqual(db.execute('select * from lifecycle_versions').fetchall(), before)

    def test_real_extra_and_long_text_still_preserve_exact_codes_and_missing_origin(self):
        plan = self.c.plan(self.c.scan(items=[{'商品编码':'0001234567890123456', '商品名称':'样品\ufffd'},
                                              {'商品编码':'新品-01', '门店确认数量':0}]))
        part = plan['plans'][0]['payload']
        self.assertCountEqual(part['extra'], ['0001234567890123456','新品-01'])
        self.assertIn('0001', part['missing'])
        lifecycle_batch.service.commit(self.path, plan)
        self.assertTrue(self.c.view()['present']['return'])

    def test_before_save_changed_original_is_not_accepted_from_projection(self):
        p=self.source(3)
        before=self.load(p)
        proposal=lifecycle_batch.prepare(self.path, before['documents'])
        shutil.copyfile(self.source(10),p)
        with self.assertRaises(ValueError):
            lifecycle_batch.service.commit(self.path,proposal)

    @unittest.skipUnless(os.name=='nt','Windows 本地索引')
    def test_financial_file_cached_without_binding_or_payment_decision(self):
        p=self.root/'payment.xlsx'
        book=openpyxl.Workbook()
        book.active.append(['线上订单号','商品编码','数量','商品金额'])
        book.active.append(['ONLINE','001',1,2])
        book.save(p)
        book.close()
        files,rows=finance_files.read([p],database=self.path)
        self.assertEqual(rows[0]['sku'],'001')
        rows[0]['identity']['online']='OTHER'
        raw={files[0]['sha']:p.read_bytes()}
        b=self.root/'另一份.xlsx'
        p.rename(b)
        expected=finance_files.read([b])
        with patch.object(finance_files,'_excel',side_effect=AssertionError):
            self.assertEqual(finance_files.read([b],database=self.path),expected)
            saved=finance_files.read(files,retained=raw,database=self.path)
        self.assertEqual(saved[1][0]['identity']['online'],'ONLINE')
        self.assertEqual(saved[1][0]['file'],files[0])
        raw[files[0]['sha']]=b'changed'
        with self.assertRaises(ValueError):finance_files.read(files,retained=raw,database=self.path)


class SignedProjection(unittest.TestCase):
    def test_snapshot_bytes_always_checked_including_non_displayed_fields(self):
        f=signed.PinnedArchive()
        f.setUp()
        self.addCleanup(f.tearDown)
        head=f.confirm(f.linked(f.batch(1)))[0]['warehouse_heads'][0]
        path=f.work.path
        original=lifecycle_facts.full_head(path,head)
        self.assertTrue(original['products'])
        if os.name=='nt':
            with patch.object(lifecycle_facts.execution,'get_order',side_effect=AssertionError):
                self.assertEqual(lifecycle_facts.full_head(path,head),original)
        with closing(f.work.connect()) as db, db:
            blob=lifecycle_facts.execution.active_snapshot_source(db,head)[-1]
            manifest=storage_chunks.require_manifest(blob)
            import signed_product_index
            key=next(signed_product_index._leaves(manifest['tree']))[0]
            db.execute('DELETE FROM snapshot_chunks WHERE hash=?',(key,))
        with self.assertRaisesRegex(ValueError,'缺失'):
            lifecycle_facts.full_head(path,head)
