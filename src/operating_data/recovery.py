"""Verified application data snapshots, separate from the legacy order ZIP.

A snapshot has a manifest and individual regular files, never an executable.
Only a quiescent, closed root is accepted. Browser profiles, credentials and
unrelated files do not enter the portable set. Absolute references outside
the data tree must be supplied explicitly, never opened based on workbook data.
Restore always creates a new directory and never flips the live locator.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import time
import uuid
import zipfile

from runtime_support import checkpoint
from .audit import ReviewRequired, checked_file, cold, controls, file_digest, stable_bytes, token


FORMAT = 'youtuan-closed-data/1'
INDEX = 'operating_data/index.sqlite3'
MARKER = '.operating-data.json'
MAIN = 'workbench.sqlite3'
DATABASES = frozenset(('.sqlite3', '.sqlite', '.db'))
DOCUMENTS = frozenset(('.xlsx','.xls','.xlsm','.pdf','.csv','.txt','.png','.jpg','.jpeg','.json','.html'))
EXTRA = frozenset((
    'archive_index.sqlite3', 'followup_index.sqlite3','jst_result_index.sqlite3',
    'lifecycle_index.sqlite3','payment_matching/index-v1.sqlite3',
    'aoxiang/store-directory.json','aoxiang/suppliers.json',
    'archive_export_ui.json','display_ui.json','export_settings.json','new_product_defaults.json',
    '迁入原文件映射.json', MARKER, INDEX,
))
STORE_AREAS = ('analysis/', 'aoxiang/manifests/', 'aoxiang/sources/',
               'aoxiang/purchase-packages/','aoxiang/downloads/',
               'jst_fulfillments/', 'payment_matching/', 'daily-input-updates/',
               'strategy-trials/', 'lifecycle_recovery/', 'operating_data/staging/')
SKIP = frozenset(('profiles','browsers','profile','browser','user data','cache','temporary',
                  'config','cookies','tokens','auth','login','sessions','passwords','logs',
                  'credentials','recovery','node_modules','diagnostics','.encoding-cache'))


def _allowed(name):
    from order_migration import owned
    if name in EXTRA or re.fullmatch(r'operating_data/months/[0-9]{4}-(?:0[1-9]|1[0-2])\.sqlite3', name):
        return True
    p = PurePosixPath(name)
    if {v.casefold() for v in p.parts} & SKIP:
        return False
    if name.endswith(('-wal','-shm','-journal','.lock','.lock.sqlite3','.lock.sqlite')):
        return False
    if owned(name):
        return True
    if name.startswith(STORE_AREAS):
        return p.suffix.lower() in DATABASES | DOCUMENTS | {'.guard','.trial','.gz','.zip','.bin','.data'}
    return False


def _safe(name):
    p = PurePosixPath(name)
    if (p.as_posix() != name or p.is_absolute() or not p.parts or ':' in name or '\\' in name
            or any(part in ('.','..') or part.endswith((' ','.')) or
                   re.fullmatch(r'(?i)(?:NUL|PRN|AUX|CON|COM[1-9]|LPT[1-9])(?:\..*)?',part)
                   for part in p.parts)):
        raise ReviewRequired("恢复清单含越界或无效位置")
    return name


def _folder(p):
    p = Path(p).absolute()
    if not p.is_dir() or p.is_symlink() or p.is_junction() or p.resolve() != p or str(p).startswith('\\\\'):
        raise ReviewRequired('只支持本机独立资料目录，不可使用链接')
    return p


def _file_identity(p):
    s = checked_file(p).stat()
    if p.suffix.lower() in DATABASES:
        for extension in ('-journal','-wal'):
            side = Path(str(p) + extension)
            if side.exists() and side.stat().st_size:
                raise ReviewRequired("发现未合并的数据库日志，请先正常关闭写入程序：" + p.name)
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)


def _inventory(root):
    result = {}
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(root, onerror=fail):
        parent = Path(folder)
        dirs[:] = [k for k in dirs if k.casefold() not in SKIP]
        for k in dirs:
            _folder(parent/k)
        for k in files:
            path = parent/k
            name = path.relative_to(root).as_posix()
            if _allowed(name):
                result[_safe(name)] = _file_identity(path)
    if MAIN not in result:
        raise ReviewRequired('未找到订单主库，不建立空备份')
    if ((INDEX in result) != (MARKER in result) or
            INDEX not in result and (root/'operating_data').exists()):
        raise ReviewRequired('经营资料身份或索引缺失，请按原资料编号恢复')
    return result


def _verify_links(root, files):
    """Verify the partition map in both directions, even with a valid byte list."""
    if INDEX in files:
        marker = json.loads((root/MARKER).read_text('utf-8'))
        with closing(cold(root/INDEX)) as index:
            identity = index.execute("SELECT owner,kind,version FROM odc_meta").fetchall()
            if (marker.get('version')!=1 or identity != [(marker.get('owner'), 'index', 1)]):
                raise ReviewRequired("经营资料身份或格式不相符")
            from .compatibility import read
            read(index,marker['owner'])
            if index.execute('PRAGMA user_version').fetchone()[0]!=1:
                raise ReviewRequired('经营索引版本不支持')
            partitions = dict(index.execute("SELECT month,partition_id FROM partition"))
            actual = {Path(p).stem for p in files if p.startswith('operating_data/months/')}
            if actual != set(partitions):
                raise ReviewRequired('月份分区清单不全或存在未登记分区')
            for month, part_id in partitions.items():
                with closing(cold(root/'operating_data/months'/f'{month}.sqlite3')) as db:
                    meta = db.execute("SELECT owner,kind,version FROM odc_meta").fetchall()
                    if meta != [(marker['owner'], part_id, 1)]:
                        raise ReviewRequired('经营分区身份不符：'+month)
                    from .partitions import check
                    rel,state=index.execute('SELECT path,state FROM partition WHERE month=?',(month,)).fetchone()
                    if (rel!='months/'+month+'.sqlite3' or db.execute('PRAGMA user_version').fetchone()[0]!=1):
                        raise ReviewRequired('经营分区路径或格式有误')
                    check(index,month,part_id,state,marker['owner'],detail=db)
                    from .blocks import Reader
                    from .store import event_record,proof,content_id
                    from .workbook import CODEC,PARSER
                    if db.execute('PRAGMA foreign_key_check').fetchone():
                        raise ReviewRequired('分区明细引用不完整')
                    db.row_factory=sqlite3.Row
                    index.row_factory=sqlite3.Row
                    verified=set()
                    for d in index.execute("""SELECT * FROM dataset WHERE month=? AND state IN
                                             ('READY','REVIEW')""",(month,)):
                        event=index.execute('SELECT * FROM intake_event WHERE id=?',(d['event_id'],)).fetchone()
                        op=index.execute("SELECT * FROM operation WHERE id=?",(d['id'],)).fetchone()
                        if not event or not op:
                            raise ReviewRequired('分区关联的采集记录缺失')
                        e=event_record(event)
                        if (d['id']!=e.dataset_id(CODEC,PARSER) or month!=e.month or
                                d['content_id']!=content_id(e) or proof(e,d)!=d['proof_sha']
                                or op['dataset_id']!=d['id'] or op['step']!=d['state'] or op['proof']!=d['proof_sha']):
                            raise ReviewRequired('核验凭据或版本关系不完整')
                        reader=Reader(db,e.access,d['content_id'],e.source_sha,d)
                        if d['content_id'] not in verified:
                            reader.verify()
                            verified.add(d['content_id'])
                    for cid, in db.execute('SELECT id FROM content'):
                        if not index.execute('SELECT 1 FROM dataset WHERE month=? AND content_id=?',(month,cid)).fetchone():
                            raise ReviewRequired('分区含没有采集登记的孤立内容')
                    index.row_factory=None
            if index.execute("PRAGMA foreign_key_check").fetchone():
                raise ReviewRequired('版本或引用关系不完整')
    for path in ('analysis/stockout/stockout.sqlite3','analysis/warehouse_stockout/warehouse_stockout.sqlite3'):
        if path in files:
            from .analysis import check_all as check_analysis
            with closing(cold(root/path)) as analysis_db:
                if INDEX in files:
                    with closing(cold(root/INDEX)) as index:
                        check_analysis(analysis_db,index,marker['owner'])
                else:
                    check_analysis(analysis_db,None,None)
    with closing(cold(root/MAIN)) as db:
        from workbench_writer import validate_format
        from order_migration import verify_originals
        validate_format(db)
        verify_originals(db)
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts'").fetchone():
            if INDEX not in files and db.execute('SELECT 1 FROM odc_receipts LIMIT 1').fetchone():
                raise ReviewRequired("原业务采用清单缺少经营资料索引")
        if INDEX in files:
            from .bindings import check_all
            with closing(cold(root/INDEX)) as index:
                check_all(index,db,marker['owner'])


def _new_folder(source, target, required):
    dest = Path(target).absolute()
    _folder(dest.parent)
    if dest.exists() or dest.is_symlink() or dest.is_junction() or dest.is_relative_to(source):
        raise ReviewRequired("请使用资料区外尚不存在的新目录，原位置不会被覆盖")
    if shutil.disk_usage(dest.parent).free < 1.2*required + 64*1024**2:
        raise ReviewRequired("本次备份或恢复空间不足，须预留临时空间")
    dest.mkdir()
    return _folder(dest)


def _set_compression(stream, enabled):
    # Only called on the handle of a newly created output in a compressed
    # directory. Never change an existing file or the directory defaults.
    import ctypes
    from ctypes import wintypes as w
    import msvcrt
    control=ctypes.WinDLL('kernel32',use_last_error=True).DeviceIoControl
    control.argtypes=(w.HANDLE,w.DWORD,w.LPVOID,w.DWORD,w.LPVOID,w.DWORD,ctypes.POINTER(w.DWORD),w.LPVOID)
    control.restype=w.BOOL
    value=w.WORD(1 if enabled else 0)  # COMPRESSION_FORMAT_DEFAULT / NONE
    count=w.DWORD()
    handle=msvcrt.get_osfhandle(stream.fileno())
    if not control(handle,0x9C040,ctypes.byref(value),ctypes.sizeof(value),None,0,ctypes.byref(count),None):
        raise ctypes.WinError(ctypes.get_last_error())


def _copy(source, target, cancel):
    source = checked_file(source)
    target.parent.mkdir(exist_ok=True,parents=True)
    _folder(target.parent)
    h = hashlib.sha256()
    import errno
    import stat
    try:
        # NTFS can retain both the uncompressed write reservation and the
        # compressed data after streaming straight into an inherited file.
        # Stage on this same new handle, then restore its inherited attribute.
        if shutil.disk_usage(target.parent).free < source.stat().st_size + 64*1024**2:
            raise ReviewRequired('可用空间已减少，备份或恢复已停止，未完成的目录不能用于接手')
        with source.open('rb') as src, target.open('x+b') as dst:
            attrs=getattr(os.fstat(dst.fileno()), 'st_file_attributes', 0)
            compress=os.name=='nt' and bool(attrs & stat.FILE_ATTRIBUTE_COMPRESSED)
            if compress:
                _set_compression(dst, False)
            while data := src.read(1024*1024):
                checkpoint(cancel)
                if dst.tell() % (64*1024**2)==0 and shutil.disk_usage(target.parent).free < len(data)+64*1024**2:
                    raise ReviewRequired('可用空间不足，已停止复制，原资料位置不变')
                dst.write(data)
                h.update(data)
            dst.flush()
            os.fsync(dst.fileno())
            if compress:
                checkpoint(cancel)
                _set_compression(dst, True)
                os.fsync(dst.fileno())
                if not os.fstat(dst.fileno()).st_file_attributes & stat.FILE_ATTRIBUTE_COMPRESSED:
                    raise ReviewRequired('未能恢复目标文件的压缩属性，本次副本未通过核验')
    except OSError as exc:
        if exc.errno==errno.ENOSPC or getattr(exc,'winerror',None) in (39,112):
            raise ReviewRequired('磁盘空间不足，备份或恢复未完成。请保留现场，先释放空间再选择新目录。') from exc
        raise
    if file_digest(checked_file(target)) != h.hexdigest():
        raise ReviewRequired('复制后摘要不一致：'+source.name)
    return h.hexdigest()


def _save_new(p, value):
    with p.open('xb') as fd:
        fd.write(stable_bytes(value))
        fd.flush()
        os.fsync(fd.fileno())


def backup(root, target, progress=lambda _:None, cancel=None, *, external=(), expected=(), aliases=()):
    """Use a stopped writer window. Recheck a common instant before publishing.

    external is an explicit user-selected list of local business documents.
    expected is a list of (absolute name, SHA-256) obligations. A missing
    obligation is an error; never fetch a substitution or follow an arbitrary URI.
    """
    from application_reset import validate_root, _exclusive
    from version_info import diagnostic
    source = validate_root(_folder(root))
    t0 = time.perf_counter()
    batch = uuid.uuid4().hex
    info = diagnostic()
    manifest = dict(format=FORMAT, id=batch, created=datetime.now().astimezone().isoformat(),
                    build=info.get('build_id'), commit=info.get('source_commit'), files={},
                    external={}, scope='业务资料、已登记原件及指定外部文件。不含浏览器登录和未指定的目录外文件')
    from .locations import metadata,external_copy
    prior=metadata(source)
    items = {}
    if prior:
        for name,key in prior['external'].items():
            _safe(key)
            file=external_copy(source,prior,name)
            if file.suffix.lower() not in DOCUMENTS:
                raise ReviewRequired('原恢复副本含未登记的目录外文件类型')
            items[key]=(file,_file_identity(file))
            manifest['external'][name]=key
    for p in external:
        file = Path(p).absolute()
        if prior and any(file==Path(k) for k in prior['external']):
            raise ReviewRequired('原目录外凭据已从恢复批次继承，请勿从旧位置重新指定')
        if any(file==item[0] for item in items.values()):
            continue
        file = checked_file(file)
        if (file.suffix.lower() not in DOCUMENTS or str(file).startswith('\\\\')
                or file.is_relative_to(source)):
            raise ReviewRequired('外部依赖须为手动选定的本机目录外业务文件')
        key = 'external/'+token(str(file))+'/'+_safe(file.name)
        items[key] = (file,_file_identity(file))
        manifest['external'][str(file)] = key
    with _exclusive(source):
        if metadata(source)!=prior:
            raise ReviewRequired('恢复位置清单有变化，请重新核实')
        before = _inventory(source)
        items.update({'settings/'+name:(source/name,sig) for name,sig in before.items()})
        key = source.parent/'.data-location.json'
        if key.exists():
            items['location/identity.json'] = (key,_file_identity(key))
        dest = _new_folder(source,target,sum(sig[2] for _,sig in items.values()))
        for i,(name,(p,signature)) in enumerate(sorted(items.items())):
            checkpoint(cancel)
            if not i%30:
                progress(f'复制已停止写入的资料 {i+1}/{len(items)}')
            h = _copy(p,dest/name,cancel)
            manifest['files'][name] = dict(sha256=h, size=signature[2])
        # The interval between the last copy and the first validation is shared by all files.
        if before != _inventory(source) or any(_file_identity(p)!=sig for p,sig in items.values()):
            raise ReviewRequired('备份期间有文件或数据库变化，副本未发布，请重新核实写入者')
        for name,(p,_) in items.items():
            checkpoint(cancel)
            if file_digest(p) != manifest['files'][name]['sha256']:
                raise ReviewRequired('备份期间资料已改变，保留副本，未发布')
        if before != _inventory(source) or metadata(source)!=prior:
            raise ReviewRequired('备份结束时发现新增写入，未发布')
        if prior:
            for old,key in prior['external'].items():
                external_copy(source,prior,old)
    # No application or database writer lock is held while checking the clone.
    files = manifest['files']
    from .catalog import origins
    manifest['origins'] = list(dict.fromkeys([*map(str,origins(source)),*map(str,aliases)]))
    for ref,h in expected:
        ref = Path(ref).absolute()
        name = manifest['external'].get(str(ref))
        for old in map(Path,manifest['origins']):
            if ref.is_relative_to(old):
                name = 'settings/'+ref.relative_to(old).as_posix()
                break
        if name not in files or files[name]['sha256'] != h:
            raise ReviewRequired('缺失或变化的依赖未通过，本次副本不能用于完整恢复')
    for name in files:
        checkpoint(cancel)
        if Path(name).suffix.lower() in DATABASES:
            progress("核验独立副本 " + Path(name).name)
            control = controls(dest/name, details=False)
            files[name]['database'] = dict(user_version=control['version'],schema=control['schema'],
                                           counts={k:v['count'] for k,v in control['tables'].items()})
            with closing(cold(dest/name)) as db:
                # Change counter and high water marks are evidence, not replay instructions.
                with (dest/name).open('rb') as stream:
                    stream.seek(24)
                    files[name]['database']['change_counter'] = int.from_bytes(stream.read(4),'big')
                if 'sqlite_sequence' in control['tables']:
                    files[name]['database']['sequences'] = dict(db.execute('SELECT name,seq FROM sqlite_sequence'))
    _verify_links(dest/'settings',before)
    manifest['seconds'] = round(time.perf_counter()-t0,4)
    _save_new(dest/'manifest.json',manifest)
    _save_new(dest/'complete.json',dict(id=batch,sha256=file_digest(dest/'manifest.json')))
    return manifest


def preflight(path, progress=lambda _:None, cancel=None):
    path = Path(path).absolute()
    if path.is_file() and zipfile.is_zipfile(path):
        from order_migration import manifest
        manifest(path)
        raise ReviewRequired('该包只迁移订单及所列依赖，不包含完整分析库与经营分区，不能用于整体恢复')
    base = _folder(path)
    try:
        meta = checked_file(base/'manifest.json')
        done = json.loads(checked_file(base/'complete.json').read_text('utf-8'))
        if meta.stat().st_size>128*1024**2 or done['sha256'] != file_digest(meta):
            raise ReviewRequired('备份清单摘要不匹配')
        data = json.loads(meta.read_text('utf-8'))
        names = data['files']
        if (data['format'] != FORMAT or done['id'] != data['id'] or 'settings/'+MAIN not in names
                or len(names)!=len(set(k.casefold() for k in names))):
            raise ReviewRequired('备份范围、编号或格式无效')
        from .locations import valid_absolute
        if (not isinstance(data['origins'],list) or not data['origins']
                or not all(valid_absolute(p) for p in data['origins'])
                or len({Path(k) for k in data['external']})!=len(data['external'])):
            raise ReviewRequired("恢复路径重复或原目录身份缺失")
        if set(data['external'].values()) != {k for k in names if k.startswith('external/')}:
            raise ReviewRequired("目录外依赖清单不匹配")
        for key,v in data['external'].items():
            if (not valid_absolute(key) or v!='external/'+token(key)+'/'+Path(key).name
                    or Path(key).suffix.lower() not in DOCUMENTS):
                raise ReviewRequired('目录外文件位置不匹配')
        for i,(name,row) in enumerate(names.items()):
            checkpoint(cancel)
            if not i%25:
                progress(f'核对资料摘要 {i+1}/{len(names)}')
            _safe(name)
            if not (name.startswith('settings/') and _allowed(name[9:]) or
                    name.startswith('external/') or name=='location/identity.json'):
                raise ReviewRequired('备份含未登记的资料范围')
            p = checked_file(base/name)
            if p.stat().st_size != row['size'] or file_digest(p)!=row['sha256']:
                raise ReviewRequired('文件缺失或摘要变化：'+Path(name).name)
        if set(_inventory(base/'settings'))!={k[9:] for k in names if k.startswith('settings/')}:
            raise ReviewRequired("备份文件集合已变化")
        _verify_links(base/'settings', {k[9:] for k in names if k.startswith('settings/')})
        return data
    except (KeyError,TypeError,json.JSONDecodeError) as exc:
        raise ReviewRequired('备份未完成或格式不兼容') from exc


def restore(path, target, progress=lambda _:None, cancel=None):
    """Restore into a unique base. Only a verified copy can receive the ready marker."""
    t0 = time.perf_counter()
    data = preflight(path,progress,cancel)
    src = _folder(path)
    dest = _new_folder(src,target,sum(row['size'] for row in data['files'].values()))
    for i,(name,row) in enumerate(data['files'].items()):
        checkpoint(cancel)
        if not i%30:
            progress(f'恢复至新目录 {i+1}/{len(data["files"])}')
        to = dest/('.data-location.json' if name=='location/identity.json' else name)
        if _copy(src/name,to,cancel) != row['sha256']:
            raise ReviewRequired('恢复期间源文件变化，未变更正在使用的资料位置')
        if 'database' in row:
            checks = controls(to, details=False)
            if (checks['version'] != row['database']['user_version'] or
                    checks['schema'] != row['database']['schema'] or
                    {k:v['count'] for k,v in checks['tables'].items()} != row['database']['counts']):
                raise ReviewRequired('恢复后数据库结构或控制数不符')
    if (dest/'settings'/MARKER).exists():
        (dest/'settings/operating_data/months').mkdir(exist_ok=True)
    _verify_links(dest/'settings',_inventory(dest/'settings'))
    report = dict(id=data['id'],files=len(data['files']),seconds=round(time.perf_counter()-t0,4),
                  activated=False, origins=data['origins'],external=data['external'])
    from .locations import seal,metadata,MARKER as RESTORED
    report['external_sha']={k:data['files'][rel]['sha256'] for k,rel in data['external'].items()}
    report['location_sha']=seal(report)
    _save_new(dest/RESTORED,report)
    if metadata(dest/'settings')!=report:
        raise ReviewRequired('恢复后位置清单不符，严禁启用此副本')
    return report
