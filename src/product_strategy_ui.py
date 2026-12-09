"""Product operating policies in the existing configuration workbench."""
from contextlib import closing
from sqlite3 import Error as SqliteError

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout, QLineEdit, QMessageBox,
                               QPushButton, QVBoxLayout, QWidget)

from business_ui import grid, run
from configuration_ui import Board, fit_dialog
from daily_desk import Brief, menu_button
from fulfillment_widgets import Metrics
from product_strategy_editor import BatchEditor, Editor
import product_strategies as policies
import product_strategies_io as spreadsheets
from result_semantics import fmt
from runtime_support import Cancelled, checkpoint
from store_profiles import FIELDS, Repository as StoreRepository
from ui_controls import button, label
from work_repository import read_connection, today

TAB = '商品经营策略'
COLUMNS = (
    ('check', '选', 34), ('name', '策略名称', 155), ('minimum', '最低持有量', 105),
    ('store', '适用门店', 140), ('product', '商品名称', 175), ('sku', '商品编码', 115), ('unit', '库存单位', 78),
    ('start', '生效日期', 103), ('end', '失效日期', 103), ('status', '状态', 77), ('reason', '经营原因', 160),
)
VIEW_HEADERS = ('门店', '门店编码', '商品编码', '商品名称', '有效下限', '单位', '命中策略与版本')
VIEW_WIDTHS = (145, 92, 106, 174, 96, 64, 322)


def set_widths(table, widths):
    table.reading_controller.apply()
    for column, width in enumerate(widths):
        table.setColumnWidth(column, width)


def readonly_rows(parent, title, headers, rows, note, widths):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    layout.addWidget(label(title, 'consoleHeading'))
    layout.addWidget(label(note, 'muted'))
    table, _ = grid(dialog, headers, rows)
    set_widths(table, widths)
    table.horizontalHeader().setStretchLastSection(True)
    layout.addWidget(table, 1)
    close = QPushButton('关闭')
    close.clicked.connect(dialog.reject)
    layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
    fit_dialog(dialog, 1330, 590)
    dialog.exec()


def entry_label(entry):
    return f"{entry['name']} V{entry['revision']:03d}" if entry.get('revision') else entry['name']+'（本次预览）'


def roster(path):
    snapshot = StoreRepository(path).snapshot()
    blank = dict.fromkeys(FIELDS, '')
    blank.update(template=None, target=None)
    stores = {code: {**blank, 'name': name, 'code': code} for code, name in snapshot['directory'].items()}
    stores.update(snapshot['profiles'])
    return stores


def context(path, catalog_repository, loaded, progress, cancel):
    from product_strategy_identity import index
    stores = roster(path)
    checkpoint(cancel)
    progress('读取已确认的门店、商品编码与库存单位')
    catalogs = catalog_repository.catalogs()
    values = index(catalogs, loaded, cancel)
    return stores, values


def filing(path, target, sha, progress, cancel):
    from source_archive import export
    with closing(read_connection(path)) as db:
        return export(db, sha, target, cancel=cancel)


def newest_names(entries):
    return '、'.join(entry_label(p) for p in entries)


def effective_table(rows, stores):
    return [(stores.get(store, {}).get('name', store), store, sku, rules[0]['product'], amount,
             rules[0]['unit'] if len({p['unit'] for p in rules}) == 1 else '单位待核', newest_names(rules))
            for store, sku, amount, rules in rows]


def open_for_store(host, code=None, *, new_scope=None):
    from configuration_home import open_view
    open_view(host, 'parameters', TAB)
    page = host.configuration_scenes['parameters'].tabs.views[TAB]
    page.store_scope = code or ''
    page.search.setText(code or '')
    page.filter()
    page.board.group_list.setCurrentRow(1 if code and new_scope is None else 0)
    if new_scope:
        page.perform(lambda: page.edit('new', new_scope))


