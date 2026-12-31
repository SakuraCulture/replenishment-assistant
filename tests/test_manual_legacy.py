"""Older monthly content may lack a pre-computed store and duplicate manifest."""
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as S
from unittest import TestCase
from unittest.mock import Mock, patch

import manual_reads as mr
from operating_data.store_head import NEEDS_SCAN, FEATURE, checked, verify_scope
from operating_data.audit import ReviewRequired
from runtime_support import Cancelled
from scheduled_reads import Request


def summary(code, n=3):
    return dict(name=code, store=code, skus=['01','02'], duplicates=n-2,
                report=dict(rows=n, stores=1, verified_stores={code:dict(rows=n)}))


class HistoryPreview(TestCase):
    def test_absence_is_not_a_verified_header(self):
        raw = Mock(structure={})
        center = Mock()
        center.open.return_value = nullcontext(raw)
        self.assertIs(checked(center, {}, Mock(), 'daily', Mock(), None), NEEDS_SCAN)
        raw.sealed.assert_not_called()
        raw.structure[FEATURE] = {'mapping':'obsolete'}
        self.assertIsNone(checked(center, {}, Mock(), 'daily', Mock(), None))

    def test_store_and_count_do_not_trust_the_old_heading(self):
        original = summary('S')
        self.assertIs(verify_scope(original, 'S', 3), original)
        for key,value in [('store','T'), ('duplicates',0), ('skus',[])]:
            with self.subTest(key=key), self.assertRaises(ReviewRequired):
                verify_scope(dict(original, **{key:value}), 'S', 3)
        with self.assertRaises(ReviewRequired):
            verify_scope(original, 'S', 4)
        changed = deepcopy(original)
        changed['report']['verified_stores']={'T':dict(rows=3)}
        with self.assertRaises(ReviewRequired):
            verify_scope(changed,'S',3)

    def test_prior_version_only_and_no_rows_leave_the_worker(self):
        choice = dict(mode='active',use='daily',ref=dict(dataset='prior'))
        ticket = Request('S','root',(('p','sha',frozenset({'S'}),json.dumps(choice)),))
        grouped = dict(hashes={'p':'sha'},files=[dict(rows=3,operating=choice)],selected=[object()])
        with patch.object(mr,'read_sales',return_value=(grouped,None)) as read, \
                patch.object(mr.store_head,'make',return_value=summary('S')) as assemble, \
                patch('operating_data.activity.record') as record:
            result=mr._preview_old(2,'p',requests={'p':ticket})
            self.assertEqual(result,dict(index=2,head=summary('S')))
            read.assert_called_once_with(ticket)
            record.assert_called_once_with('legacy_scope_read',root='root',use='daily',ref='prior',rows=3)
            grouped['files'][0]['operating']=dict(choice,ref=dict(dataset='newer'))
            with self.assertRaises(ReviewRequired):
                mr._preview_old(2,'p',requests={'p':ticket})
            grouped['files'][0]['operating']=choice
            grouped['hashes']={'p':'other'}
            with self.assertRaises(ReviewRequired):
                mr._preview_old(2,'p',requests={'p':ticket})
            assemble.assert_called_once()

    def setUp(self):
        self.work={'p':('S',3,'x'),'q':('T',20000,'y')}
        self.choices={k:dict(mode='active',use='daily',ref=dict(dataset=k)) for k in self.work}
        self.heads=dict(p=NEEDS_SCAN,fast=summary('F'),q=NEEDS_SCAN)
        self.cancel=Event()

    def run_parts(self, parts):
        with patch('file_intake.checked_files', side_effect=lambda *a,**kw:(p for p in parts)) as factory:
            ready=mr._read_old(Path('root'),self.work,self.choices,self.heads,Mock(),self.cancel)
        self.assertEqual(factory.call_args.args[0],['p','q'])
        self.assertEqual(factory.call_args.kwargs['reservation_floor'],128*1024**2+20000*24576)
        requests=factory.call_args.kwargs['task'].keywords['requests']
        self.assertEqual(requests['q'].sources,(('q','y',frozenset({'T'}),json.dumps(self.choices['q'])),))
        return ready

    def test_mixed_indices_are_returned_in_the_original_order(self):
        cached=self.heads['fast']
        self.assertTrue(self.run_parts([dict(index=0,head=summary('S')),dict(index=1,head=summary('T',20000))]))
        self.assertIs(self.heads['fast'],cached)
        self.assertEqual([s['store']for s in self.heads.values()],['S','F','T'])

    def test_incomplete_or_ambiguous_source_cannot_be_a_partial_success(self):
        for parts in ([],[dict(index=0,head=None)],[dict(index=0,head=summary('S'))]):
            self.assertFalse(self.run_parts(parts))
        with self.assertRaises(ReviewRequired):
            self.run_parts([dict(index=1,head=summary('S'))])
        with self.assertRaises(ReviewRequired):
            self.run_parts([dict(index=0,head=summary('T'))])

    def test_cancel_prevents_using_the_part(self):
        self.cancel.set()
        with self.assertRaises(Cancelled):
            self.run_parts([dict(index=0,head=summary('S'))])
        self.assertIs(self.heads['p'],NEEDS_SCAN)

    def test_shared_import_admission_covers_both_reads(self):
        from file_intake import checked_files
        reserved=600*1024**2
        lease=S(sample=dict(physical=10,commit=8))
        with patch('host_admission.admitted',return_value=nullcontext(lease)) as check, \
                patch('file_intake._checked_files',return_value=iter(())) as dispatched:
            list(checked_files(['a','b','c'],None,None,reservation_floor=reserved))
        check.assert_called_once_with('import',2*reserved,None,None)
        self.assertFalse(dispatched.call_args.kwargs['serial'])
