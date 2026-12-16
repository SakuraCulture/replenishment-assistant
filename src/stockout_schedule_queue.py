"""Durable trigger and handoff for the existing stockout hub worker."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from stockout_common import TZ, encoded

SOURCES=(('stockout-schedule.json','store'),('warehouse-stockout-schedule.json','warehouse'),('stockout-hub-schedule.json',None))


class Queue:
    def __init__(self,folder):
        self.folder=Path(folder)
        self.path=self.folder/'analysis'/'stockout_hub'/'scheduled.sqlite3'

    @contextmanager
    def connect(self,write=False):
        if write:self.path.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(self.path,timeout=.25)
        try:
            if write:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS plans(source TEXT PRIMARY KEY,payload TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,slot TEXT UNIQUE NOT NULL,state TEXT NOT NULL,epoch INTEGER NOT NULL,payload TEXT NOT NULL)')
            yield db
            if write:db.commit()
        except BaseException:
            db.rollback();raise
        finally:db.close()

    def seed(self,db):
        from stockout_trigger import legacy_load
        for source,_ in SOURCES:
            if not db.execute('SELECT 1 FROM plans WHERE source=?',(source,)).fetchone():
                db.execute('INSERT INTO plans VALUES(?,?)',(source,encoded(legacy_load(self.folder,source))))

    def plans(self,db=None):
        if db is not None:return {source:json.loads(value) for source,value in db.execute('SELECT source,payload FROM plans')}
        if not self.path.is_file():
            from stockout_trigger import legacy_load
            return {source:legacy_load(self.folder,source) for source,_ in SOURCES}
        with self.connect() as opened:
            if not opened.execute("SELECT 1 FROM sqlite_master WHERE name='plans'").fetchone():
                from stockout_trigger import legacy_load
                return {source:legacy_load(self.folder,source) for source,_ in SOURCES}
            saved=self.plans(opened)
        from stockout_trigger import legacy_load
        return {source:saved[source] if source in saved else legacy_load(self.folder,source)
                for source,_ in SOURCES}

    def save(self,source,value,*,disable_legacy=False,register=None):
        with self.connect(True) as db:
            self.seed(db)
            if register:
                clock,prepare=register
                plans=self.plans(db)
                while any(p['enabled'] and p.get('next_at') and datetime.fromisoformat(p['next_at'])<=clock
                          for p in plans.values()):
                    self._register(db,clock,plans,prepare)
            db.execute('UPDATE plans SET payload=? WHERE source=?',(encoded(value),source))
            if disable_legacy:
                for old,_ in SOURCES[:2]:
                    previous=self.plans(db)[old]
                    db.execute('UPDATE plans SET payload=? WHERE source=?',(encoded({**previous,'enabled':False,'next_at':None}),old))

    def _register(self, db, clock, plans, prepare, *, limit=64):
        from stockout_trigger import next_time
        out=[]
        for _ in range(limit):
            eligible=[(datetime.fromisoformat(value['next_at']),source,default_mode or value.get('mode'),value)
                      for source,default_mode in SOURCES for value in (plans[source],)
                      if value['enabled'] and value.get('next_at') and datetime.fromisoformat(value['next_at'])<=clock]
            if not eligible:break
            when=min(item[0] for item in eligible).astimezone(TZ)
            parts=[(source,mode,value) for dt,source,mode,value in eligible if dt==when]
            slot=when.isoformat();rid=uuid.uuid4().hex
            row={'id':rid,'slot':slot,'day':when.date().isoformat(),'contributors':[x[0] for x in parts],
                 'request':prepare(when,parts),'created':clock.isoformat()}
            inserted=db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?)',(rid,slot,'QUEUED',0,encoded(row))).rowcount
            if inserted:out.append({**row,'state':'QUEUED','epoch':0})
            for source,_,value in parts:
                payload={**value,'next_at':next_time(value['at'],when),'last_due_day':row['day']}
                plans[source]=payload
                db.execute('UPDATE plans SET payload=? WHERE source=?',(encoded(payload),source))
        return out

    def due(self,clock,prepare):
        clock=clock.astimezone(TZ)
        preliminary=self.plans()
        if not any(p['enabled'] and p.get('next_at') and datetime.fromisoformat(p['next_at'])<=clock
                   for p in preliminary.values()):return []
        with self.connect(True) as db:
            self.seed(db)
            return self._register(db,clock,self.plans(db),prepare)

    def entries(self,limit=50):
        if not self.path.is_file():return []
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():return []
            return [{**json.loads(value),'state':state,'epoch':epoch} for value,state,epoch in db.execute(
                'SELECT payload,state,epoch FROM runs ORDER BY rowid DESC LIMIT ?',(limit,))]

    def pending(self):
        if not self.path.is_file():return False
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():return False
            return bool(db.execute("SELECT 1 FROM runs WHERE state IN ('QUEUED','CLAIMED') LIMIT 1").fetchone())

    def accept_workbench(self,rid,key,slot,created,request,dispatch):
        value={'id':rid,'slot':slot,'day':slot[:10],'contributors':[dispatch['plan']],
               'request':request,'created':created,'dispatch':dispatch}
        with self.connect(True) as db:
            db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?)',(rid,key,'QUEUED',0,encoded(value)))

    def workbench_candidates(self,clock):
        if not self.path.is_file():return []
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():return []
            rows=db.execute("SELECT payload,state,epoch FROM runs WHERE "
                            "coalesce(json_extract(payload,'$.next_check'),'')<=? AND "
                            "(state='QUEUED' OR (state IN ('REVIEW','PARTIAL') "
                            "AND json_extract(payload,'$.dispatch.retry')=1 "
                            "AND coalesce(json_extract(payload,'$.dispatch_retry'),0)=0)) ORDER BY slot",
                            (clock.isoformat(),))
            return [{**json.loads(value),'state':state,'epoch':epoch} for value,state,epoch in rows]

    def wait_workbench(self,run,reason,next_check):
        with self.connect(True) as db:
            row=db.execute('SELECT state,epoch,payload FROM runs WHERE id=?',(run['id'],)).fetchone()
            if not row or row[:2]!=(run['state'],run['epoch']):return
            value=json.loads(row[2]);value.update(message=reason,next_check=next_check)
            db.execute('UPDATE runs SET payload=? WHERE id=?',(encoded(value),run['id']))

    def claim(self,clock=None,*,rid=None,automatic=False):
        clock=(clock or datetime.now(TZ)).astimezone(TZ)
        if not self.path.is_file():return None
        eligible="state='QUEUED' AND coalesce(json_extract(payload,'$.next_check'),'')<=?"
        if automatic:
            eligible="state IN ('REVIEW','PARTIAL') AND json_extract(payload,'$.dispatch.retry')=1 AND coalesce(json_extract(payload,'$.dispatch_retry'),0)=0 AND coalesce(json_extract(payload,'$.next_check'),'')<=?"
        values=(clock.isoformat(),)
        if rid is not None:
            eligible+=' AND id=?';values+=(rid,)
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone() or not db.execute(
                    'SELECT 1 FROM runs WHERE '+eligible+' LIMIT 1',values).fetchone():
                return None
        with self.connect(True) as db:
            row=db.execute('SELECT id,payload,epoch FROM runs WHERE '+eligible+' ORDER BY slot LIMIT 1',values).fetchone()
            if not row:return None
            rid,payload,epoch=row
            value=json.loads(payload)
            value.update(started_at=value.get('started_at') or clock.isoformat(),last_started_at=clock.isoformat())
            if automatic:value['dispatch_retry']=True
            db.execute("UPDATE runs SET state='CLAIMED',epoch=?,payload=? WHERE id=?",(epoch+1,encoded(value),rid))
            return {**value,'epoch':epoch+1,'state':'CLAIMED'}

    def require_claim(self,rid,epoch):
        with self.connect() as db:
            if db.execute("SELECT 1 FROM runs WHERE id=? AND epoch=? AND state='CLAIMED'",(rid,epoch)).fetchone() is None:
                raise ValueError('缺货采集领取代次已失效')

    def recover(self):
        if not self.path.is_file():return
        with self.connect(True) as db:
            db.execute("""UPDATE runs SET state=CASE WHEN json_extract(payload,'$.operator_pause')=1
                       THEN 'PAUSED' ELSE 'QUEUED' END,epoch=epoch+1 WHERE state='CLAIMED'""")

    def pause_claim(self,rid,epoch):
        """Keep the stop decision even if the process exits before the worker settles."""
        with self.connect(True) as db:
            row=db.execute("SELECT payload FROM runs WHERE id=? AND epoch=? AND state='CLAIMED'",(rid,epoch)).fetchone()
            if not row:raise ValueError('该次采集状态已更新，请刷新查看原任务')
            value=json.loads(row[0])
            value.update(operator_pause=True,message='经办人已请求暂停，保留原任务')
            db.execute('UPDATE runs SET payload=? WHERE id=?',(encoded(value),rid))

    def finish(self,rid,epoch,state,message='',*,next_check=None):
        with self.connect(True) as db:
            row=db.execute("SELECT payload FROM runs WHERE id=? AND epoch=? AND state='CLAIMED'",(rid,epoch)).fetchone()
            if row:
                value=json.loads(row[0]);value.update(message=str(message),finished_at=datetime.now(TZ).isoformat())
                if value.pop('operator_pause',False) and state not in ('COMPLETE','ENDED'):
                    state='PAUSED';next_check=None
                    value['message']='经办人已暂停，保留原任务。'+str(message)
                if next_check:value['next_check']=next_check
                else:value.pop('next_check',None)
                db.execute('UPDATE runs SET state=?,payload=? WHERE id=?',(state,encoded(value),rid))

    def request(self,rid,pause,*,prepared=None):
        with self.connect(True) as db:
            row=db.execute('SELECT state,payload FROM runs WHERE id=?',(rid,)).fetchone()
            allowed=('QUEUED','REVIEW','PARTIAL') if pause else ('PAUSED','REVIEW','PARTIAL')
            if not row or row[0] not in allowed:
                raise ValueError('原缺货登记已变化，请刷新运行记录')
            state,payload=row;value=json.loads(payload)
            if pause and state!='QUEUED' and (not value.get('dispatch',{}).get('retry') or value.get('dispatch_retry')):
                raise ValueError('该项不在自动补跑队列，请刷新查看原任务')
            value.pop('operator_pause',None)
            if prepared is not None:
                if not value['request'].get('input_error') or prepared['day']!=value['day']:
                    raise ValueError('只能为原日期补齐尚未固定的分析资料')
                value['request'].pop('input_error',None);value['request']['plan']=prepared
            value['message']='已暂停本次登记' if pause else '等待继续原缺货采集'
            db.execute('UPDATE runs SET state=?,payload=? WHERE id=?',('PAUSED' if pause else 'QUEUED',encoded(value),rid))
