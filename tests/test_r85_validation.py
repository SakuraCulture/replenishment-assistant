"""Regression coverage for the daily workbench's frozen scope and evidence."""
from contextlib import closing
import json
import sqlite3
from unittest import TestCase

import browser_startup
import jst_review
import order_keys
from work_repository import Conflict


class HomeWorkProjection(TestCase):
    def setUp(self):
        from types import SimpleNamespace as NS
        self.head = dict(oid='test01', warehouse='河北仓', gid='g', number='BH-1', store='s',
                         next='payment', revision=2)
        self.record = dict(online='O', ref=('test01', '河北仓'), gid='g', stage='PREPARED', internal=None)
        self.work = NS(id='op', title='核对原平台订单', state='RUNNING', scope='HB', message='核对中',
                       route=lambda: None, jst_online=('O',), order_refs=())
        center = NS(items=[], allocation_pending=set(), business_decisions=lambda: ())
        host = NS(production_tasks=center, job_day='', input_dirty=True, worker=False,
                  production=NS(replacement_pending=False), fulfillment=NS(open_handoff=lambda *a: None, open_home=lambda *a:None),
                  aoxiang_workflows=NS(open_queue=lambda *a:None))
        self.center = center
        self.evidence = dict(heads=[self.head], groups={'payment':[self.head]})
        self.console = NS(host=host, tasks=NS(data=self.evidence), metadata={'platform': ([self.record], [])})

    def keys(self):
        from business_decision_ui import project
        return [row.key[0] for row in project(self.console)]

    def test_jst_waiting_appears_once_until_original_query_finishes(self):
        self.center.items.append(self.work)
        for state in ('QUEUED', 'RUNNING', 'WAITING'):
            self.work.state=state
            self.assertEqual(self.keys(), ['work'])
        self.record['stage']='IMPORT_UNKNOWN'
        self.assertEqual(self.keys(), ['work'])
        self.work.state='REVIEW'
        self.assertEqual(self.keys(), ['jst-original'])

    def test_queued_file_work_suppresses_only_its_own_store_warehouse(self):
        self.head['next']='jst'
        sd = dict(self.head,warehouse='山东仓')
        self.evidence.update(heads=[self.head,sd], groups={}, production={'platform':[self.head,sd]})
        self.console.metadata['platform']=([],[])
        self.work.order_refs=(self.record['ref'],)
        self.center.items.append(self.work)
        from business_decision_ui import project
        rows = project(self.console)
        self.assertEqual([x.key[0] for x in rows],['platform','work'])
        self.assertEqual([ref[1] for ref in rows[0].key[1]],['山东仓'])

    def test_receipt_job_with_basis_and_duplicate_snapshot_has_one_home_action(self):
        self.head['next']='receipt'
        self.evidence['groups']={'receipt':[self.head]}
        item = dict(key='PO', basis=self.head, state='PENDING')
        job = dict(id='ax-02', kind='receipt', state='RUNNING', items=[item])
        self.console.metadata['platform']=([],[job, dict(job,id='ax-01')])
        self.assertEqual(self.keys(),['ax'])
        self.console.metadata['platform']=([],[])
        self.assertEqual(self.keys(),['receipt-wait'])

    def test_older_unresolved_import_preempts_another_preview(self):
        older = dict(self.record,online='O-OLD',gid='previous',stage='IMPORT_UNKNOWN')
        self.console.metadata['platform']=([self.record,older],[])
        self.assertEqual(self.keys(),['jst-original'])


class ChildBootstrap(TestCase):
    def test_startup_failure_requires_lost_owner_and_recognized_ipc_frame(self):
        from unittest.mock import patch
        import worker_diagnostics as diag
        if diag.sys.platform != 'win32':
            self.skipTest('Windows')
        import os
        self.assertFalse(diag._owner_exited(os.getpid(),None))
        def business(exc):
            raise exc
        frame = dict(__name__='multiprocessing.spawn',business=business)
        exec('def spawn_main(parent_pid,exc,nested):\n if nested: business(exc)\n raise exc',frame)
        def check(pid, code=5, nested=False):
            error = OSError('sample')
            error.winerror = code
            try:
                frame['spawn_main'](pid,error,nested)
            except OSError as exc:
                return diag.interrupted_spawn(exc)
        with patch.object(diag,'_owner_exited',return_value=True) as exited:
            self.assertFalse(check(os.getppid(), 32))
            self.assertFalse(check(os.getppid(), nested=True))
            self.assertFalse(check(os.getppid()+1))
            exited.assert_not_called()
            self.assertTrue(check(os.getppid()))
            exited.return_value=False
            self.assertFalse(check(os.getppid()))


