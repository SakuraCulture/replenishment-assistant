"""Discover local, same-day acquisition records. Reading this index never dispatches a task."""
from collections import defaultdict
from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3

from aoxiang_acquisition import manifest, freeze_manifest
from runtime_support import checkpoint


def _records(root, day, command_id=None):
    path = (Path(root) / 'jobs.sqlite3').resolve()
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
        db.row_factory = sqlite3.Row
        query = """SELECT id,command,record,context,state FROM ax_jobs
                   WHERE json_extract(context,'$.day')=?
                   AND COALESCE(json_extract(context,'$.purpose'),'replenishment')='replenishment'"""
        args = [day]
        if command_id:
            query += ' AND id=?'
            args.append(command_id)
        for row in db.execute(query+' ORDER BY rowid DESC', args):
            job = dict(row)
            for k in ('command','record','context'):
                job[k] = json.loads(job[k]) if job[k] else {}
            if job['command'].get('consumer', {}).get('purpose', 'replenishment') == 'replenishment':
                yield job


class Originals:
    def __init__(self):
        self.key = None
        self.rows = {}
        self.error = ''

    def index(self, folder, day):
        root = Path(folder) / 'aoxiang'
        def modified(name):
            path = root / name
            return path.stat().st_mtime_ns if path.exists() else 0
        try:
            key = (root, day, modified('jobs.sqlite3'), modified('jobs.sqlite3-wal'))
            if self.key == key:
                return self.rows
            rows = {}
            for job in _records(root, day):
                ended = set(job['context'].get('local_ended_codes', ()))
                items = {v['warehouse_code']: v for v in job['record'].get('items', ())}
                for code in job['command']['scope']['warehouse_codes']:
                    if code in rows or code in ended:
                        continue
                    item = items.get(code, {})
                    accepted = item.get('state') == 'SUCCEEDED'
                    if item.get('state') in ('ENDED','CANCELLED') or job['state'] in ('ENDED','CANCELLED'):
                        continue
                    if not accepted and job['state'] in ('COMPLETED_WITH_ERRORS', 'SUCCEEDED') and not item.get('task_id'):
                        continue
                    result = item.get('result') or {}
                    rows[code] = dict(accepted=accepted, command_id=job['id'], code=code,
                                      path=result.get('file', ''), sha256=result.get('sha256', ''),
                                      task_id=item.get('task_id', ''), state=item.get('state', job['state']))
            self.key, self.rows, self.error = key, rows, ''
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            logging.exception('读取本地采集索引失败')
            self.key, self.rows, self.error = None, {}, '原采集记录暂不可读，请从「翱象取数 / 恢复」核对原任务'
        return self.rows


def verify_originals(request, paths, progress, cancel):
    """Revalidate run, account binding, command, scope, position and digest on a worker."""
    root = Path(request['originals'])
    commands = defaultdict(set)
    for item in request['proof'].values():
        commands[item['command_id']].add(item['code'])
    verified = {}
    for command, scope in commands.items():
        checkpoint(cancel)
        progress('正在核对原任务 · '+command)
        job = next(_records(root, request['day'], command), None)
        if (not job or job['state'] in ('CANCELLED','ENDED')
                or scope.intersection(job['context'].get('local_ended_codes', ()))):
            raise ValueError('原任务已结束或本日无对应记录，请核对原任务')
        value = manifest(job, root / 'component-state', allow_active=True, only=scope,
                         use='update',progress=progress,cancel=cancel)
        freeze_manifest(value, root)
        for f in value['files']:
            path=str(Path(f['file']).resolve())
            if path in verified:
                raise ValueError('原任务项与路径不唯一，请重新核对已验收文件')
            item=dict(code=f['warehouse_code'],sha256=f['sha256'],command_id=command)
            original=request['proof'].get(path,{})
            if 'operating' in original:
                item['operating']=f.get('operating')
            if item!=original:
                raise ValueError('原任务回执、门店、版本或原件已变化，请重新核对已验收文件')
            if f.get('operating'):
                item['operating']=f['operating']
            verified[path]=item
    if set(verified) != set(request['proof']) or set(paths) != set(verified):
        raise ValueError('原任务回执、门店或原件已变化，请重新核对已验收文件')
    return verified
