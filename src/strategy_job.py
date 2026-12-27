"""One isolated, revisioned editing job. Drafts never enter the model's strategy tables."""
from collections import defaultdict
from contextlib import closing
from copy import copy
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from product_catalog import Query
from datetime import date
from hashlib import sha256
import json
from uuid import uuid4
import zlib

import product_strategies as rules
from product_strategies_io import scan, maintenance
from purchase_io import code
from runtime_support import checkpoint
from work_repository import Conflict, read_connection, now, today
from workbench_writer import transaction

ADD, ADJUST, TEMP, CLEAR, STOP, RESUME = ACTIONS = ('新增策略','调整策略','临时调整','清除限制','停用','恢复')
UPSERT, CREATE_ONLY, EDIT_ONLY, LAYER = ADD_MODES = ('新增或更新（推荐）','仅新增','仅调整已有策略','叠加独立策略')
RESELECT = '旧草稿，请选择办理方式'
MODES = ('全部统一','按商品','按门店','逐组合')
SIDES = ('minimum','maximum')
TABLE = 'product_strategy_drafts_v2'
ARCHIVE = 'product_strategy_submissions_v2'
BLOCKS = 'product_strategy_draft_blocks_v3'


def pack(data):
    return zlib.compress(json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False,
                                    default=lambda x:x.isoformat()[:10] if isinstance(x,date) else str(x)).encode(), 2)


def unpack(data):
    return json.loads(zlib.decompress(data))


def pair_of(row):
    return tuple(str(row.get(k, '')).strip() for k in ('store','sku'))


def sheet_job(path, repo, day, progress=lambda _:None, cancel=None):
    entries, _, source = scan(path, progress, cancel, capture=True)
    if not entries:
        raise ValueError('维护表没有记录。')
    j = Job('Excel', day, source=source)
    j.rows = {n:{**v, '_bad':bad} for n,v,bad in entries}
    j.basis = rules.grouped(repo.list(requests=list(j.rows.values())))
    j.active = set(j.rows)
    j.renumber()
    return j


def action(row, fallback):
    return {'启用':RESUME,'停用':STOP,'修改':ADJUST,'新增':ADD}.get(row.get('operation'),fallback)


def matching(rows, op):
    if op == RESUME:
        return [p for p in rows if not p['enabled']]
    if op == STOP:
        return [p for p in rows if p['enabled']]
    return list(rows)


def describe(rule):
    if not rule:
        return '无原策略'
    return (rule['name'] + '  ' + rules.range_text(rule.get('minimum'),rule.get('maximum'))
            + '  ' + rule['start'] + ' 至 ' + (rule.get('end') or '长期')
            + ('  已停用' if not rule['enabled'] else '') + f"  V{rule['revision']:03d}  {rule['id'][:8]}")


