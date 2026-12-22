"""Portable batch stock contract; all data generated in isolated SQLite/Excel."""
import copy
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from decimal import Decimal

import test_jst as fixture
import jst_orders as j
import jst_batches as b
import jst_exports as ex
import warehouse_catalog as wc
import work_repository as wr
from workbench_writer import Writer


class Batches(unittest.TestCase):
    def setUp(self):
        self.f=fixture.Service();self.f.setUp();self.path=self.f.path;self.h=self.f.h
    def tearDown(self):self.f.tearDown()
    def new(self,heads=None,stock=100):
        return b.preview_new(self.path,heads or [self.h],{'河北仓':fixture.catalog(stock=stock)})
    def balance(self,bid):
        with closing(sqlite3.connect(self.path)) as db:
            c=b.context(db,bid);stock=c['stocks']['河北仓']['catalog']['items']['0001']['可用数']
            return Decimal(str(stock))-b.reservations(db,bid,'河北仓').get('0001',Decimal(0))
    def test_same_batch_order_quantities_and_idempotence(self):
        h=self.f.second_store();p=self.new([h,self.h]);r=b.execute(self.path,p)
        self.assertFalse(r['errors']);self.assertEqual([j.get(self.path,g)['summary']['quantity'] for g in r['generated']],['40','60'])
        self.assertEqual(self.balance(r['batch_id']),0)
        again=b.execute(self.path,p);self.assertEqual(again['generated'],r['generated']);self.assertEqual(self.balance(r['batch_id']),0)

    def test_missing_catalog_is_not_a_confirmed_shortage_even_when_replayed(self):
        catalog=fixture.catalog()
        catalog['items']['0002']=dict(catalog['items'].pop('0001'),商品编码='0002')
        catalog['revision']=wc.revision(catalog['items'])
        plan=b.preview_new(self.path,[self.h],{'河北仓':catalog})
        self.assertTrue(plan['payload']['plans'][0]['summary']['issues'])
        first=b.execute(self.path,plan,accept_issues=True)
        seen=list(first['zero'])
        self.assertEqual(seen,[self.h['number']])
        for receipt in (first,b.execute(self.path,plan,True),b.recover_batch(self.path,first['batch_id'])):
            self.assertFalse(receipt['generated'] or receipt['errors'])
            self.assertEqual(list(receipt['zero_review']),seen)
            self.assertIn('分配待核 1 张',b.receipt_summary(receipt))
            self.assertNotIn('分配为零',b.receipt_summary(receipt))
            self.assertIn('重新分配',b.review_instructions(receipt))
        valid=b.execute(self.path,self.new(stock=100))
        self.assertEqual(len(valid['generated']),1,valid)
        self.assertNotIn('待核',b.receipt_summary(valid))
        self.assertEqual(self.balance(valid['batch_id']),60)
        recovered=b.recover_batch(self.path,valid['batch_id'])
        self.assertEqual(recovered['generated'],valid['generated'])
        self.assertFalse(recovered['zero_review'])
        self.assertEqual(self.balance(valid['batch_id']),60)

    def test_verified_zero_shows_no_false_work_on_recovery(self):
        receipt=b.execute(self.path,self.new(stock=0))
        for r in (receipt,b.recover_batch(self.path,receipt['batch_id'])):
            self.assertEqual(r['zero'],[self.h['number']])
            self.assertEqual(r['zero_review'],{})
            self.assertIn('分配为零 1 张',b.receipt_summary(r))
            self.assertNotIn('待核',b.receipt_summary(r))
            self.assertNotIn('可在本批核对和导出',r.get('message',''))

    def test_overlapping_confirmations_persist_one_set_of_quantities(self):
        from concurrent.futures import ThreadPoolExecutor
        second=self.f.second_store();plan=self.new([self.h,second]);boundary=threading.Barrier(2)
        original=j.commit
        def commit_together(*args,**kwargs):
            boundary.wait(10)
            return original(*args,**kwargs)
        with patch.object(j,'commit',commit_together),ThreadPoolExecutor(2) as pool:
            pending=[pool.submit(b.execute,self.path,plan) for _ in range(2)]
            first,repeated=(f.result(20) for f in pending)
        self.assertFalse(first['errors']);self.assertFalse(repeated['errors'])
        self.assertEqual(repeated['generated'],first['generated'])
        self.assertEqual([j.get(self.path,g)['summary']['quantity'] for g in first['generated']],['40','60'])
        self.assertEqual(self.balance(first['batch_id']),0)
    def test_new_batch_does_not_subtract_old_unlocked_or_locked(self):
        p=self.new();r=b.execute(self.path,p);h=self.f.second_store();gid=r['generated'][0]
        frozen=copy.deepcopy(j.get(self.path,gid))
        for locked in (False,True):
            if locked:j.lock(self.path,[gid])
            q=self.new([h],80);self.assertEqual(q['payload']['plans'][0]['summary']['quantity'],'80')
        second=b.execute(self.path,q);self.assertFalse(second['errors']);self.assertEqual(self.balance(r['batch_id']),60)
        self.assertEqual(self.balance(second['batch_id']),0);self.assertEqual(j.get(self.path,gid),frozen)
    def test_withdrawn_order_uses_its_new_batch_snapshot_even_with_old_executions(self):
        other = self.f.second_store()
        initial = b.execute(self.path, self.new([self.h, other], stock=120))
        self.assertFalse(initial['errors'])
        with closing(sqlite3.connect(self.path)) as db:
            original_gid = j.active(db, self.h)
            other_gid = j.active(db, other)
        j.lock(self.path, [other_gid])
        with closing(sqlite3.connect(self.path)) as db, db:
            j.release_generation(db, self.h, original_gid, initial['batch_id'], '合成已核实未发送',
                                 evidence={'lookup': {'exact_absence': True}})

        preview = self.new(stock=75)
        row = preview['payload']['plans'][0]['rows'][0]
        self.assertEqual((row['stock'], row['before'], row['quantity']), ('75', '75', '40'))
        snapshot = preview['payload']['new_batch']['stocks']['河北仓']
        self.assertNotIn('reserve_other_orders', snapshot)

        # Simulate a paused batch saved by the previous version.
        snapshot['reserve_other_orders'] = True
        preview['digest'] = j.digest(preview['payload'])
        b.register(self.path, preview)
        batch_id = preview['payload']['batch_id']
        resumed = b.preview_existing(self.path, batch_id)
        row = resumed['payload']['plans'][0]['rows'][0]
        self.assertEqual((row['stock'], row['before'], row['quantity']), ('75', '75', '40'))
        result = b.execute(self.path, resumed)
        self.assertFalse(result['errors'])
        self.assertEqual(self.balance(batch_id), 35)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(j.active(db, other), other_gid)
        self.assertEqual(self.balance(initial['batch_id']), 40)

    def test_cancel_and_queue_tick_cannot_resurrect(self):
        import jst_tasks
        p=self.new();r=b.execute(self.path,p);gid=r['generated'][0]
        j.cancel_generated(self.path,[gid],'未使用')
        self.assertEqual(self.balance(r['batch_id']),100)
        jst_tasks.drain(self.path,self.f.f.root/'settings')
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(j.active(db,self.h))
        self.assertEqual(self.balance(r['batch_id']),100)
        rejected=b.execute(self.path,p);self.assertTrue(rejected['errors'])
    def test_correction_subset_replaces_only_batch_selected(self):
        h=self.f.second_store();p=self.new([self.h,h]);r=b.execute(self.path,p)
        old=[j.get(self.path,g) for g in r['generated']]
        correction=b.preview_existing(self.path,r['batch_id'],[self.h],True)
        self.assertEqual(correction['payload']['plans'][0]['summary']['quantity'],'40')
        new=b.execute(self.path,correction);self.assertFalse(new['errors']);self.assertEqual(self.balance(r['batch_id']),0)
        self.assertEqual([j.get(self.path,g) for g in r['generated']],old)
        repeated=b.execute(self.path,correction);self.assertFalse(repeated['errors']);self.assertEqual(self.balance(r['batch_id']),0)
    def test_pause_resume_uses_frozen_stock_after_new_global_catalog(self):
        h=self.f.second_store();p=self.new([self.h,h]);stop=threading.Event()
        def progress(v):
            if getattr(v,'business_event',None):stop.set()
        r=b.execute(self.path,p,progress=progress,cancel=stop);self.assertTrue(r['cancelled'])
        self.f.refresh(1000)
        resumed=b.continue_batch(self.path,r['batch_id']);self.assertFalse(resumed['errors'])
        self.assertEqual(j.get(self.path,resumed['generated'][0])['summary']['quantity'],'60')
    def test_first_failure_prevents_later_consumption(self):
        h=self.f.second_store();p=self.new([self.h,h])
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("CREATE TRIGGER fail_t BEFORE INSERT ON jst_generations WHEN NEW.oid='oid' BEGIN SELECT RAISE(ABORT,'injected'); END")
        r=b.execute(self.path,p);self.assertEqual(r['generated'],[]);self.assertEqual(self.balance(r['batch_id']),100)
        with closing(sqlite3.connect(self.path)) as db,db:db.execute('DROP TRIGGER fail_t')
        resumed=b.continue_batch(self.path,r['batch_id']);self.assertEqual([j.get(self.path,g)['summary']['quantity'] for g in resumed['generated']],['40','60'])
    def test_temporary_reader_at_twelfth_commit_keeps_full_batch_in_order(self):
        heads = [self.h] + [self.f.second_store(f'U{i:02}', f'测试门店 {i:02}') for i in range(1, 29)]
        stock = 40 + 27 * 80 + 60
        preview = b.preview_new(self.path, heads, {'河北仓': fixture.catalog(stock=stock)}, manual_order=True)
        planned = preview['payload']['plans']
        saved = []
        busy_codes = []
        original_commit = Writer.commit

        def report(update):
            notice = getattr(update, 'business_event', None)
            if notice:
                saved.append(notice['gid'])

        def commit_with_reader(writer):
            if len(saved) != 11 or busy_codes:
                return original_commit(writer)
            with closing(sqlite3.connect(self.path)) as reader:
                # Keep an actual SQLite read transaction open for the first COMMIT attempt.
                reader.execute('BEGIN')
                reader.execute('SELECT count(*) FROM jst_batch_members').fetchone()
                try:
                    return original_commit(writer)
                except sqlite3.OperationalError as exc:
                    busy_codes.append(exc.sqlite_errorcode)
                    raise

        with patch.object(Writer, 'commit', commit_with_reader):
            result = b.execute(self.path, preview, progress=report)

        self.assertEqual(busy_codes, [sqlite3.SQLITE_BUSY])
        self.assertEqual(len(result['generated']), 29, result['errors'][:1])
        self.assertFalse(result['errors'])
        self.assertEqual(result['generated'], saved)
        self.assertEqual(saved, [p['gid'] for p in planned])
        rows = [j.get(self.path, gid)['rows'][0] for gid in saved]
        self.assertEqual([row['quantity'] for row in rows], ['40'] + ['80'] * 27 + ['60'])
        self.assertEqual([row['before'] for row in rows[1:]], [row['after'] for row in rows[:-1]])
        self.assertEqual(self.balance(result['batch_id']), 0)
        with closing(sqlite3.connect(self.path)) as db:
            batch = b.context(db, result['batch_id'])
            self.assertEqual(batch['status'], 'complete')
            self.assertEqual([member['status'] for member in batch['members']], ['done'] * 29)
            self.assertEqual(db.execute('SELECT count(*) FROM jst_steps').fetchone()[0], 29)
        replay = b.continue_batch(self.path, result['batch_id'])
        self.assertEqual(replay['generated'], saved)

    def test_commit_timeouts_retry_then_keep_original_batch_receipts(self):
        heads = [self.h, self.f.second_store(), self.f.second_store('V', '第三店')]
        preview = b.preview_new(self.path, heads, {'河北仓': fixture.catalog(stock=180)}, manual_order=True)
        original_commit = Writer.commit
        saved = []
        busy = []
        faults = {1:1, 2:2}

        def report(update):
            if event := getattr(update, 'business_event', None):
                saved.append(event['gid'])

        def commit_with_reader(writer):
            index = len(saved)
            if getattr(writer, '_workbench_timing', {}).get('operation') != 'jst.allocation' or not faults.get(index):
                return original_commit(writer)
            faults[index] -= 1
            with closing(sqlite3.connect(self.path)) as reader:
                reader.execute('BEGIN')
                reader.execute('SELECT count(*) FROM jst_batch_members').fetchone()
                try:
                    return original_commit(writer)
                except sqlite3.OperationalError as exc:
                    busy.append((index,exc.sqlite_errorcode))
                    raise

        with patch('sqlite_write.BUSY_WAIT',0), patch.object(Writer,'commit',commit_with_reader):
            partial = b.execute(self.path,preview,progress=report)
        self.assertEqual(busy,[(1,sqlite3.SQLITE_BUSY),(2,sqlite3.SQLITE_BUSY),(2,sqlite3.SQLITE_BUSY)])
        self.assertEqual(len(saved),2)
        self.assertEqual(partial['generated'],saved)
        self.assertEqual(partial['commit_state'],'partial')
        self.assertIn('请继续原批',partial['errors'][0]['error'])
        self.assertEqual(self.balance(partial['batch_id']),60)
        resumed = b.continue_batch(self.path,partial['batch_id'])
        self.assertEqual(resumed['batch_id'],partial['batch_id'])
        self.assertEqual(len(resumed['generated']),1)
        self.assertEqual(j.get(self.path,resumed['generated'][0])['summary']['quantity'],'60')
        self.assertEqual(b.recover_batch(self.path,partial['batch_id'])['generated'],saved+resumed['generated'])
        self.assertEqual(self.balance(partial['batch_id']),0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jst_steps').fetchone(),(3,))

    def test_export_receipt_waits_for_a_separate_process_on_the_same_file(self):
        allocation = b.execute(self.path,self.new())
        gid, = allocation['generated']
        ready = self.path.parent/'writer-ready'
        release = self.path.parent/'writer-release'
        code = '''import sys,time
from pathlib import Path
from catalog_write_lock import lock_file
from sqlite_identity import host_folder,identity
db,ready,release=map(Path,sys.argv[1:])
with lock_file(host_folder()/'workbench-write-locks'/(identity(db)[0]+'.lock')):
    ready.touch()
    deadline=time.monotonic()+10
    while not release.exists() and time.monotonic()<deadline:
        time.sleep(.02)
    assert release.exists()
'''
        child = subprocess.Popen([sys.executable,'-c',code,str(self.path),str(ready),str(release)],
                                 cwd=Path(wr.__file__).resolve().parent,
                                 creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        waits = []
        def report(update):
            if '等待同一资料库' in str(update):
                waits.append(str(update))
                release.touch()
        try:
            deadline = time.monotonic()+5
            while not ready.exists() and child.poll() is None and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertTrue(ready.exists())
            receipt = ex.export_checked(self.path,[gid],self.path.parent/'queue-exports',progress=report)
            self.assertEqual(len(waits),1)
            self.assertEqual([row['gid'] for row in receipt['files']],[gid])
            self.assertFalse(receipt['remaining'])
            self.assertEqual(child.wait(timeout=4),0)
        finally:
            release.touch()
            if child.poll() is None:
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=4)

    def test_old_queued_task_requires_explicit_batch(self):
        import jst_tasks
        self.assertEqual(jst_tasks.drain(self.path,self.f.f.root/'settings'),[])
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(j.active(db,self.h))
    def test_preview_does_not_write_or_consume(self):
        self.new();self.assertEqual(b.listing(self.path),[])
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(j.active(db,self.h))

    def test_new_preview_rechecks_shared_version_and_original_batch_uses_frozen_stock(self):
        h=self.f.second_store();repo=wc.Repository(self.path.parent)
        repo.save(fixture.catalog(stock=100))
        stale=b.preview_new(self.path,[h])
        original=b.preview_new(self.path,[self.h])
        original_id=original['payload']['batch_id'];b.register(self.path,original)
        repo.save(fixture.catalog(stock=8628))
        before=b.listing(self.path)
        with self.assertRaisesRegex(wr.Conflict,'当前仓资料已刷新'):b.execute(self.path,stale)
        self.assertEqual(b.listing(self.path),before)
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(j.active(db,h))
        resumed=b.preview_existing(self.path,original_id)
        self.assertEqual(resumed['payload']['plans'][0]['rows'][0]['stock'],'100')
        result=b.execute(self.path,resumed)
        self.assertEqual(j.get(self.path,result['generated'][0])['summary']['quantity'],'40')
        fresh=b.preview_new(self.path,[h]);row=fresh['payload']['plans'][0]['rows'][0]
        self.assertEqual((row['stock'],row['quantity']),('8628','80'))

    def test_legacy_warehouse_resolution_is_read_only_until_current_publication(self):
        import os,time
        repo=wc.Repository(self.path.parent)
        old=fixture.catalog(stock=12)
        file=self.path.parent/'warehouse_catalogs/河北仓.json'
        wc.atomic_json(file,old);yesterday=time.time()-86400;os.utime(file,(yesterday,yesterday))
        saved_bytes=file.read_bytes();self.f.refresh(408)
        snapshots,versions=repo.snapshots()
        self.assertEqual(snapshots['河北仓']['items']['0001']['可用数'],408)
        self.assertTrue(versions['河北仓'].startswith('legacy:'))
        self.assertEqual(file.read_bytes(),saved_bytes)
        repo.save(fixture.catalog(stock=8628),expected_digest=versions['河北仓'])
        self.f.refresh(500)
        self.assertEqual(j.catalogs(self.path)['河北仓']['catalog']['items']['0001']['可用数'],8628)

    def test_global_refresh_does_not_stale_batch_export_or_change_cells(self):
        import jst_results as results
        from test_jst_results import cells
        p=self.new();r=b.execute(self.path,p);gid=r['generated'][0]
        first=ex.export_checked(self.path,[gid],self.f.f.root/'first')['files'][0]['path']
        self.f.refresh(20)
        second=ex.export_checked(self.path,[gid],self.f.f.root/'second')['files'][0]['path']
        self.assertEqual(cells(first),cells(second))
        data=results.read(self.path,self.f.f.root/'cache.sqlite3',self.h['day'],batch_id=r['batch_id'])
        self.assertEqual(data['counts']['ready'],1);self.assertEqual(self.balance(r['batch_id']),60)

    def test_next_batch_pause_then_original_resume(self):
        h=self.f.second_store();p=self.new();b.register(self.path,p)
        q=self.new([h],60);second=b.execute(self.path,q)
        self.assertEqual(j.get(self.path,second['generated'][0])['summary']['quantity'],'60')
        self.assertEqual(b.listing(self.path)[1]['status'],'paused')
        first=b.continue_batch(self.path,p['payload']['batch_id'])
        self.assertEqual(j.get(self.path,first['generated'][0])['summary']['quantity'],'40')

    def test_cancel_after_register_persists_pause_before_queue_tick(self):
        p=self.new();e=threading.Event();register=b.register
        def registered(*a,**k):
            out=register(*a,**k);e.set();return out
        from runtime_support import Cancelled
        with patch.object(b,'register',registered),self.assertRaises(Cancelled):b.execute(self.path,p,cancel=e)
        self.assertEqual(b.listing(self.path)[0]['status'],'paused');self.assertEqual(b.drain(self.path),[])
        self.assertEqual(len(b.continue_batch(self.path,p['payload']['batch_id'])['generated']),1)

    def test_cancel_pending_blocks_inflight_and_allows_explicit_new_batch(self):
        p=b.register(self.path,self.new());bid=p['payload']['batch_id']
        self.assertEqual(b.cancel_unfinished(self.path,bid,'不再使用'),1)
        with self.assertRaises(wr.Conflict):b.execute(self.path,p)
        self.assertEqual(b.drain(self.path),[])
        self.assertEqual(len(b.execute(self.path,self.new())['generated']),1)

    def two_warehouse_preview(self):
        import order_lifecycle as lc
        h=self.f.second_store()
        # Add an independent signed SD head using the existing fixture contract.
        with closing(sqlite3.connect(self.path)) as db,db:
            raw=db.execute('SELECT payload FROM normal_revisions WHERE oid=?',(h['oid'],)).fetchone()[0]
            import normal_orders as no
            value=no.decode(raw,db)
            for row in value['result']['rows']:
                if row.get('E')=='0001':row['AU']='山东仓'
            db.execute('UPDATE normal_revisions SET payload=?,digest=? WHERE oid=?',(no.encode(value, db),no.fingerprint_owned(value['result'],value.get('new_focus')),h['oid']))
        # Use normal lifecycle APIs so source rows/units remain validated.
        targets=lc.current_targets(self.path);sd=next(x for x in targets if x['store']=='U' and x['warehouse']=='山东仓')
        self.f.f.h=sd;self.f.f.save('return',[{'门店编码':'U','供货仓':'山东仓','商品编码':'0001','门店确认数量':80}]);self.f.f.h=self.h
        return b.preview_new(self.path,[self.h,sd],{'河北仓':fixture.catalog(stock=100),'山东仓':fixture.catalog('山东仓',stock=70)})

    def test_two_warehouses_same_sku_are_independent(self):
        p=self.two_warehouse_preview()
        r=b.execute(self.path,p);self.assertFalse(r['errors'])
        self.assertEqual([j.get(self.path,g)['summary']['quantity'] for g in r['generated']],['40','70'])

    def test_deleted_order_is_removed_from_members_and_locked_usage_kept(self):
        import data_maintenance as dm
        h=self.f.second_store();p=self.new([self.h,h]);r=b.execute(self.path,p);j.lock(self.path,[r['generated'][0]])
        dm.execute(self.path,dm.prepare(self.path,[self.h]),True)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(len(b.context(db,r['batch_id'])['members']),1)
        self.assertEqual(self.balance(r['batch_id']),0)

    def test_return_zero_does_not_leave_active_queue_loop(self):
        p=self.new();b.register(self.path,p)
        self.f.f.save('return',[{'门店确认数量':0}])
        receipt=b.drain(self.path)
        self.assertIn('无要货',receipt[0]['error']);self.assertEqual(b.listing(self.path)[0]['status'],'paused')

    def test_current_admission_still_blocks_new_batch(self):
        import warehouse_catalog as wc
        c=fixture.catalog();c['items']['0001']['商品标签']='二类医疗';c['revision']=wc.revision(c['items']);wc.Repository(self.path.parent).save(c)
        plan=self.new();self.assertEqual(plan['payload']['plans'][0]['summary']['quantity'],'0')
        result=b.execute(self.path,plan,True);self.assertFalse(result['generated']);self.assertEqual(self.balance(result['batch_id']),100)

    def test_resume_uses_current_restrictions_and_keeps_frozen_stock(self):
        repo=wc.Repository(self.path.parent)
        for status, tag, reason in [('禁用','','该仓商品禁用'),('停采','','该仓商品禁用'),
                                    ('备用','日配','商品标签日配'),('备用','二类医疗','二类医疗资质')]:
            with self.subTest(status=status,tag=tag):
                repo.save(fixture.catalog())
                plan=self.new();bid=plan['payload']['batch_id'];b.register(self.path,plan);b.pause(self.path,bid)
                live=fixture.catalog(stock=8628,step=24,price=8);live['items']['0001'].update(商品状态=status,商品标签=tag)
                live['revision']=wc.revision(live['items']);repo.save(live)
                resumed=b.preview_existing(self.path,bid);record=resumed['payload']['plans'][0]
                self.assertEqual(record['catalog']['revision'],fixture.catalog()['revision'])
                self.assertEqual(record['summary']['quantity'],'0')
                self.assertIn(reason,record['rows'][0]['reason'])
                self.assertEqual(self.balance(bid),100)
                b.cancel_unfinished(self.path,bid,'结束合成场景')

    def test_cancel_unplaced_first_order_releases_only_its_batch_quantity(self):
        second=self.f.second_store();plan=self.new([self.h,second]);stop=threading.Event()
        def pause_after_first(event):
            if getattr(event,'business_event',None):stop.set()
        first=b.execute(self.path,plan,progress=pause_after_first,cancel=stop)
        self.assertTrue(first['cancelled']);self.assertEqual(len(first['generated']),1)
        bid=first['batch_id']
        self.assertEqual(self.balance(bid),60)
        j.cancel_generated(self.path,first['generated'],'已核实未下单')
        self.assertEqual(self.balance(bid),100)
        resumed=b.continue_batch(self.path,bid)
        self.assertFalse(resumed['errors'])
        self.assertEqual(j.get(self.path,resumed['generated'][0])['summary']['quantity'],'80')


if __name__=='__main__':unittest.main()
