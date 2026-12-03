"""Portable preference persistence checks; no Qt or business input needed."""
import json,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import export_settings as settings

class ExportSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.config=self.root/'settings'/settings.FILENAME;self.target=self.root/'门店 导出';self.target.mkdir()
    def tearDown(self):self.tmp.cleanup()
    def test_first_read_has_no_write(self):
        self.assertEqual(settings.load(self.config),'');self.assertFalse(self.config.parent.exists())
    def test_save_reload_unicode_and_clear(self):
        settings.save(self.config,str(self.target));self.assertEqual(settings.load(self.config),str(self.target.resolve()));self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')),{'schema':1,'default_export_directory':str(self.target.resolve()),'monthly_new_sheet_editable':False});self.assertEqual(list(self.target.iterdir()),[])
        settings.save(self.config,'');self.assertEqual(settings.load(self.config),'');self.assertTrue(self.target.exists())
    def test_editability_defaults_to_read_only_and_round_trips(self):
        database=self.config.parent/'workbench.sqlite3'
        self.assertFalse(settings.monthly_new_sheet_editable(database))
        self.config.parent.mkdir()
        old={'schema':1,'default_export_directory':str(self.target)}
        self.config.write_text(json.dumps(old),encoding='utf-8')
        self.assertEqual(settings.load_preferences(self.config),settings.Preferences(str(self.target),False))
        self.config.write_text(json.dumps({**old,'monthly_new_sheet_editable':'true'}),encoding='utf-8')
        self.assertFalse(settings.monthly_new_sheet_editable(database))
        for editable in (True,False):
            settings.save(self.config,str(self.target),monthly_new_sheet_editable=editable)
            self.assertIs(settings.monthly_new_sheet_editable(database),editable)
            self.assertEqual(settings.load(self.config),str(self.target.resolve()))
    def test_saved_sheet_permissions_survive_a_directory_only_update(self):
        database = self.config.parent/'workbench.sqlite3'
        self.assertEqual(settings.issued_protection_for(database), settings.DEFAULT_ISSUED_PROTECTION)
        custom = {**settings.DEFAULT_ISSUED_PROTECTION, 'lock_structure': False,
                  '本月新品': settings.QUANTITY_ONLY, '中心仓动销补货清单': settings.READ_ONLY}
        settings.save(self.config, str(self.target), issued_protection=custom)
        self.assertEqual(settings.issued_protection_for(database), custom)
        self.assertTrue(settings.monthly_new_sheet_editable(database))
        settings.save(self.config, '')
        self.assertEqual(settings.issued_protection_for(database), custom)
        before = self.config.read_bytes()
        with self.assertRaisesRegex(ValueError, '签发单保护设置格式'):
            settings.save(self.config, '', issued_protection={**custom, 'lock_structure': 'false'})
        self.assertEqual(self.config.read_bytes(), before)

    def test_invalid_directory_keeps_previous(self):
        settings.save(self.config,str(self.target));before=self.config.read_bytes();file=self.root/'file';file.write_text('original')
        for path in ('relative',str(self.root/'missing'),str(file)):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):settings.save(self.config,path)
                self.assertEqual(self.config.read_bytes(),before)
    def test_unwritable_directory_rejected(self):
        settings.save(self.config,str(self.target));before=self.config.read_bytes()
        with patch('export_settings.tempfile.TemporaryFile',side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(ValueError,'不可写'):settings.save(self.config,str(self.target))
        self.assertEqual(self.config.read_bytes(),before)
    def test_replace_failure_keeps_config_and_cleans_temp(self):
        settings.save(self.config,str(self.target));before=self.config.read_bytes()
        with patch('export_settings.os.replace',side_effect=PermissionError('locked')):
            with self.assertRaises(PermissionError):settings.save(self.config,'')
        self.assertEqual(self.config.read_bytes(),before);self.assertEqual(list(self.config.parent.iterdir()),[self.config])
    def test_corrupt_and_unknown_schema_not_rewritten(self):
        self.config.parent.mkdir()
        for value in ('not json','[]','{"schema":2,"default_export_directory":""}','{"schema":true,"default_export_directory":""}','{"schema":1,"default_export_directory":"relative"}'):
            self.config.write_text(value,encoding='utf-8');before=self.config.read_bytes()
            with self.assertRaises(ValueError):settings.load(self.config)
            self.assertEqual(self.config.read_bytes(),before)
    def test_removed_folder_does_not_destroy_preference(self):
        settings.save(self.config,str(self.target));self.target.rmdir();saved=settings.load(self.config)
        with self.assertRaisesRegex(ValueError,'不存在'):settings.validate(saved)
        self.assertEqual(saved,settings.load(self.config))
    def test_other_config_files_untouched(self):
        self.config.parent.mkdir();other=self.config.parent/'workbench.json';other.write_bytes(b'{"preserved":true}')
        settings.save(self.config,str(self.target));self.assertEqual(other.read_bytes(),b'{"preserved":true}')

if __name__=='__main__':unittest.main()
