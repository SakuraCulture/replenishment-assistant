import copy
from decimal import Decimal
import unittest
import daily_policy as p
import result_semantics as sem
import allocation
import lifecycle_duplicates


def target(n,kind='increment',**updates):
    row=dict(kind=kind,chosen=str(n),used='0',mode='固定新增',warehouse='山东仓',unit='件',
             sku='A',source_row=1,plan=kind,id='x',binding=[],title=kind,maintain=False,
             reached=False,pending=False)
    return dict(row,**updates)


def result(*rules,budget=None):
    d=dict(E='A',AU='山东仓',K=4,L=2,G='件',BD=6,V=2,AS=12,BV=24,_candidate_qty=12,
           _candidate_amount=24,_source='资料匹配',_meta={'blocking':[]},_must_sell=False)
    b={'enabled':False} if budget is None else allocation.apply([d],budget)
    return dict(rows=[d],budget=b,summary=sem.summarize([d]),effective_settings={'daily_policies':rules})


class Policy(unittest.TestCase):
    def row(self,*rules,**opts):
        return p.apply(result(*rules,**opts))['rows'][0]

    def test_nonzero_stock_and_transit_only_offset_holding(self):
        d=self.row(target(24,'holding'),target(24))
        self.assertEqual(sem.order_quantity(d),24)
        self.assertEqual([a['goal'] for a in d['_daily_policy']['targets']],[24,18])
        self.assertEqual([d['AS'],d['BV']],[12,24])
        self.assertEqual(p.contribution(d),12)

    def test_tie(self):
        d=self.row(target(18,'holding'),target(12))
        self.assertEqual(p.contribution(d),0)
        self.assertIsNone(d['_daily_policy']['leader'])

    def test_sku_quantity_keeps_daily_carton_and_price_checks(self):
        for unit in ('', '箱'):
            r=target(14,quantity_basis='sku_min',unit=unit)
            d=self.row(r)
            self.assertEqual(d['G'],'件')
            self.assertEqual(d['_daily_policy']['goal'],14)
            self.assertEqual(sem.order_quantity(d),18)
            self.assertEqual(p.contribution(d),2)
            invalid=result(r)
            invalid['rows'][0]['V']=0
            self.assertTrue(p.apply(invalid)['daily_policy']['issues'])

    def test_previous_period_progress(self):
        self.assertEqual(sem.order_quantity(self.row(target(24,used='12'))),12)
        self.assertEqual(sem.order_quantity(self.row(target(12,'extra',used='6'))),18)
        self.assertEqual(sem.order_quantity(self.row(target(30,'holding',reached=True))),12)
        self.assertEqual(sem.order_quantity(self.row(target(30,'holding',reached=True,maintain=True))),24)

    def test_carton_and_reduction(self):
        d=self.row(target(14))
        self.assertEqual(sem.order_quantity(d),18)
        self.assertEqual(p.contribution(d),2)
        self.assertEqual(p.contribution(d,6),0)
        self.assertEqual(p.contribution(d,0),0)
        self.assertEqual(p.contribution(d,13),1)

    def test_money_never_borrows(self):
        for limit,expected in ((0,0),(24,12),(35,12),(36,18),(48,24)):
            r=p.apply(result(target(24),budget=limit))
            self.assertEqual(sem.order_quantity(r['rows'][0]),expected)
            self.assertEqual(Decimal(r['budget']['spent_exact']),2*expected)

    def test_withdraw_and_reapply(self):
        for cap in (None,36):
            original=result(target(24),budget=cap)
            out=p.apply(copy.deepcopy(original))
            p.restore(out)
            self.assertEqual(out,original)
            self.assertEqual(p.apply(out),p.apply(copy.deepcopy(original)))

    def test_unsafe_or_unknown_policy_keeps_daily(self):
        for rules in ((target(24,'holding',pending=True),), (target(24,hold='待确认'),),
                      (target(24,unit='箱'),),(target(24,warehouse='河北仓'),),
                      (target(24,kit='K'),), (target(17,strict=True),),
                      (target(24,'extra'),target(12,'extra',plan='z'))):
            r=p.apply(result(*rules))
            self.assertEqual(sem.order_quantity(r['rows'][0]),12)
            self.assertTrue(r['daily_policy']['issues'])

    def test_reject_same_qty_copy_to_another_sheet(self):
        with self.assertRaisesRegex(ValueError,'重复'):
            lifecycle_duplicates.find([dict(sku='A',quantity=18,source=dict(sheet=name))
                                       for name in ('政策单','往期新品')])
