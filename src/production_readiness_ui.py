"""On-demand readiness checks in the existing task center."""
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QVBoxLayout

from business_ui import grid
from production_readiness import BLOCKED, CONFIG, PARTIAL, READY, backup_check, check
from table_readability import fit_window
from ui_controls import button, label


class Readiness(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.rows = []
        self.busy = False
        self.setObjectName('productionReadiness')
        self.setWindowTitle('生产就绪检查')
        layout = QVBoxLayout(self)
        self.summary = label('核对工作环境', 'section')
        layout.addWidget(self.summary)
        self.notice = label('按现有资料检查本地和平台。在线执行按对应平台的实际状态核对。', 'muted')
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.notice)
        self.table, self.model = grid(self, ['检查项', '状态', '影响范围', '检查依据', '处理入口'],
                                          preferred_widths=(150, 108, 165, 345, 135))
        self.table.selectionModel().currentRowChanged.connect(self.select)
        layout.addWidget(self.table, 1)
        commands = QHBoxLayout()
        self.refresh_btn = button('重新检查', self.refresh)
        commands.addWidget(self.refresh_btn)
        self.verify_btn = button('核验已有备份', self.verify)
        commands.addWidget(self.verify_btn)
        commands.addStretch(1)
        self.action = button('处理所选项目', self.repair, True)
        self.action.setEnabled(False)
        commands.addWidget(self.action)
        commands.addWidget(button('收起', self.reject))
        layout.addLayout(commands)
        fit_window(self,1120,690)

    def reject(self):
        self.hide()

    def select(self, current, _=None):
        row = self.selected(current)
        self.action.setEnabled(bool(row and row.repair))
        self.action.setText(row.repair if row and row.repair else '处理所选项目')
        if row:
            self.notice.setText(row.detail)

    def selected(self, index=None):
        index = self.table.currentIndex() if index is None else index
        return self.rows[self.model.indices[index.row()]] if index.isValid() and self.rows else None

    def repair(self):
        row = self.selected()
        if not row:
            return
        from configuration_home import open_view
        from export_locations import ExportSettingsDialog
        host = self.host
        actions = {
            '连接检查／修复': host.browser_startup.open_details,
            '打开门店档案': lambda: host.navigation.buttons['stores'].click(),
            '打开仓资料': lambda: (host.show_section(1),host.navigate(0)),
            '打开门店参数': lambda: open_view(host,'parameters'),
            '打开补货计划': lambda: open_view(host,'plans'),
            '打开导出设置': lambda: ExportSettingsDialog(host).exec(),
            '创建数据库备份': host.storage_copy,
            '后台作业中心': host.production_tasks.open,
            '打开数据维护': host.home_console.open_maintenance,
        }
        if row.repair in actions:
            self.hide()
            actions[row.repair]()

    def refresh(self):
        if self.busy or self.host.closing:
            return
        host = self.host
        version = host.windowTitle()
        browser = host.browser_status
        platforms = {}
        for name,status in browser.states.items():
            kind = 'ax' if name=='翱象' else 'jst'
            client = getattr(browser.owner(kind),'client',None)
            checked = host.browser_startup.presentation(name,status,client)
            ready = bool(checked and checked[1]=='#16805d')
            platforms[name] = ready, (checked[2] if checked else browser.labels[name].toolTip())
        local = sum(item.worker is not None for item in host.production_tasks.items)
        documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        self.busy = True
        self.refresh_btn.setEnabled(False)
        self.summary.setText('正在核对工作环境…')

        def display(rows):
            self.rows = rows
            self.model.replace(rows)
            headline = (BLOCKED if any(r.state == BLOCKED for r in rows) else
                        PARTIAL if any(r.state == PARTIAL for r in rows) else
                        CONFIG if any(r.state == CONFIG for r in rows) else READY)
            self.summary.setText(headline+' · 按实际业务范围核对')
            first = next((i for i,r in enumerate(rows) if r.state != READY),0)
            self.table.setCurrentIndex(self.model.index(first, 0))
            self.table.selectRow(first)
        def ended(_):
            self.busy = False
            self.refresh_btn.setEnabled(True)
        item = host.production_tasks.submit(check, (host.work_repository.path,host.repository.folder,
                                            documents,platforms,version,local), '核对生产环境',
                                            success=display, failed=lambda why:self.summary.setText(why), finished=ended)
        if item is None:
            ended(None)

    def verify(self):
        filename, _ = QFileDialog.getOpenFileName(self,'选择待核验的数据库备份',str(self.host.repository.folder),'数据库 (*.sqlite3)')
        if filename:
            self.host.production_tasks.submit(backup_check,(Path(filename),),'核验数据库备份',
                success=lambda name:self.notice.setText(name+' 已通过独立读取校验。'),
                failed=lambda error:self.notice.setText(error), route=self.show)


def open_readiness(host):
    def create():
        dialog = Readiness(host)
        dialog.refresh()
        return dialog
    return host.production_tasks.show_view(('production-readiness',),create)
