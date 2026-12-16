import copy,os,sqlite3,sys,tempfile,unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import replenishment_plans as p,work_repository as wr,parameter_schema as schema

def value():return {'name':'合成线路','note':'合成测试','stores':[{'code':'B','name':'测试B'},{'code':'A','name':'测试A'},{'code':'C','name':'未到文件'}],'config':schema.standard()}

class Plans(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.work=wr.Repository(Path(self.tmp.name));self.repo=p.Repository(self.work.path)
    def tearDown(self):self.tmp.cleanup()

    def protect(self, version=1):
        with closing(sqlite3.connect(self.work.path)) as db,db:
            self.repo.schema(db)
            db.execute('CREATE TABLE host_format(version INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO host_format VALUES(?)',(version,))
            for table,action in (('replenishment_plans','INSERT'),('replenishment_plans','UPDATE'),
                                 ('replenishment_plans','DELETE'),('replenishment_plan_events','INSERT')):
                db.execute(f"CREATE TRIGGER guard_{table}_{action} BEFORE {action} ON {table} "
                           "WHEN host_writer_version()<>1 BEGIN SELECT RAISE(ABORT,'unsupported writer'); END")

    def events(self):
        with closing(self.work.connect()) as db:
            return [action for action, in db.execute('SELECT action FROM replenishment_plan_events ORDER BY id')]

    def test_protected_save_batch_update_and_delete_include_audit_events(self):
        from parameter_presets import MODE, snapshot
        self.protect()
        created = p.persist(self.work.path,{**value(),'parameter_mode':MODE})
        updated, added = self.repo.save_batch([
            ({**created,'note':'改过的预案'},created),
            ({**value(),'name':'第二个预案','parameter_mode':MODE},None),
        ],expected_snapshot=snapshot(self.work))
        self.assertEqual((updated['id'],updated['revision'],updated['note']),(created['id'],2,'改过的预案'))
        self.repo.delete(added)
        self.assertEqual(self.repo.list(),[updated])
        self.assertEqual(self.events(),['保存','批量导入','批量导入','删除'])

    def test_protected_save_rolls_back_when_audit_event_fails(self):
        self.protect()
        original = self.repo.save(value())
        with closing(self.work.writer()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON replenishment_plan_events "
                       "BEGIN SELECT RAISE(ABORT,'audit write failed'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'audit write failed'):
            self.repo.save({**original,'name':'未提交的修改'},original)
        self.assertEqual(self.repo.list(),[original])
        self.assertEqual(self.events(),['保存'])

    def test_busy_commit_waits_on_same_plan_and_audit_without_replaying(self):
        from parameter_presets import snapshot
        self.protect()
        original = self.repo.save(value())
        audit = p.Repository.event
        with closing(sqlite3.connect(self.work.path)) as reader, patch.object(
                p.Repository, 'event', side_effect=audit) as events:
            def delayed(action):
                reader.execute('BEGIN')
                visible = reader.execute('SELECT id FROM replenishment_plans ORDER BY id').fetchall()
                waits = []
                def progress(message):
                    if '等待提交' in message:
                        # Release a real SQLite read transaction on the first blocked commit.
                        self.assertEqual(reader.execute('SELECT id FROM replenishment_plans ORDER BY id').fetchall(), visible)
                        waits.append(message)
                        reader.rollback()
                result = action(progress)
                self.assertEqual(len(waits), 1)
                return result
            second = delayed(lambda notify: p.persist(
                self.work.path, {**value(), 'name':'周二预案'}, progress=notify))
            updated, added = delayed(lambda notify: self.repo.save_batch([
                ({**second, 'note':'仅改一次'}, second), ({**value(), 'name':'新预案'}, None)],
                expected_snapshot=snapshot(self.work), progress=notify))
            delayed(lambda notify: p.remove(self.work.path, added, progress=notify))
            self.assertEqual(events.call_count, 4)
        self.assertEqual(updated['id'], second['id'])
        self.assertEqual(updated['revision'], 2)
        self.assertEqual({v['id']:v for v in self.repo.list()}, {v['id']:v for v in (original, updated)})
        self.assertEqual(self.events(), ['保存','保存','批量导入','批量导入','删除'])

    def test_commit_timeout_rolls_back_both_plans_and_audit(self):
        import sqlite_write
        self.protect()
        original = self.repo.save(value())
        with closing(sqlite3.connect(self.work.path)) as reader, patch.object(sqlite_write,'BUSY_WAIT',0):
            reader.execute('BEGIN')
            reader.execute('SELECT id FROM replenishment_plans').fetchall()
            with self.assertRaises(sqlite_write.CommitBusy):
                self.repo.save_batch([({**original, 'note':'未保存'}, original), (value(), None)])
        self.assertEqual(self.repo.list(), [original])
        self.assertEqual(self.events(), ['保存'])

    def test_incompatible_host_format_rejects_plan_save(self):
        self.protect(version=77)
        with self.assertRaisesRegex(wr.Conflict,'资料格式超出'):
            self.repo.save(value())
        self.assertEqual(self.repo.list(),[])
        self.assertEqual(self.events(),[])

    def test_values_owned_ordered_and_no_route_budget(self):
        v=value();saved=self.repo.save(v);v['config']['warehouses']['山东仓']=[99,1]
        self.assertNotEqual(self.repo.list()[0]['config'],v['config']);self.assertEqual([i['code'] for i in saved['stores']],['B','A','C'])
        import restock_policy
        self.assertNotIn('budget',saved['config']);self.assertNotIn('route',saved['config']);self.assertIn(restock_policy.KEY,saved['config'])
    def test_conflict_and_delete_never_mutate_owned_snapshot(self):
        saved=self.repo.save(value());snapshot=copy.deepcopy(saved);new=self.repo.save({**saved,'name':'新名字'},saved)
        with self.assertRaises(wr.Conflict):self.repo.save(saved,saved)
        with self.assertRaises(wr.Conflict):self.repo.delete(saved)
        self.repo.delete(new);self.assertEqual(self.repo.list(),[]);self.assertEqual(snapshot,saved)
    def test_duplicate_and_invalid_parameters_reject(self):
        v=value();v['stores'].append(v['stores'][0])
        with self.assertRaises(ValueError):self.repo.save(v)
        v=value();v['config']['parameters']['probability']=2
        with self.assertRaises(ValueError):self.repo.save(v)

class WorkbenchPlans(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        from workbench import Workbench
        self.tmp=tempfile.TemporaryDirectory();self.env=patch.dict(os.environ,REPLENISHMENT_DATA_DIR=self.tmp.name);self.env.start();self.w=Workbench()
        from test_parameter_reload import record
        self.w.work_repository.save_stores({'A':record(6),'B':record(4)})
        self.plan=p.Repository(self.w.work_repository.path).save(value())
    def tearDown(self):
        import shiboken6
        self.w._discard_close=True;self.w.close();self.app.processEvents();shiboken6.delete(self.w);self.env.stop();self.tmp.cleanup()
    def load(self):
        from test_parameter_reload import loaded
        self.w.loaded_ok(loaded())
    def test_before_import_plan_beats_store_default_and_preserves_budget_route(self):
        p.apply(self.w,self.plan);self.assertIsNone(self.w.loaded);self.load()
        self.assertEqual(self.w.selected_codes(),['B','A']);self.assertEqual(self.w.config_for('A'),self.plan['config']);self.assertEqual(self.w.store_ui('A')['mode'],1);self.assertEqual(self.w.store_ui('A')['primary'],'山东仓')
        self.assertIn('未到文件',self.w.plan_note.text());self.assertEqual(self.w.selected_settings('A')['preset']['plan_source']['id'],self.plan['id'])
    def test_recheck_preserves_per_store_adjustment_and_no_shared_objects(self):
        self.load();p.apply(self.w,self.plan);self.w.store_presets['A']['config']['parameters']['moq_days']=3
        self.load();self.assertEqual(self.w.config_for('A')['parameters']['moq_days'],3);self.assertNotEqual(self.w.config_for('B')['parameters']['moq_days'],3)
        self.assertEqual(self.w.active_plan,self.plan);self.assertEqual(self.w.selected_codes(),['B','A'])
    def test_snapshot_survives_plan_delete_and_restore(self):
        p.apply(self.w,self.plan);self.load();snap=self.w.snapshot();p.Repository(self.w.work_repository.path).delete(self.plan)
        self.w.reset_job();self.assertIsNone(self.w.active_plan)
        self.w.restore_job({'day':wr.today(),'saved':'test','payload':snap});self.assertEqual(self.w.active_plan,self.plan);self.assertEqual(self.w.config_for('A'),self.plan['config'])
    def test_legacy_editor_keeps_initial_values_without_exposing_builtin_choice(self):
        from replenishment_plan_ui import Editor
        self.load();d=Editor(self.w)
        try:self.assertEqual(d.config,schema.standard());self.assertEqual(d.sources.currentIndex(),0);self.assertIsNone(d.sources.currentData());self.assertNotIn('系统标准',[d.sources.itemText(i) for i in range(d.sources.count())])
        finally:d.deleteLater()

if __name__=='__main__':unittest.main()
