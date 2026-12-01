"""Classify backpressure while keeping platform acceptance separate."""
from datetime import timedelta

from sqlite_write import CommitBusy, is_busy


WAIT_CODES = frozenset({
    'BUSY', 'RESOURCE_WAIT', 'WAIT_BINDING_LOCK', 'WAIT_WRITE_LOCK', 'CLOSING',
    'CONNECTION_NOT_ESTABLISHED', 'CONNECTION_NEEDS_REVIEW', 'IDENTITY_RESPONSE_TIMEOUT',
    'TASK_PENDING', 'BROWSER_DISCONNECTED', 'SERVICE_BUSY', 'ADOPTION_BUSY', 'WAIT_ANALYSIS_LOCK',
})


class Wait(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def code(error):
    from catalog_write_lock import FileLockBusy
    if is_busy(error) or isinstance(error, (CommitBusy, FileLockBusy)) or isinstance(error.__cause__, FileLockBusy):
        return 'WAIT_WRITE_LOCK'
    return getattr(error, 'code', None)


def temporary(error, message=''):
    kind = code(error) if not isinstance(error, str) else error
    detail = (message or str(error)).lower()
    if kind == 'CONNECTION_NOT_ESTABLISHED' and any(term in detail for term in (
        'permission denied', 'access denied', 'user rejected', '拒绝', '权限被禁用',
    )):
        return False
    return kind in WAIT_CODES


def retry_at(now, previous):
    seconds = min(120, 5 * 2 ** min(previous, 5))
    return (now + timedelta(seconds=seconds)).isoformat()
