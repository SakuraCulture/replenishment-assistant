"""Bounded scalar projection of a verified AX sheet, inside its original partition.

Rows are numbered explicitly; equal values may share a vector, never a row.
The projection's digest is part of the sealed structure. Older months, non-
scalar cells and large sheets use the original lossless block reader.
"""
from __future__ import annotations

import json
import zlib

from runtime_support import checkpoint
from .audit import ReviewRequired, digest, stable_bytes
from .workbook import business_cell

FEATURE = 'scalar_view_v1'
MAX_RAW = 12 * 1024 * 1024
DDL = """CREATE TABLE IF NOT EXISTS scalar_view(
    content INTEGER PRIMARY KEY REFERENCES content(seq), value BLOB NOT NULL)"""


def vector(row, formats, epoch):
    cells = row[2]
    values = [None] * (cells[-1][0] if cells else 0)
    for c in cells:
        value = business_cell(c, formats, epoch)
        if type(value) not in (int, float, str, bool, type(None)):
            raise ValueError('需要完整单元格解释')
        values[c[0]-1] = value
    return stable_bytes(values)


class Builder:
    """Bound memory before compression. Never change workbook acceptance."""
    def __init__(self, event, book):
        self.enabled = (event.access.platform == 'ax' and event.expected_rows is not None
                        and 0 < event.expected_rows <= 20000 and event.expected_cols is not None
                        and 0 < event.expected_cols <= 64)
        self.formats = book.formats
        self.epoch = book.epoch
        self.index = {}
        self.refs = []
        self.used = 0

    def feed(self, rows):
        for row in rows:
            if self.enabled:
                try:
                    if (row[0] != len(self.refs)+1 or row[0] > 20001
                            or row[2] and row[2][-1][0] > 64):
                        raise ValueError()
                    key = vector(row, self.formats, self.epoch)
                    idx = self.index.setdefault(key, len(self.index))
                    self.used += len(key)+1
                    if self.used > MAX_RAW:
                        raise ValueError()
                    self.refs.append(idx)
                except (ValueError, OverflowError, TypeError, IndexError):
                    self.enabled = False
                    self.index.clear()
                    self.refs.clear()
            yield row

    def finish(self, sheet):
        if not self.enabled or not self.refs:
            return None
        data = b'[' + stable_bytes(self.refs) + b',[' + b','.join(self.index) + b']]'
        if len(data) > MAX_RAW:
            return None
        packed = zlib.compress(data, 3)
        return [sheet, len(self.refs), len(data), len(packed), digest(packed)], packed


def install(db, seq, item):
    if item is not None:
        db.execute(DDL)
        db.execute('INSERT INTO scalar_view(content,value) VALUES(?,?)', (seq, item[1]))


def verify(book):
    if FEATURE not in book.structure:
        return None
    sheet, n, size, stored, stamp = book.structure[FEATURE]
    if (not 0 < size <= MAX_RAW or not 0 < stored <= MAX_RAW + 65536
            or not 0 < n <= 20001 or book.access.platform != 'ax'
            or not any(p['active'] and p['sheet'] == sheet for p in book.structure['maps'])):
        raise ReviewRequired('资料投影范围与已核验清单不符')
    row = book.db.execute('SELECT value FROM scalar_view WHERE content=? AND length(value)=?',
                          (book.seq, stored)).fetchone()
    if not row or not isinstance(row[0], bytes) or digest(row[0]) != stamp:
        raise ReviewRequired('经营版本的业务投影缺失或损坏，请恢复本版资料')
    return row[0]


def read(book, sheet, cancel):
    stamp = book.structure.get(FEATURE)
    if not stamp or stamp[0] != sheet:
        return None
    checkpoint(cancel)
    packed = verify(book)
    try:
        stream = zlib.decompressobj()
        data = stream.decompress(packed, stamp[2]+1)
        if not stream.eof or stream.unused_data or len(data) != stamp[2]:
            raise ValueError()
        indices, vectors = json.loads(data)
        if (len(indices) != stamp[1] or len(vectors) > len(indices)
                or any(type(i) is not int or not 0 <= i < len(vectors) for i in indices)
                or any(not isinstance(v, list) or len(v) > 64 for v in vectors)):
            raise ValueError()
    except (ValueError, TypeError, zlib.error) as exc:
        raise ReviewRequired('经营版本的业务投影格式异常') from exc

    def rows():
        for i, index in enumerate(indices):
            if not i % 128:
                checkpoint(cancel)
            yield tuple(vectors[index])
    return rows()


def compare(book, sheet, source, cancel):
    """Cross-check every stored projection value against the independent parser."""
    rows = read(book, sheet, cancel)
    if rows is None:
        yield from source
        return
    for i, original in enumerate(source, 1):
        value = next(rows, None)
        if (value is None or original[0] != i
                or vector(original, book.formats, book.epoch) != stable_bytes(value)):
            raise ReviewRequired(f'表 {sheet} 第 {i} 行的业务投影与独立读回不符')
        yield original
    if next(rows, None) is not None:
        raise ReviewRequired('独立读回发现业务投影有多余行')
