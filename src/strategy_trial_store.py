"""Content-addressed read models for operating strategies. Never use these as formal results."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import RLock, Lock
from time import time
from uuid import uuid4
import json
import os
import shutil
import zlib

from version_info import MODEL_VERSION, BUILD

FORMAT = 'strategy-trial-5'
MODEL = (FORMAT, MODEL_VERSION, BUILD.get('source_commit'), BUILD.get('build_id'))
LOCK = RLock()
ACTIVE = set()
KINDS = ('inventory', 'auto', 'scenario', 'job', 'view', 'edition', 'choice', 'blocks', 'fetch')
MAX = 128 * 1024**2
RESERVE = 1024**3


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False, default=str).encode()


def signature(*values):
    return sha256(packed(values)).hexdigest()


def folder(repo):
    return Path(repo.path).parent/'strategy-trials'


def location(home, kind, key):
    if kind not in KINDS or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        raise ValueError('测算标识不完整')
    return Path(home)/kind/(key+'.trial')


def unpack(raw, kind, key):
    if len(raw) < 33 or len(raw) > MAX or sha256(raw[32:]).digest() != raw[:32]:
        raise ValueError('测算文件校验未通过')
    stream = zlib.decompressobj()
    data = stream.decompress(raw[32:], MAX)
    if not stream.eof or stream.unused_data:
        raise ValueError('测算文件不完整')
    fmt, saved_kind, saved_key, body = json.loads(data)
    if fmt != FORMAT or (saved_kind, saved_key) != (kind, key):
        raise ValueError('测算文件与原依据不符')
    return body


def read(home, kind, key):
    if home is None:
        return None
    path = location(home, kind, key)
    try:
        if path.stat().st_size > MAX:
            return None
        return unpack(path.read_bytes(), kind, key)
    except (OSError, ValueError, TypeError, zlib.error, RecursionError):
        return None


def verified_bytes(home,kind,key):
    """Hash the actual compressed body before accepting a dependent result."""
    path = location(home,kind,key)
    if path.stat().st_size>MAX:
        raise ValueError('测算文件异常')
    raw=path.read_bytes()
    if len(raw)<33 or sha256(memoryview(raw)[32:]).digest()!=raw[:32]:
        raise ValueError('单店回执校验失败')
    return raw[:32]


def verified_comparison(home, key):
    doc=read(home,'scenario',key)
    if doc:
        try:
            proof=[verified_bytes(home,'auto',doc[s]).hex() for s in ('base','future')]
            if proof==doc['dependencies'] and doc['scope']==key:
                return doc
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return None


def save(home, kind, key, value):
    path = location(home, kind, key)
    raw = packed((FORMAT, kind, key, value))
    if len(raw) > MAX:
        raise ValueError('单店测算依据过大，请缩小测算范围')
    body = zlib.compress(raw, 2)
    if shutil.disk_usage(Path(home).parent).free < RESERVE + len(body):
        raise OSError('测算资料所在磁盘可用空间不足 1 GiB')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.resolve() != path.parent.absolute() or path.is_symlink():
        raise OSError('测算目录异常，请核对资料位置')
    temp = path.with_suffix('.'+uuid4().hex+'.pending')
    with temp.open('xb') as handle:
        handle.write(sha256(body).digest())
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def record(home, job_id):
    info = read(home, 'job', signature(job_id))
    return info if isinstance(info, dict) and info.get('job') == job_id else {}


def remember(home, job_id, generation, **values):
    key = signature(job_id)
    with LOCK:
        old = record(home, job_id)
        if old.get('generation') not in (None, generation) and not values.pop('starting', False):
            return
        values.pop('starting', None)
        state = dict(old if old.get('generation') == generation else {}, job=job_id, generation=generation,
                     updated=time(), **values)
        save(home, 'job', key, state)


def prune(home, drafts, *, now=None, limit=None):
    """Only validated, unreferenced, inactive trial files may be evicted. No draft or original files."""
    now = time() if now is None else now
    result = dict(removed=0, bytes=0, retained=0)
    home = Path(home)
    if not home.exists() or home.name != 'strategy-trials' or home.resolve() != home.absolute():
        return result
    with LOCK:
        if ACTIVE:
            return result
        free = shutil.disk_usage(home).free
        target = max(32*1024**2, min(2*1024**3, free//12)) if limit is None else limit
        pins = set()
        for path in (home/'job').glob('*.trial'):
            try:
                info = read(home, 'job', path.stem)
                if not isinstance(info, dict) or 'job' not in info:
                    return result
                if info['job'] in drafts or info.get('state') in ('running','pausing','paused'):
                    pins.add(signature(info['job']))
                    pins.update(info.get('pins', ()))
            except (OSError, ValueError, TypeError):
                return result
        candidates = []
        total = 0
        for kind in ('auto','inventory','scenario','view','blocks'):
            for path in (home/kind).glob('*.trial'):
                if path.is_symlink() or path.resolve() != path.absolute():
                    return result
                st = path.stat()
                total += st.st_size
                if path.stem in pins or now - st.st_mtime < 86400:
                    result['retained'] += 1
                else:
                    candidates.append((st.st_mtime_ns, path, st.st_size))
        for mtime, path, size in sorted(candidates):
            if total <= target and now - mtime/1e9 < 30*86400:
                break
            if (path.stat().st_mtime_ns != mtime or path.stat().st_size != size
                    or read(home, path.parent.name, path.stem) is None):
                break
            path.unlink()
            total -= size
            result['removed'] += 1
            result['bytes'] += size
    return result


CLEANING = Lock()
NEXT_CHECK = {}


def idle_maintenance(repo):
    """Consider only this workbench's simulation files. One nonblocking check per day."""
    from PySide6.QtCore import QThreadPool
    from strategy_job import drafts
    home=folder(repo)
    if not home.is_dir() or NEXT_CHECK.get(home,0)>time() or not CLEANING.acquire(blocking=False):
        return
    def run():
        try:
            # A detached calculation and an unsaved draft outrank maintenance.
            if ACTIVE:
                return
            protected={r[0] for r in drafts(repo)}
            prune(home,protected)
            NEXT_CHECK[home]=time()+86400
        except Exception:
            import logging
            logging.getLogger(__name__).exception('策略试算缓存保持，等待下次核对')
        finally:
            CLEANING.release()
    if not QThreadPool.globalInstance().tryStart(run):
        CLEANING.release()


DECIMAL_FIELDS = ('available','transit','month','position','price','sale','step','box')


def restore_facts(items):
    for fact in items.values():
        for field in DECIMAL_FIELDS:
            if isinstance(fact.get(field), str):
                fact[field] = Decimal(fact[field])
    return items
