"""Optional, process-local acquisition counters. No network, database or thread.

The diagnostics owner may create a dedicated trace directory for a measurement
window. Absence of a trace is never interpreted as a zero count. Business
behavior is independent of the recorder.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time

_lock = threading.Lock()
_sequence = 0
_errors = 0


def record(stage, *, size=0, rows=0, root=None, ref='', use='', count=1):
    global _sequence, _errors
    try:
        if root is None:
            import data_location
            root = data_location.root()
        folder = Path(root).parent / '.settings.diagnostics' / 'preparation'
        if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
            return
        with _lock:
            _sequence += 1
            msg = dict(ns=time.perf_counter_ns(), pid=os.getpid(), seq=_sequence,
                       lost=_errors, stage=stage, count=count, rows=rows,
                       size=size, use=use, version=ref[:24])
            with (folder / f'read-{os.getpid()}.jsonl').open('a', encoding='utf8') as f:
                f.write(json.dumps(msg, separators=(',', ':')) + '\n')
    except Exception:
        _errors += 1
