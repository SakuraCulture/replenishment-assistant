"""Durable, bounded reads for a newly dispatched daily order.

The queue cannot submit or authorize an import. Its key points at an immutable
online number, generation and file digest. Periodic payment reads have their
own clock and never enqueue these jobs.
"""
from contextlib import closing
from datetime import datetime
import sqlite3
import time

import jst_auto_order_store as orders
import jst_order_confirmation as identity
import work_repository as wr
from runtime_support import checkpoint
from workbench_writer import transaction


DELAYS = (2, 5, 12, 25)
LIMIT_SECONDS = 120
TABLE = 'daily_jst_original_reads'


def begin_read(db, order, phase, note):
    if not identity.daily_read(order) or order.get('historical'):
        return
    db.execute('''CREATE TABLE IF NOT EXISTS daily_jst_original_reads(
        online TEXT PRIMARY KEY, gid TEXT NOT NULL, digest TEXT NOT NULL,
        phase TEXT NOT NULL, tries INTEGER NOT NULL, deadline REAL NOT NULL,
        next_at REAL NOT NULL, outcome TEXT NOT NULL, note TEXT NOT NULL)''')
    now = time.time()
    db.execute('''INSERT INTO daily_jst_original_reads VALUES(?,?,?,?,0,?,?,?,?)
        ON CONFLICT(online) DO UPDATE SET phase=excluded.phase,
        tries=CASE WHEN outcome='WAIT' THEN tries ELSE 0 END,
        deadline=CASE WHEN outcome='WAIT' THEN deadline ELSE excluded.deadline END,
        next_at=excluded.next_at,outcome=excluded.outcome,note=excluded.note
        WHERE gid=excluded.gid AND digest=excluded.digest AND
              (phase<>excluded.phase OR outcome<>'WAIT')''',
               (order['online'],order['gid'],order['digest'],phase,now+LIMIT_SECONDS,now+5,'WAIT',note))


def finish(db, order, outcome, note, *, phase=None):
    if not identity.daily_read(order) or not orders.exists(db,TABLE):
        return
    db.execute('''UPDATE daily_jst_original_reads SET outcome=?,note=?
        WHERE online=? AND gid=? AND digest=? AND outcome='WAIT' AND (? IS NULL OR phase=?)''',
               (outcome,note,order['online'],order['gid'],order['digest'],phase,phase))


def later(db, order, phase, note):
    if not identity.daily_read(order) or not orders.exists(db,TABLE):
        return
    row=db.execute('''SELECT tries,deadline FROM daily_jst_original_reads WHERE online=? AND
                    gid=? AND digest=? AND outcome='WAIT' AND phase=?''',
                   (order['online'],order['gid'],order['digest'],phase)).fetchone()
    if not row:
        return
    tries,deadline=row
    now=time.time()
    if tries>=len(DELAYS) or now+DELAYS[tries]>deadline:
        finish(db,order,'REVIEW',note+' · 本轮自动核对已结束，可从原单继续核对',phase=phase)
    else:
        db.execute('UPDATE daily_jst_original_reads SET next_at=?,note=? WHERE online=?',
                   (now+DELAYS[tries],note,order['online']))


def description(db, online):
    if not orders.exists(db,TABLE):
        return ''
    data=db.execute('SELECT phase,tries,next_at,outcome,note FROM daily_jst_original_reads WHERE online=?',
                    (online,)).fetchone()
    if not data:
        return ''
    phase,tries,due,outcome,note=data
    if outcome=='WAIT':
        label='查原单号' if phase=='lookup' else '读原单明细'
        return f'{note} · {label} {tries}/{len(DELAYS)} · 下次 {datetime.fromtimestamp(due):%H:%M:%S}'
    if outcome=='DONE' and tries:
        return f'已自动恢复（重查 {tries} 次） · {note}'
    return note if outcome=='REVIEW' else ''


def due(path):
    with closing(wr.read_connection(path,timeout=.1)) as db:
        if not orders.exists(db,TABLE):
            return [],None
        rows=db.execute("""SELECT online,next_at FROM daily_jst_original_reads
                          WHERE outcome='WAIT' ORDER BY next_at,online""").fetchall()
    now=time.time()
    return [online for online,at in rows if at<=now][:80],(rows[0][1] if rows else None)


