"""Complete local order area, verified portable archive and shutdown-only restore.

No platform calls. Browser identities/configuration, cookies and analysis modules
are not exported. Existing target data is retained as a complete sibling backup.
"""
import hashlib,json,os,re,shutil,sqlite3,tempfile,uuid,zipfile,zlib
from collections import deque
from contextlib import ExitStack,closing,contextmanager
from pathlib import Path,PurePosixPath
from stockout_common import encoded,file_hash,atomic_json,now,resource_check
from runtime_support import Cancelled,checkpoint
from application_reset import validate_root
from migration_paths import io_path
from order_migration_browsers import copy_local_tree, require_closed
from io_stages import stage as measure
import workbench_writer

FORMAT='replenishment-orders/1'
SELECTION_FORMAT='replenishment-order-selection/1'
MATERIAL_FORMAT='replenishment-orders/2'
MATERIAL_SELECTION_FORMAT='replenishment-order-selection/2'
SELECTION_FORMATS=(SELECTION_FORMAT,MATERIAL_SELECTION_FORMAT)
ROOT_FILES={'workbench.sqlite3','workbench.json','must_sell.json','store_budgets.json','new_product_focus.json','store_supply.json'}
DERIVED={'archive_index.sqlite3','lifecycle_index.sqlite3'}
MAIN_DB='workbench.sqlite3'
WORKFLOW_DB='aoxiang/workflows.sqlite3'
DBS={MAIN_DB,'timed_reports.sqlite3',WORKFLOW_DB,'aoxiang/jobs.sqlite3','aoxiang/component-state/state.sqlite'}
STATE_FILES={'state.sqlite','state.guard.json'}
STATE_DIRS={'command-files','downloads','assets','reports','purchase-files','purchase-creates','purchase-receipts','exports','evidence','receipts'}
JST_FILES={'jobs.json','store.guard.json'}
SUFFIXES={'.xlsx','.csv','.xls','.pdf'}

def _check_operating_dependencies(root, *, replacing=False):
    """An order archive cannot replace or strand content-addressed monthly data."""
    folder=Path(root)
    if replacing and ((folder/'.operating-data.json').exists() or (folder/'operating_data').exists()):
        from operating_data.bootstrap import empty_automatic
        if not empty_automatic(folder):
            raise ValueError('此处已有经营资料。普通订单包不含经营索引及月份分区，不能整体替换。请先用一致性备份恢复到新目录。')
    if replacing and (folder/'.operating-init.pending.json').exists():
        raise ValueError('经营资料索引初始化尚未完成，请先重开原工作台核对')
    path=folder/MAIN_DB
    if path.is_file():
        with closing(_readonly(path)) as db:
            if (db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts'").fetchone()
                    and db.execute("SELECT 1 FROM odc_receipts LIMIT 1").fetchone()):
                raise ValueError('订单引用经营资料版本。普通订单包缺少独立分区，请使用一致性备份及恢复。')


def owned(name):
    p=PurePosixPath(name)
    if name!=p.as_posix() or p.is_absolute() or any(x in ('..','.','') for x in p.parts) or '\\' in name or ':' in name:return False
    parts=p.parts
    if name in ROOT_FILES or name in DBS or name=='aoxiang/jobs.sqlite3.guard':return True
    if parts[0]=='export_receipts':return len(parts)==2 and bool(re.fullmatch('[a-f0-9]{32}\\.json',parts[1]))
    if parts[0]=='warehouse_catalogs':return p.suffix=='.json'
    if parts[0]=='migration-assets':return len(parts)==3 and bool(re.fullmatch(r'[a-f0-9]{64}',parts[1])) and p.suffix.lower() in SUFFIXES
    if len(parts)>=3 and parts[:2]==('aoxiang','component-state'):
        excluded={'config','recovery','temporary','logs','browser','profiles','profile','user-data','Cache','Code Cache','node_modules'}
        return (len(parts)==3 and parts[2] in STATE_FILES) or (len(parts)>3 and not set(parts[2:-1])&excluded and p.suffix.lower() in SUFFIXES|{'.json','.html','.png','.txt'})
    if len(parts)>=2 and parts[0] in ('jst_catalog','jst_catalog_sync'):
        if len(parts)==4 and parts[1]=='allocation':return bool(re.fullmatch('[a-f0-9]{32}',parts[2])) and parts[3] in ('原生实配.xlsx','原生实配.xls','receipt.json')
        return (len(parts)==2 and parts[1] in JST_FILES) or (parts[1]=='downloads' and p.suffix.lower() in SUFFIXES|{'.json'})
    return False


def component_artifact(name):
    parts=PurePosixPath(name).parts
    return len(parts)>=4 and parts[:2]==('aoxiang','component-state') and parts[2] in STATE_DIRS and owned(name)


def _native_template_receipt(path):
    if path.suffix.lower()!='.json':return False
    if path.name=='latest.json':tenant=path.parent
    elif path.parent.name=='获取记录':tenant=path.parent.parent
    else:return False
    return tenant.parent.name=='采购单' and tenant.parent.parent.name=='模板'

