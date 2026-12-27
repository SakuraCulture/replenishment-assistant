"""Turn a complete import job into requests for the existing holding-policy engine."""
from collections import defaultdict, Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import product_strategies as rules
import strategy_import_files as files
from product_strategy_identity import unit_name
from product_strategies_io import maintenance, LONG, DateError, import_day
from purchase_io import code
from runtime_support import checkpoint
from strategy_job import Job, pair_of, unpack, ARCHIVE
from work_repository import Conflict, now, today, read_connection

AUTO, ADD, EDIT, OFF, ON, APPLY = MODES = (
    '新增或更新','仅新增','仅修改','批量停用','批量恢复','应用其他电脑的策略')
HINTS = (
    '例如统一设置最高持有量 1。唯一生效常规按原编号更新，日期留空沿用，填写会改期。没有策略才新建。',
    '例如给未配置的店品新增下限。按本机门店和商品编码判断，已有生效常规保留跳过。来源编号和版本仅供追溯。',
    '例如把原上限调到 5。未找到原策略时先核对，不会新建。',
    '例如停止一批原限制。只填两列编码即可，保留数量和有效期。',
    '例如重新启用已停用的原策略。只填两列编码即可，不会新建或延长有效期。',
    '例如将开发机选定的策略交给业务机。本机核对企业、店品和期间，保留本机编号和版本。')
OUTCOMES = ('新增','更新','无变化','停用','恢复','跳过','待处理')
REFS='product_strategy_import_origins_v1'


def begin(path,options,progress,cancel):
    path=Path(path)
    if path.suffix.lower()!='.xlsx':
        raise ValueError('请使用 .xlsx 文件。')
    raw=path.read_bytes()
    if not raw:
        raise ValueError('文件为空，请重新选择。')
    provenance={}
    kind,rows,meta=files.load(raw,options['mode']==APPLY,options.get('scope',''),progress,cancel,provenance=provenance)
    file={'name':path.name,'sha':sha256(raw).hexdigest()}
    job=Job('Excel 导入',source=dict(file=file,content=raw),rows=rows,active=set(rows))
    job.form=dict(options,type=kind,transfer=meta,undo=[],token=uuid4().hex,
                  raw=files.digest(list(rows.items())),**provenance)
    job.renumber()
    return job


def set_options(job,options):
    if job.form.get('rounds') and options['mode']!=job.form['mode']:
        raise Conflict('已分批办理，请沿原业务目的续办')
    if options['mode'] not in MODES or (options['mode']==APPLY)!=bool(job.form['transfer']):
        raise ValueError('导入方式与文件类型不符，请重新选择文件。')
    if options['mode']==APPLY and options['scope']!=job.form['transfer']['企业范围']:
        raise ValueError('本机企业范围与交接清单不符。')
    for field in ('start','end'):
        if options[field] and not (field=='end' and options[field]==LONG):
            import_day(options[field],files.TITLES[field])
    if any(job.form.get(k)!=v for k,v in options.items()):
        if job.form['mode']!=options['mode']:
            job.edits={}
            job.form['undo']=[]
            job.renumber()
        job.trail.append((0,now(),'变更统一设置',options))
        job.form.update(options)
        job.rev+=1


def correct(job,updates,cause):
    if not updates:
        raise ValueError('请先明确勾选本次要处理的行。')
    for n,delta in updates.items():
        if n not in job.active:
            raise ValueError('修正行不在本次范围。')
        if job.form['mode']==APPLY and (set(delta)-{'_skip','_target','_ack'}):
            raise ValueError('不能改写交接清单。请保留本机或从来源电脑重新导出。')
        if set(delta)&{'store','sku'}:
            if str(delta.get('store','')).strip() in job.form.get('closed_stores',()):
                raise Conflict('该门店已办理，只能修正到尚未办理的门店')
            delta.update(_target=None,_ack=None)
    # Replace the list rather than mutating one shared by a worker snapshot.
    job.form['undo']=[*job.form['undo'][-19:],[(n,job.edits.get(n,{})) for n in updates]]
    job.edit(updates,cause)
    job.marks=()


