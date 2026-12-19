from contextlib import closing
from unittest.mock import patch
import sqlite3
import json

import openpyxl
from test_operating_store import Fixture,ReviewRequired
from operating_data.audit import file_digest
from operating_data.reference import compare_files
from operating_data.export import publish
from operating_data.recovery import backup,preflight,restore
from operating_data.catalog import Source,resume
from operating_data import bindings


class Archive(Fixture):
    def test_recreate_without_source(self):
        ref=self.c.capture(self.v,self.p)
        result=publish(self.c,ref,self.a,self.root.parent,original=self.p)
        self.assertEqual(self.v.source_sha,result['sha256'])
        self.p.unlink()
        data=publish(self.c,ref,self.a,self.root.parent)
        copy=self.root.parent/result['name']
        output=self.root.parent/data['name']
        self.assertFalse(compare_files(copy,output)['differences'])
        self.assertNotEqual(self.v.source_sha,data['sha256'])
        self.assertEqual(data['sha256'],file_digest(output))
        book=openpyxl.load_workbook(output,read_only=True,data_only=True)
        try:
            self.assertEqual(['补货建议','说明'],book.sheetnames)
            self.assertEqual(-1,book.worksheets[0]['F2'].value)
        finally:
            book.close()

    def test_backup_links(self):
        ref=self.c.capture(self.v,self.p)
        intent=bindings.reserve(self.c,'bak','v1','daily','store:1',{},[ref])
        with closing(sqlite3.connect(self.root/'workbench.sqlite3')) as db,db:
            db.execute('INSERT INTO old_orders VALUES(1)')
            bindings.attach(db,intent,'op1')
        bindings.reconcile(self.c,intent.id)
        folder=self.root.parent
        backup(self.root,folder/'b1')
        preflight(folder/'b1')
        restore(folder/'b1',folder/'r1')
        self.p.unlink()
        from operating_data.store import Center
        c=Center(folder/'r1/settings')
        self.assertEqual('op1',bindings.reconcile(c,intent.id))
        with self.c.writer('fixture') as db:
            db.execute('DELETE FROM ref')
        with self.assertRaises(ReviewRequired):
            backup(self.root,folder/'b2')
        self.assertFalse((folder/'b2/complete.json').exists())

    def test_legacy_blob_only_with_matching_receipt_and_no_recreated_path(self):
        from dataclasses import replace
        from source_archive import capture
        path=self.root/'workbench.sqlite3'
        capture(path,self.p,self.v.source_sha,lambda _:None,None)
        self.p.unlink()
        a=replace(self.v,origin='history')
        s=Source(a.id,self.a,a,self.p,a.source_sha)
        result=resume(self.c,[s],manual=True)[0]
        self.assertEqual('READY',result['state'])
        self.assertFalse(self.p.exists())
        original=publish(self.c,self.c.reference(a),self.a,self.root.parent,original=self.p)
        self.assertEqual(self.v.source_sha,file_digest(self.root.parent/original['name']))
        self.assertEqual([],list((self.c.folder/'staging').iterdir()))
        self.assertEqual(1,self.counts()['dataset'])
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("UPDATE source_files SET content=zeroblob(length(content))")
        other=replace(a,operation='new')
        bad=Source(other.id,self.a,other,self.p,a.source_sha)
        self.assertEqual('CONFLICT',resume(self.c,[bad],manual=True)[0]['state'])
        self.assertFalse(self.p.exists())
        self.assertEqual(1,self.counts()['dataset'])

    def test_backfill_error_and_complete(self):
        items=[Source(self.v.id,self.a,self.v,self.p,self.v.source_sha),
               Source('p',self.a,None,None,'','PARTIAL','只有存量摘要'),
               Source('missing',self.a,self.v,self.p.with_name('缺.xlsx'),self.v.source_sha),
               Source('conflict',self.a,None,None,'','CONFLICT','冲突')]
        self.assertFalse(resume(self.c,items))
        self.c.configure(self.a,{'backfill':True},actor='QA',reason='test')
        out=resume(self.c,[items[2],items[0],items[1],items[3]])
        self.assertEqual(['MISSING','READY','PARTIAL','CONFLICT'],[r['state'] for r in out])
        self.p.unlink()
        self.assertEqual('READY',resume(self.c,items[:1])[0]['state'])
        self.assertEqual(1,self.counts()['dataset'])

    def test_replayed_history_conflict_does_not_display_an_old_success_or_destroy_it(self):
        from dataclasses import replace
        a=Source(self.v.id,self.a,self.v,self.p,self.v.source_sha)
        first=resume(self.c,[a],manual=True)[0]
        previous=self.c.reference(self.v)
        altered=replace(self.v,source_sha='1'*64)
        wrong=replace(a,event=altered,sha=altered.source_sha)
        def record():
            with self.c.reader() as db:
                return tuple(db.execute('SELECT original_sha,state,dataset_id FROM backfill WHERE key=?',(a.key,)).fetchone())
        for _ in range(2):
            self.assertEqual('CONFLICT',resume(self.c,[wrong],manual=True)[0]['state'])
            self.assertEqual((a.sha,'CONFLICT',first['dataset']),record())
            self.assertEqual(previous,self.c.reference(self.v))
        with self.c.reader() as db:
            self.assertEqual(1,db.execute("SELECT count(*) FROM incident WHERE code='HISTORY_CONFLICT'").fetchone()[0])
        self.assertEqual('READY',resume(self.c,[a],manual=True)[0]['state'])
        self.assertEqual((a.sha,'READY',first['dataset']),record())

    def test_empty_old_summary_pins_first_actual_digest(self):
        a=Source(self.v.id,self.a,self.v,self.p,self.v.source_sha)
        resume(self.c,[Source(a.key,self.a,None,None,'','PARTIAL','待查原单')],manual=True)
        self.assertEqual('READY',resume(self.c,[a],manual=True)[0]['state'])
        with self.c.reader() as db:
            self.assertEqual(a.sha,db.execute('SELECT original_sha FROM backfill').fetchone()[0])
