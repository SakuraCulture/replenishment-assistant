"""Local transactional daily records and immutable full parameter presets."""
from io_stages import timed
import copy,sqlite3,uuid
from work_admission import shared
from contextlib import closing
from datetime import datetime,date,timedelta,timezone
from pathlib import Path
import parameter_schema as schema
import storage_chunks as chunks
from version_info import MODEL_VERSION
from io_stages import stage,digest as digest_bytes
from snapshot_json import decode_object, dumps, encode_default, loads
from draft_spool import result_source
from scheduled_snapshots import fields_for

def now():return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')
def today():return now()[:10]
class Conflict(ValueError):pass

def summary(payload):
    states=payload.get('states',{});results=result_source(payload.get('results',{}));ready=[s for s,st in states.items() if st['state']=='已完成']
    ready_results=[]
    for s in ready:
        fields=fields_for(results,s)
        if not fields:raise ValueError('已完成门店缺少结果：'+s)
        ready_results.append(fields['summary']['amount'])
    if ready and payload.get('input_dirty'):raise ValueError('输入已变化，不能把旧结果保存为已完成')
    if any(st['state'] in {'计算中','排队中'} for st in states.values()):raise ValueError('请等待任务结束后保存')
    return {'stores':{s:{'name':st['name'],'state':st['state']} for s,st in states.items()},'completed':len(ready),'amount':round(sum(ready_results),2) if ready else None,'model_version':payload['model_version'],'input_dirty':payload.get('input_dirty',True),'phase':'全部完成' if states and len(ready)==len(states) else '部分完成' if ready else '准备中 / 需重算'}

def read_connection(path, *, timeout=5):
    """Open an existing business database without allowing initialization."""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    return sqlite3.connect(uri, uri=True, timeout=timeout)


