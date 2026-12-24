"""Fence catalog adoption against a change to the warehouse binding."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from runtime_support import checkpoint


class BindingBusy(ValueError):
    code = 'WAIT_BINDING_LOCK'


def _snapshot(root, batch_id, fallback):
    journal = root / 'jobs.json'
    marker = root / 'store.guard.json'
    if not journal.exists() and not marker.exists():
        if fallback is None:
            return None
        return fallback
    try:
        data = json.loads(journal.read_text('utf-8'))
        identity = json.loads(marker.read_text('utf-8'))
        if data['schemaVersion'] != 1 or data['storeId'] != identity['storeId']:
            raise ValueError('原采集任务账本身份不一致，未采用旧资料')
        batch = data['batches'].get(batch_id)
        return {'batches': [batch] if batch else [], 'accounts': list(data.get('accounts', {}).values())}
    except FileNotFoundError as exc:
        raise BindingBusy('原采集服务状态缺失，等待后沿原任务核对') from exc
    except OSError as exc:
        raise BindingBusy('正在更新原采集账本，等待后沿原任务核对') from exc


@contextmanager
def adoption_guard(state_root, batch, item, cancel=None, *, state_reader=None):
    root = Path(state_root)
    root.mkdir(parents=True, exist_ok=True)
    # In-process transports can supply their original state without a Node journal.
    # Production re-reads the same durable journal used by the component.
    fallback = None
    if state_reader and not (root / 'jobs.json').exists() and not (root / 'store.guard.json').exists():
        fallback = state_reader(batch['id'])
    checkpoint(cancel)
    db = sqlite3.connect(root / 'binding-change.lock.sqlite', timeout=0, isolation_level=None)
    try:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', 0) & 255 != sqlite3.SQLITE_BUSY:
                raise
            raise BindingBusy('仓绑定正在纠正，等待后沿原任务继续') from exc
        if item.get('retirement'):
            raise ValueError('原采集已在本地结束，旧资料不会采用')
        data = _snapshot(root, batch['id'], fallback)
        if data is None and item['account'].get('bindingVersion') is not None:
            raise BindingBusy('原采集服务状态缺失，等待后沿原任务核对')
        if data is not None:
            current_batch = next((b for b in data['batches'] if b['id'] == batch['id']), {})
            current = next((i for i in current_batch.get('items', []) if i['id'] == item['id']), None)
            if not current or current.get('retirement'):
                raise ValueError('原采集已在本地结束或不存在，旧资料不会采用')
            account = next((a for a in data['accounts'] if a['warehouse'] == item['account']['warehouse']), None)
            keys = ('id', 'warehouse', 'expectedCompany', 'expectedCoid', 'expectedUid', 'mappingVerified', 'bindingVersion', 'binding')
            if not account or any(account.get(k) != item['account'].get(k) for k in keys):
                raise ValueError('原采集账号绑定已变化，旧资料不会采用')
            if batch.get('purpose')=='stockout_analysis':
                if (any(current_batch.get(k)!=batch.get(k) for k in ('purpose','operation_id'))
                        or any(current.get(k)!=item.get(k) for k in ('account','native','observation','expected_catalog_digest'))):
                    raise ValueError('缺货分析原批次、任务身份或仓查询依据已变化，未采用')
            if current.get('receipt') != item.get('receipt'):
                raise ValueError('原采集回执已变化，等待重新核对')
        yield
    finally:
        db.close()
