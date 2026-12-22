"""Bounded waits for one file operation. Never replays a switch or closes a handle owned by another process."""
import ctypes
import errno
import os
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from migration_paths import io_path
from runtime_support import checkpoint

DELAYS = (.25, .5, 1, 2)
MAX_WAIT = 12
_scope = ContextVar('relocation_access', default=None)
_sqlite_ranges = ContextVar('relocation_sqlite_ranges', default={})
PENDING_BYTE = 1 << 30
LOCK_BYTES = 512


@contextmanager
def session(notify, cancel=None):
    state = dict(notify=notify, cancel=cancel, retries=0, waited=0., recovered=0)
    token = _scope.set(state)
    try:
        yield state
    finally:
        _scope.reset(token)


def counters():
    current = _scope.get()
    return {k: current[k] for k in ('retries', 'waited', 'recovered')} if current else {}


def plain(path):
    return str(path).removeprefix('\\\\?\\')


def _windows_error(path, access, flags=0):
    from ctypes import wintypes as w
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    h = k.CreateFileW(str(io_path(path)), access, 7, None, 3, flags, None)
    if h == ctypes.c_void_p(-1).value:
        return ctypes.get_last_error()
    k.CloseHandle(h)
    return 0


def _owners(path):
    """Read Restart Manager's list for this resource. No shutdown or restart calls."""
    from ctypes import wintypes as w
    class Process(ctypes.Structure):
        _fields_ = [('pid', w.DWORD), ('created', w.FILETIME)]
    class App(ctypes.Structure):
        _fields_ = [('process', Process), ('app', w.WCHAR * 256), ('service', w.WCHAR * 64),
                    ('type', w.DWORD), ('status', w.DWORD), ('session', w.DWORD), ('restart', w.BOOL)]
    rm = ctypes.WinDLL('rstrtmgr')
    handle = w.DWORD()
    if rm.RmStartSession(ctypes.byref(handle), 0, ctypes.create_unicode_buffer(33)):
        return []
    try:
        files = (w.LPCWSTR * 1)(str(io_path(path)))
        if rm.RmRegisterResources(handle, 1, files, 0, None, 0, None):
            return []
        needed = w.UINT()
        count = w.UINT()
        reason = w.DWORD()
        ref = ctypes.byref
        if rm.RmGetList(handle, ref(needed), ref(count), None, ref(reason)) != 234 or not 0 < needed.value <= 256:
            return []
        apps = (App * needed.value)()
        count.value = needed.value
        if rm.RmGetList(handle, ref(needed), ref(count), apps, ref(reason)):
            return []
        return [f'{i.app or "程序"}（进程 {i.process.pid}）' for i in apps[:count.value] if i.process.pid][:5]
    finally:
        rm.RmEndSession(handle)


def _problem(action, path, exc, attempts):
    code = getattr(exc, 'winerror', None)
    owners = []
    if os.name == 'nt':
        try:
            # CRT may map both sharing violations and access denial to errno 13.
            if not code and exc.errno == errno.EACCES:
                raw = _windows_error(path, 0x80000000)
                if raw in (2, 3) and action.startswith('写入'):
                    # FILE_ADD_FILE on the containing directory distinguishes
                    # a denied create from an ambiguous CRT errno 13.
                    raw = _windows_error(Path(path).parent, 0x2, 0x02000000)
                if raw in (5, 32, 33):
                    code = raw
            if code in (32, 33) or (not code and exc.errno == errno.EACCES):
                owners = _owners(path)
        except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
            pass  # Diagnosis is optional. Do not replace the original failure.
    if code in (32, 33):
        reason = '文件或目录仍被占用'
        advice = '请保存工作并正常关闭占用程序后重试。'
    elif code == 5:
        reason = 'Windows 拒绝访问'
        advice = '请检查该位置的访问权限后重试。'
        if action == '写入恢复归档':
            advice = '请恢复该目录的写入权限后继续归档，新位置保持启用。'
        elif action in ('写入搬迁临时目录','写入恢复归档所在目录','建立搬迁临时目录'):
            advice = '请核对上级目录的写入权限，或选择其他有权限的空目录。'
    else:
        reason = '访问受限，可能有文件占用或权限限制'
        advice = '请检查占用和访问权限后重试。'
    if owners:
        advice = '系统报告正在使用此文件的程序有 ' + '、'.join(owners) + '。' + advice
    native = f'Windows 错误 {code}' if code else f'Errno {exc.errno}'
    where = plain(path)
    shown = where
    if action == '写入恢复归档':
        shown = plain(Path(path).parent)
    elif action in ('建立搬迁临时目录','写入搬迁临时目录','写入恢复归档所在目录','更名搬迁临时目录'):
        check = next((p for p in (Path(path), *Path(path).parents) if p.name.startswith('.relocation-check-')), None)
        if check is not None:
            shown = plain(check.parent)
    retry = f'，已重试 {attempts} 次' if attempts else ''
    error = ValueError(f'{action}失败，{reason}（{native}{retry}）。\n{shown}\n{advice}')
    error.access = dict(action=action, path=where, windows_error=code, errno=exc.errno,
                        attempts=attempts, processes=owners)
    return error


