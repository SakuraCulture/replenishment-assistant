"""Cross-window previews must never use another window's stale heads."""
import unittest
from unittest.mock import patch

from operating_data import impact
from operating_data.audit import ReviewRequired
from operating_data.scope import catalog_impact


class CurrentPublications(unittest.TestCase):
    class Repo:
        def __init__(self):
            self.rev={'山东仓':'S0','河北仓':'H0'}
            self.expanded=[]

        def current_digest(self,wh):
            return self.rev[wh]

        def _current(self,wh):
            r=self.rev[wh]
            self.expanded.append(wh)
            return dict(items={},revision=r,source_sha256=r),r,r

    def test_change_one_warehouse_and_keep_others(self):
        repo=self.Repo()
        before=impact.published_catalogs(repo,{})
        self.assertEqual(len(repo.expanded),2)
        repo.rev['河北仓']='H1'
        current=impact.published_catalogs(repo,before)
        self.assertEqual(repo.expanded[2:],['河北仓'])
        self.assertEqual(impact.published_catalogs(repo,current),current)
        self.assertEqual(len(repo.expanded),3)
        self.assertEqual(before['河北仓'][1]['revision'],'H0')
        data=lambda x:{k:v for k,(_,v) in x.items()}
        affected=catalog_impact(['A','B','C','D'],dict(A=dict(primary='山东仓'),
                                  B=dict(primary='山东仓',secondary='河北仓'),C=dict(primary='河北仓')),
                                 data(before),data(current))
        self.assertEqual(affected,({'河北仓':('H0','H1')},{'B':['河北仓'],'C':['河北仓']},['D']))

    def test_publication_race_aborts_preview(self):
        repo=self.Repo()
        with patch.object(repo,'current_digest',return_value='other'),self.assertRaises(ReviewRequired):
            impact.published_catalogs(repo,{})

    def test_compare_fields_without_registry_or_name_equivalence(self):
        left=dict(product_holding={'items':{'A':{'minimum':1,'id':'p1'}}},parameter_signature='A',
                  supply_route={'primary':'河北仓'},daily_policies=[{'version':1}])
        right=dict(left,daily_policies=[{'version':2}],parameter_signature='B')
        self.assertEqual(impact.changes(left,right),['随日常政策','本次参数'])
        self.assertEqual(impact.changes(left,dict(left,product_holding={'items':{}})),['商品经营策略'])
        self.assertEqual(impact.changes(left,dict(left)),[])


if __name__=='__main__':unittest.main()
