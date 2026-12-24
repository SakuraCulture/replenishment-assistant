from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import openpyxl
import daily_exclusions as ex
import daily_exclusions_ui as ui
from PySide6.QtWidgets import QMessageBox
from joined_filter import Group, Rule
import preissue
import result_semantics as sem
import test_preissue_ui as fixture
from test_preissue import row, result, listing, commit, DAY


class Contracts(unittest.TestCase):
    def test_zero_new_item_and_malformed_quantities(self):
        product = dict(row('001', 0, 1), J=0, K=0, L=0, N=0)
        original = result([product, row('normal')])
        self.assertTrue(sem.new_product_group(product))
        skip = dict(quantity=0, batch_skip=True, kind='manual', reason='本批不补')
        final = commit(original, {'001':skip})
        preissue.validate_result(final, DAY)
        self.assertEqual(preissue.original(final), original)
        self.assertEqual([r['E'] for _, r in sem.signed_rows(final['rows'], None)], ['normal'])
        with self.assertRaises(ValueError):
            commit(original, {'001':dict(skip, quantity=1)})
        final['rows'][0]['_execution_qty'] = 2
        with self.assertRaises(ValueError):
            preissue.validate_result(final, DAY)

    def test_spreadsheet(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'sku.xlsx'
            book = openpyxl.Workbook()
            sheet = book.active
            sheet.append(['商品编码','门店编码'])
            for _ in range(2):
                sheet.append(['0001876543210000191','S1'])
            book.save(path)
            def read():
                return ex.read_sheet(path, progress=lambda *_:None, cancel=None)[0]
            self.assertEqual(read(), {('S1','0001876543210000191')})
            for bad in [None, 1234567890123456, '=1+2']:
                sheet['B2'].value = bad
                book.save(path)
                with self.assertRaises(ValueError):
                    read()
            book.close()


class Workflow(unittest.TestCase):
    setUpClass = classmethod(fixture.FinalUiTests.setUpClass.__func__)
    setUp = fixture.FinalUiTests.setUp
    tearDown = fixture.FinalUiTests.tearDown
    wait_task = fixture.FinalUiTests.wait_task
    create = fixture.FinalUiTests.create

    def test_filters(self):
        rows = [dict(row(str(i)), _category='食品' if i else '饮料') for i in range(4)]
        for r, value in zip(rows, ('夏季，饮料;活动', '夏季', '')):
            r['_meta'].update(product_tags_known=True, product_tags=value)
        self.host.results['S1'] = result(rows)
        d = self.create()
        d.set_business_filters({'tags':['夏季','冬季'],'categories':['食品']})
        self.assertEqual(set(d.shown()), {('S1','1')})
        d.set_business_filters({'tags':['']})
        self.assertEqual(set(d.shown()), {('S1','2')})
        d.set_business_filters({'tags':[None]})
        self.assertEqual(set(d.shown()), {('S1','3')})
        d.set_business_filters({})
        for op, values, keys in [('all',('夏季','活动'),'0'),('any',('夏季',),'01'),
                                  ('exclude',('夏季',),'2'),('empty',(), '2')]:
            d.joined.apply(Group((Rule('tags',op,values),)))
            self.assertEqual(set(d.shown()), {('S1',k) for k in keys})

    def test_store_isolation_and_medical(self):
        from preissue_ui import FinalListDialog
        rows = [row(x) for x in ('other','med','refuse','disabled','supplies','expired')]
        rows[1]['_meta'].update(medical_sources=[{'warehouse':'山东仓'}])
        rows[2]['_meta'].update(admission={'reasons':['门店拒收：当季不补']})
        rows[3]['S']='禁用'
        rows[4]['_category']='门店耗材'
        rows[5]['_meta'].update(admission={'reasons':['二类医疗资质已过期'],'requires_medical':True})
        self.host.results={'S1':result(rows),'S2':dict(result([dict(row('med'),B='S2')]),store='S2')}
        self.dialog=d=FinalListDialog(self.host,['S1','S2'])
        d.check_visible(True)
        self.assertEqual(d.model.checked, {('S1','med'),('S2','med'),('S1','other')})
        d.stores.setCurrentIndex(d.stores.findData('S1'))
        d.warehouses.setCurrentIndex(d.warehouses.findData('河北仓'))
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Ok):
            ui.select(d,'medical')
            d.reset_filters()
            self.assertEqual(set(d.shown()),{('S1','other'),('S2','med')})
            self.assertEqual(d.model.checked,set(d.shown()))
            for group, sku in [(ex.REFUSED,'refuse'),(ex.DISABLED,'disabled'),(ex.GROUP,'supplies'),(ex.MANUAL,'med')]:
                d.show_special_group(group)
                self.assertEqual(set(d.shown()),{('S1',sku)})
                self.assertFalse(d.chosen())
                self.assertFalse(d.select_btn.isEnabled())
            ui.select(d,'release')
            d.reset_filters()
            self.assertEqual(set(d.shown()),{('S1','med'),('S1','other'),('S2','med')})

    def test_import_scope_and_guard_replacement(self):
        d=self.create()
        d.check_visible(True)
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Ok):
            ui.select(d, 'import', ({('S2','b'),('S1','a')}, 'id'))
            self.assertEqual(set(d.shown()),{('S1','b')})
            d.model.replace_edits({'S1':{'a':{'quantity':48}}})
            self.assertEqual(d.model.qty(0),0)
            self.assertEqual(d.model.edits['S1']['a']['sheet_sha256'],'id')
            ui.select(d, 'import', ({(None,'b')}, 'id2'))
            self.assertFalse(d.shown())
            self.assertFalse(d.model.checked)
            d.show_special_group(ex.MANUAL)
            ui.select(d,'one')
            self.assertEqual(len(d.shown()),1)
            ui.select(d,'release')
            d.reset_filters()
            self.assertEqual(len(d.shown()),2)

    def test_page_and_draft_protection(self):
        rows=[row(str(i)) for i in range(6002)]
        for r in rows[::6001]:
            r['_meta'].update(product_tags='夏季',product_tags_known=True)
        self.host.results['S1']=result(rows)
        d=self.create()
        self.assertLess(d.display.rowCount(),d.proxy.rowCount())
        d.check_visible(True)
        d.set_business_filters({'tags':['夏季']})
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Cancel):
            ui.select(d,'filter')
            self.assertEqual(len(d.model.checked),6002)
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Ok):
            ui.select(d,'filter')
            d.restore_all()
        d.reset_filters()
        self.assertEqual(len(d.shown()),6000)
        self.assertEqual(len(d.model.checked),6000)
        self.assertFalse(d.model.setData(d.model.index(0,9),48))
        d.keep_draft()
        draft=d.outcome['drafts']
        self.assertTrue(preissue.draft_needs_review(self.host.results['S1'],draft['S1']))
        import shiboken6
        shiboken6.delete(d)
        self.host.preissue_drafts=draft
        self.host.results['S1']['rows'][0]['AU']='山东仓'
        d=self.create()
        self.assertEqual(len(d.shown()),6000)
        self.assertEqual(d.model.qty(0),0)
        plan=preissue.list_edits(d.results['S1'],listing(['0']), 'minimum',replace_manual=True,edits=d.model.edits['S1'])
        self.assertIn('本批不补',plan['skipped'][0]['reason'])
        final=commit(d.results['S1'],plan['edits'])
        preissue.validate_result(final,DAY)
        self.assertEqual(final['preissue']['edits']['0']['warehouse'],'山东仓')
        self.assertEqual(len(list(sem.signed_rows(final['rows'],None))),6000)
        self.assertEqual(d.model.money.summary()['total'],6000*24)

