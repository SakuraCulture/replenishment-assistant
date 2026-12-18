"""Scoped inputs to the two existing analysis projections.

A run/role/warehouse-or-store is pinned before any projection is staged.
The existing READY and publication transactions still control visibility.
No version is ever inferred by digest, sheet name, day or current catalog.
"""
from __future__ import annotations
from dataclasses import dataclass
import json
import sqlite3
from pathlib import Path

from .audit import ReviewRequired,token
from .readers import _scope,check_ax_path
from .storage import json_text
from .warehouses import check_path
from .workbook import values


DDL="""CREATE TABLE IF NOT EXISTS odc_analysis_inputs(
       run TEXT NOT NULL, platform TEXT NOT NULL, scope TEXT NOT NULL, source_sha TEXT NOT NULL,
       event_id TEXT NOT NULL, dataset_id TEXT NOT NULL, evidence TEXT NOT NULL, seal TEXT NOT NULL,
       PRIMARY KEY(run,platform,scope)) WITHOUT ROWID"""


@dataclass(frozen=True)
class Version:
    center: object
    ref: dict
    access: object
    sha: str


class Sheet:
    def __init__(self,book,s,cancel):
        self.book=book
        self.title=s['name']
        self.index=s['index']
        self.cancel=cancel

    def reset_dimensions(self):
        pass

    def iter_rows(self,*,values_only,min_row=1):
        if values_only is not True:
            raise ReviewRequired('仅支持分析所需的原始单元格值')
        book=self.book
        src=book.rows(self.index,cancel=self.cancel)
        for line,row in enumerate(values(src,book.formats,book.epoch),1):
            if line>=min_row:
                yield row


class Workbook:
    def __init__(self,version,cancel):
        self.guard=version.center.open(version.ref,version.access,'stockout')
        self.book=self.guard.__enter__()
        self.cancel=cancel

    def __iter__(self):
        return (Sheet(self.book,s,self.cancel) for s in self.book.sheets)

    def close(self):
        self.guard.__exit__(None,None,None)


def original_hash(source):
    if isinstance(source,Version):
        return source.sha
    from stockout_common import file_hash
    return file_hash(source)


def _parse(db,run,platform,scope,sha):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_analysis_inputs'").fetchone():
        return None
    row=db.execute("""SELECT source_sha,event_id,dataset_id,evidence,seal FROM odc_analysis_inputs
                    WHERE run=? AND platform=? AND scope=?""",(run,platform,scope)).fetchone()
    if not row:
        return None
    info=json.loads(row[3])
    ref=info['operating']['ref']
    if (row[0]!=sha or ref['source_sha']!=sha or ref['event']!=row[1] or ref['dataset']!=row[2]
            or ref['access']['platform']!=platform or ref['access']['scope']!=scope
            or row[4]!=token(run,platform,scope,sha,info)):
        raise ReviewRequired('分析任务与原版本不一致，请核对原观测')
    return info


def lookup(repo,run,platform,scope,sha,*,db=None):
    if db is not None:
        return _parse(db,run,platform,scope,sha)
    with repo.connect() as own:
        return _parse(own,run,platform,scope,sha)


def _verified(root,choice,platform,scope,sha,observed,*,cancel=None,full=True):
    from stockout_common import date_of
    center,ref,a,use,event=_scope(choice,root,platform,sha)
    if (a.scope!=scope or choice['mode']!='active' or use!='stockout'
            or not observed or platform=='jst' and date_of(observed)!=event.day
            or platform=='ax' and observed!=event.collected):
        raise ReviewRequired('分析资料与本次用途、观测时间或店仓范围不符')
    if full:
        with center.open(ref,a,use) as reader:
            if any('公式' in line for line in reader.structure.get('protected',())):
                raise ReviewRequired('分析使用原公式文字，请保留并核实原件')
            reader.verify(cancel)
    else:
        center.locate(event.month)
    return Version(center,ref,a,sha),event


def retained(repo,source,sha,cancel,*,run,platform,scope,observed,choice=None,
             quarantine=None,expected_rows=None):
    """Original preservation remains the default. With an explicitly absent
    original reserve the same local foreign key with 0 bytes and no fake file.
    """
    from stockout_common import now
    if not choice or choice.get('mode')=='shadow':
        return repo.retain(source,sha,cancel)
    if not run or not sha:
        raise ReviewRequired('缺少分析任务或原件摘要')
    version,event=_verified(repo.root,choice,platform,scope,sha,observed,cancel=cancel)
    if expected_rows is not None and event.expected_rows!=expected_rows:
        raise ReviewRequired('分析原始行数与本次回执不符')
    ref=choice['ref']
    target=Path(source).absolute()
    if target.resolve()!=target:
        raise ReviewRequired('分析原件目录有重定向，须核实')
    allowed={version.center.root/'analysis'/k/'originals' for k in ('stockout','warehouse_stockout')}
    if target.parent in allowed:
        if target.stem!=sha:
            raise ReviewRequired('原件资料标识不一致')
    else:
        target=(check_ax_path if platform=='ax' else check_path)(version.center,event,target)
    from .retention import skip_duplicate
    if target.exists() and not skip_duplicate(version.center,event,ref,target):
        repo.retain(target,sha,cancel)
    info={'operating':choice,'observed':observed,'expected_rows':event.expected_rows,
          'quarantine':quarantine or {}}
    with repo.connect(write=True) as db:
        db.execute(DDL)
        fields=[r[1] for r in db.execute('PRAGMA table_info(originals)')]
        name=str(repo.folder/'originals'/(sha+'.xlsx'))
        if fields==['sha','path','bytes','created']:
            db.execute('INSERT OR IGNORE INTO originals VALUES(?,?,0,?)',(sha,name,now()))
        elif fields==['sha','path','bytes']:
            db.execute('INSERT OR IGNORE INTO originals VALUES(?,?,0)',(sha,name))
        else:
            raise ReviewRequired('未知分析原件表格式，未登记')
        db.execute('INSERT OR IGNORE INTO odc_analysis_inputs VALUES(?,?,?,?,?,?,?,?)',
                   (run,platform,scope,sha,ref['event'],ref['dataset'],json_text(info),
                    token(run,platform,scope,sha,info)))
        if _parse(db,run,platform,scope,sha)!=info:
            raise ReviewRequired('该分析任务已选用其他观测，不能替换')
    return version


