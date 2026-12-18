"""Retention is independent from intake, business publication and backfill.

Only a newly completed, individually identified automatic download can be
enrolled. A policy is not disposal authority. Review the cohort against a
verified restoration and obtain a separate confirmation for each entry.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime,timedelta
import json
from pathlib import Path

from runtime_support import checkpoint
from .audit import ReviewRequired,checked_file,file_digest,token
from .catalog import _reader,discover
from .identity import READERS,Access,SHA
from .storage import json_text,now
from .store import Center,event_record


RULES="""CREATE TABLE IF NOT EXISTS retention_rule(
 id TEXT PRIMARY KEY, access_sha TEXT NOT NULL, shape TEXT NOT NULL, stamp TEXT NOT NULL,
 evidence TEXT NOT NULL, digest TEXT NOT NULL, policy_id INTEGER NOT NULL)"""
CHECKS=('完整核验','入口去依赖','原号恢复与跨月','回退不需要字节原件','平台组件不再读取','凭据与共享引用核清')
COLUMNS='platform=? AND account=? AND scope=? AND purpose=?'


def shape(center,ref,a):
    from .workbook import CODEC,PARSER
    with center.open(ref,a) as book:
        s=book.structure
        if s.get('protected') or s.get('issues') or not s['maps']:
            raise ReviewRequired('格式、公式、链接、签章或其他凭据要求保留原件')
        return token(CODEC,PARSER,[(v['name'],v['state'],v['max_col']) for v in book.sheets],
                     [p['fields'] for p in s['maps']],s['epoch'])


def _enabled(center,a):
    flags=center.features(a)
    if not (READERS[a.purpose]-{'shadow'}|{'retire','capture'})<=flags or 'shadow' in flags:
        raise ReviewRequired('退出开关未开、仍在双路核对或尚有使用入口未启用')
    with center.reader() as db:
        row=db.execute("SELECT id,enabled,changed_at FROM policy_log WHERE "+COLUMNS+
                       " AND feature='retire' ORDER BY id DESC LIMIT 1",a.key).fetchone()
    if not row or not row[1]:
        raise ReviewRequired('缺少该来源的原件退出开关记录')
    return row[0],row[2]


def allow_future(center,ref,*,actor,ticket,proof,checks,hold_days):
    """An operator-reviewed release for future captures only. Never retroactive."""
    a=Access(**ref['access'])
    policy,_=_enabled(center,a)
    if (not actor.strip() or not ticket.strip() or not SHA.fullmatch(proof) or
            set(checks)!=set(CHECKS) or type(hold_days) is not int or hold_days<0 or hold_days>36500):
        raise ReviewRequired('请核对业务授权、独立验收依据、全部退出条件和保留天数')
    spec=shape(center,ref,a)
    center.verify(ref,a,'history')
    stamp=now()
    evidence=json_text(dict(actor=actor,ticket=ticket,report_sha=proof,version=ref['dataset'],
                            checks=CHECKS,hold_days=hold_days))
    ident=token(center.owner,a.sha,spec,policy,stamp)
    with center.writer('retention.authorize') as db:
        db.execute(RULES)
        db.execute('INSERT INTO retention_rule VALUES(?,?,?,?,?,?,?)',
                   (ident,a.sha,spec,stamp,evidence,token(ident,evidence),policy))
        db.execute('INSERT INTO retention_log(id,action,reason,at) VALUES(?,?,?,?)',
                   (ident,'FUTURE','仅新采集，批准编号 '+ticket,stamp))
    return ident


def _rule(center,a,spec,event):
    policy,on=_enabled(center,a)
    with center.reader() as db:
        r=None
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='retention_rule'").fetchone():
            r=db.execute('''SELECT * FROM retention_rule WHERE access_sha=? AND shape=? AND policy_id=?
                         ORDER BY rowid DESC LIMIT 1''',(a.sha,spec,policy)).fetchone()
        src=db.execute('SELECT created_at FROM intake_event WHERE id=?',(event.id,)).fetchone()
    if (not r or r['id']!=token(center.owner,a.sha,spec,policy,r['stamp'])
            or r['digest']!=token(r['id'],r['evidence']) or not src):
        raise ReviewRequired('该来源和表结构尚未获准退出，原件受保护')
    start=max(datetime.fromisoformat(v) for v in (on,r['stamp']))
    if any(datetime.fromisoformat(v)<=start for v in (event.collected,event.observed,src[0])):
        raise ReviewRequired('历史或开关生效前采集的资料永久排除')
    return r['id'],json.loads(r['evidence'])['hold_days']


def _file(center,event,path):
    from .readers import check_ax_path
    from .warehouses import check_path
    if event.origin!='auto' or event.template!='current':
        raise ReviewRequired('仅允许新自动采集原表')
    p=checked_file((check_ax_path if event.access.platform=='ax' else check_path)(center,event,path))
    if p.suffix.lower()!='.xlsx' or len(p.name)>220 or p!=Path(path).absolute() or ':' in p.name:
        raise ReviewRequired('非受管标准新原件')
    stat=p.stat()
    if stat.st_size!=event.size or not stat.st_ino or file_digest(p)!=event.source_sha:
        raise ReviewRequired('暂存件或文件身份变化，已保护')
    key=token(stat.st_dev,stat.st_ino,stat.st_ctime_ns,stat.st_mtime_ns,stat.st_size)
    return p.relative_to(center.root).as_posix(),key


def enroll(center,event,path,ref):
    """A failure can only keep the original and the ordinary archive policy."""
    try:
        a=event.access
        if event.origin!='auto' or 'retire' not in center.features(a):
            return
        v,_=center.inspect_ref(ref,a,'history')
        if v!=event:
            raise ReviewRequired('原采集身份不符，保留原件')
        spec=shape(center,ref,a)
        rule,days=_rule(center,a,spec,v)
        name,key=_file(center,v,path)
        ident=token(center.owner,ref['dataset'],name,key)
        after=(datetime.fromisoformat(v.collected)+timedelta(days=days)).isoformat()
        stamp=now()
        approval=json_text(dict(rule=rule,after=after,shape=spec))
        with center.writer('retention.enroll') as db:
            if db.execute('SELECT 1 FROM retention WHERE dataset_id=? OR relpath=?',(ref['dataset'],name)).fetchone():
                return
            db.execute('INSERT INTO retention VALUES(?,?,?,?,?,?,?,?,?)',
                    (ident,ref['dataset'],name,key,v.source_sha,v.size,approval,'HELD',stamp))
            db.execute('INSERT INTO retention_log(id,action,reason,at) VALUES(?,?,?,?)',
                       (ident,'HELD','待核对原件退出清单',stamp))
    except Exception as exc:
        from .bridge import warn
        warn(exc,center=center,event=event)


def _registered(center,event,ref,path):
    spec=shape(center,ref,event.access)
    rule,days=_rule(center,event.access,spec,event)
    name,key=_file(center,event,path)
    ident=token(center.owner,ref['dataset'],name,key)
    with center.reader() as db:
        row=db.execute('SELECT * FROM retention WHERE id=?',(ident,)).fetchone()
        if not row or (row['dataset_id'],row['relpath'],row['file_key'],row['sha'],row['size'],row['status'])!=(
                ref['dataset'],name,key,event.source_sha,event.size,'HELD'):
            raise ReviewRequired('未登记的新暂存件、身份变化或已处理')
        basis=json.loads(row['approvals'])
        after=datetime.fromisoformat(event.collected)+timedelta(days=days)
        if basis!=dict(rule=rule,shape=spec,after=after.isoformat()):
            raise ReviewRequired('批准范围或期限变更，保留原件')
        if db.execute('SELECT 1 FROM incident WHERE event_id=?',(event.id,)).fetchone():
            raise ReviewRequired('采集存在异常记录，保留原件')
        if db.execute('SELECT count(*) FROM intake_event WHERE source_sha=?',(event.source_sha,)).fetchone()[0]!=1:
            raise ReviewRequired('其他采集共享内容，未核销依赖')
        if db.execute('SELECT 1 FROM backfill WHERE original_sha=?',(event.source_sha,)).fetchone():
            raise ReviewRequired('历史回补资料受保护')
    return dict(row),after


def skip_duplicate(center,event,ref,path):
    """Stop adding another binary only in an opted-in future cohort.
    This function never deletes bytes or modifies a business receipt.
    """
    if 'retire' not in center.features(event.access):
        return False
    try:
        _registered(center,event,ref,path)
        return True
    except (OSError,ValueError,KeyError):
        return False


def _journal(center,event,refs):
    folder=center.root
    if len([s for s in refs if s.sha==event.source_sha])!=1 or any(s.state and not s.access for s in refs):
        raise ReviewRequired('原任务清单不完整或存在共享引用')
    src=next((s for s in refs if s.key==event.id),None)
    if not src or not src.event or src.event.fingerprint!=event.fingerprint or src.state:
        raise ReviewRequired('未能核实本次平台回执和原采集路径')
    if event.access.platform=='ax':
        with closing(_reader(folder/'aoxiang/jobs.sqlite3')) as db:
            r=db.execute('SELECT state,record FROM ax_jobs WHERE id=?',(event.operation,)).fetchone()
            if (not r or r[0]!='SUCCEEDED' or
                    json.loads(r[1])['items'][int(event.item)]['result'].get('reused')):
                raise ReviewRequired('原任务在办、未成功或属于复用资料')
    else:
        batch=json.loads(checked_file(folder/'jst_catalog_sync/jobs.json').read_text('utf8'))['batches'][event.operation]
        if (batch['state']!='FILES_READY' or not batch.get('finishedAt')
                or not all(i['stage']=='APPLIED' and not i.get('error') for i in batch['items'])):
            raise ReviewRequired('原仓任务尚未完成，保留原件')
        with center.reader() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='catalog_check'").fetchone():
                raise ReviewRequired('缺少校验投影依据')
            if not db.execute('SELECT 1 FROM catalog_check WHERE dataset_id=?',(center.reference(event)['dataset'],)).fetchone():
                raise ReviewRequired('仓采用校验记录缺失')
    return src.path


def _holds(center,event,ds):
    # Frozen business holdings are conservative. Do not decide expiry from
    # an order age. New retention rules never rewrite old receipts or BLOBs.
    with center.reader() as db:
        rows=db.execute("""SELECT b.id,b.job,b.state,b.digest FROM binding b JOIN ref r ON b.id=r.binding_id
                           WHERE r.dataset_id=? ORDER BY b.id""",(ds,)).fetchall()
    for key,job,state,digest in rows:
        if state!='APPLIED' or not job.startswith('catalog:'):
            raise ReviewRequired('在办、已冻结或共享业务仍引用此件，暂不退出')
        from .publication import verify_receipt
        item=verify_receipt(center.root/'workbench.sqlite3',key)
        if item.digest!=digest or item.refs[0]['dataset']!=ds:
            raise ReviewRequired('仓档案引用状态有变化')
    with closing(_reader(center.root/'workbench.sqlite3')) as db:
        names={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for t in ('source_files','purchase_files','jst_files'):
            if t in names and db.execute('SELECT 1 FROM '+t+' WHERE sha=?',(event.source_sha,)).fetchone():
                raise ReviewRequired('订单库已有原件或凭据，永久排除')
    for k in ('stockout','warehouse_stockout'):
        area=center.root/'analysis'/k
        if (area/'originals'/(event.source_sha+'.xlsx')).exists():
            raise ReviewRequired('仍有分析原件依赖，暂不退出')
        p=area/(k+'.sqlite3')
        if p.exists():
            with closing(_reader(p)) as db:
                if (db.execute("SELECT 1 FROM sqlite_schema WHERE name='originals'").fetchone() and
                        db.execute('SELECT 1 FROM originals WHERE sha=?',(event.source_sha,)).fetchone()):
                    raise ReviewRequired('仍有共享分析引用，暂不退出')
    return token([list(r) for r in rows])


def _restored(center,base):
    from .recovery import _folder
    folder=_folder(base)
    marker=json.loads(checked_file(folder/'.restore-verified.json').read_text('utf8'))
    other=Center(folder/'settings')
    if (other.owner!=center.owner or other.root==center.root or other.root.is_relative_to(center.root)
            or center.root.is_relative_to(other.root) or marker.get('activated') is not False
            or not marker.get('id') or str(center.root) not in marker.get('origins',[])):
        raise ReviewRequired('必须选择当前资料的一致性独立恢复副本')
    return other,marker['id']


def _check(center,entry,source,copy,backup,cancel):
    with center.reader() as db:
        x=db.execute('''SELECT e.* FROM dataset d JOIN intake_event e ON d.event_id=e.id
                       WHERE d.id=? AND d.state='READY' ''',(entry['dataset_id'],)).fetchone()
    if not x:
        raise ReviewRequired('版本已不可采用')
    event=event_record(x)
    a=event.access
    ref=center.reference(event)
    path=_journal(center,event,source)
    row,after=_registered(center,event,ref,path)
    if entry!=row:
        raise ReviewRequired('路径、文件或批准记录已变化')
    if datetime.fromisoformat(now())<after:
        raise ReviewRequired('保留或回退窗口尚未结束')
    holds=_holds(center,event,entry['dataset_id'])
    center.verify(ref,a,'history',cancel=cancel)
    copy.verify(ref,a,'history',cancel=cancel)
    return dict(id=row['id'],dataset=row['dataset_id'],backup=backup,day=event.day,platform=a.platform,
                purpose=a.purpose,scope=a.scope,sha=event.source_sha,size=event.size,relpath=row['relpath'],
                stamp=token(row,holds,backup),key=row['file_key'])


def preview(root,restored,progress=lambda _:None,cancel=None):
    from application_reset import _exclusive,validate_root
    center=Center(validate_root(root))
    accepted,skipped=[],[]
    with _exclusive(center.root):
        copy,backup=_restored(center,restored)
        sources=discover(center.root,progress,cancel)
        with center.reader() as db:
            rows=[dict(r) for r in db.execute("SELECT * FROM retention WHERE status='HELD' ORDER BY updated")]
            total=db.execute('SELECT count(*) FROM dataset').fetchone()[0]
        for i,row in enumerate(rows,1):
            checkpoint(cancel)
            progress(f'逐件核对保留原因及独立恢复副本 {i}/{len(rows)}')
            try:
                accepted.append(_check(center,row,sources,copy,backup,cancel))
            except (OSError,ValueError,KeyError) as exc:
                skipped.append(dict(id=row['id'],reason=str(exc) if isinstance(exc,ReviewRequired) else '文件或引用异常'))
        with center.writer('retention.preview',cancel) as db:
            stamp=now()
            db.executemany('INSERT INTO retention_log(id,action,reason,at) VALUES(?,?,?,?)',
                    [(x['id'],'PREVIEW',x['stamp'],stamp) for x in accepted]+
                    [(x['id'],'SKIP',x['reason'],stamp) for x in skipped])
    return dict(items=accepted,protected=skipped,not_in_scope=total-len(rows))


def _log(center,key,expected,state,reason):
    with center.writer('retention.record') as db:
        stamp=now()
        if db.execute('UPDATE retention SET status=?,updated=? WHERE id=? AND status=?',
                      (state,stamp,key,expected)).rowcount!=1:
            raise ReviewRequired('清单状态有变化，请按原编号核对')
        db.execute('INSERT INTO retention_log(id,action,reason,at) VALUES(?,?,?,?)',
                   (key,state,reason,stamp))


def release(root,restored,item,confirmation,actor,authority,progress=lambda _:None,cancel=None):
    """One explicit, fresh confirmation per reviewed item. No wildcard API."""
    from application_reset import _exclusive,validate_root
    from .retention_windows import dispose
    center=Center(validate_root(root))
    if confirmation!=item['id'] or not actor.strip() or not authority.strip():
        raise ReviewRequired('须逐项输入清单编号和本次处置授权')
    with _exclusive(center.root):
        checkpoint(cancel)
        key=item['id']
        with center.reader() as db:
            r=db.execute("SELECT * FROM retention WHERE id=? AND status='HELD'",(key,)).fetchone()
            last=db.execute('SELECT action,reason FROM retention_log WHERE id=? ORDER BY seq DESC LIMIT 1',
                            (key,)).fetchone()
        if not r or not last or tuple(last)!=('PREVIEW',item['stamp']):
            raise ReviewRequired('请先按原编号核对当前状态，未重复处理')
        try:
            copy,backup=_restored(center,restored)
            current=_check(center,dict(r),discover(center.root,progress,cancel),copy,backup,cancel)
            if current!=item:
                raise ReviewRequired('原预览已过期，未处理')
            checkpoint(cancel)
        except Exception:
            _log(center,key,'HELD','HELD','执行前复核未通过，保留原件')
            raise
        _log(center,key,'HELD','RELEASING',json_text([actor,authority,item['stamp'],backup]))
        try:
            dispose(center.root/item['relpath'],item['key'],item['sha'])
        except Exception:
            # A crash or a failure after this boundary is never replayed.
            _log(center,key,'RELEASING','REVIEW','未确认处置结果，按原编号核实，不重试')
            raise
        _log(center,key,'RELEASING','RELEASED','原受管暂存件已退出，恢复批次 '+backup)
        return key
