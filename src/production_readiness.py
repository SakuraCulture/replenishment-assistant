"""Read the installed environment using existing production configuration and facts."""
from collections import namedtuple
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3

import export_settings
import replenishment_plans
from runtime_support import checkpoint
from store_defaults import decode
from warehouse_catalog import (Repository as Catalogs, WAREHOUSES, execution_warning,
                               stock_publication_warning)
from work_repository import loads, read_connection

Check = namedtuple('Check', 'name state scope detail repair')
READY = '可以作业'
PARTIAL = '部分可作业'
CONFIG = '需补充配置'
BLOCKED = '执行阻断'
ERRORS = (OSError, ValueError, TypeError, KeyError, sqlite3.Error)


def backup_check(path, progress=lambda _: None, cancel=None):
    """Read a candidate in place. This check never opens it for mutation."""
    checkpoint(cancel)
    with closing(read_connection(path, timeout=.3)) as db:
        if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('备份未通过 SQLite 完整性校验')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('orders','stores','normal_orders')").fetchone():
            raise ValueError('所选文件缺少补货助手业务表')
    return Path(path).name


def check(path, folder, documents, platform, version, running=0, progress=lambda _: None, cancel=None):
    path, folder = Path(path).resolve(), Path(folder).resolve()
    rows = []

    def add(name, state, scope, detail, repair=''):
        rows.append(Check(name, state, scope, detail, repair))

    def check_section(title, scope, repair, run):
        checkpoint(cancel)
        progress(title)
        try:
            run()
        except ERRORS as error:
            add(title, CONFIG, scope, str(error), repair)

    add('应用版本', READY, '当前程序', version)
    for name, status in platform.items():
        ready, detail = status
        add(name, READY if ready else PARTIAL, '该平台在线操作', detail, '连接检查／修复')

    defaults = {}
    uncertain = 0

    def database():
        nonlocal defaults, uncertain
        try:
            with closing(read_connection(path, timeout=.4)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'stores' in tables:
                    defaults = {code: decode(loads(value)) for code,value in db.execute('SELECT code,data FROM stores')}
                if 'jst_auto_orders' in tables:
                    uncertain = db.execute("""SELECT count(*) FROM jst_auto_orders
                        WHERE stage IN ('IMPORT_UNKNOWN','AUDIT_UNKNOWN')""").fetchone()[0]
            with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=.25)) as db:
                db.execute('BEGIN IMMEDIATE')
                db.rollback()
            add('本地业务库', READY, '本地工作台', '读取成功，已验证可以取得写入事务。')
        except sqlite3.OperationalError as error:
            code = getattr(error, 'sqlite_errorcode', 0)
            if (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                add('本地业务库', PARTIAL, '暂时等待写入锁', '已有作业正在使用数据库，稍后可以复查。', '后台作业中心')
            else:
                add('本地业务库', BLOCKED, '保存业务数据', str(error), '打开数据维护')
        except ERRORS as error:
            add('本地业务库', BLOCKED, '读取业务数据', str(error), '打开数据维护')
    database()

    profile = {}
    def directory():
        from store_profiles import Repository
        nonlocal profile
        snapshot = Repository(path).snapshot()
        profile = snapshot['directory']
        add('门店目录', READY if profile else CONFIG, '门店匹配', snapshot['directory_error'] or f'本地目录 {len(profile):,} 家。', '打开门店档案')
    check_section('门店目录', '门店匹配', '打开门店档案', directory)

    def catalogs():
        repo = Catalogs(folder)
        stock = repo.catalogs()
        total = len(set().union(*(set(data['items']) for data in stock.values())))
        add('商品目录', READY if total else CONFIG, '商品筛选和补货计算', f'当前双仓资料可组成 {total:,} 个商品编码。', '打开仓资料')
        for warehouse in WAREHOUSES:
            checkpoint(cancel)
            data = stock.get(warehouse)
            if not data or not data['items']:
                add(warehouse+'资料', CONFIG, warehouse+'作业', '需要导入或刷新本仓商品资料。', '打开仓资料')
                continue
            warning = execution_warning(data) or stock_publication_warning(data, cancel)
            detail = f"{len(data['items']):,} 款 · 版本 {data['revision']} · {data.get('updated') or data.get('imported') or '更新时间待核'}"
            add(warehouse+'资料', PARTIAL if warning else READY, warehouse+'作业', detail + ('\n'+warning if warning else ''), '打开仓资料')
    check_section('仓商品资料', '商品目录及分仓作业', '打开仓资料', catalogs)

    def store_settings():
        routes = Catalogs(folder).routes()
        expected = profile.keys() or defaults.keys()
        resolved = sum(bool(defaults.get(k, {}).get('ui', {}).get('primary') in WAREHOUSES or k in routes)
                       for k in expected)
        budget = sum(v.get('ui', {}).get('mode') in (1,2) for v in defaults.values())
        count = len(expected)
        add('门店供货关系', READY if count and resolved == count else CONFIG, '需要作业的门店',
            f'{resolved:,}／{count:,} 家有已保存的主仓线路或原供货关系。', '打开门店参数')
        add('门店补货参数', READY if defaults and all(k in defaults for k in expected) else CONFIG, '门店默认参数',
            f'{len(defaults):,} 家已保存门店默认配置。', '打开门店参数')
        plans = replenishment_plans.Repository(path).list() if path.is_file() else []
        add('默认预算与补货计划', READY if budget and plans else CONFIG, '复用经营配置',
            f'{budget:,} 家采用不限预算或明确金额，{len(plans):,} 个已保存补货计划。', '打开补货计划')
    check_section('供货与补货参数', '门店计划', '打开门店参数', store_settings)

    def exports():
        configured = export_settings.load(folder/export_settings.FILENAME)
        destination = export_settings.validate(configured or documents, writable=True)
        if not destination:
            raise ValueError('未取得可用输出目录')
        add('输出目录', READY, '签发、原件和报表输出', destination, '打开导出设置')
    check_section('输出目录', '签发、原件和报表输出', '打开导出设置', exports)

    def disk():
        free = shutil.disk_usage(folder).free
        size = path.stat().st_size if path.is_file() else 0
        wal = path.with_name(path.name+'-wal')
        needed = size + (wal.stat().st_size if wal.is_file() else 0)
        add('本地磁盘空间', READY if free > needed else BLOCKED, '数据库备份与升级',
            f'剩余 {free/1024**3:.2f} GB，当前数据库及 WAL 约 {needed/1024**3:.2f} GB。', '打开数据维护')
    check_section('本地磁盘空间', '备份与升级', '打开数据维护', disk)

    def recovery():
        from lifecycle_recovery import recent
        interrupted = sum(item['state'] != 'completed' for item in recent(path, cancel=cancel))
        queue = folder/'aoxiang/workflows.sqlite3'
        ax_pending = 0
        if queue.is_file():
            with closing(read_connection(queue, timeout=.25)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='ax_workflows'").fetchone():
                    ax_pending = db.execute("""SELECT count(*) FROM ax_workflows
                       WHERE state IN ('RUNNING','YIELDED','QUEUED','PAUSED','COMPLETED_WITH_ERRORS')""").fetchone()[0]
        add('任务恢复', PARTIAL if interrupted or uncertain or ax_pending else READY, '原作业',
            f'当前后台 {running} 项，单据保存待核 {interrupted} 项，聚水潭结果待核 {uncertain} 张，翱象未结束批次 {ax_pending} 个。',
            '后台作业中心')
    check_section('任务恢复', '原作业', '后台作业中心', recovery)

    def backup():
        candidates = [p for p in folder.glob(path.stem+'*before*.sqlite3') if p.is_file()]
        if not candidates:
            add('已有备份', CONFIG, '试运行及升级前备份', '数据目录中尚无升级前备份。可创建新副本或核验其他位置的备份。', '创建数据库备份')
            return
        latest = max(candidates,key=lambda p:p.stat().st_mtime)
        verified = backup_check(latest, progress, cancel)
        add('已有备份', READY, '已发现独立数据库副本', f'{verified} 可读取。升级前仍应保留现行数据及外部原件。', '创建数据库备份')
    check_section('已有备份', '试运行及升级前备份', '创建数据库备份', backup)
    return rows
