import unittest
import business_pool as pool
import product_holding as ph
import result_semantics as sem
import mandatory_holding
from warehouse_routing import MATCHED

def make(**fields):
    row=dict(E='P',H=0,I=0,J=0,K=0,L=0,N=30,S='启用',BD=6,V=2,AS=6,
             _source='资料匹配',_candidate_qty=6,_candidate_amount=12,
             _meta=dict(blocking=[],match=MATCHED,export_status='正常',product_tags_known=True,
                        new_product_source=dict(state='未入选'),admission=dict(reasons=[])))
    row.update(fields)
    pool.freeze(row,'2026-12-22')
    return row


class PoolCase(unittest.TestCase):
    def test_bounds(self):
        for n,state in [(None,pool.IDLE),('',pool.IDLE),(0,pool.IDLE),(1,pool.ACTIVE),
                        (29,pool.ACTIVE),(30,pool.IDLE),(31,pool.IDLE),(-1,pool.CHECK)]:
            self.assertEqual(make(N=n)['_business_pool']['state'],state)
        for field in ['J','K']:
            p=make(**{field:1})['_business_pool']
            self.assertTrue(p['flags'])
            self.assertEqual(p['state'],pool.ACTIVE)
        self.assertIn('负库存',make(K=-1)['_business_pool']['flags'])
        self.assertFalse(sem.work_eligible(make(L=None)))
        r=make()
        r['_meta']['out_since']='2026-12-01'
        pool.freeze(r,'2026-12-22')
        self.assertIn('开始缺货时间与天数不符',r['_business_pool']['flags'])

    def test_no_passive_reentry(self):
        r=make()
        pool.prepare(r)
        self.assertEqual(sem.order_quantity(r),0)
        self.assertEqual(r['AS'],6)
        for mode in ('packs','add','held_min','ordinary'):
            with self.assertRaises(ValueError):pool.guard(r,6,mode=mode)
        pool.guard(r,6,mode='reintroduce')
        r['_product_limit']=dict(upper=0)
        with self.assertRaises(ValueError):pool.guard(r,6,mode='reintroduce')

    def test_must_only(self):
        r=make(_must_sell=True)
        pool.prepare(r)
        mandatory_holding.apply(r,2)
        self.assertEqual(sem.order_quantity(r),6)
        h,q=ph.evaluate(r,[dict(minimum=99)],'2026-12-22')
        self.assertEqual(q,0)
        self.assertTrue(h['pool_skipped'])

    def test_pending(self):
        r=make(L=2,_must_sell=True)
        self.assertTrue(pool.prepare(r))
        self.assertEqual(sem.order_quantity(r),0)
        with self.assertRaises(ValueError):pool.guard(r,6)
        for origin in ('首铺','续补'):
            r['_meta']['inbound_origin']=origin
            pool.freeze(r,'2026-12-22')
            self.assertEqual(r['_business_pool']['basis'],origin)

    def test_legacy(self):
        r=make()
        del r['_business_pool']
        pool.prepare(r)
        self.assertEqual(sem.order_quantity(r),6)
        self.assertFalse(pool.lower_block(r))
