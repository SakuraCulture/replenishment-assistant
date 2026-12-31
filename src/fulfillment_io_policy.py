"""Local, versioned choices for new fulfillment work. No business authority."""
from contextlib import closing
from dataclasses import dataclass
import logging
import sqlite3

import work_repository as wr


@dataclass(frozen=True)
class Options:
    archive: bool = True
    lanes: int = 0                 # zero means automatic
    imports: bool = True
    purchases: bool = True
    revision: int = 0
    actor: str = '程序默认'
    at: str = ''


SERIAL = Options(False, 1, False, False)
_DDL = """CREATE TABLE IF NOT EXISTS fulfillment_io_choices(
    seq INTEGER PRIMARY KEY, archive INTEGER NOT NULL, lanes INTEGER NOT NULL,
    reuse INTEGER NOT NULL, purchases INTEGER NOT NULL, actor TEXT NOT NULL,
    at TEXT NOT NULL)"""


def read(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fulfillment_io_choices'").fetchone():
        return Options()
    r = db.execute('SELECT archive,lanes,reuse,purchases,seq,actor,at FROM fulfillment_io_choices '
                   'ORDER BY seq DESC LIMIT 1').fetchone()
    if not r or r[1] not in (0, 1, 2, 4) or any(r[i] not in (0, 1) for i in (0, 2, 3)) or not r[5] or not r[6]:
        raise ValueError('履约处理方式记录不完整，请先核对原资料')
    return Options(bool(r[0]), r[1], bool(r[2]), bool(r[3]), r[4], r[5], r[6])


def current(path):
    try:
        with closing(wr.read_connection(path)) as db:
            return read(db)
    except (ValueError, OSError, sqlite3.Error):
        logging.warning('履约处理方式暂不可核实，沿用原归档、单路制表和原核对方式')
        return SERIAL


def save(path, prior, archive, lanes, imports, purchases, actor):
    from workbench_writer import transaction
    if (any(type(flag) is not bool for flag in (archive, imports, purchases))
            or type(lanes) is not int or lanes not in (0, 1, 2, 4) or not actor.strip()):
        raise ValueError('请核对处理范围、制表路数并填写经办人')
    with transaction(path, operation='fulfillment.io.settings') as db:
        if read(db) != prior:
            raise wr.Conflict('其他窗口已修改履约处理方式，请重新打开核对')
        if (archive, lanes, imports, purchases) == (prior.archive, prior.lanes, prior.imports, prior.purchases):
            return prior
        db.execute(_DDL)
        db.execute('INSERT INTO fulfillment_io_choices(archive,lanes,reuse,purchases,actor,at) '
                   'VALUES(?,?,?,?,?,?)', (archive, lanes, imports, purchases, actor.strip(), wr.now()))
        return read(db)


def controls(parent, repository):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QLabel, QLineEdit, QMessageBox, QVBoxLayout
    from daily_desk import row
    from ui_controls import button
    try:
        with closing(repository.connect()) as db:
            prior = read(db)
    except (ValueError, OSError, sqlite3.Error) as exc:
        QMessageBox.warning(parent, '履约处理方式待核', str(exc))
        return
    dialog = QDialog(parent)
    dialog.setWindowTitle('履约处理方式')
    dialog.setObjectName('fulfillmentIoControls')
    box = QVBoxLayout(dialog)
    def note(text):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        box.addWidget(label)
    note('本机新作业使用以下方式。已保存的签发、付款和采购任务仍按原记录接续。')
    def check(text, flag):
        button = QCheckBox(text)
        button.setChecked(flag)
        box.addWidget(button)
        return button
    archive = check('签发时复用已核实的计算结果和原始资料块', prior.archive)
    lanes = QComboBox()
    for label, value in [('自动（按可用资源）', 0), ('单路', 1), ('最多 2 路', 2), ('最多 4 路', 4)]:
        lanes.addItem(label, value)
    lanes.setCurrentIndex(lanes.findData(prior.lanes))
    box.addLayout(row(QLabel('本地制表'), lanes))
    imports = check('导入时复用已验证的原表解析，重新核对业务依据', prior.imports)
    purchases = check('采购预览复用本次已核对的付款和模板依据', prior.purchases)
    note('需要退回原处理方式时，取消对应勾选或改用单路。未提交的外部动作仍须按原流程确认。')
    note('最近设置　' + prior.actor + '　' + prior.at)
    actor = QLineEdit()
    actor.setPlaceholderText('修改时填写经办人')
    box.addWidget(actor)
    def apply():
        try:
            save(repository.path, prior, archive.isChecked(), lanes.currentData(), imports.isChecked(),
                 purchases.isChecked(), actor.text())
        except Exception as exc:
            QMessageBox.warning(dialog, '未保存', str(exc))
            return
        dialog.accept()
    box.addLayout(row(button('返回', dialog.reject), None, button('保存处理方式', apply, True)))
    dialog.resize(480, 340)
    dialog.exec()
