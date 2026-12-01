"""Small schedule markers only. Heavy analysis imports stay in the due worker."""
from datetime import datetime
from pathlib import Path
from PySide6.QtCore import QTimer
import stockout_trigger as trigger
from stockout_common import TZ,read_json,atomic_json,WAREHOUSES
from stockout_schedule_queue import Queue,SOURCES as FILES


def plans(folder):
    result=[];values=Queue(folder).plans()
    for filename,mode in FILES:
        row=values[filename]
        if row['enabled']:
            mode=mode or row.get('mode')
            if mode not in ('store','warehouse','both'):raise ValueError('统一分析计划范围无效')
            result.append({**row,'filename':filename,'mode':mode})
    return result


def arm(entry):
    if entry.timer:entry.timer.stop();entry.timer.deleteLater();entry.timer=None
    if entry.closing or not owns_dispatch(entry):return
    try:
        folder=entry.host.repository.folder;rows=plans(folder)
        if Queue(folder).pending() or rows:entry.ensure_watch()
        if not rows or getattr(getattr(entry.host,'scheduled',None),'trigger_thread',None):return
        when=min(datetime.fromisoformat(r['next_at']) for r in rows)
        delay=max(1000,int((when-datetime.now(TZ)).total_seconds()*1000))
        entry.timer=QTimer(entry);entry.timer.setSingleShot(True);entry.timer.timeout.connect(entry.due);entry.timer.start(min(delay,2147483647))
    except Exception as exc:entry.status('缺货率计划未启动：'+str(exc))


def owns_dispatch(entry):
    manager=getattr(entry.host,'scheduled',None)
    return manager is None or manager.owner


def trigger_scope(folder):
    selected=Path(folder)/'analysis'/'warehouse_stockout'/'selection.json'
    default_warehouses=read_json(selected,8192) if selected.exists() else list(WAREHOUSES)
    def freeze(when,parts):
        modes,warehouses=set(),set()
        for _,mode,row in parts:
            modes.update(('store','warehouse') if mode=='both' else (mode,))
            if mode!='store':warehouses.update(row.get('warehouses',default_warehouses))
        mode='both' if len(modes)==2 else next(iter(modes))
        when=when.isoformat()
        return {'mode':mode,'warehouses':sorted(warehouses),'trigger':'schedule:'+when[:10]+':'+when[11:16]+':'+mode}
    return freeze


def register(folder, clock):
    return Queue(folder).due(clock,trigger_scope(folder))


def due(entry,clock=None):
    if not owns_dispatch(entry):entry.arm();return
    try:
        register(entry.host.repository.folder,clock or datetime.now(TZ))
        drain(entry,clock=clock)
    except Exception as exc:entry.status('缺货采集登记待重试：'+str(exc))
    finally:entry.arm()


def drain(entry,clock=None):
    if not owns_dispatch(entry) or entry.closing:return
    queue=Queue(entry.host.repository.folder)
    if not queue.path.is_file():return
    if not getattr(entry,'scheduled_recovered',False):
        queue.recover();entry.scheduled_recovered=True
    if not queue.pending():return
    if not entry.worker and not entry.queued and not entry.busy():
        row=queue.claim(clock)
        if row:
            args=row['request']
            if args.get('input_error'):
                queue.finish(row['id'],row['epoch'],'REVIEW',args['input_error']);entry.status(args['input_error'])
            else:
                entry.scheduled_claim=row
                entry.start('hub_scheduled',{**args,'scheduled_id':row['id'],'scheduled_epoch':row['epoch'],
                                             'planned_at':row['slot'],'planned_day':row['day']},background=True)
    if queue.pending():entry.ensure_watch()


def save(folder,enabled,at,mode,warehouses=None):
    if mode not in ('store','warehouse','both'):raise ValueError('请选择计划范围')
    if warehouses is not None and mode!='store' and (not isinstance(warehouses,list) or not warehouses or len(warehouses)!=len(set(warehouses)) or set(warehouses)-set(WAREHOUSES)):raise ValueError('请选择计划输出仓')
    # The dialog explicitly replaces the displayed old schedules, keeping their
    # files and disabled state rather than silently enabling an additional job.
    import re
    if type(enabled) is not bool or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',at):raise ValueError('请输入有效的每日采集时间')
    value={'schema':1,'enabled':enabled,'at':at,'next_at':trigger.next_time(at) if enabled else None,'mode':mode}
    if warehouses is not None:value['warehouses']=warehouses if mode!='store' else []
    queue=Queue(folder);queue.save(FILES[-1][0],value,disable_legacy=True,register=(datetime.now(TZ),trigger_scope(folder)))
    atomic_json(trigger.path(folder,'stockout-hub-schedule.json'),value)
    for filename,old in queue.plans().items():
        if filename!=FILES[-1][0] and trigger.path(folder,filename).exists():atomic_json(trigger.path(folder,filename),old)
    return value
