import json
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
import sqlite3
import unittest
from zipfile import ZipFile

from application_reset import InstanceLease
from operating_data.recovery import backup, restore, preflight, _safe
from operating_data.audit import file_digest, ReviewRequired
from order_migration import FORMAT, _check_operating_dependencies


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base/'old'/'settings'
        self.old = self.root/'workbench.sqlite3'
        self.target = self.base/'backup'
        self.new = self.base/'recovered'
        for name in ['workbench.sqlite3','aoxiang/jobs.sqlite3','analysis/stockout/stockout.sqlite3',
                     'analysis/warehouse_stockout/warehouse_stockout.sqlite3']:
            p = self.root/name
            p.parent.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(p)) as db:
                db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT,amount INTEGER)")
                db.execute("INSERT INTO jobs VALUES('order','IMPORT_UNKNOWN',0)")
                db.commit()
        (self.root/'archive_export_ui.json').write_text('{}')
        auth = self.root/'jst_catalog_sync/browsers/login.json'
        auth.parent.mkdir(parents=True)
        auth.write_text('SYNTHETIC-DO-NOT-COPY')
        self.external = self.base/'invoice.xlsx'
        self.external.write_bytes(b'document')
        self.h = file_digest(self.old)

    def test_verified_separate_restore(self):
        m = backup(self.root,self.target,external=[self.external],expected=[(self.external,file_digest(self.external))])
        self.assertEqual(6,len(m['files']))
        self.assertFalse(any("login" in f for f in m['files']))
        self.assertEqual(m,preflight(self.target))
        self.assertFalse(restore(self.target,self.new)['activated'])
        self.assertEqual(self.h,file_digest(self.new/'settings/workbench.sqlite3'))
        self.assertTrue((self.new/'settings/archive_export_ui.json').exists())
        self.assertEqual(b'document',(self.new/m['external'][str(self.external)]).read_bytes())
        with self.assertRaises(ReviewRequired):
            restore(self.target,self.new)
        self.assertEqual(self.h,file_digest(self.old))

    def test_busy_and_incomplete(self):
        lease = InstanceLease(self.root)
        try:
            with self.assertRaises(ValueError):
                backup(self.root,self.target)
            self.assertFalse(self.target.exists())
        finally:
            lease.close()
        with self.assertRaises(ReviewRequired):
            backup(self.root,self.target,expected=[(self.external,file_digest(self.external))])
        self.assertFalse((self.target/'complete.json').exists())
        with self.assertRaises(ReviewRequired):
            restore(self.target,self.new)
        self.assertFalse(self.new.exists())

    def test_changed_or_missing_member(self):
        m = backup(self.root,self.target,external=[self.external])
        x = self.target/m['external'][str(self.external)]
        x.write_bytes(b'changed!')
        with self.assertRaises(ReviewRequired):
            restore(self.target,self.new)
        self.assertFalse(self.new.exists())
        x.unlink()
        with self.assertRaises(ReviewRequired):
            preflight(self.target)
        self.assertEqual(self.h,file_digest(self.old))

    def test_external_race(self):
        def change(_):
            self.external.write_bytes(b'altered')
        with self.assertRaises(ReviewRequired):
            backup(self.root,self.target,change,external=[self.external])
        self.assertFalse((self.target/'complete.json').exists())

    def test_old_package_and_broken_index(self):
        z = self.base/'orders.zip'
        with ZipFile(z,'x') as f:
            f.write(self.old,self.old.name)
            f.writestr('manifest.json',json.dumps(dict(format=FORMAT,storage=2,app_version='0.54.16',
                entries=[dict(path=self.old.name,size=self.old.stat().st_size,sha256=self.h)])))
        with self.assertRaisesRegex(ReviewRequired,'只迁移订单'):
            preflight(z)
        (self.root/'operating_data').mkdir()
        with self.assertRaisesRegex(ReviewRequired,'索引缺失'):
            backup(self.root,self.target)
        with self.assertRaisesRegex(ValueError,'不能整体替换'):
            _check_operating_dependencies(self.root,replacing=True)
        for unsafe in ('../x','C:bad','a\\b','/bad','x/./file','con.json','x/file:alt','x.'):
            with self.assertRaises(ReviewRequired):
                _safe(unsafe)
