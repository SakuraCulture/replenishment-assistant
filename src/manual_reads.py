"""Manual preparation from approved single-store versions.

Preflight uses sealed indices where present. An older version is checked in a
bounded worker and returns a manifest with optional row positions. The store is expanded
on demand and checked against its preflight before the owner can save or use it.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path

import engine
from operating_data import store_head
from operating_data.audit import ReviewRequired
from operating_data.readers import _scope, check_ax_path
from prep_policy import bounded, enabled
from runtime_support import checkpoint
from scheduled_reads import Request,read_sales
from scheduled_snapshots import Rows,AdoptedRows
import warehouse_catalog as wc


@dataclass
class Source:
    root: Path
    code: str
    path: str
    choice: dict
    head: dict
    catalogs: dict
    config: dict
    counts: list
    stored: object = None
    selection: object = None

    def description(self,project=False):
        return Request(self.code,str(self.root),
                       ((self.path,self.choice['ref']['source_sha'],frozenset({self.code}),
                         json.dumps(self.choice)),),dict(path=self.path,choice=self.choice,head=self.head,
                         config=self.config,counts=self.counts) if project else None,
                       selection=self.selection if project else None)

    def read(self, *, grouped=None, tables=None, cancel=None):
        if self.stored is not None:
            return self.stored.read()
        if grouped is None:
            grouped,_=read_sales(self.description(),cancel=cancel)
        checkpoint(cancel)
        report=grouped['files'][0]
        expected=self.choice['ref']['source_sha']
        if (report.get('operating')!=self.choice or report.get('path')!=self.path or
                grouped['hashes']!={self.path:expected} or
                store_head.make(grouped,self.code,engine.config()['sales_fields'])!=self.head):
            raise ReviewRequired(self.code+' · 本店明细、归属或重复行与预检不符，未采用')
        from batch_service import prepare
        report.pop('rows_by_store',None)
        data=dict(grouped,products=None,products_snapshot=None,catalogs=self.catalogs,frozen=True)
        loaded=prepare(data,cancel=cancel,catalog_tables=tables,scheduled_scalars=True)
        counts=[len(loaded['normalized']),sum(1 for r,_ in loaded['normalized'] if r['_source']=='地采商品')]
        if (loaded['config']!=self.config or counts!=self.counts or set(loaded['stores'])!={self.code}
                or any(r['B']!=self.code for r,_ in loaded['normalized'])):
            raise ReviewRequired(self.code+' · 本店资料范围与预检不一致，请重新核对')
        return dict(normalized=loaded['normalized'],warehouse_rows=loaded['warehouse_rows'],
                    intake={'selected':data['selected']})


def _preview_old(index,path,*,requests,project=False):
    """Build only an in-memory manifest for an already adopted older version."""
    from operating_data.activity import record
    request=requests[path]
    verified={}
    grouped,_=read_sales(request,verified=verified) if project else read_sales(request)
    ((expected_path,sha,_,description),)=request.sources
    choice=json.loads(description)
    if (path!=expected_path or grouped['hashes']!={path:sha}
            or len(grouped['files'])!=1 or grouped['files'][0].get('operating')!=choice):
        raise ReviewRequired(request.store+' · 旧经营资料预检与采用凭据不符，请核对原任务')
    head=store_head.make(grouped,request.store,engine.config()['sales_fields'])
    record('legacy_scope_read',root=request.root,use=choice['use'],ref=choice['ref']['dataset'],
           rows=grouped['files'][0]['rows'])
    result=dict(index=index,head=head)
    if project:
        from operating_data import legacy_selection
        result['selection']=legacy_selection.index(request,grouped,head,verified)
    return result


def _read_old(root,missing,choices,heads,progress,cancel,selections=None):
    """Use the same bounded checker as imports. Never keep the workers' rows."""
    from contextlib import closing
    from functools import partial
    from file_intake import checked_files
    from host_admission import MIB
    from prep_budget import SOURCE_ROW
    jobs={}
    for path,(code,_,sha) in missing.items():
        source=(path,sha,frozenset({code}),json.dumps(choices[path]))
        jobs[path]=Request(code,str(root),(source,))
    paths=list(jobs)
    reservation=128*MIB+SOURCE_ROW*max(n for _,n,_ in missing.values())
    task=partial(_preview_old,requests=jobs,project=selections is not None)
    with closing(checked_files(paths,progress,cancel,task=task,reservation_floor=reservation)) as stream:
        for i,part in enumerate(stream):
            checkpoint(cancel)
            path=paths[i]
            code,n,_=missing[path]
            if part['index']!=i:
                raise ReviewRequired('门店预检顺序与原任务不符')
            if not part['head']:
                return False
            heads[path]=store_head.verify_scope(part['head'],code,n)
            if selections is not None and part.get('selection'):
                selections[path]=part['selection']
            progress(f'按店核对旧版经营资料 · {i+1}/{len(paths)} 家，明细随计算读取')
    return all(heads[p] is not store_head.NEEDS_SCAN for p in paths)