def undo(job):
    stack=job.form['undo']
    if not stack:
        raise ValueError('尚未进行修正。')
    for n,old in stack[-1]:
        job.trail.append((n,now(),'撤销上次修正',old))
        if old:
            job.edits[n]=old
        else:
            job.edits.pop(n,None)
    job.form['undo']=stack[:-1]
    job.rev+=1
    job.marks=()
    job.renumber()


def _references(job,keys):
    rows=[job.row(n) for n in keys]
    if job.form['mode']==ADD:
        return [dict(store=r.get('store'),sku=r.get('sku')) for r in rows]
    return rows


def recheck(job,repo,cancel):
    # Refresh only on an explicit recheck. Bound rows still carry their own revision.
    checkpoint(cancel)
    from strategy_store_scope import recheck as check_book
    check_book(job,repo)
    refs=_references(job,sorted(job.active))
    targets={pair_of(r) for r in refs}
    current=rules.grouped(repo.list(requests=refs))
    removed={pair for pair,entries in job.basis.items()
             if (job.form["mode"]!=ADD or pair in targets) and
             {p['id'] for p in entries} - {p['id'] for p in current.get(pair,())}}
    if removed:
        job.form['exited']=sorted(set(job.form.get('exited',())) |
                                  {n for n in job.active if pair_of(job.row(n)) in removed})
    job.basis=current
    if not job.rev or job.day!=today():
        job.rev+=1
    job.day=today()
    job.form['token']=uuid4().hex


def barcode(catalog,sku):
    p=catalog.products.get(sku) if catalog else None
    return '|'.join(sorted(str(k) for k in (getattr(p,'barcodes',()) or ()) if k))


def export_scope(path,entries,scope,repo,stores,catalog,progress,cancel):
    current={p['id']:p for p in repo.list(requests=entries)}
    result=[]
    for p in entries:
        checkpoint(cancel)
        if current.get(p['id'])!=p:
            raise Conflict('导出范围内的原策略已变化，请刷新后重选。')
        s,k=pair_of(p)
        if s not in stores or stores[s].get('outside'):
            raise ValueError('来源门店不在本机目录，请核对 '+s)
        result.append(dict(p,store_name=stores[s]['name'],origin=p['id'],origin_revision=p['revision'],
                           barcode=barcode(catalog,k),enabled='启用' if p['enabled'] else '停用'))
    return files.transfer(path,result,scope,progress,cancel)


class Problem(ValueError):
    def __init__(self,group,msg,advice,field='',*,locked=False):
        super().__init__(msg)
        self.group=group
        self.advice=advice
        self.field=field or group
        self.locked=locked


def prior_keys(job):
    if job.form['mode']==APPLY:
        return {n:files.digest(['交接',job.form['scope'],raw['origin']]) for n,raw in job.rows.items()}
    # Protect corrections when the uncorrected original is imported again.
    original=job.form.get('original_key',job.form['raw'])
    return {n:files.digest(['原件',original,job.form['mode'],n]) for n in job.rows}


def prior(db,keys):
    if not db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(REFS,)).fetchone():
        return {}
    return {k:(i,v,h) for k,i,v,h in db.execute(f'''SELECT origin,target,revision,source_version
        FROM {REFS} WHERE origin IN (SELECT value FROM json_each(?))''',(json.dumps(list(keys.values())),))}