@dataclass
class Job:
    kind: str
    day: str = field(default_factory=today)
    uid: str = field(default_factory=lambda:uuid4().hex)
    rev: int = 0
    disk: int = 0
    reason: str = ''
    start: str = ''
    end: str = ''
    name: str = ''
    stores: tuple = ()
    skus: tuple = ()
    rows: dict = field(default_factory=dict)
    basis: dict = field(default_factory=dict)
    edits: dict = field(default_factory=dict)
    active: set = field(default_factory=set)
    source: dict | None = None
    trail: list = field(default_factory=list)
    specs: dict = field(default_factory=dict)
    routes: dict = field(default_factory=dict)
    unresolved: int = 0
    excluded: int = 0
    scope_reasons: tuple = ()
    scope_revisions: dict = field(default_factory=dict)
    scale: int = 3
    operator: str = ''
    withdrawn: set = field(default_factory=set)
    period: int = -1
    only_marked: bool = False
    marks: tuple = ()
    query: str = ''
    drill: tuple | None = None
    context: dict = field(default_factory=dict)
    form: dict | None = None
    intent: str = UPSERT
    new_period: tuple = ()  # approval is valid only for the frozen adjustment subset

    def target(self,n):
        """Resolve a manual add against its captured ledger. Never match on display name."""
        raw=self.row(n)
        base=[v for v in self.basis.get(pair_of(raw),()) if not v.get('closed_by')]
        if self.intent not in ADD_MODES:
            raise ValueError('旧版草稿须重选办理方式，确认是否叠加')
        if self.intent==LAYER:
            return None,'叠加' if base else '新增'
        if self.intent==CREATE_ONLY:
            normal=[p for p in base if not p.get('temporary')]
            if base and (len(normal)!=1 or rules.status(normal[0],self.day)!='生效中'
                         or not rules.has_bounds(normal[0]) or normal[0].get('retirement')):
                raise ValueError('仅新增遇到临时、非生效或多条策略，请先核对原记录')
            return None,'跳过' if base else '新增'
        if not base:
            if raw.get('id') or raw.get('revision') is not None:
                raise ValueError('原策略身份已失效，请核对后重新选择')
            return None,'跳过' if self.intent==EDIT_ONLY else '新增'
        if raw.get('id'):
            choices=[v for v in base if v['id']==raw['id'] and v['revision']==raw['revision']]
            if len(choices)!=1:
                raise ValueError('原版本已变化，请重新核对原记录')
        else:
            choices=base
        if len(choices)!=1:
            raise ValueError('多条候选，点「核对原记录」指定一条，或保留原记录')
        old=choices[0]
        if old.get('temporary'):
            raise ValueError('临时调整不能作为常规策略更新，请在原记录中单独核对')
        if not old['enabled']:
            raise ValueError('原策略已停用，若要恢复请到全部策略记录办理')
        if old['end'] and old['end']<self.day:
            raise ValueError('原策略已到期，请核对有效期或明确叠加')
        if not raw.get('id'):
            if self.start or self.end:
                if (old['start'],old['end'])!=(self.start or self.day,None if self.end=='长期' else self.end):
                    raise ValueError('有效期不同，请核对原记录或明确叠加')
            elif old['end'] or old['start']>self.day:
                raise ValueError('仅有临时或未来策略，请核对原记录或明确叠加')
        return old,'更新'

    def set_intent(self,intent):
        if intent not in ADD_MODES or self.kind!=ADD or self.source:
            raise ValueError('无效的办理方式')
        if self.intent==intent:return
        # Never carry an explicitly selected target through an intent change.
        for n,patch in list(self.edits.items()):
            if 'id' in patch:
                self.edits[n]={k:v for k,v in patch.items() if k not in ('id','revision')}
        self.intent=intent
        self.rev+=1


    def snapshot(self):
        # Published edit records are replaced, never edited in place.
        other = copy(self)
        if self.form:
            other.form = self.form.copy()
        for k in ('rows','basis','edits','active','withdrawn','trail','routes','specs','context'):
            setattr(other,k,getattr(self,k).copy())
        return other

    def renumber(self):
        pairs = [pair_of(self.row(n)) for n in self.active]
        self.stores = tuple(sorted({p[0] for p in pairs}))
        self.skus = tuple(sorted({p[1] for p in pairs}))

    def row(self,n):
        return {**self.rows[n], **self.edits.get(n,{})}

    def dirty(self,n):
        return (self.source is not None or n in self.edits or
                (self.kind==ADJUST and n not in self.withdrawn and bool(self.reason or self.name or self.start or self.end)))

    def pending(self, *, outside=False):
        """The business range is independent of the projection, search and row checks."""
        scope = self.rows.keys()-self.active if outside else self.active
        if self.source:
            return set(scope)
        if self.kind==ADJUST and (self.reason or self.name or self.start or self.end):
            return scope-self.withdrawn
        return self.edits.keys() & scope

    def original(self,n):
        if self.kind==ADD and not self.source:
            try:return self.target(n)[0]
            except ValueError:return None
        row=self.row(n)
        items=self.basis.get(pair_of(row),())
        if self.kind==ADJUST and not row.get('id') and len(items)==1:return items[0]
        return next((p for p in items if p['id']==row.get('id')),None)

    def seed(self, pairs, previous, records=None):
        # Preserve exact sparse selections. Never expand a checked diagonal into a rectangle.
        records = records or {}
        index = {(pair_of(r),self.row(n).get('id') if records else None):n for n,r in self.rows.items()}
        wanted = set()
        serial = max(self.rows,default=0)
        for pair,chosen in pairs:
            if pair not in self.basis:
                self.basis[pair] = previous.get(pair,[])
            found=matching(self.basis[pair],self.kind)
            existing=chosen or (found[0] if len(found)==1 else None)
            entry = {'store':pair[0],'sku':pair[1]}
            if self.kind not in (ADD,TEMP) and existing:
                entry.update(id=existing['id'],revision=existing['revision'])
                if self.kind==ADJUST and chosen and (chosen.get('_picked') or 'enabled' in chosen):
                    entry['_picked']=True
            key=pair,entry.get('id') if records else None
            n=index.get(key)
            if n is None:
                serial+=1
                index[key]=n=serial
                self.rows[n]=entry
                if self.kind in (STOP,RESUME):
                    self.edits[n]={}
            wanted.add(n)
        self.active=wanted
        self.renumber()
        self.rev+=1

    def resize(self, scope, previous):
        if self.source:
            raise ValueError('导入作业以原表行为准。请在表内修正范围。')
        chosen=defaultdict(list)
        if self.kind not in (ADD,TEMP):
            for n in self.rows:
                row=self.row(n)
                if row.get('id'):
                    chosen[pair_of(row)].append(row)
        def items():
            for p in scope.rows:
                for item in chosen.get(p,[None]):
                    yield p,item
        self.seed(items(),previous,records=bool(chosen))
        self.stores,self.skus=tuple(scope.stores),tuple(scope.products)
        self.routes=dict(scope.warehouses)
        self.scope_reasons=tuple((s,k,r) for (s,k),r in scope.reasons.items())
        self.scope_revisions=dict(scope.revisions)
        self.unresolved,self.excluded=scope.unresolved,scope.excluded

    def edit(self, updates, cause='表格编辑'):
        if not updates:
            return
        if not set(updates)<=self.active:
            raise ValueError('存在配置范围以外的操作对象，请重新核对。')
        self.withdrawn.difference_update(updates)
        for n, patch in updates.items():
            old=self.edits.get(n,{})
            fields={**old,**patch}
            if self.source:
                self.trail.append((n,now(),cause,patch))
            self.edits[n]=fields
        if self.source and any(set(d)&{'store','sku'} for d in updates.values()):
            self.renumber()
        self.rev+=1

    def undo(self, keys):
        for n in list(keys):
            if self.source and n in self.edits:
                self.trail.append((n,now(),'撤销修正',{}))
            self.edits.pop(n,None)
            if not self.source:
                self.withdrawn.add(n)
        if self.source:
            self.renumber()
        self.rev+=1

    def local_baseline(self,keys):
        # edit() replaces each row patch. Never retain the mutable edits mapping itself.
        return {n:(self.edits.get(n),n in self.withdrawn) for n in keys}

    def restored_baseline(self):
        if not self.drill:
            return {}
        # r92b1 saved the drill-down and query but no undo baseline. Only the
        # edits present on disk at handover are known, never invent an earlier value.
        axis,key=self.drill
        ids={n for n in self.active if axis in (0,1) and pair_of(self.row(n))[axis]==key}
        prior={int(n):v for n,v in self.context.get('local_seed',{}).items() if int(n) in ids}
        return {**self.local_baseline(ids-prior.keys()),**prior}

    def undo_local(self,keys,baseline):
        keys=set(keys)
        if not keys<=self.active or not keys<=baseline.keys():
            raise ValueError('局部范围已变化，请返回汇总重新进入后再撤销。')
        for n in keys:
            prior,withdrawn=baseline[n]
            if self.source and prior!=self.edits.get(n):
                self.trail.append((n,now(),'撤销局部调整',prior or {}))
            if prior is None:
                self.edits.pop(n,None)
            else:
                self.edits[n]=prior
            if withdrawn:
                self.withdrawn.add(n)
            else:
                self.withdrawn.discard(n)
        if self.source:
            self.renumber()
        self.rev+=1

    def rebind(self,n,entries,p):
        row=self.row(n)
        if pair_of(p)!=pair_of(row):
            raise ValueError('门店或商品与原行不一致。')
        if self.kind!=ADD and row.get('id') and row['id']!=p['id']:
            raise ValueError('原策略身份不一致。请回原记录重新发起。')
        self.basis[pair_of(row)]=entries
        patch=dict(id=p['id'],revision=p['revision'])
        if self.kind==ADJUST:patch['_picked']=True
        self.edit({n:patch},'重新核对指定版本')

    def request(self, n, current):
        raw=self.row(n)
        s,k=pair_of(raw)
        if not s or not k:
            raise ValueError('门店编码缺失' if not s else '商品编码缺失')
        pair=code(raw['store']),code(raw['sku'])
        base=self.basis.get(pair,())
        if self.source:
            if set(raw.get('_bad',())) - set(self.edits.get(n,{})):
                raise ValueError('公式或错误值须改成实际值')
            values={key:v for key,v in raw.items() if not key.startswith('_') and v is not None and v!=''}
            req=maintenance(values,n)
            if req.get('import_match') and not req.get('id'):
                req=rules.maintenance_request(req,{pair:base},self.day)
                if not req.get('id'):
                    req.pop('import_match',None)
            if req.get('enabled') and req.get('id'):
                old=next((p for p in base if p['id']==req['id']),None)
                if old and not old['enabled'] and old.get('end') and old['end']<self.day:
                    raise ValueError('原策略已经到期，请先明确调整有效期再恢复')
        else:
            req=dict(line=n, store=s,sku=k)
            if self.kind==ADD:
                if rules.pair_version(base)!=rules.pair_version(current.get(pair,())):
                    raise ValueError('原版本已变化，请核对最新正式值')
                chosen,op=self.target(n)
                if op=='跳过':return None
                if chosen:
                    req.update(id=chosen['id'],expected=chosen['revision'])
            if self.kind==ADJUST:
                from strategy_adjustment import match,present
                old=match(self,raw,pair,current)
                if old:
                    req.update(id=old['id'],expected=old['revision'])
                elif not any(present(raw.get(k)) for k in SIDES):
                    return None
                elif self.end and not self.start:
                    raise ValueError('新增没有原期限，请指定开始日并确认期限')
            elif self.kind not in (ADD,TEMP):
                if not raw.get('id'):
                    raise ValueError('缺少原策略身份，请定位一条具体规则')
                req.update(id=raw['id'],expected=raw['revision'])
            if self.kind in (STOP,RESUME):
                req['enabled']=self.kind==RESUME
                original=self.original(n)
                if not original or original['enabled']==req['enabled']:
                    raise ValueError('原策略当前状态不适用，请核对原记录')
                if req['enabled'] and original['end'] and original['end']<self.day:
                    raise ValueError('原策略已经到期，请先明确调整有效期再恢复')
            else:
                for key in SIDES:
                    if key in raw:
                        if self.kind in (ADJUST,ADD) and isinstance(raw[key],str) and not raw[key].strip():continue
                        if self.kind==CLEAR and raw[key] is not None:
                            raise ValueError('清除限制只能选择要移除的一侧')
                        req[key]=raw[key]
                if self.kind==CLEAR and not any(k in req for k in SIDES):
                    raise ValueError('请选择要清除的下限或上限')
                if self.kind!=CLEAR:
                    if self.reason.strip():
                        req['reason']=self.reason.strip()
                    if self.name.strip():
                        req['name']=self.name.strip()
                    if self.kind==TEMP and not (self.start and self.end):
                        raise ValueError('临时调整必须明确生效日期和截止日期')
                    if self.start:
                        req['start']=rules.end_date(self.start)
                    if self.end:
                        req['end']=None if self.end=='长期' else rules.end_date(self.end)
                    if self.kind==TEMP and not req.get('end'):
                        raise ValueError('临时调整必须指定截止日期')
        if not self.source and self.kind==TEMP:
            req['temporary']=True
        if self.kind==ADJUST and not self.source and not req.get('id') and self.new_period:
            start,end=self.new_period
            if not start:raise ValueError('新增必须明确开始日')
            req.update(start=rules.end_date(start),end=rules.end_date(end))
        if self.kind==ADD and not self.source and req.get('id'):
            # Reapplying an identical quantity must not rewrite a reason or name.
            def equivalent(key):
                value=req.get(key,chosen.get(key))
                if key in SIDES and value is not None:value=rules.decimal(value,'持有量')
                return value==chosen.get(key)
            if all(equivalent(key) for key in (*SIDES,'start','end')):
                req.pop('reason',None)
                req.pop('name',None)
        if not self.source and self.kind in (ADD,TEMP,ADJUST):
            if raw.get('upper_mode'):
                req['upper_mode']=raw['upper_mode']
            elif not req.get('id'):
                req['upper_mode']='箱规兼容'
        # Compare the whole pair, including other overlapping records.
        if rules.pair_version(base)!=rules.pair_version(current.get(pair,())):
            raise ValueError('原版本已变化，请核对最新正式值')
        req['pair_version']=rules.pair_version(base)
        return req

    def state(self, omit=()):
        skip=set(omit)
        kept=self.rows.keys()-skip
        pairs={pair_of(self.row(n)) for n in kept}
        common={k:getattr(self,k) for k in ('kind','day','uid','rev','reason','start','end','name','stores','skus',
                                           'scale','unresolved','excluded','operator','period','only_marked','query','drill')}
        if self.kind==ADD and not self.source:common['intent']=self.intent
        common.update(scope_reasons=self.scope_reasons,scope_revisions=self.scope_revisions,context=self.context,marks=sorted(set(self.marks)&kept & self.active),withdrawn=sorted(self.withdrawn & kept),
                      specs={k:{f:(sorted(v) if isinstance(v,frozenset) else v)
                                for f,v in asdict(q).items()} for k,q in self.specs.items()},
                      rows=[(i,d) for i,d in self.rows.items() if i in kept],
                      edits=[(i,d) for i,d in self.edits.items() if i in kept],
                      basis=[(p,v) for p,v in self.basis.items() if p in pairs and v],
                      active=sorted(self.active-skip),trail=self.trail,
                      routes=[(p,v) for p,v in self.routes.items() if p in pairs],file=self.source['file'] if self.source else None)
        if self.form:
            common['form']=self.form
        if skip:
            available={pair_of(self.row(n)) for n in common['active']}
            common['stores']=sorted({s for s,k in available})
            common['skus']=sorted({k for s,k in available})
            # A subset must be revalidated against the newly saved versions on reopening.
            common.update(query='',drill=None,context={},only_marked=False)
        return common

    def export_state(self,omit=()):
        return pack(self.state(omit))


