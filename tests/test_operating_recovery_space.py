"""Preserve byte identity and headroom on a compressed Windows recovery volume."""
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from operating_data import recovery
from operating_data.audit import ReviewRequired, file_digest
from operating_data.locations import MARKER


class CopySpace(unittest.TestCase):
    def setUp(self):
        t=TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base=Path(t.name)
        self.source=self.base/'old/settings'
        self.source.mkdir(parents=True)
        dbfile=self.source/'workbench.sqlite3'
        with closing(sqlite3.connect(dbfile)) as db:
            db.execute('CREATE TABLE saved(x)')
            db.execute('INSERT INTO saved VALUES (1)')
            db.commit()
        self.file=self.source/'archive_export_ui.json'
        self.file.write_bytes(b'{"control":"'+b'0'*2**20+b'"}')
        self.output=self.base/'out'
        self.output.mkdir()
        self.hash=file_digest(self.file)

    @staticmethod
    def compressed(path):
        return bool(getattr(path.stat(),'st_file_attributes',0) & stat.FILE_ATTRIBUTE_COMPRESSED)

    def test_no_replacement_when_destination_already_exists(self):
        p=self.output/'existing'
        p.write_bytes(b'other')
        with self.assertRaises(FileExistsError):
            recovery._copy(self.file,p,None)
        self.assertEqual(p.read_bytes(),b'other')

    def test_headroom_lost_after_preflight_does_not_publish(self):
        pack=self.output/'pack'
        with patch.object(recovery.shutil,'disk_usage',side_effect=[
                SimpleNamespace(free=2**32), SimpleNamespace(free=256)]):
            with self.assertRaisesRegex(ReviewRequired,'可用空间'):
                recovery.backup(self.source,pack)
        self.assertTrue(pack.exists())
        self.assertFalse((pack/'complete.json').exists())
        self.assertFalse((pack/'manifest.json').exists())
        self.assertEqual(file_digest(self.file),self.hash)

    def test_midstream_low_space_cannot_produce_usable_restore(self):
        pack=self.output/'pack'
        recovery.backup(self.source,pack)
        target=self.output/'restore'
        plenty=SimpleNamespace(free=2**32)
        with patch.object(recovery.shutil,'disk_usage',side_effect=[plenty,plenty,SimpleNamespace(free=400)]):
            with self.assertRaisesRegex(ReviewRequired,'空间不足'):
                recovery.restore(pack,target)
        self.assertFalse((target/MARKER).exists())
        self.assertEqual(file_digest(self.file),self.hash)
        self.assertFalse(recovery.restore(pack,self.output/'next')['activated'])

    def test_regular_target_uses_no_windows_control(self):
        if os.name=='nt' and self.compressed(self.output):
            self.skipTest('test root already compressed')
        with patch.object(recovery,'_set_compression') as change:
            self.assertEqual(recovery._copy(self.file,self.output/'copy',None),self.hash)
        change.assert_not_called()

    def compressed_parent(self):
        import ctypes
        from ctypes import wintypes as w
        import subprocess
        api=ctypes.WinDLL('kernel32',use_last_error=True)
        flags=w.DWORD()
        if not api.GetVolumeInformationW(self.output.anchor,None,0,None,None,ctypes.byref(flags),None,0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not flags.value & 16:
            self.skipTest('test filesystem does not support per-file compression')
        subprocess.run([str(Path(os.environ['SystemRoot'])/'System32/compact.exe'),'/C','/Q',str(self.output)],
                       check=True,capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertTrue(self.compressed(self.output))

    @unittest.skipUnless(os.name=='nt','Windows filesystem')
    def test_real_compressed_destination_preserves_policy_after_copy(self):
        self.compressed_parent()
        before=self.file.stat()
        calls=[]
        change=recovery._set_compression

        def tracked(stream,flag):
            calls.append((Path(stream.name),flag,stream.tell()))
            change(stream,flag)

        with patch.object(recovery,'_set_compression',side_effect=tracked):
            a=recovery.backup(self.source,self.output/'pack')
            b=recovery.restore(self.output/'pack',self.output/'restored')
        self.assertEqual(a['id'],b['id'])
        self.assertFalse(b['activated'])
        self.assertEqual(len(calls),len(a['files'])*4)
        for p in (self.output/'pack/settings',self.output/'restored/settings'):
            q=p/self.file.name
            self.assertTrue(self.compressed(p) and self.compressed(q))
            self.assertEqual([(f,pos) for k,f,pos in calls if k==q],[(False,0),(True,before.st_size)])
            self.assertEqual(file_digest(q),self.hash)
            self.assertFalse(q.samefile(self.file))
        self.assertEqual(self.file.stat().st_file_attributes,before.st_file_attributes)
        self.assertEqual(self.file.stat().st_mtime_ns,before.st_mtime_ns)

    @unittest.skipUnless(os.name=='nt','Windows filesystem')
    def test_recompression_disk_full_keeps_backup_and_refuses_activation(self):
        pack=self.base/'valid-pack'
        original=recovery.backup(self.source,pack)
        self.compressed_parent()
        target=self.output/'incomplete'
        change=recovery._set_compression

        def fail(stream,flag):
            if flag:
                raise OSError(errno.ENOSPC,'controlled test')
            change(stream,flag)

        with patch.object(recovery,'_set_compression',side_effect=fail):
            with self.assertRaisesRegex(ReviewRequired,'磁盘空间不足'):
                recovery.restore(pack,target)
        self.assertFalse((target/MARKER).exists())
        self.assertEqual(recovery.preflight(pack),original)
        self.assertEqual(file_digest(self.file),self.hash)
        self.assertFalse(recovery.restore(pack,self.output/'fresh')['activated'])
