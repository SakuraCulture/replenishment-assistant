import os
import hashlib
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from catalog_sync_client import MAX_RESPONSE_BYTES, Client, ComponentError, components


@unittest.skipUnless((components()[1]/'runtime/node.exe').exists(),'locked Node runtime unavailable')
class CatalogProtocolTests(unittest.TestCase):
    def test_busy_lock_is_business_readable_then_original_service_releases_it_without_reboot(self):
        with tempfile.TemporaryDirectory() as folder:
            original,other=Client(folder),Client(folder)
            try:
                original.start();before=(Path(folder)/'jobs.json').read_bytes()
                with self.assertRaises(ComponentError) as failed:other.start()
                self.assertEqual(failed.exception.code,'CATALOG_STATE_BUSY');self.assertEqual(failed.exception.details['owner_pid'],original.process.pid)
                self.assertIn('进程',str(failed.exception));self.assertEqual((Path(folder)/'jobs.json').read_bytes(),before)
            finally:self.assertTrue(other.close());self.assertTrue(original.close())
            recovered=Client(folder)
            try:
                recovered.start();self.assertEqual((Path(folder)/'jobs.json').read_bytes(),before)
                self.assertEqual(recovered.request('sync.status')['batches'],[])
            finally:self.assertTrue(recovered.close())

    def test_parent_watch_releases_real_child_even_while_its_stdin_pipe_remains_open(self):
        with tempfile.TemporaryDirectory() as folder:
            sentinel=subprocess.Popen([sys.executable,'-c','import sys; sys.stdin.buffer.read()'],stdin=subprocess.PIPE,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            child=Client(folder)
            try:
                with patch('catalog_sync_client.os.getpid',return_value=sentinel.pid):child.start()
                self.assertTrue(child.running);sentinel.stdin.close();sentinel.wait(timeout=5)
                child.process.wait(timeout=8);self.assertEqual(child.process.returncode,0)
                self.assertFalse(child.process.stdin.closed);self.assertFalse((Path(folder)/'service-owner.json').exists())
            finally:
                if sentinel.poll() is None:sentinel.stdin.close();sentinel.wait(timeout=5)
                self.assertTrue(child.close())
            reopened=Client(folder)
            try:reopened.start();self.assertFalse(reopened.request('sync.status')['running'])
            finally:self.assertTrue(reopened.close())

    def test_large_history_keeps_scoped_status_and_the_shared_transport_usable(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            marker={'schemaVersion':1,'storeId':'qa-status-response'}
            old_limit = 1024 * 1024
            history={
                f'history-{i}':{'state':'SUCCEEDED','result':{'message':'历史核验'*300}}
                for i in range(320)
            }
            self.assertGreater(len(json.dumps(history,ensure_ascii=False).encode('utf-8')), old_limit)
            own_operations={
                'current-sd':{'state':'SUCCEEDED','warehouse':'山东仓'},
                'current-hb':{'state':'SUCCEEDED','warehouse':'河北仓'},
            }
            recent_batches = {f'batch-{i}': {'id': f'batch-{i}', 'items': []} for i in range(50)}
            # Leave space for the JSON envelope in the allowed reply. Each 仓 is three UTF-8 bytes.
            large_note = '仓' * ((MAX_RESPONSE_BYTES - 4096) // 3)
            self.assertGreater(len(large_note.encode('utf-8')), old_limit)
            batches = {
                'large': {'id': 'large', 'items': [], 'note': large_note},
                'over-limit': {'id': 'over-limit', 'items': [], 'note': '仓' * (MAX_RESPONSE_BYTES // 3 + 1)},
                **recent_batches,
            }
            jobs=root/'jobs.json'
            jobs.write_text(json.dumps({**marker,'assets':{},'batches':batches,
                                        'operations':{**history,**own_operations}},ensure_ascii=False),encoding='utf-8')
            (root/'store.guard.json').write_text(json.dumps(marker),encoding='utf-8')
            with jobs.open('rb') as stream:
                original = hashlib.file_digest(stream, 'sha256').digest()

            client=Client(folder)
            try:
                client.start()
                status=client.request('sync.status',include_batches=False)
                self.assertEqual(status['operations'],{})
                self.assertEqual(status['batches'],[])
                history_status = client.request('sync.status')
                self.assertEqual(history_status['batches'], list(reversed(recent_batches.values())))
                self.assertEqual(history_status['operations'], {})
                batch = client.request('sync.status', batch_id='batch-0')
                self.assertEqual(batch['batches'], [recent_batches['batch-0']])
                self.assertEqual(batch['operations'], {})
                large = client.request('sync.status', batch_id='large')
                self.assertTrue(large['batches'] == [batches['large']], 'Large response must be read in full')
                with self.assertRaises(ComponentError) as oversized:
                    client.request('sync.status', batch_id='over-limit')
                self.assertEqual(oversized.exception.code, 'RESPONSE_TOO_LARGE')
                self.assertIn(f'{MAX_RESPONSE_BYTES // (1024 * 1024)} MiB', str(oversized.exception))
                self.assertIsNone(client.error)
                self.assertTrue(client.running)

                for operation_id,operation in own_operations.items():
                    status=client.request('sync.status',include_batches=False,operation_id=operation_id)
                    self.assertEqual(status['operations'],{operation_id:operation})
                    self.assertEqual(status['batches'],[])
                self.assertEqual(client.request('session.health')['connections'],[])
                with jobs.open('rb') as stream:
                    self.assertEqual(hashlib.file_digest(stream, 'sha256').digest(), original)
            finally:self.assertTrue(client.close())

    def test_real_node_child_status_error_retry_shutdown_isolated(self):
        with tempfile.TemporaryDirectory() as folder:
            c=Client(folder)
            try:
                capabilities=c.start();self.assertEqual(capabilities['protocol'],'jst.catalog.v1')
                self.assertFalse(capabilities['password_login'])
                with self.assertRaises(ComponentError):c.request('submitOrderImport')
                self.assertFalse(c.request('sync.status')['running'])
                self.assertEqual(c.request('session.release'),{'idle':True})
                self.assertTrue(c.running)
                self.assertEqual(c.request('sync.status')['connections'],[])
                op=c.request('accounts.probe',warehouse='山东仓',profilePath=str(Path(folder)/'missing'/'Default'))['operation_id']
                until=time.monotonic()+5
                while True:
                    state=c.request('sync.status',include_batches=False,operation_id=op)
                    if state['operations'][op]['state']!='RUNNING':break
                    self.assertLess(time.monotonic(),until);time.sleep(.01)
                self.assertEqual(state['operations'][op]['state'],'FAILED')
                self.assertEqual(c.request('sync.stop')['stop_requested'],True)
                self.assertEqual(c.request('sync.status')['accounts'],[])
            finally:self.assertTrue(c.close())


if __name__=='__main__':unittest.main()
