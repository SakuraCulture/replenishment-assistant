from unittest import TestCase
import openpyxl
import order_analytics as analytics
import order_analytics_exports as reports
from joined_filter import Rule,Group,pack
import test_order_analytics as setup


class Queries(TestCase):
    def setUp(self):
        self.data=setup.AnalyticsTests()
        self.data.setUp()
        self.addCleanup(self.data.tearDown)
        self.path=self.data.path

    def report(self,**query):
        return analytics.collect_overview(self.path,dict(self.data.spec,joined_filter=query))

    def test_no_crossed_details_and_exact_facts(self):
        rules=Group((Rule('warehouse','in',('河北仓',)),Rule('sku','in',('0001',))))
        query=dict(detail=pack(rules))
        report=self.report(**query)
        self.assertEqual(len(report['heads']),1)
        self.assertEqual(report['rows'][0]['quantities']['signed'],24)
        self.assertEqual(report['rows'][0]['warehouse'],'河北仓')
        self.assertEqual(len(analytics.collect_view(self.path,report,'full')['rows']),1)
        analytics.validate_basis(self.path,report)
        self.assertTrue(analytics.validate_snapshot(self.path,report))
        target=self.data.root/'chosen.xlsx'
        out=reports.export(self.path,report,target,'detail')
        self.assertEqual(out['rows'],1)
        book=openpyxl.load_workbook(target,read_only=True)
        self.addCleanup(book.close)
        rows=list(book['全量商品五段'].values)
        self.assertEqual(len(rows),2)
        self.assertIn('0001',rows[1])

    def test_group_is_not_a_line(self):
        base=analytics.collect_overview(self.path,self.data.spec)
        import analytics_stage_totals as stages
        by_key=stages.display_index(base['rows'])
        expected=by_key[('T',)]['ALL'].quantity[1]
        self.assertTrue(expected>24)
        expr=pack(Group((Rule('quantity_signed','ge',(str(expected),)),)))
        store=self.report(level='store',summary=expr)
        self.assertEqual(len(store['heads']),2)
        self.assertEqual(len(self.report(level='warehouse',summary=expr)['heads']),0)
        scoped=analytics.collect_view(self.path,store,'full',[store['heads'][0]['number']])
        self.assertEqual(len(scoped['heads']),1)
        self.assertTrue(scoped['rows'])
        self.assertFalse(self.report(level='store',summary=expr,
            detail=pack(Group((Rule('warehouse','in',('河北仓',)),))))['rows'])
        self.assertTrue(self.report(level='store',summary=pack(Group((Rule('quantity_return','missing'),))))['rows'])
