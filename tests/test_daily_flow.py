"""Regression cases for visible scopes, terminal supply, replacement and manual resolution."""
from contextlib import closing
from decimal import Decimal
import sqlite3
import unittest
from unittest.mock import patch

import business_decisions
import daily_order_rounds as rounds
import jst_batches as batches
import jst_manual_outcome as outcome
import jst_order_guards
import jst_order_store
import jst_orders as orders
import operations_flow
import operations_rework
import order_lifecycle as lifecycle
import policy_progress
import supply_statistics
import test_jst_auto_order as platform
import test_lifecycle
import work_repository as wr
import workflow_analysis
from test_jst import catalog


def line(demand, allocated, price=2):
    return dict(scope='纳入',valid=dict(operations=True,allocation=allocated is not None),
                quantities=dict(operations=Decimal(demand),allocation=None if allocated is None else Decimal(allocated)),
                price=None if price is None else Decimal(price))


class Review(unittest.TestCase):
    def test_supply_scale_vs_met(self):
        s=supply_statistics.summary([line(10,12),line(10,8)])
        self.assertEqual([s['quantity'][k] for k in ('ratio','rate','gap','extra')],[1,Decimal('.90'),2,2])
        self.assertEqual(s['value']['gap'],4)
        self.assertEqual(s['skus']['rate'],1)
        self.assertGreater(supply_statistics.summary([line(10,12)])['quantity']['ratio'],1)

    def test_missing_price_coverage_and_unknown(self):
        s=supply_statistics.summary([line(100,0),line(200,160),line(100,None,None)])
        self.assertEqual(s['pending_lines'],1)
        self.assertEqual(s['quantity']['pending'],100)
        self.assertEqual(s['quantity']['coverage'],Decimal('.75'))
        self.assertEqual(s['quantity']['rate'],Decimal(160)/300)
        self.assertIsNone(s['value']['pending'])
        self.assertIn('53.33%',supply_statistics.caption(s,'quantity'))
        self.assertIsNone(supply_statistics.summary([line(80,None)])['quantity']['allocated'])

    def test_waiting_does_not_claim_action(self):
        for stage in ('return','payment','receipt'):
            h={'platform_tracking':{'jst_numbers':['100']}}
            self.assertFalse(business_decisions.needs_person(h,stage))
            self.assertTrue(business_decisions.needs_person({**h,'present':{stage:True}},stage))

    def create(self,modern,stock):
        f=test_lifecycle.LifecycleTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        with closing(sqlite3.connect(f.path)) as db,db:
            if modern:
                rounds.schema(db)
            operations_flow.schema(db)
            db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',(f.h['oid'],f.h['revision']))
        f.save('return',[{'门店确认数量':100}])
        operations_flow.adopt(f.path,[f.h])
        return f,batches.execute(f.path,batches.preview_new(f.path,[f.h],{f.h['warehouse']:catalog(stock=stock)}))

    def test_both_formats_supply_and_policy(self):
        for modern in (False,True):
            for stock in (0,60,100):
                with self.subTest(managed=modern,stock=stock):
                    f,result=self.create(modern,stock)
                    view=f.view()
                    with closing(wr.read_connection(f.path)) as db:
                        a,stale=workflow_analysis.allocation_fact(db,f.h,view)
                        self.assertFalse(stale)
                        self.assertEqual(Decimal(a['rows']['0001']['quantity']),stock)
                        if not stock:
                            self.assertFalse(result['generated'])
                            self.assertEqual(view['status'],'已结束')
                            self.assertIsNone(view['next'])
                            self.assertIn('实配',str(policy_progress.stages(db,dict(f.h),{})))
                            self.assertNotIn('100',str(policy_progress.stages(db,dict(f.h),{})))
                    print('供应',modern,stock,view['status'],result['batch_id'])

    def change(self,f,qty):
        plan=f.plan(f.scan('operations',[{'门店确认数量':qty}]))
        lifecycle.commit(f.path,operations_rework.impact(f.path,plan))

    def test_both_formats_rollback_reopen_handoff(self):
        for modern in (False,True):
            f,original=self.create(modern,60)
            gid,=original['generated']
            h=f.h
            self.change(f,80)
            def check_old():
                with closing(wr.read_connection(f.path)) as db:
                    self.assertEqual(orders.active(db,h),gid)
                    self.assertEqual(batches.reservations(db,original['batch_id'],h['warehouse']),{'0001':60})
                    with self.assertRaises(wr.Conflict):
                        jst_order_guards.require_generation(db,*jst_order_store.read_generation(db,gid))
            check_old()
            def preview():
                return batches.preview_new(f.path,[h],{h['warehouse']:catalog(stock=75)},replace_allocations=True)
            plan=preview()
            self.assertEqual(Decimal(plan['payload']['plans'][0]['rows'][0]['quantity']),75)
            with patch.object(orders,'put_generation',side_effect=wr.Conflict('模拟交接写入失败')):
                try:
                    receipt=batches.execute(f.path,plan)
                except wr.Conflict:
                    pass
                else:
                    self.assertFalse(receipt['generated'])
            check_old()
            result=batches.execute(f.path,preview())
            with closing(wr.read_connection(f.path)) as db:
                self.assertEqual(orders.active(db,h),result['generated'][0])
                self.assertFalse(batches.reservations(db,original['batch_id'],h['warehouse']))
                self.assertEqual(batches.reservations(db,result['batch_id'],h['warehouse']),{'0001':75})
                print('库存交接',modern,'60 → 失败60 → 成功75',gid,result['generated'][0])

    def test_termination_with_stale_token_and_export(self):
        for exported in (False,True):
            f,original=self.create(True,60)
            gid,=original['generated']
            self.change(f,80)
            with closing(sqlite3.connect(f.path)) as db,db:
                token=rounds.hold(db,gid)['hold_token']
                if exported:
                    jst_order_store.event(db,f.h,'导出聚水潭订单',{'gid':gid})
            with self.assertRaises(wr.Conflict):
                orders.cancel_generated(f.path,[gid],'过期尝试',hold_token='old')
            if exported:
                with self.assertRaisesRegex(wr.Conflict,'导出'):
                    orders.cancel_generated(f.path,[gid],'原件已导出',hold_token=token)
            else:
                orders.cancel_generated(f.path,[gid],'经办人确认未发送',hold_token=token)
            with closing(wr.read_connection(f.path)) as db:
                self.assertEqual(orders.active(db,f.h),gid if exported else None)

    def test_independent_daily_batch_ignores_hold_without_releasing_it(self):
        import test_jst
        case=test_jst.Service()
        case.setUp()
        self.addCleanup(case.tearDown)
        head=case.h
        wh=head['warehouse']
        def create(h):
            return batches.preview_new(case.path,[h],{wh:catalog(stock=100)})
        original=batches.execute(case.path,create(head))
        second=case.second_store()
        plan=create(second)
        with closing(sqlite3.connect(case.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            rounds.protect_stock(db,head,'原需求更正')
            self.assertTrue(rounds.hold(db,original['generated'][0]))
            with self.assertRaises(wr.Conflict):
                batches.deleting_order(db,head['oid'],wh)
            orders.require_batch_balance(plan['payload']['plans'][0])
        next_plan=create(second)
        self.assertEqual(next_plan['payload']['plans'][0]['summary']['quantity'],'80')
        # Confirm the preview made before the unrelated hold changed.
        second_receipt=batches.execute(case.path,plan)
        self.assertTrue(second_receipt['generated'],second_receipt)
        with closing(wr.read_connection(case.path)) as db:
            self.assertEqual(batches.reservations(db,original['batch_id'],wh),{'0001':40})
            self.assertEqual(batches.reservations(db,second_receipt['batch_id'],wh),{'0001':80})
            self.assertTrue(rounds.hold(db,original['generated'][0]))
            with self.assertRaises(wr.Conflict):
                batches.deleting_order(db,head['oid'],wh)

    def test_manual_single_successor_and_late_conflict(self):
        for mode in (outcome.CANCEL,outcome.ABSENT):
            c=platform.AutoOrders()
            c.setUp()
            self.addCleanup(c.doCleanups)
            key,=c.prepared()
            args=[c.path,key,c.read(key)['sequence'],mode,'经办A','核实终态',outcome.PROOFS[mode][0]]
            internal='481574' if mode==outcome.CANCEL else ''
            for bad in ('','查询超时','CONTROL_NOT_READY'):
                with self.assertRaises(ValueError):
                    outcome.resolve(*args,bad,internal)
            with patch.object(outcome,'allowed',return_value=set()),self.assertRaises(PermissionError):
                outcome.resolve(*args,'工单测试-654',internal)
            with patch.object(outcome,'allowed',return_value={mode}):
                doc=outcome.resolve(*args,'工单测试-654',internal)
            with self.assertRaises(wr.Conflict):
                outcome.resolve(*args,'重复凭据-654',internal)
            prior=c.read(key)
            self.assertTrue(prior['historical'])
            for _ in range(2):
                self.assertEqual(platform.service.prepare(c.path,c.selected)['ready'],[doc['online']])
            with closing(sqlite3.connect(c.path)) as db,db:
                self.assertTrue(outcome.late(db,prior,{},'IMPORTED','100001'))
                with self.assertRaises(wr.Conflict):
                    outcome.check_risk(db,c.head)
            self.assertNotEqual(doc['online'],key)
            print(mode,key,doc['online'],'迟到回执已阻断')