class DailySafeguards(TestCase):
    def test_readonly_startup_check_retries_only_a_finished_same_binding(self):
        from unittest.mock import Mock
        for version, error, expected in [(3,'CONTROL_NOT_READY',2),(4,'CONTROL_NOT_READY',1),(3,'LOGIN_REQUIRED',1)]:
            client=Mock()
            cancel=Mock()
            cancel.is_set.return_value=cancel.wait.return_value=False
            requests=[]
            def request(action,**kw):
                if action=='accounts.ensure':
                    requests.append(kw)
                    return dict(operation_id=str(len(requests)))
                self.assertEqual('sync.status',action)
                return dict(accounts=[dict(warehouse='山东仓',enabled=True,bindingVersion=version if requests else 3)],
                            operations={'1':dict(state='FAILED',error=dict(code=error,message='待核')),
                                        '2':dict(state='SUCCEEDED')})
            client.request=request
            events=[]
            browser_startup.check_jst(client,['山东仓'],cancel,lambda name,result:events.append(result))
            self.assertEqual([dict(warehouse='山东仓',expected_version=3)]*expected,requests)
            if expected==2:
                self.assertIn('READY',events[-1].values())

    def test_blank_allocation_evidence_does_not_manufacture_stockout(self):
        store = dict(warehouse='山东仓')
        pending = store, dict(sku='1', issue='待核', demand=14, quantity=0, missing=14)
        verified = store, dict(sku='2', demand=8, quantity=5, before=5, missing=3)
        self.assertIsNone(jst_review.verified_quantity(pending[1]))
        self.assertEqual(0, jst_review.verified_quantity(dict(quantity=0)))
        unknown = jst_review.quantities([pending])
        self.assertIsNone(unknown['missing'])
        self.assertIsNone(unknown['quantity'])
        together = jst_review.quantities([pending, verified])
        self.assertEqual((22, 5, 3, 1, 14), tuple(together[k] for k in
                         ('demand','quantity','missing','pending','pending_demand')))

    def test_inconclusive_heartbeat_retains_connection_repair_instructions(self):
        client = object()
        waiting = browser_startup.ax_health(None, dict(login_error={'code':'WAIT_BROWSER_SETUP'}), client)
        self.assertEqual('CONFIG_REQUIRED', waiting['state'])
        self.assertIn('edge://inspect', str(waiting))
        self.assertIs(waiting, browser_startup.ax_health(waiting, {}, client))
        self.assertIsNot(waiting, browser_startup.ax_health(waiting, {}, object()))
        good = browser_startup.ax_health(waiting, dict(state='CONNECTED', login_state='VERIFIED'), client)
        self.assertEqual('READY', good['state'])
        self.assertNotEqual('READY', browser_startup.ax_health(good, {}, client)['state'])

    def test_first_snapshot_commit_waits_for_reader_without_replaying_backup(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import schema_backup
        import sqlite_write
        import storage_chunks

        with TemporaryDirectory() as folder:
            path=Path(folder)/'orders.sqlite3'
            with closing(sqlite3.connect(path)) as reader:
                reader.execute('CREATE TABLE sample(value)')
                reader.execute('BEGIN')
                reader.execute('SELECT * FROM sample').fetchall()
                # Keep the shared read lock until the first COMMIT actually times out.
                with patch.object(sqlite_write.time,'sleep',side_effect=lambda _:reader.rollback()) as pause, \
                        patch.object(schema_backup,'backup',wraps=schema_backup.backup) as backup:
                    storage_chunks.backup_before_write(path)
                    storage_chunks.backup_before_write(path)
                self.assertTrue(pause.called)
                backup.assert_called_once()
                rows=reader.execute("SELECT value FROM snapshot_storage_meta WHERE key='initial_backup'").fetchall()
                self.assertEqual(len(rows),1)
                self.assertTrue(Path(rows[0][0]).is_file())

    def test_recovery_status_survives_a_transient_windows_reader(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import application_recovery
        import data_location_status
        import os

        if os.name!='nt':
            self.skipTest('Windows file sharing')
        error=PermissionError('file is temporarily held by a reader')
        error.winerror=5
        with TemporaryDirectory() as folder:
            status=Path(folder)/'owner.json'
            write=data_location_status.atomic_json
            def retry(path,value):
                if not status.exists():
                    write(path,{'state':'prior'})
                    raise error
                write(path,value)
            with patch.object(data_location_status,'atomic_json',side_effect=retry) as writes:
                application_recovery.atomic_json(status,{'state':'CLOSED'})
            self.assertEqual(writes.call_count,2)
            self.assertEqual(data_location_status.read(status),{'state':'CLOSED'})

    def test_archive_and_change_after_select(self):
        head = dict(oid='a', revision=3, digest='d', warehouse='河北仓', execution_epoch=1)
        legacy = order_keys.execution_reference(head)
        original = dict(head, demand_basis=order_keys.demand_basis(None, None))
        changed = dict(original, demand_basis=order_keys.demand_basis(dict(version=1,digest='v1'),None))
        stale = {tuple(json.loads(json.dumps(order_keys.execution_reference(original))))}
        self.assertTrue(order_keys.selected_reference(original, stale))
        self.assertTrue(order_keys.selected_reference(changed, {legacy}))
        self.assertFalse(order_keys.selected_reference(changed, stale))
        self.assertFalse(order_keys.selected_reference(dict(original,warehouse='山东仓'), stale))
        with closing(sqlite3.connect(':memory:')) as db:
            order_keys.validate_demand_basis(db, original)
            with self.assertRaisesRegex(Conflict,'河北仓'):
                order_keys.validate_demand_basis(db, changed)

    def test_changed_operations_or_return_serial_invalidates_selection_even_when_amount_matches(self):
        doc = dict(version=2, digest='same')
        revised = dict(doc, version=3)
        self.assertEqual(4, len({order_keys.demand_basis(r,o) for r in (doc,revised) for o in (doc,revised)}))
