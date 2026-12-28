"""Durable schedules and isolated calculation results. No Qt or platform actions."""
from io_stages import timed
import copy, hashlib, json, sqlite3, uuid
from work_admission import shared
from time import monotonic
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone, date, time
from pathlib import Path
import work_repository as wr
import storage_chunks as chunks

TZ=timezone(timedelta(hours=8))
ACTIVE={'QUEUED','WAITING','RUNNING','PAUSING'}
TERMINAL={'COMPLETE','ENDED','MISSED'}
STATES={'QUEUED':'排队','WAITING':'等待自动续跑','RUNNING':'执行中','PAUSING':'正在安全暂停','PAUSED':'已暂停','REVIEW':'需处理','COMPLETE':'计算完成，等待核对','ENDED':'已结束','MISSED':'错过执行时间'}

def stamp():return datetime.now(TZ)
def signature(value):return hashlib.sha256(wr.dumps(value).encode()).hexdigest()


def retryable_codes(run):
    return [s['code'] for s in run['stores'] if s['state'] not in ('READY', 'TRANSFERRED')]


def transferred_only(run):
    return any(s['state']=='TRANSFERRED' for s in run['stores']) and not retryable_codes(run)


def has_verified_bindings(schedule):
    return schedule.get('reuse_verified_bindings') is True or bool(schedule.get('check_signature'))


def check_unsigned(db, day, codes):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='normal_orders'").fetchone():
        return
    signed = {row[0] for row in db.execute("SELECT store FROM normal_orders WHERE day=? AND kind NOT IN ('material','policy','opening')", (day,))}
    conflicts = [code for code in codes if code in signed]
    if conflicts:
        raise ValueError('本日已有签发：' + '、'.join(conflicts) + '，请沿原单处理')


def schedule_value(value):
    x=copy.deepcopy(value)
    if not isinstance(x.get('plan_id'),str) or not x['plan_id']:raise ValueError('请选择补货预案')
    if x.get('kind') not in ('weekly','once'):raise ValueError('请选择重复方式')
    try:
        t=time.fromisoformat(x['time'])
        if t.tzinfo or t.second or t.microsecond or len(x['time'])!=5:raise ValueError()
    except (KeyError,TypeError,ValueError):raise ValueError('开始时间须为 HH:mm') from None
    if x['kind']=='weekly':
        days=x.get('weekdays')
        if not isinstance(days,list) or not days or any(type(d) is not int or d not in range(7) for d in days) or len(set(days))!=len(days):raise ValueError('请勾选执行星期，不可重复')
    else:
        if date.fromisoformat(x.get('date','')).isoformat()!=x['date']:raise ValueError('执行日期无效')
    if type(x.get('workers',2)) is not int or not 1<=x.get('workers',2)<=4:raise ValueError('同时计算门店数须为1至4')
    if type(x.get('automatic_lanes',False)) is not bool or x.get('automatic_lanes') and x.get('workers')!=4:
        raise ValueError('自动档必须保留计算上限')
    x['workers']=x.get('workers',2);x['timezone']='Asia/Shanghai'
    if x.get('catalog_source','refresh') not in ('refresh','default'):raise ValueError('仓资料采用方式无效')
    if 'new_product_modes' in x:
        from new_product_sources import WAREHOUSES, STATIC, DYNAMIC
        modes = x['new_product_modes']
        if not isinstance(modes, dict) or any(
                warehouse not in WAREHOUSES or mode not in (STATIC, DYNAMIC)
                for warehouse, mode in modes.items()):
            raise ValueError('定时安排的分仓新品来源无效')
    x['name']=str(x.get('name','')).strip()
    if not x['name'] or len(x['name'])>80:raise ValueError('安排名称须为1至80字')
    if type(x.get('enabled',False)) is not bool:raise ValueError('启用状态无效')
    return x

def next_at(s,after):
    after=after.astimezone(TZ)
    for offset in range(9):
        day=date.fromisoformat(s['date']) if s['kind']=='once' else after.date()+timedelta(days=offset)
        dt=datetime.combine(day,time.fromisoformat(s['time']),TZ)
        if dt>after and (s['kind']=='once' or day.weekday() in s['weekdays']):return dt.isoformat()
        if s['kind']=='once':break
    return None

