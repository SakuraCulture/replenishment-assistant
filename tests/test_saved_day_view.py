"""Reopen verification for large saved days, using small real v2 block layouts."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import copy
import pickle
import unittest

from manual_reads import deferred
from manual_checkpoint import Journal, restore
from scheduled_snapshots import Results, Rows
from strategy_trial_inputs import capture, expand, RefSlice, input_stamp
from saved_day_view import SavedResult
import deletion_barrier
import storage_chunks as chunks
import work_repository as wr


class ReopenLargeDay(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = wr.Repository(Path(temp.name))
        self.path = self.repo.path
        self.day = wr.today()
        self.stores = ['001', '002']
        rows = [[dict(B=s, E='05'+str(i), _source='地采商品'), 0]
                for s in self.stores for i in range(chunks.BLOCK_ROWS)]
        self.raw = dict(day=self.day, model_version='demo', schema=1, input_dirty=False,
            loaded=dict(stores=dict.fromkeys(self.stores, '同名门店'),
                        config={'sales_fields':{'store_code':'编码'}},
                        normalized=rows, warehouse_rows={'山东仓':copy.deepcopy(rows)},
                        intake={'selected':[{'values':{'编码':row['B']}} for row, _ in rows]}),
            states={s:{'name':s,'state':'已完成'} for s in self.stores},
            results={s:dict(store=s, summary={'amount':3.15}, budget={}, rows=[],
                            effective_settings={'warehouses':['山东仓'],'product_holding':{}},
                            proof=s+'-old', version={}) for s in self.stores})
        self.raw['results']['002']['preissue'] = {'edits':{'x':{'warehouse':'河北仓'}}}
        self.meta = self.repo.save_job(self.day,self.raw)

    def view(self):
        with patch('saved_day_view.MIN_BYTES',0):
            return self.repo.get_job(self.day, bounded=True)['payload']

    def test_serialization_projection_and_save(self):
        p = pickle.loads(pickle.dumps(self.view(), protocol=5))
        self.assertIsInstance(p['results'], Results)
        self.assertEqual(list(p['results']),self.stores)
        self.assertTrue(deferred(p['loaded']))
        self.assertEqual(self.raw['results'],dict(p['results']))
        self.assertEqual(deletion_barrier.basis(self.raw),deletion_barrier.basis(p))
        self.assertEqual(self.raw['loaded']['normalized'],list(p['loaded']['normalized']))
        self.assertEqual(list(p['loaded']['intake']['selected']),self.raw['loaded']['intake']['selected'])
        self.assertEqual(self.repo.save_job(self.day,p,self.meta['revision'])['digest'],self.meta['digest'])
        self.assertEqual(self.repo.get_job(self.day)['payload'],self.raw)

    def test_changed_one_and_concurrent_save(self):
        p = self.view()
        changed = copy.deepcopy(p['results']['002'])
        changed['proof'] = 'changed'
        p['results']['002'] = changed
        prepared = wr.prepare_job(self.day,p,known=self.repo.known_chunks(),receipt_db=self.path)
        self.repo._save_prepared(self.day,prepared,self.meta['revision'])
        with self.assertRaises(wr.Conflict):
            self.repo._save_prepared(self.day,prepared,self.meta['revision'])
        out = self.repo.get_job(self.day)['payload']
        self.assertEqual(out['results']['002']['proof'],'changed')
        self.assertEqual(out['results']['001'],self.raw['results']['001'])
        self.assertEqual(out['loaded'],self.raw['loaded'])

    def test_old_reference_does_not_retarget_latest_day(self):
        p = self.view()
        ref = p['results'].refs['001']
        self.assertIsInstance(ref,SavedResult)
        self.assertEqual(ref.settings(),{'warehouses':['山东仓']})
        self.assertEqual(ref.guard('001')[-1],ref.digest)
        with self.assertRaises(wr.Conflict):ref.guard('002')
        self.raw['results']['001']['proof']='replacement'
        self.repo.save_job(self.day,self.raw,self.meta['revision'])
        self.assertEqual(ref.read()['proof'],'001-old')
        self.assertEqual(self.view()['results']['001']['proof'],'replacement')

    def test_other_store_damage_always_blocks(self):
        p = self.view()
        nodes = p['loaded']['normalized'].parts['002'][0].nodes
        with closing(self.repo.connect()) as db,db:
            db.execute('DELETE FROM snapshot_chunks WHERE hash=?',(nodes[0][1],))
        with self.assertRaisesRegex(ValueError,'内容块缺失'):
            self.view()
        with self.assertRaisesRegex(ValueError,'内容块缺失'):
            list(p['loaded']['normalized'].for_stores(['002']))
        with self.assertRaisesRegex(ValueError,'内容块缺失'):
            p['loaded']['normalized'].parts['002'][0].guard('002')

    def test_tampered_result_even_if_drilled_before(self):
        p = self.view()
        self.assertEqual(p['results']['001']['proof'],'001-old')
        ref = p['results'].refs['001']
        leaf = chunks.node_at(chunks.require_manifest(ref.packed)['tree'],('proof',))
        with closing(self.repo.connect()) as db,db:
            db.execute('DELETE FROM snapshot_chunks WHERE hash=?',(leaf[1],))
            with self.assertRaisesRegex(ValueError,'内容块缺失'):
                p['results'].in_transaction('001',db)
        with self.assertRaisesRegex(ValueError,'内容块缺失'):
            chunks.prepare(p,receipt_db=self.path)

    def test_strategy_cut_checks_actual_store_and_order(self):
        data = self.view()['loaded']
        part = capture(data,{'002'},None)['002']
        self.assertIsInstance(part['normalized'],RefSlice)
        self.assertEqual(input_stamp(part,'002')[1],256)
        self.assertEqual(expand(part,'002')['normalized'],self.raw['loaded']['normalized'][256:])
        with self.assertRaises(ValueError):expand(part,'001')
        with self.assertRaises(wr.Conflict):input_stamp(part,'001')
        with self.assertRaises(wr.Conflict):list(data['normalized'].parts['002'][0].raw_rows(('warehouse_rows','山东仓')))

    def test_shared_block_falls_back_without_reordering(self):
        self.raw['loaded']['normalized'][0],self.raw['loaded']['normalized'][-1] = (
            self.raw['loaded']['normalized'][-1],self.raw['loaded']['normalized'][0])
        meta = self.repo.save_job(self.day,self.raw,self.meta['revision'])
        p = self.view()
        self.assertIsInstance(p['loaded']['normalized'],list)
        self.assertEqual(self.raw['loaded']['normalized'],p['loaded']['normalized'])
        self.assertEqual(chunks.prepare(p).digest,meta['digest'])

    def test_wrong_store_rejected(self):
        self.raw['results']['001']['store']='002'
        self.repo.save_job(self.day,self.raw,self.meta['revision'])
        with self.assertRaisesRegex(wr.Conflict,'门店不符'):
            self.view()

    def test_partial_and_small_api(self):
        self.assertIsInstance(self.repo.get_job(self.day,bounded=True)['payload']['results'],dict)
        self.raw['results']['002'].pop('budget')
        self.repo.save_job(self.day,self.raw,self.meta['revision'])
        self.assertEqual(self.view()['results'],self.raw['results'])
        x=self.repo.get_job(self.day,paths=[('results','001','summary')],bounded=True)
        self.assertEqual(x['payload'][('results','001','summary')]['amount'],3.15)

    def test_recalculate_restart_keeps_verified_inputs(self):
        import threading
        p = self.view()
        del p['results']['002']
        p['states']['002']['state'] = '排队中'
        j = Journal(self.path, 'qa-recalculate', p, None, False)
        self.assertTrue(j.compact)
        with j.active({'002':{'profile':2}}, {'id':'frozen'}, threading.Event()):
            ref = j.result('002', self.raw['results']['002'])
            self.assertEqual(ref.settings(), {'warehouses':['山东仓']})
            self.assertEqual(ref.guard('002')[-1],ref.digest)
        with patch('saved_day_view.MIN_BYTES',0):
            loaded = restore(self.path, j.run)['payload']
        self.assertEqual(self.raw['results'], dict(loaded['results']))
        self.assertEqual(list(loaded['loaded']['normalized']),self.raw['loaded']['normalized'])
        self.assertEqual(self.view()['results']['002'],self.raw['results']['002'])

    def test_result_replacement_and_row_subset(self):
        from store_inputs import _combine_rows
        p=self.view()
        rows=p['loaded']['normalized']
        other=copy.deepcopy(self.raw['loaded']['normalized'][0])
        other[0].update(B='002',E='00000777')
        merged = _combine_rows(rows, [other], {'002'}, lambda item:item[0]['B'], None)
        self.assertEqual(list(merged),self.raw['loaded']['normalized'][:256]+[other])
        self.assertEqual(len(merged),257)

    def test_current_store_options_and_guard(self):
        from types import SimpleNamespace
        from strategy_sources import Sources
        p=self.view()
        profile=SimpleNamespace(uid='store-choices',day=self.day)
        with patch('strategy_sources.folder',return_value=self.path.parent),\
             patch('product_strategy_impact.source_day',return_value=self.day):
            sts=Sources(self.repo,profile,['001'],p['results'],p['loaded'],{})
            sts.collect(None)
            self.assertEqual(sts.selected['001']['label'],'当前日常')
            self.assertEqual(sts['001'],self.raw['results']['001'])
            self.assertTrue(sts.selected['001']['full'])