def _locate(job,n,raw,existing,prev,stores,products,codes):
    """Resolve intent before any numerical comparison. Never use a foreign primary key."""
    pair_guard=rules.pair_version(existing)
    existing=[p for p in existing if not p.get('closed_by')]
    opts=job.form
    mode=opts['mode']
    cross=mode==APPLY
    for k,why in raw.get('_bad',{}).items():
        if k not in job.edits.get(n,{}) and not (raw.get('_release') and k in ('revision','id')):
            raise Problem('单元格错误',why,'请在原行改为可信的文本或实际值',files.TITLES.get(k,'状态'))
    s,k=pair_of(raw)
    if not s or not k or any(str(raw[key])!=str(raw[key]).strip() for key in ('store','sku')):
        raise Problem('编码错误','门店或商品编码缺失或含首尾空格','请核对原始文本编码','门店编码、商品编码')
    s,k=code(raw['store']),code(raw['sku'])
    data={f:raw[f] for f in files.TITLES if raw.get(f) not in ('',None)}
    data.update(store=s,sku=k)
    if cross:
        shop=stores.get(s,{})
        product=products.get(k,{})
        if not shop or shop.get('outside') or shop.get('name')!=raw['store_name']:
            raise Problem('门店身份','目标门店不存在、名称不符或已不在目录','核对企业和门店目录后重新交接','门店编码',locked=True)
        if (not product or product.get('issue') or product.get('name')!=raw.get('product')
                or raw.get('barcode','')!=codes.get(k,'')):
            raise Problem('商品身份','商品名称、条码或本机档案与来源不一致','请重新核准两端的商品身份','商品编码',locked=True)
        if not unit_name(raw.get('unit')) or unit_name(raw.get('unit'))!=unit_name(product.get('unit')):
            raise Problem('单位差异','来源与本机商品单位缺失或不一致','核对商品单位后重新导出','库存单位',locked=True)
        if raw.get('role')=='临时调整':
            raise Problem('来源临时安排','此项为临时调整，不能覆盖或新建常规策略','请保留本机，另用临时调整核对起止日期')
        if raw['enabled']!='启用':
            raise Problem('来源已停用','来源是停用记录，不会自动停用或创建本机规则','保留本机或另用批量停用核对')
    if prev:
        ident,version,source_version=prev
        if not any(p['id']==ident and p['revision']==version for p in existing):
            raise Problem('本机后改','原采用后本机策略被修改、停用或移除','本次请保留本机。确需调整时从本机原策略办理')
        if cross and raw['origin_revision']<source_version:
            raise Problem('旧清单','本机已采用更新的来源版本','请保留本机或重新导出')
        if not cross and mode!=ADD and not raw.get('_ack'):
            raise Problem('已修正原表','原作业曾修正本行。重导原值可能覆盖修正','请保留本机，或选定原策略重新核对')
    if mode in (EDIT,OFF,ON) and raw.get('_release') and (job.rows[n].get('id') or job.rows[n].get('revision')):
        raise Problem('版本变化','修改、停用或恢复必须核实原记录编号及版本','请从原记录重新导出或保留本机')
    if raw.get('_release'):
        data.pop('id',None)
        data.pop('revision',None)
    if raw.get('_new'):
        data['operation']='新增'
        if mode==ON:
            mode=ADD
    op=rules.text(data.pop('operation',''))
    if op not in ('','启用','停用','新增','修改'):
        raise Problem('操作不明','旧表操作无法识别','请核对旧操作列或使用简化表','操作')
    regular=[p for p in existing if not p.get('temporary')]
    if mode==ADD:
        original=job.rows[n]
        if (op=='停用' or original.get('operation')=='停用' or
                original.get('_source_state') in ('已停用','停用','已删除','删除','已到期')):
            raise Problem('来源不可新增','原记录已停用、退出或过期，不能按启用记录新建','请核对原记录或保留本机')
        if opts['type']=='原记录导出' and original.get('_source_state'):
            raise Problem('来源状态待核','原记录状态无法确认或为临时安排','请核对原记录，临时策略另用临时调整')
        if op not in ('','新增') and not (op=='启用' and opts['type']=='原记录导出'):
            raise Problem('操作冲突','旧表操作与仅新增不一致','请先核对操作列')
        # Only the destination pair is an identity. Never carry a copied primary
        # key into maintenance(), even when the same ID exists on this machine.
        data.pop('id',None)
        data.pop('revision',None)
        if s not in stores or stores[s].get('outside'):
            raise Problem('门店身份','目标门店不在当前有效目录','核对本机门店档案')
        product=products.get(k)
        if not product or product.get('issue'):
            raise Problem('商品身份','目标商品不存在或身份待核','请核对本机商品档案')
        units={unit_name(x) for x in (data.get('unit'),product.get('unit'),
                                     *(p.get('unit') for p in existing)) if unit_name(x)}
        if len(units)>1:
            raise Problem('单位差异','库存单位与目标档案不一致','核对库存单位后重新导入')
        if existing:
            if len(regular)!=1:
                raise Problem('多条候选' if regular else '仅有临时策略',
                              '目标有多条常规记录或仅有临时安排','核对目标原记录或明确跳过')
            match=regular[0]
            if match.get('retirement') or rules.status(match,job.day)!='生效中' or not rules.has_bounds(match):
                raise Problem('原状态待核','已有常规策略为'+rules.status(match,job.day)+'或已清除、预约退出','核对原记录，不自动新增或恢复')
            return None,match,'仅新增 · 目标店品已有生效常规，保留本机'
    has_id=bool(data.get('id'))
    if has_id!=('revision' in data):
        raise Problem('引用残缺','版本有值但缺少对应策略编号' if not has_id else '原策略编号存在但缺少版本',
                      '可核对原记录，或明确解除旧引用后重新匹配','策略编号、版本')
    target=raw.get('_target')
    fixed=None
    if has_id:
        ref=maintenance(dict(store=s,sku=k,id=data['id'],revision=data['revision']),n)
        fixed=next((p for p in existing if p['id']==ref['id'] and p['revision']==ref['expected']),None)
        if not fixed:
            raise Problem('版本变化','原策略版本过期、身份不一致或已不存在','核对原记录，或解除旧引用后重新匹配','策略编号、版本')
        if op=='新增':
            raise Problem('引用残缺','旧表明确新增却引用原策略','需先解除旧引用，再核对新增范围')
    if target:
        chosen=next((p for p in existing if [p['id'],p['revision']]==list(target)),None)
        if not chosen or fixed and chosen['id']!=fixed['id']:
            raise Problem('版本变化','选定的策略或版本已变化','请重新定位原策略')
        fixed=chosen
    if mode==AUTO:
        if op in ('启用','停用') and opts['type']!='原记录导出':
            mode=ON if op=='启用' else OFF
        elif op=='新增':
            mode=ADD
        elif op=='修改':
            mode=EDIT
    elif op and opts['type']!='原记录导出' and op!={ADD:'新增',EDIT:'修改',OFF:'停用',ON:'启用'}.get(mode):
        raise Problem('操作冲突','旧表操作与本次方式不一致','请确认原操作，或回到新增或更新按旧表操作核对','操作')
    if mode in (AUTO,APPLY):
        if opts['type']=='原记录导出' and (not fixed or op=='停用' or raw.get('_source_state')):
            raise Problem('来源状态待核','原记录缺少有效引用或非生效常规','核对原记录，停用或恢复请选对应方式')
        if (fixed and fixed.get('temporary')) or (existing and not regular):
            raise Problem('仅有临时策略','不能将临时安排作为常规策略更新','请核对原记录，临时调整请单独办理')
        if mode==AUTO and fixed and rules.status(fixed,job.day)=='已到期':
            raise Problem('已到期','原策略已经到期','请明确核实原有效期后单独修改')
        if len(regular)>1:
            raise Problem('多条候选','同一店品有多条常规候选','请核对期间和版本，另用仅修改定位原记录')
        existing=regular
    elif mode==EDIT and not fixed and existing:
        if not regular:
            raise Problem('仅有临时策略','请明确选择临时调整原记录','请核对原记录编号和版本')
        existing=regular
    state=mode in (OFF,ON)
    local={f:data[f] for f in ('start','end') if f in data}
    if not state and not cross:
        for field in ('start','end'):
            if opts.get(field) and (not existing or opts.get('overwrite')):
                local.setdefault(field,opts[field])
    date_fields=maintenance(local,n)
    start=date_fields.get('start') or job.day
    end=date_fields.get('end')
    if mode==ADD and fixed:
        raise Problem('操作冲突','明确新增不能修改已选记录','请返回核对本次办理方式')
    if not fixed:
        if not existing:
            if mode==ON:
                raise Problem('恢复无目标','启用用于恢复已停用策略，未找到原策略','新建默认生效。如确需新增，勾选后选「改为新建并生效」')
            if mode in (OFF,EDIT):
                raise Problem('未找到原策略','没有可'+('停用' if mode==OFF else '修改')+'的原策略','请先核对本机店品和业务目的')
        else:
            if len(existing)>1:
                raise Problem('多条候选',f'有 {len(existing)} 条原策略，需确认具体目标','查看候选及日期，定位原策略或保留本机')
            match=existing[0]
            if mode==ON and match['end'] and match['end']<job.day:
                raise Problem('已到期','原策略已经到期，不能直接恢复','请先核对原策略的有效期')
            exact=(match['start'],match['end'])==(start,end)
            # AUTO is anchored to one current regular ID, never to a date interval.
            if mode!=AUTO and ((local and not exact) or (not local and match['end'])):
                raise Problem('期间待核','仅有临时策略或期间不一致，不能据此新增或改期','先定位原记录，另加临时规则请用临时调整','生效日期、失效日期')
            fixed=match
    if fixed:
        if mode==ADD:
            return None,fixed,'仅新增，已有配置保留本机'
        if mode==AUTO and (fixed.get('retirement') or not rules.has_bounds(fixed)):
            raise Problem('原状态待核','原策略已预约退出或已无有效限制','请先核对原策略状态')
        if prev and fixed['id']!=prev[0]:
            raise Problem('本机后改','与原采用的目标不同','请核实原回执后从本机原记录办理')
        if not state and not fixed['enabled'] and not (
                has_id and not cross and opts['type']=='原记录导出' and op=='停用'):
            raise Problem('原策略已停用','原策略已停用，不自动恢复','另用批量恢复并核对原策略')
        if mode!=OFF and fixed['end'] and fixed['end']<job.day and (not target and not has_id or mode==ON or cross):
            raise Problem('已到期','原策略已到期','请从原记录核对有效期后再恢复或修改')
        if fixed['start']>job.day and not (target or has_id or mode==OFF):
            raise Problem('待生效','原策略尚未生效','请先定位该策略并核对生效日')
    if state:
        req=dict(line=n,store=s,sku=k,enabled=mode==ON)
    else:
        data.pop('revision',None)
        data.pop('id',None)
        data.update(local)
        if not cross and opts.get('reason') and (not fixed or opts.get('overwrite')):
            data.setdefault('reason',opts['reason'])
        req=maintenance(data,n)
        from pack_limits import mode as parse_mode, FLEX
        if raw.get('upper_mode'):
            req['upper_mode']=parse_mode(raw['upper_mode'])
        elif not fixed and (raw.get('_mode_column') or opts.get('legacy_flex')) and not cross:
            req['upper_mode']=FLEX
        req.pop('import_match',None)
        if cross and (end and end<job.day):
            raise Problem('来源已到期','来源有效期已结束','请核对来源有效期')
        if cross and not fixed and (start>job.day or end) and not raw.get('_ack'):
            raise Problem('来源期间','来源是临时或未来策略','请核对起止日期后明确采用，或保留本机')
        if not fixed and not req.get('reason'):
            raise Problem('经营原因','新增需填写经营原因','返回上一步填写统一原因，或修正本行','经营原因')
        if not fixed and not any(req.get(x) is not None for x in ('minimum','maximum')):
            raise Problem('缺少数量','新增须至少填写一侧持有量','填写下限或上限','最低持有量、最高持有量')
        if fixed and not any(req.get(side,fixed.get(side)) is not None for side in ('minimum','maximum')):
            raise Problem('两侧均清除','清除后将不再有任何限制','请改用批量停用，或至少保留一侧限制','最低持有量、最高持有量')
    if fixed:
        if not state:
            proposed_start=req.get('start') or fixed['start']
            proposed_end=req.get('end',fixed['end'])
            if proposed_end and proposed_end<proposed_start:
                raise DateError('生效日期、失效日期','失效日期早于生效日期，请同时核对留空沿用的原日期')
            if mode==AUTO and proposed_end and proposed_end<job.day:
                raise Problem('已到期','拟定失效日早于核对日，不能自动结束常规策略','请明确核对失效日或办理停用')
        req.update(id=fixed['id'],expected=fixed['revision'])
    req['pair_version']=pair_guard
    return req,fixed,''


