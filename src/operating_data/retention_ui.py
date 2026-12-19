"""Review first. Never run disposition from an intake worker or on application start."""
from __future__ import annotations
from pathlib import Path

from PySide6.QtWidgets import (QCheckBox,QDialog,QFileDialog,QFormLayout,QHBoxLayout,QLineEdit,
                               QMessageBox,QPlainTextEdit,QSpinBox,QVBoxLayout)
from business_ui import grid,run
from ui_controls import button,label
from runtime_support import Cancelled
from .audit import ReviewRequired,checked_file,file_digest
from . import retention


def review_future(parent,center,ref,access):
    retention._enabled(center,access)
    dialog=QDialog(parent)
    dialog.setWindowTitle('复核新自动原件的保留范围')
    v=QVBoxLayout(dialog)
    v.addWidget(label(f'{access.scope} · 账号 {access.account[:12]} · 版本样本 {ref["dataset"][:16]}','section'))
    v.addWidget(label('仅限此后同一来源、同一用途、相同格式的自动原表。历史和现有原件不进入清单。\n'
                     '新件可停止追加重复二进制副本。原表仍暂存，须在离线备份后单独核对。','muted'))
    boxes=[]
    for title in retention.CHECKS:
        box=QCheckBox(title+'已核实')
        boxes.append(box)
        v.addWidget(box)
    form=QFormLayout()
    actor,ticket=QLineEdit(),QLineEdit()
    days=QSpinBox()
    days.setRange(-1,36500)
    days.setSpecialValueText('填写批准期限')
    days.setValue(-1)
    form.addRow('经办人',actor)
    form.addRow('专项批准编号',ticket)
    form.addRow('至少保留天数',days)
    v.addLayout(form)
    proof=QLineEdit()
    proof.setReadOnly(True)
    proof.setPlaceholderText('请选择独立验收记录，只登记其内容摘要')
    def choose():
        path,_=QFileDialog.getOpenFileName(dialog,'选择已完成的独立验收记录','','验收记录 (*.json *.csv *.pdf *.md *.txt)')
        if path:
            p=checked_file(Path(path))
            if not p.stat().st_size:
                raise ReviewRequired('验收记录为空')
            proof.setText(file_digest(p))
    def select():
        try:
            choose()
        except Exception as exc:
            QMessageBox.warning(dialog,'未登记',str(exc))
    row=QHBoxLayout()
    row.addWidget(proof,1)
    row.addWidget(button('选择验收记录',select))
    v.addLayout(row)
    def confirm():
        if not (all(b.isChecked() for b in boxes) and actor.text().strip() and ticket.text().strip() and proof.text() and days.value()>=0):
            QMessageBox.warning(dialog,'未登记','请先取得专项授权，逐项核验并选择独立验收记录。')
            return
        dialog.accept()
    line=QHBoxLayout()
    line.addWidget(button('继续保留',dialog.reject))
    line.addWidget(button('仅登记未来新件范围',confirm))
    v.addLayout(line)
    if dialog.exec()!=QDialog.DialogCode.Accepted:
        return
    def operate(progress,cancel):
        saved=retention.allow_future(center,ref,actor=who,ticket=approval,proof=sha,
                                      checks=retention.CHECKS,hold_days=count)
        return saved
    who,approval,sha,count=actor.text(),ticket.text(),proof.text(),days.value()
    return run(parent,operate,(),'复核来源与登记范围',False)


class Review(QDialog):
    def __init__(self,parent,root,restored):
        super().__init__(parent)
        self.root=Path(root)
        self.copy=Path(restored)
        self.documents=[]
        self.setWindowTitle('受管新暂存件 · 离线核对')
        self.resize(1040,650)
        v=QVBoxLayout(self)
        v.addWidget(label('受管暂存件预览','section'))
        v.addWidget(label(f'当前资料    {self.root}\n恢复副本    {self.copy}\n'
               '只列已获批并到期的新增自动表。先核实独立恢复副本和共享引用。'
               '业务窗口开启时禁止处置。','muted'))
        self.table,self.model=grid(self,['业务日','来源','范围','字节数','清单号','原件 SHA-256','原相对位置'],
                                    preferred_widths=(112,70,108,106,220,220,315))
        self.table.setSelectionMode(self.table.SelectionMode.SingleSelection)
        v.addWidget(self.table,2)
        self.note=QPlainTextEdit()
        self.note.setReadOnly(True)
        v.addWidget(self.note,1)
        row=QHBoxLayout()
        self.publish=button('复核并处理选中一件',self.confirm)
        self.publish.setEnabled(False)
        row.addWidget(button('生成暂存清单预览',self.load,True))
        row.addWidget(self.publish)
        row.addWidget(button('关闭',self.reject))
        v.addLayout(row)

    def load(self):
        self.publish.setEnabled(False)
        self.model.replace([])
        self.documents=[]
        try:
            data=run(self,retention.preview,(self.root,self.copy),'核实受管件和恢复副本')
            self.documents=data['items']
            self.model.replace([tuple(x[k] for k in ('day','platform','scope','size','id','sha','relpath'))
                                for x in self.documents])
            self.note.setPlainText(f"可复核 {len(self.documents)} 件，跳过 {len(data['protected'])} 件。"
                 f"不在本次范围的版本 {data['not_in_scope']} 个。\n"+
                 '\n'.join(v['id'][:16]+'   '+v['reason'] for v in data['protected']))
            self.publish.setEnabled(bool(self.documents))
        except Cancelled:
            self.note.setPlainText('已停止核验，未处置文件。')
        except Exception as exc:
            self.note.setPlainText('未生成可用清单。'+str(exc))

    def confirm(self):
        i=self.table.currentIndex().row()
        if i<0:
            self.note.setPlainText('请先选择清单中的一件受管原表。')
            return
        entry=self.documents[self.model.indices[i]]
        d=QDialog(self)
        d.setWindowTitle('单件退出确认')
        v=QVBoxLayout(d)
        v.addWidget(label('将删除此受管暂存原表。原 SHA-256 只可从保留字节的副本取回。\n'
                          '复原表无法代替原始凭据。请先核验备份和回退边界，再确认本次清理授权。'))
        proof=QPlainTextEdit()
        proof.setReadOnly(True)
        proof.setPlainText(f"{entry['scope']}    {entry['day']}\n{entry['relpath']}\n"
                           f"清单号    {entry['id']}\nSHA-256    {entry['sha']}\n恢复批次    {entry['backup']}")
        v.addWidget(proof)
        form=QFormLayout()
        code,actor,ticket=QLineEdit(),QLineEdit(),QLineEdit()
        form.addRow('完整清单号',code)
        form.addRow('确认人',actor)
        form.addRow('本次清理授权编号',ticket)
        v.addLayout(form)
        row=QHBoxLayout()
        row.addWidget(button('保留原表',d.reject))
        row.addWidget(button('复核后删除这一件',d.accept))
        v.addLayout(row)
        if d.exec()!=QDialog.DialogCode.Accepted:
            return
        self.publish.setEnabled(False)
        try:
            args=(self.root,self.copy,entry,code.text().strip(),actor.text(),ticket.text())
            key=run(self,retention.release,args,'再次核验单件并登记',False)
            self.note.setPlainText('本次退出已登记，未批量清理。清单号 '+key)
        except Exception as exc:
            self.note.setPlainText('未确认完成，请按原清单核实状态，不要重复处理。'+str(exc))
