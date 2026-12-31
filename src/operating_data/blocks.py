"""Immutable, restartable month writes and transactional, bounded reads."""
from __future__ import annotations

from hashlib import sha256
import json
import zlib

from runtime_support import checkpoint
from .audit import digest,stable_bytes,token,ReviewRequired
from .projection import Projection
from .storage import json_text,now,require_room
from .workbook import Workbook,CODEC


BLOCK_ROWS=256
MAX_BLOCK=64*1024**2
FACTS='row_no,block,row_sha,disposition,sku,stock,sales,inbound'
BLOCK='sheet,block,first_row,last_row,nrows,ncells,business_sha,bytes'
SUMMARY='structure,structure_sha,business_sha,nrows,ncells'


def begin(center,loc,event,cid,cancel):
    with center.month_writer(loc,'month.start',cancel) as db:
        key=(cid,event.source_sha,CODEC,event.access.sha)
        row=db.execute('SELECT * FROM content WHERE id=?',(cid,)).fetchone()
        if not row:
            db.execute('''INSERT INTO content(id,source_sha,codec,access_sha,complete,created_at)
                          VALUES(?,?,?,?,0,?)''',(*key,now()))
            row=db.execute('SELECT * FROM content WHERE id=?',(cid,)).fetchone()
        if tuple(row[k] for k in ('id','source_sha','codec','access_sha'))!=key:
            raise ReviewRequired('分区内容的来源、权限或编码不一致')
        return dict(row)


def batches(rows,cancel):
    data=[]
    size=0
    for row in rows:
        checkpoint(cancel)
        raw=stable_bytes(row)
        if len(raw)>MAX_BLOCK-2:
            raise ReviewRequired('源行过长，请保留原件')
        if data and (size+len(raw)>8*1024**2 or len(data)>=BLOCK_ROWS):
            yield data
            data=[]
            size=0
        data.append((row,raw))
        size+=len(raw)+1
    if data:
        yield data


def prepare(part,sheet,block,projection):
    data=b'['+b','.join(raw for row,raw in part)+b']'
    compressed=zlib.compress(data,5)
    meta=(sheet,block,part[0][0][0],part[-1][0][0],len(part),sum(len(r[2]) for r,x in part),
          digest(data),len(data))
    facts=[(row[0],block,sha256(raw).digest(),*projection.record(row)) for row,raw in part]
    return meta,compressed,facts


def append(center,loc,seq,prepared,cancel):
    """Commit only already encoded blocks. The first block is its own restart point."""
    added=[]
    require_room(loc[0],sum(len(data)*3+len(facts)*512 for _,data,facts in prepared))
    with center.month_writer(loc,'month.block',cancel) as db:
        for meta,compressed,facts in prepared:
            checkpoint(cancel)
            row=db.execute(f"SELECT {BLOCK} FROM source_block WHERE content=? AND sheet=? AND block=?",
                           (seq,*meta[:2])).fetchone()
            if row and tuple(row)!=meta:
                raise ReviewRequired('中断片段与原内容不一致，请隔离核实')
            if not row:
                db.execute('INSERT INTO source_block VALUES(?,?,?,?,?,?,?,?,?,?)',(seq,*meta,compressed))
                db.executemany('INSERT INTO source_row VALUES(?,?,?,?,?,?,?,?,?,?)',
                               ((seq,meta[0],*f) for f in facts))
            added.append((meta,not row))
    return added


def groups(items):
    group=[]
    size=0
    for item in items:
        group.append(item)
        meta=item[0]
        size+=meta[-1]
        if meta[1]==0 or len(group)==4 or size>=4*1024**2:
            yield group
            group=[]
            size=0
    if group:
        yield group


def sheet_values(info,fields):
    return (info['index'],info['name'],info['state'],info['max_row'],info['max_col'],
            1 if fields['fields'] else None,json_text(info['merges']),json_text(info['columns']))


def payload_digest(db,seq,cancel):
    """Cover all compressed bytes AND the entire typed row index in key order.

    This digest is part of the structure sealed by the independent two-reader
    intake check. It is always recomputed in the current read transaction.
    File timestamps, cache hits and previously opened handles are not proof.
    """
    h=sha256(b'odc-payload-v1')
    blocks=db.execute('SELECT sheet,block,data FROM source_block WHERE content=? ORDER BY sheet,block',(seq,))
    for sheet,block,data in blocks:
        checkpoint(cancel)
        if not isinstance(data,bytes) or len(data)>MAX_BLOCK+1024**2:
            raise ReviewRequired('原分段类型或长度错误，请恢复原月库')
        h.update(stable_bytes([sheet,block,len(data)]))
        h.update(data)
    rows=db.execute("""SELECT sheet,row_no,block,typeof(row_sha),hex(row_sha),disposition,sku,stock,sales,inbound
                       FROM source_row WHERE content=? ORDER BY sheet,row_no""",(seq,))
    while part:=rows.fetchmany(256):
        checkpoint(cancel)
        try:
            h.update(stable_bytes([tuple(r) for r in part]))
        except (TypeError,ValueError) as exc:
            raise ReviewRequired('行投影类型有误，请核对原月库') from exc
    return h.hexdigest()


