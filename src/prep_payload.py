"""Immutable store work, transported in existing snapshot block format.

The executor has no writable business connection. Only the scheduling owner
can adopt a prepared manifest. A worker recomputing from a receipt verifies
the original store digest before entering the unmodified calculation.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import hashlib

import storage_chunks as chunks
from runtime_support import checkpoint


@dataclass
class Projected:
    store: str
    head: dict
    evidence: dict
    packed: chunks.Prepared


@dataclass(frozen=True)
class Pinned:
    path: Path
    run: str
    code: str
    sha: str
    rows: int
    manual: dict | None
    expected_sources: dict | None = None

    @property
    def identity(self):
        return (self.run,self.code,self.sha,self.rows)

    def load(self,store):
        import work_repository as wr
        if self.code!=store:
            raise wr.Conflict('原输入与计算门店不一致')
        table='manual_values' if self.manual is not None else 'scheduled_values'
        with closing(wr.read_connection(self.path)) as db:
            db.execute('BEGIN')
            row=db.execute('SELECT digest,payload FROM '+table+' WHERE run_id=? AND name=?',
                           (self.run,'input:'+store)).fetchone()
            if not row or row[0]!=self.sha:
                raise wr.Conflict('本店原输入回执不存在或已变化，未重新准备')
            data=chunks.load(row[1],db,expected=self.sha,bounded=True)
        if (len(data['normalized'])!=self.rows or any(r['B']!=store for r,_ in data['normalized'])
                or any(r['B']!=store for group in data.get('warehouse_rows',{}).values() for r,_ in group)):
            raise wr.Conflict('准备门店与商品或仓明细不一致')
        if self.manual is not None:
            return {**self.manual,'normalized':data['normalized'],'warehouse_rows':data['warehouse_rows']}
        if (data.get("blocked",{}).get(store) or set(data["stores"])!={store} or
                self.expected_sources is not None and data["intake"]["hashes"]!=self.expected_sources):
            raise wr.Conflict("定时作业输入与原门店、来源或冲突记录不符")
        from batch_service import calculation_inputs
        common,stores=calculation_inputs(data,{store:None},True)
        return {**common,**stores[store]}


@dataclass(frozen=True)
class ManualView:
    """Only for a pinned manual store that will be read back by reference.

    Keep the full result in the *same* prepared blocks. Returning a second,
    expanded copy forces the window process to unpickle and discard every
    product while servicing interactive events.
    """
    store: str
    head: dict
    task: dict
    identity: tuple
    digest: str
    proof: str

    @staticmethod
    def signature(store, head, task, identity, digest, focus):
        data = [store, head, task, list(identity), digest, focus]
        return hashlib.sha256(chunks.codec.dumps(data).encode()).hexdigest()

    @classmethod
    def project(cls, result, identity, digest, focus):
        from scheduled_snapshots import projection
        fields = (result['store'], projection(result, focus), dict(result['task']), identity, digest)
        return cls(*fields, cls.signature(*fields, focus))

    def check(self, store, receipt, pack, focus):
        from work_repository import Conflict
        if (not receipt or not pack or self.store != store or self.digest != pack.digest
                or self.identity[:3] != (receipt.run, store, receipt.digest)
                or receipt.name != 'input:' + store
                or self.proof != self.signature(store, self.head, self.task, self.identity, pack.digest, focus)):
            raise Conflict('门店核对摘要与原输入或计算结果不一致，未采用')


@dataclass(frozen=True)
class ScheduledView:
    """Small, owner-bound write arguments alongside the *complete* result pack.

    Only the pinned scheduling path opts in. Workers never write. Derive the
    deletion fence and both platform references from the original full result
    before dropping its expanded form. The owner still checks the original
    database epoch, input receipt, generations and adoption rights.
    """
    store: str
    head: dict
    metadata: dict
    warehouses: tuple
    identity: tuple
    digest: str
    proof: str

    @staticmethod
    def signature(store, head, metadata, warehouses, identity, digest, focus):
        data=['scheduled/v1',store,head,metadata,list(warehouses),list(identity),digest,focus]
        return hashlib.sha256(chunks.codec.dumps(data).encode()).hexdigest()

    @classmethod
    def project(cls, result, identity, digest, focus):
        from scheduled_snapshots import projection
        from operating_data.publication import evidence
        import deletion_barrier
        store=result['store']
        head=projection(result, focus)
        scope=deletion_barrier.basis({'day':'','results':{store:result}})
        warehouses=tuple(sorted(scope['warehouse_generations'].get(store,{})))
        intake=result.get('intake') or result.get('import_audit') or {}
        files=[{k:f[k] for k in ('path','operating','verified_stores','error') if k in f}
               for f in intake.get('files',()) if f.get('operating') and not f.get('error')]
        catalogs={wh:{k:c[k] for k in ('operating','source_sha256') if k in c}
                  for wh,c in (result.get('catalogs') or intake.get('catalogs') or {}).items()
                  if c.get('operating')}
        meta={'store':store,'summary':head['summary'],'catalogs':catalogs,
              'import_audit':{'files':files,'hashes':intake.get('hashes') or result.get('hashes') or {}}}
        if evidence(result)!=evidence(meta):
            raise ValueError('定时结果采用的完整经营依据与摘要不符，未保存')
        fields=(store,head,meta,warehouses,identity,digest)
        return cls(*fields,cls.signature(*fields,focus))

    def check(self, run, store, encoded, focus):
        from work_repository import Conflict
        if (not encoded or self.store!=store or self.metadata.get('store')!=store
                or self.identity[:2]!=(run,store) or self.digest!=encoded.digest
                or self.metadata.get('summary')!=self.head.get('summary')
                or self.proof!=self.signature(store,self.head,self.metadata,self.warehouses,
                                              self.identity,encoded.digest,focus)):
            raise Conflict('本次定时结果、门店或核对依据已变化，未保存')

    def check_input(self, db):
        from work_repository import Conflict
        row=db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',
                       (self.identity[0],'input:'+self.store)).fetchone()
        if not row or row[0]!=self.identity[2]:
            raise Conflict('定时门店输入已变化，未采用旧结果')


@dataclass
class Encoded:
    value: dict | ManualView | ScheduledView
    packed: chunks.Prepared
    identity: tuple
    digest: str

    def checked(self,store,expected):
        # Couple the future, input receipt and encoded store to the same owner.
        # The payload is built by this worker in the same call, never by a UI.
        from work_repository import Conflict
        tag=hashlib.sha256(chunks.codec.dumps(store).encode()).hexdigest()
        node=chunks.node_at(self.packed.tree,("store",))
        if isinstance(self.value, (ManualView,ScheduledView)):
            if self.value.identity != self.identity or self.value.digest != self.digest:
                raise Conflict("计算摘要不是本次输入的结果，未采用")
            owner = self.value.store
        else:
            owner = self.value.get("store")
        if (self.identity!=expected or self.identity[1]!=store or owner!=store or
                self.digest!=self.packed.digest or not node or node[:2]!=["ref",tag]):
            raise Conflict("计算结果与本次门店、原输入或回执不符，已保留原有记录")
        return self.packed


def calculate(one,store,settings,profile):
    from batch_service import calculate_store
    spec=one.get('_pinned_input')
    project_manual = isinstance(spec, Pinned) and spec.manual is not None and '_manual_focus' in one
    project_schedule=(isinstance(spec,Pinned) and spec.manual is None and '_scheduled_focus' in one)
    focus = one.get('_scheduled_focus') if project_schedule else one.get('_manual_focus')
    if isinstance(spec,Pinned):
        one=spec.load(store)
    result=calculate_store(one,store,settings,profile)
    if not spec:
        return result
    del one
    pack=chunks.prepare(result,compression=1)
    if project_manual:
        result = ManualView.project(result, spec.identity, pack.digest, focus)
    elif project_schedule:
        result = ScheduledView.project(result, spec.identity, pack.digest, focus)
    return Encoded(result,pack,spec.identity,pack.digest)


def project(request,grouped,catalogs,tables,cancel):
    from scheduled_snapshots import input_head
    from scheduled_execution import _normalize,_quiet
    code=request.store
    checkpoint(cancel)
    if request.manual:
        from manual_reads import Source
        source=Source(Path(request.root),code,catalogs=catalogs,**request.manual)
        data=source.read(grouped=grouped,tables=tables,cancel=cancel)
        head={'rows':len(data['normalized']),'files':grouped['files'],'source_hashes':grouped['hashes']}
        proof={}
    else:
        data=_normalize(code,(),catalogs,tables,None,cancel,_quiet,True,grouped)
        head=input_head(data)
        data['intake']={k:v for k,v in data['intake'].items() if k!='catalogs'}
        proof={'catalogs':data['catalogs'],'intake':{'files':head['files'],'hashes':head['source_hashes']}}
    if set(grouped['stores'])!={code} or not head['rows'] or any(
            row['B']!=code for row,_ in data['normalized']):
        raise ValueError('本店准备未获得独立输入，需核对原资料')
    checkpoint(cancel)
    packed=chunks.prepare(data,compression=1)
    return Projected(code,head,proof,packed)
