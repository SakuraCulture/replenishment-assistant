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


@dataclass
class Encoded:
    value: dict
    packed: chunks.Prepared
    identity: tuple
    digest: str

    def checked(self,store,expected):
        # Couple the future, input receipt and encoded store to the same owner.
        # The payload is built by this worker in the same call, never by a UI.
        from work_repository import Conflict
        tag=hashlib.sha256(chunks.codec.dumps(store).encode()).hexdigest()
        node=chunks.node_at(self.packed.tree,("store",))
        if (self.identity!=expected or self.identity[1]!=store or self.value.get("store")!=store or
                self.digest!=self.packed.digest or not node or node[:2]!=["ref",tag]):
            raise Conflict("计算结果与本次门店、原输入或回执不符，已保留原有记录")
        return self.packed


def calculate(one,store,settings,profile):
    from batch_service import calculate_store
    spec=one.get('_pinned_input')
    if isinstance(spec,Pinned):
        one=spec.load(store)
    result=calculate_store(one,store,settings,profile)
    if not spec:
        return result
    del one
    pack=chunks.prepare(result,compression=1)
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