def drafts(repo,*,versions=False):
    with closing(read_connection(repo.path)) as db:
        from strategy_store_scope import list_rows
        db.execute('BEGIN')
        fields='id,title,stamp,version' if versions else 'id,title,stamp'
        records=list_rows(db,fields)
        if db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(TABLE,)).fetchone():
            records.extend(db.execute(f'SELECT {fields} FROM {TABLE}'))
        return sorted(records,key=lambda r:r[2],reverse=True)


def encode_draft(j):
    """Small drafts stay self-contained. In large jobs don't rewrite 90k rows for one edit."""
    doc=j.state()
    blocks={}
    if len(j.rows)>512:
        manifest={}
        for key in ('rows','edits','basis','active','withdrawn','marks','routes','trail'):
            values=doc.pop(key)
            manifest[key]=[]
            for i in range(0,len(values),512):
                raw=pack(values[i:i+512])
                digest=sha256(raw).hexdigest()
                manifest[key].append(digest)
                blocks[key,i//512]=(digest,raw)
        doc['_blocks']=manifest
    return pack(doc),blocks


def decode_draft(db,uid,data):
    obj=unpack(data)
    if obj.get('uid')!=uid:
        raise Conflict('作业身份与草稿不符，未加载。')
    manifest=obj.pop('_blocks',None)
    if manifest:
        blocks={(k,i):b for k,i,b in db.execute(f'SELECT section,part,body FROM {BLOCKS} WHERE job=?',(uid,))}
        for k,hashes in manifest.items():
            obj[k]=[]
            for i,digest in enumerate(hashes):
                raw=blocks.get((k,i))
                if not raw or sha256(raw).hexdigest()!=digest:
                    raise Conflict('草稿分段缺失或校验未通过，未载入部分内容。')
                obj[k].extend(unpack(raw))
    return obj


def load_job(repo,uid):
    with closing(read_connection(repo.path)) as db:
        # A concurrent autosave must not mix one manifest with a different set of rows.
        db.execute('BEGIN')
        from strategy_store_scope import read as continuation
        rec=continuation(db,uid)
        if not rec and db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(TABLE,)).fetchone():
            rec=db.execute(f'SELECT version,payload,original FROM {TABLE} WHERE id=?',(uid,)).fetchone()
        if not rec:
            raise Conflict('原作业已处理，请刷新草稿。')
        disk,data,content=rec
        obj=decode_draft(db,uid,data)
    info=obj.pop('file')
    obj['source']={'content':content,'file':info} if info else None
    for key in ('edits','rows'):
        obj[key]=dict(obj[key])
    obj['active']=set(obj['active'])
    obj['marks']=tuple(obj.get('marks',()))
    obj['drill']=tuple(obj['drill']) if obj.get('drill') else None
    obj['withdrawn']=set(obj.get('withdrawn',()))
    for key,d in obj.get('specs',{}).items():
        for f in ('tags','excluded','batch'):
            if d.get(f) is not None:
                d[f]=frozenset(d[f])
        d['category']=tuple(d['category'])
        for f in ('price','box','outbound'):
            d[f]=tuple(None if x is None else Decimal(str(x)) for x in d[f])
        obj['specs'][key]=Query(**d)
    for key in ('basis','routes'):
        obj[key]={tuple(p):v for p,v in obj[key]}
    for key in ('stores','skus'):
        obj[key]=tuple(obj[key])
    if obj.get('kind')==ADD and not info:obj.setdefault('intent',RESELECT)
    # v2/v3 storage deliberately elides every empty baseline. Only restore that
    # representation after the entire manifest has passed its integrity checks.
    if obj.get('kind') in (ADD,ADJUST) and not info:
        for row in obj['rows'].values():
            obj['basis'].setdefault(pair_of(row),[])
    return Job(**obj,disk=disk)


