from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from operating_data.audit import ReviewRequired,file_digest
from operating_data.recovery import backup
from operating_data.handoff import assess,explain,_guards


class Handoff(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.root=self.base/'initial/settings'
        self.root.mkdir(parents=True)
        self.pack=self.base/'cold'
        self.main=self.root/'workbench.sqlite3'
        with closing(sqlite3.connect(self.main)) as db,db:
            db.executescript('''
              create table jobs(id text primary key,state text);
              insert into jobs values('job','OPEN');
              create table lifecycle_versions(oid text,revision integer,warehouse text,stage text,version integer);
              create table jst_auto_orders(online text primary key,stage text);
            ''')

    def test_no_authorization_even_with_identity_and_sha(self):
        backup(self.root,self.pack)
        sha=file_digest(self.main)
        verdict=assess(self.root,self.pack)
        self.assertEqual(verdict['counts']['草稿'],1)
        self.assertTrue(verdict['copy_only'])
        self.assertIn('仅可在隔离副本',explain(verdict))
        self.assertEqual(file_digest(self.main),sha)
        self.assertIn('不授予切换许可',explain(verdict))

    def test_change_of_one_value_in_same_row_or_new_dependency_blocks(self):
        backup(self.root,self.pack)
        with closing(sqlite3.connect(self.main)) as db,db:
            db.execute("UPDATE jobs SET state='LOCK'")
        (self.root/'display_ui.json').write_text('{}')
        verdict=assess(self.root,self.pack)
        self.assertFalse(verdict['copy_only'])
        self.assertEqual(verdict['holds']['停写资料与本次备份存在差异'],2)

    def test_unpaid_transaction_cannot_use_another_revision_or_warehouse(self):
        with closing(sqlite3.connect(self.main)) as db,db:
            db.execute("INSERT INTO jst_auto_orders VALUES('original','IMPORT_UNKNOWN')")
            db.executemany("INSERT INTO lifecycle_versions VALUES(?,?,?,?,1)",[
                ('A',1,'W1','jst_order'),('A',2,'W1','payment'),('A',1,'W2','payment'),
                ('B',1,'W2','jst_order'),('B',1,'W2','payment')])
        ax=self.root/'aoxiang/workflows.sqlite3'
        ax.parent.mkdir()
        with closing(sqlite3.connect(ax)) as db,db:
            db.execute("CREATE TABLE ax_schedules(id text primary key,payload text)")
            db.execute("INSERT INTO ax_schedules VALUES('ord',?)",(json.dumps(dict(enabled=True,order_id='irrelevant')),))
        backup(self.root,self.pack)
        verdict=assess(self.root,self.pack)
        self.assertFalse(verdict['copy_only'])
        self.assertEqual(set(verdict['holds'].values()),{1})
        self.assertEqual(len(verdict['holds']),3)
        self.assertIn('实付尚未逐单核实',explain(verdict))
        self.assertNotIn('irrelevant',explain(verdict))

    def test_old_format_requires_same_command_document(self):
        index=self.root/'operating_data/index.sqlite3'
        index.parent.mkdir()
        with closing(sqlite3.connect(index)) as db,db:
            db.executescript('''
              create table intake_event(id,platform,operation_id,item,source_sha);
              create table dataset(id,event_id);
              create table ref(binding_id,dataset_id);
              create table binding(id,state);
              create table backfill(state);
              insert into intake_event values(1,'ax','target','0','123');
              insert into dataset values('d',1);
              insert into ref values('b','d');
              insert into binding values('b','APPLIED');
            ''')
        files={'settings/aoxiang/component-state/command-files/other/file.xlsx':dict(sha256='123')}
        self.assertIn('未在原任务目录验证到原件',_guards(self.root,files,None)[1])
        files['settings/aoxiang/component-state/command-files/target/file.xlsx']=dict(sha256='123')
        self.assertFalse(_guards(self.root,files,None)[1])
        with closing(sqlite3.connect(index)) as db,db:
            db.execute("INSERT INTO backfill VALUES('CONFLICT')")
        self.assertEqual({'历史回执冲突':1},_guards(self.root,files,None)[1])

    def test_cannot_cross_two_identical_data_directories(self):
        backup(self.root,self.pack)
        from shutil import copytree
        second=self.base/'another/settings'
        copytree(self.root,second)
        with self.assertRaises(ReviewRequired):assess(second,self.pack)
        (self.pack/'settings/workbench.sqlite3').write_bytes(b'bad')
        with self.assertRaises(ReviewRequired):assess(self.root,self.pack)
