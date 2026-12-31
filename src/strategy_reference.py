"""Admitted store files are inventory evidence, never an automatic suggestion by themselves."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import admission
from aoxiang_acquisition import manifest, verify_loaded
from batch_service import load
from model import number
from quantity_contract import default_outbound_step
from product_strategy_impact import source_day
from runtime_support import checkpoint
from store_originals import _records
from warehouse_catalog import Repository, route_store
from supply_exceptions import records
from work_repository import read_connection


@dataclass(frozen=True)
class Advice:
    path: Path
    day: str
    store: str
    command: str
    digest: str

    def receipt(self,*,explicit_intake=False):
        root=self.path.parent/'aoxiang'
        job=next(_records(root,self.day,self.command),None)
        if not job or job['state'] in ('ENDED','CANCELLED') or self.store in job['context'].get('local_ended_codes',()):
            raise ValueError('原采集记录已发生变化')
        value=manifest(job,root/'component-state',allow_active=True,only={self.store},use='strategy',
                       explicit_intake=explicit_intake)
        if len(value['files'])!=1 or value['files'][0]['sha256']!=self.digest:
            raise ValueError('原件摘要或数量待核')
        return value

    def context(self):
        with closing(read_connection(self.path)) as db:
            return admission.snapshot(self.path,self.store,db=db,day=self.day)

    def guard(self,store):
        if self.store!=store:
            raise ValueError('补货建议归属变化')
        value=self.receipt()
        fixed=(self.day,self.store,self.command,self.digest,value['request']['account_binding'],
               Repository(self.path.parent).routes().get(self.store),self.context()['revision'])
        head = records(self.path, {store}).get(store)
        if head:
            fixed += (head['checksum'],)
        choice=value['files'][0].get('operating',{})
        return (*fixed,choice['ref']) if choice.get('mode')=='active' else fixed

    def read(self):
        value=self.receipt()
        repo=Repository(self.path.parent)
        from operating_data.readers import paths_for
        raw=load(paths_for(value,use='strategy'),repo,use='strategy')
        verify_loaded(value,raw)
        if raw.get('blocked') or set(raw['stores'])!={self.store} or not raw['normalized']:
            raise ValueError('本店建议缺明细、归属不一致或存在冲突')
        route=repo.routes().get(self.store)
        # Unsaved primary/secondary choices are never guessed or copied from other stores.
        if raw.get('catalogs'):
            if not route:
                raise ValueError('未核实本店供货顺序，先在门店档案核对供货关系')
            raw=route_store(raw,self.store,route,records(self.path,{self.store}).get(self.store))
        elif records(self.path,{self.store}).get(self.store,{}).get('items'):
            raise ValueError('分仓禁供缺少本店供货仓依据')
        raw=admission.apply(raw,self.store,self.context())
        result=dict(store=self.store,rows=[],import_audit=dict(files=raw['intake']['files']))
        if source_day(result,self.store)!=self.day:
            raise ValueError('原件未能证明本店及核对日')
        for row,meta in raw['normalized']:
            o=default_outbound_step(row.get('O')) if row.get('_source')=='资料匹配' else row.get('O')
            step=1 if o=='/' else o if number(o) and o>0 else None
            result['rows'].append(dict(row,BD=step,_meta=meta))
        return result


def advice(path,day,stores,cancel):
    found=defaultdict(list)
    for job in _records(path.parent/'aoxiang',day):
        checkpoint(cancel)
        if job['state'] in ('CANCELLED','ENDED'):
            continue
        ended=set(job['context'].get('local_ended_codes',()))
        for item in job['record'].get('items',()):
            s=item.get('warehouse_code')
            if s not in stores or s in ended or item.get('state')!='SUCCEEDED':
                continue
            digest=item.get('result',{}).get('sha256')
            if not digest:
                continue
            found[s].append(dict(kind='ax',id='ax:'+job['id'],label='已验收建议',number=job['id'],day=day,
                at=job['context'].get('created',''),sha=digest,full=False,ref=Advice(path,day,s,job['id'],digest)))
    return found
