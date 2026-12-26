"""A verified change of employee must not change the warehouse ledger."""
from contextlib import closing
from unittest import TestCase
from unittest.mock import patch

import jst_auto_order as auto
import jst_batches as batches
import jst_company_check as checks
import jst_one_click as flow
import test_jst_one_click as fixtures
import work_repository as wr


class CompanyScope(TestCase):
    def setUp(self):
        self.case = t = fixtures.OneClick()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.path, self.port, self.heads = t.path, t.component, t.heads
        plan = batches.preview_new(t.path,t.heads)
        self.assertFalse(batches.execute(t.path,plan)['errors'])
        self.port.accounts[0].update(bindingVersion=8,expectedUid='88')
        self.before = self.ledger()

    def ledger(self):
        with closing(wr.read_connection(self.path)) as db:
            return [db.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() for table in
                    ('jst_generations','jst_active','jst_reservations','jst_batch_members','jst_batch_stock')]

    def test_reverify_repeat_import_and_lookup(self):
        for _ in range(2):
            rows=checks.verify(self.path,self.heads,self.port)
            self.assertEqual([r['status'] for r in rows],['已通过']*2,rows)
            self.assertEqual(self.before,self.ledger())
        self.assertEqual([a[0] for a in self.port.calls],['order.probe']*4)
        self.assertFalse(self.port.orders)
        approved=self.case.preflight()['ready']
        self.case.run_approved(approved)
        self.case.run_approved(approved)
        self.port.accounts[0].update(bindingVersion=10,expectedUid='92')
        rows=checks.verify(self.path,self.heads,self.port)
        self.assertEqual([r['status'] for r in rows],['仅核原单']*2,rows)
        self.assertEqual(len(self.port.orders),2)
        self.assertEqual(sum(c[0]=='order.import' for c in self.port.calls),2)
        self.assertEqual(self.before,self.ledger())

    def test_missing_company_cross_company_and_other_warehouse(self):
        for coid in ('',None,'999'):
            self.port.accounts[0].update(expectedCoid=coid)
            rows=checks.verify(self.path,self.heads,self.port)
            self.assertEqual([v['status'] for v in rows],['待处理','已通过'])
        self.assertTrue(all(c[1]=='山东仓' for c in self.port.calls))
        self.assertEqual(self.before,self.ledger())

    def test_wrong_shop_and_changed_quantity_never_submit(self):
        current=self.port.order
        def tamper(action,spec,args):
            reply=current(action,spec,args)
            if action=='order.preview':
                if spec['warehouse']=='河北仓':
                    reply['binding']['shop_id']='112'
                else:
                    reply['lines']=[]
            return reply
        with patch.object(self.port,'order',side_effect=tamper):
            rows=self.case.run_approved(self.case.preflight()['ready'])
        self.assertEqual([v['status'] for v in rows],['预览待核']*2)
        self.assertEqual(self.before,self.ledger())
        self.assertFalse(self.port.orders)

    def test_manual_preview_wrong_company_does_not_issue(self):
        self.port.accounts[0].update(expectedCoid='12345')
        online,=auto.prepare(self.path,self.case.preflight()['ready'][:1])['ready']
        with auto.browser_session(self.port,lambda _:None,None) as browser:
            row,=auto.process(self.path,[online],browser,'preview')
        self.assertFalse(row['ok'])
        self.assertIn('企业ID',row['reason'])
        self.assertEqual(self.before,self.ledger())
        self.assertFalse(self.port.orders)
