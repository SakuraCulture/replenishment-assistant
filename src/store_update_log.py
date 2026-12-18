"""Local recovery receipts for daily inputs. They confer no upload or issue authority."""
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json
from priority_list import atomic_json


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def basis(host):
    loaded = host.loaded or {}
    return digest([host.job_day, host.active_plan, sorted(loaded.get('stores', {})),
                   loaded.get('hashes', {}), host.profile, getattr(host, 'scheduled_source_run', None),
                   getattr(host, 'deletion_generations', {}), getattr(host, 'warehouse_deletion_generations', {})])


def file_stamp(path):
    try:
        stat = Path(path).stat()
        return [stat.st_size, stat.st_mtime_ns]
    except OSError:
        return None


class Receipt:
    """A receipt can only be replayed on the exact input it started from, by explicit action."""
    def __init__(self, host):
        self.key = basis(host)
        self.path = Path(host.repository.folder) / 'daily-input-updates' / (self.key + '.json')
        self.record = {}

    def read(self):
        if not self.path.exists():
            return None
        record = json.loads(self.path.read_text(encoding='utf-8'))
        if (record['basis'] != self.key or record['schema'] != 1
                or record['phase'] in ('已取消', '已过期', '已核对，沿用原快照')):
            return None
        self.record = record
        return record

    def start(self, paths, request, previous=None):
        # Store only file references, expected identities and the original command id.
        prior = self.record if previous else {}
        stamps = prior.get('stamps', {}) or {path: file_stamp(path) for path in paths}
        request['stamps'] = stamps
        self.record = dict(schema=1, id=previous or uuid4().hex, attempt=uuid4().hex,
                           basis=self.key, paths=paths, stamps=stamps,
                           **{k: request[k] for k in ('codes', 'replace', 'proof', 'command_id', 'pinned')})
        self.write('正在读取文件')

    def write(self, phase, **data):
        from work_repository import now
        self.record.update(phase=phase, updated=now(), **data)
        atomic_json(self.path, self.record)

    def current(self, host):
        return (basis(host) == self.key and self.path.exists()
                and json.loads(self.path.read_text(encoding='utf-8')).get('attempt') == self.record['attempt'])

def save_pending(updates, payload):
    """Keep rejected originals separate from checked inputs, including on a downgrade."""
    if not updates.pending or updates.h.input_dirty:
        return
    scopes = {}
    files = []
    for path in updates.pending:
        row = dict(path=path, error=updates.errors.get(path, ''), choice=updates.choices.get(path))
        req = updates.retry.get(path)
        if req:
            token = scopes.setdefault(id(req), len(scopes))
            row['retry'] = dict(group=token, codes=req['codes'], replace=req['replace'],
                                proof=req['proof'].get(path), command_id=req['command_id'],
                                pinned=req['pinned'].get(path))
        files.append(row)
    payload['store_input_checks'] = dict(basis=basis(updates.h), files=files)
    if updates.h.loaded:
        known = updates.h.loaded['intake']['hashes']
        payload['sales'] = [p for p in payload['sales'] if p in known]


def restore_pending(updates, payload):
    data = payload.get('store_input_checks')
    if not data or data.get('basis') != basis(updates.h):
        return
    groups = {}
    for row in data['files']:
        path = row['path']
        if path not in updates.pending:
            updates.pending.append(path)
        if row['error']:
            updates.errors[path] = row['error']
        if row['choice']:
            updates.choices[path] = row['choice']
        req = row.get('retry')
        if req:
            group = groups.setdefault(req['group'], dict(codes=req['codes'], replace=req['replace'],
                                                          command_id=req['command_id'], pinned={}, proof={}))
            if req['pinned']:
                group['pinned'][path] = req['pinned']
            if req['proof']:
                group['proof'][path] = req['proof']
            updates.retry[path] = group
    if updates.pending:
        from PySide6.QtCore import QSignalBlocker
        sales = updates.h.sales
        with QSignalBlocker(sales):
            sales.paths = list(dict.fromkeys([*sales.paths, *updates.pending]))
            sales.refresh()
        updates.indicate(f'原作业还有 {len(updates.pending)} 份门店文件待核，原范围及资料保留。')
