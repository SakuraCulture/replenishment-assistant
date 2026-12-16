"""On-demand recovery of one reviewed local save operation."""
from functools import partial
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)
from ui_controls import button, label
from business_ui import run
from runtime_support import Cancelled
import lifecycle_recovery as service
import lifecycle_io


def show(parent, host, heads=None, stage=None):
    if getattr(host, 'closing', False):
        return None
    dialog = RecoveryDialog(parent, host, heads, stage)
    try:
        if not getattr(host, 'closing', False):
            dialog.exec()
        return dialog.receipt
    finally:
        dialog.deleteLater()


class RecoveryDialog(QDialog):
    def __init__(self, parent, host, heads=None, stage=None):
        super().__init__(parent)
        self.host = host
        self.path = host.work_repository.path
        self.receipt = self.review = None
        self.busy = self.expanded = False
        self.stage = stage
        heads = list(heads) if heads is not None else None
        self.selected = None if heads is None else {(h['oid'], h['warehouse']) for h in heads}
        self.prefix = {}
        self.setObjectName('lifecycleRecovery')
        self.setWindowTitle('恢复并继续 · 原任务与已保存事实')
        self.resize(1120, 650)
        layout = QVBoxLayout(self)
        layout.addWidget(label('先核对原任务，已保存的单据直接使用原结果。', 'section'))
        self.choices = QComboBox()
        layout.addWidget(self.choices)
        self.note = label('正在读取本地恢复记录…')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(['本次范围','门店 / 编码','仓 / 签发单号','环节','已保存状态','原因与下一步'])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for i, width in enumerate((88, 150, 255, 100, 125, 300)):
            self.table.setColumnWidth(i, width)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.scope_ack = QCheckBox()
        self.scope_ack.hide()
        self.scope_ack.toggled.connect(self.controls)
        layout.addWidget(self.scope_ack)
        row = QHBoxLayout()
        self.check = button('重新核对原任务', self.refresh)
        row.addWidget(self.check)
        self.export = button('签发与导出原任务恢复', lambda: __import__('export_recovery_ui').show(self, self.path))
        row.addWidget(self.export)
        self.close_btn = button('关闭', self.accept)
        row.addWidget(self.close_btn)
        self.go = button('恢复并继续', self.recover, True)
        self.go.setEnabled(False)
        row.addWidget(self.go)
        layout.addLayout(row)
        try:
            tasks = run(self, service.recent, (self.path, heads, stage), '读取本地恢复任务')
            if getattr(host, 'closing', False):
                return
            for task in tasks:
                stages = '、'.join(dict.fromkeys(lifecycle_io.TITLES[p['stage']] for p in task['entries']))
                title = task['created'] + ' · ' + stages + ' · ' + str(len(task['entries'])) + '份 · '
                self.prefix[task['id']] = title
                state = {'prepared':'上次结果待核', 'interrupted':'上次中断', 'completed':'已保存',
                         'source_deleted':'原范围变化', 'unreadable':'此记录损坏，其他任务可继续'}
                self.choices.addItem(title + state.get(task['state'],task['state']), task['id'])
            self.choices.currentIndexChanged.connect(self.refresh)
            if tasks:
                self.refresh()
            else:
                self.note.setText('当前范围没有原保存任务。可查看单据历史，或使用下方的签发与导出恢复入口。')
        except Exception as exc:
            self.note.setText('读取未完成，' + str(exc))

    def included(self, row):
        h = row['head']
        return ((not self.stage or row['stage'] == self.stage)
                and (self.selected is None or (h['oid'], h['warehouse']) in self.selected))

    def controls(self):
        ready = bool(self.review and self.review['action'] in ('completed', 'retry')
                     and self.review['checkpoint']['id'] == self.choices.currentData()
                     and (not self.expanded or self.scope_ack.isChecked()))
        self.go.setEnabled(not self.busy and (bool(self.receipt) or ready))
        for item in (self.choices, self.check, self.export, self.scope_ack):
            item.setEnabled(not self.busy and not self.receipt)

    def refresh(self):
        if self.busy or self.receipt or getattr(self.host, 'closing', False):
            return
        self.busy = True
        self.review = None
        self.expanded = False
        self.scope_ack.setChecked(False)
        self.scope_ack.hide()
        self.table.setRowCount(0)
        self.go.setText('恢复并继续')
        self.controls()
        try:
            identity = self.choices.currentData()
            if not identity:
                return
            status = run(self, service.inspect, (self.path, identity), '核对原保存事实与当前版本')
            if getattr(self.host, 'closing', False) or self.choices.currentData() != identity:
                return
            self.present(status)
        except Cancelled:
            self.note.setText('已取消核对，原事实和恢复材料保留。')
        except Exception as exc:
            self.note.setText('核对未完成，' + str(exc))
        finally:
            self.busy = False
            self.controls()

    def present(self, status):
        action, rows = status['action'], status['rows']
        identity = status['checkpoint']['id']
        current = {'completed':'已核实保存', 'retry':'待恢复', 'review':'需重新核对'}[action]
        self.choices.setItemText(self.choices.currentIndex(), self.prefix[identity] + current)
        self.table.setRowCount(len(rows))
        outside = 0
        for n, item in enumerate(rows):
            h = item['head']
            included = self.included(item)
            outside += int(not included)
            state = {'saved':'已核实保存', 'unchanged':'尚未提交', 'needs_review':'需重新核对'}[item['state']]
            values = ['当前范围' if included else '范围外', h.get('name',h['store'])+' / '+h['store'],
                      h['warehouse']+' / '+h['number'], lifecycle_io.TITLES[item['stage']], state,
                      item['reason'] or status['message']]
            for c, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.table.setItem(n, c, cell)
        self.note.setText(status['message'])
        self.go.setText('使用已保存结果' if action == 'completed' else '恢复原内容并继续保存')
        if not rows or outside == len(rows):
            self.note.setText('原任务与当前范围不匹配，请重新选择。')
            return
        if outside:
            if action == 'retry':
                self.expanded = True
                self.note.setText(f'原任务共 {len(rows)} 份，另含范围外 {outside} 份。原任务需整批保存。只办当前范围时，请关闭本页单独核对。')
                self.scope_ack.setText(f'我已逐项核对，同意恢复原任务全部 {len(rows)} 份，含范围外 {outside} 份')
                self.scope_ack.show()
                self.go.setText(f'恢复原任务全部 {len(rows)} 份')
            elif action == 'completed':
                self.note.setText(f'原任务 {len(rows)} 份已保存。只带回当前范围 {len(rows)-outside} 份，不重复保存。')
        self.review = status

    def recover(self):
        if self.busy or getattr(self.host, 'closing', False):
            return
        if self.receipt:
            self.accept()
            return
        if not self.go.isEnabled() or not self.review or (self.expanded and not self.scope_ack.isChecked()):
            return
        identity = self.choices.currentData()
        if self.review['checkpoint']['id'] != identity:
            self.refresh()
            return
        self.busy = True
        self.controls()
        try:
            from catalog_session_ui import manager
            perform = partial(service.recover, order_session=manager(self.host).session, reviewed=self.review)
            result = run(self, perform, (self.path, identity), '核实原任务并恢复保存')
            rows = self.review['rows']
            # Returning a receipt can launch a follow-up preview. A historical
            # read must never carry unselected orders into the next operation.
            if not self.expanded and any(not self.included(r) for r in rows):
                self.receipt = [rec for rec, row in zip(result['receipt'], result['rows'], strict=True)
                                if self.included(row)]
            else:
                self.receipt = result['receipt']
            if getattr(self.host, 'closing', False):
                return
            self.scope_ack.hide()
            self.choices.setItemText(self.choices.currentIndex(), self.prefix[identity] + '已核实保存')
            for i in range(len(rows)):
                for col, text in ((4,'已核实保存'), (5,'使用原结果，无需重复保存')):
                    cell = self.table.item(i, col)
                    cell.setText(text)
                    cell.setToolTip(text)
            self.note.setText(f'原任务共 {len(rows)} 份已核实保存，本次带回 {len(self.receipt)} 份。')
            self.go.setText('完成并返回')
        except Cancelled:
            if not getattr(self.host, 'closing', False):
                self.scope_ack.setChecked(False)
                self.note.setText('恢复已安全停止。请重新核对原任务，已保存的结果会保留。')
        except Exception as exc:
            if not getattr(self.host, 'closing', False):
                self.busy = False
                self.refresh()
                self.note.setText('未继续，' + str(exc) + '。请核对原记录，其他订单保留。')
        finally:
            self.busy = False
            self.controls()