class Repository:
    def __init__(self,folder):
        self.path=Path(folder)/'workbench.sqlite3';self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(self.connect()) as db,db:
            db.executescript('CREATE TABLE IF NOT EXISTS jobs(day TEXT PRIMARY KEY, revision TEXT NOT NULL, digest TEXT NOT NULL, saved TEXT NOT NULL, summary TEXT NOT NULL, payload BLOB NOT NULL); CREATE TABLE IF NOT EXISTS presets(id TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL, config TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id,version)); CREATE TABLE IF NOT EXISTS stores(code TEXT PRIMARY KEY,data TEXT NOT NULL);')
    @classmethod
    def open_existing(cls,path,*,read_only=False):
        repo=cls.__new__(cls);repo.path=Path(path).resolve();repo._mode='ro' if read_only else 'rw'
        return repo
    def connect(self):
        mode=getattr(self,'_mode',None)
        if mode=='ro':return sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True)
        db=(sqlite3.connect(self.path.as_uri()+'?mode=rw',uri=True,timeout=10) if mode=='rw'
            else sqlite3.connect(self.path,timeout=10))
        db.execute('PRAGMA synchronous=FULL');return db
    def writer(self, *, timeout=10):
        if getattr(self,'_mode',None)=='ro':
            raise sqlite3.OperationalError('资料库以只读方式打开，无法保存')
        from workbench_writer import connect
        return connect(self.path,timeout=timeout)
    def presets(self,all_versions=True,*,include_archived=False):
        builtin={'id':'standard','version':1,'name':'标准补货','config':schema.standard(),'builtin':True}
        with closing(self.connect()) as db:rows=db.execute('SELECT id,version,name,config,archived FROM presets '+('' if include_archived else 'WHERE archived=0 ')+'ORDER BY name,version DESC').fetchall()
        return [builtin]+[{'id':i,'version':v,'name':n,'config':loads(c),'builtin':False,**({'archived':bool(a)} if include_archived else {})} for i,v,n,c,a in rows]
    def save_preset(self,name,config,preset_id=None):
        from parameter_presets import save
        return save(self,name,config,preset_id)
    def archive_preset(self,pid,version):
        if pid=='standard':raise ValueError('标准方案不可归档')
        from parameter_presets import read,references
        with closing(self.writer()) as db,db:
            db.execute('BEGIN IMMEDIATE');stores,plans=references(read(db),pid)
            if stores or plans:raise ValueError('预案仍被使用，请在参数预案管理中选择替换预案后删除')
            db.execute('UPDATE presets SET archived=1 WHERE id=? AND version=?',(pid,version))
    def stores(self):
        from store_defaults import decode
        with closing(self.connect()) as db:return {k:decode(loads(v)) for k,v in db.execute('SELECT code,data FROM stores')}
    def removed_store_config_codes(self):
        """Do not resurrect explicitly deleted settings from legacy JSON caches.

        Use the existing deletion audit, not another configuration/recycle-bin
        record. Explicitly re-saved store records always take precedence.
        """
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_history'").fetchone():return set()
            return {s for raw, in db.execute('SELECT after_data FROM settings_history WHERE action=?',('删除整条门店配置',)) for s,v in loads(raw).items() if v is None}
    def restore_preset(self,pid,version):
        with closing(self.writer()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('UPDATE presets SET archived=0 WHERE id=? AND version=?',(pid,version)).rowcount!=1:raise ValueError('方案已不存在，请刷新')
    def save_stores(self,values,*,expected=None,action='保存门店默认'):
        from settings_history import record
        from parameter_presets import detach_if_changed
        from store_defaults import decode,encode
        values={s:detach_if_changed(r) for s,r in values.items()}
        for val in values.values():
            if val is not None:schema.validate(val['preset']['config'])
        with closing(self.writer()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            before={}
            for code in values:
                row=db.execute('SELECT data FROM stores WHERE code=?',(code,)).fetchone()
                before[code]=decode(loads(row[0])) if row else None
            if expected is not None:
                for code,old in expected.items():
                    row=db.execute('SELECT data FROM stores WHERE code=?',(code,)).fetchone()
                    if (decode(loads(row[0])) if row else None)!=old:raise Conflict('门店默认在核对后变化，请刷新后重新核对：'+code)
            for key,val in values.items():
                if val is not None and (binding:=val['preset'].get('default_binding')):
                    # Restoring an old defaults snapshot must not revive a live
                    # reference to a deleted or superseded preset version.
                    current=(1,) if binding['id']=='standard' else db.execute('SELECT version FROM presets WHERE id=? AND archived=0 ORDER BY version DESC LIMIT 1',(binding['id'],)).fetchone()
                    if not current or current[0]!=binding['version']:val['preset'].pop('default_binding',None)
                if val is None:db.execute('DELETE FROM stores WHERE code=?',(key,))
                else:db.execute('INSERT INTO stores VALUES(?,?) ON CONFLICT(code) DO UPDATE SET data=excluded.data',(key,dumps(encode(val))))
            return record(db,before,values,action)
    def list_jobs(self):
        with closing(self.connect()) as db:return [{'day':d,'revision':r,'digest':h,'saved':t,'summary':loads(s)} for d,r,h,t,s in db.execute('SELECT day,revision,digest,saved,summary FROM jobs ORDER BY day DESC')]
    def get_job(self,day,*,paths=None,progress=lambda _:None,bounded=False):
        with closing(self.connect()) as db:
            row=db.execute('SELECT revision,digest,saved,summary,payload FROM jobs WHERE day=?',(day,)).fetchone()
            if not row:return None
            payload=chunks.load(row[4],db,expected=row[1],paths=paths,progress=progress,bounded=bounded,day_view=self.path)
        return {'day':day,'revision':row[0],'digest':row[1],'saved':row[2],'summary':loads(row[3]),'payload':payload}
    def known_chunks(self):
        with closing(self.connect()) as db:return chunks.known(db)
    def review_job(self,day,progress=lambda _:None):
        paths=[('store_presets',),('store_ui',),('loaded','hashes'),('catalogs','*','revision'),('profile','revision')]
        record=self.get_job(day,paths=paths,progress=progress)
        if record is None:return None
        parts=record['payload'];record['payload']={'store_presets':parts.get(('store_presets',),{}),'store_ui':parts.get(('store_ui',),{}),'loaded':{'hashes':parts.get(('loaded','hashes'),{})},'catalogs':{k:{'revision':v} for k,v in parts.get(('catalogs','*','revision'),{}).items()},'profile':{'revision':parts.get(('profile','revision'))}}
        return record

    def save_job(self,day,payload,expected_revision=None):
        return self._save_prepared(day,prepare_job(day,payload,known=self.known_chunks()),expected_revision)

    def _save_prepared(self,day,prepared,expected_revision=None,progress=lambda _:None):
        # Internal session-only immutable encoded snapshot; never reused across calls.
        info,raw,digest=prepared;stamp=now()
        info=dict(info)
        from operating_data.publication import draft
        adoption=draft(self.path,day,info.pop('_operating',None),digest,expected_revision,progress)
        adoption.remember(info)
        chunks.backup_before_write(self.path,progress)
        with shared.payload(raw.size),stage('提交每日作业（提交期间不可取消）',progress),closing(self.writer()) as db,db:
            db.execute('BEGIN IMMEDIATE');old=db.execute('SELECT revision,digest,saved FROM jobs WHERE day=?',(day,)).fetchone()
            import deletion_barrier
            info=dict(info);guard=info.pop('_deletion_guard',None)
            if guard is None:raise Conflict('保存快照缺少删除失效校验依据，请重新准备')
            deletion_barrier.validate(db,guard)
            if old and expected_revision!=old[0]:raise Conflict('该日期已有记录或已被另一窗口更新，请重新查看差异并确认覆盖')
            if not old and expected_revision is not None:raise Conflict('原记录已发生变化，请重新保存')
            if old and digest==old[1]:return {'revision':old[0],'saved':old[2],'digest':digest}
            blob=chunks.put(db,raw)
            revision=uuid.uuid4().hex
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET revision=excluded.revision,digest=excluded.digest,saved=excluded.saved,summary=excluded.summary,payload=excluded.payload',(day,revision,digest,stamp,dumps(info),blob))
            adoption.attach(db)
        adoption.acknowledge()
        return {'revision':revision,'saved':stamp,'digest':digest}


@timed
def prepare_job(day,payload,progress=lambda _:None,*,known=(),store=None,receipt_db=None):
        if date.fromisoformat(day).isoformat()!=day:raise ValueError('日期须为YYYY-MM-DD')
        if payload.get('schema')!=1 or payload.get('day')!=day:raise ValueError('作业快照与日期不一致')
        info=summary(payload)
        import deletion_barrier
        info['_deletion_guard']=deletion_barrier.basis(payload)
        from operating_data.publication import evidence
        proof=evidence(payload.get('loaded'))
        if proof:
            info['_operating']=proof
        prepared=chunks.prepare(payload,known,progress,store=store,receipt_db=receipt_db)
        return info,prepared,prepared.digest
