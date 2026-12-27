"""Resumable manual work. Immutable manifests share the existing snapshot blocks.

Starting a calculation does not save or replace a daily draft. Recovery can
only reopen this calculation against the same draft and deletion generations.
Only the owner writes, in the same database and with an OS lease and epoch.
"""
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
from pathlib import Path
from uuid import uuid4

import deletion_barrier
import resume_rules
import snapshot_json
import storage_chunks as chunks
import work_repository as wr
from catalog_write_lock import lock_file
from sqlite_identity import host_folder, identity
from work_admission import shared
from workbench_writer import transaction


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS manual_runs(
        id TEXT PRIMARY KEY, day TEXT NOT NULL, created TEXT NOT NULL,
        revision TEXT, epoch INTEGER NOT NULL, basis TEXT NOT NULL,
        total INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS manual_values(
        run_id TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL,
        payload BLOB NOT NULL, PRIMARY KEY(run_id,name))""")


def revision(db,day):
    row=db.execute('SELECT revision FROM jobs WHERE day=?',(day,)).fetchone()
    return row and row[0]


def lock(path,run):
    key=hashlib.sha256((identity(path)[0]+':'+run).encode()).hexdigest()
    return lock_file(host_folder()/'manual-calculation'/(key+'.lock'),timeout=0)


@dataclass(frozen=True)
class Reference:
    path: Path
    run: str
    name: str
    digest: str

    def manifest(self,db):
        row=db.execute('SELECT digest,payload FROM manual_values WHERE run_id=? AND name=?',
                       (self.run,self.name)).fetchone()
        if not row or row[0]!=self.digest:
            raise wr.Conflict('本次计算的原回执不存在或已变化，不能用新资料替代')
        return row[1]

    def read(self,db=None):
        if db is None:
            with closing(wr.read_connection(self.path)) as conn:
                return self.read(conn)
        return chunks.load(self.manifest(db),db,expected=self.digest,bounded=True,
                           day_view=self.path if self.name=='basis' else None)

    def guard(self, store):
        if self.name!='result:'+store or self.read().get('store')!=store:
            raise wr.Conflict('原计算回执与本店不符')
        return self.run, self.name, self.digest

    def settings(self):
        from strategy_trial_inputs import model_settings
        return model_settings(self.read())

    def copy_result(self, code, database, feed, progress):
        """Reuse a committed manifest only on its own database. Revalidate
        every content block and the whole business digest while streaming.
        """
        if self.path.resolve()!=Path(database).resolve() or self.name!='result:'+code:
            raise wr.Conflict('门店结果不属于当前资料库或所选门店')
        with closing(wr.read_connection(database)) as db:
            db.execute('BEGIN')
            pack=chunks.require_manifest(self.manifest(db))
            tree=pack['tree']
            reader=chunks.Reader(db,progress)
            if (pack['digest']!=self.digest or
                    reader.read(chunks.node_at(tree,('store',)))!=code):
                raise wr.Conflict('原门店结果标识不一致')
            check=hashlib.sha256()
            def accept(block):
                check.update(block)
                feed(block)
            reader.emit(tree,accept)
            if check.hexdigest()!=self.digest:
                raise wr.Conflict('原门店结果内容校验失败')
            return tree

    def raw_rows(self,path):
        with closing(wr.read_connection(self.path)) as db:
            manifest=chunks.require_manifest(self.manifest(db))
            if manifest['digest']!=self.digest:
                raise wr.Conflict('输入清单已变化')
            node=chunks.node_at(manifest['tree'],path)
            if not node or node[0] not in ('array','ref'):
                raise wr.Conflict('原输入列表缺失')
            reader=chunks.Reader(db)
            for part in node[1] if node[0]=='array' else (node,):
                yield part,reader.raw(part)


@dataclass(frozen=True)
class Completed:
    """The UI keeps a projection, plus the exact committed version for drill-down."""
    ref: Reference
    head: dict
    task: dict

    @classmethod
    def project(cls,ref,value,focus):
        from prep_payload import ManualView
        if isinstance(value, ManualView):
            if (ref.digest != value.digest or ref.run != value.identity[0]
                    or ref.name != 'result:' + value.store):
                raise wr.Conflict('已保存回执与门店核对摘要不一致')
            return cls(ref, value.head, value.task)
        from scheduled_snapshots import projection
        return cls(ref,projection(value,focus),dict(value.get('task',{})))

    def attach(self,results,code):
        from scheduled_snapshots import Results
        if self.ref.name!='result:'+code or code in results:
            raise wr.Conflict('门店回执归属不符或已经接收')
        if not isinstance(results,Results):
            results=Results({},{},dict(results))
        results.refs[code]=self.ref
        results.heads[code]=self.head
        return results


def read_rows(ref,path,count):
    seen=0
    for _,raw in ref.raw_rows(path):
        rows=snapshot_json.loads(raw)
        seen+=len(rows)
        yield from rows
    if seen!=count:
        raise wr.Conflict('原输入条数与门店不符')


def inputs_view(loaded):
    from manual_reads import Source,deferred
    if not deferred(loaded):
        return loaded,None
    sources={}
    for code,(ref,count) in loaded['normalized'].parts.items():
        if not isinstance(ref,Source):
            # A mixed replacement has new in-memory rows. Freeze the exact
            # full ordered input before starting, including those rows.
            return loaded,None
        sources[code]={'path':ref.path,'choice':ref.choice,'head':ref.head,'count':count}
    return dict(loaded,normalized=None,warehouse_rows=None,
                intake=dict(loaded['intake'],selected=None)),sources


def restore_sources(path,p,sources,refs):
    if not sources:
        return
    from manual_reads import Source
    from scheduled_snapshots import Rows
    loaded=p['loaded']
    intake=loaded['intake']
    parts={}
    for code in loaded['stores']:
        s=sources[code]
        ref=Source(path.parent,code,s['path'],s['choice'],s['head'],intake['catalogs'],
                   loaded['config'],loaded['row_counts'][code],refs.get('input:'+code))
        parts[code]=(ref,s['count'])
    loaded['normalized']=Rows(('normalized',),dict(parts))
    loaded['warehouse_rows']={w:Rows(('warehouse_rows',w),dict(parts)) for w in loaded['warehouses']}
    intake['selected']=Rows(('intake','selected'),dict(parts))


def capture(h,worker,retry):
    """Capture Qt values here; the worker freezes rules and encodes the payload."""
    if not hasattr(h,'work_repository') or not hasattr(h,'snapshot') or getattr(h,'scheduled_source_run',None):
        return
    path=Path(h.work_repository.path)
    previous=getattr(h,'_manual_calculation',None) if retry else None
    if previous and not worker.jobs.keys()<=getattr(h,'_manual_scope',set()):
        previous=None
    if not previous:
        h._manual_scope=set(worker.jobs)
    payload=h.snapshot()
    for code,result in getattr(h,'_before_recalculate',{}).items():
        edits=result['preissue']
        payload.setdefault('preissue_drafts',{}).setdefault(code,dict(
            edits=deepcopy(edits['edits']),lists=deepcopy(edits.get('lists',{})),
            day=h.job_day,status='重算后待复核'))
    payload['states']=deepcopy(payload['states'])
    from scheduled_snapshots import subset
    # Keep overrides and receipt identities separate when retrying a subset.
    payload['results']=subset(payload['results'],list(payload['results']))
    payload['loaded'],sources=inputs_view(payload['loaded'])
    worker.journal=Journal(path,previous or uuid4().hex,payload,sources,bool(previous))
    h._manual_calculation=worker.journal.run


class Journal:
    def __init__(self,path,run,payload,sources,resume):
        self.path,self.run,self.payload,self.sources=Path(path),run,payload,sources
        self.resume=resume
        self.day=payload['day']
        from manual_reads import deferred
        self.compact=bool(sources) or deferred(payload.get('loaded'))
        self.guard=deletion_barrier.basis(payload)
        # Also guard stores which have no result yet.
        self.guard['warehouse_generations'].update(payload.get('warehouse_deletion_generations',{}))
        self.inputs={}
        self.encoded={}
        self.finished=set()

    def _check(self,db):
        row=db.execute('SELECT epoch,basis,revision FROM manual_runs WHERE id=?',(self.run,)).fetchone()
        if not row or row[:2]!=(self.epoch,self.digest) or row[2]!=revision(db,self.day):
            raise wr.Conflict('原计算已接续或当日草稿已更新，请查看原回执')
        deletion_barrier.validate(db,self.guard)

    def valid(self,code):
        return code in self.jobs and code not in self.finished

    @contextmanager
    def active(self,jobs,profile,cancel):
        self.jobs=jobs
        from prep_timing import Trace
        import runtime_support
        with lock(self.path,self.run):
            chunks.backup_before_write(self.path,cancel=cancel)
            if self.resume:
                with closing(wr.read_connection(self.path)) as db:
                    if not exists(db,self.run):self.resume=False
            from operating_data.eligibility import calculation_scope
            from operating_data.publication import evidence
            calculation_scope(self.path.parent,evidence(self.payload['loaded']),jobs,
                              continuing=self.resume,cancel=cancel)
            if self.resume:
                with closing(wr.read_connection(self.path)) as db:
                    b,refs,old=read_basis(self.path,db,self.run)
                if not jobs.keys()<=b['jobs'].keys() or any(
                    snapshot_json.dumps(j)!=snapshot_json.dumps(b['jobs'][k]) for k,j in jobs.items()
                ) or snapshot_json.dumps(profile)!=snapshot_json.dumps(b['profile']):
                    raise wr.Conflict('计算参数与原任务不同，请打开原记录或明确新算')
                self.digest=refs['basis'].digest
                self.epoch=old
                self.guard=b['guard']
                self.inputs={n[6:]:r for n,r in refs.items() if n.startswith('input:')}
                self.finished={n[7:] for n in refs if n.startswith('result:')}
                if self.finished.intersection(jobs):
                    raise wr.Conflict('已有计算结果回执，请打开中断记录核对，无须重复计算')
                with transaction(self.path,cancel,operation='daily.resume') as db:
                    self._check(db)
                    db.execute('UPDATE manual_runs SET epoch=epoch+1 WHERE id=?',(self.run,))
                    self.epoch+=1
            else:
                self.epoch=1
                with closing(wr.read_connection(self.path)) as db:
                    original=revision(db,self.day)
                    known=chunks.known(db)
                basis=dict(payload=self.payload,order=list(jobs),store_order=list(self.payload['loaded']['stores']),jobs=jobs,profile=profile,
                           sources=self.sources,guard=self.guard,revision=original)
                pack=chunks.prepare(basis,known,compression=1)
                self.digest=pack.digest
                runtime_support.checkpoint(cancel)
                with shared.payload(pack.size),transaction(self.path,cancel,operation='daily.freeze') as db:
                    schema(db)
                    db.execute('INSERT INTO manual_runs VALUES(?,?,?,?,?,?,?,0)',
                               (self.run,self.day,wr.now(),original,self.epoch,self.digest,len(jobs)))
                    self._check(db)
                    db.execute('INSERT INTO manual_values VALUES(?,?,?,?)',
                               (self.run,'basis',pack.digest,chunks.put(db,pack)))
                del pack
            self.timing=Trace(self.path.parent,self.epoch,jobs)
            try:
                yield self
            finally:
                self.timing.event(None,'end',ns=self.timing.last)

    def put(self,name,pack):
        with shared.payload(pack.size),transaction(self.path,operation='daily.'+name.split(':')[0]) as db:
            self._check(db)
            old=db.execute('SELECT digest FROM manual_values WHERE run_id=? AND name=?',(self.run,name)).fetchone()
            if old:
                if old[0]!=pack.digest:
                    raise wr.Conflict('该门店已有不同阶段回执，未覆盖')
            else:
                db.execute('INSERT INTO manual_values VALUES(?,?,?,?)',(self.run,name,pack.digest,chunks.put(db,pack)))
                if name.startswith('result:'):
                    db.execute('UPDATE manual_runs SET done=done+1 WHERE id=?',(self.run,))
        return Reference(self.path,self.run,name,pack.digest)

    def input(self,code,data,prepared=None):
        if not self.valid(code):
            raise wr.Conflict('门店已完成或不在本次原范围')
        self.inputs[code]=self.put('input:'+code,prepared or chunks.prepare(data,compression=1))
        return self.inputs[code]

    def result(self,code,value,prepared=None):
        from prep_payload import ManualView
        if not self.valid(code) or self.sources and code not in self.inputs:
            raise wr.Conflict('门店已完成或缺少原输入回执')
        if isinstance(value, ManualView):
            if not self.compact or prepared is not None:
                raise wr.Conflict('当前作业必须保留完整门店结果')
            prepared = self.encoded.pop(code, None)
            value.check(code, self.inputs.get(code), prepared, self.payload.get('new_focus'))
        elif value.get('store',code)!=code:
            raise wr.Conflict('计算结果与本店不符')
        self.timing.event(code,'save_start')
        ref=self.put('result:'+code,prepared or self.encoded.pop(code,None) or chunks.prepare(value,compression=1))
        self.finished.add(code)
        self.timing.event(code,'saved')
        return ref


def exists(db,run=None):
    return (db.execute("SELECT 1 FROM sqlite_master WHERE name='manual_runs'").fetchone()
            and (not run or db.execute('SELECT 1 FROM manual_runs WHERE id=?',(run,)).fetchone()))


def read_basis(path,db,run):
    row=db.execute('SELECT day,revision,epoch,basis,total,done FROM manual_runs WHERE id=?',(run,)).fetchone()
    if not row or revision(db,row[0])!=row[1]:
        raise wr.Conflict('当日草稿已变化，保留原回执，请从最新草稿核对')
    refs={n:Reference(path,run,n,d) for n,d in db.execute(
        'SELECT name,digest FROM manual_values WHERE run_id=?',(run,))}
    if 'basis' not in refs or refs['basis'].digest!=row[3]:
        raise wr.Conflict('缺少原计算依据')
    basis=refs['basis'].read(db)
    deletion_barrier.validate(db,basis['guard'])
    if (basis['payload']['day']!=row[0] or basis['revision']!=row[1] or len(basis['jobs'])!=row[4]
            or sum(n.startswith('result:') for n in refs)!=row[5]):
        raise wr.Conflict('原作业范围与计算回执不符')
    return basis,refs,row[2]


def pending(path,day=None):
    with closing(wr.read_connection(path)) as db:
        if not exists(db):return []
        if day is None:
            return db.execute('''SELECT m.id,m.created,m.total,m.done,m.day
                FROM manual_runs m LEFT JOIN jobs j ON j.day=m.day
                WHERE m.revision IS j.revision ORDER BY m.day DESC,m.created DESC''').fetchall()
        return db.execute('''SELECT id,created,total,done FROM manual_runs
            WHERE day=? AND revision IS ? ORDER BY created DESC''',(day,revision(db,day))).fetchall()


def restore(path,run,progress=lambda *_:None,cancel=None):
    import runtime_support
    with lock(path,run),closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        b,refs,_=read_basis(path,db,run)
        p=b['payload']
        # Canonical JSON sorts map keys. Reimpose the adopted source order
        # and the user's execution order, not the completion order.
        loaded=p['loaded']
        order=b.get('store_order',list(loaded['stores']))
        loaded['stores']={s:loaded['stores'][s] for s in order}
        restore_sources(path,p,b['sources'],refs)
        from manual_reads import deferred
        compact=bool(b['sources']) or deferred(loaded)
        todo={}
        for i,s in enumerate(b['order']):
            runtime_support.checkpoint(cancel)
            progress(f'核对已保存门店 · {i+1}/{len(b["order"])}')
            st=p['states'][s]
            if ref:=refs.get('result:'+s):
                if b['sources'] and 'input:'+s not in refs:
                    raise wr.Conflict('已办结门店缺少输入回执')
                result=ref.read(db)
                if result.get('store',s)!=s:
                    raise wr.Conflict('已保存结果归属不符')
                if compact:
                    view=Completed.project(ref,result,p.get('new_focus'))
                    p['results']=view.attach(p['results'],s)
                else:
                    p['results'][s]=result
                p.get('new_product_bases',{}).pop(s,None)
                t=result.get('task',{})
                st.update(state='已完成',error='',started_at=t.get('started'),finished_at=t.get('finished'))
            else:
                st.update(state='已停止',error='等待沿原依据继续')
                todo[s]=b['jobs'][s]
        resume=p.pop('calculation_resume',None)
        if resume:
            for s,j in resume['settings'].items():
                if s not in b['jobs']:todo[s]=j
        if todo:
            flags=(resume or {}).get('preparation',{})
            prepared={s for s in todo if s in b['jobs'] or flags.get(s)=='frozen'}
            legacy={s for s in todo if s not in b['jobs'] and flags.get(s)=='legacy'}
            p['calculation_resume']=resume_rules.pack(todo,b['profile'],prepared,legacy)
        return dict(day=p['day'],saved='',payload=p,run=run,scope=b['order'])


def open_pending(h):
    from PySide6.QtWidgets import QMessageBox,QInputDialog
    from catalog_write_lock import FileLockBusy
    if h.worker:return
    path=h.work_repository.path
    rows=pending(path)
    if not rows:
        QMessageBox.information(h,'恢复中断计算','没有待核的中断计算。已保存的作业可从草稿记录继续。')
        return
    labels=[f'{day} · {t} · {r[:8]} · 已保存 {done}/{total} 店 · 剩余 {total-done} 店'+
            (' · 历史只读' if day!=wr.today() else '') for r,t,total,done,day in rows]
    choice,ok=QInputDialog.getItem(h,'恢复中断计算','选择原计算，先查回已保存结果。当天未完成的门店可在进度页继续，历史结果只读。',labels,0,False)
    if not ok or not h.leave_current('恢复原计算'):return
    run=rows[labels.index(choice)][0]
    def loaded(record):
        h.restore_job(record,owned=True)
        if h.readonly:
            h.status.setText('历史计算已按原依据打开，只读查看。未改为今天，未重算。')
            return
        h.run_codes=list(record['scope'])
        h._manual_calculation=run
        h._manual_scope=set(record['scope'])
        h.touch()
        h.refresh_tables()
        h.navigate(2 if record['payload'].get('calculation_resume') else 3)
        h.status.setText('已查回原计算结果，未重算已完成门店。请核对后保存草稿。')
    def read(path,run,*,progress,cancel):
        try:
            return restore(path,run,progress,cancel)
        except FileLockBusy as exc:
            raise wr.Conflict('该计算正在其他窗口执行，请等待原窗口完成') from exc
    h.job(read,(path,run),loaded)
