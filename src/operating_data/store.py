"""Event registration, checkpointed capture, publication and exact-version access.

Never dispatch a remote action here. A completed local file with its ORIGINAL
receipt is the only input. Callers own the decision to use a legacy path.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import json

from catalog_write_lock import lock_file
from .audit import checked_file,file_digest,token,ReviewRequired
from .identity import Access,Event
from .storage import Storage,now,require_room,json_text
from .workbook import CODEC,PARSER,values
from . import blocks
from .projection import validate
from .activity import record as activity


# A failed read is a hint to recheck that exact content on a subsequent
# list refresh. It can never serve as evidence of a successful read.
_suspect=set()


def event_record(row):
    data=json.loads(row['detail'])
    event=Event(access=Access(**data.pop('access')),**data)
    if (event.id!=row['id'] or event.fingerprint!=row['identity_sha'] or
            event.access!=Access.from_row(row) or event.operation!=row['operation_id'] or
            any(getattr(event,k)!=row[k] for k in ('day','item','observed','collected','task','source_sha','size','origin'))):
        raise ReviewRequired('原始采集身份与索引不符')
    return event


def proof(event,dataset):
    return token(event.fingerprint,*[dataset[k] for k in
                 ('id','month','content_id','codec','parser','structure_sha','business_sha','nrows','ncells','detail')])


def content_id(event):
    return token(event.access.sha,event.month,event.source_sha,CODEC,PARSER)


def _check_source(path,event):
    path=checked_file(path)
    if path.stat().st_size!=event.size or file_digest(path)!=event.source_sha:
        raise ReviewRequired('取回文件与原始回执的长度或摘要不一致，不能重新派发')
    return path


def _independent(reader,path,cancel,*,check_seal=True):
    from .reference import Reference,compare_rows
    from .value_view import compare
    with Reference(path) as ref:
        if ref.epoch!=reader.epoch or ref.formats!=reader.formats or len(ref.sheets)!=len(reader.sheets):
            raise ReviewRequired('独立复核发现日期系统、格式或表数差异')
        for s in ref.sheets:
            n=s['index']
            original=compare(reader,n,ref.rows(n),cancel)
            report=compare_rows(n,original,reader.rows(n,verify_projection=True,cancel=cancel),max_errors=1)
            if report['differences']:
                d=report['differences'][0]
                raise ReviewRequired(f"独立核对发现表 {n} 行 {d['row']} 列 {d['column']} {d['reason']}")
            if s!=reader.sheets[n-1]:
                raise ReviewRequired(f'独立核对发现表 {n} 结构不一致')
        if check_seal:
            reader.check_count()
            reader.sealed(cancel)


class Center(Storage):
    def register(self,event,*,supersedes=None):
        """Idempotent by original command and result item, never by digest."""
        ds=event.dataset_id(CODEC,PARSER)
        cid=content_id(event)
        conflict=False
        with self.writer('event') as db:
            src=db.execute('SELECT * FROM intake_event WHERE id=?',(event.id,)).fetchone()
            if src and event_record(src).fingerprint!=event.fingerprint:
                db.execute('''INSERT OR IGNORE INTO incident(event_id,code,fingerprint,created_at)
                            VALUES(?,?,?,?)''',(event.id,'CONFLICT',event.fingerprint,now()))
                conflict=True
            elif not src:
                a=event.access
                db.execute('INSERT INTO intake_event VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (event.id,a.platform,event.operation,event.item,a.purpose,a.account,a.scope,event.day,
                            event.observed,event.collected,event.task,event.source_sha,event.size,event.origin,
                            event.fingerprint,json_text(asdict(event)),now()))
        if conflict:
            raise ReviewRequired('原任务项收到矛盾回执，原版本保留，冲突已隔离')
        loc=self.locate(event.month,provision=True)
        with self.writer('reserve') as db:
            row=db.execute('SELECT * FROM dataset WHERE id=?',(ds,)).fetchone()
            if not row:
                if supersedes and not db.execute('SELECT 1 FROM dataset WHERE id=? AND event_id=?',
                                                 (supersedes,event.id)).fetchone():
                    raise ReviewRequired('须指向同一事件的既有解释版本')
                db.execute('''INSERT INTO dataset(id,event_id,month,content_id,codec,parser,supersedes,state,created_at)
                            VALUES(?,?,?,?,?,?,?,'WAITING',?)''',(ds,event.id,event.month,cid,CODEC,PARSER,supersedes,now()))
                db.execute("INSERT INTO operation VALUES(?,?,'WAITING',0,?,NULL,NULL)",(ds,ds,now()))
            elif (row['event_id']!=event.id or row['content_id']!=cid or row['month']!=event.month
                    or supersedes and supersedes!=row['supersedes']):
                raise ReviewRequired('登记的版本身份不符')
        return ds,loc,cid

    def _step(self,ds,state,last=None,*,reason=None):
        with self.writer('checkpoint') as db:
            if db.execute('''UPDATE dataset SET state=? WHERE id=? AND state IN ('WAITING','WRITING','CHECKING')''',
                          (state,ds)).rowcount:
                if db.execute('''UPDATE operation SET step=?,last_block=MAX(last_block,coalesce(?,0)),
                           updated=?,reason=? WHERE id=?''',(state,last,now(),reason,ds)).rowcount!=1:
                    raise ReviewRequired('版本缺少原作业检查点')

    def _publish(self,event,ds,content,structure,issues):
        stamp=now()
        state='REVIEW' if issues else 'READY'
        detail=json_text(dict(template=event.template,issues=issues,protected=structure['protected'],sheets=len(structure['sheets']),
                              independent=True,source_rows=sum(p['rows'] for p in structure['maps'])))
        data={k:content[k] for k in ('structure_sha','business_sha','nrows','ncells')}
        with self.writer('publish') as db:
            row=db.execute('SELECT * FROM dataset WHERE id=?',(ds,)).fetchone()
            stored=event_record(db.execute('SELECT * FROM intake_event WHERE id=?',(event.id,)).fetchone())
            if (not row or row['state']!='CHECKING' or stored.fingerprint!=event.fingerprint or
                    row['content_id']!=content['id'] or row['event_id']!=event.id):
                raise ReviewRequired('发布前采集身份或修订变化')
            seal=proof(stored,dict(row,**data,detail=detail))
            db.execute('''UPDATE dataset SET state=?,business_sha=?,structure_sha=?,nrows=?,ncells=?,
                         detail=?,proof_sha=?,verified_at=? WHERE id=?''',
                       (state,content['business_sha'],content['structure_sha'],content['nrows'],content['ncells'],
                        detail,seal,stamp,ds))
            if db.execute('''UPDATE operation SET step=?,updated=?,reason=?,proof=? WHERE id=? AND step='CHECKING' ''',
                          (state,stamp,'、'.join(issues) or None,seal,ds)).rowcount!=1:
                raise ReviewRequired('入库恢复记录不完整')
        activity('publish' if not issues else 'quarantine',root=self.root,ref=ds,rows=content['nrows'])
        if issues:
            raise ReviewRequired('已保留原始内容，暂不可采用。'+'、'.join(issues[:3]))

    def capture(self,event,path,*,cancel=None,probe=lambda stage,n:None,supersedes=None):
        ds,loc,cid=self.register(event,supersedes=supersedes)
        with lock_file(self.folder/('intake-'+cid[:4]+'.lock'),cancel,timeout=30):
            with self.reader() as db:
                current=db.execute('SELECT state,detail FROM dataset WHERE id=?',(ds,)).fetchone()
            if current['state']=='READY':
                return self.reference(event)
            if current['state'] in ('REVIEW','DAMAGED'):
                raise ReviewRequired('该采集已隔离，请先处理原作业的核对项')
            try:
                path=_check_source(path,event)
                require_room(loc[0],event.size*2)
                self._step(ds,'WRITING')
                def observed(stage,n):
                    if stage=='after_block' and (n==1 or n%16==0):
                        self._step(ds,'WRITING',n)
                    probe(stage,n)
                content=blocks.write(self,loc,event,cid,path,observed,cancel)
                self._step(ds,'CHECKING',len(json.loads(content['structure'])['blocks']))
                with self.month_reader(loc) as db:
                    reader=blocks.Reader(db,event.access,cid,event.source_sha,content)
                    # Reading OOXML may take seconds. Do not leave a read lock
                    # on the month across parsing. Each block is checked against
                    # the frozen digest. Reopen and cover every byte, row and
                    # index together in a new read transaction before publication.
                    db.rollback()
                    activity('validation_parse',root=self.root,ref=ds,size=event.size)
                    _independent(reader,path,cancel,check_seal=False)
                    db.execute('BEGIN')
                    verified=blocks.Reader(db,event.access,cid,event.source_sha,content)
                    verified.check_count()
                    verified.verify(cancel)
                    structure=verified.structure
                _check_source(path,event)
                self._publish(event,ds,content,structure,validate(event,structure))
            except Exception as exc:
                # No decision about a platform retry. If publication already
                # committed, this update is a no-op and the same ID resolves it.
                try:
                    self._step(ds,'WAITING',reason=(str(exc)[:300] if isinstance(exc,ReviewRequired)
                                                    else type(exc).__name__))
                except Exception:
                    pass
                raise
            probe('after_publish',content['nrows'])
            ref=self.reference(event)
            if event.origin=='auto':
                from .retention import enroll
                enroll(self,event,path,ref)
            return ref

    def _resolve(self,ds,access,use,*,review=False):
        with self.reader() as db:
            return self.resolve_on(db,ds,access,use,review=review)

    def resolve_on(self,db,ds,access,use,*,review=False):
        """Same checks for a single reference and a complete list snapshot."""
        access.authorize(use)
        d=db.execute('SELECT * FROM dataset WHERE id=?',(ds,)).fetchone()
        if not d or d['state']!='READY' and not (review and d['state']=='REVIEW' and use=='history'):
            raise ReviewRequired('所选版本缺失、未完成或待核，不能改用别的版本')
        src=db.execute('SELECT * FROM intake_event WHERE id=?',(d['event_id'],)).fetchone()
        op=db.execute('SELECT * FROM operation WHERE id=?',(ds,)).fetchone()
        if not src or not op:
            raise ReviewRequired('找不到原始采集或核验记录')
        event=event_record(src)
        if event.template=='legacy_catalog' and use not in ('history','shadow','stockout'):
            raise ReviewRequired('历史普通档案仅供追溯及原分析，不可替代本轮刷新')
        if (access!=event.access or ds!=event.dataset_id(CODEC,PARSER) or d['codec']!=CODEC or d['parser']!=PARSER
                or d['month']!=event.month or d['content_id']!=content_id(event)
                or proof(event,d)!=d['proof_sha'] or op['proof']!=d['proof_sha']
                or op['dataset_id']!=ds or op['step']!=d['state']):
            raise ReviewRequired('所选版本的账号、范围、格式或核验摘要有误')
        return event,dict(d)

    def _ref(self,event,data):
        return dict(owner=self.owner,dataset=data['id'],event=event.id,proof=data['proof_sha'],
                    source_sha=event.source_sha,access=asdict(event.access),day=event.day)

    def reference(self,event,use='history'):
        stored,d=self._resolve(event.dataset_id(CODEC,PARSER),event.access,use)
        if stored.fingerprint!=event.fingerprint:
            raise ReviewRequired('本次请求与原记录不符')
        return self._ref(stored,d)

    def by_id(self,ds,access,use='history',*,review=False):
        return self._ref(*self._resolve(ds,access,use,review=review))

    def inspect_ref(self,ref,access,use,*,review=False):
        event,d=self._resolve(ref['dataset'],access,use,review=review)
        if ref!=self._ref(event,d):
            raise ReviewRequired('版本凭据有误或资料目录已更换')
        return event,d

    @contextmanager
    def open(self,ref,access,use='history',*,review=False):
        event,d=self.inspect_ref(ref,access,use,review=review)
        key=(self.owner,event.month,d['content_id'])
        try:
            loc=self.locate(event.month)
            with self.month_reader(loc) as db:
                yield blocks.Reader(db,access,d['content_id'],event.source_sha,d)
        except ReviewRequired as exc:
            _suspect.add(key)
            raise ReviewRequired(f'{event.access.scope} · {event.month} 分区 · 版本 {ref["dataset"][:10]} · {exc}') from exc

    def recheck_failed(self,ref,event,data,use,cancel):
        key=(self.owner,event.month,data['content_id'])
        if key in _suspect:
            self.verify(ref,event.access,use,cancel=cancel)
            _suspect.discard(key)

    def verify(self,ref,access,use='history',*,cancel=None):
        with self.open(ref,access,use) as book:
            book.verify(cancel)
            return dict(sheets=len(book.sheets),rows=sum(b[4] for b in book.structure['blocks']),
                        cells=sum(b[5] for b in book.structure['blocks']))

    def read_table(self,ref,access,use,required,*,alternate=None,include=None,cancel=None,shadow=False,verified=None):
        import input_adapter
        with self.open(ref,access,use) as book:
            p=next(m for m in book.structure['maps'] if m['active'])
            n=p['sheet']
            sheet=book.sheets[n-1]['name']
            sealed=book.sealed(cancel)
            if not sealed:
                for sheet_info in book.sheets:
                    if sheet_info['index']!=n:
                        for _ in book.rows(sheet_info['index'],verify_projection=True,cancel=cancel):
                            pass
            from .value_view import read
            it=read(book,n,cancel) if sealed else None
            if it is None:
                it=values(book.rows(n,verify_projection=not sealed,cancel=cancel),book.formats,book.epoch)
            else:
                activity('projection_read',root=self.root,ref=ref['dataset'],use=use)
            header=next(it)
            heads={str(x).strip() for x in header if x is not None}
            fields=alternate if alternate and set(alternate)<=heads else required
            rows,info=input_adapter.read_table(None,sheet,fields,_cells=(header,it),include=include)
            book.check_count()
            if verified is not None and use=='daily' and not shadow:
                # Same read transaction as the full stream and row checks.
                verified['payload']=(book.structure['payload_sha256_v1'] if sealed else
                                     blocks.payload_digest(book.db,book.seq,cancel))
            if alternate is not None:
                info['alternate']=fields is alternate
            activity('shadow_read' if shadow or use=='shadow' else 'formal_read',root=self.root,
                     ref=ref['dataset'],use=use,rows=len(rows),size=sum(v[7] for v in book.structure['blocks']))
            return sheet,heads,rows,info

    def history(self,access,day=None,*,limit=200,all_states=False):
        access.authorize('history')
        with self.reader() as db:
            rows=db.execute('''SELECT d.*,e.platform,e.account,e.scope,e.purpose,e.task,e.day,e.observed,
                e.collected,e.source_sha,e.size,e.origin,e.operation_id,e.item FROM dataset d
                JOIN intake_event e ON e.id=d.event_id WHERE e.platform=? AND e.account=? AND e.scope=? AND e.purpose=?
                AND (? IS NULL OR e.day=?) AND (? OR d.state='READY')
                ORDER BY e.day DESC,julianday(e.observed) DESC,e.created_at DESC,d.id LIMIT ?''',
                (*access.key,day,day,int(all_states),limit))
            return [dict(r) for r in rows]
