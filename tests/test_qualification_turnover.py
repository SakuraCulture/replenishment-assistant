"""Recalculate ordinary eligibility from the current inputs on every run."""
from copy import deepcopy
import unittest

import business_presenter
import engine
import parameter_schema
from test_sales_floor import prepared


class QualificationTurnover(unittest.TestCase):
    def calculate(self, changes, *, limit=12):
        fields = dict(H=1, I=7, J=30, K=6, L=8, V=8, O=12, N=0)
        source = prepared({**fields, **changes})
        config = parameter_schema.standard()
        config['parameters']['moq_days'] = 25
        config['profile_parameters'] = {'快销': {'moq_days': limit, 'moq_price': 6}}
        current = parameter_schema.apply(source, config)
        # Old normalized inputs can carry both a derived P and yesterday's thresholds.
        current['normalized'][0][0].update(P=1, BI=1, AI=90, AJ=99)
        result = engine.run_calculation(current, 'QA_FLOOR', config['warehouses'], True)
        return result['rows'][0]

    def test_full_inbound_sales_windows_and_price_route(self):
        for changes, days, bi, reason in [
            ({}, 14, 0, '周转超阈值'), ({'K':4}, 12, 1, '周转达标'),
            ({'I':0,'H':0,'J':4,'L':2,'K':0,'V':5}, 15, 1, '低月销低售价放行'),
            ({'I':0,'H':0,'J':4,'L':2,'K':0,'V':6}, 15, 0, '周转超阈值'),
            ({'L':0}, 6, 1, '周转达标'), ({'I':0,'H':0,'J':15}, 28, 0, '周转超阈值'),
            ({'L':None}, '待复核', 0, '周转待核'), ({'K':4.5}, 13, 0, '周转超阈值'),
            ({'K':-5,'L':2}, 0, 1, '周转达标'),
            ({'H':0,'I':0,'J':0}, '无动销', 0, '无动销'),
        ]:
            with self.subTest(changes=changes):
                row = self.calculate(changes)
                self.assertEqual((row['P'],row['AI'],row['BI'],row['_qualification_reason']), (days,12,bi,reason))
                if changes.get('L',0) is None:
                    self.assertEqual(row['AS'],'输入待核')
                    self.assertEqual(business_presenter.qualification_rows(row)[2][1], '待核')

    def test_failed_recalculation_cannot_expose_cached_eligibility(self):
        from unittest.mock import patch
        import input_adapter
        with patch.object(input_adapter, 'calculate', side_effect=ValueError('bad input')), \
                patch('diagnostics.failure', return_value='计算失败'):
            row = input_adapter.execute_one(dict(P=12, BI=1), {'blocking':[]}, None)
        self.assertEqual((row['P'],row['BI'],row['AS']), ('待复核',0,'计算异常'))
        self.assertEqual(business_presenter.qualification_rows(row)[2][1], '待核')

    def test_current_threshold_and_one_box_guard(self):
        blocked = self.calculate({})
        self.assertFalse(blocked['_audit']['applied'])
        self.assertIn('资格',blocked['_audit']['reason'])
        allowed = self.calculate({}, limit=14)
        self.assertEqual((allowed['P'],allowed['AI'],allowed['BI']), (14,14,1))
        self.assertNotEqual(allowed['_audit']['reason'],blocked['_audit']['reason'])

    def test_old_signed_values_are_displayed_verbatim(self):
        row = dict(K=6,L=8,I=7,J=30,P=12,AI=12,BI=1)
        original = deepcopy(row)
        values = business_presenter.qualification_rows(row)
        self.assertEqual([v[1] for v in values],['12','12','通过'])
        self.assertNotIn('100%', str(values))
        self.assertEqual(row, original)
