import sqlite3

from operating_data.audit import ReviewRequired
from operating_data.catalog import mapped
from operating_data.partitions import seal,inventory
from operating_data.recovery import backup,restore
from operating_data.store import Center
from test_operating_store import Fixture,event,sample


class MonthTests(Fixture):
    def test_verified_seal_year_boundary_late_addition_and_two_restores(self):
        original=event(self.p,'dec','2024-12-31')
        later=event(self.p,'jan','2025-01-01')
        ref=self.c.capture(original,self.p)
        other=self.c.capture(later,self.p)
        old=seal(self.c,'2024-12')
        self.assertEqual(old,seal(self.c,'2024-12'))
        same=self.c.capture(event(self.p,'late-repeat','2024-12-30'),self.p)
        self.assertNotEqual(ref['dataset'],same['dataset'])
        sample(self.p,stock=8)
        new=self.c.capture(event(self.p,'late','2024-12-31'),self.p)
        self.assertNotEqual(ref['source_sha'],new['source_sha'])
        self.assertEqual(seal(self.c,'2024-12'),dict(old,late=2))
        self.assertEqual(2,len(inventory(self.c)))
        self.assertEqual(2,inventory(self.c)[0][4])
        for ref1 in (ref,same,other,new):
            self.c.verify(ref1,self.a)
        # Two sequential restores must preserve the first drive mapping.
        folder=self.root.parent
        backup(self.root,folder/'first')
        restore(folder/'first',folder/'restored')
        backup(folder/'restored/settings',folder/'second')
        restore(folder/'second',folder/'again')
        result=Center(folder/'again/settings')
        result.verify(ref,self.a)
        self.assertEqual(result.root/'aoxiang/original.xlsx',mapped(result.root,self.root/'aoxiang/original.xlsx'))
        self.assertEqual(2,inventory(result)[0][4])

    def test_archive_lock_and_missing_seal(self):
        self.c.capture(self.v,self.p)
        m=self.v.month
        seal(self.c,m)
        loc=self.c.locate(m)
        for stmt in ('UPDATE source_row SET sku=NULL','DELETE FROM source_block','DELETE FROM content',
                     'UPDATE field SET occurrence=8','UPDATE sheet SET name=name','UPDATE content SET complete=0'):
            with self.assertRaises(sqlite3.IntegrityError):
                with self.c.month_writer(loc,'fault') as db:
                    db.execute(stmt)
        with self.c.writer('fault') as db:
            db.execute("DELETE FROM month_seal")
        with self.assertRaises(ReviewRequired):
            self.c.locate(m)
        with self.assertRaises(ReviewRequired):
            backup(self.root,self.root.parent/'damaged')
        self.assertEqual('待恢复',inventory(self.c)[0][1])

    def test_unfinished_month_is_not_sealed_or_replaced(self):
        self.c.register(self.v)
        with self.assertRaises(ReviewRequired):
            seal(self.c,self.v.month)
        loc=self.c.locate(self.v.month)
        loc[0].rename(self.root.parent/'held')
        with self.assertRaises(ReviewRequired):
            self.c.capture(self.v,self.p)
        self.assertFalse(loc[0].exists())
        self.assertEqual('待恢复',inventory(self.c)[0][1])
