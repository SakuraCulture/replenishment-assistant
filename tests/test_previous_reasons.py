"""Previous sheet scope is independent of automatic first fill and policy credit."""
import unittest
from copy import deepcopy
import business_pool
import daily_policy
import draft_review
import new_products
import normal_exports
import normal_orders
import preissue
import result_semantics as sem
import review_amounts
import review_filters
from test_business_pool import make
from test_pool_policy_signing import frozen, DAY


def previous(**fields):
    row=make(B='store', AU='山东仓', G='件', BV=12, _must_sell=False, **fields)
    row['_meta']['new_product_source'].update(mode='dynamic',reason='')
    business_pool.prepare(row)
    return row


class Previous(unittest.TestCase):
    def test_raw_days_and_automatic_boundaries(self):
        for n in (None,'',0,29,30,30.5,366):
            with self.subTest(days=n):
                d=previous(N=n,AS=0,_candidate_qty=0,_candidate_amount=0)
                self.assertEqual(review_filters.group(d)=='往期新品',n!=29)
                self.assertEqual(review_amounts.is_new(d),n!=29)
                self.assertEqual(bool(new_products.blocked_reason(d,automatic=True)),bool(n))
                self.assertEqual(sem.order_quantity(d),0)
                self.assertEqual(d['N'],n)

    def test_explicit_only(self):
        d=previous()
        self.assertFalse(new_products.blocked_reason(d))
        self.assertTrue(new_products.blocked_reason(d,automatic=True))
        self.assertTrue(business_pool.lower_block(d))
        base=dict(rows=[d],budget={'enabled':False},store='store')
        changed=new_products.apply(base,{'P':12})
        self.assertEqual(sem.order_quantity(changed['rows'][0]),12)
        self.assertEqual(sem.order_quantity(d),0)
        self.assertEqual(changed['rows'][0]['N'],30)
        self.assertIn('30 天',changed['rows'][0]['_new_stockout_basis'])

    def test_exclusions(self):
        for kw in (dict(L=1),dict(S='禁用'),dict(J=1),dict(K=1),dict(_source='地采商品'),
                   dict(_category='门店耗材'),dict(_signing_block='价格')):
            self.assertFalse(new_products.long_previous(previous(**kw)),kw)
        for source in (dict(admission={'reasons':['门店禁采']}),dict(export_status='停采'),
                       dict(execution_exclusions=['门店拒收']),
                       dict(new_product_source={'state':'排除','reason':'淘汰品'})):
            d=previous()
            d['_meta'].update(source)
            self.assertFalse(new_products.long_previous(d))

    def test_legacy_archive_and_unsigned_scope(self):
        for q in (0,6):
            d=previous()
            d['_business_pool'].pop('previous_scope')
            d.update(_execution_qty=q,_execution_amount=q*2)
            old={'rows':[d],'store':'store'}
            before=deepcopy(old)
            digest=normal_orders.fingerprint(old)
            repeat=preissue.signing_result(old,DAY,signed_digest=digest)
            self.assertEqual([name for name,r in sem.signed_rows(repeat['rows'],None)],
                             ['中心仓动销补货清单'] if q else [])
            new=preissue.signing_result(old,DAY)
            self.assertEqual([name for name,r in sem.signed_rows(new['rows'],None)],['往期新品'])
            self.assertEqual(old,before)
            self.assertEqual(preissue.original(new),before)
            if q==0:
                scoped=preissue.signing_result(old,DAY,restricted={'P'})
                self.assertEqual(list(sem.signed_rows(scoped['rows'],None)),[])

    def test_policy_channels(self):
        for kind,label in [('holding','持有下限'),('extra','额外新增'),('increment','新增数量')]:
            result=frozen(kind=kind,version_reason='本月陈列考核',title='门店丰富度')
            preissue.validate_result(result,DAY)
            row=result['rows'][0]
            note=normal_exports.visible_decision(row)
            for text in ['本月陈列考核','门店丰富度',label+' 13件','政策净增 13','箱规补齐 5']:
                self.assertIn(text,note)
            self.assertFalse(review_amounts.is_new(row))
            self.assertEqual([name for name,r in sem.signed_rows([row],None)],['政策单'])

    def test_edit_restore_and_reduced_credit(self):
        for bulk in (False,True):
            base=frozen()
            edit=dict(quantity=6,reason='调整陈列位')
            if bulk:edit['batch_adjustment']={'mode':'reintroduce'}
            view=draft_review.project(base['rows'][0],edit,{})
            self.assertEqual(normal_exports.visible_decision(view),edit['reason'])
            state=preissue.preview(base,{'A':edit},DAY)
            result=preissue.finalize(state,[x['id'] for x in state['risks']])
            preissue.validate_result(result,DAY)
            row=result['rows'][0]
            self.assertEqual(normal_exports.visible_decision(row),edit['reason'])
            self.assertIn('政策净增 6',sem.explanation(row))
            self.assertNotIn('调整陈列位',normal_exports.visible_decision(preissue.original(result)['rows'][0]))
            row['_preissue']['reason']=''
            self.assertIn('新增数量',normal_exports.visible_decision(row))
            self.assertEqual(daily_policy.contribution(row),6)


    def test_suppressed_recovery_is_not_policy_or_manual_credit(self):
        row=frozen()['rows'][0]
        row.update(AW='极端缺货自动拉回',BO=6,BM='极端恢复错误标识')
        note=sem.explanation(row,signed=True)
        self.assertIn('政策净增 13',note)
        self.assertIn('原模型建议 6 未自动执行',note)
        self.assertNotIn('调整原因未留存',note)
        self.assertNotIn('极端恢复错误标识',note)
        shown=draft_review.project(row,dict(quantity=6,reason='单层陈列'),{})
        note=sem.explanation(shown,signed=True)
        self.assertIn('单层陈列',note)
        self.assertIn('政策净增 6',note)
        self.assertNotIn('按一个出库单位恢复',note)
