"""Stock can be committed in the host before the collection worker gets its receipt."""
import copy
import threading
import unittest
from unittest.mock import Mock, patch

import catalog_sync
from catalog_sync_client import ComponentError
from catalog_binding_guard import BindingBusy
from runtime_support import Cancelled


class AfterStockPublication(unittest.TestCase):
    def setUp(self):
        self.item = dict(id='sd-1', account=dict(warehouse='山东仓', bindingVersion=3),
                         receipt=dict(source_sha256='abc',warehouse='山东仓'),
                         native=dict(nativeTaskRef='76001',sha256='abc'),stage='READY_TO_ADOPT')
        self.batch = dict(id='old',purpose='default_catalog',items=[self.item])
        self.ack = dict(apply_id='only-once',warehouse='山东仓',source_sha256='abc',purpose='default_catalog')
        self.original = copy.deepcopy(self.batch)
        self.client = Mock()
        self.adopt = Mock()
        self.adopt.apply.return_value = self.ack
        self.cancel = threading.Event()
        self.wait = Mock()
        self.cancel.wait = self.wait
        self.existing = None
        self.pending = True
        self.fault = 'ADOPTION_BUSY'
        self.calls = []
        self.notes = []
        self.client.request.side_effect = self.reply

    def reply(self, action, **values):
        self.assertEqual(values['batch_id'],self.batch['id'])
        self.calls.append(action.split('.')[1])
        if action == 'sync.status':
            if self.existing:
                self.original['items'][0]['adoption'] = copy.deepcopy(self.existing)
            return dict(batches=[self.original], running=False)
        self.assertEqual(action,'sync.acknowledge_adoption')
        self.assertEqual(values['item_id'],self.item['id'])
        self.assertEqual(values['receipt'],self.ack)
        if self.pending:
            self.pending = False
            raise ComponentError(self.fault,'隔离回执故障')
        return {'accepted':True}

    def run_pair(self):
        return catalog_sync.adopt_allocation_stock(self.adopt, self.batch, self.item,
                                                    self.notes.append, self.cancel, client=self.client)

    def test_busy_after_publication_queries_before_redelivery(self):
        self.assertEqual(self.run_pair(), self.ack)
        self.adopt.apply.assert_called_once()
        self.assertEqual(self.calls,['acknowledge_adoption','status','acknowledge_adoption'])
        self.wait.assert_called_once_with(.15)
        self.assertTrue(any('回执' in s and '山东仓' in s for s in self.notes))

    def test_existing_receipt_is_not_sent_after_unknown_response(self):
        self.fault = 'RESPONSE_UNKNOWN'
        self.existing = self.ack
        self.assertEqual(self.run_pair(), self.ack)
        self.adopt.apply.assert_called_once()
        self.assertEqual(self.calls,['acknowledge_adoption','status'])

    def test_unknown_then_confirmed_missing_reuses_same_receipt(self):
        self.fault = 'RESPONSE_UNKNOWN'
        self.assertEqual(self.run_pair(), self.ack)
        self.adopt.apply.assert_called_once()
        self.assertEqual(self.calls,['acknowledge_adoption','status','acknowledge_adoption'])

    def test_read_timeout_never_triggers_a_blind_write(self):
        self.fault = 'RESPONSE_UNKNOWN'
        self.existing = self.ack
        def lost_status(action, **kwargs):
            if action == 'sync.status' and self.calls == ['acknowledge_adoption']:
                self.calls.append('read-lost')
                raise ComponentError('RESPONSE_UNKNOWN', '核回回执超时')
            return self.reply(action, **kwargs)
        self.client.request.side_effect = lost_status
        self.assertEqual(self.run_pair(), self.ack)
        self.adopt.apply.assert_called_once()
        self.assertEqual(self.calls,['acknowledge_adoption','read-lost','status'])

    def test_only_read_at_deadline_for_uncertain_response(self):
        for saved in (False,True):
            with self.subTest(saved=saved):
                self.setUp()
                self.fault = 'RESPONSE_UNKNOWN'
                if saved:
                    self.existing = self.ack
                with patch.object(catalog_sync.time,'monotonic',side_effect=[50.,60.01]):
                    if saved:
                        self.assertEqual(self.run_pair(),self.ack)
                    else:
                        with self.assertRaisesRegex(ValueError, '原回执待核对'):
                            self.run_pair()
                self.wait.assert_not_called()
                self.assertEqual(self.calls,['acknowledge_adoption','status'])

    def test_changed_batch_or_stopped_batch_cannot_resume_adoption(self):
        for change in [dict(operation_id='new'),dict(id='different'),dict(state='STOPPED'),
                       dict(allocationPreview=False),dict(purpose='allocation_baseline')]:
            with self.subTest(change=change):
                self.setUp()
                self.original.update(change)
                with self.assertRaises((ValueError,Cancelled)):
                    self.run_pair()
                self.assertEqual(self.calls,['acknowledge_adoption','status'])

    def test_non_lock_error_cannot_be_retried(self):
        import sqlite3
        self.adopt.apply.side_effect = sqlite3.OperationalError('no such table')
        with self.assertRaises(sqlite3.OperationalError):
            self.run_pair()
        self.wait.assert_not_called()
        self.assertEqual(self.calls,[])

    def test_conflicting_ack_cannot_be_replaced(self):
        self.existing = {**self.ack, 'apply_id':'wrong'}
        with self.assertRaises(ValueError):
            self.run_pair()
        self.assertEqual(self.calls,['acknowledge_adoption','status'])
        self.adopt.apply.assert_called_once()

    def test_stale_scope_stops_before_missing_ack(self):
        for change in [dict(receipt={**self.item['receipt'],'source_sha256':'z'}),
                       dict(account={**self.item['account'],'bindingVersion':91}),
                       dict(native={**self.item['native'],'nativeTaskRef':'76002'}),
                       dict(native={**self.item['native'],'sha256':'def'}),
                       dict(native={**self.item['native'],'scope':{'uid':'changed'}}),
                       dict(retirement={'reason':'closed'}),dict(expected_catalog_digest='new'),
                       dict(stage='SUBMISSION_UNKNOWN'),
                       dict(stopped=True),dict(id='changed')]:
            with self.subTest(change=change):
                self.setUp()
                self.original['items'][0].update(change)
                with self.assertRaises((ValueError,Cancelled)):
                    self.run_pair()
                self.assertEqual(self.calls,['acknowledge_adoption','status'])
                self.adopt.apply.assert_called_once()

    def test_cancel_during_backoff_never_acknowledges_again(self):
        self.wait.side_effect = lambda _:self.cancel.set()
        with self.assertRaises(Cancelled):
            self.run_pair()
        self.assertEqual(self.calls,['acknowledge_adoption'])
        self.adopt.apply.assert_called_once()

    def test_binding_conflict_is_never_retried(self):
        self.fault = 'CONFIG_CONFLICT'
        with self.assertRaises(ComponentError) as caught:
            self.run_pair()
        self.assertEqual(caught.exception.code,'CONFIG_CONFLICT')
        self.assertEqual(self.calls,['acknowledge_adoption'])
        self.wait.assert_not_called()

    def test_publication_and_ack_share_one_retry_window(self):
        self.adopt.apply.side_effect = [BindingBusy('held'),self.ack]
        with patch.object(catalog_sync.time,'monotonic',side_effect=[50.,50.,59.85]):
            with self.assertRaises(ComponentError) as caught:
                self.run_pair()
        self.assertEqual(caught.exception.code,'ADOPTION_BUSY')
        self.assertEqual(self.adopt.apply.call_count,2)
        self.wait.assert_called_once_with(.15)
        self.assertEqual(self.calls,['acknowledge_adoption'])

    def test_receipt_accepted_immediately_needs_no_additional_query(self):
        self.pending=False
        self.assertEqual(self.run_pair(),self.ack)
        self.assertEqual(self.calls,['acknowledge_adoption'])
        self.adopt.apply.assert_called_once()
        self.wait.assert_not_called()
