"""Merge only on a full target copy after safe application shutdown.

The source package is already verified by order_migration.prepare. No live
business file is edited here: a recoverable same-volume directory handoff
publishes the fully verified copy and retains the complete old root.
"""
from contextlib import ExitStack,closing,contextmanager
from pathlib import Path
from application_reset import _exclusive,_check_other_processes
from stockout_common import atomic_json,now,resource_check
import order_migration as migration
from migration_paths import io_path
from order_migration_browsers import copy_local_tree, require_closed
from io_stages import stage as measure
import workbench_writer


def prepare(root,package,progress=lambda _:None,cancel=None):
    return migration.prepare(root,package,progress,cancel,mode='merge')


@contextmanager
def _clone(root,new,progress):
    # Block existing writers while SQLite's own backup reads committed content.
    # A backup is required even if an otherwise clean source uses WAL mode.
    databases=[name for name in sorted(migration.DBS) if (root/name).is_file()]
    excluded=set(databases)|migration.DERIVED|{name+suffix for name in migration.DBS|migration.DERIVED for suffix in ('-wal','-shm','-journal')}
    root_io=io_path(root)
    def ignore(folder,names):
        result=[]
        for name in names:
            path=Path(folder)/name
            if path.is_symlink() or path.is_junction():raise ValueError('本机资料含链接，未合并；原资料保持')
            if path.relative_to(root_io).as_posix() in excluded:result.append(name)
        return result
    with ExitStack() as locks:
        for name in databases:
            with migration.database_phase(name,'核对本机写入锁及格式'):
                db=locks.enter_context(closing(workbench_writer.connect(root/name,timeout=.3,**migration.writer_options(name))))
                db.execute('BEGIN IMMEDIATE')
        progress('复制本机资料至独立合并副本；原目录保持')
        with measure('migration.apply.copy_local'):
            copy_local_tree(root,new,ignore=ignore)
            for name in databases:
                progress('备份并完整校验本机数据库：'+name)
                migration.db_copy(root/name,new/name,main=name=='workbench.sqlite3',progress=progress)
        yield locks


def apply(plan):
    root=migration.checked_plan(plan);stage=Path(plan['stage']);new=Path(plan['new']);backup=Path(plan['backup'])
    if plan.get('mode')!='merge' or not isinstance(plan.get('merge_report'),dict):raise ValueError('合并预览凭据缺失，未写入资料')
    if not stage.is_dir() or new.exists() or backup.exists():raise ValueError('合并工作目录已变化，原资料保持')
    migration.check_database_formats(root,phase='复核本机合并资料库格式')
    with measure('migration.apply.revalidate'):migration.verify_stage(stage,plan['manifest']['entries'])
    from migration_status import record,reporter
    from order_merge import merge
    with _exclusive(root):
        record(plan,'APPLYING',phase='WAITING_LOCKS');_check_other_processes();require_closed(root)
        resource_check(root.parent,sum(p.stat().st_size for p in io_path(root).rglob('*') if p.is_file())+sum(e['size'] for e in plan['manifest']['entries']))
        record(plan,'APPLYING',phase='COPYING')
        with _clone(root,new,reporter(plan,'COPYING')) as locks:
            record(plan,'APPLYING',phase='MERGING')
            with measure('migration.apply.write'):result=merge(stage,new,expected_report=plan['merge_report'],final_root=root,progress=reporter(plan,'MERGING'))
            # A second complete check is independent of graph insertion logic.
            record(plan,'APPLYING',phase='FINAL_CHECK')
            check_progress=reporter(plan,'FINAL_CHECK')
            with measure('migration.apply.final_check'):
                for name in sorted(migration.DBS):
                    path=new/name
                    if path.is_file():
                        migration.verify_database(path,main=name=='workbench.sqlite3',progress=check_progress)
            reports=new/'order-merge-reports';reports.mkdir(exist_ok=True)
            receipt={'nonce':plan['nonce'],'at':now(),'mode':'merge','package_sha256':plan['package_sha256'],'backup':str(backup),'scope':'只新增无冲突订单；完全重复跳过，冲突保留本机；不补齐、不覆写','report':result}
            atomic_json(reports/(plan['nonce']+'.json'),receipt)
            atomic_json(new/'订单迁入完成.json',receipt)
            # Drop SQLite handles only at the guarded directory handoff; the
            # instance lease remains exclusive until publication completes.
            locks.close()
            record(plan,'APPLYING',phase='REPLACING');atomic_json(migration.journal(root),plan)
            try:
                with measure('migration.apply.switch'):root.rename(backup);new.rename(root)
            except BaseException:
                if migration.journal(root).exists():migration._recover(root)
                raise
        value=migration._recover(root)
        value.update(mode='merge',counts=result['counts'],report=str(root/'order-merge-reports'/(plan['nonce']+'.json')))
        record(plan,'COMPLETED',result=value);migration.discard(plan)
        return value
