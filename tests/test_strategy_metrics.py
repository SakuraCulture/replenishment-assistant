import unittest
from decimal import Decimal
from strategy_metrics import line,group,summarize,observations
from warehouse_routing import MATCHED


def sample(key='1',**kwargs):
    p=dict(id=key,revision=2,product='商品')
    d=dict(low=6,high=12,position=8,state='已达成')
    x=dict(E='P',B='S',AU='山东仓',S='启用',AS=6,_source='资料匹配',_meta=dict(match=MATCHED,export_status='正常',admission=dict(reasons=[])),
           _business_pool=dict(state='在营',basis='合成依据'),_product_holding=dict(minimum=6,arranged_value=1.25),
           _product_limit=dict(upper=12,legal=6))
    d.update(kwargs)
    return p,d,x


class Metrics(unittest.TestCase):
    def test_origin(self):
        p,d,x=sample()
        q=dict(p,id='2')
        def item(r,index={}):return line(('S','P'),r,d,index,'店',x)
        self.assertNotEqual(item([p]).source,item([q]).source)
        ix={('1',2):'作业批次 A',('2',2):'作业批次 A'}
        self.assertEqual(item([p],ix).source,item([q],ix).source)
        self.assertNotEqual(item([dict(p,revision=3)],ix).source,item([q],ix).source)
        self.assertEqual(item([p,q]).source,item([q,p]).source)
        self.assertEqual(item([dict(p,managed=dict(gid='G',label='甲'))]).source,'常态 G')

    def test_coverage(self):
        items=[]
        for status,lo,pos in [('在营',6,10),('在营',6,None),('在营',None,0),('未经营',6,0),('仅在途',6,1),('资料待核',6,5)]:
            p,d,x=sample(low=lo,position=pos)
            x['_business_pool']['state']=status
            items.append(line(('S','P'),[p],d,{},'店',x,same=True))
        a=summarize(items)
        self.assertEqual(a[4:15],(3,1,1,1,1,'75.00%',1,1,'100.00%',1,1))
        self.assertEqual(summarize(items[3:])[12],'—')
        self.assertEqual(summarize(items[-1:])[9],'—')

    def test_current_only(self):
        p,d,x=sample()
        v=line(('S','P'),[p],d,{},'店',x,same=True)
        self.assertEqual((v.cap,v.amount),('符合',Decimal('1.25')))
        for same,more in [(False,{}),(True,dict(supply='河北仓')),(True,dict(rule_issue='冲突'))]:
            v=line(('S','P'),[p],dict(d,**more),{},'店',x,same=same)
            self.assertIsNone(v.amount)
            self.assertEqual(v.cap,'待核')

    def test_refresh(self):
        from types import SimpleNamespace
        from strategy_metrics_ui import unchanged
        p=sample()[0]
        original={'key':[p]}
        m=SimpleNamespace(mode=0,day='day',lookup={'key':[dict(p)]},ticked=set(),browsable=True)
        self.assertTrue(unchanged(m,'day',original,set()))
        m.lookup['key'][0]['revision']+=1
        self.assertFalse(unchanged(m,'day',original,set()))
        m.lookup={}
        self.assertFalse(unchanged(m,'day',original,set()))
        m.lookup=original
        m.ticked.add('key')
        self.assertFalse(unchanged(m,'day',original,set()))

    def test_isolation(self):
        p,d,x=sample()
        raw=dict(store='S',rows=[x],effective_settings=dict(warehouse_new_day='2026-12-22'),account_binding=dict(merchant_code='A'))
        def eligible(merchant='A',day='2026-12-22'):
            return observations('S',day,merchant,{'S':raw},[],{'P'},{},None)[0].get('P')
        self.assertEqual(eligible(),x)
        self.assertIsNone(eligible('B'))
        self.assertIsNone(eligible(day='2026-12-23'))
        raw['rows'].append(x)
        self.assertIsNone(eligible())
