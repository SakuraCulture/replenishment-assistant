"""Opt-in diagnosis of a completed synthetic acquisition under local write faults."""
from contextlib import closing, nullcontext
import sqlite3
import threading
import time
from unittest.mock import patch

from aoxiang_acquisition import manifest
from aoxiang_directory import file_hash
from aoxiang_jobs import Jobs
from daily_continuity_fixture import load
from operating_data import bridge
from operating_data.audit import ReviewRequired
from operating_data.store import Center


def observe(w):
    root=w.path.parent
    center=Center(root)
    jobs=Jobs(root/'aoxiang/jobs.sqlite3')
    record=load(w.root/'qa-accepted.json')
    mode=w.spec['observer_failure']
    assert mode in ('space','lock')
    cid=record['id']
    assert cid=='qa-persist-before-observer' and not jobs.get(cid)['record']
    assert w.spec['mode']=='scheduled'
    outcome=w.result['observer']={'id':cid,'mode':mode}
    checks=[]
    ready=threading.Event()
    release=threading.Event()
    def hold():
        with closing(sqlite3.connect(center.index.as_uri()+'?mode=rw',uri=True)) as db:
            db.execute('BEGIN IMMEDIATE')
            outcome['locked']=time.time_ns()
            ready.set()
            release.wait(18)
            db.rollback()
            outcome['unlocked']=time.time_ns()
    if mode=='lock':
        owner=threading.Thread(target=hold,daemon=True)
        owner.start()
        w.wait(ready.is_set,'准备隔离索引写锁',5)
    # An accepted platform receipt has been delivered. Neither the original
    # command nor its task is ever submitted here.
    def store():
        try:
            outcome['arrived']=time.time_ns()
            jobs.observe(cid,record)
            outcome['returned']=time.time_ns()
            checks.append(jobs.get(cid)['record']==record)
        finally:
            release.set()
    context=(patch('operating_data.blocks.require_room',side_effect=ReviewRequired('隔离注入可用空间不足'))
             if mode=='space' else nullcontext())
    with context:
        thread=threading.Thread(target=store,daemon=True)
        thread.start()
        w.wait(lambda:'经营资料未核验' in w.win.status.text(),'可见的本地入库告警',30)
        outcome['message']=w.win.status.text()
        w.shot(w.win,'回执已受理但本地入库未完成')
        w.wait(lambda:not thread.is_alive() and not bridge._pending,'旁路工作返回',14)
        if mode=='lock':
            w.wait(lambda:not owner.is_alive(),'释放隔离写锁',5)
    job=jobs.get(cid)
    with center.reader() as db:
        states=[r[0] for r in db.execute('SELECT state FROM dataset')]
    w.mark('平台回执只登记一次，本地无错误成功',checks==[True] and job['sequence']==1
           and job['state']=='SUCCEEDED' and 'READY' not in states,states=states)
    before=file_hash(w.root/'qa-accepted.json')
    jobs.observe(cid,record)
    w.mark('同一回调重达未重发或另记业务',jobs.get(cid)['record']==record and file_hash(w.root/'qa-accepted.json')==before)
    original=manifest(job,root/'aoxiang/component-state',use='scheduled')
    w.mark('原件完整且旁路没有接管计算',len(original['files'])==1 and
           all(not x.get('operating') and file_hash(x['file'])==x['sha256'] for x in original['files']))
    outcome['files']=[x['sha256'] for x in original['files']]
    return original
