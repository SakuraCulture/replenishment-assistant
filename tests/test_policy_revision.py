"""Version continuity through the existing daily, reservation and scheduling contracts."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import daily_policy
import policy_calculation
import policy_execution
import policy_progress as progress
import policy_revision as revision
import special_plans as plans
import special_schedule as schedule
import special_settlement as settlement
import special_waves as waves
from tools.special_fixture import definition, setup
from work_repository import Conflict


class PolicyRevision(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = setup(Path(folder.name)/'revision', n=2)
        plans.set_enabled(self.path, 'policy', True)

    def raw(self, goals, *, daily=True):
        raw = definition(self._testMethodName, list(dict.fromkeys(s for s,_,_,_ in goals)), [
            dict(store=s, sku=sku, id=s+'-'+sku, target=str(qty),
                 **({'goal_type':kind} if daily else {'unit':'件'})) for s,sku,qty,kind in goals],
            **({'mode':plans.LINE_PLAN,'execution':'daily'} if daily else {}))
        now = plans.instant(plans.now())
        raw.update(start=(now-timedelta(days=2)).isoformat(),end=(now+timedelta(days=3)).isoformat())
        return raw

    def publish(self, goals=None, *, daily=True):
        raw = self.raw(goals or [('A','FAIR',20,'新增数量')],daily=daily)
        return self.read(plans.publish(self.path,raw,'验收'))

    def read(self, key, version=None):
        with plans.connection(self.path) as db:
            return plans.read(db,key,version)

    def revise(self, before, after, **kwargs):
        return self.read(plans.publish(self.path,after,'验收',plan=before['plan'],
                                        expected=before['version'],reason='经营需求调整',**kwargs))

    def history(self, body, *, quantity=8, paid=True, received=True, day=None, baseline=0, extra=0,
                linked=True):
        line = body['lines'][0]
        today=plans.instant(plans.now()).date()
        head = dict(store=line['store'],warehouse=line['warehouse'],
                    day=day or (today-timedelta(days=1)).isoformat(),number='BH-测试原单',
                    policy_paid=paid,policy_received=received, policy_state='分配完毕' if linked else '待关联 PO')
        facts = {line['sku']:dict(signed=quantity,daily=baseline,increment=extra,targets=[
            dict(id=line['id'],plan=body['plan'],version=body['version'],warehouse=line['warehouse'],unit=line['unit'],
                 kind=revision.policy_kind(body,line),remaining=line['target'],observed=2)])}
        stage='分配完毕' if linked else '签发'
        with (patch.object(progress,'stages',return_value=(stage,{line['sku']:quantity})),
              patch.object(progress,'signed',return_value=facts)):
            return list(progress.head_events(None,head,None,plan=body['plan']))

    def verify_change(self, new_quantity, gap, excess):
        before=self.publish()
        draft=deepcopy(before)
        draft['lines'][0]['target']=str(new_quantity)
        with patch.object(progress,'history',return_value=self.history(before)):
            changes,totals,orders=revision.describe(self.path,before,draft)
            current=self.revise(before,draft)
            frozen=self.freeze(current)['A'][0]
        self.assertEqual(changes[0]['gap'],str(gap))
        self.assertEqual(Decimal(frozen['used']),8)
        self.assertEqual(totals['超目标覆盖'],excess)
        self.assertEqual(orders,{'BH-测试原单':(1,'分配完毕')})
        self.assertEqual(self.read(before['plan'],1),before)

    def freeze(self, body):
        with plans.connection(self.path) as db:
            values=progress.freeze(db,body['stores'],plans.now()[:10])
        return {store:[r for r in rows if r['plan']==body['plan']] for store,rows in values.items()
                if any(r['plan']==body['plan'] for r in rows)}

    def test_increase_after_partial_execution(self):
        self.verify_change(30,22,0)

    def test_consumables_cannot_publish_or_create_new_special_packages(self):
        from warehouse_catalog import Repository, revision as catalog_revision

        before = self.publish([('A','FAIR',4,'新增数量')], daily=False)
        warehouse = before['lines'][0]['warehouse']
        repository = Repository(Path(self.path).parent)
        catalog = repository.catalogs()[warehouse]
        catalog['items']['FAIR']['分类'] = '门店耗材'
        catalog['revision'] = catalog_revision(catalog['items'])
        repository.save(catalog)

        for kind in ('policy', 'opening'):
            raw = dict(self.raw([('A','FAIR',4,'新增数量')], daily=False), kind=kind)
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, '门店耗材仅可通过物料单.*FAIR'):
                plans.publish(self.path, raw, '验收')
        preview = waves.preview(self.path, before['plan'])['view']
        self.assertEqual(preview['packets'], [])
        self.assertEqual(preview['rows'][0]['reason'], '门店耗材仅可通过物料单处理')
        self.assertEqual(self.read(before['plan'], 1), before)

    def test_decrease_after_partial_execution(self):
        self.verify_change(12,4,0)

    def test_lower_than_history_shows_zero_and_excess(self):
        self.verify_change(6,0,1)

    def test_remove_executed_product_keeps_original_facts(self):
        before=self.publish([('A','FAIR',20,'新增数量'),('A','HOLD',10,'持有下限')])
        self.check_removed(before)

    def test_remove_executed_store_keeps_original_facts(self):
        before=self.publish([('A','FAIR',20,'新增数量'),('B','HOLD',10,'持有下限')])
        self.check_removed(before)

    def check_removed(self,before):
        raw=deepcopy(before)
        raw['lines'][0]['target']='0'
        with patch.object(progress,'history',return_value=self.history(before)):
            rows, totals, orders=revision.describe(self.path,before,raw)
            after=self.revise(before,raw)
            frozen=self.freeze(after)
        self.assertEqual(totals['取消'],1)
        self.assertTrue(orders)
        self.assertEqual(rows[0]['coverage'],'8')
        self.assertFalse(any(r['id']=='A-FAIR' for values in frozen.values() for r in values))
        self.assertEqual(self.read(before['plan'],1),before)

    def test_add_store_and_product_leaves_existing_coverage(self):
        before=self.publish()
        new=self.raw([('A','FAIR',20,'新增数量'),('B','BOX',12,'额外新增')])
        with patch.object(progress,'history',return_value=self.history(before)):
            result=self.freeze(self.revise(before,new))
        self.assertEqual([Decimal(result[s][0]['used']) for s in ('A','B')],[8,0])

    def test_holding_uses_current_position(self):
        before=self.publish([('A','HOLD',20,'持有下限')])
        revised=dict(before,lines=[dict(before['lines'][0],target='18')])
        with patch.object(progress,'history',return_value=self.history(before)):
            lines,_,_=revision.describe(self.path,before,revised)
            target=self.freeze(self.revise(before,revised))['A'][0]
        d={'AU':'山东仓','_source':'资料匹配','_meta':{'blocking':[]},'BD':1,'V':1,'K':5,'L':8,
           '_candidate_qty':0,'_execution_qty':0}
        proposal=daily_policy._target(target,d)
        self.assertEqual(proposal['remaining'],5)
        self.assertEqual(lines[0]['gap'],'待计算')

    def test_extra_only_inherits_policy_net_addition(self):
        before=self.publish([('A','HOLD',20,'额外新增')])
        with patch.object(progress,'history',return_value=self.history(before,quantity=12,baseline=10,extra=2)):
            outcome=self.freeze(self.revise(before,before))['A'][0]
        self.assertEqual(Decimal(outcome['used']),2)

    def test_target_type_change_with_prior_credit_is_held(self):
        before=self.publish()
        revised=dict(before,lines=[dict(before['lines'][0],goal_type='额外新增')])
        with patch.object(progress,'history',return_value=self.history(before)):
            rows,_,_=revision.describe(self.path,before,revised)
            outcome=self.freeze(self.revise(before,revised))['A'][0]
        self.assertEqual(rows[0]['gap'],'待核')
        self.assertIn('类型',outcome['hold'])
        self.assertEqual(outcome['used'],'0')

    def test_target_type_change_when_previous_coverage_zero_is_usable(self):
        before=self.publish()
        revised=dict(before,lines=[dict(before['lines'][0],goal_type='额外新增')])
        with patch.object(progress,'history',return_value=self.history(before,quantity=0)):
            outcome=self.freeze(self.revise(before,revised))['A'][0]
        self.assertEqual((outcome['kind'],outcome['hold'],outcome['used']),('extra','','0'))

    def test_supply_change_uses_new_route_and_holds_in_flight_original(self):
        before=self.publish()
        revised=dict(before,lines=[dict(before['lines'][0],warehouse='河北仓')])
        current=self.revise(before,revised)
        self.assertEqual(self.freeze(current)['A'][0]['warehouse'],'河北仓')
        events=self.history(before,paid=False,received=False,linked=False,day=plans.now()[:10])
        with patch.object(progress,'history',return_value=events):
            outcome=self.freeze(current)['A'][0]
        self.assertIn('归属变更',outcome['hold'])
        self.assertEqual(self.read(before['plan'],1)['lines'][0]['warehouse'],'山东仓')

    def test_same_day_verified_po_counts_and_replaceable_signature_does_not(self):
        before=self.publish()
        after=self.revise(before,before)
        for confirmed, expected in ((True,8),(False,0)):
            events=self.history(before,paid=confirmed,received=False,linked=confirmed,day=plans.now()[:10])
            with patch.object(progress,'history',return_value=events):
                self.assertEqual(Decimal(self.freeze(after)['A'][0]['used']),expected)

    def test_revision_preserves_unsigned_claim_stock_and_version(self):
        before=self.publish([('C','K1',4,'')],daily=False)
        generated,=waves.claim(self.path,waves.preview(self.path,before['plan']))
        with plans.connection(self.path) as db:
            package=settlement.package(db,generated['head']['oid'])
            used=waves.commitments(db,before['plan'])[0]['C-K1']
        revised=dict(before,lines=[dict(before['lines'][0],target='6')])
        rows,_,affected=revision.describe(self.path,before,revised)
        self.assertIn('已分配',affected[package['number']][1])
        after=self.revise(before,revised)
        self.assertEqual(rows[0]['gap'],'2')
        orders,_,_=policy_execution.load(self.path,after)
        self.assertEqual([(r['number'],r['versions']) for r in orders],[(package['number'],{1})])
        with plans.connection(self.path) as db:
            self.assertEqual(used,waves.commitments(db,before['plan'])[0]['C-K1'])
            self.assertEqual(package,settlement.package(db,package['oid']))

    def test_legacy_type_conversion_with_claim_is_stopped(self):
        before=self.publish([('D','K2',4,'')],daily=False)
        waves.claim(self.path,waves.preview(self.path,before['plan']))
        with self.assertRaisesRegex(ValueError,'已有分配占用'):
            self.revise(before,dict(before,mode='持有下限'))
        self.assertEqual(self.read(before['plan']),before)

    def test_draft_requires_same_base_and_has_no_execution_effect(self):
        before=self.publish()
        key,found=revision.load_draft(self.path,before['plan'],1,'验收')
        self.assertIsNone(found)
        draft=revision.save_draft(self.path,key,before['plan'],1,{'target':30},'验收')
        self.assertEqual(self.freeze(before)['A'][0]['chosen'],'20')
        with self.assertRaises(Conflict):
            revision.save_draft(self.path,key,before['plan'],1,{},'验收')
        self.revise(before,before,draft=(key,draft['sha']))
        self.assertIsNone(revision.load_draft(self.path,key,2,'验收')[1])
        with self.assertRaises(Conflict):
            revision.save_draft(self.path,key,before['plan'],1,{},'验收')

    def test_approve_pause_resume_and_terminate_affect_only_future_execution(self):
        before=self.publish()
        paused=self.revise(before,dict(before,execution_state='已暂停'))
        self.assertFalse(self.freeze(paused))
        resumed=self.revise(paused,dict(paused,execution_state='执行中'))
        self.assertEqual(self.freeze(resumed)['A'][0]['version'],3)
        ended=self.revise(resumed,dict(resumed,execution_state='已终止',
                                       lines=[dict(resumed['lines'][0],target='0')]))
        self.assertFalse(self.freeze(ended))
        self.assertEqual(self.read(ended['plan'],1),before)

    def test_scheduled_scope_does_not_expand_and_keeps_original_ticket(self):
        before=self.publish([('A','BOX',12,'')],daily=False)
        source=waves.preview(self.path,before['plan'])
        due=(plans.instant(plans.now())+timedelta(hours=1)).isoformat()
        schedule.register(self.path,source,due=due)
        raw=self.raw([('A','BOX',24,''),('A','K1',2,'')],daily=False)
        after=self.revise(before,raw)
        scheduled=[r for r in schedule.dispatch(self.path) if r[0]==before['plan']]
        self.assertEqual(scheduled[0][2],'待复核')
        chosen=schedule.review_scope(after,source['view'])
        self.assertEqual(chosen,['A-BOX'])
        updated=waves.preview(self.path,before['plan'],selection=chosen)
        schedule.register(self.path,updated,due=due)
        current, original=schedule.records(self.path,before['plan'])
        self.assertEqual((current[1]['view']['version'],original[1]['view']['version']),(2,1))
        self.assertEqual(original[2],'原安排已留档')

    def test_confirming_revised_timed_scope_links_original_ticket_to_new_run(self):
        before=self.publish([('A','BOX',12,'')],daily=False)
        source=waves.preview(self.path,before['plan'])
        due=(plans.instant(plans.now())+timedelta(hours=1)).isoformat()
        schedule.register(self.path,source,due=due)
        after=self.revise(before,self.raw([('A','BOX',24,''),('A','K1',2,'')],daily=False))
        schedule.dispatch(self.path)
        chosen=schedule.review_scope(after,source['view'])
        preview=policy_calculation.preview(self.path,None,after['plan'],chosen,channel='定时')
        waves.claim(self.path,preview)
        _, rule, state, message=schedule.records(self.path,before['plan'])[0]
        self.assertEqual(rule['view']['version'],1)
        self.assertEqual(state,'已处理')
        self.assertIn('采用 V002',message)
        with plans.connection(self.path) as db:
            self.assertEqual(db.execute('SELECT version FROM special_runs WHERE plan=?',(after['plan'],)).fetchone(),(2,))

    def test_paid_and_received_facts_stay_under_original_version(self):
        before=self.publish([('E','PART',4,'')],daily=False)
        generated,=waves.claim(self.path,waves.preview(self.path,before['plan']))
        oid=generated['head']['oid']
        with plans.connection(self.path,True) as db:
            paid=plans.record(db,oid,'付款',{'rows':[{'sku':'PART','quantity':'4'}]},'验收')
            receipt=plans.record(db,oid,'正式实收',{'rows':[{'sku':'PART','quantity':'3'}]},'验收')
        revised=dict(before,lines=[dict(before['lines'][0],target='0')])
        self.revise(before,revised)
        with plans.connection(self.path) as db:
            self.assertEqual(plans.latest(db,oid,'付款'),paid)
            self.assertEqual(plans.latest(db,oid,'正式实收'),receipt)
            self.assertEqual(db.execute('SELECT version FROM special_runs WHERE plan=?',(before['plan'],)).fetchone(),(1,))
