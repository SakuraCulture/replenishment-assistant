import unittest
from decimal import Decimal

import strategy_attainment as review


class ProfileScopeSnapshot(unittest.TestCase):
    def test_store_jump_keeps_the_exact_saved_identity(self):
        import threading
        rows = [dict(store="门店 A", sku=f"{i:019}", unit='瓶\n/件', note='[","]',
                     price=Decimal('1.20'), q=[None, i-1, False, {'x':'混合'}]) for i in range(4101)]
        for n in (0, 1, 511, 512, 513, 1024, 1025, 4101):
            args = ('原企业', '2026-12-22', rows[:n])
            self.assertEqual(review.signature(*args), review._stock_signature(*args, None))
        flag = threading.Event()
        flag.set()
        with self.assertRaises(review.Cancelled):
            review._stock_signature(*args, flag)


class AttainmentFence(unittest.TestCase):
    def setUp(self):
        self.rule=dict(store='A',sku='001',rules='fixture V1',product='sku',unit='个',
                       low=Decimal(2),high=Decimal(4),upper_mode='strict',mode_conflict=False,
                       rule_issue='',**review.pack_info(dict(wh='山东仓',step=6,price=Decimal('2'))))
        self.targets={('A','001'):self.rule,('B','001'):dict(self.rule,store='B')}
        self.rows=review.rows_for(self.targets,{}, {},{})

    def test_same_policy_new_inventory_is_not_a_policy_change(self):
        self.assertTrue(review.same_targets(self.targets,self.rows,{'A','B'}))
        self.rows[0].update(source='上一次核对',position=0,prior=6)
        self.rows[1].update(rules='other store')
        self.assertTrue(review.same_targets(self.targets,self.rows,{'A'}))
        self.assertFalse(review.same_targets(self.targets,self.rows,{'B'}))

    def test_bad_lazy_source_is_local_to_the_store(self):
        from strategy_box import basis
        from operating_data.audit import ReviewRequired
        from runtime_support import Cancelled
        from unittest.mock import patch
        class Lazy:
            problems={}
            def collect(self,cancel):pass
            def get(self,store):
                if store=='A':raise ReviewRequired('原版本尚未核验')
                return {}
        src=Lazy()
        with patch('strategy_box.warehouse_evidence',return_value={}) as evidence:
            rows=basis(src,self.targets,None,lambda _:None,None)
            self.assertEqual(set(rows),{('A','001')})
            self.assertIn('原版本尚未核验',rows['A','001']['issue'])
            self.assertEqual(evidence.call_args.args[0],'B')
        with patch.object(src,'get',side_effect=Cancelled('停止')),self.assertRaises(Cancelled):
            basis(src,self.targets,None,lambda _:None,None)

    def test_obsolete_scope_or_pack_is_rejected(self):
        for field in self.rule:
            with self.subTest(field=field):
                changed=dict(self.rows[0])
                del changed[field]
                self.assertFalse(review.same_targets(self.targets,[changed],{'A'}))
        for patch in [dict(rules='fixture V2'),dict(pack_step=12),dict(upper_mode='adapt'),
                      dict(supply='河北仓'),dict(merchant='another')]:
            self.assertFalse(review.same_targets(self.targets,[dict(self.rows[0],**patch)],{'A'}))
        self.assertFalse(review.same_targets(self.targets,self.rows+[self.rows[0]],{'A'}))
        self.assertFalse(review.same_targets(self.targets,[],{'A'}))