def write(center,loc,event,cid,path,probe,cancel):
    row=begin(center,loc,event,cid,cancel)
    if row['complete']:
        return row
    seq=row['seq']
    maps=[]
    chunks=[]
    from .activity import record
    from . import value_view
    view=None
    summary=None
    record('first_parse',root=center.root,ref=cid,size=event.size)
    with Workbook(path) as book:
        for s in book.sheets:
            n=s['index']
            proj=Projection(event.access,n,book.formats,book.epoch)
            builder=value_view.Builder(event,book)
            parts=enumerate(batches(builder.feed(book.rows(n)),cancel))
            for group in groups(prepare(part,n,b,proj) for b,part in parts):
                for meta,added in append(center,loc,seq,group,cancel):
                    chunks.append(meta)
                    probe('after_block' if added else 'resume_block',len(chunks))
            maps.append(proj.summary(s))
            if proj.active:
                view=builder.finish(n)
                if view:
                    from .store_head import project
                    summary=project(builder,event,s['name'],cancel)
        structure=dict(epoch=book.epoch,sheets=book.sheets,formats=book.formats,
                       issues=book.issues,protected=sorted(book.evidence),maps=maps,blocks=chunks)
    with center.month_reader(loc) as db:
        structure['payload_sha256_v1']=payload_digest(db,seq,cancel)
    if view is not None:
        structure[value_view.FEATURE]=view[0]
        if summary is not None:
            from .store_head import FEATURE
            structure[FEATURE]=summary
        require_room(loc[0],len(view[1])*3)
    text=json_text(structure)
    h=digest(text.encode('utf-8'))
    values=(text,h,token(CODEC,h,[v[6] for v in chunks]),sum(m[4] for m in chunks),sum(m[5] for m in chunks))
    sheets=[sheet_values(s,p) for s,p in zip(book.sheets,maps)]
    with center.month_writer(loc,'month.complete',cancel) as db:
        value_view.install(db,seq,view)
        db.executemany('INSERT INTO sheet VALUES(?,?,?,?,?,?,?,?,?)',((seq,*s) for s in sheets))
        db.executemany('INSERT INTO field VALUES(?,?,?,?,?,?)',
                       ((seq,p['sheet'],*f) for p in maps for f in p['fields']))
        if db.execute('''UPDATE content SET structure=?,structure_sha=?,business_sha=?,nrows=?,ncells=?,
                         complete=1 WHERE seq=? AND complete=0''',(*values,seq)).rowcount!=1:
            raise ReviewRequired('分区内容已变化，停止发布')
        row=db.execute('SELECT * FROM content WHERE seq=?',(seq,)).fetchone()
    probe('after_month',len(chunks))
    return dict(row)


def decode(block):
    size=block['bytes']
    if not 2<=size<=MAX_BLOCK:
        raise ReviewRequired('分段长度无效')
    try:
        codec=zlib.decompressobj()
        raw=codec.decompress(block['data'],size+1)
        if (not codec.eof or codec.unused_data or len(raw)!=size or digest(raw)!=block['business_sha']):
            raise ReviewRequired('分段摘要核对失败')
        return json.loads(raw)
    except (zlib.error,UnicodeError,json.JSONDecodeError) as exc:
        raise ReviewRequired('分区数据损坏，请恢复原版') from exc