def tree(root):
    root=Path(root).resolve();result=[]
    for folder,dirs,files in os.walk(root,followlinks=False):
        parent=Path(folder);parts=parent.relative_to(root).parts
        def include(name):
            if not parts:return name in {'warehouse_catalogs','aoxiang','jst_catalog','jst_catalog_sync','migration-assets','export_receipts'}
            if parts==('aoxiang',):return name=='component-state'
            if parts in (('jst_catalog',),('jst_catalog_sync',)):return name in ('downloads','allocation')
            return name not in {'config','recovery','temporary','logs','browser','profiles','profile','user-data','Cache','Code Cache','node_modules'}
        dirs[:]=[n for n in dirs if include(n) and not (parent/n).is_symlink() and not (parent/n).is_junction()]
        for name in files:
            path=parent/name
            if path.is_symlink():continue
            if owned(path.relative_to(root).as_posix()):result.append(path)
    return sorted(result)

def _readonly(path,*,standalone=False):
    path=Path(path).resolve()
    sidecar=any(io_path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal'))
    if sidecar and standalone:raise ValueError('暂存数据库带有未列入包的日志文件：'+path.name)
    return sqlite3.connect(path.as_uri()+'?mode=ro'+('' if sidecar else '&immutable=1'),uri=True)


@contextmanager
def database_phase(name, phase):
    try:
        yield
    except (OSError, sqlite3.DatabaseError, ValueError) as exc:
        raise ValueError(f'{name} · {phase}：{exc}') from exc


def writer_options(name):
    # Older recovery packages may contain the pre-version batch table layout.
    return {'workflow': name == WORKFLOW_DB, 'legacy_workflow': name == WORKFLOW_DB}


def check_database_formats(root, names=DBS, *, phase='检查资料库格式', standalone=False, cancel=None):
    """Reject incompatible copies before decoding snapshots or cloning the target."""
    for name in sorted(names):
        checkpoint(cancel)
        path = Path(root)/name
        if path.is_file():
            with database_phase(name, phase), closing(_readonly(path, standalone=standalone)) as db:
                db.execute('BEGIN')
                workbench_writer.validate_format(db, **writer_options(name))


def verify_database(path,*,main=False,cancel=None,progress=lambda _:None,standalone=False):
    from storage_maintenance import verify,verify_integrity
    checkpoint(cancel)
    with closing(_readonly(path,standalone=standalone)) as db:
        db.execute('BEGIN')
        if main:
            verify(db,progress,cancel)
            verify_originals(db,cancel)
        else:verify_integrity(db,'数据库完整性校验失败：'+Path(path).name)


def db_copy(source,target,*,main=False,cancel=None,progress=lambda _:None,observe_block=None):
    target.parent.mkdir(parents=True,exist_ok=True)
    if main:
        from storage_maintenance import backup
        value=backup(source,target,progress,cancel,observe_block=observe_block)
        with closing(_readonly(target)) as db:verify_originals(db,cancel)
        return value
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(target)) as dst:
        with measure('migration.sqlite.copy'):src.backup(dst,pages=1024,progress=lambda *_:checkpoint(cancel))
        with measure('migration.verify.sqlite'):
            if dst.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('数据库完整性校验失败：'+Path(source).name)
    return {}

def verify_originals(db,cancel=None):
    with measure('migration.verify.originals'):
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('source_files','purchase_files'):
            if table not in tables:continue
            for rowid,sha in db.execute('SELECT rowid,sha FROM '+table):
                h=hashlib.sha256()
                with db.blobopen(table,'content',rowid,readonly=True) as blob:
                    while data:=blob.read(512*1024):checkpoint(cancel);h.update(data)
                if h.hexdigest()!=sha:raise ValueError('库内原件摘要校验失败：'+table+' / '+str(sha))