class Preview(QDialog):
    def __init__(self, parent, proposal, parser_errors, actor='', source=False):
        super().__init__(parent)
        self.setWindowTitle('商品经营策略 · 差异预览')
        self.setObjectName('productStrategyPreview')
        self.proposal = proposal
        self.errors = [*parser_errors, *proposal['notices']]
        pairs = proposal['pairs']
        layout = QVBoxLayout(self)
        valid = len({r['store'] for r in pairs})
        items = len({r['sku'] for r in pairs})
        existing = sum(len(r['existing']) for r in pairs)
        overlap = sum(len(r['overlap']) for r in pairs)
        changed = sum(bool(r['effective_changes']) for r in pairs)
        metrics = Metrics(('适用门店', '涉及商品', '门店商品组合', '有下限变化'), '预览本次明确选择的组合')
        metrics.set({'适用门店': f'{valid} 家', '涉及商品': f'{items} 款',
                     '门店商品组合':len(pairs), '有下限变化': changed})
        layout.addWidget(metrics)
        invalid_stores = sum('门店身份' in r['reason'] for r in self.errors)
        invalid_products = sum('商品身份' in r['reason'] for r in self.errors)
        layout.addWidget(label(f"已有策略 {existing} 条 · 重叠 {overlap} 条 · 将保存 {len(proposal['changes'])} 条"
                               f" · 无效门店 {invalid_stores} · 商品待核 {invalid_products} · 待修正 {len(self.errors)} 行", 'muted'))
        layout.addWidget(label('预览业务日期 '+proposal['day']+'。同一日期重叠的有效下限取最大值。', 'muted'))
        rows = []
        for r in pairs:
            timeline = '；'.join(f'{d}  {fmt(old)} → {fmt(new)}' for d, old, new in r['effective_changes'])
            rows.append((r['store'], r['sku'], fmt(r['before']), fmt(r['after']), newest_names(r['overlap']) or '—',
                         timeline or '生效下限无变化'))
        main, _ = grid(self, ('门店编码','商品编码','当日原下限','当日新下限','重叠策略','有效期内的变化'), rows)
        main.setObjectName('productStrategyDiffTable')
        set_widths(main, (114, 120, 105, 105, 196, 265))
        main.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(main, 1)
        if self.errors:
            errors, _ = grid(self, ('原表行','门店编码','商品编码','待处理原因'),
                             [(x['line'],x['store'],x['sku'],x['reason']) for x in self.errors])
            set_widths(errors, (82, 116, 116, 440))
            errors.horizontalHeader().setStretchLastSection(True)
            layout.addWidget(errors, 1)
        footer = QHBoxLayout()
        self.actor = QLineEdit(actor)
        self.actor.setPlaceholderText('维护人')
        self.actor.setMaxLength(60)
        if not self.errors and proposal['changes']:
            footer.addWidget(label('维护人'))
            footer.addWidget(self.actor)
        footer.addStretch()
        if self.errors and source:
            footer.addWidget(button('导出失败记录', lambda: parent.perform(lambda: parent.export('errors', self.errors))))
        footer.addWidget(button('返回', self.reject))
        self.save = button('确认保存策略', self.accept, True)
        self.save.setEnabled(not self.errors and bool(proposal['changes']) and bool(actor.strip()))
        self.actor.textChanged.connect(lambda value: self.save.setEnabled(
            not self.errors and bool(proposal['changes']) and bool(value.strip())))
        footer.addWidget(self.save)
        layout.addLayout(footer)
        fit_dialog(self, 1120, 625)


