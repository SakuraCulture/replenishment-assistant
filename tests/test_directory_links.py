"""Store identity, resumable sync and unchanged historical owners."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import openpyxl

from aoxiang_directory import import_for_settings, load_for_settings, atomic_json
from store_reconcile import resume
from store_links import require
from store_profiles import Repository, prepare
from work_repository import Repository as Work, Conflict


class DirectoryLinks(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.work = Work(self.root)
        self.repo = Repository(self.work.path)

    def sync(self, *items, explicit=False, full=False):
        wb = openpyxl.Workbook()
        file = self.root/'stores.xlsx'
        wb.active.append(['门店编码','门店名称','省份','城市']+(['企业编码'] if explicit else []))
        for item in items:
            wb.active.append(item)
        wb.save(file)
        wb.close()
        if full:
            from aoxiang_directory import preview_for_settings
            review = preview_for_settings(self.root,file,'full')
            self.assertEqual(len(review['affected']),1)
            return import_for_settings(self.root,file,mode='full',approved=review)
        return import_for_settings(self.root, file)

    def bind(self, tenant, ident, employee='1'):
        atomic_json(self.root/'aoxiang/component-state/config/portable.config.json',
                    dict(enabled=True, tenantBinding=dict(merchantCode=tenant, accountId=employee),
                         targets=[dict(buyerWarehouseCode='001',storeId=ident)]))

    def test_due_plan_registration_and_directory_first_handoff(self):
        from scheduled_ui import Manager
        from store_reconcile import start
        self.sync(('001','甲'))
        task = SimpleNamespace(worker=object())
        center = Mock()
        center.submit.return_value = task
        host = SimpleNamespace(production_tasks=center, work_repository=self.work,
                               timed_workbench=SimpleNamespace(worker=None))
        host._startup_directory_check = start(host)
        self.assertIs(host._startup_directory_check, task)
        manager = SimpleNamespace(host=host, reader=None, closing=False, owner=False,
                                  lock=Mock(), start_trigger_owner=Mock(), status=Mock(),
                                  timed_active=Mock(return_value=False), active_retry=None)
        manager.lock.acquire.return_value = True
        with patch('scheduled_ui.Call') as call:
            Manager.poll(manager)
            manager.start_trigger_owner.assert_called_once()
            call.assert_not_called()
            self.assertIn('照常登记', manager.status.setText.call_args.args[0])
            task.worker = None  # finished on success, failure or cancellation
            Manager.poll(manager)
            manager.start_trigger_owner.assert_called_once()
            call.return_value.start.assert_called_once()

    def test_initialize_fill_and_return(self):
        code = '0001234567890123456789'
        self.sync(('001','甲'),(code,'甲'))
        self.sync(('001','甲'),(code,'甲'))
        first = self.repo.snapshot()
        self.assertEqual(set(first['profiles']), {'001',code})
        self.assertEqual(first['configs'], {})
        self.assertTrue(all(p['revision']==1 and p['status']=='' and p['target'] is None for p in first['profiles'].values()))
        self.repo.commit(prepare(first,[dict(code='001',values={'name':'本机','city':'本地'})]),'用户')
        self.sync(('001','甲新','河北','新城市'),full=True)
        again = self.repo.snapshot()
        self.assertEqual([p['code'] for p in again['pending']],[code])
        self.assertEqual(again['profiles']['001']['province'],'河北')
        self.assertEqual(again['profiles']['001']['city'],'本地')
        self.assertEqual(again['profiles']['001']['name'],'本机')
        self.assertEqual(again['directory']['001'],'甲新')
        self.repo.commit(prepare(again,[dict(code='001',values={'city':''})]),'用户')
        self.sync(('001','甲新','河北','新城市'),(code,'甲'))
        last = self.repo.snapshot()
        self.assertEqual(last['profiles']['001']['city'],'')
        self.assertEqual(last['profiles'][code],first['profiles'][code])
        self.assertEqual(last['pending'],[])
        self.assertEqual(self.work.stores(),{})

    def test_fail_and_resume(self):
        with patch('store_reconcile.CHUNK',1),patch('store_reconcile._project',wraps=__import__('store_reconcile')._project) as apply:
            original = apply._mock_wraps
            def run(db,item,*args):
                if item['code']=='B':
                    raise RuntimeError('interrupt')
                return original(db,item,*args)
            apply.side_effect = run
            saved = self.sync(('A','甲'),('B','乙'))
            self.assertFalse(self.repo.snapshot()['association']['result']['done'])
            self.assertEqual(list(self.repo.snapshot()['profiles']),['A'])
        self.assertIn('完成',resume(self.root))
        before = self.repo.snapshot()
        resume(self.root)
        self.assertEqual(set(before['profiles']),{'A','B'})
        self.assertEqual(self.repo.snapshot()['profiles'],before['profiles'])
        self.sync(('C','丙'))
        with self.assertRaises(Conflict):
            resume(self.root,saved['adoption'])

    def test_conflict_and_rebind(self):
        self.bind('甲','A')
        self.sync(('001','店','','','甲'),explicit=True)
        before = load_for_settings(self.root)
        for items in [(('001','店'),('001','异店')),(('001','店','','','乙'),)]:
            with self.assertRaises(ValueError):
                self.sync(*items,explicit=len(items)==1)
            self.assertEqual(load_for_settings(self.root),before)
        with closing(self.work.connect()) as db:
            self.bind('甲','A','2')
            require(db,['001'])
            self.bind('甲','B')
            with self.assertRaises(Conflict):
                require(db,['001'])
            require(db,['0001'])
            self.bind('乙','A')
            with self.assertRaises(Conflict):
                require(db,['001'])
            self.assertIn('冲突',self.repo.snapshot()['association']['blocked'])

    def test_backup_allows_business_commit_then_discards_stale_image(self):
        import sqlite3
        import schema_backup
        with closing(sqlite3.connect(self.work.path, isolation_level=None)) as writer:
            writer.execute("insert into jobs values('2026-12-25','r1','h','t','{}',x'41')")
            original = schema_backup.file_hash
            staged = []

            def on_hash(path):
                digest = original(path)
                if path.name.endswith('incomplete'):
                    staged.append(digest)
                    if len(staged) == 1:
                        writer.execute("update jobs set revision='r2'")
                return digest

            with patch('schema_backup.file_hash', side_effect=on_hash):
                self.sync(('001', '甲'))
            self.assertEqual(len(staged), 2)
            self.assertNotEqual(*staged)
            self.assertEqual(writer.execute('select code,revision from store_profiles').fetchall(), [('001',1)])
            matches = list(self.root.glob('workbench.before-store-links-*.sqlite3'))
            self.assertEqual(len(matches), 1)
            self.assertEqual(original(matches[0]), staged[1])
            with closing(sqlite3.connect(matches[0])) as saved:
                self.assertEqual(saved.execute('select revision from jobs').fetchall(), [('r2',)])
                self.assertEqual(saved.execute("select count(*) from sqlite_schema where name='store_profiles'").fetchone()[0], 0)
            self.assertFalse(list(self.root.glob('*.incomplete*')))

    def test_busy_backup_is_bounded_and_resumable(self):
        import sqlite3
        import schema_backup
        with closing(sqlite3.connect(self.work.path, isolation_level=None)) as writer:
            writer.execute("insert into jobs values('2026-12-25','r1','h','t','{}',x'41')")
            original = schema_backup.file_hash
            def change(path):
                writer.execute("update jobs set revision=revision || 'x'")
                return original(path)
            with patch('schema_backup.file_hash', side_effect=change):
                self.sync(('001', '甲'))
            self.assertEqual(writer.execute('select revision from jobs').fetchall(), [('r1xxx',)])
            self.assertFalse(list(self.root.glob('workbench.before-store-links-*.sqlite3')))
            self.assertFalse(list(self.root.glob('*.incomplete*')))
            self.assertFalse(self.repo.snapshot()['profiles'])
            self.assertIn('完成', resume(self.root))
            self.assertEqual(writer.execute('select code,revision from store_profiles').fetchall(), [('001',1)])

    def test_historical_only_is_not_a_new_store(self):
        with closing(self.work.connect()) as db, db:
            db.execute('CREATE TABLE product_holding_versions(id TEXT,revision INTEGER,payload TEXT)')
            db.execute("""INSERT INTO product_holding_versions VALUES('v',1,'{"store":"00001"}')""")
        self.sync(('0001','甲'))
        snap = self.repo.snapshot(linked=True)
        self.assertEqual(set(snap['profiles']),{'0001'})
        self.assertEqual(snap['pending'][0]['code'],'00001')
        self.assertEqual(snap['pending'][0]['sources'],['旧策略历史'])
        request = [{'code':'00001', 'values':{'name':'经办人确认的历史门店'}}]
        self.assertTrue(prepare(snap,request,mode='create')['errors'])
        self.repo.commit(prepare(snap,request,mode='confirm'), '原编码复核')
        latest=self.repo.snapshot(linked=True)
        self.assertEqual(set(latest['profiles']),{'0001','00001'})
        self.assertNotIn('00001',latest['directory'])
        self.assertTrue(latest['pending'][0]['archived'])
