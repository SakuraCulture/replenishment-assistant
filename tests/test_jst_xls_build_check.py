import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import jst_xls_build_check as check


class EnvironmentTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('xlutils'), 'requires the locked XLS wheels')
    def test_mismatch_or_unimportable_copy_blocks_preflight(self):
        lock = ROOT / 'requirements-win-amd64.lock'
        self.assertEqual(check.check_environment(lock)['interpreter'], sys.executable)
        original = check.metadata.version

        def wrong_version(name):
            return '0.0' if name == 'xlwt' else original(name)

        with patch.object(check.metadata, 'version', wrong_version), self.assertRaisesRegex(ValueError, 'xlwt 版本不符'):
            check.check_environment(lock)
        with patch.dict(sys.modules, {'xlutils.copy': None}), self.assertRaisesRegex(ValueError, 'from xlutils.copy'):
            check.check_environment(lock)


@unittest.skipUnless(importlib.util.find_spec('PyInstaller'), 'requires the build environment')
class EmbeddedModuleTests(unittest.TestCase):
    def archive(self, temp, names):
        from PyInstaller.archive.writers import CArchiveWriter, ZlibArchiveWriter
        entries = [(n, n+'.py' if n.endswith('.copy') else n+'/__init__.py', 'PYMODULE') for n in names]
        inner = temp / 'modules.pyz'
        ZlibArchiveWriter(str(inner), entries, {n:compile('pass', n, 'exec') for n in names})
        outer = temp / '补货助手.exe'
        CArchiveWriter(str(outer), [('modules.pyz',str(inner),False,'z')], 'python312.dll')
        return outer

    def test_real_archive_list_and_missing_package_or_submodule(self):
        names = (*check.PACKAGES, 'xlutils.copy')
        for missing in (None, *names):
            with self.subTest(missing=missing), TemporaryDirectory() as scratch:
                folder = Path(scratch)
                exe = self.archive(folder,[n for n in names if n != missing])
                report = folder / 'report.json'
                args = ['check','executable',str(exe),'--report',str(report)]
                with patch.object(sys,'argv',args):
                    if missing:
                        errors = io.StringIO()
                        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
                            check.main()
                        self.assertNotEqual(exit_status.exception.code,0)
                        self.assertIn(missing,errors.getvalue())
                        self.assertFalse(report.exists())
                    else:
                        check.main()
                        result=json.loads(report.read_text('utf-8'))['main_exe']
                        self.assertEqual(set(result['required_entries']),set(names))
