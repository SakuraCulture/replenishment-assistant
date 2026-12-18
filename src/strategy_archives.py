"""Read-only source selection. Never call workbench restore, adopt, sign or execute."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import sqlite3
import storage_chunks as chunks
from runtime_support import checkpoint
from scheduled_snapshots import Reference, input_view
from strategy_trial_inputs import RefSlice, capture, proof, model_settings
from strategy_trial_store import signature, read, save
from work_repository import read_connection, loads


@dataclass(frozen=True)
class Saved:
    path: Path
    day: str
    store: str
    version: str
    digest: str

    def guard(self, store):
        with closing(read_connection(self.path)) as db:
            if self.store!=store or db.execute('SELECT revision,digest FROM jobs WHERE day=?',
                    (self.day,)).fetchone()!=(self.version,self.digest):
                raise ValueError(store+' 已保存的日常作业发生变化')
        return self.day,self.store,self.version,self.digest

    def tree(self,db):
        row=db.execute('SELECT revision,digest,payload FROM jobs WHERE day=?',(self.day,)).fetchone()
        if not row or row[:2]!=(self.version,self.digest):
            raise ValueError('已保存的日常版本变化，请重新核对')
        manifest=chunks.require_manifest(row[2])
        if manifest['digest']!=self.digest:
            raise ValueError('日常快照摘要与登记不一致')
        return manifest['tree']

    def read(self):
        with closing(read_connection(self.path)) as db:
            return chunks.Reader(db).select(self.tree(db), ('results',self.store))

    def settings(self):
        with closing(read_connection(self.path)) as db:
            raw=chunks.Reader(db).select(self.tree(db), ('results',self.store,'effective_settings'))
            return model_settings(dict(effective_settings=raw))


def chunks_for(reader, tree, path, positions=None):
    node=chunks.node_at(tree,path)
    if node and node[0]=='array':
        indices=range(len(node[1])) if positions is None else positions
        for i in indices:
            yield i,reader.read(node[1][i])
    else:
        yield 0,reader.select(tree,path)


@dataclass(frozen=True)
class SavedRows:
    source: Saved
    locations: tuple

    def guard(self,store):
        return self.source.guard(store), self.locations

    def read(self):
        obj={}
        with closing(read_connection(self.source.path)) as db:
            tree=self.source.tree(db)
            reader=chunks.Reader(db)
            for path,ids in self.locations:
                target=obj
                for name in path[:-1]:
                    target=target.setdefault(name,{})
                target[path[-1]]=[pair for i,block in chunks_for(reader,tree,('loaded',*path),ids)
                                 for pair in block if pair[0]['B']==self.source.store]
        return obj


def saved_inputs(refs,home,cancel):
    """Index source blocks once per unaltered saved version. Never unpack every store per selection."""
    sample=next(iter(refs.values()))
    with closing(read_connection(sample.path)) as db:
        tree=sample.tree(db)
        reader=chunks.Reader(db)
        def field(path,default=None):
            try:
                return reader.select(tree,path)
            except KeyError:
                return default
        if field(('day',))!=sample.day or field(('input_dirty',),True):
            raise ValueError('日常作业原输入待核')
        light={k:field(('loaded',k)) for k in ('config','catalogs','stores','hashes','blocked','supply_route')
               if field_exists(tree,('loaded',k))}
        light['import_audit']={'files':field(('loaded','intake','files')) or field(('loaded','import_audit','files'),[])}
        data=capture(light,refs,cancel)
        profile=field(('profile',))
        sig=proof(profile)
        profiles={s:(profile,sig) for s in refs}
        key=signature('store-blocks',sample.day,sample.version,sample.digest)
        idx=read(home,'blocks',key)
        if idx is None:
            idx=defaultdict(list)
            paths=[('normalized',)]
            if field_exists(tree,('loaded','warehouse_rows')):
                paths.extend(('warehouse_rows',wh) for wh in light.get('catalogs',{}))
            for path in paths:
                places=defaultdict(list)
                counts=defaultdict(int)
                for num,block in chunks_for(reader,tree,('loaded',*path)):
                    checkpoint(cancel)
                    present=set()
                    for fields,meta in block:
                        store=fields['B']
                        present.add(store)
                        counts[store]+=1
                    for store in present:
                        places[store].append(num)
                for s,ids in places.items():
                    idx[s].append((path,ids,counts[s]))
            try:
                save(home,'blocks',key,idx)
            except (OSError,ValueError):
                pass
        for s,ref in refs.items():
            entries=idx.get(s,())
            source=SavedRows(ref,tuple((tuple(path),tuple(ids)) for path,ids,count in entries))
            for path,ids,count in entries:
                target=data[s]
                for name in path[:-1]:
                    target=target.setdefault(name,{})
                target[path[-1]]=RefSlice(source,tuple(path),count)
        return data,profiles


def field_exists(tree,path):
    try:
        return chunks.node_at(tree,path) is not None
    except KeyError:
        return False


class FrozenRun:
    """Read only original digests. Opening the strategy page may not initialize a scheduler."""
    def __init__(self,path,run,db):
        self.path,self.run,self.db=path,run,db
        self.digests=dict(db.execute('SELECT name,digest FROM scheduled_values WHERE run_id=?',(run['id'],)))

    def get(self,rid):
        if self.run['id']!=rid:
            raise ValueError('定时作业身份不一致')
        return self.run

    def value(self,rid,name,default=None):
        self.get(rid)
        row=self.db.execute('SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name=?',
                            (rid,name)).fetchone()
        if not row:
            return default
        if row[0]!=self.digests.get(name):
            raise ValueError('原运行依据发生变化')
        return chunks.load(row[1],self.db,expected=row[0])


def scheduled_inputs(path,day,rid,refs,cancel):
    from scheduled_execution import adopted_catalogs
    from priority_list import is_catalog_profile, catalog_profile
    with closing(read_connection(path)) as db:
        row=db.execute('SELECT payload FROM scheduled_runs WHERE id=? AND day=?',(rid,day)).fetchone()
        if not row:
            raise ValueError('找不到原定时任务')
        run=loads(row[0])
        source=FrozenRun(path,run,db)
        basis=source.value(rid,'basis')
        if not basis:
            raise ValueError('定时作业缺冻结参数，仍可核对库存')
        if day!=run['day']:
            raise ValueError('原运行日期与核对日不符')
        catalogs=adopted_catalogs(source,rid,basis['warehouses'])
        profile=basis['profile']
        if is_catalog_profile(profile):
            profile=catalog_profile(catalogs)
        sig=proof(profile)
        wanted=[item for item in run['stores'] if item['code'] in refs and item['state']=='READY'
                and source.digests.get('result:'+item['code'])==refs[item['code']].digest
                and source.digests.get('input:'+item['code']) and item.get('input')]
        if not wanted:
            return {},{}
        # Each entry must use its own verified category and file provenance.
        result={}
        for item in wanted:
            checkpoint(cancel)
            s=item['code']
            loaded=input_view(source,dict(run,stores=[item]),catalogs,source.digests)
            result.update(capture(loaded,[s],cancel))
        return result,{s:(profile,sig) for s in result}

def find(path,day,stores,cancel,*,before=False):
    """Return candidate descriptors only. Distinct same-day runs need evidence or a choice."""
    candidates=defaultdict(list)
    with closing(read_connection(path)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        op='<' if before else '='
        if {'scheduled_runs','scheduled_values'}<=tables:
            for rid,d,payload in db.execute('SELECT id,day,payload FROM scheduled_runs WHERE day '+op+
                                           '? ORDER BY day DESC,rowid DESC',(day,)):
                checkpoint(cancel)
                run=loads(payload)
                if d!=run['day'] or rid!=run['id'] or run['state'] in ('MISSED','CANCELLED'):
                    continue
                ready={x['code']:x for x in run.get('stores',[]) if x.get('state')=='READY' and x['code'] in stores}
                if not ready:
                    continue
                digests=dict(db.execute('SELECT name,digest FROM scheduled_values WHERE run_id=?',(rid,)))
                for s,item in ready.items():
                    key='result:'+s
                    if not digests.get(key):
                        continue
                    full=bool(item.get('input') and digests.get('input:'+s) and digests.get('basis'))
                    candidates[s].append(dict(id='schedule:'+rid,kind='schedule',label='定时作业',
                        day=d,at=run['updated'],number=rid,full=full,sha=digests[key],
                        ref=Reference(path,rid,key,digests[key])))
        if 'jobs' in tables:
            for d,version,digest,at,summary in db.execute('SELECT day,revision,digest,saved,summary FROM jobs WHERE day '+
                                                         op+'? ORDER BY day DESC',(day,)):
                checkpoint(cancel)
                brief=loads(summary)
                if brief.get('input_dirty',True):
                    continue
                for s,state in brief.get('stores',{}).items():
                    if s in stores and state.get('state')=='已完成':
                        candidates[s].append(dict(id='daily:'+version,kind='daily',label='日常快照',
                            day=d,at=at,number=version,full=True,sha=digest,ref=Saved(path,d,s,version,digest)))
    return candidates


def collect_inputs(inventory,wanted,cancel):
    """Isolate incomplete store inputs while sharing the network-free, immutable basis."""
    grouped=defaultdict(dict)
    current=set()
    for s in wanted:
        chosen=inventory.selected.get(s, {})
        if chosen.get('kind') in ('schedule','daily'):
            grouped[chosen['kind'],chosen['number']][s]=chosen['ref']
        elif chosen.get('kind')=='current':
            current.add(s)
    data=capture(inventory.loaded,current,cancel)
    sig=proof(inventory.profile)
    profiles={s:(inventory.profile,sig) for s in current}
    for (kind,number),refs in grouped.items():
        checkpoint(cancel)
        try:
            if kind=='schedule':
                items,params=scheduled_inputs(inventory.path,inventory.day,number,refs,cancel)
            else:
                items,params=saved_inputs(refs,inventory.home,cancel)
            data.update(items)
            profiles.update(params)
        except (OSError,KeyError,TypeError,ValueError,RuntimeError,sqlite3.Error) as exc:
            for s in refs:
                inventory.problems[s]='原任务输入待核 · '+str(exc)[:120]
    return data,profiles
