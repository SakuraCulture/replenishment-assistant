import unittest
from unittest.mock import patch

import resume_rules as rr


class RuleResume(unittest.TestCase):
    def test_empty_frozen_distinct_from_not_started(self):
        packed = rr.pack({'a':{}, 'b':{}, 'c':{}}, {}, {'a','removed'}, {'c'})
        self.assertEqual(rr.restore(packed, {}), ({'a'},{'c'}))
        self.assertEqual(packed['preparation'], dict(a='frozen',b='pending',c='legacy'))

    def test_legacy_origins(self):
        old = {'a':{}, 'b':{'holiday_scenes':{}}, 'c':{}, 'd':{'product_holding':{}},
               'e':{'daily_policies':[]}}
        states = {key:{} for key in old}
        states['c']['started_at'] = 1.0
        self.assertEqual(rr.restore({'settings':old}, states), (set('bcde'),{'a'}))

    def test_no_side_effect_when_legacy_rules_appear(self):
        for name in rr.OPTIONAL:
            def inject(path, jobs, day):
                jobs['a'][name] = {'late': True}
            basis = {'a':{'budget':0}}
            with patch('policy_progress.attach', side_effect=inject):
                with self.assertRaisesRegex(ValueError, '旧草稿'):
                    rr.prepare(None, basis, ('a',), {'a'}, '2026-12-18')
            self.assertEqual(basis, {'a':{'budget':0}})

    def test_unstarted_only(self):
        basis = {'a':{'budget':0}, 'b':{}, 'c':{}}
        def inject(path,jobs,day):
            self.assertEqual(set(jobs), {'b','c'})
            jobs['c']['daily_policies'] = ['current']
        with patch('policy_progress.attach',side_effect=inject):
            rr.prepare(None, basis, ('b','c'), {'b'}, '2026-12-18')
        self.assertEqual(basis, {'a':{'budget':0}, 'b':{}, 'c':{'daily_policies':['current']}})

    def test_partial_status_cannot_rebind(self):
        for x in (None, {}, {'a':'unknown'}):
            with self.assertRaisesRegex(ValueError, '冻结'):
                rr.restore({'settings':{'a':{}},'preparation':x}, {})
