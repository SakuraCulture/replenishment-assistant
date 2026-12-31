"""Within one payment-preview operation remember verification, not payment data."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
from pathlib import Path
from order_keys import warehouse_revision
from io_stages import trace

_active = ContextVar('verified_payment_rows', default=None)


@contextmanager
def scope(path):
    from fulfillment_io_policy import current
    if not path or not current(path).purchases:
        yield
        return
    token = _active.set({})
    try:
        yield
    finally:
        _active.reset(token)


def payment(db, head, row, decode):
    proofs = _active.get()
    if proofs is None or not row or not isinstance(row[3], str):
        return decode(row)
    # Only cache a successful schema + fingerprint check. Every read still
    # selects the live, authorized version. Projections may subsequently
    # change, even if the bytes in lifecycle_versions haven't changed.
    filename = next((x[2] for x in db.execute('PRAGMA database_list') if x[1]=='main'), '')
    if not filename:
        return decode(row)
    try:
        p = Path(filename)
        st = p.stat()
    except OSError:
        return decode(row)
    version, saved, digest, raw = row
    identity = (filename, st.st_dev, st.st_ino, *warehouse_revision(head), 'payment')
    witness = (version, saved, digest, hashlib.sha256(raw.encode('utf-8')).digest())
    if proofs.get(identity) == witness:
        from work_repository import loads
        trace('同一预览批次已验实付原文复核')
        return {'version':version, 'saved':saved, 'digest':digest, 'payload':loads(raw)}
    document = decode(row)
    if document and len(proofs) < 256:
        proofs[identity] = witness
    return document
