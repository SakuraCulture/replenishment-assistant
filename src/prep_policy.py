"""Independent, locally audited preparation settings. Never grants data access."""
from contextlib import closing
import logging
from pathlib import Path
import sqlite3

import work_repository as wr

DDL="""CREATE TABLE IF NOT EXISTS preparation_changes(
    seq INTEGER PRIMARY KEY, previous INTEGER NOT NULL, manual INTEGER NOT NULL,
    scheduled INTEGER NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL)"""


def settings(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preparation_changes'").fetchone():
        row=db.execute('SELECT seq,manual,scheduled,actor,at FROM preparation_changes ORDER BY seq DESC LIMIT 1').fetchone()
        if not row or any(row[i] not in (0,1) for i in (1,2)) or not row[3] or not row[4]:
            raise ValueError('准备方式记录不全，请先核查原资料')
        return (row[0],bool(row[1]),bool(row[2]),row[3],row[4])
    return (0,True,True,'程序默认','')


def read(path):
    with closing(wr.read_connection(path)) as db:
        return settings(db)


def enabled(path,source):
    try:
        return read(path)[{'manual':1,'scheduled':2}[source]]
    except (sqlite3.Error,OSError,ValueError):
        logging.warning('准备方式暂时不可核实，沿用原准备方式')
        return False


def save(path,prior,manual,scheduled,actor):
    from workbench_writer import transaction
    if type(manual) is not bool or type(scheduled) is not bool or not actor.strip():
        raise ValueError('请填写经办人并核对范围')
    with transaction(path,operation='preparation.settings') as db:
        if settings(db)!=prior:
            raise wr.Conflict('准备方式已变化，请重新打开核对')
        if (manual,scheduled)==prior[1:3]:
            return prior
        db.execute(DDL)
        db.execute('INSERT INTO preparation_changes(previous,manual,scheduled,actor,at) VALUES(?,?,?,?,?)',
                   (int(prior[1])+2*int(prior[2]),manual,scheduled,actor.strip(),wr.now()))
        return settings(db)


def bounded(items):
    """Every file, not just the last file in the scope, must have dimensions."""
    total=0
    for n,cols in items:
        if type(n) is not int or not 1<=n<=20000 or type(cols) is not int or not 1<=cols<=64:
            return 0
        total+=n
    return total if 0<total<=20000 else 0


def independent(root, code, files, scopes, choices, use, *, dimensions=None, effective=None):
    from operating_data.readers import _scope,check_ax_path
    from operating_data.eligibility import instant
    if not code or not files:
        return 0
    totals=[]
    for path,sha in files.items():
        if not sha or scopes.get(path)!={code}:
            return 0
        choice=choices.get(path) or {}
        if choice.get('mode')!='active' or choice.get('use')!=use or not choice.get('ref'):
            return 0
        center,ref,access,_,event=_scope(choice,Path(root),'ax',sha)
        check_ax_path(center,event,path)
        if (access.scope!=code or not instant(event.day,event.observed)
                or dimensions is not None and dimensions.get(path)!=(event.expected_rows,event.expected_cols)):
            return 0
        totals.append((event.expected_rows,event.expected_cols))
    count=bounded(totals)
    if count and effective is not None and len(files)==1:
        from operating_data.store_head import allocation_rows
        n=allocation_rows(center,ref,access,use,event)
        if n is not None:
            effective[code]=n
    return count


def controls(parent,repository):
    from PySide6.QtWidgets import QCheckBox,QDialog,QLabel,QLineEdit,QVBoxLayout,QMessageBox
    from ui_controls import button
    from daily_desk import row
    try:
        prior=read(repository.path)
    except Exception as exc:
        QMessageBox.warning(parent,'准备方式待核',str(exc))
        return
    dlg=QDialog(parent)
    dlg.setWindowTitle('多店准备方式')
    dlg.setObjectName('preparationControls')
    layout=QVBoxLayout(dlg)
    intro=QLabel('勾选后，资料独立且资源充足时可提前准备下一店。取消勾选沿用原准备方式。')
    intro.setWordWrap(True)
    layout.addWidget(intro)
    manual=QCheckBox('手动补货 · 自动并行准备')
    scheduled=QCheckBox('定时补货 · 自动并行准备')
    for check,value in zip((manual,scheduled),prior[1:3]):
        check.setChecked(value)
        layout.addWidget(check)
    note=QLabel('仅对后续准备生效。不会刷新平台、变更采用版本或修改本机资料许可。\n'
                '计算路数在「门店与参数」及定时安排中选择，自动最多 4 路。\n'
                '最近设置　'+prior[3]+'　'+prior[4])
    note.setTextFormat(__import__('PySide6.QtCore',fromlist=['Qt']).Qt.PlainText)
    note.setWordWrap(True)
    layout.addWidget(note)
    actor=QLineEdit()
    actor.setPlaceholderText('修改方式时填写经办人')
    actor.setObjectName('prepActor')
    layout.addWidget(actor)
    def apply():
        try:
            save(repository.path,prior,manual.isChecked(),scheduled.isChecked(),actor.text())
        except Exception as exc:
            QMessageBox.warning(dlg,'未保存',str(exc))
            return
        dlg.accept()
    layout.addLayout(row(button('返回',dlg.reject),None,button('保存准备方式',apply,True)))
    dlg.resize(490,260)
    dlg.exec()


def auto_box(spin,auto=False):
    from PySide6.QtWidgets import QCheckBox
    flag=QCheckBox('自动')
    flag.setToolTip('最多 4 路，按本机资源与无人值守上限逐店放行')
    def apply(checked):
        if checked:
            spin.setValue(4)
        spin.setDisabled(checked)
    # A fixed selection loaded from a plan must not inherit a checked
    # Auto indicator. A checked indicator always means a ceiling of four.
    def changed(value):
        if value != 4 and flag.isChecked():
            flag.setChecked(False)
    spin.valueChanged.connect(changed)
    flag.toggled.connect(apply)
    flag.setChecked(auto)
    return flag
