from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook
from operating_data.reference import compare_files, Reference


def example(path, fault=''):
    wb = Workbook()
    sheet = wb.active
    sheet.append(['商品编码','金额','毛利','毛利'])
    sheet.append(['00000012345678901234567',1.25,'甲','乙'])
    sheet.append(['00000012345678901234567' if fault=='row' else '0002',1.25,
                  '乙' if fault=='column' else '甲','甲' if fault=='column' else '乙'])
    sheet['A5'] = '行号保留'
    sheet['D5'] = -1
    sheet['C5'] = 0
    other = wb.create_sheet('附页')
    other.sheet_state = 'hidden'
    other['A1'] = '=1+1'
    other.merge_cells('B2:D2')
    wb.save(path)
    wb.close()


class IndependentCalibration(unittest.TestCase):
    def test_identity_not_totals(self):
        with tempfile.TemporaryDirectory() as area:
            source,changed = Path(area)/'a.xlsx',Path(area)/'b.xlsx'
            example(source)
            for mode,coords in [('',[]),('row',[(1,3,1)]),('column',[(1,3,3),(1,3,4)])]:
                example(changed,mode)
                result = compare_files(source,changed)
                self.assertEqual([(d['sheet'],d['row'],d['column']) for d in result['differences']],coords)
            with Reference(source) as ref:
                first = list(ref.rows(1))
                self.assertEqual([1,2,3,5],[r[0] for r in first])
                self.assertEqual('00000012345678901234567',first[1][2][0][2])
                self.assertEqual(['0','-1'],[cell[2] for cell in first[-1][2][1:]])
                self.assertEqual('hidden',ref.sheets[1]['state'])
                self.assertEqual('1+1',list(ref.rows(2))[0][2][0][4][0])
                self.assertEqual(['B2:D2'],ref.sheets[1]['merges'])
