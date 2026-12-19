"""On-demand discovery, recovery and lazy fill from verified local journals.

Never scan a download tree, touch an original installation or synthesize an
observation from mtime. The catalog is also useful before enabling intake.
"""
from __future__ import annotations

from contextlib import closing,contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from runtime_support import Cancelled,checkpoint
from .audit import token,checked_file,file_digest,ReviewRequired
from .bridge import background,message
from .identity import Access,Event
from .receipts import ax_access,ax_event,jst_access,jst_event,jst_purpose
from .storage import now
from .workbook import CODEC,PARSER


@dataclass(frozen=True)
class Source:
    key: str
    access: Access | None
    event: Event | None
    path: Path | None
    sha: str
    state: str=''
    reason: str=''


def origins(root):
    from data_location import aliases_for,identity_path
    root=Path(root).absolute()
    locations=[root,identity_path(root)]
    for alias in aliases_for(root):
        locations.append(Path(alias['from'])/'settings')
    from .locations import metadata
    data=metadata(root)
    if data:
        locations.extend(Path(k) for k in data['origins'])
    return list(dict.fromkeys(locations))


def mapped(root,raw,*,aliases=None):
    """Translate, then validate. An old drive's continued existence is immaterial."""
    p=Path(raw)
    if not p.is_absolute() or '..' in p.parts or str(p).startswith('\\\\'):
        raise ReviewRequired('采集原路径无效或使用网络目录')
    base=Path(root).absolute()
    for previous in sorted(origins(base) if aliases is None else aliases,key=lambda x:-len(x.parts)):
        if p.is_relative_to(previous):
            q=base/p.relative_to(previous)
            if q.resolve()!=q or not q.is_relative_to(base):
                break
            return q
    raise ReviewRequired('原路径未登记或越过当前资料目录')


def _reader(path):
    db=sqlite3.connect(checked_file(path).as_uri()+'?mode=ro',uri=True,timeout=2)
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA trusted_schema=OFF')
    return db


def _ax(root,aliases):
    p=root/'aoxiang/jobs.sqlite3'
    if not p.exists():
        return
    with closing(_reader(p)) as db:
        if db.execute('SELECT version FROM ax_meta').fetchall()!=[(1,)]:
            raise ReviewRequired('翱象作业库格式需核实')
        for cid,cmd,ctx,rec in db.execute('SELECT id,command,context,record FROM ax_jobs ORDER BY rowid DESC'):
            if not rec:
                continue
            job=dict(id=cid,command=json.loads(cmd),context=json.loads(ctx),record=json.loads(rec))
            for i,item in enumerate(job['record']['items']):
                if item.get('state')!='SUCCEEDED':
                    continue
                key=token('ax',cid,str(i))
                access=v=path=None
                r=item.get('result') or {}
                try:
                    access=ax_access(job['command'],job['context'],item['warehouse_code'])
                    v=ax_event(job,i,origin='history')
                    path=mapped(root,r['file'],aliases=aliases)
                    base=root/'aoxiang/component-state/command-files'
                    target=base/cid/f'{i}-{v.source_sha}.xlsx'
                    if target.parent.parent!=base or path!=target:
                        raise ReviewRequired('原文件不在已核验任务项下')
                    yield Source(key,access,v,path,v.source_sha)
                except Exception as exc:
                    yield Source(key,access,None,None,r.get('sha256',''),'CONFLICT',message(exc))


def _scheduled_days(root):
    result={}
    with closing(_reader(root/'workbench.sqlite3')) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='scheduled_runs'").fetchone():
            fields={r[1] for r in db.execute('PRAGMA table_info(scheduled_runs)')}
            if {'id','day','payload'}<=fields:
                for rid,day,raw in db.execute('SELECT id,day,payload FROM scheduled_runs'):
                    for receipt in json.loads(raw).get('catalog_adoptions',{}).values():
                        if receipt.get('batch_id') and receipt.get('item_id'):
                            result[receipt['batch_id'],receipt['item_id']]=day
    return result


