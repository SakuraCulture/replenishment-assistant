"""Regression coverage for the independent store archive and its maintenance file."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from threading import Event

from openpyxl import Workbook, load_workbook

import aoxiang_directory
import parameter_schema
import replenishment_plans
import scheduled_replenishment
import store_parameter_import
import store_profiles as profiles
import work_repository
from runtime_support import Cancelled
from store_profile_xlsx import CLEAR, read_edits, write


def directory(root, rows):
    file = root / '门店目录.xlsx'
    book = Workbook()
    book.active.append(('门店编码', '门店名称'))
    for row in rows:
        book.active.append(row)
    book.save(file)
    book.close()
    aoxiang_directory.Directory(root/'aoxiang').save(aoxiang_directory.read_directory(file))


class StoreProfilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = work_repository.Repository(self.root)
        self.profile = profiles.Repository(self.work.path)
        directory(self.root, [('0001', '目录甲店'), ('S2', '目录乙店'), ('S3', '目录丙店')])
        config = store_parameter_import.base()
        config['name'] = '旧配置门店'
        config['ui'].update(primary='河北仓', secondary='山东仓', mode=2, amount='1200')
        config['preset'] = self.work.save_preset('旧参数方案', parameter_schema.standard())
        self.work.save_stores({'0001': config, 'X-CONFIG': config, 'X-BOTH': config})
        plan = replenishment_plans.Repository(self.work.path).save({
            'name': '旧补货预案', 'stores': [
                {'code': '0001', 'name': '目录甲店'}, {'code': 'X-PLAN', 'name': '仅预案门店'},
                {'code': 'X-BOTH', 'name': '预案名称'}],
            'config': parameter_schema.standard()})
        self.scheduled = scheduled_replenishment.Repository(self.work.path)
        self.scheduled.save_schedule({
            'name': '旧安排', 'plan_id': plan['id'], 'kind': 'weekly',
            'weekdays': [0], 'time': '08:30', 'enabled': False})

    def raw_legacy(self):
        tables = ('stores', 'presets', 'replenishment_plans', 'replenishment_plan_events')
        with closing(sqlite3.connect(self.work.path)) as db:
            captured = {name: list(db.execute(f'SELECT * FROM {name} ORDER BY 1')) for name in tables}
        return {**captured, '定时安排': self.scheduled.schedules()}

    def initialize(self):
        return self.profile.commit(self.profile.initialize_plan(), '初始化员')

    def apply(self, code, values, mode='edit'):
        proposal = profiles.prepare(self.profile.snapshot(), [{'code': code, 'values': values}], mode=mode)
        self.assertEqual(proposal['errors'], [])
        return self.profile.commit(proposal, '档案员')

    def template(self, reference=900, prior=None, *, enabled=True):
        return self.profile.save_template({
            'name': 'MINI 参考', 'store_type': 'MINI', 'reference': reference,
            'notes': '测试用额度', 'enabled': enabled}, '模板员', prior)

    def test_identity_init_pending_confirmation_and_legacy_tables(self):
        old = self.raw_legacy()
        snapshot = self.profile.snapshot()
        self.assertEqual(snapshot['profiles'], {})
        pending = {row['code']: row for row in snapshot['pending']}
        self.assertEqual(set(pending), {'X-BOTH', 'X-CONFIG', 'X-PLAN'})
        self.assertTrue(pending['X-CONFIG']['configured'])
        self.assertFalse(pending['X-PLAN']['configured'])
        self.assertEqual(pending['X-PLAN']['plans'], ['旧补货预案'])
        self.assertEqual(pending['X-BOTH']['names'], ['旧配置门店', '预案名称'])
        self.assertEqual({row['code'] for row in self.initialize()}, {'0001', 'S2', 'S3'})
        self.assertTrue(all(not row['province'] for row in self.profile.snapshot()['profiles'].values()))
        changed, = self.apply('0001', {'name': '甲店维护名称', 'province': '山东省'})
        self.assertEqual(self.initialize(), [])
        self.assertEqual(self.profile.snapshot()['profiles']['0001'], changed)
        self.assertEqual(len(self.profile.history('0001')), 2)
        attempt = profiles.prepare(self.profile.snapshot(), [
            {'code': 'X-BOTH', 'values': {'name': '预案名称'}}], mode='create')
        self.assertEqual(len(attempt['errors']), 1)
        self.assertNotIn('X-BOTH', self.profile.snapshot()['profiles'])
        confirmed, = self.apply('X-BOTH', {'name': '业务核定名称'}, 'confirm')
        self.assertEqual(confirmed['code'], 'X-BOTH')
        pending = {row['code']: row for row in self.profile.snapshot()['pending']}
        self.assertEqual(set(pending), {'X-BOTH', 'X-CONFIG', 'X-PLAN'})
        self.assertTrue(pending['X-BOTH']['archived'])
        self.assertTrue(profiles.prepare(self.profile.snapshot(), [
            {'code': 'X-BOTH', 'values': {}}], mode='confirm')['errors'])
        self.assertEqual(self.raw_legacy(), old)

    def test_directory_changes_and_new_targets_keep_local_authority(self):
        from store_profile_query import query, roster, schedule_scopes

        self.initialize()
        old_config = self.raw_legacy()
        v1 = self.profile.save_template({'name': '资金模板', 'store_type': 'MINI', 'reference': 400,
            'funds_reference': '50000.10', 'stockout_reference': '0', 'turnover_reference': '15.5',
            'notes': '', 'enabled': True}, '模板员')
        link = {'id': v1['id'], 'revision': 1}
        self.apply('0001', {'template': link, 'status': '营业中', 'funds_target': '0'})
        snapshot = self.profile.snapshot()
        adopted = profiles.template_adoption(snapshot, link, ('stockout_target', 'turnover_target'))
        self.profile.commit(profiles.prepare(snapshot, [{'code': '0001', 'values': adopted,
            'adopt': dict.fromkeys(adopted, link)}]), '档案员')
        before = self.profile.snapshot()['profiles']['0001']
        self.assertEqual((before['funds_target'], before['target'], before['stockout_target']), ('0', None, '0'))
        self.assertEqual(profiles.target_origins(before)['turnover_target']['revision'], 1)
        self.profile.save_template({**v1, 'reference': 700, 'funds_reference': '80000'}, '模板员', v1)
        directory(self.root, [('0001', '上游更名'), ('S2', '目录乙店'), ('NEW', '待建档新门店')])
        snapshot = self.profile.snapshot()
        self.assertEqual(snapshot['directory_file']['changes'], {
                         'added': ['NEW'], 'changed': ['0001'], 'removed': ['S3']})
        self.assertEqual(snapshot['profiles']['0001'], before)
        self.assertEqual(snapshot['profiles']['S3']['name'], '目录丙店')
        self.assertNotIn('NEW', snapshot['profiles'])
        self.assertEqual(self.raw_legacy(), old_config)
        from timed_task_plan import Plans
        member_plan = next(iter(snapshot['plan_records']))
        Plans(self.work.path).save({'name': '生效排期', 'kind': 'weekly', 'weekdays': [0, 1], 'time': '08:30',
            'enabled': True, 'start': 'restock', 'tasks': [{'id': 'restock', 'kind': 'restock',
                'enabled': True, 'retry': False, 'weekdays': [0], 'presets': {'0': {'id': member_plan}}}]})
        rows = roster(snapshot, schedules=schedule_scopes(self.work.path, snapshot['plan_records']))
        found = query(rows.values(), {'query': '上游更名', 'funds_min': '0', 'funds_max': '0',
                      'primary': '河北仓', 'supply_state': '双仓供货', 'frequency': '每周 1 天'})
        self.assertEqual([row['code'] for row in found], ['0001'])
        self.assertEqual(found[0]['current_template']['reference'], 700)

    def test_independent_reference_target_history_and_combinations(self):
        self.initialize()
        old = self.raw_legacy()
        v1 = self.template()
        v1_ref = profiles.template_reference(v1)
        fields = {'province': '山东省', 'city': '临沂市', 'district': '兰山区', 'store_type': '标准店',
                  'template': v1_ref, 'status': '营业中', 'opened': date(2026, 1, 1).isoformat()}
        unset, = self.apply('0001', fields)
        self.assertIsNone(unset['target'])
        self.assertEqual(profiles.missing(unset), ('target',))
        self.assertEqual(profiles.select([unset], {'unset': True}), [unset])
        self.assertEqual(profiles.select([unset], {'reference_min': '900'}), [unset])
        self.assertEqual(profiles.select([unset], {'target_min': '0'}), [])
        zero, = self.apply('0001', {'target': 0})
        self.assertEqual(profiles.missing(zero), ())
        self.assertEqual(profiles.select([zero], {'target_max': '0', 'unset': True}), [])
        adopted, = self.apply('0001', {'target': unset['template']['reference']})
        self.assertEqual(adopted['effective'], adopted['saved'])
        self.assertEqual(adopted['store_type'], '标准店')
        self.assertEqual(adopted['operator'], '档案员')
        v2 = self.template(800, v1)
        self.assertEqual(v2['revision'], 2)
        self.assertEqual(self.profile.snapshot()['profiles']['0001'], adopted)
        current, = self.apply('0001', {'template': profiles.template_reference(v2), 'store_type': 'MINI'})
        self.assertEqual((current['template']['reference'], current['target']), (800, 900))
        self.assertEqual(self.profile.history('0001')[0], {'before': adopted, 'after': current})
        self.assertEqual([row['after']['reference'] for row in self.profile.history(v1['id'], template=True)],
                         [800, 900])
        selected = profiles.select(self.profile.snapshot()['profiles'].values(), {
            'province': '山东省', 'city': '临沂市', 'district': '兰山区', 'store_type': 'MINI',
            'template': v1['id'], 'status': '营业中', 'target_min': '900', 'target_max': '900',
            'reference_max': '801', 'completeness': '档案完整'})
        self.assertEqual(selected, [current])
        invalid = profiles.prepare(self.profile.snapshot(),
                                   [{'code': 'S2', 'values': {'template': v1_ref}}])
        self.assertFalse(invalid['errors'])
        self.template(800, v2, enabled=False)
        with self.assertRaises(work_repository.Conflict):
            self.profile.commit(invalid, '档案员')
        self.apply('0001', {'district': '高新区'})  # Retain an already pinned disabled version.
        self.assertEqual(self.raw_legacy(), old)

    def test_excel_blank_clear_review_invalid_and_static_scope(self):
        self.initialize()
        self.apply('0001', {'province': '河北省', 'city': '石家庄市', 'district': '旧区', 'target': 90})
        file = self.root/'批量修改.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.title = '门店档案'
        sheet.append(('门店编码', '实际经营省份', '实际经营区县', '单店目标SKU数', '开业日期'))
        sheet.append(('0001', None, CLEAR, 0, datetime(2026, 11, 5)))
        sheet.append(('S2', '山东省', None, -1, None))
        sheet.append(('S3', '山东省', None, None, None))
        sheet.append(('S3', '=1+1', None, None, None))
        book.save(file)
        book.close()
        snapshot = self.profile.snapshot()
        edits, load_errors = read_edits(file, snapshot)
        self.assertEqual([error['row'] for error in load_errors], [4, 5])
        review = profiles.prepare(snapshot, edits)
        self.assertEqual(review['errors'][0]['row'], 3)
        self.assertEqual(review['changes'][0]['difference']['target'], (90, 0))
        self.assertEqual(review['changes'][0]['difference']['district'], ('旧区', ''))
        self.assertEqual(self.profile.snapshot()['profiles']['0001']['district'], '旧区')
        saved, = self.profile.commit(review, '批量维护员')
        self.assertEqual((saved['province'], saved['district'], saved['opened']),
                         ('河北省', '', '2026-11-05'))
        self.assertEqual(self.profile.snapshot()['profiles']['S2']['province'], '')
        self.assertEqual(self.profile.snapshot()['profiles']['S3']['province'], '')
        output = self.root/'静态门店清单.xlsx'
        write(output, [saved], [('经营省份', '河北省'), ('目标SKU最大', '0')])
        with closing(load_workbook(output, read_only=True, data_only=True)) as book:
            self.assertEqual(book.sheetnames, ['门店清单', '筛选依据'])
            self.assertEqual(book['门店清单']['A2'].value, '0001')
            scope = dict(book['筛选依据'].iter_rows(min_row=2, values_only=True))
            self.assertEqual(scope['命中门店数量'], 1)
            self.assertEqual(scope['经营省份'], '河北省')
            self.assertIn('+08:00', scope['导出时间'])
        maintenance = self.root/'维护表.xlsx'
        write(maintenance, [saved])
        self.assertFalse(profiles.prepare(self.profile.snapshot(),
                                          read_edits(maintenance, self.profile.snapshot())[0])['changes'])
        with self.assertRaises(ValueError):
            write(output, [saved], [])

    def test_manual_creation_and_batch_save_use_existing_codes(self):
        self.initialize()
        old = self.raw_legacy()
        code = '001234567890123456'
        row, = self.apply(code, {'name': '已有编码门店'}, mode='create')
        self.assertEqual(row['code'], code)
        snapshot = self.profile.snapshot()
        duplicate = profiles.prepare(snapshot, [{'code': code, 'values': {'name': '不能重复'}}],
                                     mode='create')
        self.assertFalse(duplicate['changes'])
        self.assertTrue(duplicate['errors'])
        values = {'province': '山东省', 'city': '临沂市', 'store_type': '自定义店型', 'target': 750}
        review = profiles.prepare(snapshot, [{'code': key, 'values': values} for key in (code, 'S2')])
        self.assertEqual(len(review['changes']), 2)
        saved = self.profile.commit(review, '批量维护员')
        self.assertEqual([record['revision'] for record in saved], [2, 2])
        for record in saved:
            self.assertTrue(all(record[key]==value for key, value in values.items()))
            self.assertEqual(self.profile.history(record['code'])[0]['after'], record)
        self.assertEqual(self.raw_legacy(), old)

    def test_conflicts_and_cancel_do_not_publish_partial_changes(self):
        self.initialize()
        snapshot = self.profile.snapshot()
        edits = [{'code': code, 'values': {'province': '山东省'}} for code in ('0001', 'S2')]
        proposal = profiles.prepare(snapshot, edits)
        self.apply('S2', {'city': '烟台市'})
        with self.assertRaises(work_repository.Conflict):
            self.profile.commit(proposal, '过时预览')
        self.assertEqual(self.profile.snapshot()['profiles']['0001'], snapshot['profiles']['0001'])
        proposal = profiles.prepare(self.profile.snapshot(), edits)
        cancel = Event()
        cancel.set()
        with self.assertRaises(Cancelled):
            self.profile.commit(proposal, '取消本轮', cancel=cancel)
        self.assertEqual(len(self.profile.history('0001')), 1)

    def test_missing_directory_keeps_existing_archive_available(self):
        self.initialize()
        (self.root/'aoxiang/store-directory.json').unlink()
        snapshot = self.profile.snapshot()
        self.assertTrue(snapshot['directory_error'])
        self.assertEqual(snapshot['pending'], [])
        self.assertEqual(len(snapshot['profiles']), 3)
        self.apply('S2', {'district': '业务补录'})


if __name__ == '__main__':
    unittest.main()