def draft_title(j,omit=()):
    rest=j.active-set(omit)
    stores=set()
    skus=set()
    for n in rest:
        s,k=pair_of(j.row(n))
        stores.add(s)
        skus.add(k)
    name=j.reason or j.name or (j.source or {}).get("file",{}).get("name","未填写原因")
    pending=len(j.pending() & rest)
    outside=len(j.pending(outside=True))
    return (f'{j.kind} · {name} · {len(stores)} 店 / {len(skus)} 款 · 待核对 {pending:,} 组'
            + (f' · 范围外 {outside:,} 组' if outside else '')+f' · {j.uid[:8]}')


def persist(db,j,payload,blocks=None,*,title=None):
    from strategy_lifecycle import check_draft
    check_draft(db,'job',j.uid)
    db.execute(f'''CREATE TABLE IF NOT EXISTS {TABLE}(
        id TEXT PRIMARY KEY,version INTEGER,title TEXT,stamp TEXT,payload BLOB,original BLOB)''')
    actual=db.execute(f'SELECT version FROM {TABLE} WHERE id=?',(j.uid,)).fetchone()
    if (actual[0] if actual else 0)!=j.disk:
        raise Conflict('草稿已被其他窗口更新或正式保存，请重新打开。')
    if not actual and db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(ARCHIVE,)).fetchone():
        if db.execute(f'SELECT 1 FROM {ARCHIVE} WHERE job=? LIMIT 1',(j.uid,)).fetchone():
            raise Conflict('此作业已提交，请刷新后查阅回执。')
    if blocks:
        db.execute(f'''CREATE TABLE IF NOT EXISTS {BLOCKS}(
            job TEXT,section TEXT,part INTEGER,digest TEXT,body BLOB,PRIMARY KEY(job,section,part))''')
        old={(k,i):h for k,i,h in db.execute(f'SELECT section,part,digest FROM {BLOCKS} WHERE job=?',(j.uid,))}
        db.executemany(f'INSERT OR REPLACE INTO {BLOCKS} VALUES(?,?,?,?,?)',
            ((j.uid,k,i,h,b) for (k,i),(h,b) in blocks.items() if old.get((k,i))!=h))
        db.executemany(f'DELETE FROM {BLOCKS} WHERE job=? AND section=? AND part=?',
            ((j.uid,k,i) for k,i in old.keys()-blocks.keys()))
    elif db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(BLOCKS,)).fetchone():
        db.execute(f'DELETE FROM {BLOCKS} WHERE job=?',(j.uid,))
    if payload is None:
        db.execute(f'DELETE FROM {TABLE} WHERE id=?',(j.uid,))
        return
    meta=(j.disk+1,title or draft_title(j),now(),payload)
    if actual:
        db.execute(f'UPDATE {TABLE} SET version=?,title=?,stamp=?,payload=? WHERE id=?',(*meta,j.uid))
    else:
        db.execute(f'INSERT INTO {TABLE} VALUES(?,?,?,?,?,?)',(j.uid,*meta,j.source['content'] if j.source else None))


