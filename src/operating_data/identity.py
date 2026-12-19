"""Immutable event identities and exact, purpose-scoped access keys."""
from __future__ import annotations
from dataclasses import asdict,dataclass
from datetime import date,datetime
import re

from .audit import token,ReviewRequired


PURPOSES = {'ax':{'replenishment','stockout_analysis'},
            'jst':{'default_catalog','scheduled_replenishment','allocation_baseline','stockout_analysis'}}
FEATURES = {'capture','shadow','daily','update','scheduled','allocation',
            'stockout','strategy','history','backfill','retire'}
READERS = {
    'replenishment':{'daily','update','scheduled','strategy','stockout','history','shadow'},
    'stockout_analysis':{'stockout','history','shadow'},
    'default_catalog':{'daily','scheduled','update','stockout','strategy','history','shadow'},
    # Full archive fields can feed a *product* projection only by explicit
    # opt-in. The other direction is forbidden. A normal catalog cannot
    # replace the refresh required by the allocation protocol.
    'allocation_baseline':{'allocation','history','shadow','daily','update','scheduled','strategy','stockout'},
    'scheduled_replenishment':{'scheduled','daily','update','strategy','history','shadow','stockout'},
}
ISO_MONTH = re.compile(r'[0-9]{4}-(?:0[1-9]|1[0-2])$')
SHA = re.compile(r'[0-9a-f]{64}$')


@dataclass(frozen=True)
class Access:
    platform: str
    account: str
    scope: str
    purpose: str

    def __post_init__(self):
        if (self.purpose not in PURPOSES.get(self.platform, ()) or not SHA.fullmatch(self.account)
                or not self.scope or self.scope.strip()!=self.scope or len(self.scope)>256
                or self.platform=='jst' and self.scope not in ('山东仓','河北仓')):
            raise ReviewRequired('企业、账号绑定、店仓或资料用途无效')

    @property
    def key(self):
        return self.platform,self.account,self.scope,self.purpose

    @property
    def sha(self):
        return token(*self.key)

    def authorize(self, use):
        if use not in READERS[self.purpose]:
            raise ReviewRequired('本项资料不允许用于所选业务')

    @classmethod
    def from_row(cls,row):
        return cls(*(row[n] for n in ('platform','account','scope','purpose')))


@dataclass(frozen=True)
class Event:
    access: Access
    operation: str
    item: str
    task: str
    day: str
    observed: str
    collected: str
    source_sha: str
    size: int
    scope_sha: str
    expected_rows: int | None = None
    origin: str = 'auto'
    binding_version: str = ''
    expected_cols: int | None = None
    template: str = 'current'

    def __post_init__(self):
        if (self.template not in ('current','legacy_catalog')
                or self.template=='legacy_catalog' and (self.access.platform!='jst' or self.origin!='history')
                or any(not isinstance(v,str) or not v.strip() or len(v)>512 for v in
                (self.operation,self.item,self.task,self.observed,self.collected,self.day))
                or not SHA.fullmatch(self.source_sha) or not SHA.fullmatch(self.scope_sha)
                or type(self.size) is not int or self.size<1 or self.origin not in ('auto','history')
                or any(v is not None and (type(v) is not int or v<=0)
                       for v in [self.expected_cols,self.expected_rows])):
            raise ReviewRequired('原作业、范围或回执不全，不推定来源')
        try:
            if (date.fromisoformat(self.day).isoformat()!=self.day or
                    any(datetime.fromisoformat(v).utcoffset() is None for v in (self.collected,self.observed))):
                raise ValueError
        except ValueError as exc:
            raise ReviewRequired('缺少可信业务日或带时区的观察及采集时刻') from exc

    @property
    def id(self):
        return token(self.access.platform,self.operation,self.item)

    @property
    def fingerprint(self):
        # A later scan of an original automatic event does not create another event.
        return token({k:v for k,v in asdict(self).items() if k!='origin' and not (k=='template' and v=='current')})

    @property
    def month(self):
        return self.day[:7]

    def dataset_id(self,codec,parser):
        return token(self.id,codec,parser)
