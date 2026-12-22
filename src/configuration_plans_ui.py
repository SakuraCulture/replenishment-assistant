"""Browse and adopt existing replenishment plans without modifying their records."""
from contextlib import closing
from sqlite3 import Error as SQLiteError
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout, QWidget

import configuration_actions as actions
import configuration_data as data
from business_ui import grid
from configuration_history_ui import EventPage
from configuration_ui import Board, Tabs, heading
from daily_desk import Brief, menu_button
from fulfillment_widgets import Metrics
from replenishment_plans import Repository
from store_profiles import Repository as StoreRepository
from ui_controls import button, label


class PlansPage(QWidget):
    configuration_route = 'plans'

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)
        heading(layout, '补货计划库', (button('刷新', self.entered),))
        self.tabs = Tabs(self, (
            ('补货计划', lambda: Plans(host)),
            ('计划版本', lambda: EventPage(self, host.work_repository.path, 'plan', versions=True)),
            ('历史记录', lambda: EventPage(self, host.work_repository.path, 'plan')),
        ))
        layout.addWidget(self.tabs, 1)

    def entered(self):
        self.tabs.entered()


class Plans(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.path = host, host.work_repository.path
        self.plans, self.links = {}, {}
        self.store_focus = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.metrics = Metrics(('可用计划', '覆盖门店', '当前选中计划', '计划门店'), '当前保存的补货计划')
        layout.addWidget(self.metrics)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索计划名称或门店名称 / 编码')
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        cols = (
            ('name', '计划名称', 180), ('version', '版本', 79), ('stores', '门店数', 74),
            ('scope', '参数来源', 144), ('schedule', '定时引用', 98), ('state', '状态', 72),
            ('time', '最近变更', 188),
        )
        self.board = Board(self, 'replenishmentPlanLibrary', '补货计划清单', cols,
                           (('all','全部计划'), ('current','本次采用'), ('timed','有定时引用'),
                            ('legacy','旧版勾选参数'), ('per_store','逐店选择方案')),
                           selectable=False, details=True, action=self.view_members, action_text='查看逐店参数选择')
        self.board.toolbar.insertWidget(1, menu_button('导入 / 导出', [
            ('批量导入补货计划', lambda: self.manage('import_table')),
            ('导出可回导的计划表', lambda: self.manage('export_table')),
            ('下载补货计划模板', self.download),
        ]))
        self.board.toolbar.insertWidget(2, menu_button('更多操作', [
            ('新建补货计划', lambda: self.manage('new')),
            ('复制选中计划', lambda: self.manage('copy')),
            ('将旧预案改为逐店选择参数', lambda: self.manage('convert')),
            ('删除选中计划', lambda: self.manage('remove')),
        ]))
        from joined_filter_ui import FilterBar, Field, columns
        fields = columns([c[1] for c in cols],mapping={1:Field('version','版本','code'),
                                                     4:Field('refs','定时引用','number')})
        self.joined = FilterBar('config.plans', (*fields, Field('stores','门店编码','tags'),
            Field('names','门店名称','tags')), self, table=self.board.table, compact=True,
            scope_note='按计划筛选 · 采用时仍为完整计划')
        self.joined.changed.connect(self.filter)
        layout.addWidget(self.joined)
        layout.addWidget(self.board, 1)
        footer = QHBoxLayout()
        self.note = Brief('')
        self.note.setObjectName('muted')
        footer.addWidget(self.note, 1)
        self.edit = button('编辑计划', lambda: self.manage('edit'))
        self.adopt = button('采用补货计划', lambda: self.manage('adopt'), True)
        footer.addWidget(self.edit)
        footer.addWidget(self.adopt)
        layout.addLayout(footer)
        self.board.table.doubleClicked.connect(lambda *_: self.view_members())
        self.board.grouped.connect(self.filter)
        self.board.focused.connect(self.summary)
        self.search.textChanged.connect(self.filter)

    def entered(self):
        try:
            self.plans = {p['id']:p for p in Repository(self.path).list()}
            self.store_snapshot = StoreRepository(self.path).snapshot()
            self.links = data.schedule_links(self.path)
            self.link_note = ''
            from work_repository import read_connection
            with closing(read_connection(self.path)) as db:
                self.scheme_names = {pid:name for pid,name in db.execute(
                    'SELECT id,name FROM presets WHERE archived=0 ORDER BY version')}
        except (OSError, ValueError, RuntimeError, SQLiteError) as exc:
            self.plans, self.links = {}, {}
            self.board.replace([])
            self.note.update_text('计划待核 · ' + str(exc))
            return
        self.filter()
        notice=getattr(self.host,'plan_saved_notice',None)
        if notice:
            self.board.focus(notice[0])
            self.note.update_text(notice[1])
            self.host.plan_saved_notice=None
        import plan_parameters as local
        for op,text in local.pending(self.host.work_repository):
            self.note.update_text(text+' · 原操作 '+op[:8])
            try:local.marker(self.path,op).unlink(missing_ok=True)
            except OSError:pass

    def current(self):
        return self.plans.get(self.board.current())

    def focus_store(self, code):
        self.store_focus = code
        self.board.group_list.setCurrentRow(0)
        self.search.setText(code)
        self.filter()

    def filter(self, *_):
        group = self.board.group()
        words = self.search.text().lower().split()
        if self.store_focus != self.search.text():
            self.store_focus = None
        adopted = (self.host.active_plan or {}).get('id')
        rows = []
        for pid, plan in self.plans.items():
            if group == 'current' and pid != adopted or group == 'timed' and not self.links.get(pid):
                continue
            per_store = plan.get('parameter_mode') == 'per_store_presets'
            if group == 'legacy' and per_store or group == 'per_store' and not per_store:
                continue
            terms = (' '.join([plan['name'], *(s['name']+' '+s['code'] for s in plan['stores'])])).lower()
            if self.store_focus and not any(s['code'] == self.store_focus for s in plan['stores']):
                continue
            if not self.store_focus and not all(word in terms for word in words):
                continue
            rows.append((pid, (plan['name'], f"V{plan['revision']:03d}", len(plan['stores']),
                               '逐店选择方案' if per_store else '旧版勾选参数', len(self.links.get(pid, ())),
                               '可用', plan['updated'])))
        def project(row):
            from joined_fields import fact
            stores = self.plans[row[0]]['stores']
            return dict(fact(self.joined.fields,row[1]),stores=tuple(s['code'] for s in stores),
                        names=tuple(s['name'] for s in stores))
        rows = self.joined.match(rows,project,lambda r:r[0])
        self.board.replace(rows)

    def summary(self):
        plan = self.current()
        self.metrics.set({'可用计划':len(self.plans), '当前选中计划':plan['name'] if plan else '—',
                          '计划门店':len(plan['stores']) if plan else '—',
                          '覆盖门店':len({s['code'] for p in self.plans.values() for s in p['stores']})})
        self.note.update_text(f'筛选 {len(self.board.model.keys)} 个计划 · 采用时冻结本次配置')
        self.edit.setEnabled(plan is not None)
        self.adopt.setEnabled(plan is not None and not self.host.readonly and self.host.worker is None)
        if not plan:
            self.board.summary.set_details('补货计划摘要', (), False)
            return
        specified = sum(bool(entry.get('preset_id')) for entry in plan['stores'])
        selected = (self.host.active_plan or {})
        self.board.summary.set_details(plan['name'], [
            ('计划版本', f"V{plan['revision']:03d}"), ('计划门店', len(plan['stores'])),
            ('参数来源', '逐店选择方案' if plan.get('parameter_mode') == 'per_store_presets' else '旧版勾选参数'),
            ('本计划调整', f"{sum(len(s.get('plan_override',{}).get('changes',[])) for s in plan['stores'])} 项"),
            ('指定参数方案', f'{specified} 家'), ('定时引用', '、'.join(sorted(self.links.get(plan['id'], ()))) or '未引用'),
            ('本次采用版本', f"V{selected['revision']:03d}" if selected.get('id') == plan['id'] else '未采用'),
            ('最近变更', plan['updated']), ('备注', plan.get('note'))])

    def download(self):
        from import_ui import download
        download(self, 'replenishment_plans')

    def manage(self, action):
        plan = self.current() if action not in ('new', 'import_table', 'export_table') else None
        if not plan and action not in ('new', 'import_table', 'export_table'):
            return
        try:
            accepted = actions.plan_action(self.host, action, plan)
            if accepted and action == 'adopt':
                self.host.show_section(1)
            self.entered()
        except Exception as exc:
            QMessageBox.warning(self, '补货计划库', str(exc))

    def view_members(self):
        if plan := self.current():
            show_plan(self, plan, self.store_snapshot['configs'], self.scheme_names)


def show_plan(parent, plan, configs=None, scheme_names=None):
    from configuration_ui import fit_dialog

    dialog = QDialog(parent)
    dialog.setObjectName('planStoreDetails')
    dialog.setWindowTitle('计划门店清单')
    layout = QVBoxLayout(dialog)
    heading(layout, plan['name'], (button('关闭', dialog.reject),))
    layout.addWidget(label(f"V{plan['revision']:03d} · {len(plan['stores'])} 家门店", 'muted'))
    configs, scheme_names = configs or {}, scheme_names or {}
    rows = []
    for order, entry in enumerate(plan['stores'], 1):
        code = entry['code']
        pid = entry.get('preset_id')
        names = scheme_names.get(pid, pid) if pid else '—'
        origin = ('指定参数方案' if pid else '门店默认') if plan.get('parameter_mode') == 'per_store_presets' else '旧版勾选参数'
        ui = configs.get(code, {}).get('ui')
        from plan_parameters import describe
        rows.append((order, entry['name'], code, origin, names, data.supply(ui) if ui is not None else '—',describe(entry) or '随来源'))
    table, _ = grid(dialog, ('执行顺序','门店名称','门店编码','参数来源','指定方案','默认供货关系','本计划指定'), rows)
    table.setObjectName('replenishmentPlanMembers')
    from joined_filter_ui import business_grid, Field
    dialog.members=table
    dialog.joined_members=business_grid('config.plans.members',dialog,layout,table,
                         '仅查预案 · 不更改执行顺序和计划门店',mapping={0:Field('sequence','执行顺序','number')})
    layout.addWidget(table, 1)
    fit_dialog(dialog, 1080, 660)
    dialog.exec()
