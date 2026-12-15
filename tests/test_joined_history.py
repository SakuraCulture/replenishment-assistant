"""Tracking may use headers. A product predicate must never trust a header alone."""
import unittest

import test_history_snapshot as samples
import joined_orders
import work_repository as wr
from joined_filter import Rule, Group, pack


class JoinedProofs(unittest.TestCase):
    def verify_cold(self, case, reason, suffix='block'):
        with self.assertRaisesRegex(ValueError, reason):
            case.archive('bad-archive-'+suffix)
        data = case.lifecycle('bad-home-'+suffix)
        tree = Group((Rule('item_sku','in',('QA-0256',)),))
        self.assertTrue(data['records'])
        with self.assertRaises((ValueError,wr.Conflict)) as failure:
            joined_orders.match(case.path,data['records'],
                dict(stage_view='operations',_joined_filter=pack(tree),_joined_day=wr.today()),
                case.cancel, lambda p:None)
        self.assertRegex(str(failure.exception),'快照|内容块|校验')
        self.outcomes.append(suffix)

    def test_corrupt_signed_snapshot_fails_on_detail_even_after_header_read(self):
        self.outcomes=[]
        for name in ('test_rejected_block_outside_list_fields_is_never_cached',
                     'test_intact_blocks_still_need_the_full_and_business_digests'):
            case=samples.ColdHistorySnapshots(name)
            case.setUp()
            try:
                case.assert_cold_rejected=lambda reason,suffix='block':self.verify_cold(case,reason,suffix)
                getattr(case,name)()
            finally:
                case.tearDown()
                case.doCleanups()
        self.assertEqual(self.outcomes,['block','business','full'])
