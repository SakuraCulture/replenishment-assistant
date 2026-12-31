"""Borrow exact, committed input and result blocks into one signing spool.

No database schema or snapshot format change. Provenance is only an optimization:
the complete version-2 work draft, store and warehouse documents remain readable
after the source run is gone. The final writer checks all borrowed bytes again.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import zlib

from draft_spool import result_source
from io_stages import trace, timed
from runtime_support import checkpoint
import scheduled_snapshots as scheduled
import storage_chunks as chunks
import work_repository as wr


def origin(values, code):
    while True:
        values = result_source(values)
        if type(values) is scheduled.Results:
            return None if code in values.overrides else values.refs.get(code)
        if type(values) is not scheduled.OrderedResults:
            return None
        values = values.checked if code in values.checked else values.remaining


def _refs(tree):
    if tree[0] == 'ref':
        yield tree
    elif tree[0] == 'dict':
        for _, subtree in tree[1]:
            yield from _refs(subtree)
    elif tree[0] in ('array', 'map'):
        for part in tree[1]:
            yield from _refs(part)
    else:
        raise ValueError('快照分块类型无法识别')


def _source(ref):
    from manual_checkpoint import Reference
    from saved_day_view import SavedResult
    return type(ref) in (Reference, SavedResult, scheduled.Reference)


def _compact_input(source, ref, code, path, count):
    """Manual projections omit the stores map. Pin only the original store view."""
    from manual_checkpoint import Reference
    from manual_reads import Source
    if type(ref) is not Reference or type(source) is not Source:
        return None
    if source.code!=code or source.head.get('store')!=code or source.counts[0]!=count:
        raise wr.Conflict('手动计算依据与门店或原行数不符：'+code)
    if path==('intake','selected'):
        field=source.config.get('sales_fields',{}).get('store_code')
        if not field:
            return None
        def owned(row):
            return (isinstance(row,dict) and row.get('path')==source.path
                    and isinstance(row.get('values'),dict) and row['values'].get(field)==code)
        return owned
    if path==('normalized',) or (len(path)==2 and path[0]=='warehouse_rows' and path[1] in source.catalogs):
        return lambda row: (isinstance(row,list) and len(row)==2 and isinstance(row[0],dict)
                            and row[0].get('B')==code)
    return None


def _manifest(db, ref):
    if type(ref) is scheduled.Reference:
        row = db.execute('SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name=?',
                         (ref.run, ref.name)).fetchone()
        if not row or row[0] != ref.digest:
            raise wr.Conflict('定时任务原快照已变化或不存在，请重新打开运行记录')
        return row[1]
    return ref.manifest(db)


class _Reader(chunks.Reader):
    def __init__(self, db, link):
        super().__init__(db, link.spool.progress)
        self.link = link

    def raw(self, node):
        link = self.link
        checkpoint(link.cancel)
        kind, key, size = node
        if kind != 'ref':
            raise wr.Conflict('计算依据不是独立的内容块')
        if key in link.checked:
            return link.raw(node)
        row = self.db.execute('SELECT size,data FROM snapshot_chunks WHERE hash=?', (key,)).fetchone()
        if not row or row[0] != size:
            raise wr.Conflict('原计算资料块缺失或长度变化，请核对原作业')
        data = row[1]
        raw = zlib.decompress(data)
        if len(raw) != size or sha256(raw).hexdigest() != key:
            raise wr.Conflict('原计算资料内容校验失败，请核对原作业')
        packed = sha256(data).digest()
        store = link.spool
        if key not in store.index:
            store._refresh()
            start = store.file.seek(0, 2)
            store._write(data)
            store.index[key] = (size, start, len(data), packed)
            store.raw_bytes += size
            store.largest = max(store.largest, size)
            store.largest_packed = max(store.largest_packed, len(data))
        elif store.index[key][0] != size:
            raise wr.Conflict('同一资料块存在不同长度')
        link.checked[key] = (size, packed)
        return raw


class Links:
    def __init__(self, database, store, cancel):
        self.path = Path(database).resolve()
        self.spool = store
        self.cancel = cancel
        self.checked = {}
        self.origins = {}
        self.inputs = 0
        self.results = 0
        self.copied = 0
        self.saved = {}

    def raw(self, node):
        if self.checked[node[1]][0] != node[2]:
            raise wr.Conflict('同一资料块存在不同长度')
        return b''.join(self.spool.raw(node[1]))

    def _load(self, ref, code, name, feed=None, *, compact=False):
        if Path(ref.path).resolve() != self.path or ref.name != name + ':' + code or not ref.digest:
            raise wr.Conflict('计算回执与当前资料库、门店或业务范围不符：' + code)
        ident = type(ref), ref.run, ref.name, ref.digest
        if ident in self.origins and feed is None:
            return self.origins[ident][2]
        with closing(wr.read_connection(self.path)) as db:
            db.execute('BEGIN')
            blob = _manifest(db, ref)
            pack = chunks.require_manifest(blob)
            tree = pack['tree']
            if pack['digest'] != ref.digest:
                raise wr.Conflict('原门店计算摘要不符：' + code)
            # Uncommon layouts and huge blocks retain the existing bounded path.
            if tree[0] != 'dict' or any(r[2] > 4 * 1024**2 for r in _refs(tree)):
                return None
            reader = _Reader(db, self)
            if name == 'result':
                if reader.select(tree, ('store',)) != code:
                    raise wr.Conflict('原计算结果归属不符：' + code)
            elif compact:
                if {key for key,_ in tree[1]}!={'normalized','warehouse_rows','intake'}:
                    return None
            else:
                try:
                    if set(reader.select(tree, ('stores',))) != {code}:
                        raise wr.Conflict('原计算输入门店范围不符：' + code)
                except KeyError:
                    return None
            total = 0
            h = sha256()
            def accept(raw):
                nonlocal total
                h.update(raw)
                total += len(raw)
                if feed is not None:
                    feed(raw)
            reader.emit(tree, accept)
            if total != pack['size'] or h.hexdigest() != ref.digest:
                raise wr.Conflict('原计算回执的完整性校验失败：' + code)
            self.origins[ident] = ref, sha256(blob).digest(), tree
            if name == 'result':
                self.saved[code] = ref.digest, total, tree
            return tree

    @timed
    def result(self, values, code, feed, blocks):
        ref = origin(values, code)
        if not _source(ref):
            return None
        tree = self._load(ref, code, 'result', feed)
        if tree is not None:
            for _, key, size in _refs(tree):
                blocks.keys[key] = None
                self.copied += size
            self.results += 1
        return tree

    @timed
    def rows(self, rows, feed, blocks):
        refs = []
        for code, (part, count) in rows.parts.items():
            ref = part if type(part) is scheduled.Reference else getattr(part, 'stored', None)
            if not _source(ref):
                return None
            check = _compact_input(part, ref, code, rows.path, count)
            if check is None and type(ref) is not scheduled.Reference:
                return None
            tree = self._load(ref, code, 'input', compact=check is not None)
            if tree is None:
                return None
            item = chunks.node_at(tree, rows.path)
            if not item or item[0] not in ('ref', 'array'):
                return None
            refs.append((code, item[1] if item[0] == 'array' else (item,), count, check))
        if not refs:
            return None
        children = []
        feed(b'[')
        for code, parts, count, check in refs:
            actual = 0
            for part in parts:
                checkpoint(self.cancel)
                raw = self.raw(part)
                group = json.loads(raw)
                if type(group) is not list or not group:
                    raise wr.Conflict('原输入行内容不完整：' + code)
                if check is not None and not all(check(row) for row in group):
                    raise wr.Conflict('手动计算原行与本店不符，未签发：'+code)
                actual += len(group)
                del group
                if children:
                    feed(b', ')
                feed(raw[1:-1])
                blocks.keys[part[1]] = None
                self.copied += len(raw)
                children.append(part)
            if actual != count:
                raise wr.Conflict('原输入行数与门店回执不一致：' + code)
            self.inputs += actual
        feed(b']')
        return ['array', children]

    def bound(self, code):
        item = self.saved.get(code)
        if item is None:
            return None
        self.spool._refresh()
        size = item[1]
        if size <= 24 * 1024**2 and self.spool.resources.restore_fits(size):
            return size
        return None

    @timed
    def inherit(self, result):
        """Prove equality at the point of encoding, including non-business fields.

        The private worker owns the result for this call. A child may share only
        objects that the projection left untouched. Edited/replaced fields and
        the child's own ordered row vector are always encoded independently.
        """
        code = result.get('store')
        if self.bound(code) is None:
            return None
        digest, size, tree = self.saved[code]
        try:
            raw = wr.dumps(result).encode()
        except MemoryError:
            self.spool._pressure()
            return None
        if len(raw) != size or sha256(raw).hexdigest() != digest:
            raise wr.Conflict('签发前门店快照与原计算回执不一致：' + code)
        return Inherited(self, result, dict(tree[1]))

    @timed
    def recheck(self, db):
        # BEGIN IMMEDIATE is held here. No unlocked cache is evidence of current bytes.
        for ref, expected, _ in self.origins.values():
            checkpoint(self.cancel)
            if sha256(_manifest(db, ref)).digest() != expected:
                raise wr.Conflict('归档前原计算修订已变化，请重新核对')
        checked = set()
        for key, (size, packed) in self.checked.items():
            checkpoint(self.cancel)
            row = db.execute('SELECT size,data FROM snapshot_chunks WHERE hash=?', (key,)).fetchone()
            if not row or row[0] != size or sha256(row[1]).digest() != packed:
                raise wr.Conflict('归档前原计算资料块已变化，未签发')
            checked.add((key, size))
        trace('签发复用回执', results=self.results, rows=self.inputs, bytes=self.copied, blocks=len(checked))
        return frozenset(checked)

class Inherited(chunks.Reader):
    """Emit a complete canonical subtree and keep its actual blocks in the draft."""
    def __init__(self, links, original, fields):
        self.links = links
        self.original = original
        self.fields = fields

    def raw(self, part):
        checkpoint(self.links.cancel)
        return self.links.raw(part)

    def projected_rows(self, value, blocks, feed):
        # A warehouse projection may omit arbitrary rows. An ordered subsequence
        # of this fully verified store is bounded by the same canonical size.
        # A replacement, reordering or added item uses the ordinary encoder.
        original = self.original.get('rows')
        if type(value) is not list or type(original) is not list or not value:
            return None
        bound = self.links.bound(self.original['store'])
        if not bound or blocks.store is not self.links.spool:
            return None
        source = iter(original)
        for row in value:
            if not any(candidate is row for candidate in source):
                return None
        if len(value)==len(original):
            return self.copy('rows', original, blocks, feed)

        multiple = len(value)>chunks.BLOCK_ROWS
        refs = []
        if multiple:
            feed(b'[')
        for offset in range(0, len(value), chunks.BLOCK_ROWS):
            checkpoint(self.links.cancel)
            if offset:
                feed(b', ')
            part = value[offset:offset+chunks.BLOCK_ROWS]
            digest, size = blocks.store.encode(part, feed, multiple, verified_bound=bound)
            blocks.keys[digest]=None
            refs.append(['ref', digest, size])
        if multiple:
            feed(b']')
        trace('核实本仓子集编码', rows=len(value), blocks=len(refs))
        return ['array', refs] if multiple else refs[0]

    def copy(self, key, value, blocks, feed):
        if key=='rows' and key in self.fields and self.original[key] is not value:
            return self.projected_rows(value, blocks, feed)
        if key not in self.fields or self.original[key] is not value:
            return None
        node = self.fields[key]
        self.emit(node, feed)
        for _, digest, size in _refs(node):
            blocks.keys[digest] = None
            self.links.copied += size
        return node
