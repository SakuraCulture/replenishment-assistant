"""At most two per-store encoding lanes. Only the caller owns SQLite writes."""
from io_stages import timed
import hashlib
import multiprocessing as mp
from multiprocessing.synchronize import Event
import os
import time

from adaptive_resources import MIB
from encoding_store import Blocks, BUFFER, Store
from io_stages import stage, trace
from runtime_support import Cancelled, checkpoint
import storage_chunks as chunks
from work_transfer import receive_tree, send_tree


@timed
def encode_store(work, store, progress, source=None, cancel=None):
    import warehouse_execution as execution
    from archive_orders import warehouse
    from normal_orders import fingerprint_owned
    from work_repository import Conflict

    record, digest, prepare_parent, selected, focus_revision, ordinal = work
    result = record['result']
    links = getattr(store, 'signing_links', None)
    inherited = links.inherit(result) if links is not None and source is None else None
    def encode(value, binding=None):
        checkpoint(cancel)
        if source is not None:
            return source.prepare(value, progress, binding)
        return chunks.prepare(value, progress=progress, binding=binding, store=store, inherited=inherited)
    with stage('按门店编码归档快照'):
        parent = encode(record, digest) if prepare_parent else None
        if parent is not None:
            actual = chunks.business_digest(parent, ('result',), focus_revision)
            if (actual or fingerprint_owned(result, record.get('new_focus'))) != digest:
                raise Conflict('签发准备期间门店内容发生变化，请重新核对')
        partitions = {w: [] for w in selected}
        for row in result['rows']:
            actual = warehouse(row)
            if actual in partitions:
                partitions[actual].append(row)
        children = {}
        for wh, rows in partitions.items():
            checkpoint(cancel)
            projected = execution.project(record, wh, rows=rows)
            if source is not None:
                source.check_projection(result['rows'], rows, wh)
            encoded = encode(projected)
            encoded.binding = (chunks.business_digest(encoded, ('result',), focus_revision)
                               or execution._digest(projected))
            children[wh] = encoded
    trace('门店编码完成', ordinal=ordinal)
    return parent, children


def _descriptor(prepared):
    if prepared is not None:
        return (prepared.tree, prepared.digest, prepared.size, prepared.binding, tuple(prepared.chunks))


def _serve(pipe, database, cancel):
    try:
        while pipe.recv() == 'encode':
            try:
                work, _ = receive_tree(pipe, cancel)
                def progress(_):
                    checkpoint(cancel)
                with Store(database, progress, cache_bytes=0) as spool:
                    parent, children = encode_store(work, spool, progress, cancel=cancel)
                    identities = (_descriptor(parent), {w: _descriptor(p) for w, p in children.items()})
                    keys = dict.fromkeys(k for p in (parent, *children.values()) if p is not None for k in p.chunks)
                    packed = [(key, spool.index[key][0], *spool.index[key][2:]) for key in keys]
                    pipe.send(('ready', work[-1], identities, packed))
                    for key in keys:
                        for part in spool.read(key, use_cache=False):
                            checkpoint(cancel)
                            pipe.send_bytes(part)
                work = parent = children = None
            except Exception as exc:
                pipe.send(('error', type(exc).__name__, str(exc)))
    except (EOFError, OSError, Cancelled):
        pass
    finally:
        pipe.close()


class Lane:
    def __init__(self, database, store, cancel, progress):
        self.database, self.store, self.cancel, self.progress = database, store, cancel, progress
        self.context = mp.get_context('spawn')
        self.process = self.pipe = None
        self.allowed = os.environ.get('REPLENISHMENT_SIGNING_ENCODERS') != '1' and not mp.current_process().daemon
        self.reported = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def fits(self, size):
        if not self.allowed or not size:
            return False
        self.store.resources.refresh(force=True)
        headroom = self.store.resources.headroom
        # Reserve for both live store inputs, transient JSON/Python objects and
        # the helper's baseline. The regular bounded encoder still samples
        # memory and sheds caches if pressure increases inside a store.
        return self.store.resources.mode == 'ample' and headroom is not None and headroom >= max(768*MIB, size*16)

    def send(self, work):
        checkpoint(self.cancel)
        if self.process is None:
            self.pipe, peer = self.context.Pipe()
            cancel = self.cancel if isinstance(self.cancel, Event) else self.context.Event()
            self.process = self.context.Process(target=_serve, args=(peer, self.database, cancel), name='SigningEncoder')
            try:
                self.process.start()
            except (OSError, MemoryError):
                self.pipe.close()
                self.pipe = self.process = None
                self.allowed = False
                return False
            finally:
                peer.close()
        if not self.reported:
            self.progress('锁前编码已启用 2 路，归档只由一个进程提交')
            self.reported = True
        trace('派发第二路门店编码', ordinal=work[-1], worker_pid=self.process.pid, at=time.time())
        self.pipe.send('encode')
        send_tree(self.pipe, work, self.cancel)
        return True

    def receive(self, ordinal):
        while not self.pipe.poll(.05):
            checkpoint(self.cancel)
            if not self.process.is_alive():
                raise RuntimeError('第二路门店编码异常退出，尚未提交')
        kind, *result = self.pipe.recv()
        if kind == 'error':
            error, reason = result
            if error == 'Cancelled':
                raise Cancelled(reason)
            if error == 'MemoryError':
                raise MemoryError(reason)
            raise ValueError(f'第二路门店编码未完成（{error}）：{reason}')
        returned, (parent, children), packed = result
        if kind != 'ready' or returned != ordinal:
            raise ValueError('门店编码回执身份不一致，未提交')
        with stage('合并第二路编码内容'):
            self.store.ingest(self.pipe, packed, self.cancel)
        trace('接收第二路门店编码', ordinal=ordinal, at=time.time())
        return self._prepared(parent), {w: self._prepared(p) for w, p in children.items()}

    def _prepared(self, descriptor):
        if descriptor is None:
            return None
        tree, digest, size, binding, keys = descriptor
        blocks = Blocks(self.store)
        blocks.keys.update(dict.fromkeys(keys))
        return chunks.Prepared(tree, digest, size, blocks, binding)

    def close(self):
        if self.process is not None:
            self.pipe.close()
            self.process.join(.4)
            if self.process.is_alive():
                # This helper only owns its private spool, before any business lock.
                self.process.terminate()
                self.process.join()
            self.process.close()
            self.process = self.pipe = None


def encoded_size(pack, store_code):
    try:
        node = chunks.node_at(pack.tree, ('results', store_code))
    except KeyError:
        return None
    def size(node):
        kind, *detail = node
        if kind == 'ref':
            return detail[-1]
        if kind == 'dict':
            return sum(size(child) for _, child in detail[0])
        return sum(size(child) for child in detail[0])
    return size(node) if node is not None else None
