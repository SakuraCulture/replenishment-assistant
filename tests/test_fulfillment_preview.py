"""Scope the read proof to the current physical source and payment preview."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
import sqlite3
import unittest
import aoxiang_workflow_state as state
import lifecycle_store as store
import preview_read_scope as verify
import work_repository as wr


class Preview(unittest.TestCase):
    def test_partial_is_not_a_new_payment_or_a_completed_batch(self):
        job = {'kind':'prepare', 'daily_preview':True, 'state':'COMPLETED_WITH_ERRORS',
               'items':[{'state':'PREPARED'}, {'state':'FAILED','error':{'code':'LOCAL_PREVIEW_IO'}}]}
        message=state.summary(job)
        for piece in ('实付已保存','采购预览 1/2','仅续未完成预览'):
            self.assertIn(piece,message)
        self.assertNotIn('实付已保存', state.summary({**job, 'daily_preview':False}))

    def test_proofs_not_projections(self):
        with TemporaryDirectory() as td:
            main = Path(td)/'live.sqlite'
            with closing(sqlite3.connect(main)) as db, closing(sqlite3.connect(Path(td)/'other.sqlite')) as other:
                head={'oid':'REV1', 'revision':1, 'warehouse':'山东仓'}
                check=Mock(wraps=store.decode)
                p={'schema':store.SCHEMA,'files':[], 'rows':[{'sku':'000009','amount':'10'}]}
                row=(1,'2026-12-27',store.fingerprint(p),wr.dumps(p))
                with verify.scope(main):
                    first=verify.payment(db,head,row,check)
                    first['payload']['rows'][0]['amount']='99'
                    second=verify.payment(db,head,row,check)
                    self.assertEqual(second['payload'], p)
                    self.assertEqual(check.call_count,1)
                    with self.assertRaisesRegex(ValueError,'快照校验失败'):
                        verify.payment(db,head,(*row[:3], row[3].replace('"10"','"99"')),check)
                    verify.payment(other,head,row,check)
                    verify.payment(db,{**head,'warehouse':'河北仓'},row,check)
                    verify.payment(db,head,(2,*row[1:]),check)
                    self.assertEqual(check.call_count,5)
                verify.payment(db,head,row,check)
                self.assertEqual(check.call_count,6)