class Reader:
    """Opened only inside a consistent month read transaction."""
    def __init__(self,db,access,cid,source_sha,expected):
        row=db.execute('SELECT * FROM content WHERE id=? AND complete=1',(cid,)).fetchone()
        if (not row or row['source_sha']!=source_sha or row['access_sha']!=access.sha or row['codec']!=CODEC
                or any(row[k]!=expected[k] for k in ('business_sha','structure_sha','nrows','ncells'))
                or digest(row['structure'].encode('utf-8'))!=row['structure_sha']):
            raise ReviewRequired("月库内容与版本的身份、结构或业务摘要不一致")
        self.db=db
        self.seq=row['seq']
        self.access=access
        s=self.structure=json.loads(row['structure'])
        self.epoch=s['epoch']
        self.formats=s['formats']
        self.sheets=s['sheets']
        actual=db.execute(f'SELECT {BLOCK} FROM source_block WHERE content=? ORDER BY sheet,block',(self.seq,))
        if ([list(m) for m in actual]!=s['blocks'] or len(s['maps'])!=len(s['sheets'])
                or token(CODEC,row['structure_sha'],[b[6] for b in s['blocks']])!=row['business_sha']
                or sum(b[4] for b in s['blocks'])!=row['nrows'] or sum(b[5] for b in s['blocks'])!=row['ncells']):
            raise ReviewRequired('分段计数或版本摘要不一致')
        self._check_index()

    def _check_index(self):
        query='SELECT * FROM sheet WHERE content=? ORDER BY n'
        if ([tuple(r)[1:] for r in self.db.execute(query,(self.seq,))]
                !=[sheet_values(s,p) for s,p in zip(self.sheets,self.structure['maps'])]):
            raise ReviewRequired('表结构索引待恢复')
        query='SELECT * FROM field WHERE content=? ORDER BY sheet,col'
        if ([list(r)[1:] for r in self.db.execute(query,(self.seq,))]
                !=[[p['sheet'],*f] for p in self.structure['maps'] for f in p['fields']]):
            raise ReviewRequired('列索引待恢复')

    def _parts(self,n,verify_projection,cancel):
        # One bounded, fully fetched block before any parsing or workbook I/O.
        # The captured manifest fixes every coordinate, digest and length.
        for meta in self.structure['blocks']:
            if meta[0]!=n:
                continue
            checkpoint(cancel)
            b=self.db.execute(f'SELECT {BLOCK},data FROM source_block WHERE content=? AND sheet=? AND block=?',
                              (self.seq,n,meta[1])).fetchone()
            if not b or list(b)[:-1]!=meta:
                raise ReviewRequired('原分段缺失或与已核实清单不同')
            facts=None
            if verify_projection:
                facts=iter(self.db.execute(f'''SELECT {FACTS} FROM source_row
                    WHERE content=? AND sheet=? AND row_no BETWEEN ? AND ? ORDER BY row_no''',
                    (self.seq,n,b['first_row'],b['last_row'])).fetchall())
            yield b,facts

    def rows(self,n,*,verify_projection=False,cancel=None):
        if not 1<=n<=len(self.sheets):
            raise ReviewRequired('所选工作表不属于本版本')
        if verify_projection:
            proj=Projection(self.access,n,self.formats,self.epoch)
        for b,facts in self._parts(n,verify_projection,cancel):
            rows=decode(b)
            if (len(rows)!=b['nrows'] or sum(len(r[2]) for r in rows)!=b['ncells']
                    or rows[0][0]!=b['first_row'] or rows[-1][0]!=b['last_row']):
                raise ReviewRequired('分段边界或坐标不一致')
            for row in rows:
                if verify_projection:
                    expected=(row[0],b['block'],sha256(stable_bytes(row)).digest(),*proj.record(row))
                    if tuple(next(facts,()))!=expected:
                        raise ReviewRequired(f'表 {n} 第 {row[0]} 行索引与内容不一致')
                yield row
            if verify_projection and next(facts,None):
                raise ReviewRequired('原分段有多余的源行索引')
        if verify_projection and proj.summary(self.sheets[n-1])!=self.structure['maps'][n-1]:
            raise ReviewRequired('源行与去向索引不一致')

    def sealed(self,cancel=None):
        expected=self.structure.get('payload_sha256_v1')
        if expected is None:
            return False
        if payload_digest(self.db,self.seq,cancel)!=expected:
            # Keep precise diagnostics for a damaged row or block. Even if
            # decoding still succeeds, a changed encoded stream is rejected.
            self._deep(cancel)
            raise ReviewRequired('月库分段内容摘要已改变，请按原业务编号复核')
        from .value_view import verify
        verify(self)
        return True

    def verify(self,cancel=None):
        if not self.sealed(cancel):
            self._deep(cancel)

    def _deep(self,cancel):
        for s in self.sheets:
            for _ in self.rows(s['index'],verify_projection=True,cancel=cancel):
                pass
        self.check_count()

    def check_count(self):
        n=self.db.execute('SELECT count(*) FROM source_row WHERE content=?',(self.seq,)).fetchone()[0]
        if n!=sum(b[4] for b in self.structure['blocks']):
            raise ReviewRequired('月库源行数不符')