def replay(repo,run,platform,scope,sha,path,observed,*,db=None):
    """Recalculate a published observation using only its original identity."""
    from stockout_common import file_hash
    info=lookup(repo,run,platform,scope,sha,db=db)
    if info:
        from .catalog import mapped
        target=mapped(repo.root,path)
    else:
        target=Path(path).resolve()
    if (target.parent!=(repo.folder/'originals').resolve() or target.stem!=sha
            or target.resolve()!=target):
        raise ReviewRequired('留存资料位置不属于本板块')
    if not info:
        if not target.is_file():
            raise ReviewRequired('原件已缺失，缺少原任务的完整核验版本，请恢复分析备份')
        if db is None and file_hash(target)!=sha:
            raise ReviewRequired('分析原件校验值已变化')
        return str(target),{}
    if platform=='ax' and info['observed']!=observed:
        raise ReviewRequired('门店原始观测时间不一致')
    _verified(repo.root,info['operating'],platform,scope,sha,info['observed'],full=False)
    if db is None and target.exists() and file_hash(target)!=sha:
        raise ReviewRequired('分析原件校验值已变化，须先核实')
    return str(target),info


def options(info,*,catalog=False,run=None):
    if not info:
        return {}
    result=dict(operating=info['operating'])
    if catalog:
        result.update(quarantine=info['quarantine'],source_run=run)
    return result


def check_all(db,index,owner):
    """Cold restore verification. Never treat the 0-byte locator as a file."""
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if 'odc_analysis_inputs' not in tables:
        if 'originals' in tables and 'bytes' in {r[1] for r in db.execute('PRAGMA table_info(originals)')}:
            if db.execute('SELECT 1 FROM originals WHERE bytes=0').fetchone():
                raise ReviewRequired('原件缺席的分析版本缺少引用，请恢复完整数据')
        return
    if index is None:
        raise ReviewRequired('已有分析版本，缺少经营资料索引')
    from .store import event_record
    index.row_factory=sqlite3.Row
    for run,platform,scope,sha in db.execute('SELECT run,platform,scope,source_sha FROM odc_analysis_inputs'):
        info=_parse(db,run,platform,scope,sha)
        ref=info['operating']['ref']
        row=index.execute('SELECT * FROM intake_event WHERE id=?',(ref['event'],)).fetchone()
        if not row:
            raise ReviewRequired('分析依据的原采集事件不存在')
        event=event_record(row)
        if (ref.get('owner')!=owner or event.source_sha!=sha or info['operating']['use']!='stockout'
                or info['operating']['mode']!='active' or ref['day']!=event.day
                or event.expected_rows!=info['expected_rows'] or ref['access']['account']!=event.access.account
                or ref['access']['purpose']!=event.access.purpose or scope!=event.access.scope
                or platform!=event.access.platform or not index.execute("""SELECT 1 FROM dataset
                    WHERE id=? AND event_id=? AND state='READY' AND proof_sha=?""",
                    (ref['dataset'],ref['event'],ref['proof'])).fetchone()):
            raise ReviewRequired('分析版本引用不完整或账号、摘要有变化')
    if db.execute("""SELECT 1 FROM originals o WHERE o.bytes=0
                   AND NOT EXISTS(SELECT 1 FROM odc_analysis_inputs i WHERE i.source_sha=o.sha)""").fetchone():
        raise ReviewRequired('原件缺席的分析版本缺少引用，请恢复完整数据')


def copy_pins(db,old,new,stores,catalogs):
    """Use the run transaction for unchanged analysis inputs only."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_analysis_inputs'").fetchone():
        return
    for platform,scope,sha in db.execute('SELECT platform,scope,source_sha FROM odc_analysis_inputs WHERE run=?',
                                          (old,)).fetchall():
        if not (scope in stores if platform=='ax' else catalogs.get(scope)==sha):
            continue
        info=_parse(db,old,platform,scope,sha)
        ref=info['operating']['ref']
        db.execute('INSERT INTO odc_analysis_inputs VALUES(?,?,?,?,?,?,?,?)',
                   (new,platform,scope,sha,ref['event'],ref['dataset'],json_text(info),
                    token(new,platform,scope,sha,info)))


def inherit(repo,run,prior,catalogs,sources,cancel):
    """Carry unmodified observations into the newly published layer."""
    for scope,sha in catalogs.items():
        info=(sources.get(scope) or {}).get('version_evidence') or lookup(repo,prior,'jst',scope,sha)
        if not info:
            continue
        target=repo.folder/'originals'/(sha+'.xlsx')
        retained(repo,target,sha,cancel,run=run,platform='jst',scope=scope,observed=info['observed'],
                 choice=info['operating'],quarantine=info['quarantine'],expected_rows=info['expected_rows'])
