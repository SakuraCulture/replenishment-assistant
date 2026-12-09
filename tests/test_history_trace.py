import copy
import unittest
from decimal import Decimal
from unittest.mock import patch

from history_read import EvidenceCache
from history_trace import by_group, differences, lifecycle_payload, product
from test_preissue import commit, edit, result, row


class SavedDecisionTests(unittest.TestCase):
    def test_adjusted_sku_preserves_original_candidate_and_model(self):
        automatic = result([row(q=12,step=12,_base_qty=12,AI=12,P=30,BI=0)])
        adjusted = commit(automatic,{'a':edit(24)})
        saved = adjusted['rows'][0]
        before = copy.deepcopy(saved)
        decision = product(saved,())
        self.assertEqual([decision[k] for k in ('model','candidate','signed','delta')],[12,12,24,12])
        self.assertTrue({'signed','up','qualification','turnover'} <= set(decision['flags']))
        self.assertEqual(by_group([decision])['signed'],{'count':1,'value':24.0,'unpriced':False})
        self.assertEqual(saved,before)

    def test_current_order_view_keeps_zero_and_unknown_apart(self):
        signed = [product(row('A',q=12,step=12),()),product(row('B',q=0,step=12),())]
        view = {'head':{},'status':'待运营签发','next':'operations','note':'','flow_version':1,
                'rows':[['A','样本A',12,0,None,None,-12,None,None,None,'','明确填0']],
                'documents':{'return':{'version':1,'saved':'test','payload':{
                    'schema':2,'rows':[{'sku':'A','base_quantity':'0'}]}},'payment':None,'receipt':None},
                'health':{'return':True,'payment':False,'receipt':False},
                'present':{'return':True,'payment':False,'receipt':False},'fulfillment_facts':{},
                'reduced_skus':[]}
        a,b = lifecycle_payload(view,signed)['rows']
        self.assertTrue(a['confirmed_zero'])
        self.assertEqual(differences(a,'return'),Decimal('-12'))
        self.assertIsNone(a.get('receipt'))
        self.assertFalse(b['confirmed_zero'])
        self.assertIsNone(b.get('return'))

    def test_evidence_cache_versions_warehouse_and_source_fence_are_distinct(self):
        stamp=[1]
        cache=EvidenceCache(lambda:stamp[0])
        def fetch(_repo, head):
            return {**head,'payload':{'result':{'rows':[row(q=head['revision'])]}}}
        first={'oid':'test','warehouse':'河北仓','revision':1,'digest':'first'}
        with patch('history_read.execution.get_order',side_effect=fetch) as restore:
            self.assertEqual(cache.load(None,first)['revision'],1)
            self.assertEqual(cache.load(None,first)['revision'],1)
            self.assertEqual(restore.call_count,1)
            self.assertEqual(cache.load(None,{**first,'revision':2,'digest':'second'})['revision'],2)
            self.assertEqual(cache.rows['a']['AS'],2)
            cache.load(None,{**first,'warehouse':'山东仓'})
            self.assertEqual(cache.rows,{})
            stamp[0]+=1
            cache.load(None,{**first,'warehouse':'山东仓'})
            self.assertEqual(restore.call_count,4)