def _jst(root,aliases):
    p=root/'jst_catalog_sync/jobs.json'
    if not p.exists():
        return
    data=json.loads(checked_file(p).read_text('utf8'))
    marker=p.parent/'store.guard.json'
    if (data.get('schemaVersion')!=1 or not data.get('storeId') or
            json.loads(checked_file(marker).read_text('utf8')).get('storeId')!=data.get('storeId')):
        raise ReviewRequired('聚水潭原账本身份或版本不符')
    days=_scheduled_days(root)
    for bid,b in reversed(list(data['batches'].items())):
        for item in b['items']:
            r=item.get('receipt')
            if not r:
                continue
            key=token('jst',bid,item['id'])
            access=None
            try:
                if bid!=b['id'] or item.get('retirement'):
                    raise ReviewRequired('原仓任务已结束或标识不一致')
                access=jst_access(item['account'],jst_purpose(b))
                day=days.get((bid,item['id']))
                if b['purpose']=='scheduled_replenishment' and not day:
                    raise ReviewRequired('待核原定时任务业务日')
                v=jst_event(b,item,origin='history',day=day)
                path=mapped(root,r['source'],aliases=aliases)
                base=root/'jst_catalog_sync/downloads'
                folder=base/bid/item['id']
                if folder.parent.parent!=base or not path.is_relative_to(folder):
                    raise ReviewRequired('原文件不在已核验仓任务项下')
                yield Source(key,access,v,path,v.source_sha)
            except Exception as exc:
                state='PARTIAL' if not (item.get('native') or {}).get('completedAt') else 'CONFLICT'
                yield Source(key,access,None,None,r.get('source_sha256',''),state,message(exc))


def discover(root,progress=lambda _:None,cancel=None):
    root=Path(root).absolute()
    aliases=origins(root)
    rows=[]
    for name,reader in [('翱象',_ax),('聚水潭',_jst)]:
        progress('核对'+name+'本地采集回执')
        try:
            for source in reader(root,aliases):
                checkpoint(cancel)
                rows.append(source)
        except Cancelled:
            raise
        except Exception as exc:
            rows.append(Source(token(name),None,None,None,'','CONFLICT',name+'原采集账本待核。'+message(exc)))
    return rows


CHANGED='同一历史回执原始摘要变化，保留此前依据'


def receipt_status(item,saved,claim):
    """Keep a previously verified dataset readable without clearing a disputed reply."""
    if saved.get('original_sha') and saved['original_sha']!=item.sha:
        return 'CONFLICT',CHANGED
    if item.event and claim and claim!=item.event.fingerprint:
        return 'CONFLICT','同一采集号的身份信息不符，保留此前依据'
    return item.state or saved.get('state',''),item.reason or saved.get('reason','')


def _record(center,item,state,ds,reason):
    with center.writer('history') as db:
        row=db.execute('SELECT original_sha,state,dataset_id,reason FROM backfill WHERE key=?',(item.key,)).fetchone()
        if row and tuple(row)==(item.sha,state,ds,reason):
            return
        if row and row[0] and row[0]!=item.sha:
            if state!='CONFLICT':
                raise ReviewRequired(CHANGED)
            db.execute("""INSERT OR IGNORE INTO incident(event_id,code,fingerprint,created_at)
                        VALUES(?,?,?,?)""",(item.key,'HISTORY_CONFLICT',token(item.sha,CHANGED),now()))
            if row[1]!='CONFLICT' or row[3]!=CHANGED:
                db.execute("UPDATE backfill SET state='CONFLICT',reason=?,updated=? WHERE key=?",
                           (CHANGED,now(),item.key))
            return
        db.execute('''INSERT INTO backfill VALUES(?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                   original_sha=coalesce(nullif(backfill.original_sha,''),excluded.original_sha),
                   state=excluded.state,dataset_id=coalesce(excluded.dataset_id,backfill.dataset_id),
                   reason=excluded.reason,updated=excluded.updated''',(item.key,item.sha,state,ds,reason,now()))


