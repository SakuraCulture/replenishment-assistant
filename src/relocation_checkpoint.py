"""Checkpoints outside live storage, bound to one source, operation and Windows file IDs.

A checkpoint is never proof of current contents. Re-read both files on every
restart, including the already copied prefix of an interrupted large file.
"""
import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import data_location as location
import relocation_access as access
from migration_paths import io_path
from runtime_support import checkpoint

BLOCK = 1024 * 1024


def identity(path, *, folder=False):
    p = io_path(path)
    s = p.stat(follow_symlinks=False)
    mode = stat.S_ISDIR if folder else stat.S_ISREG
    if (not mode(s.st_mode) or p.is_symlink() or p.is_junction() or
            (not folder and s.st_nlink != 1) or not s.st_ino):
        raise ValueError('不能确认搬迁材料身份，已保留文件，请核对 '+access.plain(path))
    return f'{s.st_dev}-{s.st_ino}-{getattr(s, "st_birthtime_ns", 0)}'


def bind(source, target):
    return {'source_id': identity(source, folder=True),
            'parent_id': identity(target.parent, folder=True)}


def require_binding(plan):
    if plan.get('binding') != bind(Path(plan['source']), Path(plan['target'])):
        raise ValueError('原资料目录或目标磁盘已变化，未续搬。请接回原磁盘并核对位置。')


def db_path(plan):
    return location.control()/'operations'/(plan['nonce']+'.copy.sqlite3')


def available(plan):
    return bool(plan.get('binding') and db_path(plan).is_file())


@contextmanager
def ledger(plan, root, *, create=False):
    path = db_path(plan)
    if path.is_symlink() or path.is_junction() or (path.exists() and path.stat().st_nlink != 1):
        raise ValueError('复制记录位置异常，未继续')
    key = [plan['nonce'], plan['dataset_id'], plan['binding'], identity(root, folder=True)]
    if create:
        path.touch(exist_ok=False)
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=.5)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        if create:
            with db:
                db.execute('CREATE TABLE owner(binding TEXT)')
                db.execute('INSERT INTO owner VALUES(?)', (json.dumps(key),))
                db.execute('CREATE TABLE copies(name TEXT PRIMARY KEY, fid TEXT, bytes INTEGER, sha TEXT)')
                db.execute('CREATE TABLE folders(name TEXT PRIMARY KEY)')
        row = db.execute('SELECT binding FROM owner').fetchone()
        if not row or json.loads(row[0]) != key:
            raise ValueError('上次搬迁目录与复制记录不符，未改动现有资料')
        yield db


def _scan(root, db, plan, cancel=None):
    # This census intentionally includes technical files. An old WAL, a stray
    # instance DB or an unrelated user file must never enter the activated set.
    seen = {}
    def fail(error):
        raise error
    for folder, dirs, names in os.walk(root, onerror=fail, followlinks=False):
        checkpoint(cancel)
        for name in dirs:
            identity(Path(folder)/name, folder=True)
            key=(Path(folder)/name).relative_to(root).as_posix()
            if not db.execute('SELECT 1 FROM folders WHERE name=?',(key,)).fetchone():
                raise ValueError('临时副本中有未登记的目录，未继续 '+key)
        for name in names:
            path = Path(folder)/name
            key = path.relative_to(root).as_posix()
            if key == location.MARKER:
                identity(path)
                with access.reading(path) as stream:
                    marker = json.load(stream)
                if marker.get('operation') != plan['nonce'] or marker.get('dataset_id') != plan['dataset_id']:
                    raise ValueError('旧副本搬迁标记不一致，未覆盖')
                continue
            row = db.execute('SELECT fid, bytes, sha FROM copies WHERE name=?', (key,)).fetchone()
            if row is None or identity(path) != row[0]:
                raise ValueError('上次临时副本中有未知或被替换的文件，未覆盖或启用。请保留现场并选择其他空目录。文件 '+key)
            seen[key] = (*row, path.stat().st_size)
    return seen


def check_tree(plan, root, frozen):
    with ledger(plan, root) as db:
        names = _scan(root, db, plan)
    if (set(names)!=set(frozen['files']) or not (root/location.MARKER).is_file()
            or set(_folders(root))!=set(frozen['directories'])):
        raise ValueError('新位置文件或目录范围在复核期间变化，未继续')


def _folders(root):
    def fail(error):
        raise error
    for folder, dirs, _ in os.walk(root, topdown=False, onerror=fail):
        for name in dirs:
            yield (Path(folder)/name).relative_to(root).as_posix()


def inspect(plan, cancel=None):
    """Return the one owned tree, whether interrupted before or after its rename."""
    require_binding(plan)
    target, stage = Path(plan['target']), Path(plan['stage'])
    if stage.exists():
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise ValueError('新资料位置已有其他文件，未覆盖')
        root = stage
    else:
        root = target
        if not (io_path(root)/location.MARKER).is_file():
            raise ValueError('未找到上次已核验的搬迁目录，未改动原资料')
    with ledger(plan, root) as db:
        seen = _scan(io_path(root), db, plan, cancel)
    return root, seen


def required(entries, seen):
    # Estimate reusable space conservatively. A changed file needs a new
    # reservation when its bytes no longer match.
    size = reusable = 0
    for key, file in entries:
        length = file.stat().st_size
        size += length
        if key in seen and length == seen[key][1]:
            reusable += min(length,seen[key][3])
    return 2*size - reusable + 128*1024**2


