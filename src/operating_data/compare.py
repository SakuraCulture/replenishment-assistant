"""Strict comparison of independent loads and in-memory business results.

No calls to repositories, exports, platform clients or allocations. Only
the process id, worker wall clocks and build metadata are excluded.
"""
from __future__ import annotations

from datetime import date,datetime,time
from decimal import Decimal
import hashlib
import json
import math

from .audit import ReviewRequired


def _key(x):
    return type(x).__name__,str(x)


def _pairs(x,y,at='',limit=16):
    if type(x) is not type(y):
        yield at+' · 类型'
    elif isinstance(x,dict):
        for k in sorted(set(x)|set(y),key=_key):
            loc=at+'/'+str(k)
            if k not in x or k not in y:
                yield loc+' · 字段'
            else:
                yield from _pairs(x[k],y[k],loc)
    elif isinstance(x,(list,tuple)):
        if len(x)!=len(y):
            yield at+' · 行数'
        for i,(l,r) in enumerate(zip(x,y),1):
            yield from _pairs(l,r,at+'/'+str(i))
    elif isinstance(x,float):
        if x.hex()!=y.hex() or not math.isfinite(x):
            yield at+' · 数值'
    elif x!=y:
        yield at+' · 内容'


def differences(left,right,limit=16):
    from itertools import islice
    return list(islice(_pairs(left,right),limit))


def equal(left,right,stage):
    diffs=differences(left,right,1)
    if diffs:
        raise ReviewRequired('双路核对存在差异，停止采用。'+stage+' '+diffs[0][:160])


def _value(v):
    if isinstance(v,(datetime,date,time,Decimal)):
        return [type(v).__name__,str(v)]
    if isinstance(v,set):
        return ['set',sorted(v,key=_key)]
    raise TypeError(type(v).__name__)


def rows_sha(rows):
    sha=hashlib.sha256()
    for row in rows:
        data=json.dumps(row,ensure_ascii=False,default=_value,sort_keys=True,
                        allow_nan=False,separators=(',',':')).encode('utf8')
        sha.update(len(data).to_bytes(8,'big'))
        sha.update(data)
    return sha.hexdigest()


def result(old,new):
    def business(r):
        # engine.run_calculation stamps each completed pass. A sequential
        # pair may finish in different seconds. Preserve presence and verify
        # the exact format, ignoring only that top-level diagnostic value.
        use={k:v for k,v in r.items() if k not in ('task','version')}
        if 'created' in use:
            try:
                stamp=datetime.fromisoformat(use['created'])
                if stamp.tzinfo is not None or stamp.isoformat(timespec='seconds')!=use['created']:
                    raise ValueError
            except (ValueError,TypeError):
                raise ReviewRequired('无法核验结果生成时间') from None
            use['created']=True
        return use
    equal(business(old),business(new),'逐商品计算')
    return {'rows':len(new['rows']),'sha256':rows_sha(new['rows']),'differences':0}


def intake(old,new):
    if old['report']['error'] or new['report']['error']:
        raise ReviewRequired('双路读取至少一侧缺少合格结果')
    equal(old,new,'原表与库内业务输入')
    return {'rows':len(old['staged']),'sha256':rows_sha(old['staged']),'differences':0}


def source_map(staged,selected,conflicts):
    """Account for every staged coordinate including equal duplicates."""
    keep={(r['path'],r['sheet'],r['row']) for r in selected}
    variant={(r['path'],r['sheet'],r['row']):('待选' if c.get('choice') is None else
              '采用' if c['choice']==i else '冲突排除')
             for c in conflicts for i,r in enumerate(c['variants'])}
    known={}
    seen=set()
    result=[]
    for (code,sku),r in staged:
        key=(r['path'],r['sheet'],r['row'])
        if key in seen:
            raise ReviewRequired('输入坐标重复，无法查清去向')
        seen.add(key)
        v=rows_sha([{k:v for k,v in r['values'].items() if v is not None}])
        group=(code,sku,v)
        if key in keep or key in variant:
            if group in known:
                raise ReviewRequired('相同原值被重复采用')
            known[group]=key
            kind=variant.get(key,'采用')
        elif group in known:
            kind='重复合并'
        else:
            raise ReviewRequired('发现去向不明的源行')
        result.append((key,code,sku,kind,known[group],v))
    if not (keep|set(variant))<=seen:
        raise ReviewRequired('已选业务行缺少原始坐标')
    return result