def view_stamp(j):
    return j.uid,j.rev,j.day,j.marks


def save_job(repo,j,progress=lambda _:None,cancel=None,*,written=None):
    if j.form and j.form.get('rounds'):
        from strategy_store_scope import persist as retain
        with transaction(repo.path,cancel,operation='product_strategy.draft') as db:
            retain(db,j)
        return j.disk+1
    if j.disk and len(j.rows)>512 and written==view_stamp(j):
        # The same writer flushed this exact revision and set of checkmarks.
        # Only replace its view header; never regenerate rows for a tab switch.
        with transaction(repo.path,cancel,operation='product_strategy.draft') as db:
            found=db.execute(f'SELECT version,payload FROM {TABLE} WHERE id=?',(j.uid,)).fetchone()
            if not found or found[0]!=j.disk:
                raise Conflict('草稿已被其他窗口更新或正式保存，请重新打开。')
            doc=unpack(found[1])
            if (doc['uid'],doc['rev'],doc['day'])!=written[:3] or '_blocks' not in doc:
                raise Conflict('草稿与已保存的版本不符，请重新打开。')
            for name in ('scale','query','drill','context','only_marked','operator'):
                doc[name]=getattr(j,name)
            db.execute(f'UPDATE {TABLE} SET version=?,stamp=?,payload=? WHERE id=?',
                       (j.disk+1,now(),pack(doc),j.uid))
        return j.disk+1
    data,blocks=encode_draft(j)
    title=draft_title(j)
    with transaction(repo.path,cancel,operation='product_strategy.draft') as db:
        persist(db,j,data,blocks,title=title)
    return j.disk+1



