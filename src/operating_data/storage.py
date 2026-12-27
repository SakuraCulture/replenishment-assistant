"""Strict, path-local open and coordinated commits for the index and month files."""
from __future__ import annotations
from contextlib import closing,contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

from catalog_write_lock import lock_file
from workbench_writer import transaction
from sqlite_write import is_busy
from .audit import checked_file,stable_bytes,ReviewRequired
from .schema import INDEX_DDL, MONTH_DDL
from .identity import ISO_MONTH, FEATURES, Access
from .recovery import INDEX, MARKER


def now():
    return datetime.now().astimezone().isoformat(timespec='microseconds')


def json_text(x):
    return stable_bytes(x).decode('utf8')


def require_room(path,nbytes):
    if shutil.disk_usage(Path(path).parent).free < nbytes*1.2+64*1024**2:
        raise ReviewRequired('经营资料暂存空间不足，请保留原件，暂停新入库')


def _regular(path):
    p=Path(path).absolute()
    if p.resolve()!=p or p.is_symlink() or p.is_junction() or str(p).startswith('\\\\'):
        raise ReviewRequired('经营资料须位于原本机资料目录内，不支持跳转路径')
    return p


def _check(db, owner, kind):
    row=db.execute("SELECT owner,kind,version FROM odc_meta").fetchall()
    if list(map(tuple,row)) != [(owner,kind,1)] or db.execute("PRAGMA user_version").fetchone()[0]!=1:
        raise ReviewRequired('经营资料身份不符或版本超出支持范围，请核对原目录并升级')


class ReadBusy(ReviewRequired):
    """A temporary local lock never authorizes a new collection."""
    code = 'WAIT_WRITE_LOCK'


@contextmanager
def _read(path,owner,kind):
    checked_file(path)
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute('BEGIN')
            _check(db,owner,kind)
            yield db
    except sqlite3.DatabaseError as exc:
        if is_busy(exc):
            raise ReadBusy('经营资料正在写入，请稍后沿原任务继续，无需重新采集') from exc
        raise ReviewRequired('经营资料无法读取，请核实原分区或恢复对应版本') from exc


@contextmanager
def _write(path,owner,kind,operation,cancel=None):
    checked_file(path)
    with transaction(path,cancel,operation='odc.'+operation,strict_refs=True) as db:
        db.row_factory=sqlite3.Row
        _check(db,owner,kind)
        yield db


def _init(path, owner, kind, statements):
    require_room(path,1024*1024)
    with transaction(path,create=True,operation='odc.initialize',strict_refs=True) as db:
        if not db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
            for sql in statements:
                db.execute(sql)
            db.execute("INSERT INTO odc_meta VALUES(?,?,1,?)",(owner,kind,now()))
            db.execute('PRAGMA user_version=1')
        _check(db,owner,kind)


def _marker(root):
    p = checked_file(root/MARKER)
    if p.stat().st_size>8192:
        raise ReviewRequired('资料标识文件异常')
    data=json.loads(p.read_text('utf8'))
    if data.get('version')!=1 or uuid.UUID(hex=data['owner']).hex!=data['owner']:
        raise ReviewRequired("经营资料标识或版本不匹配")
    app_marker=root.parent/'.data-location.json'
    if data.get('application') and (not app_marker.is_file() or
            json.loads(checked_file(app_marker).read_text('utf8')).get('dataset_id')!=data['application']):
        raise ReviewRequired('原资料目录与当前定位不一致，不能从同名位置取数')
    return data['owner']


