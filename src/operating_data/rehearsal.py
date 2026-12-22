"""Offline Windows acceptance. Only an inactive verified copy, never a live workspace.

All paths must be explicit arguments and match a separately frozen local plan.
The plan cannot choose a path, add any credential, activate or replace a restore.
"""
import json
import os
from pathlib import Path
import re

from .audit import checked_file, file_digest
from .locations import MARKER, metadata, valid_absolute


def check(condition):
    if not condition:
        raise ValueError('离线演练只接受登记的停写恢复副本、隔离环境和两个未使用的新目录')


def load(path):
    check(checked_file(path).stat().st_size <= 65536)
    return json.loads(path.read_text('utf8'))


def validate(args, environ=None):
    folder, mode, source, pack, target = args
    check(mode == 'verified-copy' and all(valid_absolute(v) for v in (folder, source, pack, target)))
    root, source, pack, target = map(Path, (folder, source, pack, target))
    check(re.fullmatch(r'closed-[a-z0-9-]{1,60}', root.name) and source.name == 'settings')
    check((pack.name, target.name) == ('backup-'+root.name, 'verified-'+root.name))
    for p in (root, source, pack.parent, target.parent):
        check(p.is_dir() and p.resolve(strict=True) == p and not p.is_junction() and not p.is_symlink())
    for p in (pack, target, root/(mode+'-result.json'), root/(mode+'-screens'), root/(mode+'-events.jsonl')):
        check(not p.exists() and not p.is_symlink() and not p.is_junction())
    dirs = [root, source.parent, pack.parent, target.parent]
    check(not any(a.is_relative_to(b) for i,a in enumerate(dirs) for j,b in enumerate(dirs) if i != j))
    env = os.environ if environ is None else environ
    for key, sub in (('REPLENISHMENT_DATA_DIR','settings'), ('LOCALAPPDATA','local'), ('APPDATA','roaming'),
                     ('TEMP','temp'), ('TMP','temp'), ('USERPROFILE','user')):
        p = root/sub
        check(Path(env[key]) == p and p.is_dir() and p.resolve(strict=True) == p)
    check(not any((root/'settings').iterdir()))
    plan = load(root/'rehearsal.json')
    check(plan['scope'] == 'offline-copy-v1' and plan['live_platform'] is False and plan['activate'] is False)
    check([str(p) for p in (source, pack, target)] == plan['paths'])
    check(re.fullmatch(r'[a-z0-9-]{6,80}', plan['job']))
    for area in (pack.parent, target.parent):
        lock = load(area/'job.lock')
        check(lock['job'] == plan['job'] and lock['scope'] == plan['scope'])
    check(not (source.parent/'.data-location.json').exists())
    checked_file(source/'workbench.sqlite3')
    checked_file(source.parent/'.settings.instances.sqlite3')
    check(file_digest(checked_file(source.parent/MARKER)) == plan['marker'])
    prior = metadata(source)
    check(prior and prior['activated'] is False and prior['id'] == plan['batch'] and prior['files'] > 0)
    check(all(source != Path(p) for p in prior['origins']))
    return root, mode, (source, pack, target)
