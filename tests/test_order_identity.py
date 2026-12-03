import copy,sys,unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import openpyxl
import export_settings as settings
from openpyxl.packaging.custom import StringProperty
import order_identity as identity,normal_exports as ne,lifecycle_io as io,lifecycle_batch as batch,order_lifecycle as lc,work_repository as wr
import test_lifecycle as fixture

class Identity(unittest.TestCase):
    def setUp(self):self.f=fixture.LifecycleTests();self.f.setUp();self.path=self.f.root/'signed.xlsx'
    def tearDown(self):self.f.tearDown()
    def export(self):
        order=self.f.repo.get(wr.today(),'T');ne.export(order,self.path,warehouse='河北仓');return self.path
    def read(self):
        result=batch.read([self.path],'return');self.assertEqual(result['issues'],[]);return result['documents']
    def test_hidden_metadata_business_columns_and_automatic_binding(self):
        self.export();b=openpyxl.load_workbook(self.path)
        self.assertEqual(b.sheetnames,[*ne.SHEETS,identity.SHEET])
        self.assertEqual(b[identity.SHEET].sheet_state,'veryHidden')
        self.assertTrue(b.security.lockStructure)
        for name in ne.SHEETS:
            self.assertEqual([c.value for c in b[name][1]],ne.BUSINESS_HEADERS+[ne.MARK_HEADER])
            self.assertFalse(b[name].column_dimensions['U'].hidden)
        self.assertEqual(identity.read(b)[0]['number'],self.f.h['number']);b.close()
        docs=self.read();p=batch.prepare(self.f.path,docs);self.assertEqual(len(p['plans']),1);self.assertEqual(p['plans'][0]['head']['number'],self.f.h['number'])
    def test_quantity_changes_sort_and_added_rows_do_not_destroy_identity(self):
        self.export();b=openpyxl.load_workbook(self.path);s=b[ne.SHEETS[-1]];s['Q2']=0
        values=[None]*21;values[0]='测试店';values[1]='T';values[4]='EXTRA';values[16]=2;values[18]='河北仓';s.append(values)
        old=[c.value for c in s[2]];s.delete_rows(2);s.append(old);b.save(self.path);b.close()
        d=self.read()[0];self.assertEqual([r['sku'] for r in d['scan']['rows']],['EXTRA','0001'])
        p=batch.prepare(self.f.path,[d]);self.assertEqual(p['plans'][0]['payload']['extra'],['EXTRA'])
    def test_configured_protection_in_both_write_modes(self):
        import new_product_focus as focus
        order=self.f.repo.get(wr.today(),'T')
        r=order['payload']['result']
        r['rows'][0]['D']='合成商品名称用于检查加宽与换行'*4
        for sku in ('0002','0003'):
            r['rows'].append({**r['rows'][0],'E':sku,'H':0,'I':0,'J':0,'K':0,'L':0,'N':0})
        profile=focus.empty(order['day'][:7]);profile['items']=[dict(sku='0003',name='当月测试品',focused=True)]
        profile['revision']=focus.revision(profile);order['payload']['new_focus']=profile
        custom = {
            'lock_structure': False, '本月新品': settings.QUANTITY_ONLY,
            '往期新品': settings.UNPROTECTED, '中心仓动销补货清单': settings.READ_ONLY,
        }
        original_rows=None
        for in_memory in (True,False):
            for profile in (settings.DEFAULT_ISSUED_PROTECTION, custom):
                resources=Mock(mode='ample')
                resources.export_fits.return_value=in_memory
                resources.description.return_value='隔离验收'
                ne.export(order, self.path, warehouse='河北仓', resources=resources,
                          monthly_new_sheet_editable=True,
                          issued_protection=None if profile == settings.DEFAULT_ISSUED_PROTECTION else profile)
                with self.subTest(in_memory=in_memory, profile=profile), closing(openpyxl.load_workbook(self.path)) as book:
                    self.assertEqual(book.active.title, ne.SHEETS[0])
                    self.assertEqual(bool(book.security.lockStructure), profile['lock_structure'])
                    self.assertEqual(bool(book.security.workbookPassword), profile['lock_structure'])
                    self.assertEqual(book.custom_doc_props['本月新品可编辑'].value,
                                     '否' if profile['本月新品'] == settings.READ_ONLY else '是')
                    self.assertEqual(book.custom_doc_props['签发单保护'].value, ne.protection_property(profile))
                    self.assertEqual(book[identity.SHEET].sheet_state, 'veryHidden')
                    rows = {ws.title: list(ws.values) for ws in book}
                    for name in ne.SHEETS:
                        sheet=book[name]
                        self.assertEqual(sheet.max_row,2)
                        mode = profile[name]
                        protected = mode != settings.UNPROTECTED
                        self.assertEqual(sheet.protection.sheet, protected)
                        self.assertEqual(bool(sheet.protection.password), protected)
                        if protected:
                            self.assertFalse(sheet.protection.autoFilter)
                            self.assertFalse(sheet.protection.formatColumns)
                            self.assertFalse(sheet.protection.selectLockedCells)
                            self.assertFalse(sheet.protection.sort)
                            self.assertFalse(sheet.protection.formatCells)
                            self.assertTrue(sheet.protection.insertRows and sheet.protection.deleteRows)
                            self.assertTrue(sheet.protection.insertColumns and sheet.protection.deleteColumns)
                        self.assertEqual(sheet.freeze_panes,'A2')
                        self.assertEqual(sheet.auto_filter.ref,'A1:U2')
                        store_columns = sheet.column_dimensions['W']
                        self.assertEqual((store_columns.min,store_columns.max),(23,16384))
                        self.assertFalse(store_columns.protection.locked)
                        self.assertGreater(sheet.column_dimensions['D'].width,35)
                        self.assertTrue(sheet['D2'].alignment.wrap_text)
                        self.assertGreater(sheet.row_dimensions[2].height,34)
                        self.assertEqual(sheet['P2'].number_format,'0.00')
                        self.assertEqual(sheet['R2'].number_format,'@')
                        rule,=sheet.conditional_formatting['A2:U2']
                        self.assertEqual(rule.formula,['$V2<>""'])
                        self.assertEqual(rule.dxf.fill.bgColor.rgb,'FFFFF2CC')
                        if protected:
                            for row in sheet.iter_rows(min_row=1,max_row=3,min_col=1,max_col=22):
                                for cell in row:
                                    editable = (cell.coordinate == 'V2' or
                                                mode == settings.QUANTITY_ONLY and cell.coordinate == 'Q2')
                                    self.assertEqual(cell.protection.locked, not editable, (name,cell.coordinate))
                        self.assertIn('A–U 列供查看' if mode == settings.READ_ONLY else '门店可修改',
                                      sheet['Q1'].comment.text)
                    if original_rows is None:original_rows=rows
                    self.assertEqual(rows,original_rows)
    def test_store_columns_are_ignored_even_when_product_row_and_quantity_column_are_hidden(self):
        import merchant_feedback
        self.export()
        with closing(openpyxl.load_workbook(self.path)) as book:
            ws=book[ne.SHEETS[-1]]
            ws['Q2']=7
            ws['Q2'].number_format='#,##0.00 "件"'
            ws['V2']='复核'
            ws['W1']='补货数量'
            ws['X1']='商品编码'
            ws['Y1']='门店确认数量'
            ws['W2']='=P2*Q2'
            ws['Y2']=999
            ws['W8']='=SUM(W2:W7)'
            ws['XFD8']='门店汇总'
            ws.auto_filter.add_filter_column(4,['仅显示其他商品'])
            ws.row_dimensions[2].hidden=True
            ws.column_dimensions['Q'].hidden=True
            book.save(self.path)
        document,=self.read()
        scanned,=document['scan']['rows']
        self.assertEqual((scanned['signed_number'],scanned['sku'],scanned['base_quantity']),
                         (self.f.h['number'],'0001','7'))
        feedback,=merchant_feedback.scan([self.path])['records']
        self.assertEqual((feedback['number'],feedback['sku'],feedback['quantity']),
                         (self.f.h['number'],'0001',7))

    def test_old_hidden_reference_rejects_new_revision(self):
        self.export();self.f.second_revision()
        with self.assertRaisesRegex(wr.Conflict,'原签发已变化'):batch.prepare(self.f.path,self.read())
    def test_hidden_removed_can_bind_but_conflicting_properties_fail(self):
        self.export();b=openpyxl.load_workbook(self.path);del b[identity.SHEET]
        for prop in list(b.custom_doc_props.names):del b.custom_doc_props[prop]
        b.save(self.path);b.close();docs=self.read();self.assertFalse(docs[0]['scan']['rows'][0]['signed_number'])
        docs[0]['target']=self.f.h;self.assertEqual(len(batch.prepare(self.f.path,docs)['plans']),1)
        self.path.unlink();self.export();b=openpyxl.load_workbook(self.path);b.custom_doc_props['补货单号'].value='BAD';b.save(self.path);b.close()
        with self.assertRaisesRegex(ValueError,'冲突'):io.inspect([self.path])
    def test_ambiguous_same_store_warehouse_requires_record_selection(self):
        self.export();b=openpyxl.load_workbook(self.path);entries=identity.read(b)
        other=[{**e,'number':'BH-OTHER','day':'2026-11-01'} for e in entries]
        for prop in list(b.custom_doc_props.names):del b.custom_doc_props[prop]
        identity.write(b,entries+other);b.save(self.path);b.close();docs=self.read();r=docs[0]['scan']['rows'][0]
        self.assertFalse(r['signed_number']);self.assertEqual(len(r['identity_candidates']),2)
        with self.assertRaisesRegex(ValueError,'缺号'):batch.prepare(self.f.path,docs)
        split=batch.split_document(docs[0],[0],self.f.h);self.assertEqual(len(batch.prepare(self.f.path,split)['plans']),1)
        with self.assertRaises(ValueError):batch.split_document(docs[0],[0],{**self.f.h,'number':'NOT-IN-METADATA'})
    def test_row_store_conflict_does_not_fallback_to_manual(self):
        self.export();b=openpyxl.load_workbook(self.path);b[ne.SHEETS[-1]]['B2']='OTHER';b.save(self.path);b.close()
        result=batch.read([self.path],'return');self.assertFalse(result['documents']);self.assertIn('冲突',result['issues'][0]['message'])
    def test_metadata_corruption_and_formulas_rejected(self):
        self.export();b=openpyxl.load_workbook(self.path);b[identity.SHEET]['D2']='=BAD';b.save(self.path);b.close()
        with self.assertRaisesRegex(ValueError,'校验失败'):io.inspect([self.path])
    def test_return_export_preserves_metadata_and_no_number_column(self):
        import lifecycle_exports as ex
        self.f.save()
        view=self.f.view();doc=view['documents']['return']
        view['version']=(doc['version'],doc['digest'])
        folder=self.f.root/'returns';folder.mkdir()
        result=ex.export_returns(self.f.path,[view],folder,'combined',lambda _:None,None)
        self.assertIsNone(result['error']);self.path=Path(result['files'][0])
        with closing(openpyxl.load_workbook(self.path,read_only=True)) as book:
            self.assertFalse(book.security.lockStructure)
            self.assertEqual(book[identity.SHEET].sheet_state,'veryHidden')
        docs=self.read();self.assertEqual(docs[0]['scan']['rows'][0]['base_quantity'],'5')
    def test_legacy_unpartitioned_export_feedback_still_readable(self):
        import merchant_feedback
        order=self.f.repo.get(wr.today(),'T');ne.export(order,self.path)
        scan=merchant_feedback.scan([self.path]);plan=merchant_feedback.prepare(self.f.path,scan,{})
        self.assertTrue(plan)
    def test_minimum_template_notes_not_treated_as_unknown_business_sheet(self):
        io.template('return',self.path);b=openpyxl.load_workbook(self.path);b.worksheets[0].append(['0001',3,None,None]);b.save(self.path);b.close()
        docs=self.read();docs[0]['target']=self.f.h
        self.assertEqual(batch.prepare(self.f.path,docs)['plans'][0]['payload']['rows'][0]['base_quantity'],'3')

if __name__=='__main__':unittest.main()