class Repository:
    def __init__(self,path,clock=stamp):
        from schedule_dispatch import Triggers
        self.path=Path(path);self.clock=clock
        self.triggers=Triggers(self.path.resolve())

    @contextmanager
    def db(self,write=False,*,immediate=False):
        from workbench_writer import connect
        if write:
            from prep_timing import db_done,_clock
            queued=_clock()
        db=connect(self.path,timeout=.05 if immediate else 1,create=True) if write else sqlite3.connect(self.path,timeout=1)
        db.row_factory=sqlite3.Row
        try:
            if write:
                from sqlite_write import begin,commit
                turn=_clock()
                begin(db,None,deadline=monotonic() if immediate else None)
                locked=_clock()
            yield db
            if write:
                committing=_clock()
                commit(db,None,deadline=monotonic()+.1 if immediate else None)
                db_done(queued,turn,locked,committing,_clock())
        except BaseException:db.rollback();raise
        finally:db.close()

    def exists(self):
        with self.db() as db:return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_runs'").fetchone())

    def ensure(self):
        if self.exists():return
        chunks.backup_before_write(self.path,lambda _:None)
        with self.db(True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS scheduled_arrangements(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS scheduled_runs(id TEXT PRIMARY KEY,trigger_key TEXT UNIQUE NOT NULL,day TEXT NOT NULL,state TEXT NOT NULL,payload TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS scheduled_runs_day ON scheduled_runs(day,state)')
            db.execute('CREATE TABLE IF NOT EXISTS scheduled_values(run_id TEXT NOT NULL,name TEXT NOT NULL,digest TEXT NOT NULL,payload BLOB NOT NULL,PRIMARY KEY(run_id,name))')
            db.execute('CREATE TABLE IF NOT EXISTS scheduled_events(run_id TEXT NOT NULL,seq INTEGER NOT NULL,at TEXT NOT NULL,message TEXT NOT NULL,PRIMARY KEY(run_id,seq))')

    def schedules(self):
        return self.triggers.schedules()

    def save_schedule(self,value,expected=None):
        v=schedule_value(value);now=self.clock()
        v.update(id=expected['id'] if expected else uuid.uuid4().hex,revision=expected['revision']+1 if expected else 1,updated=now.isoformat())
        if v['enabled'] and not has_verified_bindings(v):raise ValueError('请核验所需门店和仓账号，或仅保存暂不启用')
        v['next_at']=next_at(v,now) if v['enabled'] else None
        if v['enabled'] and not v['next_at']:raise ValueError('执行时间已过去，请选择下一次时间')
        self.triggers.edit(v,expected,now,next_at)
        return v

    def delete_schedule(self,expected):
        self.triggers.edit(None,expected,self.clock(),next_at)

    def _get(self,db,rid):
        r=db.execute('SELECT payload FROM scheduled_runs WHERE id=?',(rid,)).fetchone()
        if not r:raise ValueError('原任务已不存在')
        return wr.loads(r[0])

    def get(self,rid):
        with self.db() as db:return self._get(db,rid)

    def _save(self,db,r,message=None):
        r['revision']+=1;r['updated']=self.clock().isoformat()
        if message is not None:
            r['message']=str(message);r['event_seq']=r.get('event_seq',0)+1
            db.execute('INSERT INTO scheduled_events VALUES(?,?,?,?)',(r['id'],r['event_seq'],r['updated'],str(message)))
        db.execute('UPDATE scheduled_runs SET state=?,payload=? WHERE id=?',(r['state'],wr.dumps(r),r['id']))
        return r

    def _create(self,db,s,key,when,*,rid=None,registered_at=None):
        old=db.execute('SELECT payload FROM scheduled_runs WHERE trigger_key=?',(key,)).fetchone()
        if old:
            prior=wr.loads(old[0])
            if registered_at and prior['state'] not in TERMINAL and not prior.get('planned_at'):
                prior.update(planned_at=when.isoformat(),planned_day=when.date().isoformat(),registered_at=registered_at)
                self._save(db,prior)
            return prior
        r={'id':rid or uuid.uuid4().hex,'schedule':copy.deepcopy(s),'trigger_key':key,'day':when.astimezone(TZ).date().isoformat(),
           'trigger':'manual' if key.startswith('manual:') else 'timer','created':self.clock().isoformat(),'updated':self.clock().isoformat(),
           'state':'QUEUED','stage':'检查运行条件','revision':0,'epoch':0,'event_seq':0,'stores':[],
           'warehouses':{},'message':'已登记，等待执行','viewed':False,'control':None,'external':{}}
        if registered_at:
            r.update(planned_at=when.isoformat(),planned_day=r['day'],registered_at=registered_at)
        db.execute('INSERT INTO scheduled_runs VALUES(?,?,?,?,?)',(r['id'],key,r['day'],r['state'],wr.dumps(r)))
        return self._save(db,r,r['message'])

    def manual(self,s,*,request_id=None,repeated_from=None):
        self.ensure();s=schedule_value(s)
        with self.db(True) as db:
            if repeated_from:
                original=self._get(db,repeated_from)
                if original['state'] in ACTIVE or original['schedule']['plan_id']!=s['plan_id']:
                    raise wr.Conflict('请等待原任务安全结束，再按新资料另跑')
            run=self._create(db,s,'manual:'+(request_id or uuid.uuid4().hex),self.clock())
            if repeated_from and 'repeated_from' not in run:
                run['repeated_from']=repeated_from
                self._save(db,run,'已建立独立任务，采用本次确认的当前仓资料')
            return run

    def register_due(self):
        return self.triggers.register(self.clock(), next_at)

    def handoff_due(self):
        pending=self.triggers.pending()
        if not pending:return []
        self.ensure()
        completed=[]
        for plan,when,rid,schedule,registered_at in pending:
            with self.db(True,immediate=True) as db:
                result=self._create(db,schedule,plan+':'+when,datetime.fromisoformat(when),
                                    rid=rid,registered_at=registered_at)
            # A lost acknowledgement is repaired using the business trigger key.
            self.triggers.handed_off(rid,result['id'])
            completed.append(result)
        return completed

    def due(self):
        self.register_due()
        return self.handoff_due()

    def accept_workbench(self, schedule, key, when, rid, registered_at):
        self.ensure()
        with self.db(True, immediate=True) as db:
            return self._create(db, schedule_value(schedule), key, when, rid=rid, registered_at=registered_at)

    def workbench_candidates(self):
        if not self.exists():return []
        moment=self.clock().isoformat()
        with self.db() as db:
            rows=db.execute("SELECT payload FROM scheduled_runs WHERE state='QUEUED' OR "
                            "(state='WAITING' AND coalesce(json_extract(payload,'$.next_check'),'')<=?) OR "
                            "(state='REVIEW' AND json_extract(payload,'$.schedule._dispatch.retry')=1 "
                            "AND coalesce(json_extract(payload,'$.dispatch_retry'),0)=0 "
                            "AND coalesce(json_extract(payload,'$.next_check'),'')<=?) ORDER BY day,rowid",
                            (moment,moment))
            candidates=(wr.loads(row[0]) for row in rows)
            return [run for run in candidates if run['state']!='REVIEW' or not transferred_only(run)]

    def wait_workbench(self, run, reason, next_check):
        return self.change(run['id'], expected=run['revision'], message=reason, stage='等待前置条件',
                           state='REVIEW' if run['state']=='REVIEW' else 'WAITING', next_check=next_check)


    def followup(self,rid,scopes,epoch):
        """Open a new observation-day step for proven unsubmitted stores."""
        with self.db(True) as db:
            original=self._get(db,rid)
            if original['epoch']!=epoch or original.get('control'):
                raise wr.Conflict('原运行已退出，未登记跨日续作')
            if original['trigger']!='timer':raise ValueError('原手动作业需单独核对日期')
            now=self.clock().astimezone(TZ);day=now.date().isoformat()
            if original['day']==day:raise ValueError('当日仍应沿原作业继续')
            approved=[item['code'] for item in original['stores']]
            selected=[code for code in approved if code in scopes]
            if not selected or set(selected)!=set(scopes):
                raise ValueError('跨日新增范围与已冻结门店不一致')
            root=original.get('rollover_root',rid)
            key='observation:'+root+':'+day
            schedule={**original['schedule'],'observation_scope':selected}
            run=self._create(db,schedule,key,now)
            if run.get('rollover_root') is None:
                run.update(rollover_root=root,rollover_from=rid,planned_at=original.get('planned_at',original['created']),
                           planned_day=original.get('planned_day',original['day']))
                self._save(db,run,'沿原计划时点，等待采集实际业务日资料')
            if set(run['schedule'].get('observation_scope',[]))!=set(selected):
                raise wr.Conflict('本实际业务日已登记不同门店范围，请核对原续作')
            mapping=original.setdefault('observation_steps',{})
            if day not in mapping:
                mapping[day]=run['id'];self._save(db,original,'已登记跨日取数步骤 '+run['id'])
            return run

    def list(self,*,offset=0,limit=50,query='',group='all',start=None,end=None,projection=None):
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0:raise ValueError('分页范围无效')
        if not self.exists():return {'items':[],'total':0,'next_offset':None}
        where=[];args=[]
        if query:where.append('instr(payload,?)>0');args.append(query)
        if start:where.append("(day>=? OR state NOT IN ('ENDED','MISSED') AND json_extract(payload,'$.viewed')=0)");args.append(start)
        if end:where.append('day<=?');args.append(end)
        groups={'active':"state IN ('QUEUED','WAITING','RUNNING','PAUSING','PAUSED')",'review':"state IN ('REVIEW','MISSED')",'ready':"EXISTS(SELECT 1 FROM json_each(payload,'$.stores') WHERE json_extract(value,'$.state')='READY')",'ended':"state='ENDED'"}
        if group in groups:where.append(groups[group])
        elif group!='all':raise ValueError('状态筛选无效')
        condition=' WHERE '+' AND '.join('('+w+')' for w in where) if where else ''
        with self.db() as db:
            if projection is not None:
                # One snapshot for the full predicate, count and page. Do not store the full payload history.
                items=[]
                total=source_count=0
                for raw, in db.execute('SELECT payload FROM scheduled_runs'+condition+' ORDER BY rowid DESC',args):
                    record=wr.loads(raw)
                    source_count+=1
                    if not projection(record): continue
                    if offset<=total<offset+limit: items.append(record)
                    total+=1
                return dict(items=items,total=total,source_count=source_count,
                            next_offset=offset+limit if offset+limit<total else None)
            total=db.execute('SELECT COUNT(*) FROM scheduled_runs'+condition,args).fetchone()[0]
            rows=db.execute('SELECT payload FROM scheduled_runs'+condition+' ORDER BY rowid DESC LIMIT ? OFFSET ?',args+[limit,offset]).fetchall()
        return {'items':[wr.loads(x[0]) for x in rows],'total':total,'next_offset':offset+limit if offset+limit<total else None}

    def next_queued(self):
        if not self.exists():return None
        with self.db() as db:
            r=db.execute("SELECT payload FROM scheduled_runs WHERE state='QUEUED' OR "
                         "(state='WAITING' AND json_extract(payload,'$.next_check')<=?) ORDER BY rowid LIMIT 1",
                         (self.clock().isoformat(),)).fetchone()
            return wr.loads(r[0]) if r else None

    def change(self,rid,*,epoch=None,expected=None,message=None,**fields):
        with self.db(True) as db:
            r=self._get(db,rid)
            if epoch is not None and r['epoch']!=epoch:raise wr.Conflict('原执行轮次已失效')
            if expected is not None and r['revision']!=expected:raise wr.Conflict('任务状态已变化，请刷新')
            r.update(copy.deepcopy(fields));return self._save(db,r,message)

    def link_export(self, rid, epoch, registration):
        """Save an immutable command ID and its local handoff in the same transaction."""
        with self.db(True) as db:
            r = self._get(db,rid)
            if r['epoch'] != epoch or r['state'] != 'RUNNING' or registration['run_id'] != rid:
                raise wr.Conflict('本次定时执行已变化，未登记采集')
            if r['external'].get('ax') or r.get('ax_registration') is not None:
                raise wr.Conflict('已登记原采集，请按原编号继续')
            r['external']['ax'] = registration['command']['command_id']
            r['ax_registration'] = registration
            self._save(db,r)

    def claim(self,rid):
        with self.db(True) as db:
            r=self._get(db,rid)
            now=self.clock().astimezone(TZ)
            if r['state']!='QUEUED' and not (r['state']=='WAITING' and r['next_check']<=now.isoformat()):
                raise wr.Conflict('任务已经由其他执行器处理')
            if r['trigger']=='timer' and not r.get('started_at') and not r.get('external'):
                frozen=db.execute('SELECT 1 FROM scheduled_values WHERE run_id=? LIMIT 1',(rid,)).fetchone()
                if not frozen:
                    # An occurrence can wait across midnight before its first realtime input.
                    r.setdefault('planned_day',r['day'])
                    r['day']=now.date().isoformat()
                    db.execute('UPDATE scheduled_runs SET day=? WHERE id=?',(r['day'],rid))
            r.update(state='RUNNING',epoch=r['epoch']+1,control=None,started_at=r.get('started_at') or now.isoformat(),
                     last_started_at=now.isoformat())
            return self._save(db,r,'正在检查原任务及冻结依据')

    def request_pause(self,rid,end=False,*,shutdown=False):
        with self.db(True) as db:
            r=self._get(db,rid)
            if r['state'] in TERMINAL and not (end and r['state']=='COMPLETE'):raise ValueError('本次任务已经结束')
            running=r['state'] in ('RUNNING','PAUSING')
            if shutdown and not running:return r
            r['control']='shutdown' if shutdown else 'end' if end else 'pause'
            r['state']='PAUSING' if running else 'ENDED' if end else 'PAUSED'
            return self._save(db,r,'正在安全结束' if end and running else '正在安全暂停' if running else STATES[r['state']])

    def resume(self,rid,expected,codes=None,*,automatic=False):
        with self.db(True) as db:
            r=self._get(db,rid)
            failures=retryable_codes(r)
            if transferred_only(r):
                raise ValueError('本轮未取数的门店已转入次日任务，请沿关联任务继续')
            if codes is not None:
                if not codes or len(set(codes))!=len(codes) or set(codes)-set(failures):
                    raise ValueError('请选择本任务尚未完成的门店')
                codes=[code for code in failures if code in codes]
                if r['state'] in ACTIVE and r.get('retry_codes')==codes and r.get('retry_id'):
                    return r
            allowed=('REVIEW','PAUSED','ENDED') if codes is not None else ('REVIEW','PAUSED')
            if r['revision']!=expected or r['state'] not in allowed:
                raise wr.Conflict('任务状态已变化，请刷新后继续')
            if r['state']=='ENDED' and not db.execute(
                "SELECT 1 FROM scheduled_values WHERE run_id=? AND name='basis'",(rid,)
            ).fetchone():
                raise ValueError('原任务未留下计算依据，请核对执行安排')
            retry_id=r.get('retry_id')
            if codes is not None:
                retry_id=uuid.uuid4().hex
            elif retry_id:
                codes=r['retry_codes']
            elif any(s['state']=='TRANSFERRED' for s in r['stores']):
                # Preserve continue/recovery semantics. This is a read scope,
                # not permission to issue a new retry-selected command.
                codes=failures
            check_unsigned(db,r['day'],[code for code in failures if codes is None or code in codes])
            r.update(state='QUEUED',control=None,retry_codes=codes,retry_id=retry_id,viewed=False,recovering_process=False)
            r['dispatch_retry']=automatic or r.get('dispatch_retry') is True
            message=('自动补跑沿原任务' if automatic else '已排入原任务')+(f'，重试 {len(codes)} 家门店' if codes is not None else '')+'。已完成结果已保留。'
            return self._save(db,r,message)

    def recover(self, *, after_process_exit=False):
        if not self.exists():return
        day=self.clock().astimezone(TZ).date().isoformat()
        with self.db() as db:
            if not db.execute("SELECT 1 FROM scheduled_runs WHERE state IN ('RUNNING','PAUSING') LIMIT 1").fetchone():return
        with self.db(True,immediate=True) as db:
            for row in db.execute("SELECT payload FROM scheduled_runs WHERE state IN ('RUNNING','PAUSING')").fetchall():
                r=wr.loads(row[0])
                if after_process_exit and (r['state']=='RUNNING' and not r.get('control') or r.get('control')=='shutdown'):
                    r.update(state='QUEUED',epoch=r['epoch']+1,recovering_process=True,control=None)
                    self._save(db,r,'软件已从异常退出恢复，正在排队核对原任务和已保存结果')
                elif not after_process_exit and not r.get('control') and r['stage']=='等待浏览器可用' and r['external'].get('ax'):
                    r.update(state='QUEUED',epoch=r['epoch']+1)
                    self._save(db,r,'继续等待浏览器可用，沿用原采集编号')
                else:
                    r.update(state='ENDED' if r.get('control')=='end' else 'PAUSED',epoch=r['epoch']+1)
                    message='原任务已跨业务日，请先核对原平台回执和资料日期' if after_process_exit and r['day']!=day and not r.get('control') else '上次中断；继续前核对原平台任务，不重新提交'
                    self._save(db,r,message)

    def save_value(self,rid,name,value,epoch,*,store=None,adoption=None,input_head=None,review=None,initial_stores=None,fence=None,encoded=None):
        # Encode outside the write transaction; immutable blocks deduplicate shared data.
        if encoded is not None:
            if not (name=='result:'+str(store) and store or
                    name.startswith('input:') and input_head is not None):
                raise wr.Conflict('只可采用本店输入与计算结果')
            p=encoded
        else:
            with self.db() as db:known=chunks.known(db)
            p=chunks.prepare(value,known,compression=1 if name.startswith(('input:','result:')) else -1)
        from operating_data.schedules import plan,attach
        from prep_payload import ScheduledView
        view=value if isinstance(value,ScheduledView) else None
        if view is not None:
            if not store or name!='result:'+store or not encoded or input_head is not None or review is not None:
                raise wr.Conflict('定时核对摘要须与原店完整结果一同保存')
            value,review=view.metadata,view.head
        mark=plan(self,rid,name,value,p.digest)
        with shared.payload(p.size), (fence() if fence else nullcontext()), self.db(True,immediate=bool(fence)) as db:
            r=self._get(db,rid)
            if r['epoch']!=epoch or r['state'] not in ('RUNNING','PAUSING'):raise wr.Conflict('本次执行已退出，未采用迟到结果')
            if name.startswith('input:') and input_head is not None:
                prior=db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',
                                 (rid,name)).fetchone()
                if prior:
                    if prior[0]==p.digest:return
                    raise wr.Conflict('本店已有不同输入快照，请沿原任务核对')
                if name[6:] not in retryable_codes(r):
                    raise wr.Conflict('门店已办结，未替换原输入')
            if name.startswith('catalog:'):
                warehouse=name.removeprefix('catalog:')
                if value.get('warehouse')!=warehouse:raise ValueError('采用资料与原仓不一致')
                previous=db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',(rid,name)).fetchone()
                if previous and previous['digest']!=p.digest:
                    raise wr.Conflict(warehouse+'原任务已有不同仓资料，保留原采用版本')
                if adoption is not None:
                    receipts=r.setdefault('catalog_adoptions',{})
                    if warehouse not in receipts:
                        receipts[warehouse]={**adoption,'warehouse':warehouse,'run_id':rid,'day':r['day'],
                                             'revision':value['revision'],'source_sha256':value['source_sha256'],
                                             'snapshot_digest':p.digest,'adopted_at':self.clock().isoformat()}
                        self._save(db,r,warehouse+'已固定本次采用资料')
                if previous:return
            if store and name=='result:'+store:
                if any(i['code']==store and i['state']=='READY' for i in r['stores']):
                    previous=db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',(rid,name)).fetchone()
                    if previous and previous['digest']==p.digest:return
                    raise wr.Conflict('门店已完成，未覆盖原计算结果：'+store)
                import deletion_barrier
                row=db.execute("SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name='basis'",(rid,)).fetchone()
                basis=chunks.load(row['payload'],db,expected=row['digest']) if row else {}
                scopes={}
                if view is not None:
                    view.check(rid,store,encoded,basis.get('new_focus'))
                    view.check_input(db)
                    scopes[store]=view.warehouses
                deletion_barrier.validate(db,deletion_barrier.basis({'day':r['day'],'results':{store:value},
                    'execution_warehouses':scopes,
                    'deletion_generations':basis.get('deletion_generations',{}),
                    'warehouse_deletion_generations':basis.get('warehouse_deletion_generations',{})}))
            pinned=attach(mark,db,r,name,p.digest)
            blob=chunks.put(db,p)
            db.execute('INSERT INTO scheduled_values VALUES(?,?,?,?) ON CONFLICT(run_id,name) DO UPDATE SET digest=excluded.digest,payload=excluded.payload',(rid,name,p.digest,blob))
            if initial_stores is not None:
                r['stores'] = initial_stores
                self._save(db, r, '已冻结本轮计算依据')
            if input_head is not None:
                code=name.removeprefix('input:')
                item=next(i for i in r['stores'] if i['code']==code)
                item['input']=input_head
                self._save(db,r,f"{item['name']}已准备 {input_head['rows']:,} 行")
            if store:
                item=next(i for i in r['stores'] if i['code']==store)
                item.update(state='READY',message='已计算并保存，尚未签发',amount=value['summary']['amount'])
                if review is not None:item['review']=review
                self._save(db,r, item['name']+'计算结果已保存')
            if pinned and not store and input_head is None:
                self._save(db,r,'已固定本轮经营版本 · '+name)
        if mark:
            mark.acknowledge()

    def digests(self,rid):
        with self.db() as db:
            return dict(db.execute('SELECT name,digest FROM scheduled_values WHERE run_id=?',(rid,)))

    @timed
    def value(self,rid,name,default=None,*,expected=None,db=None,bounded=False):
        with (self.db() if db is None else nullcontext(db)) as db:
            row=db.execute('SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name=?',(rid,name)).fetchone()
            if expected is not None and (row is None or row[0]!=expected):
                raise wr.Conflict('定时任务原快照已变化或不存在，请重新打开运行记录')
            return chunks.load(row[1],db,expected=row[0],bounded=bounded) if row else default

    def store_state(self,rid,code,state,message,epoch):
        with self.db(True) as db:
            r=self._get(db,rid)
            if r['epoch']!=epoch:raise wr.Conflict('本次执行轮次已过期')
            item=next(i for i in r['stores'] if i['code']==code)
            if item['state']=='READY':return r
            item.update(state=state,message=str(message))
            event=f'{code} · {message}' if state in ('RUNNING','WAITING_MEMORY') else None
            return self._save(db,r,event)

    def events(self,rid,after=0,limit=100):
        if not 1<=limit<=100:raise ValueError('每页最多100条')
        with self.db() as db:return [dict(x) for x in db.execute('SELECT seq,at,message FROM scheduled_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?',(rid,after,limit))]

    def delete_run(self,rid,expected):
        with self.db(True) as db:
            r=self._get(db,rid)
            if r['revision']!=expected or r['state'] not in ('ENDED','MISSED'):raise wr.Conflict('请先结束本次任务并刷新，再删除记录')
            for table in ('scheduled_values','scheduled_events'):db.execute('DELETE FROM '+table+' WHERE run_id=?',(rid,))
            db.execute('DELETE FROM scheduled_runs WHERE id=?',(rid,))
            # Shared chunks and source originals are collected only by the existing reference-aware maintenance.

class SchedulerLock:
    """Process lifetime lock, independent of business transactions and browser leases."""
    def __init__(self,folder):self.path=Path(folder)/'scheduled_replenishment.lock.sqlite3';self.db=None
    def acquire(self):
        if self.db:return True
        db=sqlite3.connect(self.path,timeout=0,check_same_thread=False)
        try:db.execute('CREATE TABLE IF NOT EXISTS owner(id INTEGER)');db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError:db.close();return False
        self.db=db;return True
    def close(self):
        if self.db:self.db.close();self.db=None
