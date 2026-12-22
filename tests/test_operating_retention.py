from contextlib import closing
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
import json
import os
import sqlite3
import unittest

from operating_data import bridge,retention as retain
from operating_data.audit import ReviewRequired,token
from operating_data.compatibility import status,switch
from operating_data.identity import READERS
from operating_data.receipts import ax_event
from operating_data.recovery import backup,restore
from operating_data.storage import now
from operating_data.store import Center
from operating_data import bindings
from test_operating_store import Fixture,sample,event
import test_operating_bridge


class RetentionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.base=self.root.parent
        self.jobs,self.cid,self.rec,self.original,self.file=test_operating_bridge.Observer._insert(self)
        self.access=self.original.access
        pilot=self.base/'old.xlsx'
        sample(pilot,stock=99)
        self.old=event(pilot,cmd='pilot',access=self.access)
        self.pilot=self.c.capture(self.old,pilot)
        self.old_file=pilot
        self.main=self.root/'workbench.sqlite3'

    def enable(self):
        keys=READERS[self.access.purpose]-{'shadow'}|{'retire','capture'}
        self.c.configure(self.access,dict.fromkeys(keys,True),actor='本机验收',reason='新合成样本')
        retain.allow_future(self.c,self.pilot,actor='QA',ticket='QA-SYNTHETIC-ONLY',
                            proof=token('isolated'),checks=retain.CHECKS,hold_days=0)

    def start(self):
        self.rec['items'][0]['result']['collected_at']=now()
        with patch.object(bridge,'observe_ax'):
            self.jobs.observe(self.cid,self.rec)
        v=ax_event(self.jobs.get(self.cid),0)
        ref=self.c.capture(v,self.file)
        self.assertEqual(v.origin,'auto')
        return v,ref

    def recovered(self):
        backup(self.root,self.base/'pack')
        self.copy=self.base/'recovered'
        restore(self.base/'pack',self.copy)
        return self.review()

    def review(self):
        return retain.preview(self.root,self.copy)

    def release(self,item):
        return retain.release(self.root,self.copy,item,item['id'],'QA','isolated-only')

    def test_historical_and_manual_byte_identical_are_never_enrolled(self):
        v,ref=self.start()
        self.enable()
        self.c.capture(v,self.file)
        self.assertFalse(retain.skip_duplicate(self.c,v,ref,self.file))
        retain.enroll(self.c,replace(v,origin='history'),self.file,ref)
        self.assertFalse(self.recovered()['items'])
        self.assertTrue(self.file.is_file() and self.old_file.is_file())

    def test_plan_excludes_non_registered_and_changed_after_approval(self):
        self.enable()
        v,ref=self.start()
        self.assertTrue(retain.skip_duplicate(self.c,v,ref,self.file))
        manual=self.base/'manual.xlsx'
        manual.write_bytes(self.file.read_bytes())
        self.assertFalse(retain.skip_duplicate(self.c,v,ref,manual))
        preview=self.recovered()
        self.assertEqual(1,len(preview['items']),preview)
        item,=preview['items']
        self.assertEqual(v.source_sha,item['sha'])
        self.assertEqual(1,preview['not_in_scope'])
        with self.assertRaises(ReviewRequired):
            retain.release(self.root,self.copy,item,'wrong id','QA','isolated-only')
        self.file.write_bytes(b'changed')
        with self.assertRaises(ReviewRequired):
            self.release(item)
        self.assertFalse(self.review()['items'])
        self.assertTrue(manual.exists() and self.old_file.exists())
        self.assertEqual(b'changed',self.file.read_bytes())

    def test_shared_in_progress_link_and_disable(self):
        self.enable()
        v,ref=self.start()
        result=self.recovered()
        self.assertEqual(len(result['items']),1,result)
        other=self.base/'held.xlsx'
        os.link(self.file,other)
        self.assertFalse(self.review()['items'])
        other.unlink()
        mark=bindings.reserve(self.c,'draft:in-progress','v1','daily','0001','sample',[ref])
        self.assertFalse(self.review()['items'])
        self.assertFalse(self.c.capture(replace(v,operation='new-id'),self.file)==ref)
        self.assertFalse(self.review()['items'])
        switch(self.c,status(self.c),True,'QA','emergency')
        self.assertFalse(retain.skip_duplicate(self.c,v,ref,self.file))
        self.assertTrue(mark.id and self.file.exists())

    @unittest.skipUnless(os.name=='nt','bounded Windows handle')
    def test_open_file_never_removed(self):
        self.enable()
        self.start()
        item,=self.recovered()['items']
        with self.file.open('rb'):
            with self.assertRaises((OSError,ReviewRequired)):
                self.release(item)
        self.assertTrue(self.file.exists())
        self.assertFalse(self.review()['items'])

    @unittest.skipUnless(os.name=='nt','bounded Windows handle')
    def test_only_one_approved_synthetic_temporary_file(self):
        self.enable()
        v,ref=self.start()
        item,=self.recovered()['items']
        self.assertTrue(self.file.is_relative_to(self.root/'aoxiang/component-state/command-files'))
        self.assertEqual(self.release(item),item['id'])
        self.assertFalse(self.file.exists())
        self.assertTrue(self.old_file.is_file())
        self.assertTrue((self.copy/'settings'/item['relpath']).is_file())
        self.c.verify(ref,self.access)
        self.assertFalse(self.review()['items'])
        with self.assertRaises(ReviewRequired):
            self.release(item)
        with self.c.reader() as db:
            log=[r[0] for r in db.execute('SELECT action FROM retention_log WHERE id=? ORDER BY seq',(item['id'],))]
        self.assertEqual(['HELD','PREVIEW','RELEASING','RELEASED'],log)
