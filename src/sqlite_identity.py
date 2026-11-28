"""Resolve SQLite aliases before SQLite chooses its journal/WAL pathname.

Both runtimes store the first unambiguous name using the same volume serial and
file index. The native SQLite VFS is the cross-process writer lock, including
DDL and implicit writes. No application-level lock is held during queries.
"""
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from _sqlite3 import connect as _registry_connect
_names = {}
_lock = threading.Lock()


def host_folder():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'YoutuanTools' / '补货助手资源调度'


def identity(path):
    info = path.stat()
    # libuv exposes BY_HANDLE_FILE_INFORMATION's 32-bit volume serial.
    if not info.st_ino:
        raise OSError('无法识别数据库文件身份，请用本机受控资料目录')
    return f'{info.st_dev & 0xffffffff:x}-{info.st_ino:x}', info.st_nlink


def canonical(file, *, create):
    path = Path(file).resolve()
    if os.name == 'nt' and str(path).startswith('\\\\'):
        raise OSError('共享数据库需要唯一写服务，请选择本机资料目录')
    if create and not path.exists():
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    key, links = identity(path)
    root = host_folder()
    cached = _names.get((root,key))
    if cached == path:
        return path
    root.mkdir(parents=True, exist_ok=True)
    with _lock, closing(_registry_connect(root / 'file-names.sqlite3',timeout=5)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS names(id TEXT PRIMARY KEY, path TEXT NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT path FROM names WHERE id=?',(key,)).fetchone()
        prior = Path(row[0]) if row else None
        if prior is not None and prior.exists() and identity(prior)[0] == key:
            path = prior
        elif links != 1:
            raise OSError('数据库存在多个文件名且正式路径尚未核实，请先从原资料目录登记')
        else:
            db.execute('INSERT OR REPLACE INTO names VALUES(?,?)',(key,str(path)))
        _names[root,key] = path
    return path


def database_argument(database, uri=False):
    if not isinstance(database,(str,bytes,os.PathLike)):
        return database
    name = os.fsdecode(database)
    if not name or name == ':memory:':
        return database
    if uri and name.startswith('file:'):
        value = urlsplit(name)
        from urllib.parse import parse_qs
        mode = parse_qs(value.query).get('mode',['rwc'])[0]
        if mode == 'memory' or value.path == ':memory:':
            return database
        if value.netloc not in ('','localhost'):
            raise OSError('该数据库需通过唯一写服务打开')
        path = canonical(url2pathname(value.path),create=mode=='rwc')
        return path.as_uri() + (('?' + value.query) if value.query else '')
    return str(canonical(name,create=True))

