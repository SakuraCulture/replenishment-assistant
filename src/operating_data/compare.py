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
            if counts[path]+len(r.get('merged',{}).get('rows',()))!=total:
                raise ReviewRequired('发现去向不明的明细，须先核对')
