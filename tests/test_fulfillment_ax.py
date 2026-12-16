import unittest

from aoxiang_purchase_messages import verification_retryable, explain
from aoxiang_workflow_state import upload_totals, summary


class PurchaseProgressTests(unittest.TestCase):
    def test_one_state_per_row_and_separate_cumulative_evidence(self):
        items = [dict(item_id=str(n), key=str(n), state='BOUND', purchase_observation={
            'uploadAttempted': True, 'confirmedImportRequests': 1, 'taskId': str(n)}) for n in range(12)]
        items[-1].update(state='REVIEW', verification_retry={'at': 1, 'mode': 'verify', 'attempt': 1})
        job = dict(kind='upload', state='QUEUED', items=items, verification_queue=['11'])
        phases, sent, accepted, unknown = upload_totals(job)
        self.assertEqual(sum(phases.values()), 12)
        self.assertEqual((sent, accepted, unknown), (12, 12, 0))
        self.assertEqual((phases['已关联采购'], phases['等待自动恢复'], phases['需要人工处理']), (11, 1, 0))
        self.assertNotIn('已检查', summary(job))
        items[-1].pop('verification_retry')
        self.assertEqual(upload_totals(job)[0]['正在核对'], 1)
        job['verification_queue'] = []
        self.assertEqual(upload_totals(job)[0]['需要人工处理'], 1)

    def test_response_loss_and_unknown_exports(self):
        raw = {'code': 'BROWSER_OPERATION_FAILED', 'message': 'Protocol error (Network.getResponseBody)'}
        self.assertTrue(verification_retryable(raw))
        self.assertNotIn('Protocol', explain(raw, {'taskId': 'AX'}))
        for source in ('D16', 'D17'):
            self.assertFalse(verification_retryable({'code': 'PURCHASE_VERIFY_EXPORT_UNKNOWN',
                             'details': {'sourceId': source, 'runId': 'x'}}))
