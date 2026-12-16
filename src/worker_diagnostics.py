"""Preserve exceptions from headless multiprocessing workers."""
import os
from pathlib import Path
import sys


class WorkerStderr:
    def __init__(self, prefix=None):
        self.prefix = prefix
        self.stream = None

    def write(self, text):
        if not text:
            return 0
        try:
            if self.stream is None:
                prefix = self.prefix
                if prefix is None:
                    from data_location import hint
                    data = hint()
                    prefix = data.parent / ('.' + data.name + '.diagnostics') / 'worker-errors' / 'spawn'
                path = Path(f'{prefix}-{os.getpid()}.log')
                path.parent.mkdir(parents=True, exist_ok=True)
                self.stream = path.open('a', encoding='utf-8', errors='backslashreplace', buffering=1)
            self.stream.write(text)
        except (OSError, ValueError, MemoryError):
            # An exhausted process must still exit with its original error.
            pass
        return len(text)

    def flush(self):
        if self.stream is not None:
            try:
                self.stream.flush()
            except (OSError, ValueError, MemoryError):
                pass


def _owner_exited(pid, handle):
    """Test the *original* Windows process handle before assuming a lost parent."""
    import _winapi
    owned = handle is None
    if owned:
        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        except OSError as exc:
            # ERROR_INVALID_PARAMETER is the result for a non-existent PID.
            # Denied access is not proof that the original process exited.
            return exc.winerror == 87
    try:
        return _winapi.WaitForSingleObject(handle, 250) == _winapi.WAIT_OBJECT_0
    except OSError:
        return False
    finally:
        if owned:
            _winapi.CloseHandle(handle)


def interrupted_spawn(exc):
    """Only recognize broken parent IPC before multiprocessing started the target."""
    if sys.platform != 'win32' or not isinstance(exc, (EOFError, OSError)):
        return False
    if isinstance(exc, OSError) and getattr(exc, 'winerror', None) not in (5, 6, 87, 109, 232, 233):
        return False
    tb = exc.__traceback__
    spawn = None
    while tb is not None:
        frame = tb.tb_frame
        module = frame.f_globals.get('__name__')
        name = frame.f_code.co_name
        if module == 'multiprocessing.spawn' and name == 'spawn_main':
            spawn = frame.f_locals
        if module == 'multiprocessing.process' and name == '_bootstrap':
            return False
        tb = tb.tb_next
    if not spawn:
        return False
    # A business, import or file error during unpickling must remain visible.
    if (module, name) not in (('multiprocessing.spawn', 'spawn_main'),
                               ('multiprocessing.spawn', '_main'),
                               ('multiprocessing.reduction', 'duplicate'),
                               ('multiprocessing.reduction', 'detach'),
                               ('multiprocessing.connection', 'rebuild_pipe_connection')):
        return False
    pid = spawn.get('parent_pid')
    if not isinstance(pid, int) or pid <= 0 or pid != os.getppid():
        return False
    return _owner_exited(pid, spawn.get('source_process'))


def prepare_pool_worker(prefix=None):
    """An idle Windows executor child cannot rely on EOF of its shared job queue."""
    ensure_stderr(prefix)
    if os.name != 'nt':
        return
    from multiprocessing import parent_process
    from threading import Thread
    parent = parent_process()
    if parent is None:
        return

    def watch_owner():
        # The multiprocessing sentinel refers to the original process object,
        # so a reused PID or an independently restarted desktop is irrelevant.
        parent.join()
        if not parent.is_alive():
            os._exit(1)

    # Only for disposable read/compute workers. Commits and platform activity
    # belong to the desktop, never these children.
    Thread(target=watch_owner, name='pool-owner', daemon=True).start()


def ensure_stderr(prefix=None):
    if sys.stderr is None or (prefix is not None and isinstance(sys.stderr, WorkerStderr) and sys.stderr.stream is None):
        sys.stderr = WorkerStderr(prefix)