def _ranges_digest(count,origins,ranges):
    payload=json.dumps([count,origins,ranges],ensure_ascii=False,separators=(',',':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _expand_links(value):
    if 'format' not in value:
        for n,i in value['rows']:
            if type(i) is not int or i<0:
                raise ValueError
            sheet,path,target,first=value['sources'][i]
            yield (sheet,n),(path,target,first)
        return
    count,origins,ranges=value['count'],value['origins'],value['ranges']
    if (value['format']!='ranges-v1' or type(count) is not int or count<1 or
            value['sha256']!=_ranges_digest(count,origins,ranges)):
        raise ValueError
    remaining=count
    for index,n,first,size,step in ranges:
        if (any(type(x) is not int for x in (index,n,first,size,step)) or index<0 or
                not 1<=size<=min(1048576,remaining) or step not in (0,1)):
            raise ValueError
        sheet,path,target=origins[index]
        for i in range(size):
            yield (sheet,n+i),(path,target,first+step*i)
        remaining-=size
    if remaining:
        raise ValueError


def merge_links(value):
    """Expand either receipt to (source sheet, row) -> (retained path, sheet, row)."""
    seen=set()
    try:
        for key,target in _expand_links(value):
            if (key in seen or any(not isinstance(x,str) or not x for x in (key[0],*target[:2])) or
                    any(type(n) is not int or not 1<=n<=1048576 for n in (key[1],target[2]))):
                raise ValueError
            seen.add(key)
            yield key,target
    except (ValueError,KeyError,IndexError,TypeError,OverflowError) as exc:
        raise ReviewRequired('重复行坐标或合并依据损坏，请核对原资料') from exc


def _compact(links):
    """Describe full runs only. Never coalesce across a gap, sheet or retained source."""
    keys={}
    ranges=[]
    for (sheet,n),(path,target,first) in sorted(links.items()):
        index=keys.setdefault((sheet,path,target),len(keys))
        if ranges:
            last=ranges[-1]
            k,start,to,size,step=last
            if index==k and n==start+size:
                if size==1 and first-to in (0,1):
                    last[4]=step=first-to
                if first==to+size*step:
                    last[3]+=1
                    continue
        ranges.append([index,n,first,1,0])
    origins=[list(k) for k in keys]
    count=len(links)
    receipt=dict(format='ranges-v1',count=count,origins=origins,ranges=ranges,
                 sha256=_ranges_digest(count,origins,ranges))
    if dict(merge_links(receipt))!=links:
        raise ReviewRequired('重复行归属复核不符')
    return receipt


class MergeLog:
    """Ordinary and conflicting rows already carry their coordinates.
    Only the otherwise invisible equal duplicates need additional links.
    """
    def __init__(self,reports):
        self.reports=reports
        self.index={}

    def merged(self,rec,source):
        path=rec['path']
        if path not in self.reports:
            return
        target=(rec['sheet'],source['path'],source['sheet'],source['row'])
        log=self.reports[path].setdefault('merged',{'sources':[],'rows':[]})
        i=self.index.setdefault((path,target),len(log['sources']))
        if i==len(log['sources']):
            log['sources'].append(list(target))
        log['rows'].append([rec['row'],i])

    def check(self,selected,conflicts):
        from collections import Counter
        counts=Counter(r['path'] for r in selected)
        counts.update(r['path'] for c in conflicts for r in c['variants'])
        for path,r in self.reports.items():
            total=sum(v['rows'] for v in r['verified_stores'].values())
            value=r.get('merged')
            links=dict(merge_links(value)) if value else {}
            if counts[path]+len(links)!=total:
                raise ReviewRequired('发现去向不明的明细，须先核对')
            if len(links)>=64 and 'format' not in value:
                packed=_compact(links)
                if len(packed['ranges'])<len(links)//2 or len(value['sources'])>len(links)//8:
                    r['merged']=packed
