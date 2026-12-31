"""Host transactions own every business outcome.

Do the expensive, immutable version checks before a writer is admitted.
Record binding identity in the transaction that commits the business effect.
An index acknowledgement is recoverable and can never cause that transaction
to be reissued. No cross-database write locks.
"""
from __future__ import annotations

from io_stages import timed
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3

from runtime_support import checkpoint
from . import bindings
from .audit import ReviewRequired,token
from .bridge import notify
from .identity import Access
from .store import Center


def evidence(loaded,*,store=None):
    """Only descriptors, never master items or millions of input records."""
    from draft_spool import native
    loaded=loaded or {}
    intake=loaded.get('intake') or loaded.get('import_audit') or {}
    hashes=intake.get('hashes') or loaded.get('hashes') or {}
    proof=[]
    for f in intake.get('files',()):
        if f.get('error') or not f.get('operating'):
            continue
        choice=native(f['operating'])
        scope=choice['ref']['access']['scope']
        if store is not None and store!=scope:
            continue
        if (choice['mode']!='active' or choice['ref']['access']['platform']!='ax'
                or set(f.get('verified_stores',{}))!={scope}
                or hashes and hashes.get(f['path'])!=choice['ref']['source_sha']):
            raise ReviewRequired('所选门店、原建议版本或采用摘要不一致')
        proof.append(choice)
    for wh,c in (loaded.get('catalogs') or intake.get('catalogs') or {}).items():
        if not c.get('operating'):
            continue
        choice=native(c['operating'])
        a=choice['ref']['access']
        if (choice['mode']!='active' or a['platform']!='jst' or a['scope']!=wh
                or c.get('source_sha256')!=choice['ref']['source_sha']):
            raise ReviewRequired('所选仓、资料版本或采用摘要不一致')
        proof.append(choice)
    return proof


def for_store(proof,store,warehouses=None):
    rows=[]
    for choice in proof:
        a=choice['ref']['access']
        if (a['platform']=='ax' and a['scope']==store or
                a['platform']=='jst' and (warehouses is None or a['scope'] in warehouses)):
            rows.append(choice)
    return rows


def _unique(proof):
    result={}
    for c in proof:
        if c['mode']!='active':
            raise ReviewRequired('对照资料不得用作正式依据')
        ref=c['ref']
        key=ref['dataset']
        if result.setdefault(key,c)!=c:
            raise ReviewRequired('版本凭据不一致')
    return result


class Publication:
    def __init__(self,path,*,cancel=None,progress=lambda _:None):
        self.path=Path(path)
        self.center=None
        self.verified={}
        self.entries=[]
        self.cancel=cancel
        self.progress=progress

    def prior(self,day,revision):
        """Only check pointers for the draft about to be overwritten."""
        from work_repository import read_connection,loads
        if revision is None:
            return
        with closing(read_connection(self.path)) as db:
            row=db.execute('SELECT summary FROM jobs WHERE day=? AND revision=?',(day,revision)).fetchone()
            previous=loads(row[0]).get('operating_receipts',[]) if row else []
        for key,digest in previous:
            intent=verify_receipt(self.path,key)
            if intent.digest!=digest or intent.job!='draft:'+day:
                raise ReviewRequired('原草稿的版本采用凭据发生变化，未覆盖')

    def remember(self,info):
        entries=[[i.id,i.digest] for i,_ in self.entries if i.job.startswith('draft:')]
        if entries:
            info['operating_receipts']=entries

    def check(self,proof):
        if not proof:
            return
        if self.path.name!='workbench.sqlite3':
            raise ReviewRequired('经营资料须在原业务主库采用')
        if self.center is None:
            self.center=Center(self.path.parent)
        for key,c in _unique(proof).items():
            checkpoint(self.cancel)
            if key in self.verified:
                if self.verified[key]!=c:
                    raise ReviewRequired('同一次业务内版本身份不同')
                continue
            ref=c['ref']
            a=Access(**ref['access'])
            use=c['use']
            from .compatibility import permits
            if not permits(self.center,a,use,ref):
                raise ReviewRequired(a.scope+' 采用入口已关闭。请先核对原依据及兼容办理方式')
            self.progress('核对当时的经营版本 · '+a.scope)
            self.center.verify(ref,a,use,cancel=self.cancel)
            self.verified[key]=c

    def reserve(self,job,revision,scope,digest,proof,*,op=None):
        if not proof:
            return
        self.check(proof)
        groups=defaultdict(list)
        for choice in _unique(proof).values():
            groups[choice['use']].append(choice['ref'])
        for use,refs in groups.items():
            checkpoint(self.cancel)
            refs.sort(key=lambda v:v['dataset'])
            item=bindings.reserve(self.center,job,revision,use,scope,digest,refs,validate=False)
            self.entries.append((item,op or token(job,revision,digest,scope)))

    def attach(self,db):
        for item,op in self.entries:
            bindings.attach(db,item,op)

    @timed
    def acknowledge(self):
        """After commit. Index failures can only schedule a local check."""
        for item,op in self.entries:
            try:
                if bindings.reconcile(self.center,item.id,verify=False)!=op:
                    raise ReviewRequired('主库提交标识有误')
            except Exception:
                message='主库已提交，经营资料索引待核。请在数据维护按原回执核对，不要重办。'+item.id[:12]
                notify(message)
                try:
                    self.progress(message)
                except Exception:
                    pass


