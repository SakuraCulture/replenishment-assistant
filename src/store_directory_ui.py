"""Update the existing AX directory from its full export and show the last result."""
from datetime import datetime, timedelta, timezone

from PySide6.QtWidgets import QDialog, QGridLayout, QHBoxLayout, QVBoxLayout

import aoxiang_directory
from browser_startup_ui import TEXT
from business_ui import run
from configuration_ui import fit_dialog, heading
from daily_desk import Brief
from import_ui import choose
from interaction_ui import show_rows
from runtime_support import Cancelled
from ui_controls import button, label


def time_text(value):
    if not value:
        return '未记录'
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


def recent_failure(folder, directory):
    failure = aoxiang_directory.sync_status(folder)
    return failure if failure.get('at', '') > (directory or {}).get('saved_at', '') else {}


def show_history(parent, data, folder):
    rows = []
    from contextlib import closing
    from work_repository import read_connection
    from store_links import _present, readiness, describe
    path = folder / 'workbench.sqlite3'
    if path.is_file():
        with closing(read_connection(path)) as db:
            state = readiness(db, folder, data)
            rows.append(('档案关联','','本机',describe(state)))
            rows.extend(('身份待核','',code,reason) for code,reason in state['errors'].items())
            if _present(db,'directory_names_v1'):
                rows.extend(('目录更名',time_text(stamp),code,f'{prior} → {current}') for
                            stamp,code,prior,current in db.execute(
                    '''SELECT s.saved,n.code,n.prior,n.current FROM directory_names_v1 n
                       JOIN directory_reconciliations_v1 s ON s.id=n.sync_id ORDER BY s.rowid DESC'''))
    if data:
        rows.append(('成功目录', time_text(data.get('saved_at')), data.get('source', {}).get('name', '已保存目录'),
                     data['version']))
        for key, caption in (('added', '新增'), ('changed', '身份资料变化'), ('removed', '移出目录')):
            rows.extend((caption, '', code, '') for code in data.get('changes', {}).get(key, ()))
    failure = aoxiang_directory.sync_status(folder)
    if failure:
        rows.append(('最近失败', time_text(failure.get('at')), failure.get('file', ''), failure.get('reason', '')))
    note = '' if rows else '尚无同步记录。可通过「同步门店目录」导入全量目录。'
    show_rows(parent, '门店目录同步记录', ('结果', '时间（北京时间）', '文件或门店编码', '版本或原因'), rows, note)


class DirectorySync(QDialog):
    def __init__(self, page):
        super().__init__(page)
        self.page, self.host = page, page.host
        self.folder = page.repo.path.parent
        self.setObjectName('storeDirectorySync')
        self.setWindowTitle('同步门店目录')
        layout = QVBoxLayout(self)
        heading(layout, '同步门店目录')
        self.state = Brief()
        self.result = Brief()
        self.result.setMinimumHeight(30)
        layout.addWidget(self.state)
        layout.addWidget(self.result)
        body = QGridLayout()
        self.fields = {}
        for i, title in enumerate(('目录来源', '最近成功时间（北京时间）', '当前目录版本', '目录门店',
                                   '本次新增', '身份资料变化', '本次移出目录', '当前目录外待核')):
            row, column = divmod(i, 2)
            body.addWidget(label(title, 'muted'), row, column * 2)
            value = label('')
            value.setWordWrap(True)
            body.addWidget(value, row, column * 2 + 1)
            self.fields[title] = value
        layout.addLayout(body)
        layout.addWidget(Brief('导入翱象完整目录后自动补建身份明确的档案。保留原有配置、订单和计划，移出目录不代表闭店。'))
        layout.addStretch()
        footer = QHBoxLayout()
        footer.addWidget(button('连接检查', self.check_connection))
        footer.addWidget(button('翱象连接配置', self.open_setup))
        self.log = button('查看同步记录', self.history)
        footer.addWidget(self.log)
        footer.addStretch()
        footer.addWidget(button('关闭', self.accept))
        footer.addWidget(button('导入目录并同步', self.import_directory, True))
        layout.addLayout(footer)
        self.startup = getattr(self.host, 'browser_startup', None)
        if self.startup:
            self.startup.changed.connect(self.connection_state)
        self.refresh()
        fit_dialog(self, 880, 445)

    def connection_state(self):
        item = self.startup.records.get('翱象', {}) if self.startup else {}
        connected = TEXT.get(item.get('state'), '尚未连接或未核验')
        self.state.update_text(f'翱象连接 · {connected} · 支持从完整目录文件更新')
        self.state.setToolTip(item.get('message', '尚无连接核验结果'))

    def refresh(self):
        self.connection_state()
        snapshot = self.page.snapshot
        directory = snapshot['directory_file'] or {}
        self.directory = directory
        self.failure = recent_failure(self.folder, directory)
        version = directory.get('version', '')
        self.fields['当前目录版本'].setToolTip(version)
        self.fields['目录来源'].setToolTip(directory.get('source', {}).get('retained_path', ''))
        change = directory.get('changes')
        values = (directory.get('source', {}).get('name', '已保存翱象目录') if directory else '尚未获取',
                  time_text(directory.get('saved_at')), version[:12] or '未设置',
                  len(snapshot['directory']) if directory else '—',
                  *(len(change[key]) if change else '—' for key in ('added', 'changed', 'removed')),
                  len(snapshot['pending']) if directory else '待目录核对')
        for widget, value in zip(self.fields.values(), values):
            widget.setText(str(value))
        from store_links import describe
        message = ('最近一次同步失败 · ' + self.failure['reason'] if self.failure else
                   describe(snapshot.get('association',{})) if directory else snapshot['directory_error'])
        if self.failure and directory:
            message += ' · 正在使用上次成功目录。'
        elif not directory and snapshot['profiles']:
            message += f" 仍可查询 {len(snapshot['profiles'])} 家本地档案。"
        self.result.update_text(message)
        self.result.setToolTip(message)
        self.log.setEnabled(bool(directory or self.failure))

    def check_connection(self):
        if self.startup:
            self.startup.retry(['翱象'])
        self.connection_state()

    def open_setup(self):
        self.host.open_aoxiang_setup()
        self.page.refresh()
        self.refresh()

    def import_directory(self):
        paths = choose(self, 'aoxiang_stores', '选择翱象完整门店目录')
        if not paths:
            return
        try:
            run(self, aoxiang_directory.import_for_settings, (self.folder, paths[0]), '同步翱象门店目录')
        except Cancelled:
            self.result.update_text('已取消本次同步。')
            return
        except Exception as exc:
            self.page.refresh()
            self.refresh()
            if not self.failure:
                self.result.update_text('本次同步失败 · ' + str(exc))
            return
        self.page.refresh()
        self.refresh()

    def history(self):
        show_history(self, self.directory, self.folder)
