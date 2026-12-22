"""Short cross-process OS handle locks."""
import errno
import os
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from runtime_support import checkpoint


class FileLockBusy(TimeoutError):
    """The requested lock stayed busy until the wait expired."""


@contextmanager
def lock_file(path, cancel=None, *, timeout=5, on_wait=None, interval=.05):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        deadline = time.monotonic()+timeout
        while True:
            checkpoint(cancel); handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise FileLockBusy('同库写入仍在排队') from exc
                if on_wait is not None:
                    on_wait()
                    on_wait = None
                time.sleep(interval)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def acquire(folder, warehouse, cancel=None, timeout=5):
    import warehouse_catalog
    if warehouse not in warehouse_catalog.WAREHOUSES:
        raise ValueError('未知仓库')
    path = Path(folder)/'warehouse_catalogs'/('.'+warehouse+'.write-lock')
    with ExitStack() as locks:
        try:
            locks.enter_context(lock_file(path, cancel, timeout=timeout))
        except FileLockBusy as exc:
            raise ValueError(warehouse+'资料正在由其他窗口保存，请稍后重试') from exc
        yield
