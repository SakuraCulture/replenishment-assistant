"""Session-only proof of a fully checked stored lifecycle document.

The transaction still reads the complete current SQLite row and hashes every
byte. Only identical, already verified content can reuse a compact projection.
Proofs are process-authenticated; edited, serialized-to-another-process, absent,
or stale proofs simply fall back to the original full decoder. Nothing is
persisted to lifecycle payloads, schemas, files or database caches.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib,hmac,secrets
import snapshot_json as codec
from order_keys import warehouse_revision

_KEY=secrets.token_bytes(32)
_scope = ContextVar('finance_upstream', default=None)


@contextmanager
def payment_item(db, enabled):
    """A single order can be read twice: origin matching and payment preview."""
    if not enabled or not db.in_transaction:
        yield
        return
    token = _scope.set((db, {}))
    try:
        yield
    finally:
        _scope.reset(token)


def payment_upstream(db, head, proofs, verified):
    capture = _scope.get()
    if capture is None or verified is not None or db is not capture[0] or not db.in_transaction:
        return proofs, verified
    state = capture[1]
    key = warehouse_revision(head)
    if 'key' not in state:
        state.update(key=key, proofs=proofs if proofs is not None else {})
        return state['proofs'], None
    if state['key'] != key:
        return proofs, verified
    # Only return/operations have no external projection or platform-state rule.
    # current() still looks up the effective DB row and validates its entire
    # payload, version, order, warehouse and in-process MAC on each use.
    memo = {stage: doc for stage, doc in state['proofs'].items() if stage in ('return','operations')}
    return proofs, memo or None


def identity(head,stage):
    return [*warehouse_revision(head), stage]


def _mac(value):
    return hmac.new(_KEY,codec.dumps(value).encode('utf-8'),hashlib.sha256).hexdigest()


def make(head,stage,row,document):
    """Called only after the normal full decode/schema/fingerprint check."""
    try:
        version,saved,digest,raw=row; p=document['payload']
        if not isinstance(raw,str) or not isinstance(p.get('rows'),list):return None
        rows=[]
        for r in p['rows']:
            if type(r) is not dict:return None
            rows.append({k:r[k] for k in ('sku','name','base_quantity') if k in r})
        value={'schema':p['schema'],'rows':rows}
        if 'pending' in p:value['pending']=p['pending']
        if 'basis' in p:
            if type(p['basis']) is not dict:return None
            value['basis']={k:p['basis'][k] for k in ('dependencies',) if k in p['basis']}
        signed=[identity(head,stage),version,saved,digest,hashlib.sha256(raw.encode('utf-8')).hexdigest(),codec.dumps(value)]
        return {'value':signed,'mac':_mac(signed)}
    except (KeyError,TypeError,ValueError):
        return None  # An unsupported shape must use the original decoder.


def reuse(head,stage,row,proof):
    if row is None or type(proof) is not dict:return None
    try:
        value=proof['value']; signature=proof['mac']
        if type(value) is not list or len(value)!=6 or not isinstance(signature,str):return None
        if not hmac.compare_digest(signature,_mac(value)):return None
        version,saved,digest,raw=row
        if value[:4]!=[identity(head,stage),version,saved,digest] or not isinstance(raw,str):return None
        if value[4]!=hashlib.sha256(raw.encode('utf-8')).hexdigest():return None
        from io_stages import trace
        trace('已验证同版上游凭据', document=stage, bytes=len(raw))
        return {'version':version,'saved':saved,'digest':digest,'payload':codec.loads(value[5])}
    except (KeyError,TypeError,ValueError):
        return None