@contextmanager
def archived_file(center,event,cancel=None):
    """Materialize only a matching original, never worksheet data rebuilt from a snapshot.

    Ownership comes from the verified job, not the old file name or file store.
    The transient extracted copy remains under this installation's staging area.
    """
    from tempfile import TemporaryDirectory
    from .storage import _regular,require_room
    tables=('source_files','jst_files') if event.access.platform=='jst' else ('source_files',)
    base=_regular(center.folder/'staging')
    original=event.source_sha
    with closing(_reader(center.root/'workbench.sqlite3')) as db:
        for table in tables:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'",(table,)).fetchone():
                continue
            r=db.execute('SELECT rowid,length(content) FROM '+table+' WHERE sha=?',(original,)).fetchone()
            if not r:
                continue
            if r[1]!=event.size:
                raise ReviewRequired('原单保存的文件长度与原采集回执不符，请恢复')
            require_room(center.index,event.size)
            base.mkdir(exist_ok=True)
            with TemporaryDirectory(prefix='read-',dir=base) as area:
                p=Path(area)/'原表.xlsx'
                with p.open('xb') as out,db.blobopen(table,'content',r[0],readonly=True) as source:
                    while data:=source.read(512*1024):
                        checkpoint(cancel)
                        out.write(data)
                db.close()  # do not hold even a read connection during full verification
                if file_digest(p)!=original:
                    raise ReviewRequired('订单库原始字节与原回执不符，请恢复')
                yield p,table
            return
    for name in ('stockout','warehouse_stockout'):
        path=center.root/'analysis'/name/'originals'/(original+'.xlsx')
        if path.exists():
            if checked_file(path).stat().st_size!=event.size or file_digest(path)!=original:
                raise ReviewRequired('分析库留存原件与回执不符，未替代')
            yield path,name
            return
    yield None,None


def resume(center,items,progress=lambda _:None,cancel=None,*,manual=False):
    """Original journal + exact item only. No new download, job, adoption or order."""
    result=[]
    for i,item in enumerate(items):
        checkpoint(cancel)
        if not manual and item.access and 'backfill' not in center.features(item.access):
            continue
        progress(f'核验采集依据 {i+1}/{len(items)}')
        ds=None
        v=item.event
        state,reason=item.state,item.reason
        try:
            if v and not state:
                k=v.dataset_id(CODEC,PARSER)
                with center.reader() as db:
                    saved=db.execute("SELECT original_sha FROM backfill WHERE key=?",(item.key,)).fetchone()
                    if saved and saved[0] and saved[0]!=item.sha:
                        raise ReviewRequired(CHANGED)
                    known=db.execute("SELECT state FROM dataset WHERE id=?",(k,)).fetchone()
                if known and known[0]=='READY':
                    ref=center.reference(v)
                    center.verify(ref,v.access,cancel=cancel)
                    state,ds='READY',ref['dataset']
                elif not item.path or not item.path.is_file():
                    if item.path and (item.path.exists() or item.path.is_symlink()):
                        raise ReviewRequired('原件位置有变，请核实路径')
                    with archived_file(center,v,cancel) as (path,area):
                        if not path:
                            state,reason='MISSING','原路径及已登记原件均缺失，请核对原任务'
                        else:
                            with background(v.size,cancel,progress):
                                ref=center.capture(v,path,cancel=cancel)
                            state,ds,reason='READY',ref['dataset'],'经原回执核实的留存原件 · '+area
                else:
                    with background(v.size,cancel,progress):
                        ref=center.capture(v,item.path,cancel=cancel)
                    state,ds='READY',ref['dataset']
            _record(center,item,state,ds,reason)
        except Cancelled:
            raise
        except Exception as exc:
            state,reason='CONFLICT',message(exc)
            try:
                _record(center,item,state,None,reason)
            except ReviewRequired:
                center.incident(item.key,'HISTORY_CONFLICT',token(item.sha,reason))
        result.append(dict(key=item.key,state=state,reason=reason,dataset=ds))
    return result