def abandon(repo,j):
    if j.disk:
        with transaction(repo.path,operation='product_strategy.discard') as db:
            persist(db,j,None)


def classify(issue):
    text=issue['reason']
    if text.startswith('库存上下限冲突'):
        return '上下限冲突'
    for kind,parts in (
        ('日期错误',('Invalid isoformat','day is out of range','month must','有效期','到期','日期')),
        ('版本变化',('已变化','已有变更','已变更')),('缺少原策略或版本',('版本','身份不一致','匹配多条','原策略','可修改')),
        ('重复记录',('重复','相同策略')),('上下限冲突',('冲突',)),('门店匹配',('门店','店铺')),
        ('商品匹配',('商品','单位','编码')),('缺少经营原因',('经营原因',)),
        ('操作类型',('操作','状态','明确新增')),('数量格式',('数量','持有量','数值','库存限制','实际值'))):
        if any(t in text for t in parts):
            return kind
    return '其他待修正'


def examine(j, keys, repo, catalog, stores, cancel=None):
    keys=tuple(sorted(keys))
    requests,issues=[],[]
    original=[j.row(n) for n in keys]
    current=rules.grouped(repo.list(requests=original))
    for i,n in enumerate(keys):
        if i%256==0:
            checkpoint(cancel)
        try:
            req=j.request(n,current)
            if req is not None:requests.append(req)
        except (ValueError,TypeError,OverflowError,ArithmeticError) as exc:
            store,sku=pair_of(original[i])
            msg=str(exc)
            if any(t in msg for t in ('Invalid isoformat','day is out of range','month must')):
                msg='日期错误，请按年-月-日填写有效日期'
            issues.append(dict(line=n,store=store,sku=sku,reason=msg))
    products=catalog.validation({r['sku'] for r in requests}) if catalog else {}
    proposal=rules.prepare([p for rows in current.values() for p in rows],requests,stores,products,j.day,cancel=cancel)
    proposal['notices']+=issues
    return proposal,products,current


