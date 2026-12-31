"""Stopped-workbench comparison against a complete pack. No launcher or conversion.

A clean inventory can qualify a *copy* for an old-binary drill. It cannot tell
whether the old program implements the new version contract. Never turn this
report into an automatic downgrade or retry.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import json
from pathlib import Path, PurePosixPath

from runtime_support import checkpoint
from .audit import cold, file_digest, ReviewRequired
from . import recovery


def _tables(db):
    return {t[0] for t in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def _guards(root, files, cancel):
    counts,holds=Counter(),Counter()
    with closing(cold(root/recovery.MAIN)) as db:
        names=_tables(db)
        for title,table in (('草稿','jobs'),('签发修订','normal_revisions'),('仓单修订','warehouse_execution_revisions'),
                            ('实配','jst_generations'),('占用','jst_reservations'),('版本回执','odc_receipts')):
            if table in names:
                counts[title]=db.execute('SELECT count(*) FROM '+table).fetchone()[0]
        if 'manual_runs' in names:
            # A saved daily draft supersedes its working receipts. A checkpoint
            # with an unchanged parent is still resumable by this generation,
            # even when every store finished but the UI did not save the draft.
            counts['手动计算记录']=db.execute('SELECT count(*) FROM manual_runs').fetchone()[0]
            n=db.execute("""SELECT count(*) FROM manual_runs m LEFT JOIN jobs j ON j.day=m.day
                            WHERE m.revision IS j.revision""").fetchone()[0]
            if n:
                holds['手动计算仍有未保存的接续记录，请在当前版本从文件操作恢复中断计算并核对保存']=n
        for table in ('jst_auto_orders','jst_auto_order_history'):
            if table in names:
                for stage,n in db.execute('SELECT stage,count(*) FROM '+table+' GROUP BY stage'):
                    if stage=='IMPORTED':counts['已关联聚水潭原单']+=n
                    elif stage!='PREVIEWED':holds['聚水潭原单未核清']+=n
        if 'daily_jst_original_reads' in names:
            n=db.execute("SELECT count(*) FROM daily_jst_original_reads WHERE outcome IS NOT 'DONE'").fetchone()[0]
            if n:holds['原单回查未完成']+=n
        if 'lifecycle_versions' in names:
            for stage,n in db.execute('SELECT stage,count(*) FROM lifecycle_versions GROUP BY stage'):
                if stage in ('payment','receipt'):
                    counts[{'payment':'实付版本','receipt':'实收版本'}[stage]]=n
            # Match the exact order/warehouse/revision, never settle by aggregate.
            n=db.execute("""SELECT count(*) FROM (SELECT DISTINCT oid,revision,warehouse FROM lifecycle_versions
                WHERE stage='jst_order' EXCEPT SELECT oid,revision,warehouse FROM lifecycle_versions
                WHERE stage='payment')""").fetchone()[0]
            if n:holds['聚水潭单已有记录，实付尚未逐单核实']+=n
        if 'purchase_dispatch_guards' in names:
            n=db.execute("SELECT count(*) FROM purchase_dispatch_guards WHERE state IS NOT 'CONSUMED'").fetchone()[0]
            if n:holds['采购提交凭据未核清']+=n
        if 'scheduled_runs' in names:
            for state,n in db.execute('SELECT state,count(*) FROM scheduled_runs GROUP BY state'):
                if state not in ('ENDED','MISSED','COMPLETE'):
                    holds['定时作业尚在办理']+=n
    for folder,table in (('aoxiang/jobs.sqlite3','ax_jobs'),('aoxiang/workflows.sqlite3','ax_workflows')):
        if not (root/folder).exists():continue
        with closing(cold(root/folder)) as db:
            names=_tables(db)
            if table in names:
                for state,n in db.execute('SELECT state,count(*) FROM '+table+' GROUP BY state'):
                    if state not in ('COMPLETED','SUCCEEDED','READY','ENDED','CANCELLED'):
                        holds['翱象原任务需逐项核对']+=n
            if 'ax_schedules' in names:
                for (data,) in db.execute('SELECT payload FROM ax_schedules'):
                    checkpoint(cancel)
                    row=json.loads(data)
                    if row.get('order_id'):counts['已关联采购单']+=1
                    if not row.get('terminal') or row.get('enabled') or row.get('needs_review'):
                        holds['采购实收未核清']+=1
    if (root/recovery.INDEX).is_file():
        documents=set()
        for key,item in files.items():
            path=PurePosixPath(key)
            if path.suffix.lower() in ('.xlsx','.xls','.xlsm'):
                documents.add((path.parent.as_posix(),item['sha256']))
        with closing(cold(root/recovery.INDEX)) as db:
            # Require the matching platform directory too. A hash match in
            # someone else's task, a regenerated sheet or a BLOB is insufficient.
            for platform,op,item,sha in db.execute("""SELECT DISTINCT i.platform,i.operation_id,i.item,i.source_sha
                FROM intake_event i JOIN dataset d ON i.id=d.event_id JOIN ref r ON d.id=r.dataset_id
                JOIN binding b ON b.id=r.binding_id WHERE b.state='APPLIED'"""):
                checkpoint(cancel)
                counts['已采用来源']+=1
                base={'ax':'settings/aoxiang/component-state/command-files/'+op,
                      'jst':'settings/jst_catalog_sync/downloads/'+op+'/'+item}.get(platform)
                if (base,sha) not in documents:holds['未在原任务目录验证到原件']+=1
            if 'retention' in _tables(db):
                n=db.execute("SELECT count(*) FROM retention WHERE status IN ('RELEASED','RELEASING','REVIEW')").fetchone()[0]
                if n:holds['已退出或正在释放原件']+=n
            n=db.execute("SELECT count(*) FROM binding WHERE state NOT IN ('APPLIED','CANCELLED')").fetchone()[0]
            if n:holds['采用回执未核清']+=n
            n=db.execute("SELECT count(*) FROM backfill WHERE state='CONFLICT'").fetchone()[0]
            if n:holds['历史回执冲突']+=n
    return dict(counts),dict(holds)


def assess(source,pack,progress=lambda _:None,cancel=None):
    from application_reset import _exclusive,validate_root
    source=validate_root(recovery._folder(source))
    pack=recovery._folder(pack)
    info=recovery.preflight(pack,progress,cancel)
    if not info['origins'] or str(source)!=info['origins'][0]:
        raise ReviewRequired('本次备份与停写资料位置不一致，请核对原始位置和最新备份。')
    files=info['files']
    counts,holds=_guards(pack/'settings',files,cancel)
    progress('核对停写点以来新增、变化和缺失的资料')
    with _exclusive(source):
        now=recovery._inventory(source)
        planned={k.removeprefix('settings/'):v['sha256'] for k,v in files.items() if k.startswith('settings/')}
        missing=planned.keys() ^ now.keys()
        changed=len(missing)
        for i,key in enumerate(sorted(now.keys() & planned.keys())):
            checkpoint(cancel)
            if i%50==0:progress(f'核对停写资料 {i+1}/{len(now)}')
            if file_digest(source/key)!=planned[key]:changed+=1
        identity=source.parent/'.data-location.json'
        key='location/identity.json'
        if ((key in files)!=identity.exists() or key in files and
                file_digest(recovery.checked_file(identity))!=files[key]['sha256']):
            changed+=1
        if recovery._inventory(source)!=now:
            raise ReviewRequired('检查期间资料已变化，请停写后重新备份和核查。')
    if changed:holds['停写资料与本次备份存在差异']=changed
    if info.get('external'):
        holds['目录外凭据需核实原位置和当前状态']=len(info['external'])
    return dict(batch=info['id'],counts=counts,holds=holds,copy_only=not holds)


def explain(report):
    first='暂停旧版接手' if report['holds'] else '仅可在隔离副本试开旧版'
    return '\n'.join([first+' · 备份批次 '+report['batch'],
        '以下为备份内记录。'+'，'.join(f'{name} {n}' for name,n in report['counts'].items()),
        *(f'待核 · {name} {n}' for name,n in report['holds'].items()),
        '核对原执行号、任务和外部资料。未知动作只查原号，不得重发或用旧备份覆盖新业务。',
        '核查不启动旧程序，不授予切换许可。须以实际旧版逐项验证读取、续办、保存与再升级。'])
