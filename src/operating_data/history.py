"""Read only the selected revision. No live catalog, client or latest-day lookup."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from runtime_support import checkpoint,Cancelled
from .audit import ReviewRequired
from .identity import Access
from .store import Center


def facts(result,store,warehouse=None):
    """Do not expose other stores in the same calculation batch."""
    for record in (result.get('import_audit') or {}).get('files',[]):
        if record.get('error'):
            continue
        proof=(record.get('verified_stores') or {}).get(store)
        choice=record.get('operating')
        if not proof and (not choice or choice['ref']['access']['scope']!=store):
            continue
        info=(proof or {})
        days=info.get('days',())
        yield dict(platform='ax',scope=store,days='、'.join(days),rows=info.get('rows'),
                   sha=(result.get('hashes') or {}).get(record.get('path')),
                   version=None,choice=choice)
    for wh,record in (result.get('catalogs') or {}).items():
        if warehouse and wh!=warehouse:
            continue
        yield dict(platform='jst',scope=wh,days='',rows=record.get('count'),
                   sha=record.get('source_sha256'),version=record.get('revision'),
                   choice=record.get('operating'))


def snapshot(path,head,progress,cancel):
    import normal_orders as normal
    import storage_chunks
    import warehouse_execution as execution
    from work_repository import read_connection
    fields=[('work_revision',)]+[('result',k) for k in ('store','import_audit','catalogs','hashes','summary')]
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        if head.get('warehouse') and execution.has_parent(db,head['oid']):
            _,binding,_,blob=execution.active_snapshot_source(db,head)
        else:
            row=db.execute("""SELECT r.digest,r.payload FROM normal_revisions r JOIN normal_orders o
                            ON o.oid=r.oid WHERE r.oid=? AND r.revision=? AND o.store=? AND o.day=?""",
                           (head['oid'],head['revision'],head['store'],head['day'])).fetchone()
            if not row or row[0]!=head['digest']:
                raise ReviewRequired('历史版本已变化，请重新打开这张单')
            binding,blob=row
        payload=storage_chunks.load_fields(blob,db,fields,binding=binding,progress=progress)
        checkpoint(cancel)
        result=payload.get('result',{})
        if result.get('store',head['store'])!=head['store']:
            raise ReviewRequired('历史门店与本单不符')
        if payload.get('work_revision'):
            from history_forms import work_parts
            work=work_parts(normal.read_repository(path),{'payload':payload},
                            [('loaded','hashes'),('loaded','intake','files'),
                             ('loaded','catalogs'),('loaded','import_audit','files')],db=db)
            result.setdefault('hashes',work.get(('loaded','hashes'),{}))
            result.setdefault('catalogs',work.get(('loaded','catalogs'),{}))
            result.setdefault('import_audit',{'files':work.get(('loaded','intake','files'),
                                                work.get(('loaded','import_audit','files'),[]))})
        rows=list(facts(result,head['store'],head.get('warehouse')))
    progress('核对当时采用的资料、版本和店仓')
    for row in rows:
        checkpoint(cancel)
        ref=(row.pop('choice') or {}).get('ref')
        row.update(ref=None,state='旧版快照 · 只显示已留存内容')
        if not ref:
            continue
        try:
            center=Center(Path(path).parent)
            access=Access(**ref['access'])
            if ((row['platform'],row['scope'])!=(access.platform,access.scope)
                    or row['sha'] and row['sha']!=ref['source_sha']):
                raise ReviewRequired('原始签发快照与版本凭据不一致')
            event,version=center.inspect_ref(ref,access,'history')
            row.update(observed=event.observed,day=event.day,task=event.task,sha=event.source_sha,
                       version=ref['dataset'],account=access.account[:10])
            if 'history' not in center.features(access):
                row.update(state='保留版本 · 本范围的历史详情未启用')
            else:
                with center.open(ref,access) as book:
                    book.verify(cancel)
                row.update(ref=ref,state='原版本校验通过')
        except Cancelled:
            raise
        except Exception as exc:
            row.update(state='待恢复 · '+(str(exc)[:120] if isinstance(exc,ReviewRequired) else '请核实原目录和资料分区'))
    return dict(rows=rows,summary=result.get('summary',{}),work=payload.get('work_revision'))


def show(parent,path,head):
    from PySide6.QtWidgets import QDialog,QMessageBox,QVBoxLayout,QComboBox
    from .ui import Detail,_plain
    from ui_controls import button,label
    from business_ui import run
    try:
        data=run(parent,snapshot,(path,dict(head)),'读取当时经营资料')
    except Cancelled:
        return
    except Exception as exc:
        QMessageBox.warning(parent,'当时经营资料待核',str(exc)[:180])
        return
    dialog=QDialog(parent)
    dialog.setWindowTitle('当时经营资料 · 仅查看本次签发')
    dialog.resize(890,480)
    layout=QVBoxLayout(dialog)
    layout.addWidget(label(f"{head['day']}   {head['number']}   签发修订 {head['revision']}   "+(head.get('warehouse') or ''),'section'))
    records=data['rows']
    selected=QComboBox()
    body=_plain(layout)
    layout.insertWidget(1,selected)
    def detail():
        try:
            row=records[selected.currentIndex()]
            ref=row['ref']
            Detail(dialog,Center(Path(path).parent),ref,Access(**ref['access'])).exec()
        except Exception as exc:
            QMessageBox.warning(dialog,'原版本待恢复',str(exc)[:180])
    action=button('查看当时原行及字段类型',detail,True)
    layout.addWidget(action)
    layout.addWidget(button('关闭',dialog.accept))
    def display(index):
        row=records[index]
        lines=[row['state'],'签发作业版本  '+str(data['work'] or '未留存')]
        for name,key in [('业务日期','day'),('原表日期','days'),('当时观测','observed'),('平台原任务','task'),
                         ('账号摘要','account'),('明细行数','rows'),('版本号','version'),('原件 SHA-256','sha')]:
            value=row.get(key)
            if value is not None and value!='':
                lines.append(name+'  '+str(value))
        if not row.get('sha'):
            lines.append('未留存原件摘要，不能推断完整原表')
        action.setEnabled(bool(row['ref']))
        body.setPlainText('\n\n'.join(lines))
    selected.currentIndexChanged.connect(display)
    action.setEnabled(False)
    if not records:
        selected.hide()
        body.setPlainText('本修订未留存可单独核实的经营资料凭据。仍可回看已归档的签发明细和金额。')
    for row in records:
        selected.addItem(('门店补货建议' if row['platform']=='ax' else '仓商品档案')+'  ·  '+row['scope']+'  ·  '+row['state'])
    dialog.exec()
    dialog.deleteLater()