def _issue(error):
    if isinstance(error,Problem):
        return error
    if isinstance(error,DateError):
        return Problem('日期错误',str(error),'请修正日期，零点时间可直接读取，不会自动截去非零时刻',error.field)
    why=str(error)
    if any(t in why for t in ('isoformat','day is out','month must','日期','截止')):
        return Problem('日期错误','起止日期无效或先后颠倒','请核对生效和失效日期','生效日期、失效日期')
    for token,field in (('冲突','上下限冲突'),('库存单位','单位差异'),('门店','门店身份'),
                        ('商品','商品身份'),('版本','引用残缺'),('经营原因','经营原因')):
        if token in why:
            return Problem(field,why,'核对'+field+'后重新核对，或选择保留本机')
    return Problem('数量或格式',why,'请核对数量、格式及原始输入')


def _flag(rec,error):
    err=_issue(error)
    rec.update(state='待处理',group=err.group,field=err.field,why=str(err),advice=err.advice,locked=err.locked)


def retired_origins(db,job):
    """A repair may release a typo, never a historical deleted identity."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='holding_life_runs'").fetchone():
        return set()
    # Use original, immutable cells even if the user later edits a reference.
    by_id=defaultdict(list)
    for n,raw in job.rows.items():
        ident=raw.get('id') or raw.get('origin')
        if ident:by_id[str(ident).strip()].append(n)
    rejected=set()
    if by_id:
        sql="""SELECT v.id,json_extract(v.payload,'$.store'),json_extract(v.payload,'$.sku'),max(v.revision)
               FROM json_each(?) q CROSS JOIN product_holding_versions v
               WHERE v.id=q.value AND json_type(v.payload,'$.retirement')='object' GROUP BY v.id"""
        for ident,s,k,revision in db.execute(sql,(json.dumps(list(by_id)),)):
            for n in by_id[ident]:
                raw=job.rows[n]
                if not raw.get('id') and pair_of(raw)!=(s,k):continue
                ref=str(raw.get('revision') or raw.get('origin_revision') or '')
                if not ref.isdecimal() or len(ref)>18 or int(ref)<=revision:
                    rejected.add(n)
    # Also guard an unversioned replay of the very same saved workbook.
    # An explicitly new seven-column ADD is allowed to create a fresh identity.
    digest=job.source['file']['sha']
    if (job.form['mode']!=ADD or job.form['type']!='简化表') and db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='source_files'").fetchone() and db.execute(
            'SELECT 1 FROM source_files WHERE sha=?',(digest,)).fetchone():
        sql="""SELECT json_extract(v.payload,'$.source.line')
               FROM product_holding_versions v JOIN product_holding_versions later
                 ON later.id=v.id AND later.revision>v.revision
               WHERE json_extract(v.payload,'$.source.sha')=?
                 AND json_type(later.payload,'$.retirement')='object'"""
        rejected.update(n for n, in db.execute(sql,(digest,)) if n in job.rows)
    return rejected


def evaluate(job,keys,repo,catalog,stores,cancel,detail):
    from strategy_store_scope import validate_book
    validate_book(job)
    if set(keys)!=job.active or len(keys)!=len(job.active):
        raise Conflict('Excel 需要完整核对全部原表行。')
    policies=repo.list(requests=_references(job,keys))
    current=rules.grouped(policies)
    products=catalog.validation(set(job.skus)) if catalog else {}
    codes={k:barcode(catalog,k) for k in job.skus}
    origins={n:v for n,v in prior_keys(job).items() if n in job.active}
    with closing(read_connection(repo.path)) as db:
        previous=prior(db,origins)
        retired=retired_origins(db,job) | set(job.form.get('exited',()))
    if any(rules.pair_version(job.basis.get(k,()))!=rules.pair_version(current.get(k,()))
           for k in current.keys()|job.basis.keys()):
        raise Conflict('核对过程中原策略变化，请重新核对。')
    by_id={p['id']:p for p in policies}
    ledger={}
    grouped=defaultdict(list)
    planned={}
    for i,n in enumerate(keys):
        if not i%128:
            checkpoint(cancel)
        raw=job.row(n)
        pair=store,sku=pair_of(raw)
        existing=current.get(pair,[])
        rec=ledger[n]=dict(store=store,sku=sku,store_name=stores.get(store,{}).get('name',''),
                           product=products.get(sku,{}).get('name',''),old=None,new=None,
                           effective=None,state='待处理',group='',why='',advice='',field='',locked=False)
        if raw.get('_skip') and job.form['mode']!=APPLY:
            rec.update(state='跳过',why='保留本机 · '+raw['_skip'])
            continue
        if len(existing)==1:
            rec['old']=existing[0]
        try:
            if stores.get(store,{}).get('identity_error'):
                raise Problem('门店身份',stores[store]['identity_error'],'请核对企业和原门店身份',locked=True)
            if stores.get(store,{}).get('outside'):
                raise Problem('门店身份','门店不在当前目录，请核对原店','同步目录后继续本作业')
            if n in retired:
                raise Problem('原策略已退出','原表对应策略已有退出记录，解除引用也不能覆盖现状',
                              '请保留本机，或从回收站核对。确需新建请另用简化表选择仅新增')
            req,before,why=_locate(job,n,raw,existing,previous.get(origins[n]),stores,products,codes)
            rec['old']=before
            if raw.get('_skip'):
                rec.update(state='跳过',why='保留本机 · '+raw['_skip'])
                continue
            if not req:
                rec.update(state='跳过',why=why)
                continue
            if stores.get(store,{}).get('outside') and req.get('enabled') is not False:
                raise Problem('门店身份','此门店不在当前有效目录','核对目标机器的门店档案')
            old,value=rules.prepare_one(req,by_id,stores,products,job.day)
            if old and 'enabled' in req and old['enabled']==req['enabled']:
                rec['unchanged_state']=True
            rec['new']=value
            if not old and value['end'] and value['end']<job.day:
                raise Problem('已到期','拟新增策略的失效日期已过','请核对失效日期')
            token=(pair,req.get('id'))
            grouped[token].append(n)
            planned[n]=req
        except (ValueError,ArithmeticError,TypeError,OverflowError) as exc:
            _flag(rec,exc)
            if raw.get('_skip') and not rec['locked']:
                rec.update(state='跳过',why='保留本机 · '+raw['_skip'],group='',advice='')
    requests=[]
    for group in grouped.values():
        first=group[0]
        intent=lambda n:(ledger[n]['new'],planned[n].get('enabled'))
        if len(group)>1 and any(intent(n)!=intent(first) for n in group[1:]):
            error=Problem('同表冲突','同一目标有不同操作或内容 · 原表行 '+'、'.join(map(str,group[:12])),
                          '核对涉及的全部行，明确跳过或改成一致')
            for n in group:
                _flag(ledger[n],error)
            continue
        main=ledger[first]
        if main.get('unchanged_state'):
            existing=current[pair_of(main)]
            main.update(state='无变化',new=main['old'],why='已是目标状态',effective=rules.active_range(existing,job.day))
        else:
            requests.append(planned[first])
        for n in group[1:]:
            ledger[n].update(state='跳过',why=f'与原表第 {first} 行完全一致，仅办理一次',duplicate=first)
    proposal=rules.prepare(policies,requests,stores,products,job.day,cancel=cancel)
    by_pair={(p['store'],p['sku']):p for p in proposal['pairs']}
    reasons={x['line']:x['reason'] for x in proposal['notices']}
    changed={c['line'] for c in proposal['changes']}
    for req in requests:
        n=req['line']
        rec=ledger[n]
        p=by_pair.get(pair_of(rec))
        if p:
            rec.update(effective=(p['after'],p['upper_after']),overlap=len(p['overlap']))
        if n in reasons or (p and p['conflicts']):
            _flag(rec,ValueError(reasons.get(n,'同一店品存在期间上下限冲突，请核对原策略。')))
            continue
        old=rec['old']
        state=('无变化' if n not in changed else '新增' if not old else
               ('恢复' if req['enabled'] else '停用') if 'enabled' in req else '更新')
        why={'新增':'新建并生效','更新':'已匹配原策略，空白保留','停用':'保留原数量，仅停用',
             '恢复':'重新启用原策略','无变化':'与本机一致，不增版'}[state]
        if state=='更新' and any(old[k]!=rec['new'][k] for k in ('start','end')):
            rec['rescheduled']=True
            why=f"原编号改期 · V{old['revision']} → V{old['revision']+1}，空白沿用"
        if state=='新增' and rec['new']['start']>job.day:
            why='新建，按生效日启用'
        if job.form['mode']==APPLY and old:
            preserved=[name for f,name in (('minimum','下限'),('maximum','上限'))
                       if job.row(n).get(f) is None and old.get(f) is not None]
            if preserved:
                why+=' · 来源空白，保留本机'+'及'.join(preserved)
        if state=='新增' and job.form['mode']==ADD and job.rows[n].get('id'):
            why+=' · 按目标店品新建本机编号'
        if p and p['overlap']:
            why+=f" · 与 {len(p['overlap'])} 条策略重叠，按期间合并"
        rec.update(state=state,why=why)
    proposal['notices']=[dict(line=n,store=r['store'],sku=r['sku'],reason=r['why'])
                         for n,r in ledger.items() if r['state']=='待处理']
    pairs={pair_of(r) for r in ledger.values()}
    duplicates=sum(sum(not p.get('temporary') and not p.get('closed_by') and rules.has_bounds(p)
                       and rules.status(p,job.day)=='生效中' for p in current.get(pair,()))>1 for pair in pairs)
    detail.update(rescheduled=sum(bool(row.get('rescheduled')) for row in ledger.values()),
                  unique_pairs=len(pairs), duplicate_pairs=duplicates,
                  duplicate_rows=sum('duplicate' in r for r in ledger.values()),
                  ledger=ledger,origins=origins,previous=previous,
                  counts=Counter(r['state'] for r in ledger.values()))
    return proposal,products,current


def bind(job,report,detail):
    report.update(detail,token=job.form['token'])
    report['guard']=files.digest([job.day,report['store_versions'],report['roster'],
                                  str(report['signatures']),detail['previous']])
    report['seal']=seal(job,report)


def seal(job,review):
    return files.digest([job.form,list(job.rows.items()),sorted(job.edits.items()),job.source['file'],
                         review['proposal']['requests'],review['ledger'],review['origins'],review['previous'],
                         sorted(job.active),review.get('division'),review['keys']])


def verify(db,job,review):
    from strategy_store_scope import guard,validate_selection
    from store_links import require
    guard(db,job)
    validate_selection(job,review)
    require(db, (r['store'] for r in review['ledger'].values() if r['state']!='跳过'), directory=True)
    if (review['token']!=job.form['token'] or review['seal']!=seal(job,review) or
            prior(db,review['origins'])!=review['previous'] or
            any(review['ledger'][n]['state']!='跳过' for n in retired_origins(db,job) & review['ledger'].keys())):
        raise Conflict('导入内容或原采用依据已变化，请重新核对。')


def record(db,job,review,saved,trail):
    targets={r['line']:p for r,p in zip(review['proposal']['changes'],saved)}
    records=[]
    cross=job.form['mode']==APPLY
    for n,line in review['ledger'].items():
        if line['state']=='跳过':
            continue
        p=targets.get(n) or line['old']
        if cross or n in job.edits or review.get('division') or job.form.get('rounds'):
            records.append((review['origins'][n],p['id'],p['revision'],
                            job.rows[n]['origin_revision'] if cross else 0))
    if records:
        db.execute(f'''CREATE TABLE IF NOT EXISTS {REFS}(origin TEXT PRIMARY KEY,target TEXT NOT NULL,
                        revision INTEGER NOT NULL,source_version INTEGER NOT NULL)''')
        db.executemany(f'INSERT OR REPLACE INTO {REFS} VALUES(?,?,?,?)',records)
    trail['import']=dict(options={k:v for k,v in job.form.items() if k!='undo'},
                         ledger=review['ledger'],counts=review['counts'],guard=review['guard'],
                         edits=job.edits,source_rows=job.rows if cross else None)


def receipts(repo,token=None):
    with closing(read_connection(repo.path)) as db:
        if not db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(ARCHIVE,)).fetchone():
            return
        sql=f'SELECT token,stamp,operator,details FROM {ARCHIVE}'
        for key,stamp,actor,body in db.execute(sql+(' WHERE token=?' if token else '')+' ORDER BY rowid DESC',
                                               (token,) if token else ()):
            audit=unpack(body)
            if 'import' in audit:
                return key,stamp,actor,audit