class ProductStrategies(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.repo = policies.Repository(host.work_repository.path)
        self.entries, self.stores, self.visible = {}, {}, []
        self.day = today()
        self.store_scope = ''
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(6)
        self.metrics = Metrics(('生效策略','涉及门店','涉及商品','即将到期'), '当前策略，截止日含当日')
        layout.addWidget(self.metrics)
        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('搜索策略名称／门店／商品名称或编码')
        bar.addWidget(self.search, 2)
        self.date = QLineEdit()
        self.date.setClearButtonEnabled(True)
        self.date.setPlaceholderText('有效日期')
        self.date.setToolTip('查询日期格式为 YYYY-MM-DD')
        self.date.setMaximumWidth(170)
        bar.addWidget(self.date)
        self.reason = QLineEdit()
        self.reason.setClearButtonEnabled(True)
        self.reason.setPlaceholderText('经营原因')
        bar.addWidget(self.reason, 1)
        bar.addWidget(button('清空筛选', self.clear_filters))
        layout.addLayout(bar)
        view = {'维护字段': tuple(key for key,_,_ in COLUMNS),
                '有效期核对': ('name','store','sku','minimum','unit','start','end','status')}
        groups = (('all','全部策略'), *((name,name) for name in policies.STATES))
        self.board = Board(self, 'productStrategies', '指定最低持有量清单', COLUMNS, groups,
                           details=True, action=lambda: self.perform(lambda: self.edit('edit')),
                           action_text='编辑当前策略', field_views=view)
        self.board.toolbar.insertWidget(1, menu_button('导出 / 模板', [
            ('下载维护模板', lambda: self.perform(lambda: self.export('template'))),
            ('导出全部策略', lambda: self.perform(lambda: self.export('all'))),
            ('导出当前筛选', lambda: self.perform(lambda: self.export('filtered'))),
            ('导出当前有效下限', lambda: self.perform(lambda: self.export('effective'))),
        ]))
        self.board.toolbar.insertWidget(2, button('查看有效下限', lambda: self.perform(self.show_effective)))
        maintenance = menu_button('更多维护', [
            ('复制当前策略', lambda: self.perform(lambda: self.edit('copy'))),
            ('查看历史版本', lambda: self.perform(self.history)),
        ])
        self.board.toolbar.insertWidget(3, maintenance)
        layout.addWidget(self.board, 1)
        self.note = Brief()
        layout.addWidget(self.note)
        footer = QHBoxLayout()
        self.scope = Brief()
        footer.addWidget(self.scope, 1)
        self.import_button = button('批量导入', lambda: self.perform(self.import_book))
        self.edit_button = button('编辑', lambda: self.perform(lambda: self.edit('edit')))
        self.bulk_button = button('批量调整', lambda: self.perform(self.bulk))
        self.stop = button('停用', lambda: self.perform(lambda: self.activate(False)))
        self.restore = button('恢复', lambda: self.perform(lambda: self.activate(True)))
        self.add = button('新建策略', lambda: self.perform(lambda: self.edit('new')), True)
        for control in (self.import_button, self.edit_button, self.bulk_button, self.stop, self.restore, self.add):
            footer.addWidget(control)
        layout.addLayout(footer)
        self.board.focused.connect(self.selection)
        self.board.grouped.connect(self.filter)
        self.board.model.changed.connect(self.selection)
        self.board.table.doubleClicked.connect(lambda *_: self.perform(lambda: self.edit('edit')))
        timer = self.timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(160)
        timer.timeout.connect(self.filter)
        for widget in (self.search, self.reason, self.date):
            widget.textChanged.connect(lambda _: timer.start())

    def perform(self, action):
        try:
            return action()
        except Cancelled:
            return None
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, TAB, str(exc))
            return None
        except SqliteError as exc:
            QMessageBox.warning(self, TAB, str(exc))
            return None

    def entered(self):
        def refresh():
            self.stores = roster(self.repo.path)
            self.entries = {p['id']: p for p in self.repo.list()}
            self.filter()
        self.perform(refresh)

    def clear_filters(self):
        self.store_scope = ''
        for widget in (self.search, self.reason, self.date):
            widget.clear()
        self.board.group_list.setCurrentRow(0)
        self.filter()

    def store_name(self, p):
        return self.stores.get(p['store'], {}).get('name') or p['store']

    def filter(self, *_):
        try:
            end = policies.end_date(self.date.text())
        except ValueError:
            self.note.update_text('有效日请使用 YYYY-MM-DD。')
            return
        self.day = end or today()
        group = self.board.group()
        terms = self.search.text().casefold().split()
        reasons = self.reason.text().casefold().split()
        entries = self.entries.values()
        current = [p for p in entries if policies.status(p, self.day) == '生效中']
        self.metrics.set({'生效策略':len(current), '涉及门店':f"{len({p['store'] for p in current})} 家",
                          '涉及商品':f"{len({p['sku'] for p in current})} 款",
                          '即将到期':sum(policies.expiring(p, self.day) for p in current)})
        self.visible = []
        for p in entries:
            if self.store_scope and p['store'] != self.store_scope:
                continue
            state = policies.status(p, self.day)
            if ((end and group in ('all','生效中','即将到期') and state != '生效中')
                or group == '即将到期' and not policies.expiring(p, self.day)
                or group not in ('all','即将到期') and state != group):
                continue
            field = ' '.join((p['name'],self.store_name(p),p['store'],p['sku'],p['product'])).casefold()
            if all(word in field for word in terms) and all(word in p['reason'].casefold() for word in reasons):
                self.visible.append(p)
        rows = [(p['id'], ['',p['name'],p['minimum'],self.store_name(p),p['product'],p['sku'],p['unit'],
                           p['start'],p['end'] or '长期有效',policies.status(p,self.day),p['reason']]) for p in self.visible]
        self.board.replace(rows, self.entries)
        detail = ('按 '+self.day+' 查看生效状态 · 14 天内到期计入即将到期'
                  if self.entries else '暂无商品经营策略。可新建，或下载模板后批量导入。')
        self.note.update_text(f'限定门店 {self.store_scope} · '+detail if self.store_scope else detail)

    def selected(self):
        keys = self.board.model.checked
        if not keys and self.board.current():
            keys = (self.board.current(),)
        return [self.entries[ident] for ident in sorted(keys) if ident in self.entries]

    def selection(self, *_):
        focused = self.entries.get(self.board.current())
        self.scope.update_text(self.board.selection_caption())
        chosen = self.selected()
        self.edit_button.setEnabled(bool(focused))
        self.bulk_button.setEnabled(bool(chosen))
        self.stop.setEnabled(any(p['enabled'] for p in chosen))
        self.restore.setEnabled(any(not p['enabled'] for p in chosen))
        if not focused:
            self.board.summary.set_details('策略详情', (), False)
            return
        matches = [p for p in self.entries.values() if p['id'] != focused['id'] and p['enabled']
                   and focused['enabled'] and policies.overlap(p, focused)]
        maximum = policies.active_max([focused, *matches], self.day)
        self.board.summary.set_details(focused['name'], (
            ('门店', self.store_name(focused)+' · '+focused['store']), ('商品', focused['product']+' · '+focused['sku']),
            ('指定下限', f"{focused['minimum']:g} {focused['unit']}"),
            ('有效期', focused['start']+' 至 '+(focused['end'] or '长期有效')),
            ('当前状态', policies.status(focused, self.day)), ('当日有效下限', fmt(maximum)),
            ('当前版本', f"V{focused['revision']:03d}"), ('经营原因', focused['reason']),
            ('重叠策略', newest_names(matches) or '—'), ('创建时间', focused['created']),
            ('更新维护', focused['saved']+' · '+focused['operator']),
        ), True)

    def actor(self):
        return QSettings().value('productHoldingOperator', '', str)

    def load_context(self):
        return run(self, context, (self.repo.path, self.host.catalog_repository, self.host.loaded), '读取门店和商品资料')

    def edit(self, mode, scope=()):
        focused = self.entries.get(self.board.current()) if mode != 'new' else None
        if mode != 'new' and not focused:
            return
        stores, products = self.load_context()
        if mode == 'copy':
            focused = {**focused, 'name': focused['name'][:96]+' 副本'}
        scoped = scope or ((self.store_scope,) if self.store_scope else ())
        editor = Editor(self, stores, products, self.day, self.actor(), focused, edit=mode=='edit', store_scope=scoped)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.review(editor.requests, stores, products, actor=editor.actor.text())

    def bulk(self):
        rows = self.selected()
        if not rows:
            return
        dialog = BatchEditor(self, rows, self.actor())
        if dialog.exec() == QDialog.DialogCode.Accepted:
            stores, products = self.load_context()
            self.review(dialog.requests(), stores, products, actor=dialog.actor.text())

    def activate(self, enabled):
        requests = [{'id': p['id'], 'expected': p['revision'], 'enabled': enabled} for p in self.selected()
                    if p['enabled'] != enabled]
        if requests:
            stores, products = self.load_context() if enabled else (self.stores, {})
            self.review(requests, stores, products, actor=self.actor())

    def review(self, requests, stores, products, *, actor='', source=None, errors=()):
        def prepare(progress, cancel):
            checkpoint(cancel)
            return self.repo.preview(requests, stores, products, self.day)
        proposal = run(self, prepare, (), '核对指定商品最低持有量')
        dialog = Preview(self, proposal, errors, actor, source=bool(source))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        operator = dialog.actor.text().strip()
        saved = run(self, self.repo.save, (proposal, stores, products, operator, source), '保存商品经营策略')
        if saved:
            QSettings().setValue('productHoldingOperator', operator)
            self.entered()
            self.note.update_text(f'已保存 {len(saved)} 条策略版本。后续新算按其业务日期解析。')
            desk = getattr(self.host, 'daily_desk', None)
            if desk:
                self.host.__dict__.pop('_product_holding_scope_cache', None)
                desk.schedule()

    def import_book(self):
        path, _ = QFileDialog.getOpenFileName(self, '批量导入商品经营策略', '', 'Excel (*.xlsx)')
        if path:
            requests, errors, source = run(self, spreadsheets.scan, (path,), '读取策略 Excel')
            if not requests and not errors:
                raise ValueError('维护表没有可导入记录')
            stores, products = self.load_context()
            self.review(requests, stores, products, actor=self.actor(), source=source, errors=errors)

    def current_effective(self, *, filtered=False):
        scope = {(p['store'],p['sku']) for p in self.visible} if filtered else None
        return effective_table([x for x in policies.effective_rows(self.entries.values(), self.day)
                                if scope is None or (x[0],x[1]) in scope], self.stores)

    def show_effective(self):
        readonly_rows(self, '门店商品有效最低持有量', VIEW_HEADERS, self.current_effective(filtered=True),
                      '业务日期 '+self.day+' · 按当前筛选命中的门店商品组合取全部有效策略', VIEW_WIDTHS)

    def export(self, mode, rows=None):
        filenames = {'template':'指定商品最低持有量维护模板','all':'全部商品经营策略','filtered':'筛选商品经营策略',
                     'effective':'当前有效最低持有量','errors':'商品经营策略失败记录'}
        path, _ = QFileDialog.getSaveFileName(self, filenames[mode], filenames[mode]+'.xlsx', 'Excel (*.xlsx)')
        if not path:
            return
        if rows is None:
            rows = {'template':lambda: (), 'all':lambda: list(self.entries.values()), 'filtered':lambda: self.visible,
                    'effective':lambda: [(self.day, *r) for r in self.current_effective()]}[mode]()
        value = run(self, spreadsheets.export, (path, mode, rows, self.day), '导出商品策略 Excel')
        self.note.update_text('已导出 '+value)

    def history(self):
        ident = self.board.current()
        if not ident:
            return
        rows = self.repo.history(ident)
        dialog = QDialog(self)
        dialog.setWindowTitle('商品经营策略 · 历史版本')
        layout = QVBoxLayout(dialog)
        headers = ('版本','操作','策略名称','下限','库存单位','生效日','失效日','经营原因','维护人','时间','导入原件')
        table, _ = grid(dialog, headers, [(f"V{p['revision']:03d}",p['action'],p['name'],p['minimum'],p['unit'],
                       p['start'],p['end'] or '长期有效',p['reason'],p['operator'],p['saved'],
                       p.get('source',{}).get('name','—')) for p in rows])
        set_widths(table, (72,63,141,70,80,110,110,180,90,160,195))
        layout.addWidget(table, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        def import_source():
            row = table.currentIndex().row()
            source = rows[row].get('source') if row >= 0 else None
            if source:
                target, _ = QFileDialog.getSaveFileName(dialog, '导出历史导入原件', source['name'], 'Excel (*.xlsx)')
                if target:
                    run(dialog, filing, (self.repo.path, target, source['sha']), '导出原始维护表')
        actions.addWidget(button('导出所选版本导入原件', lambda: self.perform(import_source)))
        actions.addWidget(button('关闭', dialog.reject))
        layout.addLayout(actions)
        fit_dialog(dialog, 1140, 490)
        dialog.exec()
