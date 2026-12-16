"""Independent checks of remembered filters versus live operational authority."""
from datetime import date
import unittest

from joined_filter import Plan, Field, Rule, Group, FilterError
from joined_fields import columns
from lifecycle_comparison_ui import check_filtered_heads
from order_keys import execution_reference


class ViewContracts(unittest.TestCase):
    def test_replacing_a_document_without_changing_count_is_not_a_valid_export(self):
        original = dict(oid='O', warehouse='山东仓', revision=2, digest='snap', execution_epoch=3, demand_basis='buyer')
        scope = frozenset([execution_reference(original)])
        check_filtered_heads([original], 1, scope)
        for k, v in dict(oid='P', warehouse='河北仓', revision=1, digest='other', execution_epoch=2,
                         demand_basis='amended').items():
            with self.subTest(changed=k), self.assertRaisesRegex(ValueError,'签发修订'):
                check_filtered_heads([{**original, k:v}], 1, scope)
        with self.assertRaisesRegex(ValueError,'数量'):
            check_filtered_heads([],1,scope)

    def test_legacy_headers_do_not_offer_identity_or_credentials(self):
        self.assertEqual(columns(['密码','令牌','手机号','身份证','收件人']),())
        for f in columns(['经办人','地址','手机','配送资料']):
            with self.subTest(f.title), self.assertRaisesRegex(FilterError,'隐私'):
                Plan([f],Group((Rule(f.key,'phrase',('示例',)),))).save('test',1)

    def test_mutual_exclusion_does_not_rewrite_the_union(self):
        wh=Field('wh','仓','enum')
        af=Field('is_live','当前生效','flag')
        same=Group((Rule('wh','in',('山东仓',)),Rule('wh','in',('河北仓',))))
        valid=Rule('is_live','yes')
        plan=Plan([wh,af],Group((same,valid),mode='or'))
        self.assertIn('互斥',plan.advice)
        self.assertTrue(plan.test(dict(wh='山东仓',is_live=True)))
        self.assertIsNone(plan.test(dict(wh=None,is_live=False)))
        self.assertFalse(plan.test(dict(wh='山东仓',is_live=False)))
        self.assertFalse(Plan([wh],Group(same.items,scope='each'),scopes=('row','each')).advice)
        self.assertFalse(Plan([wh],Group(same.items,mode='or')).advice)

    def test_day_range_before_year_one_requires_correction(self):
        with self.assertRaisesRegex(FilterError,'有效日期'):
            Plan([Field('day','日期','date')],Group((Rule('day','days',('5',)),)),as_of=date(1,1,1))

    def test_malformed_preferences_cannot_change_a_query(self):
        from PySide6.QtWidgets import QApplication, QTableWidget
        from joined_filter_ui import FilterBar
        from unittest.mock import patch
        app=QApplication.instance() or QApplication([])
        table=QTableWidget(2,2)
        bar=FilterBar('view-test',[Field('code','编码','code',column=1)],table,table=table)
        bar.apply(Group((Rule('code','in',('001',)),)))
        bar.pref['views']['saved']={**bar.plan.save('view-test',1),'layout':bar.view_layout()}
        bar.apply(Group((Rule('code','in',('003',)),)))
        prior=bar.plan.tree
        bar.pref['views']['saved']['layout']['sort']=['missing',True]
        bar.restore_view('saved')
        self.assertEqual(bar.plan.tree,prior)
        self.assertIn('排序字段已变更',bar.full_summary)
        bar.pref['views']['saved'].pop('layout')
        with patch.object(bar,'persist'):
            bar.restore_view('saved')
        self.assertTrue(bar.plan.test(dict(code='001')))
        self.assertFalse(bar.plan.test(dict(code='003')))
        table.close()
        table.deleteLater()
        app.processEvents()