def preview(paths,catalogs,root,progress,cancel):
    root=Path(root)
    choices=getattr(paths,'choices',{})
    if not choices or not catalogs or not paths or not enabled(root/'workbench.sqlite3','manual'):
        return None
    keys=[str(Path(p).resolve()) for p in paths]
    if set(keys)!=set(choices) or len(keys)!=len(choices):
        return None
    stores={}
    heads={}
    missing={}
    reports=[]
    refs={}
    hashes={}
    duplicates=0
    headers=None
    day=account=None
    for i,path in enumerate(keys):
        checkpoint(cancel)
        choice=choices[path]
        if choice.get('mode')!='active' or choice.get('use')!='daily':
            return None
        center,ref,access,use,event=_scope(choice,root,'ax')
        check_ax_path(center,event,path)
        code=access.scope
        if (not code or code in stores or day and event.day!=day
                or account and account!=access.account or not bounded([(event.expected_rows,event.expected_cols)])):
            return None
        from operating_data.eligibility import instant
        if not instant(event.day,event.observed):
            return None
        day,account=event.day,access.account
        head=store_head.checked(center,ref,access,use,event,cancel)
        if head is None:
            return None
        if head is store_head.NEEDS_SCAN:
            missing[path]=(code,event.expected_rows,event.source_sha)
        stores[code]=None
        heads[path]=head
        hashes[path]=event.source_sha
        progress(f'核对独立门店版本 · {i+1}/{len(keys)} 家，按计算顺序展开')
    selections={}
    if missing and not _read_old(root,missing,choices,heads,progress,cancel,selections):
        return None
    for code,path in zip(stores,keys,strict=True):
        head=heads[path]
        if headers is not None and head['headers']!=headers:
            return None
        headers=head['headers']
        stores[code]=head['name']
        duplicates+=head['duplicates']
        reports.append(store_head.report(head,path,choices[path]))
        refs[code]=(path,head)
    # Project the actual master through the very same adapter. If the SKU
    # keys cannot be shown to be unambiguous, use the full historical path.
    from table_records import bridge_table
    sales=bridge_table(headers,(),'补货建议')
    actual={}
    config=None
    for wh,catalog in catalogs.items():
        wc.validate(catalog)
        if wh!=catalog['warehouse']:
            raise ValueError('仓资料标签不一致')
        table=wc.product_table(wh,catalog)
        snapshot=engine.load_records(sales,table,sales_ref='memory:batch.xlsx',product_ref='memory:'+wh+'.xlsx',cancel=cancel)
        if snapshot['info']['duplicate_master_keys'] or snapshot['info']['invalid_master_codes']:
            return None
        field=snapshot['config']['product_fields']['sku']
        actual[wh]={engine.adapter.identifier(r.get(field))[0] for r in table[0]}
        if actual[wh]!=catalog['items'].keys():
            return None
        if config is None:
            config=snapshot['config']
        else:
            config['category_profiles'].update(snapshot['config']['category_profiles'])
    matched=set().union(*actual.values())
    counts={}
    parts={}
    for code,(path,head) in refs.items():
        ids=head['skus']
        count=counts[code]=[len(ids),sum(s not in matched for s in ids)]
        source=Source(root,code,path,deepcopy(choices[path]),head,catalogs,config,count,
                      selection=selections.get(path))
        parts[code]=(source,len(ids))
    intake=dict(products=None,products_snapshot=None,catalogs=catalogs,files=reports,
                stores=stores,headers=headers,hashes=hashes,duplicates=duplicates,
                selected=Rows(('intake','selected'),dict(parts)),conflicts=[])
    all_hashes=dict(hashes)
    for wh,c in catalogs.items():
        all_hashes[wh+'资料快照 '+c['source_path']+' #'+c['revision']]=c['source_sha256']
    return dict(stores=stores,warehouses=list(catalogs),catalogs={wh:wc.metadata(c) for wh,c in catalogs.items()},
                normalized=Rows(('normalized',),dict(parts)),row_counts=counts,config=config,hashes=all_hashes,
                blocked={},intake=intake,sales=keys,products=None,
                warehouse_rows={wh:Rows(('warehouse_rows',wh),dict(parts)) for wh in catalogs})


