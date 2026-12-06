import unittest

import policy_round as rounds
from policy_overview import cells, includes


class Overview(unittest.TestCase):
    def setUp(self):
        self.body=dict(mode='逐店逐款',version=2,lines=[
            dict(id=i,store='S',sku=str(i),warehouse='山东仓',target='0' if i==2 else '10')
            for i in range(3)])

    def event(self,i,gap='0',state='分配完毕'):
        return dict(id=i,day='2026-12-06',number='BH1',gap=gap,round_state=state)

    def check(self,events,expected,issue=''):
        _,summary,s=rounds.snapshot(self.body,events,issue)
        self.assertEqual(cells(s)[:6],expected)
        self.assertEqual('本轮分配完毕' in summary,bool(includes(s,'分配完毕')))
        return s

    def test_shared_order_short_and_cancelled_target(self):
        s=self.check([self.event(0),self.event(1,'3.5')],('分配完毕','1/1','1/2',1,0,0))
        self.assertTrue(includes(s,'有差额'))

    def test_unsigned_or_duplicate_target_never_complete(self):
        self.check([self.event(0)],('部分未签发','1/1','1/2',0,0,1))
        self.check([self.event(0),self.event(1),self.event(1)],('待核原单','1/1','1/2',0,1,0))

    def test_tentative_and_unverified(self):
        self.check([self.event(0,state='待关联 PO'),self.event(1,state='待关联 PO')],
                   ('待关联 PO','0/1','暂计 2/2',0,0,0))
        self.check([self.event(0,state='待核原采购'),self.event(1,'待核','待核原采购')],
                   ('待核原单','0/1','—/2','—',2,0))

    def test_empty_unknown_and_disabled(self):
        self.check([],('未签发','—','—/2','—',0,2))
        self.check([],('进度待核','待核','待核','—',2,'—'),'读取失败')
        self.body['lines']=self.body['lines'][-1:]
        self.check([],('无有效目标','—','—','—',0,0))
