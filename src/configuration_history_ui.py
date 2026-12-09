"""Read the existing event logs and open the original configuration recovery UI."""
from contextlib import closing

from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

import work_repository as wr
from business_ui import grid, run
from configuration_data import present, shown
from interaction_ui import show_rows
from ui_controls import button, label


EVENTS = {
    'admission': ('admission_events', 'store', "'维护门店准入'"),
    'mapping': ('global_category_mapping_events', "'全局分类映射'", "'保存全局映射'"),
    'plan': ('replenishment_plan_events',
             "coalesce(json_extract(after_value, '$.name'), json_extract(before_value, '$.name'))",
             'action'),
}


def event_page(path, kind, cursor=None, code=None, versions=False, progress=lambda _: None, cancel=None):
    table, name, action = EVENTS[kind]
    with closing(wr.read_connection(path)) as db:
        if not present(db, table):
            return [], None
        clauses, args = [], []
        if cursor is not None:
            clauses.append('id < ?')
            args.append(cursor)
        if kind == 'admission' and code is not None:
            clauses.append('store = ?')
            args.append(code)
        version = ''
        if versions:
            clauses.append("json_extract(after_value, '$.revision') IS NOT NULL")
            version = ", printf('V%03d',json_extract(after_value, '$.revision'))"
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        rows = list(db.execute(f'SELECT id, at, {name}, {action}{version} FROM {table}' + where +
                               ' ORDER BY id DESC LIMIT 51', args))
    return rows[:50], rows[49][0] if len(rows) > 50 else None


def event_details(path, kind, identity):
    table, _, _ = EVENTS[kind]
    with closing(wr.read_connection(path)) as db:
        row = db.execute(f'SELECT before_value, after_value FROM {table} WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('变更记录已不可用，请刷新')
    before, after = (wr.loads(item) or {} for item in row)
    if kind == 'admission':
        from admission_ui import changes
        return changes(before, after)
    if kind == 'mapping':
        old, new = before.get('mapping', {}), after.get('mapping', {})
        return [(key, shown(old.get(key)), shown(new.get(key))) for key in dict.fromkeys([*old, *new])
                if old.get(key) != new.get(key)]
    old_stores = {value['code']: (i, value) for i, value in enumerate(before.get('stores', ()), 1)}
    new_stores = {value['code']: (i, value) for i, value in enumerate(after.get('stores', ()), 1)}
    rows = [('计划版本', shown(before.get('revision')), shown(after.get('revision')))]
    for code in dict.fromkeys([*old_stores, *new_stores]):
        old, new = old_stores.get(code), new_stores.get(code)
        if old != new:
            def display(item):
                if item is None:
                    return '—'
                order, store = item
                return f"{order} · {store['name']} · " + (store.get('preset_id') or '跟随门店默认')
            rows.append((code, display(old), display(new)))
    return rows


class EventPage(QWidget):
    def __init__(self, parent, path, kind, code=None, *, versions=False):
        super().__init__(parent)
        self.path, self.kind, self.code, self.versions = path, kind, code, versions
        self.cursors = [None]
        self.identity = []
        self.next_cursor = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.note = label('', 'muted')
        layout.addWidget(self.note)
        self.table, self.model = grid(self, ('变更时间', '对象', '操作') + (('保存版本',) if versions else ()))
        layout.addWidget(self.table, 1)
        self.table.doubleClicked.connect(lambda *_: self.detail())
        controls = QHBoxLayout()
        self.previous = button('上一页', lambda: self.turn(False))
        self.following = button('下一页', lambda: self.turn(True))
        self.inspect = button('查看选中变更', self.detail, True)
        for item in (self.previous, self.following, self.inspect):
            controls.addWidget(item)
        controls.addStretch()
        layout.addLayout(controls)

    def entered(self):
        self.refresh()

    def refresh(self):
        from runtime_support import Cancelled
        from PySide6.QtWidgets import QMessageBox
        try:
            rows, self.next_cursor = run(self, event_page, (self.path, self.kind, self.cursors[-1], self.code, self.versions),
                                         '读取配置变更记录')
        except Cancelled:
            return
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, '变更记录读取失败', str(exc))
            return
        self.identity = [row[0] for row in rows]
        self.model.replace([row[1:] for row in rows])
        self.note.setText(f'第 {len(self.cursors)} 页 · {len(rows)} 条留存记录' if rows else '暂无留存变更。')
        self.previous.setEnabled(len(self.cursors) > 1)
        self.following.setEnabled(self.next_cursor is not None)
        self.inspect.setEnabled(bool(rows))
        if rows:
            self.table.selectRow(0)

    def turn(self, forward):
        if forward and self.next_cursor is not None:
            self.cursors.append(self.next_cursor)
        elif not forward and len(self.cursors) > 1:
            self.cursors.pop()
        self.refresh()

    def detail(self):
        index = self.table.currentIndex().row()
        if not 0 <= index < len(self.identity):
            return
        from PySide6.QtWidgets import QMessageBox
        try:
            if self.versions:
                with closing(wr.read_connection(self.path)) as db:
                    row = db.execute('SELECT after_value FROM replenishment_plan_events WHERE id=?',
                                     (self.identity[index],)).fetchone()
                if row is None:
                    raise ValueError('版本已不可用，请刷新')
                from configuration_plans_ui import show_plan
                show_plan(self, wr.loads(row[0]))
                return
            rows = event_details(self.path, self.kind, self.identity[index])
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, '无法读取变更', str(exc))
            return
        show_rows(self, '留存变更明细', ('字段或门店编码', '原值', '新值'), rows)
