"""Assertions for closed daily continuity fixtures. Never activate features here."""
from __future__ import annotations

from operating_data.identity import Access
from operating_data.store import Center


def verify_absent(root,spec,sample,name,digest):
    file=sample/name
    ref=spec['odc']['versions'][name]
    if (not file.resolve().is_relative_to(sample) or file.exists() or ref['source_sha']!=digest
            or ('ax' if name.startswith('sales/') else 'jst')!=ref['access']['platform']):
        raise ValueError('无原件样本路径、来源或摘要不符')
    Center(root/'settings').verify(ref,Access(**ref['access']),'history')


def verify_adoption(walk):
    loaded=walk.win.loaded
    cfg=walk.spec['odc']
    expected=[v for k,v in cfg['versions'].items() if k.startswith('sales/')]
    actual=[f.get('operating',{}).get('ref') for f in loaded['intake']['files']]
    if cfg['mode']=='shadow':
        ok=not any(actual) and bool(getattr(loaded,'secondary',None))
    else:
        ok=(len(actual)==len(expected)>0 and all(expected.count(v)==1 for v in actual)
            and len(set(v['dataset'] for v in actual))==len(actual))
    walk.mark('采用清单逐店核对原采集版本',ok,expected=len(expected),
              mode=cfg['mode'],actual=[v['dataset'] if v else None for v in actual])
