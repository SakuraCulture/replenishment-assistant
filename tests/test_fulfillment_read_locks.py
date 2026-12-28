"""Fulfilment projections must yield to adoption without mixing commits."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_home as home


class FulfilmentSnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'fixture.sqlite'
        self.db = sqlite3.connect(self.path)
        self.idx = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.addCleanup(self.idx.close)
        self.db.execute('CREATE TABLE snapshot(id INTEGER)')
        self.idx.execute('CREATE TABLE lifecycle_projection(k TEXT PRIMARY KEY, payload TEXT, sha TEXT)')
        self.heads = [dict(oid='O', revision=1, warehouse=x, snapshot_digest='S') for x in ('SD', 'HB')]
        self.versions = {('O', 1, w, s): v for w in ('SD', 'HB')
                         for s, v in [('return', 3), ('operations', 5)]}
        self.keys = {k: str(k) for k in self.versions}
        self.cached = {}
        self.db.execute('BEGIN')
        self.db.execute('SELECT COUNT(*) FROM snapshot').fetchone()
        self.calls = []

    def document(self, db, head, stage, version):
        wh = head['warehouse']
        self.assertEqual(version, self.versions[('O', 1, wh, stage)])
        self.assertFalse(db.in_transaction)
        self.calls.append((wh, stage))
        return dict(version=version, digest=wh, payload={'basis': {'products': {wh: 2}}})

    def fill(self, facts):
        def summary(doc):
            return dict(pending=False, dependencies={'return': dict(version=3, digest=doc['digest'])})
        with patch.object(home, 'current', self.document), patch.object(home, 'document_summary', summary), \
                patch('fulfillment_data.document_facts', facts):
            home._cold_summaries(self.db, self.idx, self.heads, {}, self.versions, self.keys,
                                 self.cached, None, fulfilment=True)

    def test_signed_price_basis_and_cache_are_scoped_to_warehouse(self):
        self.cached[self.keys[('O', 1, 'SD', 'return')]] = ('{}', 'damaged')
        self.fill(lambda doc, stage, cancel, signed_products: signed_products)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.cached), 4)
        for wh in ('SD', 'HB'):
            key = self.keys[('O', 1, wh, 'operations')]
            raw, sha = self.cached[key]
            self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), sha)
            self.assertEqual(json.loads(raw)['fulfilment'], {wh: 2})
        self.fill(lambda *_: self.fail('unexpected decode'))
        self.assertEqual(len(self.calls), 4)

    def test_writer_can_commit_and_no_stale_projection_escapes(self):
        def writer(doc, stage, cancel, signed_products):
            if doc['digest'] == 'SD' and stage == 'operations':
                with closing(sqlite3.connect(self.path, timeout=0)) as second:
                    second.execute('INSERT INTO snapshot VALUES (1)')
                    second.commit()
            return signed_products
        with self.assertRaises(home.SnapshotChanged):
            self.fill(writer)
        self.assertEqual(self.db.execute('SELECT count(*) FROM snapshot').fetchone(), (1,))
        self.assertEqual(self.cached, {})
        self.assertEqual(self.idx.execute('SELECT COUNT(*) FROM lifecycle_projection').fetchone(), (0,))
        self.fill(lambda doc, stage, cancel, signed_products: signed_products)
        self.assertEqual(len(self.cached), 4)

    def test_warm_return_cold_operations_reloads_exact_original_return(self):
        key = self.keys[('O', 1, 'HB', 'return')]
        self.cached[key] = ('{}', hashlib.sha256(b'{}').hexdigest())
        self.fill(lambda doc, stage, cancel, signed_products: signed_products)
        self.assertEqual(self.calls[-2:], [('HB', 'operations'), ('HB', 'return')])
        raw = self.cached[self.keys[('O', 1, 'HB', 'operations')]][0]
        self.assertEqual(json.loads(raw)['fulfilment'], {'HB': 2})