class Storage:
    def __init__(self,root):
        self.root=_regular(root)
        self.folder=_regular(self.root/'operating_data')
        self.index=self.root/INDEX
        self.owner=_marker(self.root)
        with self.reader():
            pass

    @classmethod
    def create(cls,root):
        """Explicit initialization only. A missing directory is never a new database."""
        root=_regular(root)
        checked_file(root/'workbench.sqlite3')
        folder=_regular(root/'operating_data')
        marker=root/MARKER
        with lock_file(root/'.operating-init.lock'):
            if marker.exists():
                return cls(root)
            if folder.exists():
                raise ReviewRequired('有经营资料但缺少根标识，禁止空库覆盖，请恢复原标识')
            with closing(sqlite3.connect((root/'workbench.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts'").fetchone():
                    raise ReviewRequired('订单库已有经营资料引用，禁止重新初始化')
            app=root.parent/'.data-location.json'
            owner=uuid.uuid4().hex
            meta=dict(owner=owner,version=1,application=(json.loads(checked_file(app).read_text('utf-8'))['dataset_id']
                                                      if app.exists() else None))
            folder.mkdir()
            (folder/'months').mkdir()
            _init(root/INDEX,owner,'index',INDEX_DDL)
            with marker.open('xb') as f:
                f.write(stable_bytes(meta))
                f.flush()
                os.fsync(f.fileno())
        return cls(root)

    @classmethod
    def optional(cls,root):
        p=Path(root)
        if not (p/MARKER).exists() and not (p/'operating_data').exists():
            return None
        return cls(root)

    def reader(self):
        if _marker(self.root)!=self.owner:
            raise ReviewRequired('经营资料定位变化')
        return _read(self.index,self.owner,'index')

    def writer(self,name,cancel=None):
        if _marker(self.root)!=self.owner:
            raise ReviewRequired('经营资料定位变化')
        return _write(self.index,self.owner,'index',name,cancel)

    def locate(self,month, *, provision=False):
        if not ISO_MONTH.fullmatch(month):
            raise ReviewRequired("分区月份不合法")
        target='months/'+month+'.sqlite3'
        path=_regular(self.folder/target)
        def lookup():
            with self.reader() as db:
                return db.execute("SELECT * FROM partition WHERE month=?",(month,)).fetchone()
        row=lookup()
        if provision and (not row or row['state']=='CREATING'):
            with lock_file(self.folder/'.partition.lock'):
                row=lookup()
                if row is None:
                    if path.exists() or not path.parent.is_dir():
                        raise ReviewRequired('存在未登记的经营分区或目录已丢失，停止写入')
                    with self.writer('partition.reserve') as db:
                        db.execute("INSERT INTO partition VALUES(?,?,?,'CREATING',?)",
                                   (month,uuid.uuid4().hex,target,now()))
                    row=lookup()
                if row['state']=='CREATING':
                    if row['path']!=target:
                        raise ReviewRequired('待建分区标识异常')
                    if path.exists():
                        checked_file(path)
                    _init(path,self.owner,row['partition_id'],MONTH_DDL)
                    with self.writer('partition.open') as db:
                        db.execute("UPDATE partition SET state='OPEN' WHERE month=? AND partition_id=? AND state='CREATING'",
                                   (month,row['partition_id']))
                    row=lookup()
        if not row or row['state'] not in ('OPEN','SEALED') or row['path']!=target:
            raise ReviewRequired('未找到已核实的原分区，不能换用其他月份')
        loc=checked_file(path),row['partition_id']
        if row['state']=='SEALED':
            from .partitions import check
            with self.reader() as index,self.month_reader(loc) as detail:
                check(index,month,loc[1],'SEALED',self.owner,detail=detail)
        return loc

    def month_reader(self,location):
        return _read(location[0],self.owner,location[1])

    def month_writer(self,location,operation,cancel=None):
        return _write(location[0],self.owner,location[1],operation,cancel)

    def features(self,access):
        from .compatibility import read
        with self.reader() as db:
            flags={r[0] for r in db.execute("""SELECT feature FROM policy WHERE
                    platform=? AND account=? AND scope=? AND purpose=? AND enabled=1""",access.key)}
            if read(db,self.owner)[0]:
                return (flags & {'history'}) | {'compatibility'}
            return flags

    def configure(self,access,features,*,actor,reason):
        self.configure_many([access],features,actor=actor,reason=reason)

    def configure_many(self,accesses,features,*,actor,reason,expected=None):
        if not accesses or len(set(accesses))!=len(accesses) or (expected is not None and len(accesses)!=len(expected)):
            raise ReviewRequired('所选账号和用途范围缺失或重复')
        if not actor.strip() or not reason.strip() or not features or not features.keys()<=FEATURES:
            raise ReviewRequired("须明确开关、经办人及变更依据")
        from .compatibility import read
        with self.writer('configure') as db:
            if read(db,self.owner)[0]:
                raise ReviewRequired('兼容模式已停用新入口。原设置保留，退出后再修改。')
            for idx,access in enumerate(accesses):
                if expected is not None:
                    current={r[0] for r in db.execute("""SELECT feature FROM policy WHERE platform=?
                        AND account=? AND scope=? AND purpose=? AND enabled=1""",access.key)}
                    if current!=set(expected[idx]):
                        raise ReviewRequired('设置已由其他窗口变更，请刷新后核对')
                for feature,enabled in features.items():
                    if type(enabled) is not bool:
                        raise ReviewRequired('开关值无效')
                    if feature not in ('capture','backfill','retire'):
                        access.authorize(feature)
                    key=(*access.key,feature)
                    old=db.execute("""SELECT enabled FROM policy WHERE platform=? AND account=? AND scope=?
                                    AND purpose=? AND feature=?""",key).fetchone()
                    if old and bool(old[0])==enabled:
                        continue
                    db.execute('INSERT OR REPLACE INTO policy VALUES(?,?,?,?,?,?)',(*key,int(enabled)))
                    db.execute("""INSERT INTO policy_log(platform,account,scope,purpose,feature,prior,
                               enabled,actor,reason,changed_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                               (*key,old[0] if old else 0,int(enabled),actor,reason,now()))

    def incident(self,event_id,code,fingerprint):
        with self.writer('incident') as db:
            db.execute("""INSERT OR IGNORE INTO incident(event_id,code,fingerprint,created_at)
                        VALUES(?,?,?,?)""",(event_id,code,fingerprint,now()))

    def partitions(self):
        with self.reader() as db:
            return [dict(r) for r in db.execute('SELECT * FROM partition ORDER BY month')]