def recovered_submission(repo, j, review, actor):
    """Resolve an ambiguous commit by the original receipt, never by matching similar amounts."""
    from work_repository import loads
    with closing(read_connection(repo.path)) as db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name=?",(ARCHIVE,)).fetchone():
            return None
        found=db.execute(f'SELECT job,operator,details FROM {ARCHIVE} WHERE token=?',(review['token'],)).fetchone()
        if not found:
            return None
        audit=unpack(found[2])
        if (found[:2]!=(j.uid,actor) or audit['revision']!=j.rev or audit['submitted']!=sorted(review['keys']) or
                audit.get('operation')!=j.kind or audit.get('day')!=j.day):
            raise Conflict('原作业回执与当前范围不符，请查看保存历史。')
        saved=[]
        changes=review['proposal']['changes']
        if len(audit['saved'])!=len(changes):
            raise Conflict('原策略保存记录不完整，请核对回执。')
        for (line,ident,revision,action),change in zip(audit['saved'],changes):
            rec=db.execute('SELECT payload FROM product_holding_versions WHERE id=? AND revision=?',
                           (ident,revision)).fetchone()
            entry=loads(rec[0]) if rec else {}
            if (change['line']!=line or entry.get('action')!=action or
                    any(entry.get(k)!=v for k,v in change['values'].items())):
                raise Conflict('回执或策略版本不一致，请核对保存历史。')
            saved.append(entry)
        return saved,bool(audit.get('retained'))


def commit(j,review,repo,cache,stores,actor,progress,cancel):
    if j.form:
        from catalog_write_lock import lock_file
        from pathlib import Path
        # Same lock order as directory adoption. Re-read the roster inside it,
        # then let the policy writer check the version proof under transaction.
        with lock_file(Path(repo.path).parent/'aoxiang/.store-directory.write-lock',cancel,timeout=12):
            return _commit(j,review,repo,cache,stores,actor,progress,cancel)
    return _commit(j,review,repo,cache,stores,actor,progress,cancel)


