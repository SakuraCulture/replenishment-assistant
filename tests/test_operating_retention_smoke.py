"""The affirmative Windows acceptance path must never take a release target from its caller."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from operating_retention_smoke import IsolatedFiles, identity
from operating_data import retention
from operating_data.recovery import backup, restore


class PrivateSample(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.folder = Path(home.name).resolve()
        self.manual = self.folder / 'settings' / 'business.xlsx'
        self.manual.parent.mkdir()
        self.manual.write_bytes(b'untouched')
        self.proof = identity(self.manual)

    def tearDown(self):
        self.assertEqual(self.proof, identity(self.manual))
        self.assertEqual([self.manual], list(self.manual.parent.iterdir()))

    def test_only_new_directory_created_and_no_overwrite(self):
        with patch('operating_retention_smoke.secrets.token_hex', return_value='a' * 20):
            trial = IsolatedFiles(self.folder)
            self.assertEqual(trial.root, self.folder / ('qa-only-' + 'a' * 20) / 'settings')
            with self.assertRaises(FileExistsError):
                IsolatedFiles(self.folder)
        self.assertNotEqual(self.manual.parent, trial.root)

    def prepare(self):
        trial = IsolatedFiles(self.folder)
        trial.seed()
        backup(trial.root, trial.pack)
        restore(trial.pack, trial.copy)
        trial.swap(5)
        queue = retention.preview(trial.root, trial.copy)
        self.assertEqual(2, len(queue['items']))
        self.assertEqual(3, len(queue['protected']))
        by_sha = {x['sha']: x for x in queue['items']}
        return trial, {i: by_sha[trial.born[i][-1]] for i in (2, 6)}

    def test_only_known_origin_and_preview_identity(self):
        t, entries = self.prepare()
        item = entries[2]
        t.eligible(item, 2)
        for n in (1, 3, 4, 5, 6, 7):
            with self.assertRaises(AssertionError):
                t.eligible(item, n)
        for field, value in [('platform', 'jst'), ('sha', 'a' * 64), ('scope', 'other'),
                             ('relpath', str(self.manual)), ('dataset', entries[6]['dataset']),
                             ('purpose', 'stockout_analysis')]:
            with self.subTest(field=field), self.assertRaises(AssertionError):
                t.eligible(dict(item, **{field: value}), 2)

    def test_same_content_new_identity_is_ineligible(self):
        t, entries = self.prepare()
        t.eligible(entries[6], 6)
        t.swap(6)
        self.assertEqual(identity(t.files[6])[-1], t.born[6][-1])
        with self.assertRaises(AssertionError):
            t.eligible(entries[6], 6)
        current = retention.preview(t.root, t.copy)
        self.assertEqual([entries[2]['id']], [row['id'] for row in current['items']])
        self.assertEqual(4, len(current['protected']))

    def test_backup_change_invalidates_preconfirmation(self):
        t, entries = self.prepare()
        (t.copy / 'settings' / entries[2]['relpath']).write_bytes(b'changed-in-fixture')
        with self.assertRaises(AssertionError):
            t.eligible(entries[2], 2)
        self.assertEqual(t.born[2], identity(t.files[2]))

    def test_swap_never_touches_positive_or_protected_controls(self):
        t, _ = self.prepare()
        for n in (1, 2, 3, 4):
            with self.assertRaises(AssertionError):
                t.swap(n)
            self.assertEqual(t.born[n], identity(t.files[n]))
        with self.assertRaises(AssertionError):
            t.swap(5)
