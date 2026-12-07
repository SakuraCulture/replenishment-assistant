import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import allocation
import holiday_scenes as scenes
import holiday_supply
import model
import work_repository


class HolidayTests(unittest.TestCase):
    def test_scope_conflict_and_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=work_repository.Repository(tmp).path
            rule=dict(title='元旦',prep='2024-12-29',start='2024-12-31',end='2025-01-01',lines=[
                dict(store='A',sku='a',pct=30,rates=[10]*7)])
            saved=scenes.save(path,rule)
            with self.assertRaisesRegex(ValueError,'活动日重合'):
                scenes.save(path,{**rule,'title':'周末'})
            with scenes.connection(path) as db:
                jobs={'A':{},'B':{}}
                scenes.freeze(db,jobs,'2024-12-31')
                self.assertEqual(set(jobs['A']['holiday_scenes']['items']),{'a'})
                self.assertEqual(jobs['B'],{})
                later={'A':{}}
                scenes.freeze(db,later,'2025-01-02')
                self.assertEqual(later['A'],{})
            scenes.save(path,{**saved,'enabled':False})
            with self.assertRaises(work_repository.Conflict):
                scenes.save(path,saved)
            self.assertEqual(jobs['A']['holiday_scenes']['items']['a'][0]['version'],1)

    def test_comparable_days_and_missing_observations(self):
        rates,growth=scenes.reference({'2024-12-03':['平日','4'],'2024-12-10':['平日','6'],
            '2024-12-17':['历史活动','8']},'2024-12-29')
        self.assertEqual((rates[1],growth),(5,60))
        self.assertIsNone(rates[2])
        with self.assertRaises(ValueError):
            scenes.reference({'2024-12-31':['平日','0']},'2024-12-29')

    def test_prior_order_credit_and_ambiguous_transit(self):
        raw=dict(E='a',H=10,I=70,J=300,K=0,L=0,N=0,O=1,V=5,AG=2,AH=1,
                 AB=.4,AC=.6,AD=.2,_source='资料匹配',_meta={'blocking':[]},AU='山东仓')
        rules=model.Rules()
        row=model.calculate(raw,rules)
        row.update(_candidate_qty=row['AS'],_audit={})
        event=dict(id='event',version=1,title='元旦',start='2024-12-31',end='2025-01-02',
                   rates=[15]*7,pct=60,prior={})
        first=holiday_supply.project(row,[event],'2024-12-31',rules,False)
        self.assertGreater(first['gain'],0)
        event['prior']={'山东仓':[dict(used=first['gain'],id='event',number='BH1',state='实配')]}
        repeat=holiday_supply.project(row,[event],'2024-12-31',rules,False)
        self.assertEqual(repeat['gain'],0)
        self.assertGreater(repeat['parts'][0]['prior_used'],0)
        uncertain=holiday_supply.project({**row,'L':1},[event],'2024-12-31',rules,False)
        self.assertEqual(uncertain['gain'],0)
        self.assertIn('在途',uncertain['parts'][0]['reason'])

    def ordinary_sample(self, **changes):
        rules=model.Rules()
        raw=dict(E='a',H=10,I=70,J=300,K=6,L=4,N=0,O=1,V=5,AG=2,AH=1,
                 AB=.4,AC=.6,AD=.2,_source='资料匹配',_meta={'blocking':[]},AU='山东仓')
        row=model.calculate({**raw,**changes},rules)
        row.update(_candidate_qty=row['AS'],_audit={})
        return row,rules

    def test_neutral_basis_and_trend_coverage(self):
        from decimal import Decimal
        daily=Decimal(120)
        row={'L':0}
        part=dict(pct=30,prior=[])
        self.assertEqual(holiday_supply.percent_change(row,part,100,Decimal(1),daily),10)
        self.assertEqual(part['full_target'],130)
        part['pct']=10
        self.assertEqual(holiday_supply.percent_change(row,part,100,Decimal(1),daily),0)
        part['pct']=-15
        self.assertEqual(holiday_supply.percent_change(row,part,100,Decimal(1),Decimal(80)),0)

    def test_floor_only_and_history_pending(self):
        row,rules=self.ordinary_sample()
        d=row['_candidate_qty']
        event=dict(id='event',title='跨年',version=1,start='2024-12-31',end='2025-01-02',
                   basis='neutral',pct=0,minimum=10+d+3)
        info=holiday_supply.project(row,[event],'2024-12-31',rules,False)
        self.assertEqual((info['after_pct'],info['floor_added'],info['target']),(d,3,d+3))
        old={**event,'basis':'history','pct':25,'rates':[None]*7}
        pending=holiday_supply.project(row,[old],'2024-12-31',rules,False)
        self.assertIn('平日销量',pending['parts'][0]['reason'])
        self.assertEqual(pending['target'],d+3)
        event['holding_prior']={'山东仓':[dict(quantity=8,number='旧单',state='实配')]}
        unresolved=holiday_supply.project(row,[event],'2024-12-31',rules,False)
        self.assertIn('待核',unresolved['parts'][0]['floor_reason'])
        self.assertEqual(unresolved['target'],d)
        missing=holiday_supply.project({**row,'L':None},[event],'2024-12-31',rules,False)
        self.assertIn('待核',missing['parts'][0]['reason'])
        self.assertEqual(missing['target'],d)

    def test_floor_shared_across_nonoverlapping_events_and_rounding(self):
        row,rules=self.ordinary_sample(O=4)
        base=row['_candidate_qty']
        e=dict(id='first',title='陈列',version=1,start='2024-12-31',end='2024-12-31',
               basis='neutral',pct=0,minimum=10+base+1)
        f={**e,'id':'second','start':'2025-01-01','end':'2025-01-02','minimum':10+base+5}
        info=holiday_supply.project(row,[e,f],'2024-12-31',rules,False)
        self.assertEqual(info['target'],base+8)
        self.assertEqual([p['floor_added'] for p in info['parts']],[0,8])

    def test_sign_reason_keeps_final_change_separate(self):
        import normal_exports
        import result_semantics as sem
        row,rules=self.ordinary_sample()
        row['G']='盒'
        event=dict(id='event',title='跨年',version=1,start='2024-12-31',end='2025-01-02',
                   basis='neutral',pct=50,minimum=0,note='陈列')
        info=holiday_supply.project(row,[event],'2024-12-31',rules,False)
        self.assertGreater(info['target'],info['ordinary'])
        row.update(_holiday_scene=info,_budget_active=True,_allocated_qty=info['ordinary'],_budget_gap=100)
        short=normal_exports.decision(row)
        self.assertIn('预算限量',short)
        self.assertIn('场景建议',short)
        self.assertNotIn('场景加',short)
        self.assertIn('最终签发 '+sem.fmt(info['ordinary'])+'盒',sem.explanation(row,signed=True))

    def test_ordinary_and_existing_overrun_have_first_claim(self):
        def row(sku,q,price):
            return dict(E=sku,_candidate_qty=q,_candidate_amount=q*price,BD=1,V=price,
                        _must_sell=False,H=1,I=7,J=30,K=0,L=0,AN=1,AM=1,AH=5)
        a=row('ordinary',1,105)
        b=row('scene',1,80)
        b['_holiday_scene']={'ordinary':0,'gain':1}
        allocation.apply([a,b],100)
        self.assertEqual((a['_allocated_qty'],b['_allocated_qty']),(1,0))

    def test_warehouse_stock_protects_later_ordinary_order(self):
        from daily_policy_stock import prioritize
        from unittest.mock import patch
        a={'head':{'warehouse':'山东仓','oid':'a'},'rows':[]}
        b={'head':{'warehouse':'山东仓','oid':'b'},'rows':[]}
        for p,q,remain in [(a,10,10),(b,5,0)]:
            p['rows'].append(dict(sku='S',issue='',carton_demand=str(q),before=str(remain),
                                 demand=str(q),step='1',price='1',carton_increment='0'))
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE holiday_scene_orders (oid)')
            with patch('holiday_scenes.signed',side_effect=[{'S':{'ordinary':5,'gain':5}},{}]),patch('daily_policy_stock.totals',return_value={}):
                prioritize(db,[a,b],None)
        self.assertEqual([p['rows'][0]['quantity'] for p in (a,b)],['5','5'])
