"""Versioned policy targets and opening assortments in the workbench database."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import json
import uuid

import work_repository as wr
from app_defaults import WAREHOUSES
from jst_allocation import number, text
from jst_order_store import digest

BEIJING = timezone(timedelta(hours=8))
KINDS = {'policy': '政策订单', 'opening': '新店开业'}
MODES = ('固定新增', '持有下限', '任选款', '门店确认量')
LINE_PLAN = '逐店逐款'
LINE_KINDS = {'新增数量':'increment', '持有下限':'holding', '额外新增':'extra'}
SCOPES = ('store', 'warehouse', 'account', 'shop', 'merchant', 'supplier', 'currency', 'settlement')
POLICY_DELETION = '政策删除'
POLICY_DRAFT = '政策编辑草稿'
POLICY_STATES = ('执行中', '已暂停', '已终止')


class PolicyDeleted(wr.Conflict):
    pass


def now():
    return datetime.now(BEIJING).isoformat(timespec='seconds')


def instant(value):
    stamp = datetime.fromisoformat(value)
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=BEIJING)).astimezone(BEIJING)


def uid(*parts):
    return uuid.uuid5(uuid.NAMESPACE_URL, wr.dumps(list(parts))).hex


def required(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label+'不能为空，编码请用文本')
    return value.strip()


def schema(db):
    definitions = {
        'special_plans': 'plan TEXT PRIMARY KEY,kind TEXT NOT NULL,version INTEGER NOT NULL,title TEXT NOT NULL',
        'special_versions': 'plan TEXT,version INTEGER,at TEXT,actor TEXT,reason TEXT,sha TEXT,body TEXT,PRIMARY KEY(plan,version)',
        'special_confirmations': 'plan TEXT,version INTEGER,store TEXT,seq INTEGER,sha TEXT,body TEXT,at TEXT,actor TEXT,PRIMARY KEY(plan,version,store,seq)',
        'special_observations': 'plan TEXT,store TEXT,sku TEXT,snapshot TEXT,at TEXT,sha TEXT,body TEXT,PRIMARY KEY(plan,store,sku,snapshot)',
        'special_runs': 'run TEXT PRIMARY KEY,plan TEXT,version INTEGER,wave INTEGER,stamp TEXT,sha TEXT,body TEXT,UNIQUE(plan,wave)',
        'special_packages': 'oid TEXT PRIMARY KEY,plan TEXT,run TEXT,position INTEGER,gid TEXT UNIQUE,scope TEXT,number TEXT UNIQUE,online TEXT UNIQUE,body TEXT,UNIQUE(run,position)',
        'special_claims': 'plan TEXT,line TEXT,store TEXT,warehouse TEXT,sku TEXT,oid TEXT,gid TEXT,qty TEXT,PRIMARY KEY(gid,line)',
        'special_releases': 'gid TEXT,warehouse TEXT,sku TEXT,qty TEXT,source TEXT,PRIMARY KEY(gid,sku)',
        'special_settings': 'kind TEXT PRIMARY KEY,enabled INTEGER NOT NULL',
        'special_stock_evidence': 'warehouse TEXT,source_sha TEXT,gid TEXT,sku TEXT,included TEXT,sha TEXT,actor TEXT,at TEXT,PRIMARY KEY(warehouse,source_sha,gid,sku)',
        'special_tickets': 'plan TEXT,wave INTEGER,sha TEXT,body TEXT,state TEXT,message TEXT,PRIMARY KEY(plan,wave)',
        'special_records': 'object TEXT,stage TEXT,version INTEGER,sha TEXT,at TEXT,actor TEXT,body TEXT,PRIMARY KEY(object,stage,version)',
        'special_groups': 'id TEXT PRIMARY KEY,plan TEXT,scope TEXT,anchor TEXT,UNIQUE(plan,scope)',
        'special_receipts': 'merchant TEXT,store TEXT,original TEXT,group_id TEXT UNIQUE,version INTEGER,sha TEXT,PRIMARY KEY(merchant,store,original)',
        'special_effects': 'object TEXT,stage TEXT,state TEXT,token TEXT,sha TEXT,original TEXT,body TEXT,PRIMARY KEY(object,stage)',
    }
    for name, columns in definitions.items():
        db.execute(f'CREATE TABLE IF NOT EXISTS {name}({columns})')
    db.execute('CREATE INDEX IF NOT EXISTS special_claim_target ON special_claims(plan,line)')
    db.execute('CREATE INDEX IF NOT EXISTS special_run_plan ON special_packages(plan,run,position)')


@contextmanager
def connection(path, write=False):
    with closing(wr.Repository.open_existing(path).writer() if write else wr.read_connection(path)) as db, db:
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        if write:
            schema(db)
        yield db


def exists(db, table='special_plans'):
    return bool(db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone())


def enabled(db, kind):
    return exists(db,'special_settings') and db.execute('SELECT enabled FROM special_settings WHERE kind=?',(kind,)).fetchone()==(1,)


def set_enabled(path,kind,value):
    if kind not in KINDS:
        raise ValueError('未知业务类型')
    with connection(path,True) as db:
        db.execute('INSERT INTO special_settings VALUES(?,?) ON CONFLICT(kind) DO UPDATE SET enabled=excluded.enabled',(kind,int(bool(value))))


def plan_headers(db, kind, *, deleted=False):
    if not exists(db):
        return []
    sql = 'SELECT p.plan,p.title,p.version FROM special_plans p WHERE p.kind=?'
    args = [kind]
    if exists(db, 'special_records'):
        condition = 'EXISTS' if deleted else 'NOT EXISTS'
        sql += f''' AND {condition} (
            SELECT 1 FROM special_records r WHERE r.object=p.plan AND r.stage=?)'''
        args.append(POLICY_DELETION)
    elif deleted:
        return []
    return list(db.execute(sql+' ORDER BY p.rowid DESC', args))


def all_plans(path,kind,*,deleted=False):
    with connection(path) as db:
        return plan_headers(db, kind, deleted=deleted)


def is_deleted(db, plan):
    return exists(db, 'special_records') and db.execute(
        'SELECT 1 FROM special_records WHERE object=? AND stage=? LIMIT 1',
        (plan, POLICY_DELETION)).fetchone() is not None


def require_active(db, plan):
    if is_deleted(db, plan):
        raise PolicyDeleted('该政策已删除，可在「查看已删除政策」中核对原单据')


def execution_state(body):
    return body.get('execution_state', POLICY_STATES[0])


def require_executable(body):
    state = execution_state(body)
    if state != POLICY_STATES[0]:
        raise ValueError(f'政策{state}，可继续核对已生成的原仓单')


def delete_policy(path, plan, version, actor, *, progress=None, cancel=None):
    from runtime_support import checkpoint
    from workbench_writer import transaction
    actor = required(actor, '经办人')
    # Check the reviewed version in the same transaction that retires its tickets.
    with transaction(path, cancel, operation='policy.delete', progress=progress) as db:
        checkpoint(cancel)
        if not exists(db):
            raise ValueError('找不到所选政策，请刷新')
        head = db.execute('SELECT kind,title,version FROM special_plans WHERE plan=?', (plan,)).fetchone()
        if not head or head[0] != 'policy':
            raise ValueError('请选择要删除的政策')
        if head[2] != version:
            raise wr.Conflict('所选政策已修订，请先刷新并核对最新版本')
        require_active(db, plan)
        schema(db)
        doc = record(db, plan, POLICY_DELETION,
                     {'plan': plan, 'title': head[1], 'version': version}, actor)
        db.execute("UPDATE special_tickets SET state='已取消',message='原政策已删除' "
                   "WHERE plan=? AND state IN ('等待','待复核')", (plan,))
        checkpoint(cancel)
        return doc


def read(db, plan, version=None):
    if version is None:
        row=db.execute('SELECT version FROM special_plans WHERE plan=?',(plan,)).fetchone()
        if not row:
            raise ValueError('请选择已有主单')
        version=row[0]
    sha,raw=db.execute('SELECT sha,body FROM special_versions WHERE plan=? AND version=?',(plan,version)).fetchone()
    body=json.loads(raw)
    if digest(body)!=sha:
        raise ValueError('主单修订摘要不符')
    return body


def record(db,obj,stage,body,actor,expected=None):
    previous=latest(db,obj,stage)
    sha=digest(body)
    if previous and previous['sha']==sha:
        return previous
    version=previous['version'] if previous else 0
    if expected is not None and expected!=version:
        raise wr.Conflict('该原单的当前版本已变更，请刷新')
    db.execute('INSERT INTO special_records VALUES(?,?,?,?,?,?,?)',(obj,stage,version+1,sha,now(),required(actor,'经办人'),wr.dumps(body)))
    return dict(version=version+1,sha=sha,body=body)


def latest(db,obj,stage,version=None):
    if not exists(db,'special_records'):
        return None
    sql='SELECT version,sha,body FROM special_records WHERE object=? AND stage=?'
    args=[obj,stage]
    if version is not None:
        sql+=' AND version=?'
        args.append(version)
    row=db.execute(sql+' ORDER BY version DESC LIMIT 1',args).fetchone()
    if row:
        data=json.loads(row[2])
        if digest(data)!=row[1]:
            raise ValueError('原单依据摘要不符')
        return dict(version=row[0],sha=row[1],body=data)


def scope(line):
    return {k:line[k] for k in SCOPES}


def procurement_scope(line):
    return {k:line[k] for k in ('store','warehouse','merchant','supplier','currency','settlement')}


def normalize(raw):
    kind=raw['kind']
    if kind not in KINDS or raw.get('mode','固定新增') not in (*MODES, LINE_PLAN):
        raise ValueError('专项类型或目标模式无效')
    mode=raw.get('mode','固定新增')
    if mode==LINE_PLAN and (kind!='policy' or raw.get('execution')!='daily'):
        raise ValueError('逐店逐款计划须随日常补货执行')
    if kind=='opening' and mode!='固定新增':
        raise ValueError('开业货盘按冻结数量履约')
    start,end=instant(raw['start']),instant(raw['end'])
    if start>=end:
        raise ValueError('截止须晚于开始')
    strategy=raw.get('strategy','覆盖优先')
    if strategy not in ('覆盖优先','优先配齐'):
        raise ValueError('请选择库存分配顺序')
    stores=list(dict.fromkeys(required(s,'门店') for s in raw['stores']))
    if raw.get('store_type'):
        stores=[s for s in stores if raw.get('store_types',{}).get(s)==raw['store_type']]
    if raw.get('store_count') is not None:
        n=raw['store_count']
        if type(n) is not int or not 1<=n<=len(stores):
            raise ValueError('符合条件的门店数量不足或指定店数无效')
        stores=stores[:n]
    if not stores or kind=='opening' and len(stores)!=1:
        raise ValueError('开业主单须选一家店，政策须至少一家店')
    lines=[]
    seen=set()
    for pos,item in enumerate(raw['lines'],1):
        targets=[item['store']] if item.get('store') else stores
        for store in targets:
            if store not in stores:
                continue
            line={**raw.get('scope',{}),**item,'store':store}
            if mode==LINE_PLAN and line.get('goal_type') not in LINE_KINDS:
                raise ValueError('每家门店每款商品须有明确的目标类型')
            if mode!=LINE_PLAN and 'goal_type' in line:
                raise ValueError('逐店目标类型不能按旧版整单规则发布')
            line.update(currency=line.get('currency','CNY'),settlement=line.get('settlement','人民币现结'))
            for key in (*SCOPES,'sku','unit'):
                if kind=='policy' and raw.get('execution')=='daily' and key in ('unit','account','shop','merchant','supplier'):
                    line[key]=(line.get(key) or '').strip()
                else:line[key]=required(line.get(key),key)
            if line['warehouse'] not in WAREHOUSES or line['currency']!='CNY':
                raise ValueError('仓或币种与当前采购模板不兼容')
            line['source_row']=int(line.get('source_row',pos))
            line['id']=str(line.get('id') or uid(store,line['source_row']))
            if line['id'] in seen:
                raise ValueError('同一目标原行标识重复')
            seen.add(line['id'])
            line['target']=text(number(line['target'],'目标数量'))
            if 'start' in line or 'end' in line:
                if max(start,instant(line.get('start',raw['start'])))>=min(end,instant(line.get('end',raw['end']))):
                    raise ValueError('原行时段与主单没有交集')
            if line.get('round_up') and not line.get('round_approval'):
                raise ValueError('整箱上浮须有预先批准依据')
            lines.append(line)
    if not lines:
        raise ValueError('门店范围内没有货盘或目标行')
    k=int(raw.get('k',1))
    if mode=='任选款' and any(k<1 or k>len({r['sku'] for r in lines if r['store']==s}) for s in stores):
        raise ValueError('所需款数超过门店可选清单')
    if kind=='opening' and raw.get('single_purchase',True) and len({wr.dumps(procurement_scope(r)) for r in lines})>1:
        raise ValueError('整店一张采购与供货范围冲突，请核对收货店、商家、供货仓、供应商及结算条件')
    if mode!=LINE_PLAN and raw.get('quota') is not None:
        total=sum(number(r['target'],'目标') for r in lines)
        if total>number(raw['quota'],'总配额'):
            raise ValueError('超出政策总配额 '+text(total-number(raw['quota'],'总配额'))+' 件')
    extra = {}
    state = execution_state(raw)
    if state not in POLICY_STATES or state != POLICY_STATES[0] and kind != 'policy':
        raise ValueError('政策执行状态无效')
    if state == '已终止' and any(Decimal(line['target']) for line in lines):
        raise ValueError('终止政策须将剩余目标全部取消')
    if state != POLICY_STATES[0]:
        extra['execution_state'] = state
    if mode==LINE_PLAN:
        extra['policy_editor']=True
    elif kind == 'policy' and raw.get('policy_editor'):
        from datetime import time
        clock = time.fromisoformat(raw.get('observation_time', '09:00'))
        if clock.tzinfo or clock.second or clock.microsecond:
            raise ValueError('每日核对时间须使用北京时间小时和分钟')
        extra.update(policy_editor=True, observation_time=clock.isoformat(timespec='minutes'))
    if kind=='policy' and raw.get('execution')=='daily':
        positive=[(r['store'],r['sku']) for r in lines if Decimal(r['target'])]
        if len(set(positive))!=len(positive):raise ValueError('同一政策下每店同款只能设置一个目标')
        extra.update(execution='daily',quantity_basis='sku_min',
                     additional=mode=='固定新增' and bool(raw.get('additional')))
    return dict(**extra,kind=kind,title=required(raw.get('title'),'主单名称'),mode=mode,stores=stores,lines=lines,
                start=start.isoformat(),end=end.isoformat(),strategy=strategy,k=k,maintain=bool(raw.get('maintain')),
                require_confirmation=bool(raw.get('require_confirmation') or mode=='门店确认量'),
                scope_filter={} if mode==LINE_PLAN else {k:raw[k] for k in ('store_type','store_count','store_types','quota') if k in raw},
                single_purchase=bool(raw.get('single_purchase',True)),sequence=stores)


def publish(path,raw,actor,*,plan=None,expected=0,reason='首次发布',draft=None):
    body=normalize(raw)
    actor = required(actor,'批准人')
    reason = required(reason,'发布或修订依据')
    plan=plan or uuid.uuid4().hex
    with connection(path,True) as db:
        from store_consumables import current_codes, require_allowed
        if execution_state(body) == POLICY_STATES[0]:
            require_allowed((line['sku'] for line in body['lines'] if Decimal(line['target']) > 0),
                            current_codes(path), body['title'])
        old=db.execute('SELECT kind,version FROM special_plans WHERE plan=?',(plan,)).fetchone()
        if (old[1] if old else 0)!=expected or old and old[0]!=body['kind']:
            raise wr.Conflict('原主单已修订，请重读原版本')
        if old:
            require_active(db,plan)
            previous=read(db,plan)
            if (body['mode']==LINE_PLAN)!=(previous['mode']==LINE_PLAN):
                raise ValueError('旧政策和逐店逐款计划须按各自原规则修订')
            if previous.get('execution')!=body.get('execution'):
                if previous.get('execution')=='daily' or db.execute('SELECT 1 FROM special_runs WHERE plan=?',(plan,)).fetchone():
                    raise ValueError('已有执行记录或已纳入日常，请沿原方式处理')
            if body['kind'] == 'policy' and previous.get('execution') != 'daily':
                from policy_revision import validate_independent_revision
                validate_independent_revision(db, previous, body)
            old_lines={r['id']:r for r in previous['lines']}
            revised={r['id']:r for r in body['lines']}
            initial={r['id']:Decimal(r['target']) for r in read(db,plan,1)['lines']}
            if set(old_lines)-{r['id'] for r in body['lines']}:
                raise ValueError('原行必须保留，免供请以原行数量零并记录批准原因')
            fixed = ('sku', 'unit', *SCOPES)
            if body['mode'] == LINE_PLAN:
                fixed = tuple(key for key in fixed if key != 'warehouse')
            for line in body['lines']:
                origin=old_lines.get(line['id'])
                replace=line.get('replaces')
                if replace:
                    target=old_lines.get(replace)
                    if (not target or replace not in initial or replace==line['id'] or target['sku']==line['sku'] or
                            line['store']!=target['store'] or line['unit']!=target['unit'] or
                            Decimal(revised[replace]['target'])>=initial[replace]):
                        raise ValueError('换品须指向同店同单位的原行，并保留批准减供的原款')
                    if origin and origin.get('replaces')!=replace:
                        raise ValueError('已发布替代行不能改变对应原行')
                # Daily plans route each signed order under its frozen version.
                # Independent plans bind warehouse/account/packaging to an inventory claim.
                if origin and any(origin[key]!=line[key] for key in fixed):
                    raise ValueError('替代商品须追加新行并标注替代的原行，原行须保留')
        elif any(r.get('replaces') for r in body['lines']):
            raise ValueError('首次货盘没有已发布的可替代原行，请通过批准修订登记换品')
        version=expected+1
        body.update(plan=plan,version=version)
        db.execute('INSERT INTO special_plans VALUES(?,?,?,?) ON CONFLICT(plan) DO UPDATE SET version=excluded.version,title=excluded.title',
                   (plan,body['kind'],version,body['title']))
        db.execute('INSERT INTO special_versions VALUES(?,?,?,?,?,?,?)',(plan,version,now(),actor,reason,digest(body),wr.dumps(body)))
        if draft is not None:
            key, sha = draft
            if key in (plan, uid(POLICY_DRAFT, actor)):
                old_draft = latest(db, key, POLICY_DRAFT)
                if old_draft and old_draft['sha'] == sha:
                    record(db, key, POLICY_DRAFT, {'published': plan, 'version': version}, actor)
    return plan


def confirm(path,plan,version,store,quantities,actor):
    required(actor,'确认人')
    with connection(path,True) as db:
        require_active(db,plan)
        body=read(db,plan)
        if version!=body['version'] or store not in body['stores']:
            raise wr.Conflict('门店或回复版本与当前发布范围不符')
        if body['mode']==LINE_PLAN:
            raise ValueError('逐店目标请修订原计划，实际要货量请在日常仓单回传')
        eligible={r['id']:r for r in body['lines'] if r['store']==store}
        values={k:text(number(v,'确认数量')) for k,v in quantities.items()}
        if values.keys()-eligible.keys() or any(Decimal(v)>Decimal(eligible[k]['target']) for k,v in values.items()):
            raise ValueError('门店回复超出冻结的原行或目标量')
        positive={eligible[k]['sku'] for k,v in values.items() if Decimal(v)>0}
        from store_consumables import current_codes, require_allowed
        require_allowed(positive, current_codes(path), body['title'])
        if positive and body['mode']=='任选款' and len(positive)!=body['k']:
            raise ValueError('请按发布的不同 SKU 款数确认，或明确回复零')
        sha=digest(values)
        last=db.execute('SELECT seq,sha FROM special_confirmations WHERE plan=? AND version=? AND store=? ORDER BY seq DESC LIMIT 1',(plan,version,store)).fetchone()
        if last and last[1]==sha:
            return last[0]
        seq=(last[0] if last else 0)+1
        db.execute('INSERT INTO special_confirmations VALUES(?,?,?,?,?,?,?,?)',(plan,version,store,seq,sha,wr.dumps(values),now(),actor))
        return seq


def observe(path,plan,entries,*,expected=None):
    with connection(path,True) as db:
        require_active(db,plan)
        body=read(db,plan)
        if expected is not None and body['version'] != expected:
            raise wr.Conflict('政策版本已更新，请重新选择本轮')
        targets={(r['store'],r['sku']) for r in body['lines']}
        for row in entries:
            key=row['store'],row['sku']
            if key not in targets:
                raise ValueError('观测不属于本主单')
            snapshot=required(row.get('snapshot'),'门店快照原号')
            at=instant(row['at']).isoformat()
            for field in ('available','transit','promise','included'):
                if row.get(field) is not None:
                    if field == 'available' and row.get('source') == '翱象补货建议':
                        value = Decimal(str(row[field]))
                        if not value.is_finite():
                            raise ValueError('门店可用库存格式无效')
                    else:
                        number(row[field],field)
            sha=digest(row)
            old=db.execute('SELECT sha FROM special_observations WHERE plan=? AND store=? AND sku=? AND snapshot=?',(plan,*key,snapshot)).fetchone()
            if old and old[0]!=sha:
                raise wr.Conflict('同一快照原号已有不同观测，请登记新的快照版本')
            db.execute('INSERT OR IGNORE INTO special_observations VALUES(?,?,?,?,?,?,?)',(plan,*key,snapshot,at,sha,wr.dumps(row)))


def in_window(body,line,at):
    return max(instant(body['start']),instant(line.get('start',body['start'])))<=at<min(instant(body['end']),instant(line.get('end',body['end'])))
