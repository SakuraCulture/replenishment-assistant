"""An explicit choice of one accepted command (or a subset of its stores)."""
from __future__ import annotations

from pathlib import Path
from runtime_support import Cancelled,checkpoint
from .audit import ReviewRequired
from .receipts import ax_event
from .store import Center


def offers(root,day,use,progress,cancel):
    from store_originals import _records
    center=Center.optional(root)
    if not center:
        raise ReviewRequired('本机未启用经营资料。现有自动采集和手工导入入口可继续使用。')
    result=[]
    skipped=0
    for job in _records(Path(root)/'aoxiang',day):
        if job['state'] in ('ENDED','CANCELLED'):
            continue
        ended=set(job['context'].get('local_ended_codes',()))
        for i,item in enumerate(job['record'].get('items',())):
            checkpoint(cancel)
            if item.get('state')!='SUCCEEDED' or item['warehouse_code'] in ended:
                continue
            try:
                event=ax_event(job,i)
                a=event.access
                flags=center.features(a)
                if use not in flags and 'shadow' not in flags:
                    skipped+=1
                    continue
                ref=center.reference(event,use)
                center.locate(event.month)
                result.append(dict(scope=a.scope,account=a.account[:10],task=event.task,
                    command=event.operation,day=event.day,time=event.observed,rows=event.expected_rows,
                    proof=ref,mode='active' if use in flags else 'shadow'))
            except (ValueError,OSError,KeyError,IndexError):
                skipped+=1
    return result,skipped


def confirm(root,day,use,subset,progress,cancel):
    from aoxiang_acquisition import manifest,freeze_manifest
    from store_originals import _records
    commands={x['command'] for x in subset}
    stores={x['scope']:x for x in subset}
    if len(commands)!=1 or len(stores)!=len(subset):
        raise ReviewRequired('一次只能采用一个原任务的门店。请按采集号筛选，勿混用同店多版。')
    folder=Path(root)/'aoxiang'
    job=next(_records(folder,day,next(iter(commands))),None)
    if not job or job['state'] in ('ENDED','CANCELLED') or set(stores).intersection(job['context'].get('local_ended_codes',())):
        raise ReviewRequired('原任务已结束或状态更新，请重新打开采用清单')
    progress('正按原采集号、店仓和账号核对所选资料')
    value=manifest(job,folder/'component-state',allow_active=True,only=set(stores),use=use,
                   progress=progress,cancel=cancel)
    if len(value['files'])!=len(stores):
        raise ReviewRequired('本次可用范围有变化，未采用任何资料')
    for f in value['files']:
        checkpoint(cancel)
        row=stores[f['warehouse_code']]
        if f.get('operating')!={'ref':row['proof'],'mode':row['mode'],'use':use}:
            raise ReviewRequired('本次采用模式或原版本已变化，请重新选择')
    freeze_manifest(value,folder)
    return value


def open_picker(host):
    from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLineEdit,QMessageBox
    from business_ui import grid,run
    from ui_controls import button,label
    from aoxiang_input_ui import adopt
    if host.worker or host.closing or host.readonly:
        return
    path=host.work_repository.path
    current,day=host.loaded,host.job_day
    merge=bool(current or host.sales.paths)
    use='update' if merge else 'daily'
    if merge and (not current or host.input_dirty):
        QMessageBox.information(host,'请先核对当前批次','当前文件变动还未检查。请先完成原批检查，再选门店更新。')
        return
    try:
        records,skipped=run(host,offers,(path.parent,day,use),'读取本日已验收的采集记录')
        if not records:
            raise ReviewRequired('暂无本日已核验且已启用的版本。请在数据维护核对原任务、账号和本入口设置。')
        dialog=QDialog(host)
        dialog.setWindowTitle('选择经营版本 · '+day)
        dialog.setObjectName('operatingSelection')
        dialog.resize(1080,600)
        box=QVBoxLayout(dialog)
        box.addWidget(label('选择同一原任务的门店。'+
                            ('仅更新所选门店的建议，这些店原计算失效，其他店保留。' if merge else
                             '只读取本机已经核验的版本，不会重新取数。'),'section'))
        search=QLineEdit()
        search.setPlaceholderText('输入门店编码或采集号筛选 · 每行列出一个原任务项')
        box.addWidget(search)
        rows=[(x['scope'],x['time'],x['rows'],'经营版本' if x['mode']=='active' else '原件双路核对',
               x['command'],x['task'],x['proof']['dataset'],x['account']) for x in records]
        table,model=grid(dialog,('门店编码','采集时间','明细行数','读取方式','原采集号','平台任务','版本号','账号摘要'),
                         rows,preferred_widths=(110,215,90,130,195,160,245,115))
        search.textChanged.connect(model.filter)
        box.addWidget(table,1)
        line=QHBoxLayout()
        box.addLayout(line)
        line.addWidget(button('选中筛选结果',table.selectAll))
        note=label('','muted')
        line.addWidget(note,1)
        line.addWidget(button('取消',dialog.reject))
        ok=button('更新所选门店' if merge else '采用所选资料',dialog.accept,True)
        line.addWidget(ok)
        def selected():
            return [records[model.indices[i.row()]] for i in sorted(table.selectionModel().selectedRows(),
                                                                     key=lambda q:q.row())]
        def changed():
            chosen=selected()
            one=len({v['command'] for v in chosen})==1
            ok.setEnabled(one)
            note.setText(('需按原采集号分别采用' if chosen and not one else f'已选 {len(chosen)} 家')
                         + f'  ·  另有 {skipped} 项未启用或待核')
        table.selectionModel().selectionChanged.connect(changed)
        model.modelReset.connect(changed)
        changed()
        try:
            if not dialog.exec():
                return
            chosen=selected()
        finally:
            dialog.deleteLater()
        value=run(host,confirm,(path.parent,day,use,chosen),'核对所选版本及回执')
        if host.job_day!=day or host.loaded is not current or path!=host.work_repository.path:
            raise ReviewRequired('当前作业已切换，请重新选择')
        return adopt(host,value,merge=merge,stay_current=True)
    except Cancelled:
        return
    except Exception as exc:
        QMessageBox.warning(host,'经营资料待核',str(exc)[:260])
