"""Same business snapshots through legacy, pinned and private file paths."""
import copy
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
import unittest
from unittest.mock import patch

import export_receipts
import export_recovery
import fulfillment_io_policy as choices
import normal_delivery
import normal_orders
import scheduled_replenishment as schedules
from scheduled_snapshots import Reference, Results, Rows, projection
import signing_sources
import storage_chunks as chunks
from test_signing_row_blocks import signing_fixture
import test_signing_failures as fixture
import warehouse_execution
import work_repository as wr


class PinnedArchive(unittest.TestCase):
    setUp = fixture.SigningFailures.setUp
    tearDown = fixture.SigningFailures.tearDown

    def batch(self, n=2, count=260):
        codes = ['S%03d' % i for i in range(n)]
        body = signing_fixture([(s, ('河北仓', '山东仓'), (i+1)*12) for i, s in enumerate(codes)], count=count)
        for code, value in body['results'].items():
            value['baseline'] = copy.deepcopy(value['rows'])
        return body

    def linked(self, body):
        repo = schedules.Repository(self.work.path)
        config = dict(name='签发隔离', plan_id='archive', kind='weekly', weekdays=list(range(7)),
                      time='05:00', workers=1, enabled=False)
        run = repo.claim(repo.manual(config)['id'])
        expected = body['results']
        for s, value in expected.items():
            for name, obj in [('result:', value), ('input:', dict(stores={s:s}, normalized=value['rows']))]:
                repo.save_value(run['id'],name+s,obj,run['epoch'])
        sums = repo.digests(run['id'])
        def reference(name):
            return Reference(self.work.path,run['id'],name,sums[name])
        views = Results({s: reference('result:'+s) for s in expected},
                        {s: projection(value,None) for s,value in expected.items()})
        normalized = Rows(('normalized',),{s:(reference('input:'+s),len(v['rows'])) for s,v in expected.items()})
        return {**body, 'results':views, 'loaded':{'normalized':normalized}}

    def confirm(self, body, **kw):
        return self.repo.confirm(body,list(body['results']),None,{},headers_only=True,**kw)

    def test_interleaved_projection_keeps_exact_bound_and_uses_serial_on_reordering(self):
        from encoding_store import Store, Blocks
        from types import SimpleNamespace
        from hashlib import sha256
        rows = [{'E':str(n).zfill(19),'value':'中文'+str(n)*90} for n in range(1033)]
        data={'store':'S001','rows':rows}
        limit = len(wr.dumps(data).encode())
        with Store(self.work.path) as store:
            links=SimpleNamespace(spool=store,bound=lambda _:limit,cancel=None)
            source=signing_sources.Inherited(links,data,{'rows':None})
            for selected in [rows[::2],rows[1:513:2],rows[:1]]:
                output = bytearray()
                blocks = Blocks(store)
                tree=source.copy('rows',selected,blocks,output.extend)
                self.assertEqual(output,wr.dumps(selected).encode())
                self.assertEqual(sum(1 for _ in signing_sources._refs(tree)),(len(selected)+255)//256)
                for _,digest,size in signing_sources._refs(tree):
                    raw=b''.join(store.raw(digest))
                    self.assertEqual(len(raw),size)
                    self.assertEqual(sha256(raw).hexdigest(),digest)
            for changed in [rows[::-1],rows[:1]*2,copy.deepcopy(rows[:3]),[]]:
                self.assertIsNone(source.copy('rows',changed,Blocks(store),self.fail))
            links.bound=lambda _:None
            self.assertIsNone(source.copy('rows',rows[:3],Blocks(store),self.fail))

    def test_merged_draft_and_parent_and_both_children_retain_original_bytes(self):
        plain = self.batch()
        body = self.linked(plain)
        body['results']['S001'] = self.batch()['results']['S001']
        body['results']['S001']['rows'][0]['_audit']['index'] = '保留调整'
        body['results']['S001']['note'] = '只改当前店'
        plain['results']['S001'] = body['results']['S001']
        expected = {**plain, 'loaded':{'normalized':[d for key in plain['results']
            for d in plain['results'][key]['baseline']]}}
        heads = self.confirm(body)
        with closing(self.work.connect()) as db, db:
            draft = db.execute('SELECT payload FROM jobs').fetchone()[0]
            self.assertEqual(chunks.require_manifest(draft)['digest'],chunks.prepare(expected).digest)
            self.assertEqual(chunks.load(draft, db),expected)
            db.execute('DELETE FROM scheduled_values')
        for h in heads:
            record = self.repo.get(h['day'], h['store'])['payload']
            self.assertEqual(record['result'],plain['results'][h['store']])
            self.assertEqual(len(h['warehouse_heads']), 2)
            for child in h['warehouse_heads']:
                signed = warehouse_execution.get_order(self.repo,child)['payload']
                actual = warehouse_execution.project(record,child['warehouse'])
                self.assertEqual(signed,actual)
                self.assertEqual(normal_orders.fingerprint(signed['result']),child['snapshot_digest'])

    def manual_rows(self, bad=None):
        from manual_checkpoint import schema, Reference as Input
        from manual_reads import Source
        data={}; parts={}
        with closing(self.work.connect()) as db,db:
            schema(db)
            chunks.schema(db)
            for code in ('S01','S02'):
                n=327
                path=code+'.xlsx'
                rows=[[dict(B=code,E=str(i).zfill(6)),{}] for i in range(n)]
                selected=[dict(values={'门店':code},path=path) for _ in range(n)]
                entry=dict(warehouse_rows={'山东仓':copy.deepcopy(rows)},normalized=rows,intake=dict(selected=selected))
                if code=='S02':
                    if bad=='normalized':rows[-1][0]['B']='S01'
                    if bad=='warehouse':entry['warehouse_rows']['山东仓'][-1][0]['B']='S01'
                    if bad=='selected':selected[-1]['values']['门店']='S01'
                    if bad=='path':selected[-1]['path']='S01.xlsx'
                pack=chunks.prepare(entry,compression=1)
                ref=Input(self.work.path,'R','input:'+code,pack.digest)
                db.execute('INSERT INTO manual_values VALUES(?,?,?,?)',(ref.run,ref.name,ref.digest,chunks.put(db,pack)))
                source=Source(self.work.path.parent,code,path,{},dict(store=code),{'山东仓':{}},
                              dict(sales_fields=dict(store_code='门店')),[n,0],ref)
                data[code]=entry
                parts[code]=(source,n)
        loaded=dict(normalized=Rows(('normalized',),parts),warehouse_rows={'山东仓':Rows(('warehouse_rows','山东仓'),parts)},
                    intake=dict(selected=Rows(('intake','selected'),parts)))
        return loaded,data

    def test_manual_compact_rows_archive_and_recheck(self):
        from encoding_store import Store
        body,stores=self.manual_rows()
        with Store(self.work.path) as spool:
            spool.signing_links=links=signing_sources.Links(self.work.path,spool,None)
            encoded=chunks.prepare(body,store=spool)
            self.assertEqual(links.inputs,327*2*3)
            self.assertEqual(encoded.digest,chunks.prepare(body).digest)
            with closing(self.work.connect()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                ok=links.recheck(db)
                blob=chunks.put(db,encoded,checked_rows=ok)
                db.execute("DELETE FROM manual_values WHERE name='input:S02'")
                with self.assertRaises(wr.Conflict):
                    links.recheck(db)
                restored=chunks.load(blob,db)
                self.assertEqual(restored['normalized'],sum([s['normalized'] for s in stores.values()],[]))
                self.assertEqual(restored['intake']['selected'],sum([s['intake']['selected'] for s in stores.values()],[]))
                self.assertEqual(restored['warehouse_rows']['山东仓'],restored['normalized'])

    def test_compact_inputs_reject_forged_row_ownership(self):
        from encoding_store import Store
        for field in ('normalized','warehouse','selected','path'):
            with self.subTest(field=field),Store(self.work.path) as spool:
                body,_=self.manual_rows(field)
                spool.signing_links=signing_sources.Links(self.work.path,spool,None)
                with self.assertRaisesRegex(wr.Conflict,'手动计算原行'):
                    chunks.prepare(body,store=spool)
                with closing(self.work.connect()) as db,db:
                    db.execute("DELETE FROM manual_values")

    def test_input_count_and_location_and_damaged_file_fail_before_issue(self):
        body = self.linked(self.batch(1))
        parts = body['loaded']['normalized'].parts
        ref,count = parts['S000']
        parts['S000'] = ref,count+1
        with self.assertRaisesRegex(wr.Conflict,'行数'):
            self.confirm(body)
        parts['S000'] = Reference(self.root/'elsewhere',ref.run,ref.name,ref.digest),count
        with self.assertRaisesRegex(wr.Conflict,'当前资料库'):
            self.confirm(body)
        parts['S000'] = ref,count
        def damaged(_):
            with closing(self.work.connect()) as db, db:
                raw = db.execute("SELECT payload FROM scheduled_values WHERE name='input:S000'").fetchone()[0]
                node = chunks.node_at(chunks.require_manifest(raw)['tree'],('normalized',))
                db.execute('UPDATE snapshot_chunks SET data=zeroblob(length(data)) WHERE hash=?',(node[1][0][1],))
        with self.assertRaisesRegex(wr.Conflict,'资料块'):
            self.confirm(body,prepared_heads=damaged)
        self.assertEqual(self.repo.headers(),[])

    def test_retired_task_and_replaced_revision_are_not_published(self):
        body = self.linked(self.batch(1))
        def stale(_):
            with closing(self.work.connect()) as db,db:
                db.execute("UPDATE scheduled_values SET digest='replaced' WHERE name='input:S000'")
        with self.assertRaisesRegex(wr.Conflict,'原快照'):
            self.confirm(body,prepared_heads=stale)
        self.assertEqual(self.repo.headers(),[])

    def test_source_equivalence_and_independent_fallback(self):
        before = choices.current(self.work.path)
        chosen = choices.save(self.work.path,before,False,1,True,False,'隔离核验')
        self.assertEqual(choices.current(self.work.path),chosen)
        self.assertEqual(chosen.lanes,1)
        with self.assertRaises(wr.Conflict):
            choices.save(self.work.path,before,True,1,True,True,'过时')
        with patch.object(signing_sources.Links, 'result', side_effect=AssertionError('disabled')):
            self.assertEqual(len(self.confirm(self.linked(self.batch(1)))),1)
        with self.assertRaises(ValueError):
            choices.save(self.work.path,chosen,True,3,True,True,'无效')

    def execute(self, amount=1, progress=lambda _: None, **kw):
        data = self.batch(amount,12)
        plan = normal_delivery.prepare_batch(self.repo,data,list(data['results']))
        return normal_delivery.execute_batch(self.repo,plan,self.output,consume=True,progress=progress,**kw)

    def test_private_publication_in_selection_order_with_multiple_workers(self):
        before = choices.current(self.work.path)
        choices.save(self.work.path,before,True,2,True,True,'检查')
        result = self.execute(3)
        self.assertEqual(len(result['paths']),6)
        receipt = export_recovery.load(self.work.path,result['export_task'])
        self.assertEqual(result['paths'],[i['path'] for i in receipt['files']])
        self.assertTrue(all(export_receipts.finished_file(i) for i in receipt['files']))
        self.assertEqual(len(list(self.output.iterdir())),6)
        self.assertEqual([i['action'] for i in export_recovery.inspect(self.work.path,result['export_task'])['items']],['keep']*6)
        self.assertEqual(len([e for e in self.repo.events() if e['action']=='带号导出']),6)

    def test_unrelated_existing_and_raced_file_retained_and_recovery_only_missing(self):
        injected = []
        def progress(message):
            if '签发已保存 · 制表' in str(message) and not injected:
                path = Path(export_receipts.recent(self.work.path)[0]['files'][0]['path'])
                path.write_bytes(b'owned elsewhere')
                injected.append(path)
        with self.assertRaisesRegex(RuntimeError,'补导'):
            self.execute(progress=progress)
        self.assertEqual(injected[0].read_bytes(),b'owned elsewhere')
        receipt = export_receipts.recent(self.work.path)[0]
        reviewed = export_recovery.inspect(self.work.path,receipt['id'])
        self.assertEqual([a['action'] for a in reviewed['items']],['export','keep'])
        heads = self.repo.headers()
        second = Path(receipt['files'][1]['path'])
        old = second.read_bytes(),second.stat().st_mtime_ns
        export_recovery.recover(self.work.path,reviewed,[0],self.root)
        self.assertEqual(heads,self.repo.headers())
        self.assertEqual(injected[0].read_bytes(),b'owned elsewhere')
        self.assertEqual(old,(second.read_bytes(),second.stat().st_mtime_ns))
        self.assertEqual([a['action'] for a in export_recovery.inspect(self.work.path,receipt['id'])['items']],['keep','keep'])

    def test_after_publication_failure_recovers_event_without_rewriting_any_file(self):
        from signed_delivery_files import log_once
        count = 0
        def lost(db,item,task):
            nonlocal count
            count += 1
            if count == 1:
                raise OSError('人为中断登记')
            return log_once(db,item,task)
        with patch('signed_delivery_files.log_once',lost),self.assertRaisesRegex(RuntimeError,'补导'):
            self.execute()
        receipt = export_receipts.recent(self.work.path)[0]
        reviewed = export_recovery.inspect(self.work.path,receipt['id'])
        self.assertEqual([a['action'] for a in reviewed['items']],['record','keep'])
        before = {p:(p.read_bytes(),p.stat().st_mtime_ns) for p in self.output.iterdir()}
        export_recovery.recover(self.work.path,reviewed,[0],self.root)
        self.assertEqual(before,{p:(p.read_bytes(),p.stat().st_mtime_ns) for p in self.output.iterdir()})
        self.assertEqual(len([e for e in self.repo.events() if e['action']=='带号导出']),2)

    def test_stop_between_files_keeps_verified_first_file(self):
        stopped = threading.Event()
        def progress(text):
            if '已核验 1 份' in str(text):
                stopped.set()
        with self.assertRaises(RuntimeError):
            self.execute(progress=progress,cancel=stopped)
        self.assertEqual(len(list(self.output.iterdir())),1)
        self.assertEqual(len(self.repo.headers()),1)
        self.assertEqual(len([e for e in self.repo.events() if e['action']=='带号导出']),1)