def draft(path,day,proof,digest,prior,progress):
    mark=Publication(path,progress=progress)
    if prior is not None and (proof or (mark.path.parent/'.operating-data.json').exists()):
        mark.prior(day,prior)
    if proof:
        from work_repository import read_connection
        with closing(read_connection(path)) as db:
            current=db.execute('SELECT revision,digest FROM jobs WHERE day=?',(day,)).fetchone()
        if current and tuple(current)==(prior,digest):
            mark.check(proof)
            return mark
        rev=token(day,prior,digest)
        mark.reserve('draft:'+day,rev,'已选店仓',digest,proof)
    return mark


@timed
def signing(path,day,proof,payload,heads,publications,changed,planned,digest,progress,cancel,*,prepared_evidence=None):
    """Store and child signatures are separately recoverable. Empty
    publications (unchanged identical signature) do not create new effects.
    """
    mark=Publication(path,progress=progress,cancel=cancel)
    if planned and (proof or (mark.path.parent/'.operating-data.json').exists()):
        mark.prior(day,planned[0])
    if not proof:
        return mark
    if changed:
        rev=token(day,planned[0] if planned else None,digest)
        mark.reserve('draft:'+day,rev,'已选店仓',digest,proof)
    for head in heads:
        store=head['store']
        targets=publications[store]
        if not targets:
            continue
        if prepared_evidence and store in prepared_evidence:
            # From the complete pinned result used to encode this revision.
            # The caller compares the descriptor again under its commit lock.
            used=prepared_evidence[store]
        else:
            used=evidence(payload['results'][store],store=store)
        fixed=for_store(proof,store)
        if not used and not fixed:
            continue
        # A missing audit may not detach the new result from its adopted input.
        if _unique(used)!=_unique(fixed):
            raise ReviewRequired(store+' 实际计算依据与冻结清单不同，须先核实原结果')
        for wh in targets:
            # Keep both routing catalogs. A secondary route can depend on both.
            revision=str(head['revision'])
            op=token(head['oid'],revision,wh,head['digest'])
            # A cancelled first attempt has not published its random oid.
            # Deduplicate its intent by the same logical store and generation.
            from draft_spool import native
            epoch=native((payload.get('deletion_generations') or {}).get(store))
            wh_epoch=native((payload.get('warehouse_deletion_generations') or {}).get(store))
            job='issue:'+token(day,store,epoch,wh_epoch)
            mark.reserve(job,token(revision,head['digest']),wh,head['digest'],used,op=op)
    return mark


def verify_receipt(path,key,*,deep=False):
    """Recheck the host record without acquiring a write lock."""
    center=Center(Path(path).parent)
    intent=bindings.load(center,key,verify=deep)
    with closing(sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        op=bindings.receipt(db,intent)
    if not op:
        raise ReviewRequired('业务采用回执缺失，不能补做原操作')
    with center.reader() as db:
        row=db.execute('SELECT state,main_op FROM binding WHERE id=?',(key,)).fetchone()
    if not row or row[0]=='REVIEW' or row[0]=='APPLIED' and row[1]!=op:
        raise ReviewRequired('业务提交标识与原采用清单不符，不能补做原操作')
    return intent