def _commit(j,review,repo,cache,stores,actor,progress,cancel):
    from product_strategy_ui import save_checked,roster
    if not actor.strip() or actor!=j.operator:
        raise Conflict('经办人已变化，请重新核对。')
    if review['key']!=(j.uid,j.rev) or review['proposal']['notices'] or j.day!=today():
        raise Conflict('日期、草稿或核对结果已变化，请重新核对。')
    mixed=j.kind==ADJUST and not j.source
    if not review['proposal']['changes'] and not j.form and not mixed:
        raise ValueError('没有实际变更。')
    keys=frozenset(review['keys'])
    expected=keys
    if mixed:
        from strategy_adjustment import verify,partition,seal,MODIFY
        # A fully selected, updates-only review from the older direct save entry
        # proves each existing ID. Never infer an approval to create or skip.
        if 'adjustment' not in review:
            groups=partition(j,review,keys)
            if groups[MODIFY]!=keys or not keys:
                raise Conflict('混合调整须先核对实际修改和新增范围')
            review=review.copy()
            seal(j,review,groups,False)
        expected=verify(j,review)
    if j.kind==ADD and not j.source:
        if j.intent not in ADD_MODES:raise Conflict('请重选办理方式')
        confirmed=[j.request(n,j.basis) for n in sorted(keys)]
        if [x for x in confirmed if x is not None]!=review['proposal']['requests']:
            raise Conflict('办理方式或目标策略已变化，请重新核对')
        expected={x['line'] for x in confirmed if x is not None}
    if j.form:
        ledger=review['ledger']
        from strategy_store_scope import validate_book, validate_selection
        validate_book(j)
        validate_selection(j,review)
        expected={n for n,r in ledger.items() if r['state']!='跳过' and not r.get('unchanged_state')}
    if not keys<=j.active or {req['line'] for req in review['proposal']['requests']}!=expected:
        raise Conflict('提交清单与核对范围不一致。')
    if j.source and keys!=j.active and not (j.form and review.get('division')):
        raise Conflict('Excel 需完整核对所有导入行。')
    split=j.form and (j.form.get('rounds') or review.get('division'))
    pending=bool(j.active-keys) if split else any(j.dirty(n) and n not in keys for n in j.rows)
    payload=j.export_state(keys) if pending and not split else None
    title=draft_title(j,keys) if pending and not split else None
    basis=review.get('store_versions',{})
    def verify_basis(db):
        if mixed:
            from strategy_adjustment import check_skips
            check_skips(db,j,review)
        if j.form:
            from strategy_import import verify
            verify(db,j,review)
        # Also check unedited SKUs: store budget coupling may have changed the comparison.
        if basis and rules.exists(db):
            current=defaultdict(list)
            for s,ident,revision in db.execute(f'SELECT store,id,revision FROM {rules.TABLE} WHERE store IN (SELECT value FROM json_each(?))',
                                               (json.dumps(list(basis)),)):
                current[s].append((ident,revision))
            if any(tuple(sorted(current[s]))!=original for s,original in basis.items()):
                raise Conflict('同店其他策略已变化，资金测算需重新核对。')
        elif any(basis.values()):
            raise Conflict('原策略依据已变化，请重新核对。')
    proposal=review['proposal']
    snapshot=roster(repo.path)
    if 'roster' in review:
        from strategy_analysis import roster_proof
        proof=roster_proof(snapshot,review['roster'])
        changed=[s for s,signature in proof.items() if signature!=review['roster'][s]]
        if changed:
            raise Conflict('门店清单或供货关系已变化，请重新核对 · '+'、'.join(changed[:5]))
    def finalize(db, saved, stamp):
        if j.day!=today():
            raise Conflict('核对日已变更，请按最新业务日期重新核对。')
        if not split:
            persist(db,j,payload,title=title)
        db.execute(f'''CREATE TABLE IF NOT EXISTS {ARCHIVE}(
            token TEXT PRIMARY KEY,job TEXT,stamp TEXT,operator TEXT,details BLOB)''')
        from strategy_lifecycle import binding
        trail=dict(job=j.uid,revision=j.rev,operation=j.kind,corrections=j.trail,tenant=binding(repo.path),
                   day=j.day,model=review['model'],catalog_sha256=sha256(pack(review['signatures'])).hexdigest(),
                   impact=review['summary'],retained=pending,stage=review.get('phase'),
                   scope_note=review.get('scope_note'),coverage=review.get('coverage',{}),
                   measured=sorted(review.get('complete',())), model_errors=review.get('model_errors',{}),
                   input_evidence=review.get('inputs',{}),trials=review.get('audit',{}),
                   basis_sha256=sha256(pack(basis)).hexdigest(),
                   saved_lines=[c['line'] for c in proposal['changes']],
                   file=j.source['file'] if j.source else None,submitted=sorted(keys),
                   saved=[(c['line'],p['id'],p['revision'],p['action']) for c,p in zip(proposal['changes'],saved)])
        if mixed:
            from strategy_adjustment import receipt
            receipt(j,review,trail)
        if j.kind==ADD and not j.source:
            trail.update(intent=j.intent,skipped=sorted(keys-expected))
        if j.form:
            from strategy_import import record
            record(db,j,review,saved,trail)
            if split:
                from strategy_store_scope import advance
                advance(db,j,review,trail)
        db.execute(f'INSERT INTO {ARCHIVE} VALUES(?,?,?,?,?)',
                   (review['token'],j.uid,stamp,actor,pack(trail)))
    try:
        if mixed and not proposal['changes']:
            # Close only a verified no-op batch. Do not fabricate a business version.
            with transaction(repo.path,cancel,operation='product_strategy.draft') as db:
                verify_basis(db)
                finalize(db,[],now())
            return [],pending
        return save_checked(repo,cache,proposal,snapshot,review['products'],review['signatures'],
                            actor,j.source,progress,cancel,finalize=finalize,preflight=verify_basis,
                            **({'record_unchanged':True} if j.form else {})),pending
    except Exception:
        recovered=recovered_submission(repo,j,review,actor)
        if recovered is not None:
            return recovered
        raise
