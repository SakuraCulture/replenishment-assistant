"""Dashboard filters must retain the original journal scope and export identities."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import sqlite3

from openpyxl import load_workbook
from joined_filter import Plan, Group, Rule
from joined_journal import FIELDS, condition
import daily_batch


class JournalScope(TestCase):
    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path=Path(folder.name)/'workbench.sqlite3'
        self.xlsx=Path(folder.name)/'out.xlsx'
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
            CREATE TABLE normal_orders(oid,day,store,number);
            CREATE TABLE lifecycle_events(id,at,oid,revision,warehouse,action,detail);
            INSERT INTO normal_orders VALUES('o1','2026-12-15','0001','BH-001');
            INSERT INTO normal_orders VALUES('o2','2026-12-14','0002','BH-002');
            """)
            db.executemany('INSERT INTO lifecycle_events VALUES(?,?,?,?,?,?,?)',
                           [(i,'2026-12-15T12:00:00','o1' if i<150 else 'o2',
                             1 if i%2 else None,'河北仓' if i%3==0 else '山东仓',
                             '签发' if i%2 else '调整','{"test":"P01"}') for i in range(210)])
    def page(self,tree,text='',page=0):
        plan=Plan(FIELDS,tree,as_of='2026-12-15')
        request=condition(text,plan)
        r=daily_batch.log_page(self.path,'2026-12-15','2026-12-15',request,page)
        return r,replace(request,signature=r['signature'])

    def test_compose_before_limit_preserve_original_day_and_word_search(self):
        chosen=Group((Rule('warehouse','in',('河北仓',)),Rule('action','phrase',('调整',))),'or')
        r,request=self.page(chosen,'p01 BH-001')
        self.assertEqual((r['count'],r['total'],len(r['rows'])),(100,150,50))
        tail,_=self.page(chosen,'p01 BH-001',60)
        self.assertEqual((tail['page'],len(tail['rows'])),(1,50))
        keys=['lifecycle_events:'+str(i) for i in range(150) if i%3==0 or i%2==0]
        self.assertEqual([q['id'] for q in r['rows']+tail['rows']],sorted(keys,reverse=True))
        daily_batch.export_logs(self.path,self.xlsx,'2026-12-15','2026-12-15',request)
        with closing(load_workbook(self.xlsx,read_only=True)) as book:
            rows=list(book.active.values)[1:]
        self.assertEqual(len(rows),100)
        self.assertEqual([(v[2],v[3],v[6]) for v in rows],
                         [(q['store'],q['warehouse'],q['action']) for q in r['rows']+tail['rows']])

    def test_unknown_and_known(self):
        r,_=self.page(Group((Rule('revision','eq',('1',)),Rule('warehouse','in',('河北仓',)))))
        self.assertEqual((r['count'],r['pending'],r['total']),(25,25,150))
        unknown,_=self.page(Group((Rule('revision','missing'),)))
        self.assertEqual((unknown['count'],unknown['pending']),(75,0))
        basic,_=self.page(Group(),'签发 调整')
        self.assertEqual(basic['count'],0)

    def test_same_count_replacement_rejected_before_opening_target(self):
        r,request=self.page(Group((Rule('store','in',('0001',)),)))
        self.assertEqual(r['count'],150)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('UPDATE lifecycle_events SET action="其他" WHERE id=0')
        with self.assertRaisesRegex(ValueError,'日志已变化'):
            daily_batch.export_logs(self.path,self.xlsx,'2026-12-15','2026-12-15',request)
        self.assertFalse(self.xlsx.exists())
