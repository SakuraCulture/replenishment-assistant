"""Isolated daily order reads use established dispatch, revision and amount guards."""
import unittest
from contextlib import closing, contextmanager
from unittest.mock import patch
from threading import Barrier
from types import SimpleNamespace
from catalog_sync_client import ComponentError
import daily_jst_reads as reads
import jst_auto_order as auto
import jst_order_session as sessions
import jst_fulfillment as service
import jst_fulfillment_jobs as jobs
import order_lifecycle as lifecycle
import work_repository as wr
import test_jst_order_payment as fixture


class Continuation(unittest.TestCase):
    def setUp(self):
        self.case=fixture.OrderPayment()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.path=self.case.path
        self.online=self.case.online
        self.portal=self.case.portal
        self.clock=patch.object(reads,'time',SimpleNamespace(time=lambda:self.now))
        self.now=100.
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def state(self):
        with closing(wr.read_connection(self.path)) as db:
            return db.execute('select phase,tries,outcome,next_at from daily_jst_original_reads').fetchone(),reads.description(db,self.online)

    def run_due(self):
        keys,at=reads.due(self.path)
        self.assertEqual(keys,[self.online])
        with patch.object(sessions,'grouped',side_effect=lambda p,k,o,a,*args,**kw:a(self.portal,k)):
            return reads.run(self.path,keys,None,lambda *_:None,None)[0]

    def test_identity_backoff_followed_by_detail_only_original_restart(self):
        self.portal.disconnected=True
        result=self.case.submit()
        self.assertEqual(result['stage'],'IMPORT_UNKNOWN')
        self.assertIn('下次',self.state()[1])
        self.assertFalse(reads.due(self.path)[0])
        self.now+=3
        self.portal.detail_error='模拟读取超时'
        reply=self.run_due()
        self.assertEqual(reply['internal'],'6001')
        self.assertEqual(tuple(self.state()[0])[:3],('detail',1,'WAIT'))
        self.now+=6
        self.portal.detail_error=''
        self.assertEqual(self.run_due()['state'],'READY')
        self.assertIn('自动恢复',self.state()[1])
        self.assertEqual([n for n,k in self.portal.calls],['preview','stage_import','import','lookup','payment_detail','payment_detail'])
        self.assertFalse(reads.due(self.path)[0])
        self.assertFalse(lifecycle.snapshot(self.path,self.case.base.head)['present']['payment'])
        saved=lifecycle.history(self.path,self.case.base.head,lifecycle.JST_ORDER)
        self.assertEqual(len(saved),1)

    def test_never_reimports_original_on_four_misses_or_second_claim(self):
        self.portal.disconnected=True
        self.case.submit()
        self.portal.orders.clear()
        for delay in reads.DELAYS:
            self.now+=delay
            self.run_due()
            self.assertIsNone(reads.claim(self.path,self.online,None))
        self.assertEqual(tuple(self.state()[0])[:3],('lookup',4,'REVIEW'))
        self.assertEqual([n for n,k in self.portal.calls].count('import'),1)
        self.assertEqual([n for n,k in self.portal.calls].count('lookup'),4)
        self.now+=100000
        self.assertFalse(reads.due(self.path)[0])

    def test_deadline_and_stale_versions(self):
        self.portal.disconnected=True
        self.case.submit()
        self.now+=reads.LIMIT_SECONDS+1
        self.assertIsNone(reads.claim(self.path,self.online,None))
        self.assertFalse(reads.due(self.path)[0])
        self.assertEqual(self.case.base.read(self.online)['internal'],None)

    def test_order_changes_are_saved_as_actuals_not_payment(self):
        case=self.case
        self.portal.payment_receipt=lambda order:dict(found=True,online=order['online'],internal=order['internal'],
            binding={k:v for k,v in order['proof']['binding'].items() if k in ('shop','warehouse','shop_id','coid')},
            native_status='已付款待审核',items=[dict(sku='OTHER',qty='3',price='2',amount='6')],
            detail_count=1,currency='CNY',freight='1',amount='7')
        reply=case.submit()
        self.assertEqual(reply['payment']['state'],'READY')
        with closing(wr.read_connection(self.path)) as db:
            actual=lifecycle.current(db,case.base.head,lifecycle.JST_ORDER)['payload']
            self.assertEqual(actual['rows'][0]['sku'],'OTHER')
            self.assertEqual(actual['source'].keys(),{'name','sha'})
            self.assertEqual({tuple(r['reasons']) for r in actual['differences']},{('减少整行',),('新增',)})
            self.assertIsNone(lifecycle.current(db,case.base.head,'payment'))

    def test_connection_and_location_recovery_never_resend_import(self):
        class Lease:
            def __init__(self):self.calls=[]
            def request(self,action,**kw):
                self.calls.append((action,kw.get('reenter_page')))
                if len(self.calls)<3:raise ComponentError('JST_PAGE_LOCATION','位置')
                return {'found':True}
            def reconnect(self,wh):self.calls.append(('reconnect',wh))
        lease=Lease()
        order=self.case.base.read(self.online)
        auto.Browser(lease).action('lookup',order,identity_only=True)
        self.assertEqual(lease.calls,[('order.lookup',None),('order.lookup',True),
                         ('reconnect',order['payload']['head']['warehouse']),('order.lookup',True)])

    def test_independent_warehouse_leases_and_blocked_rows(self):
        case=self.case
        _,south=case.prepare_south()
        keys=south+[self.online]
        owner=SimpleNamespace(capabilities={'daily_order_slots':True,'warehouse_slots':True},acquire_wait=True)
        sync=Barrier(2,timeout=5)
        @contextmanager
        def lease(*args,warehouse=None,**kw):
            sync.wait()
            yield SimpleNamespace(warehouse=warehouse)
        with patch.object(auto,'browser_session',lease):
            done=sessions.grouped(self.path,keys,owner,lambda b,ks:[dict(online=k,wh=b.warehouse) for k in ks],
                                   lambda *_:None,None,queued=True)
        self.assertEqual([r['online'] for r in done],keys)
        self.assertEqual({r['wh'] for r in done},{'山东仓','河北仓'})
        case.submit()
        heads=[case.base.read(k)['payload']['head'] for k in keys]
        blocked=[]
        self.assertEqual(jobs.originals_for_scope(self.path,heads,blocked=blocked),[self.online])
        self.assertEqual(len(blocked),1)
        result,overview=service.prepare_review(self.path,keys)
        self.assertEqual((len(result['plans']),len(overview),len(result['blocked'])),(1,1,1))
