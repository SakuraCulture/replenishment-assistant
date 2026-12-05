"""Current and legacy files use the same read-only policy importer."""
import tempfile
from pathlib import Path
import unittest
from openpyxl import load_workbook
import policy_targets as targets
from special_plans import MODES


class Templates(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'政策模板.xlsx'
            for mode in MODES:
                targets.template(path,mode=mode,detail=True,daily=True)
                with self.assertRaisesRegex(ValueError,'没有商品或执行明细'):
                    targets.read_import(path,mode=mode,detail=True)
                book=load_workbook(path)
                sheet=book.active
                sheet.append(['00018','018576170889256588','件',0,None])
                sheet.append(['00018','A','件',None,None])
                sheet.append(['00018',123,'件',18,'山东仓'])
                book.save(path);book.close()
                valid,blank,numeric=targets.read_import(path,mode=mode,detail=True)
                self.assertEqual(valid,dict(source_row=2,store='00018',sku='018576170889256588',unit='件',target='0'))
                self.assertIn('待核',blank['error'])
                self.assertIn('文本编码',numeric['error'])
                other=next(x for x in MODES if x!=mode)
                with self.assertRaisesRegex(ValueError,targets.quantity_label(other)):
                    targets.read_import(path,mode=other,detail=True)

    def test_legacy_fields_readable(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'old.csv'
            targets.template(p,mode=MODES[0],detail=True)
            with p.open('a',encoding='utf8') as f:f.write('01,02,件,18,河北仓,03,04,05,06\n')
            r,=targets.read_import(p,mode=MODES[0],detail=True)
            self.assertEqual([r[k] for k in targets.BINDINGS.values()],['03','04','05','06'])

    def test_plain_product(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'商品.csv'
            targets.template(p,mode=None,detail=False,daily=True)
            with p.open('a',encoding='utf8') as f:f.write('00123,\n')
            self.assertEqual(targets.read_import(p,mode=None,detail=False),[dict(source_row=2,sku='00123',name='')])