def attempt(action, path, call):
    """Use on single, provably retryable reads, exclusive creates or exact local operations only."""
    scope = _scope.get()
    for index in range(len(DELAYS)+1):
        if scope:
            checkpoint(scope['cancel'])
        try:
            result = call()
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EBUSY, errno.EPERM) and getattr(exc, 'winerror', None) not in (5, 32, 33):
                raise
            if not scope or index == len(DELAYS) or scope['waited'] + DELAYS[index] > MAX_WAIT:
                raise _problem(action, path, exc, index) from exc
            delay = DELAYS[index]
            scope['notify'](f'{action}暂时受限，{delay:g} 秒后自动重试 {index+1}/{len(DELAYS)} · {Path(path).name}')
            scope['retries'] += 1
            scope['waited'] += delay
            token = scope['cancel']
            if hasattr(token, 'wait'):
                token.wait(delay)
            else:
                time.sleep(delay)
        else:
            if index:
                scope['recovered'] += 1
            return result


@contextmanager
def sqlite_lock_bytes(file):
    """Keep the *actual* bytes covered by our own Windows SQLite write guard.

    Rollback-mode BEGIN EXCLUSIVE locks [1 GiB, 1 GiB + 512) even against a
    second handle in this process. Read that exact interval before entering
    the guard and re-read it after closing the connection, before any rename.
    A further unrestricted full-file hash is required after the source rename.
    Never synthesize zeros, unlock another writer, or reuse bytes across runs.
    """
    file=Path(file)
    if os.name!='nt' or file.stat().st_size<=PENDING_BYTE:
        yield
        return
    def capture():
        with file.open('rb', buffering=0) as stream:
            stream.seek(PENDING_BYTE)
            data=stream.read(LOCK_BYTES)
        if len(data)!=LOCK_BYTES:
            raise ValueError('资料库锁区长度异常，未切换 '+plain(file))
        return data
    saved=attempt('核对数据库锁区',file,capture)
    token=_sqlite_ranges.set({**_sqlite_ranges.get(),file:saved})
    try:
        yield
    finally:
        _sqlite_ranges.reset(token)
    if attempt('复核数据库锁区',file,capture)!=saved:
        raise ValueError('数据库锁区在复制期间发生变化，未切换 '+plain(file))


def reading(path, action='读取资料文件'):
    path=Path(path)
    # Avoid buffered read-ahead into the interval owned by this guard.
    if path in _sqlite_ranges.get():
        return attempt(action,path,lambda:path.open('rb',buffering=0))
    return attempt(action, path, lambda: path.open('rb'))


def block(stream, size):
    """A byte-range lock can also fail after open. Re-read from the exact offset."""
    start = stream.tell()
    ranges=_sqlite_ranges.get()
    saved=ranges.get(Path(stream.name)) if ranges else None
    def read():
        if stream.tell() != start:
            stream.seek(start)
        if saved and start < PENDING_BYTE + LOCK_BYTES and start+size > PENDING_BYTE:
            left=max(start,PENDING_BYTE)
            right=min(start+size,PENDING_BYTE+LOCK_BYTES)
            prefix=stream.read(left-start)
            if len(prefix)!=left-start:raise ValueError('读取期间原资料库缩短，未切换')
            stream.seek(right)
            return prefix + saved[left-PENDING_BYTE:right-PENDING_BYTE] + stream.read(start+size-right)
        return stream.read(size)
    return attempt('读取资料内容', stream.name, read)


def preflight_read(path):
    def read():
        with path.open('rb') as stream:
            stream.read(1)
    attempt('读取原资料', path, read)


def _probe_file(path, action):
    # Exclusive creation at the exact inheritance level used by the real operation.
    payload = uuid.uuid4().bytes
    with attempt(action, path, lambda: path.open('xb')) as f:
        stamp = path.stat(follow_symlinks=False)
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    with reading(path, action) as f:
        if f.read(len(payload)+1) != payload:
            raise ValueError(f'{action}校验不符，已保留测试文件 {plain(path)}')
    def remove():
        if not os.path.samestat(stamp, path.stat(follow_symlinks=False)) or path.is_symlink():
            raise ValueError(f'校验文件已变化，未清理 {plain(path)}')
        path.unlink()
    attempt('清理测试文件', path, remove)


def rename_permission(folder, action):
    def permission():
        code = _windows_error(folder, 0x10000, 0x02000000)
        if code:
            raise ctypes.WinError(code)
    attempt(action, folder, permission)


def probe_destination(target):
    parent = io_path(target.parent)
    name = '.relocation-check-' + uuid.uuid4().hex
    folder = parent / name
    renamed = parent / (name + '-verified')
    if target.exists() and os.name == 'nt':
        rename_permission(target, '核对新位置空目录的更名权限')
    attempt('建立搬迁临时目录', folder, folder.mkdir)
    stamp = folder.stat(follow_symlinks=False)
    try:
        _probe_file(folder / 'data.tmp', '写入搬迁临时目录')
        attempt('更名搬迁临时目录', folder, lambda: folder.rename(renamed))
        folder = renamed
    finally:
        if not os.path.samestat(stamp, folder.stat(follow_symlinks=False)) or folder.is_junction() or folder.is_symlink():
            raise ValueError(f'校验目录已变化，未清理 {plain(folder)}')
        if not any(folder.iterdir()):
            attempt('清理测试目录', folder, folder.rmdir)
    _probe_file(parent / (name+'.zip.partial'), '写入恢复归档所在目录')