def deferred(loaded):
    rows=loaded.get('normalized') if loaded else None
    return isinstance(rows,Rows) and any(isinstance(ref,Source) or getattr(ref,'frozen_daily',False)
                                         for ref,n in rows.parts.values())


def common(loaded):
    # Keep the whole ordered import audit in every result, just as manual
    # multi-store calculations did before. Never synthesize per-store metadata.
    import batch_service
    empty=dict(loaded,normalized=[],warehouse_rows={})
    result,_=batch_service.calculation_inputs(empty,{},True)
    return result


class Inputs:
    def __init__(self,loaded,jobs,cancel,timing,workers,owner=None):
        self.loaded=loaded
        self.commons=common(loaded)
        self.cancel=cancel
        self.timing=timing
        self.owner=owner
        self.encoded=owner.encoded if owner else {}
        self.pool_catalogs=loaded['intake'].get('catalogs') if owner else None
        self.refs={s:v[0] for s,v in loaded['normalized'].parts.items() if s in jobs}
        self.effective_sizes={s:v[1] for s,v in loaded['normalized'].parts.items() if s in jobs}
        self.sizes={s:(ref.head['report']['rows'] if isinstance(ref,Source) else self.effective_sizes[s])
                    for s,ref in self.refs.items()}
        self.tables=None
        candidates=[x for x in self.refs.values() if isinstance(x,Source)]
        self.dispatch_mode='original'
        if (candidates and (workers>1 or owner and self.pool_catalogs)
                and enabled(candidates[0].root/'workbench.sqlite3','manual')):
            if workers>1:
                self.dispatch_mode='dual'
            else:
                # One lane still prepares and computes serially. Keep parsing,
                # normalizing and packing out of the interactive process.
                self.dispatch_mode='single'

    def valid(self,code):
        checkpoint(self.cancel)
        return self.owner.valid(code) if self.owner else True

    def prepare_bytes(self,code):
        ref=self.refs.get(code)
        if not isinstance(ref,Source) or ref.stored is not None:
            return 0
        return (128*(1<<20)+self.sizes[code]*24*1024)*6//5

    def description(self,code):
        return self.refs[code].description(bool(self.owner)) if self.prepare_bytes(code) else None

    def __call__(self,code,*,grouped=None):
        from batch_service import calculation_inputs
        if grouped is None:
            self.timing.event(code,'prepare_start')
        ref=self.refs.get(code)
        from prep_payload import Pinned,Projected
        if isinstance(grouped,Projected):
            if (grouped.store!=code or grouped.head['rows']!=ref.counts[0]
                    or grouped.head['source_hashes']!={ref.path:ref.choice['ref']['source_sha']}
                    or grouped.head['files'][0].get('operating')!=ref.choice):
                raise ValueError('手动准备的依据与原核对范围不一致')
            self.timing.event(code,'normalize_done')
            ref.stored=self.owner.input(code,None,grouped.packed)
            self.timing.event(code,'input_saved')
        if self.owner and isinstance(ref,Source) and code in self.owner.inputs:
            receipt=self.owner.inputs[code]
            self.timing.event(code,'ready',rows=ref.counts[0])
            return {'_pinned_input':Pinned(receipt.path,receipt.run,code,receipt.digest,ref.counts[0],self.commons)}
        if not isinstance(ref,Source):
            # After a local replacement only the unmodified stores are lazy.
            _,store=calculation_inputs(self.loaded,{code:None},True)
            data=store[code]
        else:
            if ref.stored is None and self.tables is None:
                self.tables={w:wc.product_table(w,c) for w,c in ref.catalogs.items()}
            data=ref.read(grouped=grouped,tables=self.tables,cancel=self.cancel)
            self.timing.event(code,'normalize_done')
            if self.owner and code not in self.owner.inputs:
                ref.stored=self.owner.input(code,data)
                self.timing.event(code,'input_saved')
        self.timing.event(code,'ready',rows=len(data['normalized']))
        return {**self.commons,'normalized':data['normalized'],'warehouse_rows':data['warehouse_rows']}
