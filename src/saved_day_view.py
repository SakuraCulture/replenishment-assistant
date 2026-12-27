"""Bound memory while reopening a large, immutable daily snapshot.

Use the daily record's own content addresses.  No new table, disk cache, or
selection of a more recent operating version is involved.  The loader still
hashes every byte (including unselected stores) before returning any view.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import hashlib

import snapshot_json as codec
import storage_chunks as chunks
import work_repository as wr
from manual_checkpoint import Reference
from scheduled_snapshots import Rows, Results, projection


# Keep the ordinary small-draft path, including its mutable list API.
MIN_BYTES = 128 * 1024**2


@dataclass(frozen=True)
class SavedResult(Reference):
    """A verified subtree. Never look up the most recent job by day to read it."""
    packed: bytes

    def manifest(self, db):
        return self.packed


@dataclass(frozen=True)
class SavedPart:
    path: Path
    store: str
    field: tuple
    nodes: tuple
    count: int
    frozen_daily = True

    @property
    def stored(self):
        return self

    def raw_rows(self, field):
        if tuple(field) != self.field:
            raise wr.Conflict('已保存的门店明细与当前读取字段不符')
        with closing(wr.read_connection(self.path)) as db:
            reader = chunks.Reader(db)
            for part in self.nodes:
                yield list(part), reader.raw(part)

    def guard(self, store):
        if store != self.store:
            raise wr.Conflict('原作业明细与门店不符')
        # A previous trial/cache hit cannot substitute for readable inputs.
        for _ in self.raw_rows(self.field):
            pass
        return self.store, self.field, self.nodes, self.count

    def read(self):
        from manual_checkpoint import read_rows
        data = list(read_rows(self, self.field, self.count))
        for key in reversed(self.field):
            data = {key: data}
        return data


def _lookup(node, *field):
    try:
        return chunks.node_at(node, field)
    except KeyError:
        return None


class DayReader(chunks.Reader):
    """Intercept only arrays whose original per-store order can be preserved."""
    def __init__(self, db, progress, pack, database):
        super().__init__(db, progress)
        self.path = Path(database)
        self.digest = pack['digest']
        root = pack['tree']
        root = _lookup(root, 'payload') or root  # manual restart checkpoint
        self.fields = {}
        self.results = _lookup(root, 'results')
        self.focus = _lookup(root, 'new_focus')
        loaded = _lookup(root, 'loaded')
        if not loaded:
            return
        stores = _lookup(loaded, 'stores')
        if not stores or stores[0] != 'dict':
            return
        self.stores = {s for s, _ in stores[1]}
        warehouses = _lookup(loaded, 'warehouse_rows')
        paths = [('normalized',), ('intake', 'selected')]
        if warehouses and warehouses[0] == 'dict':
            paths.extend(('warehouse_rows', wh) for wh, _ in warehouses[1])
        for path in paths:
            node = _lookup(loaded, *path)
            if node and node[0] == 'array':
                self.fields[id(node)] = path
        self.store_field = _lookup(loaded, 'config', 'sales_fields', 'store_code')

    def read(self, node, feed=lambda _: None):
        if node is self.results and node[0] == 'dict' and node[1]:
            return self._results(node, feed)
        field = self.fields.get(id(node))
        if field:
            return self._rows(node, field, feed)
        return super().read(node, feed)

    def _rows(self, node, field, feed):
        if field == ('intake', 'selected'):
            from engine import adapter
            if not self.store_field:
                return super().read(node, feed)
            key = super().read(self.store_field)

            def owner(row):
                value, issue = adapter.identifier(row['values'].get(key))
                return None if issue else value
        else:
            def owner(row):
                return row[0]['B']

        current = None
        groups = {}
        counts = {}
        feed(b'[')
        for i, part in enumerate(node[1]):
            if i:
                feed(b', ')
            raw = self.raw(part)
            feed(raw[1:-1])
            if groups is None:
                continue
            rows = codec.loads(raw)
            try:
                store = owner(rows[0])
                if (store not in self.stores
                        or (store != current and store in groups)
                        or any(owner(row) != store for row in rows)):
                    groups = None
                    continue
            except (TypeError, KeyError, IndexError, ValueError):
                groups = None
                continue
            current = store
            groups.setdefault(store, []).append(tuple(part))
            counts[store] = counts.get(store, 0) + len(rows)
        feed(b']')
        if not groups:
            # Older shared-workbook blocks can span stores. Keep their order
            # and the original decoder, never drop a row or guess its owner.
            return super().read(node)
        return Rows(field, {
            s: (SavedPart(self.path, s, field, tuple(parts), counts[s]), counts[s])
            for s, parts in groups.items()
        })

    def _results(self, node, feed):
        focus = super().read(self.focus) if self.focus else None
        refs, heads = {}, {}
        feed(b'{')
        for i, (store, child) in enumerate(node[1]):
            if i:
                feed(b', ')
            feed(codec.dumps(store).encode() + b': ')
            digest = hashlib.sha256()
            size = 0

            def accept(raw):
                nonlocal size
                digest.update(raw)
                size += len(raw)
                feed(raw)

            value = super().read(child, accept)
            if isinstance(value, dict) and value.get('store', store) != store:
                raise wr.Conflict('原作业结果与门店不符：' + store)
            if (child[0] != 'dict' or not isinstance(value, dict)
                    or not {'rows', 'summary', 'budget', 'store'} <= value.keys()):
                # Preserve partial / old snapshot shapes in their original order.
                for other, rest in node[1][i+1:]:
                    feed(b', ' + codec.dumps(other).encode() + b': ')
                    self.emit(rest, feed)
                feed(b'}')
                return super().read(node)
            heads[store] = head = projection(value, focus)
            # Signed/edited drafts can mention a warehouse not present in
            # the current result rows. Never narrow the deletion guard.
            edits = value.get('preissue') or {}
            warehouses = set(head['row_warehouses'])
            for item in (edits.get('edits') or {}).values():
                if item.get('warehouse'):
                    warehouses.add(item['warehouse'])
            for item in edits.get('risks') or ():
                if item.get('warehouse'):
                    warehouses.add(item['warehouse'])
            head['row_warehouses'] = sorted(warehouses)
            sha = digest.hexdigest()
            encoded = chunks.Prepared(child, sha, size, {}).blob()
            refs[store] = SavedResult(self.path, self.digest, 'result:' + store, sha, encoded)
            del value
        feed(b'}')
        return Results(refs, heads)
