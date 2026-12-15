"""Independent expected key sets from V2.0, section 04."""
from dataclasses import replace
import json
import sqlite3
from unittest import TestCase

from joined_filter import (Field, FilterError, Group, Rule, Plan, Session, append, clone, edit,
                           split_values, pack, unpack)

FIELDS = tuple(Field(*x) for x in [
    ('sku','商品编码','code'),('name','商品名称','text'),('warehouse','供货仓','enum'),
    ('available','可用','number'),('inbound','在途','number'),('must','必卖','flag'),
    ('depth','覆盖','number'),('tags','标签','tags'),('price','售价','money'),('date','日期','date')])
FLOW = Group((Rule('available','le',('0',)),Rule('inbound','eq',('0',))))
NEED = Group((Rule('must','yes'),Rule('depth','lt',('3',))))
MIX = Group((FLOW,NEED),'or')
TAGS = ('饮料','节庆')

def samples():
    for i,(name,stock,arrive,must,depth,tags) in enumerate([
        ('苹果汽水',0,0,1,2,'饮料、节庆'),('奶油饼干',0,5,0,7,'节庆'),
        ('柠檬红茶',2,0,1,2,'饮料'),('燕麦片',4,0,0,6,''),('年糕',-2,1,0,None,'节庆'),
        ('水果糖',0,None,1,5,None),('锅巴',0,0,0,None,''),('矿泉水',6,3,0,9,'饮料'),
        ('橙汁',0,None,1,1,'饮料、节庆、新品'),('混合坚果',4,2,1,2,'节庆、新品')],1):
        yield i,dict(sku=f'{i:02}',name=name,warehouse='山东仓' if i in (1,3,4,6,9) else '河北仓',
                     available=stock,inbound=arrive,must=bool(must),depth=depth,tags=tags)

class FilterTests(TestCase):
    def expect(self,tree,hits,pending):
        p=Plan(FIELDS,tree)
        result=p.select(samples())
        self.assertEqual((result.hits,result.pending,result.total),(hits,pending,10))
        with sqlite3.connect(':memory:') as db:
            keys=tuple(next(samples())[1])
            db.execute('CREATE TABLE rows(id INTEGER PRIMARY KEY,'+','.join(keys)+')')
            db.executemany('INSERT INTO rows VALUES(?,?,?,?,?,?,?,?,?)',[(i,*row.values()) for i,row in samples()])
            sql,args=p.sql(db,dict(zip(keys,keys)))
            actual=db.execute('select id,'+sql+' from rows order by id',args).fetchall()
            self.assertEqual([r for r,f in actual if f],list(hits))
            self.assertEqual([r for r,f in actual if f is None],list(pending))

    def test_logic(self):
        self.expect(FLOW,(1,7),(6,9))
        self.expect(replace(FLOW,mode='or'),(1,2,3,4,5,6,7,9),())
        self.expect(NEED,(1,3,9,10),())
        self.expect(MIX,(1,3,7,9,10),(6,))
        self.expect(replace(MIX,mode='and'),(1,),(9,))
        self.expect(append(MIX,Rule('warehouse','in',('山东仓',))),(1,3,9),(6,))
        self.expect(Group((Rule('available','between',('-2','0')),)),(1,2,5,6,7,9),())

    def test_tags(self):
        for op,hits in (('any',(1,2,3,5,8,9,10)),('all',(1,9)),('exact',(1,)),('exclude',(4,7))):
            self.expect(Group((Rule('tags',op,TAGS),)),hits,(6,))
        self.expect(Group((Rule('tags','empty'),)),(4,7),(6,))
        self.expect(Group((Rule('tags','missing'),)),(6,),())
        self.expect(Group((Rule('tags','any',TAGS),),exclude=True),(4,7),(6,))

    def test_no_crossing(self):
        pool=[dict(warehouse='山东仓', tags=['饮料'],price='8.00',must=False,available=0),
              dict(warehouse='河北仓', tags=['节庆'],price='3',must=True,available=1)]
        tag=Rule('tags','any',('饮料',))
        price=Rule('price','le',('5',))
        def test(group):
            return Plan(FIELDS,group,scopes=('row','山东仓','河北仓','both','any','each','item')).related(pool)
        self.assertFalse(test(Group((tag,price))))
        self.assertTrue(test(Group((Group((tag,),scope='山东仓'),Group((price,),scope='河北仓')))))
        self.assertFalse(test(Group((tag,),scope='both')))
        self.assertFalse(test(Group((tag,),scope='any',exclude=True)))
        r=Group((Rule('available','le',('0',)),Rule('must','yes')),scope='item')
        self.assertFalse(test(r))
        self.assertTrue(test(replace(r,scope='each')))
        self.assertIsNone(Plan(FIELDS,Group((price,))).related(None))

    def test_version(self):
        p=Plan(FIELDS,MIX)
        d=json.loads(json.dumps(p.save('daily','v1')))
        self.assertEqual(Plan.load(d,FIELDS,'daily','v1').tree,MIX)
        self.assertRaises(FilterError,Plan.load,d,FIELDS,'other','v1')
        self.assertRaises(FilterError,Plan.load,d,FIELDS[:3],'daily','v1')
        self.assertRaises(FilterError,Plan,FIELDS,Group((Rule('depth','between',('12','5')),)))
        self.assertRaises(FilterError,Plan,FIELDS,Group((Rule('unknown','none'),)))
        self.assertRaises(FilterError,Plan,FIELDS,Group((Rule('sku','in'),)))
        self.assertRaises(FilterError,Plan,FIELDS,Group((Group(),)))
        self.assertRaises(FilterError,Plan,FIELDS,Group((FLOW,FLOW)))
        self.assertEqual(pack(unpack(pack(MIX))),pack(MIX))
        self.assertNotEqual(clone(MIX),MIX)
        self.assertFalse(edit(Group((Group((Rule('must','yes'),),exclude=True),)),(0,0),None))

    def test_text_identifiers_date(self):
        self.assertEqual(split_values('000123\n000123，001234567890123456789',codes=True),
                         (('000123','001234567890123456789'),1))
        self.assertRaises(FilterError,split_values,'2.7E+21',codes=True)
        self.expect(Group((Rule('sku','in',('01','07')),)),(1,7),())
        self.expect(Group((Rule('name','words',('苹果 水',)),)),(1,),())
        self.expect(Group((Rule('name','some',('柠檬 水',)),)),(1,3,6,8),())
        self.expect(Group((Rule('name','phrase',('苹果 水',)),)),(),())
        p=Plan(FIELDS, Group((Rule('date','days',('3',)),)),as_of='2026-12-15')
        self.assertTrue(p.test({'date':'2026-12-13'}))
        self.assertFalse(p.test({'date':'2026-12-12'}))
        self.assertIsNone(p.test({'date':'2026-02-29'}))

    def test_tickets_and_scope(self):
        session=Session()
        a=session.issue(FLOW,1)
        b=session.issue(NEED,2)
        result=Plan(FIELDS,NEED).select(samples())
        self.assertTrue(session.resolve(b,result))
        self.assertFalse(session.resolve(a,None,'old'))
        self.assertFalse(session.resolve(session.issue(MIX,2),error='failed'))
        self.assertEqual((session.result,session.applied,session.failed),(result,NEED,MIX))
        self.assertEqual(result.partition({1,3,9,6}),({1,3,9},{6}))
        self.assertRaises(FilterError, Plan(FIELDS,NEED).select,[(1,{}),(1,{})])
