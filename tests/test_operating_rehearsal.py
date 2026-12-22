"""Rehearsal inputs are additional restrictions on the ordinary offline window."""
import json
from pathlib import Path
import unittest

import test_operating_recovery as fixture
from operating_data.audit import file_digest
from operating_data.locations import MARKER
from operating_data.recovery import backup, restore
from operating_data.rehearsal import validate


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        f = fixture.Recovery()
        f.setUp()
        self.addCleanup(f.doCleanups)
        backup(f.root, f.target, external=[f.external])
        old = restore(f.target, f.new)
        source = f.new/'settings'
        (f.new/'.settings.instances.sqlite3').touch()
        root = self.root = f.base/'closed-rehearsal'
        self.env = {}
        for key, sub in (('REPLENISHMENT_DATA_DIR','settings'), ('LOCALAPPDATA','local'),
                         ('APPDATA','roaming'), ('TEMP','temp'), ('TMP','temp'), ('USERPROFILE','user')):
            (root/sub).mkdir(parents=True, exist_ok=True)
            self.env[key] = str(root/sub)
        self.pack = f.base/'packs'/('backup-'+root.name)
        self.target = f.base/'targets'/('verified-'+root.name)
        self.source = source
        self.marker = f.new/MARKER
        self.paths = list(map(str, (source, self.pack, self.target)))
        identity = dict(job='local-drill', scope='offline-copy-v1')
        for d in (self.pack.parent,self.target.parent):
            d.mkdir()
            (d/'job.lock').write_text(json.dumps(identity))
        self.plan = dict(**identity, paths=self.paths, live_platform=False, activate=False,
                         marker=file_digest(self.marker), batch=old['id'])
        self.write_plan()
        self.args = [str(root),'verified-copy',*self.paths]

    def write_plan(self):
        (self.root/'rehearsal.json').write_text(json.dumps(self.plan))

    def test_preflight_only_validates_and_never_creates_outputs(self):
        before = file_digest(self.source/'workbench.sqlite3')
        self.assertEqual(validate(self.args,self.env),
                         (self.root,'verified-copy',(self.source,self.pack,self.target)))
        self.assertEqual(file_digest(self.source/'workbench.sqlite3'),before)
        self.assertFalse(self.pack.exists() or self.target.exists())

    def test_activated_restore_is_rejected_even_with_updated_marker_digest(self):
        data = json.loads(self.marker.read_text('utf8'))
        data['activated'] = True
        self.marker.write_text(json.dumps(data))
        self.plan['marker'] = file_digest(self.marker)
        self.write_plan()
        with self.assertRaises(ValueError):
            validate(self.args,self.env)

    def test_new_target_only_and_frozen_source_required(self):
        self.target.mkdir()
        with self.assertRaises(ValueError):
            validate(self.args,self.env)
        self.target.rmdir()
        self.plan['marker'] = '0'*64
        self.write_plan()
        with self.assertRaises(ValueError):
            validate(self.args,self.env)

    def test_reject_shared_environment_and_wrong_job(self):
        with self.assertRaises(ValueError):
            validate(self.args,dict(self.env,REPLENISHMENT_DATA_DIR=str(self.source)))
        self.plan['job'] = 'different-job'
        self.write_plan()
        with self.assertRaises(ValueError):
            validate(self.args,self.env)

    def test_paths_cannot_be_supplied_by_manifest_or_cross_wired(self):
        for destination in (str(self.pack.parent.parent/'other'/self.pack.name),
                            str(self.source/self.pack.name),r'\\server\share\backup-closed-rehearsal'):
            with self.assertRaises(ValueError):
                validate([*self.args[:3],destination,self.args[4]],self.env)
        self.plan['activate'] = True
        self.write_plan()
        with self.assertRaises(ValueError):
            validate(self.args,self.env)
