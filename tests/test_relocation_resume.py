"""Regression tests for offline migration, using only synthetic private directories."""
import errno
import json
import os
import sqlite3
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import data_location as location
import data_location_progress as view
import data_relocation as move
import relocation_access as access
import relocation_checkpoint as copies
import test_data_location as fixture
from runtime_support import Cancelled


class ResumeTests(unittest.TestCase):
    prepare = fixture.DataLocation.prepare
    business = fixture.DataLocation.business

    def setUp(self):
        fixture.DataLocation.setUp(self)
        self.file=self.source/'zzz.bin'
        self.file.write_bytes(b'A'*(3*copies.BLOCK))
        self.cookie=self.source/'settings/jst_catalog_sync/browsers/sd/User Data/Cookies'
        self.cookie.write_bytes(b'private')

    def interrupted(self):
        plan=self.prepare()
        original=move.Progress.tick
        def interrupt(prog, amount=0, **kwargs):
            if prog.phase=='COPYING' and amount==copies.BLOCK and (Path(plan['stage'])/'zzz.bin').is_file():
                raise OSError('STOP_DURING_COPY')
            return original(prog,amount,**kwargs)
        with patch.object(move.Progress,'tick',interrupt):
            with self.assertRaisesRegex(OSError,'STOP_DURING_COPY'):move.apply(plan)
        self.assertEqual(move.status()['state'],'FAILED')
        self.assertTrue(move.status()['resumable'])
        self.assertEqual(move.resume_plan(),plan)
        self.assertIsNone(location.config())
        self.assertEqual(self.business(),self.before)
        self.assertEqual((Path(plan['stage'])/'zzz.bin').stat().st_size,copies.BLOCK)
        return plan

    def test_resume_and_cancel_keep_operation_id_reuse_prefix_and_prevent_double_apply(self):
        plan=self.interrupted()
        self.assertEqual(self.prepare(),plan)
        move.cancel(plan)
        self.assertEqual(self.prepare(),plan)
        result=move.apply(plan)
        stats=result['copy_stats']
        self.assertEqual(result['phase'],'COMPLETED')
        self.assertEqual(stats['prefix_bytes'],copies.BLOCK)
        self.assertGreater(stats['reused_files'],3)
        # Both Chinese filenames sort after zzz.bin and had not started.
        following=sum((self.target/name).stat().st_size for name in ('河北仓.xlsx','山东仓.xlsx'))
        self.assertEqual(stats['copied_files'],3)
        self.assertEqual(stats['written_bytes'],2*copies.BLOCK+following)
        self.assertEqual(self.file.read_bytes(),b'A'*(3*copies.BLOCK))
        self.assertEqual(self.business(self.target),self.before)
        with self.assertRaisesRegex(ValueError,'重复执行'):move.apply(plan)
        self.assertEqual(move.status()['phase'],'COMPLETED')
        self.assertEqual(len(list(self.target.parent.glob('*.zip'))),1)

    def test_changed_facts_rechecked_replaced_partial_and_removed_stale_files_not_activated(self):
        plan=self.interrupted();stage=Path(plan['stage'])
        self.file.write_bytes(b'B'*(3*copies.BLOCK))
        self.cookie.write_bytes(b'changed')
        (stage/'AI接入/binding.json').write_bytes(b'tamper')
        (self.source/'AI接入/extra.txt').write_text('new')
        (self.source/'settings/analysis-store/original.xlsx').unlink()
        with sqlite3.connect(self.work.path) as db:db.execute("UPDATE normal_orders SET number='LATEST'")
        db.close()
        expected=self.business()
        result=move.apply(self.prepare())
        self.assertEqual(result['phase'],'COMPLETED')
        self.assertGreaterEqual(result['copy_stats']['retained'],4)
        self.assertEqual(self.business(self.target),expected)
        self.assertEqual((self.target/'zzz.bin').read_bytes(),b'B'*(3*copies.BLOCK))
        self.assertEqual(self.cookie.read_bytes(),b'changed')
        self.assertEqual((self.target/'AI接入/binding.json').read_bytes(),b'synthetic-registration')
        self.assertEqual((self.target/'AI接入/extra.txt').read_text(),'new')
        self.assertFalse((self.target/'settings/analysis-store/original.xlsx').exists())
        move.verify_archive(result['archive'],plan)

    def test_unknown_foreign_file_not_merged_or_deleted(self):
        plan=self.interrupted();stage=Path(plan['stage'])
        unknown=stage/'external.txt';unknown.write_bytes(b'keep')
        with self.assertRaisesRegex(ValueError,'未知'):self.prepare()
        self.assertEqual(unknown.read_bytes(),b'keep')
        self.assertFalse(self.target.exists())

    def test_substituted_stage_and_hardlinks_are_not_used(self):
        plan=self.interrupted();stage=Path(plan['stage'])
        saved=stage.with_name('original');stage.rename(saved);stage.mkdir()
        with self.assertRaisesRegex(ValueError,'不符'):self.prepare()
        stage.rmdir();saved.rename(stage)
        os.link(stage/'zzz.bin',self.root/'foreign')
        with self.assertRaisesRegex(ValueError,'身份'):self.prepare()
        self.assertEqual((self.root/'foreign').read_bytes(),b'A'*copies.BLOCK)
        self.assertIsNone(location.config())

    def test_verified_target_rolled_back_before_pointer_can_continue(self):
        plan=self.prepare()
        with patch('directory_links.create',side_effect=OSError('STOP_AFTER_RENAME')):
            with self.assertRaisesRegex(OSError,'STOP_AFTER_RENAME'):move.apply(plan)
        self.assertTrue(self.target.is_dir())
        self.assertEqual(self.prepare(),plan)
        result=move.apply(plan)
        self.assertEqual(result['phase'],'COMPLETED')
        self.assertTrue(result['copy_stats']['reused_files'])
        self.assertEqual(self.business(self.target),self.before)

    @unittest.skipUnless(os.name=='nt','Windows range locks')
    def test_reserved_bytes_roundtrip_across_unaligned_chunks_and_after_release(self):
        file=self.source/'guard-section.bin'
        data=b'F'*5000+bytes(range(256))*2+b'E'*999
        file.write_bytes(data)
        with patch.object(access,'PENDING_BYTE',5000):
            with access.sqlite_lock_bytes(file),access.reading(file) as f:
                class Guarded:
                    name=file
                    tell=f.tell
                    seek=f.seek
                    def read(self,n):
                        if n and f.tell()<5512 and f.tell()+n>5000:
                            raise AssertionError('physical overlap with the protected interval')
                        return f.read(n)
                reader=Guarded()
                for first,length in [(0,5000),(4999,2),(5000,512),(4995,530),(5200,1024),(5512,1)]:
                    f.seek(first)
                    self.assertEqual(access.block(reader,length),data[first:first+length])
                    self.assertEqual(f.tell(),first+length)
            with self.assertRaisesRegex(ValueError,'锁区在复制期间发生变化'):
                with access.sqlite_lock_bytes(file):
                    file.write_bytes(data[:5000]+bytes(512)+data[5512:])
            with access.reading(file) as f:
                f.seek(5000)
                self.assertEqual(access.block(f,512),bytes(512))

    def test_active_writer_protection_held_during_copy(self):
        plan=self.prepare()
        original=move._copy
        def protected(*args):
            other=sqlite3.connect(self.work.path,timeout=.01)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):
                    other.execute('BEGIN IMMEDIATE')
            finally:other.close()
            return original(*args)
        with patch.object(move,'_copy',protected):
            self.assertEqual(move.apply(plan)['phase'],'COMPLETED')

    def test_late_target_changes_abort_even_after_last_source_check(self):
        old=move.pin_backup
        def tamper(plan):
            value=old(plan)
            (self.target/'zzz.bin').write_bytes(b'corrupt')
            return value
        with patch.object(move,'pin_backup',tamper):
            with self.assertRaisesRegex(ValueError,'发生变化'):move.apply(self.prepare())
        self.assertIsNone(location.config());self.assertEqual(self.business(),self.before)

    def test_precheck_denied_does_not_leave_prepared_operation_or_test_files(self):
        original=Path.open
        for part,text in [('data.tmp','写入搬迁临时目录'),('.zip.partial','写入恢复归档所在目录'),('Cookies','读取原资料')]:
            def guard(p,*args,**kwargs):
                if p.name.endswith(part):raise PermissionError(errno.EACCES,'test',str(p))
                return original(p,*args,**kwargs)
            with patch.object(access,'DELAYS',()),patch.object(Path,'open',guard),self.assertRaisesRegex(ValueError,text):
                self.prepare()
            self.assertFalse(list(self.target.parent.glob('.relocation-check-*')))
            self.assertIsNone(move.status());self.assertIsNone(location.config())

    def test_transient_after_preflight_resumes_without_restarting_move(self):
        plan=self.prepare()
        original=Path.open
        failures=[]
        def guard(p,*args,**kwargs):
            if p.name=='Cookies' and args==('rb',) and len(failures)<2:
                failures.append(str(p));raise PermissionError(errno.EACCES,'occupied',str(p))
            return original(p,*args,**kwargs)
        with patch.object(access,'DELAYS',(0,0)),patch.object(Path,'open',guard):result=move.apply(plan)
        self.assertEqual(result['phase'],'COMPLETED')
        self.assertEqual(result['access']['retries'],2)
        self.assertEqual(result['access']['recovered'],1)
        self.assertEqual(result['nonce'],plan['nonce'])

    def test_cancel_during_retry_does_not_publish(self):
        token=threading.Event()
        def notify(message):
            if '自动重试' in message:token.set()
        def fail(*_):raise PermissionError(errno.EACCES,'occupied')
        with patch.object(Path,'open',fail),access.session(notify,token),self.assertRaises(Cancelled):
            access.preflight_read(self.cookie)
        self.assertIsNone(move.status())

    def test_unverified_archive_pending_not_presented_as_available_and_not_overwritten(self):
        plan=self.prepare()
        with patch.object(move,'verify_archive',side_effect=OSError('CRC')):value=move.apply(plan)
        self.assertFalse(value['archive_verified'])
        self.assertFalse(Path(plan['archive']).exists())
        self.assertEqual(view.presentation(value)['index'],4)
        self.assertNotIn('.zip',view.result_text(value))
        with self.assertRaisesRegex(ValueError,'归档'):move.prepare(self.target,self.root/'third')
        self.assertTrue(Path(plan['backup']).exists())
        result=move.retry_cleanup()
        self.assertTrue(result['archive_verified'])
        self.assertEqual(result['nonce'],plan['nonce'])
        self.assertEqual(move.retry_cleanup(),result)

    def test_archive_verified_cleanup_denied_preserves_recovery_and_retries_only_cleanup(self):
        original=Path.unlink;plan=self.prepare()
        def locked(p,*a,**kw):
            if p.name=='Cookies' and plan['nonce'] in str(p):raise PermissionError(errno.EACCES,'occupied',str(p))
            return original(p,*a,**kw)
        with patch.object(access,'DELAYS',()), patch.object(Path,'unlink',locked):value=move.apply(plan)
        self.assertTrue(value['archive_verified'])
        self.assertEqual(view.presentation(value)['index'],5)
        self.assertIn('已核验',view.result_text(value))
        self.assertEqual(value['phase'],'CLEANUP_PENDING')
        saved=Path(value['archive']);stamp=saved.stat().st_mtime_ns
        self.assertEqual(move.retry_cleanup()['phase'],'COMPLETED')
        self.assertEqual(stamp,saved.stat().st_mtime_ns)
        self.assertEqual(self.business(self.target),self.before)

    def test_pending_archive_replaced_requires_full_recheck(self):
        plan=self.prepare()
        original=Path.unlink
        def locked(p,*args,**kw):
            if plan['nonce'] in str(p) and p.name=='Cookies':raise PermissionError(errno.EACCES,'occupied',str(p))
            return original(p,*args,**kw)
        with patch.object(access,'DELAYS',()),patch.object(Path,'unlink',locked):
            status=move.apply(plan)
        self.assertTrue(status['archive_verified'])
        saved=Path(status['archive'])
        original_zip=saved.with_suffix('.saved')
        saved.rename(original_zip)
        saved.write_bytes(b'unrelated')
        self.assertFalse(move.status()['archive_verified'])
        self.assertNotIn('.zip',view.result_text(move.status()))
        with self.assertRaises(move.zipfile.BadZipFile):move.retry_cleanup()
        self.assertEqual(saved.read_bytes(),b'unrelated')
        self.assertTrue(any(Path(plan['backup']).rglob('Cookies')))
        saved.unlink()
        original_zip.rename(saved)
        self.assertEqual(move.retry_cleanup()['phase'],'COMPLETED')
        self.assertEqual(self.business(self.target),self.before)
