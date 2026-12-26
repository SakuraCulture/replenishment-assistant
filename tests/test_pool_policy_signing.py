import copy
import unittest

import allocation
import business_pool
import daily_policy
import preissue
import result_semantics as sem
from test_business_pool import make
from test_daily_policy import target

DAY = '2026-12-26'


def frozen(inbound=0, budget=None, kind='increment', **kw):
    d = make(E='A', B='store', AU='山东仓', G='件', L=inbound, _must_sell=False, BV=12)
    d['_meta']['new_product_source']['mode']='dynamic'
    business_pool.prepare(d)
    result = dict(store='store', store_name='隔离店', rows=[d],
                  budget=allocation.apply([d], budget) if budget is not None else {'enabled': False},
                  effective_settings={'daily_policies': [target(13, kind, **kw)]})
    return daily_policy.apply(result)


class PoolSigning(unittest.TestCase):
    def test_verified(self):
        for inbound, budget, kind, expected in [
                (0,None,'increment',18),(6,None,'holding',12),(6,None,'extra',18),
                (0,24,'increment',12),(6,0,'increment',0),(6,36,'increment',18)]:
            with self.subTest(inbound=inbound,budget=budget,kind=kind):
                result = frozen(inbound,budget,kind)
                before = copy.deepcopy(result)
                preissue.validate_result(result,DAY)
                self.assertEqual(result,before)
                self.assertEqual(sem.order_quantity(result['rows'][0]),expected)

    def test_unsupported(self):
        for key in ('_execution_qty','_execution_amount','_candidate_qty','_allocated_qty',
                    '_allocated_amount_exact','leader','target','B','AU','no_snapshot','no_proof','no_budget'):
            with self.subTest(key=key):
                result=frozen(6,24)
                row=result['rows'][0]
                if key=='leader':row['_daily_policy']['leader']='other'
                elif key=='target':result['effective_settings']['daily_policies'][0]['chosen']='6'
                elif key=='no_snapshot':result.pop('effective_settings')
                elif key=='no_proof':row.pop('_daily_policy')
                elif key=='no_budget':row['_budget_active']=False
                else:row[key]=99
                with self.assertRaisesRegex(ValueError,'隔离店.*store.*A.*未核实铺货依据'):
                    preissue.validate_result(result,DAY)

    def test_no_delta(self):
        for kwargs in [dict(hold='需核对'),dict(strict=True),dict(used='13')]:
            result=frozen(6,**kwargs)
            preissue.validate_result(result,DAY)
            self.assertEqual(sem.order_quantity(result['rows'][0]),0)
            result['rows'][0].update(_execution_qty=6,_execution_amount=12)
            with self.assertRaisesRegex(ValueError,'未核实铺货依据'):
                preissue.validate_result(result,DAY)

    def test_hand_edit_and_restore(self):
        base=frozen(6)
        for n in (6,0):
            view=preissue.preview(base,{'A':dict(quantity=n,reason='现场调整')},DAY)
            edited=preissue.finalize(view,[r['id'] for r in view['risks']])
            preissue.validate_result(edited,DAY)
            self.assertEqual(sem.order_quantity(edited['rows'][0]),n)
            restored=preissue.original(edited)
            self.assertEqual(base,restored)
            preissue.validate_result(restored,DAY)
        with self.assertRaises(ValueError):
            preissue.preview(base,{'A':dict(quantity=24,reason='多加')},DAY)

