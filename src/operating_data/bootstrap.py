"""Create only the local, empty index. Never discover workbooks at startup."""
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import uuid

from catalog_write_lock import lock_file
from .audit import checked_file, ReviewRequired, stable_bytes, token
from .recovery import INDEX, MARKER
from .schema import INDEX_DDL
from .storage import _init, _read, _regular, require_room

PENDING = '.operating-init.pending.json'


def _identity(main):
    stat = main.stat()
    return token(str(main), str(stat.st_dev), str(stat.st_ino))


def _intent(root, app_id, main, automatic):
    pending = root / PENDING
    if pending.exists():
        if checked_file(pending).stat().st_size > 8192:
            raise ReviewRequired('经营资料初始化记录异常，请保留本机资料')
        meta = json.loads(pending.read_text('utf8'))
        if (meta.get('version') != 1 or meta.get('application') != app_id
                or uuid.UUID(hex=meta['owner']).hex != meta['owner']
                or meta.get('initialization') not in ('automatic', 'explicit')
                or meta.get('source') != _identity(main)):
            raise ReviewRequired('初始化期间资料位置或身份变化，停止补建')
        return meta
    if (root/'operating_data').exists():
        raise ReviewRequired('有经营资料但缺少根标识，禁止空库覆盖，请恢复原标识')
    require_room(main, 1024*1024)
    meta = dict(owner=uuid.uuid4().hex, version=1, application=app_id,
                initialization='automatic' if automatic else 'explicit', source=_identity(main))
    temp = root / ('.operating-init.'+meta['owner']+'.tmp')
    with temp.open('xb') as f:
        f.write(stable_bytes(meta))
        f.flush()
        os.fsync(f.fileno())
    temp.rename(pending)
    return meta


def _empty_index(db):
    # An empty, supported index is the only resumable bootstrap state.
    expected = {stmt.split('(', 1)[0].split()[-1] for stmt in INDEX_DDL if stmt.startswith('CREATE TABLE ')}
    actual = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if actual - {'sqlite_sequence'} != expected or db.execute('SELECT count(*) FROM odc_meta').fetchone()[0] != 1:
        raise ReviewRequired('索引结构或归属不完整，请核对初始化现场')
    for table in actual:
        if table not in ('odc_meta','sqlite_sequence'):
            quoted = '"'+table.replace('"','""')+'"'
            if db.execute('SELECT 1 FROM '+quoted+' LIMIT 1').fetchone():
                raise ReviewRequired('已有经营资料或许可，不能按空索引接续')
    sequences = db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone()
    if sequences and db.execute("SELECT 1 FROM sqlite_sequence WHERE seq>0 LIMIT 1").fetchone():
        raise ReviewRequired('索引已有操作，不能按空索引接续')


def _empty_folders(folder):
    for p in folder.iterdir():
        if p.name == 'months':
            if not _regular(p).is_dir() or next(p.iterdir(), None):
                raise ReviewRequired('已有经营资料分区，停止初始化')
        elif p.name in ('index.sqlite3','index.sqlite3-journal','index.sqlite3-shm','index.sqlite3-wal'):
            checked_file(p)
        elif p.name.endswith('.lock'):
            checked_file(p)
        else:
            raise ReviewRequired('目录已有其他资料，停止初始化')


def create(cls, root, automatic=False):
    root = _regular(root)
    main = checked_file(root/'workbench.sqlite3')
    marker = root / MARKER
    folder = _regular(root/'operating_data')
    if marker.exists():
        return cls(root)
    with lock_file(_regular(root/'.operating-init.lock'), timeout=.3 if automatic else 5):
        if marker.exists():
            return cls(root)
        with closing(sqlite3.connect(main.as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts'").fetchone():
                raise ReviewRequired('订单库已有经营资料引用，禁止重新初始化')
        app = root.parent/'.data-location.json'
        app_id = json.loads(checked_file(app).read_text('utf8'))['dataset_id'] if app.exists() else None
        meta = _intent(root, app_id, main, automatic)
        folder.mkdir(exist_ok=True)
        _empty_folders(folder)
        (folder/'months').mkdir(exist_ok=True)
        _init(root/INDEX, meta['owner'], 'index', INDEX_DDL)
        with _read(root/INDEX, meta['owner'], 'index') as db:
            _empty_index(db)
        if marker.exists() or _identity(main) != meta['source']:
            raise ReviewRequired('建立索引时资料目录发生变化，暂停启用')
        # Single rename within the same volume, only after commit and read-back.
        checked_file(root/PENDING).rename(marker)
    return cls(root)


def empty_automatic(root):
    """An unused startup index is copied intact by the order migration path."""
    from .store import Center
    try:
        center = Center(root)
        if json.loads(checked_file(center.root/MARKER).read_text('utf8')).get('initialization')!='automatic':
            return False
        _empty_folders(center.folder)
        with center.reader() as db:
            _empty_index(db)
        return True
    except (OSError, ValueError, KeyError, sqlite3.Error):
        return False


def initialize(root):
    """A failure here does not erase existing data or grant access to a new source."""
    from .store import Center
    try:
        if not (Path(root)/MARKER).exists():
            c = create(Center, root, automatic=True)
            logging.info('经营资料本地索引就绪 %s。读取范围沿用已有许可', c.owner[:10])
    except Exception as exc:
        from .bridge import warn
        warn(exc)