def info(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")};counts={}
        for table in ('normal_orders','normal_revisions','normal_work_revisions','warehouse_execution_heads','warehouse_execution_revisions','warehouse_execution_retirements','jobs','lifecycle_routes','lifecycle_versions','purchase_documents','purchase_versions','jst_generations','jst_baselines','source_files','stores','presets','deleted_order_tokens','material_requests','material_batches','material_retired_stock'):
            if table in tables:counts[table]=db.execute('SELECT count(*) FROM '+table).fetchone()[0]
    return counts

def _add_file_references(value,result):
    if isinstance(value,dict):
        for v in value.values():_add_file_references(v,result)
    elif isinstance(value,list):
        for v in value:_add_file_references(v,result)
    elif isinstance(value,str) and len(value)<32768 and Path(value).is_absolute():
        path=Path(value)
        if path.suffix.lower() in SUFFIXES or _native_template_receipt(path):result.add(value)


@measure('migration.export.references')
def referenced_files(root,dbpath,cancel,*,checked_blocks=(),references=()):
    """Inspect all original reference locations, including unreferenced chunks."""
    result=set(references)
    def scan(value):_add_file_references(value,result)
    for path in tree(root):
        checkpoint(cancel)
        if path.suffix=='.json' and path.stat().st_size<32*1024**2:
            scan(json.loads(path.read_text('utf-8-sig')))
    with closing(sqlite3.connect(Path(dbpath).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'snapshot_chunks' in tables:
            import work_repository as wr
            for key, in db.execute('SELECT hash FROM snapshot_chunks'):
                checkpoint(cancel)
                if key not in checked_blocks:
                    raw=db.execute('SELECT data FROM snapshot_chunks WHERE hash=?',(key,)).fetchone()[0]
                    scan(wr.loads(zlib.decompress(raw)))
        for table in ('purchase_versions','lifecycle_versions'):
            if table in tables:
                for raw, in db.execute('SELECT payload FROM '+table):
                    checkpoint(cancel)
                    if isinstance(raw,str):scan(json.loads(raw))
    for name in DBS-{'workbench.sqlite3'}:
        path=Path(root)/name
        if not path.is_file():continue
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                quoted='"'+table.replace('"','""')+'"'
                cols={r[1] for r in db.execute('PRAGMA table_info('+quoted+')')}&{'payload','command','context','record'}
                for col in cols:
                    for raw, in db.execute('SELECT "'+col+'" FROM '+quoted):
                        checkpoint(cancel)
                        if isinstance(raw,str):scan(json.loads(raw))
    return result

@measure('migration.export.total')
def export(root,destination,progress=lambda _:None,cancel=None,*,catalog_state=None,selection=None):
    from version_info import VERSION,MODEL_VERSION
    from export_progress import RowProgress
    checkpoint(cancel)
    progress('正在清点迁移资料并检查目标磁盘空间…')
    root=validate_root(root);target=Path(destination).resolve()
    if target.exists() or target.suffix.lower()!='.zip':raise ValueError('请选择尚不存在的.zip迁移包')
    if target.is_relative_to(root):raise ValueError('迁移包请保存到应用资料目录之外')
    check_database_formats(root,phase='导出前检查资料库格式',cancel=cancel)
    _check_operating_dependencies(root)
    sources=tree(root)
    if root/'workbench.sqlite3' not in sources:raise ValueError('没有完整订单库，不能生成空迁移包')
    target.parent.mkdir(parents=True,exist_ok=True)
    try:
        resource_check(target.parent,sum(p.stat().st_size for p in sources)*2)
    except Cancelled as exc:
        # Capacity errors must reach the failure dialog. Only an explicit
        # cancellation should close the export silently.
        checkpoint(cancel)
        raise ValueError(f'{exc}\n迁移包保存目录 {target.parent}') from exc
    checkpoint(cancel)
    temp=target.with_name('.migration-'+uuid.uuid4().hex+'.zip')
    try:
        with tempfile.TemporaryDirectory(prefix='orders-',dir=target.parent) as working,ExitStack() as stack:
            work=Path(working);entries=[];external={};missing=[];checked_blocks=set();references=set()
            def observe_block(key,raw):
                if key not in checked_blocks:
                    from snapshot_json import loads
                    _add_file_references(loads(raw),references);checked_blocks.add(key)
            from catalog_migration import freeze
            progress('正在核对本地任务状态，准备复制订单库…')
            catalogs={name:freeze(root,stack,catalog_state if name=='jst_catalog_sync' else None,folder_name=name)
                      for name in ('jst_catalog_sync','jst_catalog')}
            # Freeze writers in every included SQLite file before the first copy.
            # Independent read-only connections can then use SQLite backup in
            # rollback-journal or WAL mode without copying a live WAL file.
            for path in sources:
                if path.relative_to(root).as_posix() in DBS:
                    name=path.relative_to(root).as_posix()
                    db=stack.enter_context(closing(workbench_writer.connect(path, timeout=1, **writer_options(name))))
                    db.execute('BEGIN IMMEDIATE')
            for path in sources:
                checkpoint(cancel);name=path.relative_to(root).as_posix();dest=work/name;dest.parent.mkdir(parents=True,exist_ok=True);progress('留存：'+name)
                catalog=catalogs.get(path.relative_to(root).parts[0])
                if catalog is not None and path.name=='jobs.json' and len(path.relative_to(root).parts)==2:atomic_json(dest,catalog)
                elif catalog is not None and path.name=='store.guard.json' and len(path.relative_to(root).parts)==2:atomic_json(dest,{'schemaVersion':1,'storeId':catalog['storeId']})
                elif name in DBS:db_copy(path,dest,main=name=='workbench.sqlite3',cancel=cancel,progress=progress,observe_block=observe_block)
                else:
                    before=file_hash(path);shutil.copyfile(path,dest)
                    if file_hash(dest)!=before or file_hash(path)!=before:raise ValueError('文件在导出期间变化，请安全停止原任务后重试：'+name)
                entries.append({'path':name,'size':dest.stat().st_size,'sha256':file_hash(dest)});external[str(path)]=name
            prior_map=root/'迁入原文件映射.json'
            if prior_map.is_file():
                previous=json.loads(prior_map.read_text('utf-8'));included={e['path'] for e in entries}
                for old,relative in previous.get('paths',{}).items():
                    if relative in included and owned(relative):external[old]=relative
            progress('正在从订单及快照查找原件引用…')
            pending=deque(sorted(referenced_files(work,work/'workbench.sqlite3',cancel,checked_blocks=checked_blocks,references=references)))
            seen=set()
            while pending:
                value=pending.popleft()
                if value in seen:continue
                seen.add(value)
                if value in external:continue
                path=Path(value)
                if path.is_relative_to(root) and path in sources:continue
                if not path.is_file() or path.is_symlink():missing.append(value);continue
                sha=file_hash(path)
                template=_native_template_receipt(path)
                if template:
                    if path.stat().st_size>=32*1024**2:raise ValueError('翱象采购模板回执超过可核验大小：'+path.name)
                    raw=path.read_bytes()
                    if hashlib.sha256(raw).hexdigest()!=sha:raise ValueError('翱象采购模板回执在导出期间变化：'+path.name)
                    receipt=json.loads(raw.decode('utf-8-sig'))
                    if not isinstance(receipt,dict) or receipt.get('format')!=1:raise ValueError('翱象采购模板回执格式无效：'+path.name)
                    linked=set();_add_file_references(receipt,linked);pending.extend(sorted(linked-seen))
                directory='aoxiang/component-state/assets/migration-originals' if template else 'migration-assets'
                name=directory+'/'+sha+'/'+path.name;dest=work/name;dest.parent.mkdir(parents=True,exist_ok=True)
                if not dest.exists():
                    shutil.copyfile(path,dest)
                    if file_hash(dest)!=sha or file_hash(path)!=sha:raise ValueError('外部原文件在导出期间变化，未生成迁移包')
                    entries.append({'path':name,'size':dest.stat().st_size,'sha256':sha})
                external[value]=name
            manifest={'format':FORMAT,'created':now(),'app_version':VERSION,'model_version':MODEL_VERSION,'storage':2,
                'scope':'全部本地订单、全部修订、关联单据、原件、库存分配、平台关联与防重事实、草稿、参数及清单；不按当前页筛选',
                'counts':info(work/'workbench.sqlite3'),'entries':entries,'external_map':external,'missing_external':missing,
                'excluded':'浏览器登录、机器连接配置、凭据、AI密钥、独立缺货率分析、缓存及旧备份'}
            material=any(manifest['counts'].get(table) for table in ('material_requests','material_batches','material_retired_stock'))
            if material:manifest['format']=MATERIAL_FORMAT
            if selection is not None:
                manifest.update(format=MATERIAL_SELECTION_FORMAT if material else SELECTION_FORMAT,selection=selection,scope='指定订单及完整关联单，仅供合并导入')
                _validate_selection(work/'workbench.sqlite3',manifest)
            progress('正在压缩迁移包…')
            with measure('migration.export.pack'),zipfile.ZipFile(temp,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=3,allowZip64=True) as book:
                book.writestr('manifest.json',encoded(manifest))
                for index,entry in enumerate(entries):
                    checkpoint(cancel)
                    name=entry['path']
                    progress(RowProgress('正在压缩 '+name,index,len(entries)))
                    book.write(work/name,name)
            checkpoint(cancel)
            progress('正在核验迁移包摘要，随后保存…')
            checksum=file_hash(temp)
            checkpoint(cancel)
            from export_files import publish_new
            publish_new(temp,target)
        return {'path':str(target),'sha256':checksum,'manifest':manifest}
    finally:temp.unlink(missing_ok=True)

def _selection_ids(value):
    selection=value.get('selection')
    if not isinstance(selection,dict):raise ValueError('所选订单清单缺失')
    def ids(key):
        rows=selection.get(key)
        if not isinstance(rows,list) or not rows or any(not isinstance(oid,str) or not oid for oid in rows) or len(set(rows))!=len(rows):
            raise ValueError('所选订单清单身份无效')
        return set(rows)
    requested,included=ids('requested'),ids('included')
    if not requested<=included or value['counts'].get('normal_orders')!=len(included):raise ValueError('所选订单清单范围不完整')
    return included


def _validate_selection(dbpath,value):
    included=_selection_ids(value)
    with closing(_readonly(dbpath,standalone=True)) as db:
        actual={row[0] for row in db.execute('SELECT oid FROM normal_orders')}
    if actual!=included:raise ValueError('所选订单清单与库内订单不一致')


def manifest(path):
    with zipfile.ZipFile(path) as book:
        names=book.namelist()
        if len(names)!=len(set(names)) or len(names)>50001:raise ValueError('迁移包条目重复或数量异常')
        if 'manifest.json' not in names or book.getinfo('manifest.json').file_size>16*1024**2:raise ValueError('迁移包清单缺失或过大')
        value=json.loads(book.read('manifest.json'))
        if value.get('format') not in (FORMAT,MATERIAL_FORMAT,*SELECTION_FORMATS) or value.get('storage')!=2:raise ValueError('迁移包格式或存储版本不兼容')
        if value['format'] in SELECTION_FORMATS:_selection_ids(value)
        from version_info import VERSION
        if tuple(map(int,value['app_version'].split('.')))>tuple(map(int,VERSION.split('.'))):raise ValueError('迁移包来自更高版本，请先升级补货助手')
        entries=value['entries'];paths=[e['path'] for e in entries]
        if len(paths)!=len({p.casefold() for p in paths}) or set(names)!=set(paths)|{'manifest.json'} or 'workbench.sqlite3' not in paths:raise ValueError('迁移包文件集合不完整或有重复条目')
        for entry in entries:
            name=entry['path'];meta=book.getinfo(name)
            if not owned(name) or meta.file_size!=entry['size'] or not re.fullmatch('[0-9a-f]{64}',entry['sha256']):raise ValueError('迁移包路径、大小或摘要无效：'+name)
            if meta.external_attr>>16 & 0o170000==0o120000:raise ValueError('迁移包不允许链接文件')
        for old,new in value.get('external_map',{}).items():
            if not Path(old).is_absolute() or new not in paths or not owned(new):raise ValueError('原文件迁移映射无效')
    return value

@measure('migration.prepare.total')
def prepare(root,package,progress=lambda _:None,cancel=None,*,mode='replace'):
    if mode not in ('replace','merge'):raise ValueError('未知的订单导入方式')
    root=validate_root(root)
    if mode=='replace':_check_operating_dependencies(root,replacing=True)
    check_database_formats(root, phase='本机资料库格式预检', cancel=cancel)
    require_closed(root,progress,cancel)
    package=Path(package).resolve()
    with measure('migration.prepare.package'):
        identity=package.stat()
        value=manifest(package)
    if mode=='replace' and value['format'] in SELECTION_FORMATS:raise ValueError('这是所选订单迁移包，请使用「合并导入订单」')
    resource_check(root.parent,sum(e['size'] for e in value['entries'])*2)
    nonce=uuid.uuid4().hex;stage=root.with_name('.'+root.name+'.order-import-'+nonce)
    stage_io=io_path(stage);stage_io.mkdir()
    try:
        with measure('migration.prepare.unpack'),zipfile.ZipFile(package) as book:
            def unpack_order(entry):
                name=entry['path']
                if name==WORKFLOW_DB:return 0
                if name==MAIN_DB:return 1
                return 2 if name in DBS else 3
            for entry in sorted(value['entries'], key=unpack_order):
                name=entry['path']
                checkpoint(cancel);target=stage_io/name;target.parent.mkdir(parents=True,exist_ok=True);h=hashlib.sha256();size=0;progress('校验并准备：'+name)
                with book.open(name) as source,target.open('xb') as dst:
                    while block:=source.read(512*1024):checkpoint(cancel);h.update(block);size+=dst.write(block)
                    dst.flush();os.fsync(dst.fileno())
                if size!=entry['size'] or h.hexdigest()!=entry['sha256']:raise ValueError('迁移包内容校验失败：'+name)
                if name in DBS:
                    check_database_formats(stage,(name,),phase='来源资料库格式预检',standalone=True,cancel=cancel)
        with measure('migration.prepare.databases'):
            for entry in value['entries']:
                if entry['path'] in DBS:
                    verify_database(stage/entry['path'],main=entry['path']=='workbench.sqlite3',cancel=cancel,progress=progress,standalone=True)
            _check_operating_dependencies(stage)
            if value['format'] in SELECTION_FORMATS:_validate_selection(stage/'workbench.sqlite3',value)
        with measure('migration.prepare.package'):
            checksum=file_hash(package)
            current=package.stat()
            if (current.st_size,current.st_mtime_ns,current.st_ctime_ns,current.st_ino,current.st_dev)!=(identity.st_size,identity.st_mtime_ns,identity.st_ctime_ns,identity.st_ino,identity.st_dev) or manifest(package)!=value:
                raise ValueError('迁移包在读取期间变化，未准备导入')
        contents={}
        for entry in value['entries']:contents.setdefault(entry['sha256'],[]).append(entry['path'])
        atomic_json(stage/'迁入原文件映射.json',{'version':1,'paths':value.get('external_map',{}),'contents':contents})
        plan={'root':str(root),'stage':str(stage),'backup':str(root.with_name(root.name+'.订单导入备份-'+nonce)),
                'new':str(root.with_name('.'+root.name+'.order-new-'+nonce)),'nonce':nonce,'package':str(package),'package_sha256':checksum,'manifest':value}
        if mode=='merge':
            from order_merge import inspect
            plan['mode']='merge'
            with measure('migration.prepare.compare'):plan['merge_report']=inspect(stage,root,progress,cancel)
        from migration_status import record
        record(plan,'PREPARED');return plan
    except BaseException:shutil.rmtree(stage_io);raise

def checked_plan(plan):
    root=validate_root(plan['root']);nonce=plan['nonce']
    if not re.fullmatch('[a-f0-9]{32}',nonce):raise ValueError('导入操作身份无效')
    expected={'stage':'.'+root.name+'.order-import-'+nonce,'new':'.'+root.name+'.order-new-'+nonce,'backup':root.name+'.订单导入备份-'+nonce}
    for key,name in expected.items():
        path=Path(plan[key]).absolute()
        if path.parent.resolve()!=root.parent or path.name!=name or path.is_symlink() or path.exists() and path.is_junction():raise ValueError('导入工作目录已变化，未操作')
    return root

def discard(plan):
    checked_plan(plan);stage=io_path(plan['stage'])
    from migration_status import latest,record
    value=latest(plan['root'])
    if not value or value['nonce']!=plan['nonce'] or value['state']!='COMPLETED':record(plan,'CANCELLED')
    if stage.exists():shutil.rmtree(stage)


def verify_stage(stage,entries):
    directory=io_path(stage).resolve(strict=True)
    for entry in entries:
        name=entry['path']
        path=directory/name
        if not owned(name) or not path.resolve().is_relative_to(directory):
            raise ValueError('准备的迁入路径无效，原资料保持：'+name)
        if not path.is_file() or path.stat().st_size!=entry['size']:
            raise ValueError('准备的迁入文件缺失或变化，原资料保持：'+name)
        if name in DBS and any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
            raise ValueError('暂存数据库出现未列入包的日志文件，原资料保持：'+name)
    check_database_formats(Path(stage),(e['path'] for e in entries if e['path'] in DBS),
                           phase='复核来源资料库格式',standalone=True)
    for entry in entries:
        if file_hash(directory/entry['path'])!=entry['sha256']:
            raise ValueError('准备的迁入文件缺失或变化，原资料保持：'+entry['path'])

def _task_evidence(db, tables):
    """Fingerprint original task identities and receipts separately from pause fields."""
    proof=hashlib.sha256()
    for table, mutable in tables.items():
        columns=[row[1] for row in db.execute(f'PRAGMA table_info({table})') if row[1] not in mutable]
        if columns:
            fields=','.join('"'+name.replace('"','""')+'"' for name in columns)
            proof.update(encoded([table,columns]).encode('utf-8')+b'\n')
            for row in db.execute(f'SELECT {fields} FROM {table} ORDER BY rowid'):
                proof.update(encoded(row).encode('utf-8')+b'\n')
    return proof.digest()


def pause_imported(root):
    """Pause dispatch, preserve original states/receipts in a migration audit."""
    root=Path(root)
    check_database_formats(root,phase='迁入副本暂停前核对格式')
    audit=[]
    def pause(db,table,active):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",(table,)).fetchone():return
        marks=','.join('?' for _ in active)
        for ident,old,raw in db.execute(f'SELECT id,state,payload FROM {table} WHERE state IN ({marks})',active).fetchall():
            value=json.loads(raw);audit.append({'table':table,'id':ident,'state':old});value['state']='PAUSED';value['migration_paused']=True
            db.execute(f'UPDATE {table} SET state=?,payload=? WHERE id=?',('PAUSED',encoded(value),ident))
            saved=db.execute(f'SELECT state,payload FROM {table} WHERE id=?',(ident,)).fetchone()
            if not saved or saved[0]!='PAUSED' or json.loads(saved[1])!=value:
                raise ValueError(f'{table} 原任务 {ident} 的状态或回执未能完整保留')

    def disable(db,table,*,clear_next=False):
        for ident,raw in db.execute(f'SELECT id,payload FROM {table}').fetchall():
            value=json.loads(raw)
            if not value.get('enabled'):continue
            audit.append({'table':table,'id':ident,'enabled':True})
            value['enabled']=False
            if clear_next:value['next_at']=None
            timing=',next_at=NULL' if table=='timed_plans' else ''
            db.execute(f'UPDATE {table} SET payload=?{timing} WHERE id=?',(encoded(value),ident))
            saved=db.execute(f'SELECT payload FROM {table} WHERE id=?',(ident,)).fetchone()
            if not saved or json.loads(saved[0])!=value:
                raise ValueError(f'{table} 原计划 {ident} 的任务关联或回执未能完整保留')

    main_evidence={
        'jst_tasks':{'status','message'}, 'jst_batches':{'status','epoch'}, 'jst_steps':(),
        'jst_auto_orders':{'workbook'}, 'jst_auto_order_history':{'workbook'},
        'jst_cancellations':(), 'jst_cancellation_holds':(),
        'warehouse_actions':(), 'warehouse_action_receipts':(),
        'warehouse_fact_uses':(), 'purchase_dispatch_guards':(),
    }
    with database_phase(MAIN_DB,'暂停迁入任务并核验原回执'), workbench_writer.transaction(root/MAIN_DB,create=True) as db:
        proof=_task_evidence(db,main_evidence)
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'jst_tasks' in tables:
            audit.extend({'table':'jst_tasks','id':r[0],'state':r[1]} for r in db.execute("SELECT task,status FROM jst_tasks WHERE status IN ('pending','prepared')"))
            db.execute("UPDATE jst_tasks SET status='paused',message='迁入后已暂停；请在原分配批次核对并继续' WHERE status IN ('pending','prepared')")
        if 'jst_fulfillment_preferences' in tables:
            audit.extend({'table':'jst_fulfillment_preferences','id':1,'enabled':True} for _ in db.execute('SELECT 1 FROM jst_fulfillment_preferences WHERE enabled=1'))
            db.execute('UPDATE jst_fulfillment_preferences SET enabled=0 WHERE enabled<>0')
        if 'jst_batches' in tables:
            audit.extend({'table':'jst_batches','id':r[0],'state':r[1]} for r in db.execute("SELECT batch_id,status FROM jst_batches WHERE status='active'"))
            db.execute("UPDATE jst_batches SET status='paused',epoch=epoch+1 WHERE status='active'")
        pause(db,'scheduled_runs',('QUEUED','RUNNING','PAUSING'))
        if 'special_tickets' in tables:
            audit.extend({'table':'special_tickets','id':p,'wave':w,'state':'等待'} for p,w in db.execute("SELECT plan,wave FROM special_tickets WHERE state='等待'"))
            db.execute("UPDATE special_tickets SET state='待复核',message='完整迁入后暂停，请复核原票据' WHERE state='等待'")
        if 'special_settings' in tables:
            audit.extend({'table':'special_settings','id':k,'enabled':True} for k, in db.execute('SELECT kind FROM special_settings WHERE enabled=1'))
            db.execute('UPDATE special_settings SET enabled=0 WHERE enabled<>0')
        if 'scheduled_arrangements' in tables:disable(db,'scheduled_arrangements',clear_next=True)
        if proof!=_task_evidence(db,main_evidence):
            raise ValueError('暂停时原任务号、已受理回执或防重记录发生变化')
        for table,column,active in (
            ('jst_tasks','status',('pending','prepared')),
            ('jst_batches','status',('active',)),
            ('special_tickets','state',('等待',)),
            ('special_settings','enabled',(1,)),
            ('jst_fulfillment_preferences','enabled',(1,)),
        ):
            if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE {column} IN ('+','.join('?' for _ in active)+') LIMIT 1',active).fetchone():
                raise ValueError(f'{table} 仍有未暂停的迁入任务')
    timed=root/'timed_reports.sqlite3'
    if timed.is_file():
        with database_phase(timed.name,'暂停迁入任务并核验原回执'), workbench_writer.transaction(timed) as db:
            pause(db,'timed_runs',('QUEUED','RUNNING','WAITING'))
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='timed_plans'").fetchone():
                raise ValueError('定时导出计划资料结构不完整')
            disable(db,'timed_plans',clear_next=True)
    workflows=root/WORKFLOW_DB
    if workflows.is_file():
        with database_phase(WORKFLOW_DB,'暂停翱象批次并核验原回执'), \
                workbench_writer.transaction(workflows,**writer_options(WORKFLOW_DB)) as db:
            proof=_task_evidence(db,{'ax_workflow_events':()})
            pause(db,'ax_workflows',('QUEUED','RUNNING','YIELDED'))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='ax_schedules'").fetchone():
                disable(db,'ax_schedules')
            if proof!=_task_evidence(db,{'ax_workflow_events':()}):
                raise ValueError('暂停时翱象原批次事件或已受理回执发生变化')
    atomic_json(root/'订单迁入暂停记录.json',{'at':now(),'paused':audit,'notice':'平台请求、回执、防重事实保持；迁入后不自动继续，先核验连接与原平台结果。'})

def journal(root):return root.parent/('.'+root.name+'.order-import.json')

def _recover(root):
    root=validate_root(root);path=journal(root)
    if not path.exists():return None
    plan=json.loads(path.read_text('utf-8'));checked_plan(plan)
    if Path(plan['root']).resolve()!=root:raise ValueError('订单导入恢复目录不一致')
    backup=Path(plan['backup']);receipt=root/'订单迁入完成.json'
    completed=json.loads(receipt.read_text('utf-8')) if receipt.is_file() else {}
    if completed.get('nonce')==plan['nonce']:
        result={'state':'COMPLETED','backup':str(backup)}
        if completed.get('mode')=='merge':
            result.update(mode='merge',counts=completed['report']['counts'],report=str(root/'order-merge-reports'/(plan['nonce']+'.json')))
        from migration_status import record
        record(plan,'COMPLETED',result=result);path.unlink();return result
    if backup.exists():
        if root.exists():
            failed=root.with_name('.'+root.name+'.order-failed-'+plan['nonce'])
            if failed.exists():raise ValueError('导入恢复证据目录已存在，请保留现场')
            root.rename(failed)
        backup.rename(root)
    result={'state':'ROLLED_BACK','root':str(root)}
    from migration_status import record
    record(plan,'FAILED',phase='REPLACING',error=RuntimeError('目录替换未完成，已恢复原库；迁入材料和替换工作目录保留'),result=result)
    path.unlink();return result


def recover(root):
    root=validate_root(root)
    if not journal(root).exists():return None
    from application_reset import _exclusive
    with _exclusive(root):return _recover(root)

def restore_export_receipts(new,final_root):
    """Only the machine database path changes; signed order facts stay exact."""
    for file in (new/'export_receipts').glob('*.json'):
        value=json.loads(file.read_text('utf-8'))
        if value.get('schema')!=1 or value.get('id')!=file.stem or not isinstance(value.get('files'),list):raise ValueError('迁入导出恢复回执格式无效：'+file.name)
        value['database']=str(final_root/'workbench.sqlite3');atomic_json(file,value)


def _apply(plan):
    """Only after accepted GUI close; never deletes the target backup."""
    root=checked_plan(plan);stage=Path(plan['stage']);backup=Path(plan['backup']);new=Path(plan['new'])
    if plan['manifest']['format'] in SELECTION_FORMATS:raise ValueError('所选订单迁移包只能合并导入')
    from application_reset import _exclusive,_check_other_processes
    if not stage.is_dir() or backup.exists() or new.exists():raise ValueError('导入准备或目标目录已变化，原资料未替换')
    check_database_formats(root,phase='复核本机资料库格式')
    with measure('migration.apply.revalidate'):verify_stage(stage,plan['manifest']['entries'])
    root_io,stage_io,new_io=map(io_path,(root,stage,new))
    with _exclusive(root):
        from migration_status import record,reporter
        record(plan,'APPLYING',phase='WAITING_LOCKS')
        _check_other_processes();require_closed(root)
        _check_operating_dependencies(root,replacing=True)
        _check_operating_dependencies(stage)
        resource_check(root.parent,sum(p.stat().st_size for p in root_io.rglob('*') if p.is_file()))
        from catalog_migration import local_connections,restore as restore_catalog
        catalog_local=local_connections(root)
        connections=[]
        try:
            for name in sorted(DBS):
                file=root/name
                if not file.exists():continue
                with database_phase(name,'复核本机写入锁及格式，资料未替换'):
                    db=workbench_writer.connect(file,timeout=.3,**writer_options(name))
                    connections.append(db);db.execute('BEGIN EXCLUSIVE')
        finally:
            for db in connections:db.close()
        # Keep all target-local connection/analysis/preferences; replace only
        # the explicitly owned order area. The old whole directory is backed up.
        def ignore(folder,names):
            ignored=[]
            for name in names:
                p=Path(folder)/name;relative=p.relative_to(root_io).as_posix()
                if p.is_symlink() or p.is_junction():raise ValueError('目标资料含链接，未迁入')
                if p.is_file() and (owned(relative) or relative in DERIVED or relative in {db+suffix for db in DBS|DERIVED for suffix in ('-wal','-shm','-journal')}):ignored.append(name)
            return ignored
        record(plan,'APPLYING',phase='COPYING')
        from export_progress import RowProgress
        copy_progress=reporter(plan,'COPYING')
        with measure('migration.apply.copy_local'):copy_local_tree(root,new,ignore=ignore)
        try:
            with measure('migration.apply.write'):
                entries=plan['manifest']['entries']
                for index,entry in enumerate(entries):
                    copy_progress(RowProgress('放入已校验的迁入文件',index,len(entries)))
                    target=new_io/entry['path'];target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(stage_io/entry['path'],target)
                shutil.copyfile(stage/'迁入原文件映射.json',new/'迁入原文件映射.json')
                record(plan,'APPLYING',phase='PAUSING_TASKS')
                pause_imported(new)
                record(plan,'APPLYING',phase='FINAL_CHECK')
                for entry in entries:
                    name=entry['path']
                    if name in ('aoxiang/jobs.sqlite3','aoxiang/component-state/state.sqlite'):
                        with database_phase(name,'核验原请求、回执及防重账本'):
                            if file_hash(new_io/name)!=entry['sha256']:
                                raise ValueError('迁入副本摘要与原账本不一致')
                restore_catalog(new,root,plan['manifest'],catalog_local)
                restore_export_receipts(new,root)
            atomic_json(new/'订单迁入完成.json',{'nonce':plan['nonce'],'at':now(),'package_sha256':plan['package_sha256'],'backup':str(backup),'scope':plan['manifest']['scope']})
            record(plan,'APPLYING',phase='REPLACING');atomic_json(journal(root),plan)
            with measure('migration.apply.switch'):root.rename(backup);new.rename(root)
        except BaseException:
            if journal(root).exists():_recover(root)
            raise
        result=_recover(root);discard(plan);return result


def apply(plan):
    from migration_status import record,latest
    checked_plan(plan);record(plan,'APPLYING',phase='VALIDATING')
    try:
        with measure('migration.apply.total'):
            if plan.get('mode')=='merge':
                from order_merge_migration import apply as merge_apply
                return merge_apply(plan)
            if plan.get('mode','replace')!='replace':raise ValueError('未知的订单导入方式')
            return _apply(plan)
    except BaseException as exc:
        value=latest(plan['root'])
        if value and value['nonce']==plan['nonce'] and value['state']=='COMPLETED':
            record(plan,'COMPLETED',phase='CLEANUP_PENDING',error=exc,result=value['result']);return value['result']
        record(plan,'FAILED',phase=value.get('phase','APPLYING') if value else 'APPLYING',error=exc)
        raise
