"""Policy task overview and version-aware execution pages in the main window."""
from collections import Counter
from decimal import Decimal

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QInputDialog,
                               QSplitter, QVBoxLayout, QWidget)

import policy_execution
import policy_overview
import policy_revision as revision
import special_plans as plans
from business_ui import run
from configuration_ui import fit_dialog, panel
from console_layout import ResponsiveGrid
from daily_desk import Brief, Indicators, menu_button, row, scroll_pane
from daily_plan_editor import table
from interaction_ui import review_rows
from policy_editor_ui import choice
from ui_controls import button, label

STATES = ('全部时段', '有效期内', '未到时段', '已到期', '已暂停', '已终止')
VIEWS = ('政策总览', '政策目标', '分配与差额', '轮次与仓单', '采购与实收')


def version_title(version):
    return f'V{version:03d}'


def actions(layout):
    return [layout.itemAt(i).widget() for i in range(layout.count()) if layout.itemAt(i).widget() is not None]


def read_only():
    note = QLabel()
    note.setTextFormat(Qt.TextFormat.PlainText)
    note.setWordWrap(True)
    return note


class PolicyWorkspace:
    def __init__(self, desk, layout, top, imports):
        self.desk = desk
        self.body = None
        self.active_plan = None
        self.execution = None
        self.execution_error = ''
        self.versions = []
        toolbar = actions(top)
        self.import_actions = actions(imports)
        for widget in (*toolbar,*self.import_actions):
            widget.hide()
        self.title = label('政策任务总览', 'consoleTitle')
        self.on_note = Brief()
        self.policy_id = Brief()
        self.detail_toggle = button('详情栏',self.toggle_detail)
        self.detail_toggle.setCheckable(True)
        self.detail_toggle.setChecked(True)
        self.maintenance = menu_button('更多维护', (
            ('下载政策导入模板', desk.policy_template), ('导入旧方案或货盘', lambda: desk.edit(False, legacy=True)),
            ('定时分配记录', desk.timed_records), ('历史版本', self.history),
            ('暂停、恢复或终止政策', self.edit_state),
            (None,None), ('设置经办人', self.set_actor),
            ('切换全局门店政策开关', desk.on.click), ('已删除政策', desk.show_deleted.click),
            ('删除所选政策', desk.policy_delete_button)))
        layout.insertLayout(0, row(self.title,None,self.detail_toggle,desk.revise_button,
                                   button('刷新', lambda: desk.reload(desk.plans.currentData(), keep_scope=True)),
                                   self.maintenance))
        desk.revise_button.show()
        layout.removeItem(top)
        layout.removeItem(imports)
        layout.insertLayout(1, row(self.policy_id, self.on_note))
        overview = desk.policy_list_page
        self.build_overview(overview)
        self.target_page = self.build_targets()
        desk.tabs.addTab(self.target_page, '政策目标')
        self.build_rounds()
        self.build_purchases()
        self.pages = (overview, self.target_page, desk.round_page, desk.packet_page, desk.purchase_page)
        self.nav = [button(name, lambda _=False, page=page: self.goto(page)) for name,page in zip(VIEWS,self.pages)]
        for control in self.nav:
            control.setObjectName('dailyStep')
        layout.insertWidget(2, ResponsiveGrid(self.nav,len(self.nav),92,spacing=5))
        desk.tabs.tabBar().hide()
        desk.tabs.setStyleSheet('QTabWidget::pane { border: 0; }')
        desk.tabs.currentChanged.connect(self.page_changed)
        self.page_changed()

    def build_overview(self, page):
        desk = self.desk
        layout = page.layout()
        options = layout.itemAt(0).layout()
        counts = layout.itemAt(1).layout()
        desk.policy_delete_button.hide()
        desk.show_deleted.hide()
        self.time_filter = choice(STATES)
        self.time_filter.currentIndexChanged.connect(desk.draw_policy_list)
        desk.policy_search.setPlaceholderText('名称 / 政策编号 / 门店名称或编码')
        options.insertWidget(3, desk.policy_filter)
        options.insertWidget(4, self.time_filter)
        counts.removeWidget(desk.policy_totals)
        desk.policy_totals.hide()
        layout.removeItem(counts)
        self.metrics = Indicators(('有效期内政策', '待继续分配', '待关联 PO 的政策', '依据待核政策'))
        layout.insertWidget(0, self.metrics)
        layout.removeWidget(desk.policy_list)
        center, center_layout = panel()
        center_layout.addWidget(label('政策清单','consoleHeading'))
        from joined_filter_ui import Surfaces
        desk.overview_filters=Surfaces(center,center_layout,'policy.overview',desk.draw_policy_list)
        center_layout.addWidget(desk.policy_list, 1)
        detail, detail_layout = panel()
        detail_layout.addWidget(label('当前政策', 'consoleHeading'))
        self.overview_detail = read_only()
        detail_layout.addWidget(self.overview_detail)
        detail_layout.addStretch(1)
        self.continue_policy = button('继续处理政策', self.open_recommended, True)
        detail_layout.addWidget(self.continue_policy)
        self.detail_pane = scroll_pane(detail)
        self.detail_pane.setMinimumWidth(192)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(center)
        split.addWidget(self.detail_pane)
        split.setChildrenCollapsible(False)
        split.setStretchFactor(0,1)
        split.setSizes([800,260])
        layout.insertWidget(2, split, 1)
        layout.addLayout(row(None,button('导入政策',lambda:desk.edit(False, import_first=True)),desk.new_button))
        desk.new_button.setObjectName('primary')
        desk.new_button.show()
        desk.policy_list.itemSelectionChanged.connect(self.overview_state)
        desk.policy_group.currentIndexChanged.connect(lambda: self.time_filter.setEnabled(desk.policy_group.currentIndex()==0))

    def toggle_detail(self, visible):
        self.detail_pane.setVisible(visible)
        self.target_side.setVisible(visible)

    def overview_state(self):
        desk = self.desk
        current = desk.policy_list.currentRow()
        selected = desk.pending_rows[current] if 0<=current<len(desk.pending_rows) else ((),())
        keys, cells = selected
        if keys and desk.policy_group.currentIndex()==0:
            summary = '\n'.join((str(cells[0]), '分配情况 '+str(cells[1]), '关联有效 PO '+str(cells[2]),
                                  '无差额／目标 '+str(cells[3]), '待核目标 '+str(cells[5]),
                                  '有效期 '+str(cells[-1])))
        elif keys:
            summary = f'{cells[0]}\n{cells[1]}\n相关政策 {len(keys)} 项'
        else:
            summary = '请选择政策或门店。'
        recommendation = self.recommendation(keys[0]) if len(keys) == 1 else None
        self.continue_policy.setEnabled(bool(keys))
        self.continue_policy.setText(recommendation[0] if recommendation else '继续处理政策')
        if recommendation:
            summary += '\n下一步 · '+recommendation[0]
        self.overview_detail.setText(summary)
        stats = desk.policy_stats.values()
        active = {key for (key,),data,_ in desk.policy_entries if data[4]=='有效期内'}
        unknown = any(s.get('issue') or 'legacy' in s for s in stats)
        status_counts = Counter(data[4] for _,data,_ in desk.policy_entries)
        def total(pred, incomplete=False, rows=stats):
            count = sum(bool(pred(data)) for data in rows)
            return f'{count:,} 项'+('（已知）' if incomplete and count else '') if count or not incomplete else '待核'
        self.metrics.set({'有效期内政策': f'{status_counts["有效期内"]:,} 项',
                          '待继续分配': total(lambda s: s.get('gaps') or s.get('unsigned'),unknown,
                                             (desk.policy_stats[k] for k in active)),
                          '待关联 PO 的政策': total(lambda s:s.get('orders',0)>s.get('linked',0),unknown),
                          '依据待核政策': total(lambda s:s.get('issue') or s.get('review'))})
        if desk.tabs.currentWidget() is desk.policy_list_page:
            desk.revise_button.setEnabled(len(keys)==1 and not desk.show_deleted.isChecked() and
                                         desk.policy_group.currentIndex()==0)

    def recommendation(self, key):
        stats = self.desk.policy_stats.get(key, {})
        if stats.get('issue') or stats.get('review'):
            return '核对原执行依据', self.desk.round_page
        if stats.get('orders', 0) > stats.get('linked', 0):
            return '核对原仓单与 PO', self.desk.packet_page
        if stats.get('gaps') or stats.get('unsigned'):
            return '继续核对分配范围', self.desk.round_page
        return '查看政策目标', self.target_page

    def open_recommended(self):
        key = self.desk.open_policy()
        if key:
            self.desk.tabs.setCurrentWidget(self.recommendation(key)[1])

    def build_targets(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.target_filter = QLineEdit()
        self.target_filter.setPlaceholderText('门店或商品名称 / 编码')
        self.target_filter.textChanged.connect(self.render_targets)
        self.target_state = choice(('全部目标','当前采用','已取消'))
        self.target_state.currentIndexChanged.connect(self.render_targets)
        self.target_version = choice(('当前正式版本',))
        self.target_version.currentIndexChanged.connect(self.render_targets)
        layout.addLayout(row(QLabel('目标范围'),self.target_version,self.target_filter,self.target_state))
        self.target_note = Brief()
        layout.addWidget(self.target_note)
        self.target_grid = table('正式政策目标',
            ('门店名称 / 编码','商品名称 / SKU','目标类型','目标量','供货仓','目标状态','资料来源'),
            (236,278,113,97,122,104,143))
        from joined_policy import plan_bar
        from joined_filter import Field
        self.target_joined=plan_bar(page,layout,self.target_grid,self.render_targets,'targets',
            scope='在选定版本内查看目标 · 全版与筛选导出分开',mapping={
                0:Field('store','门店名称或编码'),1:Field('product','商品名称或编码'),
                3:Field('quantity','目标量','number')})
        detail, details = panel()
        details.addWidget(label('目标配置','consoleHeading'))
        self.target_detail = read_only()
        details.addWidget(self.target_detail)
        details.addStretch(1)
        details.addWidget(button('查看累计执行', lambda:self.goto(self.desk.packet_page)))
        self.target_side = scroll_pane(detail)
        self.target_side.setMinimumWidth(178)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(self.target_grid)
        split.addWidget(self.target_side)
        split.setStretchFactor(0,1)
        split.setSizes([820,225])
        layout.addWidget(split,1)
        layout.addLayout(row(button('返回政策总览',lambda:self.goto(self.desk.policy_list_page)), None,
                             button('历史版本',self.history),button('导出全部目标',lambda:self.export_targets(False)),
                             button('导出筛选目标',lambda:self.export_targets(True)),
                             button('查看分配与差额',lambda:self.goto(self.desk.round_page),True)))
        return page

    def build_rounds(self):
        desk = self.desk
        diff = desk.round_page.layout()
        self.round_metrics = Indicators(('本轮目标', '有效 PO', '仍有差额', '依据待核'))
        diff.insertWidget(0,self.round_metrics)
        toolbar = diff.itemAt(1).layout()
        self.scope_summary = Brief()
        diff.addLayout(row(self.scope_summary,None,desk.scope_button,
                           button('定时分配记录',desk.timed_records)))
        main = (desk.preview_button,desk.claim_button,desk.schedule_button)
        for control in actions(toolbar):
            if control not in main and control.text()!='采用仓资料':
                control.hide()
        toolbar.addWidget(menu_button('分配工具',((desk.confirm_button.text(),desk.confirm_button),)))
        desk.round_note.setWordWrap(False)
        desk.round_note.setSizePolicy(self.scope_summary.sizePolicy())
        layout = desk.packet_page.layout()
        tools = layout.itemAt(0).layout()
        operation_buttons = actions(tools)
        for control in operation_buttons:
            control.hide()
        self.packet_tools = menu_button('仓单专项操作', [(b.text(),b) for b in operation_buttons])
        tools.addWidget(self.packet_tools)
        self.execution_versions = choice(('政策累计 · 全部版本',))
        self.execution_versions.currentIndexChanged.connect(self.render_execution)
        self.execution_search = QLineEdit()
        self.execution_search.setPlaceholderText('仓单号 / 门店编码 / 采购单号')
        self.execution_search.textChanged.connect(self.render_execution)
        tools.addWidget(self.execution_versions)
        tools.addWidget(self.execution_search,1)
        tools.addWidget(button('定时分配记录',desk.timed_records))
        self.daily_orders = table('关联日常执行仓单',
            ('实际采用版本','业务日','轮次','仓单号','供货仓','政策关联签发量','原执行阶段','PO 关联状态'),
            (120,110,118,260,90,131,143,122))
        self.daily_orders.doubleClicked.connect(lambda _: self.open_execution())
        from joined_policy import plan_bar
        from joined_filter import Field
        self.order_joined=plan_bar(desk.packet_page,layout,self.daily_orders,self.render_execution,'orders',
            scope='按原执行仓单及实际版本查看，不改变办理范围',
            mapping={5:Field('quantity','政策关联签发量','number')})
        layout.addWidget(self.daily_orders,1)
        self.open_order = button('查看所选仓单',self.open_execution,True)
        self.order_tools = actions(layout.itemAt(1).layout())
        layout.addLayout(row(None,self.open_order))
        self.order_note = Brief()
        layout.addWidget(self.order_note)

    def build_purchases(self):
        desk = self.desk
        layout = desk.purchase_page.layout()
        tools = layout.itemAt(0).layout()
        original = actions(tools)
        for control in original:
            control.hide()
        self.purchase_tools = menu_button('采购与实收专项操作',[(b.text(),b) for b in original])
        self.purchase_versions = choice(('政策累计 · 全部版本',))
        self.purchase_versions.currentIndexChanged.connect(self.render_execution)
        tools.addWidget(self.purchase_versions)
        tools.addStretch(1)
        tools.addWidget(self.purchase_tools)
        self.purchased = Indicators(('有效关联 PO', '已核采购数量', '已登记实收数量', '已核实收差额'))
        layout.insertWidget(1,self.purchased)
        self.purchase_grid = table('采购与实收事实',
            ('实际采用版本','采购单号','原仓单','供货仓','采购量','实收量','实收差额','平台状态','实收依据'),
            (115,162,240,95,93,93,99,120,140))
        self.purchase_grid.doubleClicked.connect(lambda _: self.open_execution(purchase=True))
        from joined_policy import plan_bar
        from joined_filter import Field
        self.po_joined=plan_bar(desk.purchase_page,layout,self.purchase_grid,self.render_execution,'purchase',
            index=2,scope='按关联采购明细查看 · 采购单按 PO 去重',
            mapping={4:Field('purchase','采购量','number'),5:Field('received','实收量','number')})
        layout.insertWidget(3,self.purchase_grid,1)
        desk.detail.hide()
        desk.detail.textChanged.connect(lambda:desk.detail.setVisible(bool(desk.detail.toPlainText())))
        layout.addLayout(row(None,button('查看所选原仓单',lambda:self.open_execution(purchase=True),True)))

    def bind(self, body):
        self.body = body
        self.execution = None
        self.execution_error = ''
        self.versions = []
        if body:
            with plans.connection(self.desk.path) as db:
                self.versions = revision.policy_versions(db,body['plan'])
            states = [version_title(v) for v,_,_,_ in self.versions]
            for combo,first in ((self.target_version,'当前正式版本'),(self.execution_versions,'政策累计 · 全部版本'),
                                (self.purchase_versions,'政策累计 · 全部版本')):
                selection = combo.currentText() if self.active_plan == body['plan'] else first
                with QSignalBlocker(combo):
                    combo.clear()
                    combo.addItems([first,*states])
                    combo.setCurrentIndex(max(0,combo.findText(selection)))
            self.active_plan = body['plan']
        self.render_targets()
        self.page_changed()

    def goto(self, page):
        if page is not self.desk.policy_list_page and self.desk.tabs.currentWidget() is self.desk.policy_list_page:
            if not self.desk.open_policy():
                return
        self.desk.tabs.setCurrentWidget(page)

    def page_changed(self, *_):
        desk = self.desk
        current = desk.tabs.currentWidget()
        overview = current is desk.policy_list_page
        for name, control, page in zip(VIEWS,self.nav,self.pages):
            active = page is current
            if active:
                self.title.setText('政策任务总览' if overview else name)
            control.setProperty('current',active)
            control.style().unpolish(control)
            control.style().polish(control)
        self.detail_toggle.setVisible(overview or current is self.target_page)
        body = self.body
        self.policy_id.update_text('专项经营指令 · 逐店目标与原单追溯' if overview else
                                   f'{body["title"]} · {version_title(body["version"])} · {body["plan"]}' if body else '请选择政策')
        self.on_note.update_text('全局门店政策'+('已启用' if desk.on.isChecked() else '未启用'))
        if overview:
            self.overview_state()
        if body:
            stats = desk.policy_stats.get(body['plan'],{})
            gaps = stats.get('gaps',0)
            known = stats.get('covered',0)+gaps
            gap_caption = str(gaps)+('（已核）' if stats.get('unsigned') or stats.get('review') else '') if known else '待计算'
            self.round_metrics.set({'本轮目标': stats.get('targets','待计算'), '有效 PO': stats.get('linked','待核'),
                                    '仍有差额': gap_caption, '依据待核': stats.get('review','待核')})
            label = f'采用 {version_title(body["version"])} · '
            chosen = desk.policy_scope
            if chosen is not None:
                label += f'已选 {len(chosen)} 项店品'
            else:
                label += f'政策全部 {len(body["lines"])} 项店品'
            self.scope_summary.update_text(label + (' · 有效 PO 关联后分配完毕' if body.get('execution')=='daily'
                                                   else ' · 继续原轮次时采用冻结库存'))
        if current in (desk.packet_page,desk.purchase_page):
            if body and self.execution is None and not self.execution_error:
                try:
                    self.execution = run(desk,policy_execution.load,(desk.path,body),'读取原执行版本')
                except Exception as exc:
                    self.execution_error = str(exc) or '请刷新工作台'
                    desk.status.setText('执行记录待核 · '+self.execution_error)
            self.render_execution()

    def active_version(self, combo):
        return self.versions[combo.currentIndex()-1][0] if combo.currentIndex()>0 and self.versions else None

    def render_targets(self, *_):
        body = self.body
        version = self.active_version(self.target_version)
        if body and version and version != body['version']:
            with plans.connection(self.desk.path) as db:
                body = plans.read(db,body['plan'],version)
        self.viewed_body = body
        term = self.target_filter.text().strip().casefold()
        rows = []
        target_ids=[]
        for line in body['lines'] if body else ():
            active = Decimal(line['target'])>0
            field = (line.get('store_name') or line['store'],line.get('name') or line['sku'])
            if ((self.target_state.currentIndex()==1 and not active) or (self.target_state.currentIndex()==2 and active)
                    or term and term not in ' '.join((*field,line['store'],line['sku'])).casefold()):
                continue
            target_ids.append((line['store'],line['sku']))
            rows.append((field[0]+'\n'+line['store'], field[1]+'\n'+line['sku'],
                         line.get('goal_type',body['mode']),line['target'],revision.route(line),
                         '采用' if active else '本版取消', '原表行 '+str(line['source_row'])))
        selected=self.target_joined.match_cells(list(range(len(rows))),rows.__getitem__)
        self.visible_target_keys={target_ids[i] for i in selected}
        rows=[rows[i] for i in selected]
        self.target_grid.model().reset(rows)
        if body:
            self.target_note.update_text(f'{version_title(body["version"])} · {plans.execution_state(body)} · '
                                         f'{body["start"][:16]} 至 {body["end"][:16]}（北京时间，截止不含）'
                                         f' · 当前筛选 {len(rows):,} 项')
            count = Counter(line.get('goal_type',body['mode']) for line in body['lines']
                            if Decimal(line['target']))
            self.target_detail.setText('\n'.join((version_title(body['version']),plans.execution_state(body),
                                                  *(f'{kind}  {n:,} 项' for kind,n in count.items()),
                                                  '北京时间，截止时刻不含')))
        else:
            self.target_note.update_text('请选择政策')
            self.target_detail.clear()

    def render_execution(self, *_):
        orders, purchases, _ = self.execution or ([],[],[])
        term = self.execution_search.text().strip().casefold()
        order_version = self.active_version(self.execution_versions)
        purchase_version = self.active_version(self.purchase_versions)
        def matching(item, version):
            return version is None or version in item['versions']
        self.shown_orders = [item for item in orders if matching(item,order_version) and
                             term in ' '.join((item['number'],item['store'],item.get('po') or '')).casefold()]
        self.shown_purchases = [item for item in purchases if matching(item,purchase_version)]
        # The old specialist callbacks operate on the original independent package table.
        independent = bool(self.body and self.body.get('execution')!='daily')
        show_original = independent and not order_version and not term and not self.order_joined.plan
        self.desk.orders.setVisible(show_original)
        self.daily_orders.setVisible(not show_original)
        for control in self.order_tools:
            control.setVisible(show_original)
        self.packet_tools.setEnabled(show_original)
        self.packet_tools.setToolTip('请在原包清单选中仓单' if not show_original else '')
        self.purchase_tools.setEnabled(independent)
        def po_values(r):
            return (versions(r),r.get('po') or '未关联',r['number'],r['warehouse'],quantity(r['purchase']),
                    quantity(r['received']),quantity(r['gap']),r['platform'],r['receipt_status'])
        def order_values(r):
            return (versions(r),r['day'],r['wave'],r['number'],r['warehouse'],quantity(r['quantity']),
                    r['stage'],r['state'])
        self.shown_purchases=self.po_joined.match_cells(self.shown_purchases,po_values)
        self.shown_orders=self.order_joined.match_cells(self.shown_orders,order_values)
        self.purchase_grid.model().reset([po_values(r) for r in self.shown_purchases])
        self.daily_orders.model().reset([order_values(r) for r in self.shown_orders])
        if show_original:
            self.order_note.update_text('所有原仓单保留实际采用版本。选择版本可查看对应仓单清单。')
        else:
            self.order_note.update_text(f'{len(self.shown_orders):,} 张符合范围 · 历史签发快照保留原版本')
        valid = [r for r in self.shown_purchases if r['purchase'] is not None]
        self.purchased.set({'有效关联 PO': str(len({r['po'] for r in valid}))+' 张' if self.execution else '—',
                            '已核采购数量': total_quantity(self.shown_purchases,'purchase'),
                            '已登记实收数量': total_quantity(self.shown_purchases,'received'),
                            '已核实收差额': total_quantity(self.shown_purchases,'gap')})

    def open_execution(self, purchase=False):
        desk = self.desk
        if not purchase and desk.orders.isVisible():
            desk.continue_package()
            return
        table_view, results = ((self.purchase_grid,self.shown_purchases) if purchase else
                               (self.daily_orders,self.shown_orders))
        index = table_view.currentIndex()
        if not index.isValid():
            desk.status.setText('请选择原仓单')
            return
        item = results[index.row()]
        if item.get('archived'):
            from history_read import detail_head
            def open_snapshot():
                head = detail_head(desk.path,item['day'],item['store'],item['warehouse'],item['revision'],item['oid'])
                desk.host.open_archive(head)
            desk.run(open_snapshot)
            return
        if item['daily']:
            from business_scenes import open_tracking
            open_tracking(desk.host,item['number'],all_warehouses=True)
        else:
            index = next((i for i,p in enumerate(desk.packages) if p['number']==item['number']),None)
            if index is not None:
                desk.orders.selectRow(index)
                desk.continue_package()

    def history(self):
        desk = self.desk
        if desk.tabs.currentWidget() is desk.policy_list_page and not desk.open_policy():
            return
        body = self.body
        if not body:
            desk.status.setText('请选择需要查看的政策')
            return
        dialog = QDialog(desk)
        dialog.setWindowTitle(body['title']+' · 历史版本')
        layout = QVBoxLayout(dialog)
        grid = table('历史政策版本',('政策版本','批准人','批准／实际生效时间（北京时间）','修订原因'),
                     (105,136,251,324))
        grid.model().reset([(version_title(v),actor,at.replace('T',' '),reason) for v,at,actor,reason in self.versions])
        layout.addWidget(grid,1)
        def selected_version():
            index = grid.currentIndex()
            return self.versions[index.row()][0] if index.isValid() else body['version']
        def compare():
            version = selected_version()
            with plans.connection(desk.path) as db:
                right = plans.read(db,body['plan'],version)
                left = plans.read(db,body['plan'],version-1) if version > 1 else None
            rows = [[(b or a)['store'],(b or a)['sku'],str(old),str(new),
                     revision.route(a),revision.route(b),' / '.join(changes)]
                    for _,a,b,old,new,changes in revision.changes(left,right) if changes]
            review_rows(dialog,'版本差异',('门店','商品','原目标量','新目标量','原供货仓','新供货仓','变更'),
                        rows, (version_title(version-1)+' → ' if left else '首次发布 · ')+version_title(version),'')
        def open_records():
            version = selected_version()
            dialog.accept()
            self.desk.tabs.setCurrentWidget(self.desk.packet_page)
            self.execution_versions.setCurrentText(version_title(version))
        def open_targets():
            version = selected_version()
            dialog.accept()
            self.desk.tabs.setCurrentWidget(self.target_page)
            self.target_version.setCurrentText(version_title(version))
        def restore_targets():
            version = selected_version()
            dialog.accept()
            desk.edit(True,draft_version=version)
        restore = button('以本版目标起草修订',restore_targets)
        restore.setVisible(body['mode']==plans.LINE_PLAN and not desk.show_deleted.isChecked())
        layout.addLayout(row(button('关闭',dialog.reject),None,button('对照上一个版本',compare),
                             button('查看本版执行记录',open_records),restore,button('查看本版目标',open_targets,True)))
        if self.versions:
            grid.selectRow(0)
        fit_dialog(dialog,1000,555)
        dialog.exec()

    def export_targets(self,filtered=False):
        body = self.viewed_body
        keys=self.visible_target_keys if filtered else None
        if not body:
            return
        path,_ = QFileDialog.getSaveFileName(self.desk,'导出政策目标',f'政策目标-{version_title(body["version"])}.xlsx',
                                             'Excel 工作簿 (*.xlsx)')
        if not path:
            return
        def write():
            from openpyxl import Workbook
            book = Workbook(write_only=True)
            sheet = book.create_sheet('逐店目标')
            sheet.append(('政策编号','版本','门店编码','门店','商品编码','商品','目标类型','目标量','供货仓','原行'))
            for r in body['lines']:
                if keys is not None and (r['store'],r['sku']) not in keys:continue
                from openpyxl.cell import WriteOnlyCell
                values = (body['plan'],version_title(body['version']),r['store'],r.get('store_name',''),r['sku'],
                          r.get('name',''),r.get('goal_type',body['mode']),r['target'],revision.route(r),r['source_row'])
                cells = [WriteOnlyCell(sheet,value=v) for v in values]
                for cell,value in zip(cells,values):
                    if isinstance(value,str):
                        cell.data_type='s'
                sheet.append(cells)
            book.save(path)
            self.desk.status.setText('已导出政策目标 · '+path)
        self.desk.run(write)

    def set_actor(self):
        value, ok = QInputDialog.getText(self.desk,'设置经办人','经办人',text=self.desk.actor.text())
        if ok and value.strip():
            self.desk.actor.setText(value.strip())

    def edit_state(self):
        desk = self.desk
        if desk.tabs.currentWidget() is desk.policy_list_page and not desk.open_policy():
            return
        body = self.body
        if not body or desk.show_deleted.isChecked():
            return
        available = [s for s in plans.POLICY_STATES if s!=plans.execution_state(body)]
        state, ok = QInputDialog.getItem(desk,'调整政策执行状态',body['title'],available,0,False)
        if not ok:
            return
        reason, ok = QInputDialog.getText(desk,'保存批准依据','修订原因')
        if not ok:
            return
        def approve():
            if state=='执行中' and not any(Decimal(line['target']) for line in body['lines']):
                raise ValueError('已终止政策须先通过修订重新配置要执行的目标')
            candidate = dict(body,execution_state=state,lines=[
                dict(line,target='0') if state=='已终止' else line for line in body['lines']])
            if approve_legacy(desk,body,candidate,plans.required(reason,'修订原因')):
                plans.publish(desk.path,candidate,desk.actor.text(),plan=body['plan'],expected=body['version'],reason=reason)
                desk.reload(body['plan'])
        desk.run(approve)


def quantity(value):
    return '待核' if value is None else plans.text(value)


def versions(row):
    return ' / '.join(version_title(v) for v in sorted(row['versions']))


def total_quantity(rows, key):
    known = [r[key] for r in rows if r[key] is not None]
    if not known:
        return '待核'
    return quantity(sum(known,Decimal(0))) + ('（已知）' if len(known)!=len(rows) else '')


def legacy_draft_controls(desk, editor, body):
    key, saved = revision.load_draft(desk.path,body['plan'],body['version'],desk.actor.text().strip())
    draft = {'key':key,'record':saved}
    if not saved:
        return draft
    def restore():
        data = saved['body']['editor']
        if hasattr(editor,'populate'):
            editor.populate(data['legacy'])
        else:
            editor.details.clear()
            editor.line_edits.clear()
            editor.store_picker.clear()
            editor.load_original(data['legacy'])
        editor.reason.setText(data['reason'])
    editor.layout().addWidget(button('继续已保存草稿',restore))
    return draft


def approve_legacy(desk, body, value, reason, draft=None):
    from special_ui import ask

    _, totals, orders = run(desk,revision.describe,(desk.path,body,value),'核对既有政策原单')
    scope = ' · '.join(f'{key} {count} 项' for key,count in totals.items()) or '目标数量与供货范围未变更'
    summary = (f'{body["title"]} · {version_title(body["version"])} → {version_title(body["version"]+1)}\n'
               f'{scope}\n涉及原仓单 {len(orders)} 张，原采购和实收仍沿原版本核对。\n修订原因 {reason}')
    if draft is None:
        return ask(desk,'批准修订',summary)
    dialog = QDialog(desk)
    dialog.setWindowTitle('核对既有政策修订')
    layout = QVBoxLayout(dialog)
    note = read_only()
    note.setText(summary)
    layout.addWidget(note)
    def save():
        def write():
            draft['record'] = revision.save_draft(desk.path,draft['key'],body['plan'],body['version'],
                {'legacy':value,'reason':reason},desk.actor.text(),
                expected=draft['record']['sha'] if draft['record'] else None)
            desk.status.setText('草稿已保存，当前正式政策继续按原版本执行')
            dialog.reject()
        desk.run(write)
    layout.addLayout(row(button('取消',dialog.reject),None,button('保存修订草稿',save),
                         button('批准修订',dialog.accept,True)))
    fit_dialog(dialog,540,240)
    return bool(dialog.exec())
