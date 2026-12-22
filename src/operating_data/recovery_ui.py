"""Offline backup/restore surface. Does not initialize the business application."""
from __future__ import annotations
from datetime import datetime
from pathlib import Path
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLineEdit,QFileDialog,
                               QMessageBox,QPlainTextEdit)
from business_ui import run
from ui_controls import label,button
from runtime_support import Cancelled
from . import recovery
from .catalog import origins


class Recovery(QDialog):
    def __init__(self,root,parent=None):
        super().__init__(parent)
        self.setWindowTitle('补货助手 · 离线备份与恢复')
        self.resize(820,580)
        v=QVBoxLayout(self)
        v.addWidget(label('停写后备份，先核验，再恢复到新目录','section'))
        v.addWidget(label('请先正常退出业务窗口和相关写入程序。只复制本机业务资料及指定的外部凭据。'
                          '不含浏览器登录，不访问平台，不覆盖已有目录，也不自动切换资料位置。','muted'))
        def entry(name,text,choose=False):
            row=QHBoxLayout()
            edit=QLineEdit(text)
            edit.setAccessibleName(name)
            def browse():
                value=QFileDialog.getExistingDirectory(self,'选择'+name,str(Path(edit.text()).parent))
                if value:
                    edit.setText(value if not choose else str(Path(value)/('恢复副本_'+stamp)))
            row.addWidget(label(name))
            row.addWidget(edit,1)
            row.addWidget(button('选择',browse))
            v.addLayout(row)
            return edit
        stamp=datetime.now().strftime('%Y%m%d_%H%M%S')
        self.source=entry('原 settings 目录',str(root))
        self.pack=entry('备份目录',str(root.parent.parent/('经营备份_'+stamp)))
        self.target=entry('恢复到新位置',str(root.parent.parent/('恢复副本_'+stamp)),True)
        self.external=[]
        self.extra_btn=button('选择目录外凭据',self.choose_external)
        s=QHBoxLayout()
        s.addWidget(self.extra_btn)
        self.extra_label=label('尚未选择目录外资料','muted')
        s.addWidget(self.extra_label,1)
        v.addLayout(s)
        bar=QHBoxLayout()
        self.actions=[]
        for key,text in enumerate(('新建完整备份','核验已有备份','恢复到独立目录')):
            b=button(text,lambda _,n=key:self.execute(n),key==1)
            bar.addWidget(b)
            self.actions.append(b)
        v.addLayout(bar)
        self.output=QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setPlainText('新建备份请填写尚不存在的目录。核验或恢复时请选择已有的备份目录。\n'
                                 '收到“核验通过”后仍需核对门店、任务、单据、库存和平台状态，再确定接手版本。')
        v.addWidget(self.output,1)
        bar=QHBoxLayout()
        bar.addWidget(button('旧版接手核查',self.handoff))
        bar.addWidget(button('受管新暂存件预览',self.temporary))
        bar.addWidget(button('关闭',self.reject))
        v.addLayout(bar)

    def handoff(self):
        from .handoff import assess,explain
        src,pack=(Path(f.text().strip()) for f in (self.source,self.pack))
        if not (src.is_absolute() and pack.is_absolute()):
            self.output.setPlainText('暂停旧版接手。请选择已停写的资料位置和完整备份。')
            return
        try:
            report=run(self,assess,(src,pack),'核对旧版接手条件')
            self.output.setPlainText(explain(report))
        except Cancelled:
            self.output.setPlainText('暂停旧版接手。核查已停止，原资料位置保持。')
        except Exception as exc:
            self.output.setPlainText('暂停旧版接手。核查未完成，请先恢复可核验的资料。\n'+str(exc))

    def temporary(self):
        from .retention_ui import Review
        src,copy=(Path(f.text().strip()) for f in (self.source,self.target))
        if not (src.is_absolute() and copy.is_absolute() and (copy/'.restore-verified.json').is_file()):
            QMessageBox.warning(self,'请先恢复','请在“恢复到新位置”中填写已通过核验的独立恢复副本目录。')
            return
        Review(self,src,copy).exec()

    def choose_external(self):
        paths,_=QFileDialog.getOpenFileNames(self,'选择需随备份带走的本机业务凭据')
        if paths:
            self.external=list(dict.fromkeys(self.external+paths))
            self.extra_label.setText(f'已选 {len(self.external)} 份凭据')
            self.output.setPlainText('\n'.join(self.external))

    def execute(self,which):
        src,pack,dest=[Path(e.text().strip()) for e in (self.source,self.pack,self.target)]
        if any(not p.is_absolute() for p in ((src,pack) if which==0 else (pack,) if which==1 else (pack,dest))):
            QMessageBox.warning(self,'请检查位置','请输入本机完整路径')
            return
        def operate(progress,cancel):
            if which==0:
                return recovery.backup(src,pack,progress,cancel,external=self.external,aliases=origins(src))
            if which==1:
                return recovery.preflight(pack,progress,cancel)
            return recovery.restore(pack,dest,progress,cancel)
        try:
            data=run(self,operate,(),self.actions[which].text())
            n=len(data['files']) if isinstance(data['files'],dict) else data['files']
            title=('备份完成','核验通过','恢复完成，尚未切换')[which]
            self.output.setPlainText(f'{title} · {n} 个文件\n批次 {data["id"]}\n'
                                    f'{dest if which==2 else pack}\n'
                                    f'已登记目录外凭据 {len(data["external"])} 份。请另行核对未指定的外部依赖。')
        except Cancelled:
            self.output.setPlainText('已停止。未完成的目录不能用于恢复，请保留现场。')
        except Exception as exc:
            self.output.setPlainText('未通过，原位置不变。\n'+str(exc))


def launch(app,fixture=None):
    import data_location
    from application_runtime import Runtime
    # This path intentionally bypasses the live workbench, including its
    # repositories and leases. Still own Qt workers and deferred deletions
    # until main() releases the runtime on the GUI thread.
    folder=data_location.control()/'diagnostics'/'offline-recovery'
    runtime=Runtime(folder,folder=folder)
    runtime.bind_qt(app)
    view=Recovery(data_location.hint())
    runtime.window=view
    view.show()
    if fixture is not None:
        from operating_center_smoke import start_smoke
        start_smoke(app,view,fixture,offline=True)
    code=app.exec()
    runtime.transition('EVENT_LOOP_EXIT')
    return code