def claim(path,online,cancel):
    import jst_order_store
    with transaction(path,cancel,operation='jst.continue.read') as db:
        row=db.execute('''SELECT gid,digest,phase,tries,deadline FROM daily_jst_original_reads
                        WHERE online=? AND outcome='WAIT' AND next_at<=?''',(online,time.time())).fetchone()
        if not row:
            return
        gid,digest,phase,tries,deadline=row
        order=orders.read(db,online)
        proof=(order or {}).get('proof') or {}
        if (not order or order.get('historical') or not identity.daily_read(order)
                or order['gid']!=gid or order['digest']!=digest
                or jst_order_store.active(db,order['payload']['head'])!=gid
                or order['stage'] not in orders.RELEASED or order['stage']=='CANCELLED'
                or proof.get('original_exception') or proof.get('import_not_sent')
                or (proof.get('import_receipt') or {}).get('fail_count')
                or (phase=='detail')!=bool(order['internal'])):
            db.execute("UPDATE daily_jst_original_reads SET outcome='ENDED',note='原单范围已变化，已退出' WHERE online=?",(online,))
            return
        if tries>=len(DELAYS) or time.time()>=deadline:
            finish(db,order,'REVIEW','即时核对已到上限，请继续核对原单')
            return
        # A crashed reader can be reclaimed. A second workbench cannot take
        # the same due slot. Only reads are possible through this entry.
        db.execute('UPDATE daily_jst_original_reads SET tries=tries+1,next_at=? WHERE online=?',
                   (time.time()+40,online))
        return order,phase,tries+1


def run(path, keys, owner, progress, cancel):
    import jst_auto_order as auto
    from jst_fulfillment import pull_order_payment
    from jst_order_session import grouped
    def read(browser,batch):
        done=[]
        for key in batch:
            checkpoint(cancel)
            claimed=claim(path,key,cancel)
            if not claimed:
                continue
            order,phase,attempt=claimed
            progress(f"{order['payload']['head']['number']} · 自动核对原单 {attempt}/{len(DELAYS)}")
            if phase=='detail':
                result=pull_order_payment(path,[key],browser,progress,cancel)[0]
            else:
                result=auto.process(path,[key],browser,'recover',progress,cancel,
                                    approved={key:order['sequence']},prepare_payment=pull_order_payment)[0]
            done.append(result)
        return done
    return grouped(path,keys,owner,read,progress,cancel,queued=True)


def install(host,runner):
    from PySide6.QtCore import QTimer
    timer=QTimer(runner)
    timer.setSingleShot(True)
    runner.immediate_timer=timer

    def tick():
        if runner.stopping or getattr(host,'closing',False) or getattr(host,'_data_location_preparing',False):
            timer.start(5000)
            return
        path=host.work_repository.path
        try:
            keys,at=due(path)
        except (OSError,ValueError,sqlite3.Error):
            timer.start(5000)
            return
        center=getattr(host,'production_tasks',None)
        if not keys or not center:
            timer.start(max(500,min(5000,int((at-time.time())*1000))) if at else 5000)
            return
        from catalog_session_ui import manager
        owner=manager(host).session
        if owner.scheduled_waiting:
            timer.start(1500)
            return
        def finished(item):
            runner.refresh_pending()
            # Home joins stage heads to a separate cache of platform identities.
            # Refresh that local projection as well after an unattended lookup.
            if console:=getattr(host,'home_console',None):
                console.read_metadata()
            if desk:=getattr(host,'fulfillment',None):
                desk.platform_changed()
            timer.start(500)
        item=center.submit(run,(path,keys,owner),'自动核对聚水潭原单',key=('daily-jst-reads',),
                           success=lambda rows:runner.status(f'本轮原单已复查 {len(rows)} 张，结果见原仓单'),
                           failed=lambda reason:runner.status('原任务已保留 · '+reason),finished=finished)
        if not item:
            timer.start(5000)
    timer.timeout.connect(tick)
    timer.start(1200)
