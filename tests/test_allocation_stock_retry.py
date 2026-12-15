"""Dispatch safety does not depend on the text of a localized error."""
from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace

from allocation_stock_retry import retry_intent, fetch_stock


class WarehouseRetry(TestCase):
    def setUp(self):
        self.item=dict(id='s',stage='QUEUED',account=dict(warehouse='山东仓'),error=dict(code='HOST_TIMEOUT'))
        self.batch=dict(purpose='default_catalog',id='one',items=[self.item])

    def test_retry_only_a_non_dispatched_transient_fault(self):
        self.assertEqual(retry_intent(self.batch,self.item,False),dict(batch_id='one',item_ids=['s'],unsubmitted=True))
        for change in (dict(stage='SUBMITTING'),dict(stage='SUBMISSION_UNKNOWN'),dict(stopped=True),
                       dict(native={'submissions':1}),dict(retirement={'local':True}),dict(adoption={'used':True}),
                       dict(receipt={'file':'valid'}),dict(error={'code':'WRONG_ACCOUNT'}),
                       dict(error={'code':'LOGIN_REQUIRED'}),dict(recovery=[dict(action='reconnect')])):
            with self.subTest(change=change):
                self.assertIsNone(retry_intent(self.batch,dict(self.item,**change),False))
        self.assertIsNone(retry_intent(self.batch,self.item,True))

    def test_downloads_verify_the_original_task_warehouse_and_item(self):
        self.item.update(stage='ACCEPTED',native=dict(stage='ACCEPTED',nativeTaskRef='987',submissions=1),
                         error=dict(code='DOWNLOAD_TIMEOUT'))
        self.assertEqual(retry_intent(self.batch,self.item,False),dict(batch_id='one',item_ids=['s'],recover_only=True))
        for change in (dict(native={'nativeTaskRef':'123'}),dict(account={'warehouse':'河北仓'}),dict(id='other')):
            with patch('catalog_sync_ui.collect_scoped',side_effect=[dict(batch=self.batch,stopped=False),
                    dict(batch=dict(self.batch,items=[dict(self.item,**change)]),stopped=False)]) as fake:
                with self.assertRaises(ValueError):
                    fetch_stock(None,'x','山东仓',lambda x:None,None,'abcd')
                self.assertEqual(fake.call_count,2)
                self.assertTrue(fake.call_args.args[5]['recover_only'])

    def test_sanitized_initial_fault_is_recoverable_from_performance_export(self):
        from performance_log import clean_record
        raw=dict(kind='allocation.stock',session='a'*12,attempt='0'*12,at=12,warehouse='SD',action='unsubmitted',
                 step='WAIT_HOST',code='HOST_TIMEOUT',message='sensitive business data')
        data=clean_record(raw)
        self.assertNotIn('message',data)
        self.assertEqual(data['code'],'HOST_TIMEOUT')
        hidden=clean_record(dict(raw,attempt='private',code='private',warehouse='private'))
        self.assertNotIn('private',str(hidden))

    def test_unsubmitted_retry_preserves_ids_and_has_a_hard_limit(self):
        with patch('catalog_sync_ui.collect_scoped',return_value=dict(batch=self.batch,stopped=False)) as fake:
            _,batch,item=fetch_stock(None,'x','山东仓',lambda x:None,None,'abcd')
            self.assertEqual(item['error']['code'],'HOST_TIMEOUT')
            self.assertEqual(fake.call_count,2)
            self.assertEqual(fake.call_args.args[5],dict(batch_id='one',item_ids=['s'],unsubmitted=True))

    def test_strategy_refresh_captures_lazy_and_partially_edited_snapshots_without_loading(self):
        from final_list_preparation import captured_results
        from scheduled_snapshots import OrderedResults,Results
        from unittest.mock import Mock
        first=SimpleNamespace(read=Mock(return_value={'row':3}))
        lazy=Results({'S': first},{'S':{'head':'s'}})
        combined=OrderedResults(('T','S'),{'T':{'row':2}},lazy)
        copy=captured_results(combined,tuple(combined))
        lazy['S']={'row':9}
        first.read.assert_not_called()
        self.assertEqual(copy['T']['row'],2)
        self.assertEqual(copy['S']['row'],3)
        self.assertEqual(lazy['S']['row'],9)
        first.read.assert_called_once()