def _retain(plan, path, key):
    # Divergent data is never silently overwritten, even in a private copy.
    # Retain beside the operation directory, outside both live roots.
    dest = io_path(Path(plan['stage'])).with_name('.搬迁差异-'+plan['nonce']+'-'+uuid.uuid4().hex)
    access.attempt('保留上次差异文件', path, lambda: path.rename(dest))
    with db_path(plan).with_suffix('.retained.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps({'original': key, 'retained': access.plain(dest)}, ensure_ascii=False)+'\n')
    return access.plain(dest)


def _prefix(src, path, length, progress):
    h = hashlib.sha256()
    if length:
        with access.reading(src) as a, access.reading(path, '核对上次副本') as b:
            remaining = length
            while remaining:
                n = min(BLOCK, remaining)
                data = access.block(a,n)
                if len(data) != n or data != access.block(b,n):
                    return None
                h.update(data)
                remaining -= n
                progress.tick(n)
    return h


def _copy_one(db, key, src, path, previous, progress, plan, digest, stats, space):
    length = src.stat().st_size
    offset = 0
    h = hashlib.sha256()
    if previous:
        if identity(path) != previous[0]:
            raise ValueError('临时文件身份已变化，未继续 '+key)
        offset = path.stat().st_size
        saved = progress.done
        if offset <= length:
            h = _prefix(src, path, offset, progress)
        else:
            h = None
        if h is None or (previous[2] and (previous[1] != offset or previous[2] != h.hexdigest())):
            stats['retained'] += 1
            stats['last_retained'] = _retain(plan, path, key)
            progress.done = saved
            space(path.parent, length+64*1024**2)
            previous, offset, h = None, 0, hashlib.sha256()
        elif offset == length:
            # Prefix comparison read the entire pair. Later source and
            # destination sweeps independently verify scope and contents.
            progress.tick(length*2)
            stats['reused_files'] += 1
            stats['reused_bytes'] += length
            return {'sha256': h.hexdigest(), 'bytes': length}
        else:
            stats['prefix_bytes'] += offset

    def opening():
        if previous:
            if identity(path) != previous[0] or path.stat().st_size != offset:
                raise ValueError('上次复制片段在核对后发生变化，未继续 '+key)
            return path.open('r+b')
        return path.open('xb')

    with access.reading(src) as a, access.attempt('写入搬迁副本', path, opening) as b:
        # Register ownership durably BEFORE writing the first byte. An unknown
        # file after a crash is never claimed by its relative name alone.
        fid = identity(path)
        with db:
            db.execute('INSERT OR REPLACE INTO copies VALUES(?,?,?,NULL)', (key, fid, length))
        a.seek(offset)
        b.seek(offset)
        while block := access.block(a,BLOCK):
            b.write(block)
            h.update(block)
            progress.tick(len(block))
        b.flush()
        os.fsync(b.fileno())
    value = h.hexdigest()
    if (identity(path) != fid or path.stat().st_size != length or src.stat().st_size != length
            or digest(src,progress.tick) != value or digest(path,progress.tick) != value):
        raise ValueError('资料在复制期间发生变化，未切换：'+key)
    stats['written_bytes'] += length-offset
    stats['copied_files'] += 1
    with db:
        db.execute('UPDATE copies SET sha=? WHERE name=?', (value, key))
    return {'sha256': value, 'bytes': length}


def copy_files(plan, stage, entries, folders, progress, digest, space):
    root = io_path(stage)
    resuming = available(plan)
    if resuming:
        existing, _ = inspect(plan)
        if existing != stage:
            access.attempt('接续已校验的副本', existing, lambda: existing.rename(stage))
    else:
        access.attempt('建立搬迁临时目录', root, root.mkdir)
    stats = {'resumed': resuming, 'reused_files': 0, 'reused_bytes': 0, 'prefix_bytes': 0,
             'copied_files': 0, 'written_bytes': 0, 'retained': 0}
    progress.copy_stats = stats
    manifest = {}
    with ledger(plan, root, create=not resuming) as db:
        prior = _scan(root, db, plan) if resuming else {}
        for name in sorted(set(prior)-{key for key, _ in entries}):
            stats['last_retained'] = _retain(plan, root/name, name)
            stats['retained'] += 1
        with db:
            db.executemany('INSERT OR IGNORE INTO folders VALUES(?)', ((n,) for n in folders))
        for name in folders:
            path = root/name
            access.attempt('建立资料子目录', path, lambda: path.mkdir(parents=True, exist_ok=True))
            identity(path, folder=True)
        for number, (name, file) in enumerate(entries, 1):
            manifest[name] = _copy_one(db, name, file, root/name, prior.get(name),
                                        progress, plan, digest, stats, space)
            progress.tick(files=number, force=number == len(entries))
        if set(_scan(root, db, plan)) != set(manifest):
            raise ValueError('搬迁副本范围在复制期间变化，未切换')
        if resuming:
            keep = set(folders)
            for folder in _folders(root):
                path = root/folder
                if folder not in keep:
                    identity(path, folder=True)
                    path.rmdir()  # Empty directories only.
    return manifest
