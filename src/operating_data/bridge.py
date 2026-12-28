"""Local observers for successful automatic receipts. No platform clients.

The platform journals own dispatch, retries and recovery. An interrupted
observer can only continue verification of the exact existing command file.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import logging
from pathlib import Path
import threading

from runtime_support import Cancelled,checkpoint
from .audit import ReviewRequired,token
from .receipts import ax_event,jst_event
from .store import Center


_messages=deque(maxlen=200)
_lock=threading.Lock()
_pending={}
_thread=None
_stop=threading.Event()


def notify(message):
    logging.warning('经营资料核对 · %s',message)
    with _lock:
        _messages.append(message)


def notices():
    with _lock:
        data=list(_messages)
        _messages.clear()
    return data


def message(exc):
    from catalog_write_lock import FileLockBusy
    from sqlite_write import CommitBusy, is_busy
    import sqlite3
    if isinstance(exc,(FileLockBusy,CommitBusy)) or isinstance(exc,sqlite3.OperationalError) and is_busy(exc):
        return '本机资料库忙，请待当前写入结束后沿原号核实。'
    if getattr(exc,'sqlite_errorcode',None)==sqlite3.SQLITE_FULL or getattr(exc,'winerror',None) in (39,112):
        return '资料盘空间不足，请保留原件，恢复可用空间后按原号核实。'
    return str(exc)[:240] if isinstance(exc,ReviewRequired) else type(exc).__name__


def warn(exc,progress=None,center=None,event=None):
    text='经营资料未核验，保留原件，请在数据维护中核对。'+message(exc)
    notify(text)
    if progress:
        progress(text)
    if center and event:
        try:
            center.incident(event.id,'LOCAL_CAPTURE',token(event.fingerprint,message(exc)))
        except Exception:
            logging.warning('经营资料核对记录未能写入，须沿采集记录复查')


@contextmanager
def background(size,cancel,progress=lambda _:None):
    from work_admission import shared,MIB
    ticket=object()
    wait=None
    demand=max(128*MIB,20*size)
    while True:
        checkpoint(cancel)
        reason=shared.acquire(ticket,demand)
        if not reason:
            break
        if reason!=wait:
            progress('经营资料待写 · '+reason)
            wait=reason
        if cancel is not None:
            cancel.wait(.25)
        else:
            import time
            time.sleep(.25)
    try:
        yield
    finally:
        shared.release(ticket)


def _authorized(center,event,job):
    """Recheck opt-in and current scope after any admission wait."""
    if 'capture' not in center.features(event.access):
        return False
    from .effective import inherited
    if inherited(center,event.access):
        from .eligibility import local_authority, warehouse_authority
        if event.access.platform=='ax':
            from .automatic import verify_ax
            if not job or verify_ax(local_authority(center.root),job,int(event.item),event.day)!=event:
                raise ReviewRequired('本次采集身份或时点无法核实，请核对原任务')
        else:
            warehouse_authority(center.root,[event])
    return True


def _worker():
    global _thread
    while True:
        with _lock:
            if not _pending or _stop.is_set():
                _thread=None
                return
            key=next(iter(_pending))
            center,event,path,job=_pending[key]
        try:
            with background(event.size,_stop):
                if _authorized(center,event,job):
                    center.capture(event,path,cancel=_stop)
        except Cancelled:
            return
        except Exception as exc:
            warn(exc,center=center,event=event)
        finally:
            with _lock:
                _pending.pop(key,None)


def shutdown():
    _stop.set()
    with _lock:
        t=_thread
    if t and t is not threading.current_thread():
        t.join()


def enqueue(center,event,path,*,job=None):
    """Persist the intent first. If the process dies the recovery UI can resume."""
    global _thread
    if not _authorized(center,event,job):
        return
    key=(center.owner,event.fingerprint)
    with _lock:
        if key in _pending:
            return
    ds,_,_=center.register(event)
    with center.reader() as db:
        status=db.execute('SELECT state FROM dataset WHERE id=?',(ds,)).fetchone()[0]
    if status in ('READY','REVIEW','DAMAGED'):
        return
    with _lock:
        _pending[key]=(center,event,path,job)
        if not _thread and not _stop.is_set():
            _thread=threading.Thread(target=_worker,name='operating-data-readback',daemon=True)
            _thread.start()


def ax_source(root,job,index):
    event=ax_event(job,index)
    result=job['record']['items'][index]['result']
    base=(Path(root)/'aoxiang/component-state/command-files').absolute()
    expected=base/job['id']/f'{index}-{event.source_sha}.xlsx'
    path=Path(result['file']).absolute()
    if (expected.parent.parent!=base or expected.resolve()!=expected or path!=expected
            or not expected.is_relative_to(base)):
        raise ReviewRequired('翱象原件位置与采集项不符')
    return event,expected


def observe_ax(path,job,previous):
    """After committing ax_jobs. Only consider newly completed result items."""
    if job.get('command',{}).get('operation')!='replenishment.export':
        return
    root=Path(path).absolute().parent.parent
    if not (root/'operating_data').exists() and not (root/'.operating-data.json').exists():
        return
    try:
        center=Center(root)
        prior=(previous or {}).get('items') or []
        for i,x in enumerate(job['record']['items']):
            if x['state']!='SUCCEEDED' or i<len(prior) and prior[i]==x:
                continue
            try:
                event,source=ax_source(root,job,i)
                enqueue(center,event,source,job=job)
            except Exception as exc:
                warn(exc)
    except Exception as exc:
        warn(exc)


def jst_source(root,batch,item,*,day=None):
    v=jst_event(batch,item,day=day)
    base=(Path(root)/'jst_catalog_sync/downloads').absolute()
    folder=base/batch['id']/item['id']
    path=Path(item['receipt']['source']).absolute()
    if (folder.parent.parent!=base or not path.is_relative_to(folder)
            or path.resolve()!=path or not path.is_relative_to(base)):
        raise ReviewRequired('聚水潭原件位置与采集项不符')
    return v,path


def observe_jst(root,batch,item,progress,*,day=None):
    try:
        center=Center.optional(root)
        if center:
            v,path=jst_source(root,batch,item,day=day)
            enqueue(center,v,path)
    except Exception as exc:
        warn(exc,progress)


def selected(center,event,path,use,*,cancel=None,progress=lambda _:None,allow_new=True,job=None):
    """A new adoption may wait for local verification, never for another export.

    A damaged or missing partition of an already published version cannot be
    recreated just because an older file exists.
    """
    flags=center.features(event.access)
    if use not in flags and 'shadow' not in flags:
        return None
    try:
        event.access.authorize(use)
        with center.reader() as db:
            row=db.execute('''SELECT d.state,i.identity_sha FROM dataset d JOIN intake_event i ON i.id=d.event_id
                WHERE i.id=? AND d.codec=? AND d.parser=?''',(event.id,*_versions())).fetchone()
        if row and row[1]!=event.fingerprint:
            center.incident(event.id,'CONFLICT',event.fingerprint)
            raise ReviewRequired('原任务项收到矛盾回执，原版本保留，冲突已隔离')
        from .eligibility import no_conflict
        with center.reader() as db:
            no_conflict(db,event.id)
        if row and row[0] in ('READY','REVIEW','DAMAGED'):
            ref=center.reference(event,use)
        elif row is None and 'capture' not in flags:
            progress('本范围已关闭自动入库，未锁定版本，按原入口核对原件')
            return None
        elif allow_new and 'capture' in flags:
            if not _authorized(center,event,job):
                raise ReviewRequired('经营资料入库许可变化，请刷新原任务')
            progress('正在核对原采集资料，沿原任务继续')
            ref=center.capture(event,path,cancel=cancel)
        else:
            raise ReviewRequired('所选任务尚无已核验版本，请先按原任务入库')
        return dict(ref=ref,use=use,mode='active' if use in flags else 'shadow')
    except Cancelled:
        raise
    except Exception as exc:
        if use in flags:
            raise
        warn(exc,progress,center,event)
        return None


def _versions():
    from .workbook import CODEC,PARSER
    return CODEC,PARSER
