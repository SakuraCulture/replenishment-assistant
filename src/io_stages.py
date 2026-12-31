"""Measured I/O stages. Progress never estimates a completion percentage."""
import hashlib,itertools,json,os,threading,time,zlib
from functools import wraps
from contextlib import contextmanager
from pathlib import Path
from export_progress import RowProgress


_sequence = itertools.count()
_stream = threading.local()


def trace(name, **values):
    """Opt-in timings. Never capture arguments, paths or business line values."""
    target = os.environ.get('REPLENISHMENT_IO_TRACE')
    if not target:
        return
    try:
        pid = os.getpid()
        end = time.perf_counter_ns()
        record = dict(stage=name, end_ns=end, wall_ns=time.time_ns(), pid=pid,
                      tid=threading.get_native_id(), seq=next(_sequence), **values)
        if 'seconds' in values:
            record['begin_ns'] = end - round(values['seconds'] * 1e9)
        key = target, pid
        if getattr(_stream, 'key', None) != key:
            folder = Path(target)
            folder.mkdir(parents=True, exist_ok=True)
            _stream.path = folder / f'{pid}.jsonl'
            _stream.key = key
        with _stream.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False)+'\n')
    except (ValueError, TypeError, OSError):
        pass


def timed(func):
    """Use the original callable when detailed observation is off."""
    if not os.environ.get('REPLENISHMENT_IO_TRACE'):
        return func
    name = func.__module__+'.'+func.__qualname__

    @wraps(func)
    def measured(*args, **kwargs):
        start = time.perf_counter()
        ok = False
        try:
            result = func(*args, **kwargs)
            ok = True
            return result
        finally:
            trace(name, seconds=time.perf_counter()-start, ok=ok)
    return measured


@contextmanager
def stage(name,progress=lambda _:None):
    progress(name+'…');start=time.perf_counter();ok=False
    try:
        yield
        ok=True
    finally:
        trace(name, seconds=time.perf_counter()-start, ok=ok)


def digest(raw,progress=lambda _:None):
    with stage('校验完整快照',progress):
        h=hashlib.sha256();total=len(raw)
        for offset in range(0,total,4*1024*1024):
            end=min(offset+4*1024*1024,total);h.update(memoryview(raw)[offset:end])
            progress(RowProgress(f'校验快照：{end/2**20:.1f} / {total/2**20:.1f} MB',end,total))
        return h.hexdigest()


def compress(raw,progress=lambda _:None):
    with stage('压缩完整快照',progress):
        encoder=zlib.compressobj();parts=[];total=len(raw)
        for offset in range(0,total,4*1024*1024):
            end=min(offset+4*1024*1024,total);parts.append(encoder.compress(memoryview(raw)[offset:end]))
            progress(RowProgress(f'压缩快照：{end/2**20:.1f} / {total/2**20:.1f} MB',end,total))
        parts.append(encoder.flush());return b''.join(parts)
