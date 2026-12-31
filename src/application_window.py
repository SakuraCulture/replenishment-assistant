"""Home/work/archive shell. Workbench remains a persistent live instance."""
import export_locations
import copy
from functools import partial
from pathlib import Path
from PySide6.QtCore import Qt,QTimer,QSignalBlocker
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QTableWidget,QTableWidgetItem,QLineEdit,QDialog,QMessageBox,QTextBrowser,QComboBox,QFileDialog,QCheckBox,QInputDialog,QPushButton
from ui_controls import label,button
from console_layout import WorkspaceStack
from workbench import Workbench
import work_repository as wr
import normal_orders,normal_exports,new_products,new_product_focus as focus
import normal_delivery
import new_product_sources as product_sources
from new_product_focus_ui import FocusMapping,confirm_focus
from new_product_ui import NewProductDialog
from result_semantics import fmt,order_quantity,order_amount,explanation
from archive_batch_ui import ArchiveBatchActions
from production_preparation import PreparationFlow


def signing_feedback(host,message):
    status=getattr(host,'status',None)
    if status is not None:status.setText(message)


def signing_available(host,action,*,new_signature):
    reason=normal_delivery.signing_block(
        busy=host.worker or getattr(host, '_large_io_dialog', None),
        input_dirty=host.input_dirty, readonly=host.readonly,
        day=host.job_day, new_signature=new_signature,
    )
    if reason:signing_feedback(host,'本次'+action+'未开始：'+reason)
    return reason is None


def invalidate_home(host, *, signed):
    if signed and hasattr(host, 'daily_desk'):
        host.daily_desk.review.invalidate()
    tasks = getattr(host, 'home_tasks', None)
    if tasks is not None:
        tasks.invalidate()
    console = getattr(host, 'home_console', None)
    if signed and console is not None:
        console.clear_monitors()


class ApplicationWindow(ArchiveBatchActions,Workbench):
    def __init__(self):
        self.new_bases={};self.new_focus=None;self.offered_focus=None;self.source_modes={};self.preissue_drafts={};self.execution_warehouses={};self.warehouse_deletion_generations={}
        super().__init__()
        self.orders=normal_orders.Repository(self.work_repository)
        from history_tasks import HistoryReader
        self.history_reader=HistoryReader(self.work_repository.path,self.repository.folder/'archive_index.sqlite3',self)
        self.archive_orders=[];self.archive_page=0;self.archive_all=[];self.archive_matches=[]
        self.archive_timer=QTimer(self);self.archive_timer.setSingleShot(True);self.archive_timer.setInterval(275);self.archive_timer.timeout.connect(self.query_archive)
        self.focus_repository=focus.Repository(self.repository.folder)
        try:self.offered_focus=self.focus_repository.load()
        except Exception as exc:self.status.setText("新品关注清单未加载，请重新导入："+str(exc))
        self.load_source_defaults()
        work=self.takeCentralWidget();root=QWidget();v=QVBoxLayout(root);v.setContentsMargins(8,6,8,6);nav=QHBoxLayout();self.top_nav=[]
        for i,title in enumerate(['首页','工作页','订单管理']):
            b=button(title,lambda checked=False,n=i:self.show_section(n));self.top_nav.append(b);nav.addWidget(b)
        nav.addStretch();nav.addWidget(button('导出设置',lambda:export_locations.ExportSettingsDialog(self).exec()));v.addLayout(nav);self.sections=WorkspaceStack();v.addWidget(self.sections,1);self.setCentralWidget(root)
        placeholder = QWidget()
        self.sections.addWidget(placeholder)
        self.sections.addWidget(work)
        archive=QWidget();av=QVBoxLayout(archive);av.addWidget(label('决策复查 · 查当时事实与数量变化','title'));self.archive_search=QLineEdit();self.archive_search.setPlaceholderText('查询日期 / 门店 / 单号 / 商品编码或名称');self.archive_search.textChanged.connect(self.filter_archive);av.addWidget(self.archive_search)
        filters=QHBoxLayout();self.archive_day=QComboBox();self.archive_day.addItem('全部日期','');self.archive_store=QComboBox();self.archive_store.addItem('全部门店','');filters.addWidget(label('业务日期'));filters.addWidget(self.archive_day);filters.addWidget(label('门店'));filters.addWidget(self.archive_store,1);filters.addWidget(button('清空条件',self.clear_archive_filters));av.addLayout(filters)
        self.archive_warehouse=QComboBox();self.archive_warehouse.addItem('全部仓','');self.archive_warehouse.addItems(['河北仓','山东仓','旧版未标仓']);filters.addWidget(self.archive_warehouse);self.archive_warehouse.currentIndexChanged.connect(self.filter_archive)
        self.archive_trash=QComboBox();self.archive_trash.addItems(['正常归档','旧版已移除记录（一次性整理）']);filters.addWidget(self.archive_trash);self.archive_trash.currentIndexChanged.connect(self.filter_archive)
        self.archive_day.currentIndexChanged.connect(self.filter_archive);self.archive_store.currentIndexChanged.connect(self.filter_archive)
        dates=QHBoxLayout();dates.addWidget(label('日期范围（可留空）'));self.archive_from=QLineEdit();self.archive_to=QLineEdit()
        for field in (self.archive_from,self.archive_to):field.setPlaceholderText('YYYY-MM-DD');field.setMaximumWidth(145);field.textChanged.connect(self.filter_archive)
        dates.addWidget(self.archive_from);dates.addWidget(label('至'));dates.addWidget(self.archive_to);dates.addStretch();av.addLayout(dates)
        self.archive_search.setPlaceholderText('关键词可组合：门店 商品名 / 编码 / 单号（空格分开，回车立即查）');self.archive_search.setClearButtonEnabled(True);self.archive_search.returnPressed.connect(self.refresh_archive)
        # Lifecycle actions live in the shared order detail and tracking scene.
        av.addWidget(label('数据导出 · 勾选仓单后使用下列独立入口','section'))
        self.setup_archive_exports(av)
        self.archive_table=QTableWidget();self.archive_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);self.archive_table.cellDoubleClicked.connect(lambda i,c:self.open_archive(self.archive_orders[i]) if c else None);self.archive_table.itemChanged.connect(self.archive_check_changed);av.addWidget(self.archive_table,1)
        from joined_history import archive as archive_bar
        self.archive_joined=archive_bar(self,archive,av)
        self.archive_note=label('','muted');av.addWidget(self.archive_note)
        paging=QHBoxLayout();paging.addWidget(button('上一页',lambda:self.archive_turn(-1)));paging.addWidget(button('下一页',lambda:self.archive_turn(1)));av.addLayout(paging)
        row=QHBoxLayout();row.addWidget(label('单据查看请使用每行的“查看单据”；批量操作仅认勾选。','muted'));row.addWidget(button('查看操作记录',self.show_events));row.addWidget(button('刷新',self.refresh_archive));av.addLayout(row);av.addWidget(label('双击查看：签发快照、历史修订、逐商品数量和来源审计。历史页不改今日工作区。','muted'));self.sections.addWidget(archive)
        self.overview_page.layout().addWidget(label('加盟商用途：制作确认单会先核对签发变化；内部核对文件请使用上方内部明细入口。','muted'));actions=QHBoxLayout();self.new_products_btn=button('选择门店并安排新品',lambda:self.choose_new_products(False));actions.addWidget(self.new_products_btn);self.policy_review_btn=button('本轮政策核对',self.view_daily_policy);actions.addWidget(self.policy_review_btn);self.issue_btn=button('仅确认归档（不导出）',self.confirm_normal);actions.addWidget(self.issue_btn);self.merchant_btn=button('导出签发单',self.export_current,True);actions.addWidget(self.merchant_btn);self.overview_page.layout().addLayout(actions)
        self.detail_new_btn=button('安排本店新品',lambda:self.choose_new_products(True));self.pages.widget(4).layout().insertWidget(1,self.detail_new_btn)
        self.mode.addItems(['动销补货','新品候选','新品推荐','缺货恢复及其他','在途衔接风险'])
        self.save_job_btn.setText('保存草稿');self.history_btn.setText('草稿记录');self.batch_export.setText('导出本批内部明细');self.export_all.setText('导出本店全量内部明细');self.export_filtered.setText('导出筛选内部明细')
        self.source_selectors={}
        self.source_card=QWidget()
        sources=QHBoxLayout(self.source_card)
        sources.setContentsMargins(0,0,0,0)
        sources.addWidget(label('手工新品来源（自动保存）','section'))
        for wh in product_sources.WAREHOUSES:
            selector=QComboBox();selector.setObjectName('newProductSource'+wh);selector.setAccessibleName(wh+'手工新品来源')
            for mode,title in product_sources.LABELS.items():selector.addItem(title,mode)
            selector.activated.connect(lambda _,w=wh:self.change_source(w))
            self.source_selectors[wh]=selector
            sources.addWidget(label(wh));sources.addWidget(selector)
        self.new_product_layout.addWidget(self.source_card)
        focusrow=QHBoxLayout();self.focus_import_btn=button("导入运营静态清单",self.import_focus);focusrow.addWidget(self.focus_import_btn);self.focus_empty_btn=button("确认空清单",self.empty_focus);focusrow.addWidget(self.focus_empty_btn)
        focusrow.addWidget(button('查看本次新品清单',self.view_sources));self.new_product_layout.addLayout(focusrow)
        self.focus_label=label("","muted");self.focus_label.setMinimumHeight(self.focus_label.fontMetrics().lineSpacing()*2+4)
        self.new_product_layout.addWidget(self.focus_label)
        self.refresh_focus();self.update_controls();self.show_section(0)
        from usability import install
        install(self)
        from business_scenes import install as install_scenes
        install_scenes(self,nav)
        from stockout_hub import install as install_stockout
        install_stockout(self)
        from jst_task_ui import Generator
        self.jst_generator=Generator(self,self.fulfillment.task_layout)
        self.final_list_btn=button('审核商品及调整数量',lambda:self.daily_desk.review.open_detail(),True)
        self.final_list_btn.setToolTip('审核当前高亮门店。多店审核请使用「审核范围」。')
        from stock_diagnosis_ui import open_diagnosis
        self.diagnosis_btn=button('缺货与资金诊断',lambda:open_diagnosis(self))
        actions.insertWidget(0,self.diagnosis_btn)
        from inventory_structure_ui import open_preview
        self.inventory_btn=button('查看本轮货盘',lambda:open_preview(self));actions.insertWidget(0,self.inventory_btn)
        actions.insertWidget(0,self.final_list_btn)
        self.issue_policy_btn=button('调整补货策略',self.choose_restock_policy);actions.insertWidget(0,self.issue_policy_btn)
        self.final_detail_btn=button('编辑本店最终清单',lambda:self.open_final_list(True),True)
        detail_layout=self.pages.widget(4).layout();back=detail_layout.itemAt(0).widget();detail_layout.removeWidget(back);detail_layout.removeWidget(self.detail_new_btn)
        detail_actions=QHBoxLayout();detail_actions.addWidget(back);detail_actions.addWidget(self.final_detail_btn);detail_actions.addWidget(self.detail_new_btn);detail_layout.insertLayout(0,detail_actions)
        self.detail_policy_btn=button('调整本店补货策略',lambda:self.choose_restock_policy(True));detail_actions.addWidget(self.detail_policy_btn)
        self.production = PreparationFlow(self)
        self.auto_check=QTimer(self);self.auto_check.setSingleShot(True);self.auto_check.setInterval(400);self.auto_check.timeout.connect(self.check_added_files);self.sales.changed.connect(self.auto_check.start)
        from business_flow_ui import disclosure
        toggle,maintenance,mv=disclosure('连接配置与维护（首次使用或配置变化时）',self.import_page)
        self.import_page.layout().addWidget(toggle);self.import_page.layout().addWidget(maintenance)
        self.scene_btn=button('节假日与活动',self.open_holiday_scenes)
        self.import_page.layout().insertWidget(1,self.scene_btn)
        self.scene_results_btn=button('本轮场景核对',self.review_holiday_scenes)
        self.overview_page.layout().addWidget(self.scene_results_btn)
        self.scene_scope_btn=button('查看本次场景范围',self.show_scene_scope)
        self.store_page.layout().addWidget(self.scene_scope_btn)
        self.connection_maintenance_toggle=toggle
        axrow=QHBoxLayout();self.aoxiang_setup_btn=button('翱象连接与门店配置',self.open_aoxiang_setup);axrow.addWidget(self.aoxiang_setup_btn);axrow.addWidget(label('维护平台门店目录与两仓供应商对应；核验登录后保存复用。','muted'),1);mv.addLayout(axrow)
        self.aoxiang_fetch_btn=button('获取翱象补货建议',self.open_aoxiang_fetch,True)
        daily=QHBoxLayout();daily.addWidget(self.aoxiang_fetch_btn);daily.addWidget(label('先选择门店获取数据，也可在下方拖入补货建议文件。','muted'),1);self.import_page.layout().insertLayout(1,daily)
        self.batch_export.setObjectName('');self.batch_export.style().unpolish(self.batch_export);self.batch_export.style().polish(self.batch_export)
        from aoxiang_workflow_ui import install as install_aoxiang_workflows
        install_aoxiang_workflows(self)
        from jst_fulfillment_runner import install as install_fulfillment
        self.jst_fulfillment_runner=install_fulfillment(self)
        from automation_ui import install as install_automation
        install_automation(self)
        from browser_status_ui import BrowserStatus
        from browser_startup_ui import StartupConnections
        self.browser_startup=StartupConnections(self)
        self.browser_status=BrowserStatus(self)
        from scheduled_ui import Manager as ScheduledManager
        self.scheduled=ScheduledManager(self)
        from timed_workbench_ui import Manager as TimedWorkbench
        self.timed_workbench=TimedWorkbench(self,nav)
        from production_tasks import Center
        self.production_tasks = Center(self)
        from business_flow_ui import HomeTasks
        from global_navigation import Sidebar
        from home_console import Console
        self.home_tasks = HomeTasks(self)
        self.home_console = Console(self, self.home_tasks)
        self.sections.removeWidget(placeholder)
        placeholder.deleteLater()
        self.sections.insertWidget(0, self.home_console)
        self.sections.setCurrentIndex(0)

        # Existing installers provide their real actions; the sidebar owns their placement.
        entries = {nav.itemAt(i).widget().text(): nav.itemAt(i).widget() for i in range(nav.count())
                   if isinstance(nav.itemAt(i).widget(), QPushButton)}
        entries['数据维护'] = button('数据维护', self.home_console.open_maintenance)
        help_button = QPushButton('显示与帮助')
        help_button.setMenu(next(a.menu() for a in self.menuBar().actions() if a.text() == '显示与帮助'))
        self.menuBar().hide()
        entries['显示与帮助'] = help_button
        v.removeWidget(self.sections)
        self.navigation = Sidebar(self, entries)
        while nav.count():
            item = nav.takeAt(0)
            if item.widget() and item.widget() not in self.navigation.buttons.values():
                item.widget().deleteLater()
        v.takeAt(0)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self.navigation)
        from work_feedback_ui import WorkStrip
        self.work_strip=WorkStrip(self)
        content=QVBoxLayout()
        content.setContentsMargins(0,0,0,0)
        content.setSpacing(0)
        content.addWidget(self.sections,1)
        content.addWidget(self.work_strip)
        body.addLayout(content,1)
        v.setContentsMargins(0, 0, 0, 0)
        v.addLayout(body, 1)
        self.browser_status.bind_console(self.home_console)
        from daily_desk import DailyDesk
        self.daily_desk = DailyDesk(self, work)
        self.daily_desk.schedule()
        self.navigation.buttons['home'].setFocus()
        QTimer.singleShot(0, self.home_console.entered)

    def open_aoxiang_fetch(self):
        from aoxiang_fetch_ui import open_fetch
        open_fetch(self)

    def open_aoxiang_setup(self):
        from aoxiang_setup_ui import open_setup
        open_setup(self)

    def check_added_files(self):
        if not self.worker and not self.closing and not self.readonly and self.sales.paths and self.production.has_catalog():
            self.production.auto_check = self.pages.currentIndex() == 0
            self.start_load()

    def file_changed(self, *args):
        if not self.initializing and hasattr(self, 'production'):
            if self.sender() is self.sales and self.loaded and not self.input_dirty:
                self.production.updates.files_changed()
                return
            self.production.updates.epoch += 1
            self.production.capture()
        super().file_changed(*args)

    def start_load(self):
        if hasattr(self, 'production'):
            self.auto_check.stop()
            if self.worker or self.readonly or self.closing:
                return
            if self.loaded and not self.input_dirty:
                self.production.updates.check_pending()
                return
            if self.loaded and self.input_dirty:
                remaining = set(self.loaded.get('sales', ())) - set(self.sales.paths)
                if remaining:
                    self.status.setText('原有门店不在文件选择列表中。为保留原结果，请恢复已检查的快照或补齐共享资料。')
                    return
            self.production.capture()
        super().start_load()

    def job_finished(self):
        worker = self.worker
        if self.sender() is not None and self.sender() is not worker:
            return
        super().job_finished()
        if worker is not None and hasattr(self, 'production'):
            self.production.auto_check = False
            self.production.finished(worker)


    def storage_copy(self):
        if self.worker or getattr(self,'_large_io_dialog',None):return
        path,_=export_locations.save_file(self,'创建数据库备份','','SQLite (*.sqlite3)')
        if not path:return
        if Path(path).exists():self.failed('目标文件已存在，请使用新文件名；不会覆盖任何数据库。');return
        from ui_work_io import Session,request
        from runtime_support import Cancelled
        try:
            with Session(self.work_repository.path) as session:receipt=request(self,session,'storage_copy',{'destination':path})
        except Cancelled:self.status.setText('已取消创建副本，原数据库未改变。');return
        except Exception as exc:self.failed('副本未生成：'+str(exc));return
        QMessageBox.information(self,'备份已生成','已校验并保存：'+receipt['path']+'\n原数据库未改变。此文件是当前格式的主数据库备份，外部原件和浏览器登录状态需另外保管。')

    def load_source_defaults(self):
        self.source_defaults_error = ''
        try:
            self.source_modes = product_sources.load_manual_defaults(self.repository.folder)
        except (OSError, ValueError) as exc:
            self.source_modes = {}
            self.source_defaults_error = '手工新品来源默认设置读取失败。' + str(exc)

    def refresh_focus(self):
        if not hasattr(self,'focus_label'):return
        p=self.offered_focus
        for wh,selector in self.source_selectors.items():
            mode=self.source_modes.get(wh,product_sources.default_mode(self.catalogs.get(wh),p))
            with QSignalBlocker(selector):selector.setCurrentIndex(selector.findData(mode))
        text=(f"{p['name']} · {len(focus.members(p))} 款 · 版本 {p['revision'][:12]}" if p else '尚未确认')
        note = '所选来源决定本月新品。符合门店条件的名单外商品列入往期新品，可手工选量。新算或重算生效，续作沿用原清单。定时补货在各自安排中设置。'
        if self.source_defaults_error:
            note += '\n' + self.source_defaults_error
        self.focus_label.setText('两仓共用运营静态清单 · '+text+'\n'+note)
        self.focus_label.setToolTip(note+('\n'+p['revision'] if p else ''))
        if hasattr(self,'daily_desk'):
            self.daily_desk.schedule()

    def change_source(self,wh):
        mode = self.source_selectors[wh].currentData()
        try:
            product_sources.save_manual_default(self.repository.folder, wh, mode)
        except (OSError, ValueError) as exc:
            self.refresh_focus()
            self.failed(wh+'手工新品来源未保存。'+str(exc))
            return
        self.source_modes[wh] = mode
        if self.source_defaults_error:
            self.source_defaults_error = ''
            self.refresh_focus()
        if self.loaded:
            self.selection_changed()
        self.status.setText(wh+'手工新品来源已保存为「'+product_sources.LABELS[mode]+'」。')

    def source_context_basis(self,catalogs):
        modes={w:combo.currentData() for w,combo in self.source_selectors.items()}
        key=(self.job_day,tuple(modes.items()),(self.offered_focus or {}).get('revision'),
             tuple((w,c.get('revision'),c.get('kind'),c.get('first_inbound_column')) for w,c in catalogs.items()))
        return key,modes

    def source_context(self,catalogs):
        key,modes=self.source_context_basis(catalogs)
        cache=getattr(self,'_source_context_cache',None)
        if not cache or key!=cache[0]:
            cache=(key,product_sources.freeze(self.job_day,modes,self.offered_focus,catalogs))
            self._source_context_cache=cache
        return cache[1]

    def view_daily_policy(self):
        from daily_policy_ui import calculated
        calculated(self)

    def view_sources(self):
        from interaction_ui import show_rows
        context=self.source_context(self.catalogs)
        show_rows(self,'本次所选新品清单',['项目','模式 / 商品编码','日期 / 仓','版本 / 依据'],
                  product_sources.list_rows(context),'当前准备采用的清单。签发时采用的版本请在订单的「决策依据 → 当时新品清单」查看。')

    def import_focus(self):
        if self.worker or self.readonly:return
        from import_ui import choose
        paths=choose(self,'focus','选择独立新品明细');path=paths[0] if paths else None
        if path:self.job(focus.inspect,(path,),self.map_focus)

    def map_focus(self,info):
        if self.closing or (self.worker and self.worker.cancel.is_set()):return
        dialog=FocusMapping(self,info,self.job_day[:7])
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        # Worker success callbacks run before cleanup; queue the next independent job.
        from PySide6.QtCore import QTimer
        args=(info,dialog.sheet.currentText(),dialog.sku.currentText(),dialog.focus.currentText(),dialog.month.text().strip())
        QTimer.singleShot(0,lambda:self.job(focus.import_list,args,self.apply_focus))

    def empty_focus(self):
        if not self.worker and not self.readonly:self.apply_focus(focus.empty(self.job_day[:7]))

    def apply_focus(self,data):
        if self.closing or (self.worker and self.worker.cancel.is_set()):return
        if not confirm_focus(self,data,self.offered_focus):return
        try:self.focus_repository.save(data)
        except Exception as exc:self.failed('关注清单未保存，原清单保留：'+str(exc));return
        self.offered_focus=data;self.refresh_focus();self.touch();self.selection_changed();self.status.setText('两仓共用静态清单已确认。新计算或明确重算时采用，原任务续作沿用冻结版本。')

    def open_holiday_scenes(self):
        from holiday_scene_ui import open_scenes
        open_scenes(self)
        if hasattr(self, 'daily_desk'):
            self.daily_desk.review.invalidate()

    def review_holiday_scenes(self):
        from holiday_scene_ui import show_results
        show_results(self)

    def show_scene_scope(self):
        from holiday_scenes import all_scenes, connection
        selected=set(self.selected_codes())
        with connection(self.work_repository.path) as db:
            bodies=all_scenes(db)
        lines=[]
        for body in bodies:
            if not body['enabled'] or not body['prep']<=self.job_day<=body['end']:continue
            matches=[r for r in body['lines'] if r['store'] in selected]
            if matches:lines.append(f"{body['title']} V{body['version']} · {len({r['store'] for r in matches})} 店 / {len(matches)} 个店品")
        QMessageBox.information(self,'本次场景范围','\n'.join(lines) if lines else '所选门店和业务日期未命中场景，按日常补货。')

    def selected_settings(self,store):
        catalogs=(self.loaded.get('intake') or {}).get('catalogs')
        if catalogs is None:catalogs=self.catalogs if self.loaded.get('catalogs') else {}
        return new_products.calculation_settings(super().selected_settings(store),None,self.job_day,sources=self.source_context(catalogs))

    @staticmethod
    def fill_orders(table,records):
        table.setColumnCount(7);table.setHorizontalHeaderLabels(['业务日期','门店','仓','补货单号','修订','签发金额','确认时间']);table.setRowCount(len(records))
        for i,r in enumerate(records):
            for j,val in enumerate([r['day'],r['name']+' ('+r['store']+')',r.get('warehouse','未分仓'),r['number'],f"V{r['revision']:03d}",fmt(r['summary']['amount']),r['saved']]):table.setItem(i,j,QTableWidgetItem(str(val)))
        table.resizeColumnsToContents();table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

    def show_section(self,index):
        self.sections.setCurrentIndex(index)
        if index == 1 and hasattr(self, 'daily_desk'):
            self.daily_desk.schedule()
        if index == 0 and hasattr(self, 'home_console'):
            self.home_console.entered()
        if index == 2 and (not hasattr(self, 'archive_heads') or getattr(self, 'archive_stale', False)) and not getattr(self, 'archive_query_pending', False):
            self.refresh_archive()
        if index == 3 and hasattr(self, 'fulfillment'):
            self.fulfillment.entered()
        if index==4:self.parameter_scene.refresh()

    def refresh_archive(self):
        self.archive_timer.stop();self.query_archive()

    def query_archive(self):
        if self.closing:return
        self.archive_stale=False
        self.archive_query_pending=True;self.archive_table.setEnabled(False)
        self.selection_status()
        for b in self.archive_export_buttons:b.setEnabled(False)
        self.archive_page=0;self.archive_note.setText('正在读取归档摘要 / 商品索引…（可继续使用工作页）')
        self.history_reader.request({'kind':'list','search':self.archive_search.text(),'day':self.archive_day.currentData() or '', 'from':self.archive_from.text().strip(),'to':self.archive_to.text().strip(), 'store':self.archive_store.currentData() or '', 'warehouse':self.archive_warehouse.currentText() if self.archive_warehouse.currentIndex() else '', 'trash':self.sections.currentIndex()==2 and bool(self.archive_trash.currentIndex())},self.archive_ready,self.archive_failed,
            lambda p:self.archive_note.setText(f"正在读取归档 {p['done']} / {p['total']}；尚未完成的查询不代表无结果"))

    def archive_failed(self,message):
        self.archive_query_pending=False;self.archive_stale=True
        self.archive_note.setText('归档未加载：'+message+'；可点击刷新重试')

    def archive_ready(self,data):
        self.archive_all=data['records'];self.archive_matches=data['matches'];self.archive_heads=data['heads']
        from archive_batch import key
        valid={key(h) for h,m in zip(self.archive_all,self.archive_matches) if m}
        self.archive_checked={k:h for k,h in self.archive_checked.items() if k in valid}
        self.archive_base = self.archive_matches
        if hasattr(self,'archive_joined'):
            from joined_history import refine
            refine(self,render=False)
        self.archive_query_pending=False;self.archive_table.setEnabled(True)
        for combo,choices in [(self.archive_day,[('全部日期','')]+[(day,day) for day in dict.fromkeys(r['day'] for r in self.archive_all)]),(self.archive_store,[('全部门店','')]+list(dict.fromkeys((r['name']+' ('+r['store']+')',r['store']) for r in self.archive_all)))]:
            selected=combo.currentData();blocker=QSignalBlocker(combo);combo.clear()
            for text,value in choices:combo.addItem(text,value)
            combo.setCurrentIndex(max(0,combo.findData(selected)));del blocker
        self.render_archive_page()

    def clear_archive_filters(self):
        self.archive_joined.clear()
        self.archive_from.clear();self.archive_to.clear()
        self.archive_day.setCurrentIndex(0);self.archive_store.setCurrentIndex(0);self.archive_warehouse.setCurrentIndex(0);self.archive_search.clear();self.refresh_archive()

    def render_archive_page(self):
        matching=[r for r,m in zip(self.archive_all,self.archive_matches) if m];pages=max(1,(len(matching)+99)//100);self.archive_page=max(0,min(self.archive_page,pages-1))
        self.archive_orders=matching[self.archive_page*100:(self.archive_page+1)*100]
        block=QSignalBlocker(self.archive_table);self.fill_orders(self.archive_table,self.archive_orders);self.decorate_archive_selection();del block
        self.archive_note.setText(f'匹配 {len(matching)} / {len(self.archive_all)} 单 · 第 {self.archive_page+1} / {pages} 页（每页100单）'+(' · 无匹配，可清空条件重查' if not matching else ' · 双击单据，再点选商品查看当时依据'))

    def archive_turn(self,offset):
        self.archive_page+=offset;self.render_archive_page()

    def filter_archive(self,*_):
        if hasattr(self,'archive_checked'):
            self.archive_query_pending=True
            self.archive_checked.clear();self.render_archive_page();self.archive_selection_note.setText('查询条件已变化，已清空勾选；请在新结果中选择')
        self.archive_note.setText('等待查询…');self.archive_timer.start()

    def closeEvent(self,event):
        # A user close is distinct from the existing asynchronous close
        # callbacks. Ask before any worker's cancellation flag is changed.
        if (event.spontaneous() and not self.closing and getattr(self,'work_strip',None)
                and not self.work_strip.exit_warning()):
            event.ignore()
            return
        from daily_product_decision import close_editors
        from order_amendments_ui import close_editors as close_stage_editors
        if not close_editors(self) or not close_stage_editors(self):
            event.ignore()
            return
        center=getattr(self,'production_tasks',None)
        if center and not center.prepare_close():
            event.ignore()
            return
        daily=getattr(self,'daily_desk',None)
        if daily and not daily.prepare.controls.prepare_close():
            event.ignore()
            return
        startup=getattr(self,'browser_startup',None)
        if startup and not startup.prepare_close():event.ignore();return
        stockout=getattr(self,'stockout_hub',None) or getattr(self,'stockout',None)
        if stockout and not stockout.prepare_close():event.ignore();return
        warehouse_stockout=None if getattr(self,'stockout_hub',None) else getattr(self,'warehouse_stockout',None)
        if warehouse_stockout and not warehouse_stockout.prepare_close():event.ignore();return
        inventory=getattr(self,'inventory',None)
        if inventory and not inventory.prepare_close():event.ignore();return
        analytics=getattr(self,'analytics',None)
        if analytics and not analytics.prepare_close():event.ignore();return
        scheduled=getattr(self,'scheduled',None)
        if scheduled and not scheduled.prepare_close():event.ignore();return
        timed=getattr(self,'timed_workbench',None)
        if timed and not timed.prepare_close():event.ignore();return
        indicator=getattr(self,'browser_status',None)
        if indicator and not indicator.prepare_close():event.ignore();return
        fulfillment=getattr(self,'jst_fulfillment_runner',None)
        if fulfillment and not fulfillment.prepare_close():event.ignore();return
        pending=getattr(self,'_large_io_dialog',None)
        if getattr(self,'catalog_sessions',None) and self.catalog_sessions.session.lease is not None and pending is not None and not pending._completed:
            self.closing=True;pending.reject();event.ignore();return
        axdialog=getattr(self,'_aoxiang_dialog',None)
        if axdialog is not None:
            self._aoxiang_close_requested=True;axdialog.close();event.ignore();return
        desk = getattr(self, 'fulfillment', None)
        if desk and not desk.prepare_close():
            event.ignore()
            return
        axmanager=getattr(self,'aoxiang_workflows',None)
        if axmanager and not axmanager.prepare_close():event.ignore();return
        catalogmanager=getattr(self,'catalog_sessions',None)
        if catalogmanager and not catalogmanager.prepare_close():event.ignore();return
        generator=getattr(self,'jst_generator',None)
        if generator and generator.worker:
            self.closing=True;generator.cancel();event.ignore();return
        super().closeEvent(event)
        if event.isAccepted():
            from application_runtime import current
            runtime=current()
            if runtime:runtime.transition('SHUTTING_DOWN')
            if scheduled:scheduled.shutdown()
            # Accepted close must also block already-queued timer callbacks.
            # Otherwise an idle generator can start a thread after close, just
            # before its parent window is destroyed.
            self.closing=True
            if hasattr(self, 'daily_desk'):
                self.daily_desk.close()
            if hasattr(self, 'home_console'):
                self.home_console.prepare_close()
                self.home_tasks.reader.shutdown()
            if hasattr(self,'automation'):self.automation.disable()
            if generator:generator.timer.stop()
            if axmanager:axmanager.shutdown()
            self.archive_timer.stop();self.history_reader.shutdown()
            self.fulfillment.close_readers()
            self.summary_pending=None
            if self.summary_task:self.summary_task.wait()
        elif axmanager:
            if center:center.resume()
            if startup:startup.resume()
            if stockout:stockout.resume_after_cancelled_close()
            if warehouse_stockout:warehouse_stockout.resume_after_cancelled_close()
            if scheduled:scheduled.resume_after_cancelled_close()
            if timed:timed.resume_after_cancelled_close()
            axmanager.resume_after_cancelled_close()
            if indicator:indicator.resume()
            if fulfillment:fulfillment.resume_after_cancelled_close()

    def resume_today(self):
        if self.worker:return
        if not any(r['day']==wr.today() for r in self.work_repository.list_jobs()):self.show_section(1);self.status.setText('今天暂无保存草稿，请准备数据。');return
        if not self.leave_current():return
        from ui_work_io import read_job
        from runtime_support import Cancelled
        try:record=read_job(self,self.work_repository.path,wr.today())
        except Cancelled:self.status.setText('已取消读取作业。');return
        except Exception as exc:self.failed('作业未打开：'+str(exc));return
        if record is None:self.failed('今天的记录已不存在，请刷新后重试。');return
        self.restore_job(record,owned=True);self.show_section(1)

    def update_controls(self):
        super().update_controls()
        for name in ['aoxiang_setup_btn','aoxiang_fetch_btn','catalog_sync_btn']:
            if hasattr(self,name):getattr(self,name).setEnabled(not self.worker and not self.readonly and not self.closing)
        if hasattr(self, 'daily_desk'):
            self.daily_desk.prepare.calculate.setEnabled(not self.worker and not self.readonly and not self.closing)
            self.daily_desk.schedule()
        if not hasattr(self,'issue_btn'):return
        ready=not self.worker and not self.readonly and not self.input_dirty
        if hasattr(self,'focus_import_btn'):
            self.focus_import_btn.setEnabled(not self.worker and not self.readonly);self.focus_empty_btn.setEnabled(not self.worker and not self.readonly)
            for selector in self.source_selectors.values():selector.setEnabled(not self.worker and not self.readonly)
        self.issue_btn.setEnabled(ready and self.job_day==wr.today() and any(x['state']=='已完成' for x in self.states.values()))
        self.new_products_btn.setEnabled(ready and any(x['state']=='已完成' for x in self.states.values()))
        self.merchant_btn.setEnabled(not self.worker and not self.input_dirty and any(x['state']=='已完成' for x in self.states.values()))
        if hasattr(self,'final_list_btn'):
            self.final_detail_btn.setEnabled(ready and self.job_day==wr.today() and self.states.get(self.current_store,{}).get('state')=='已完成')
        if hasattr(self,'detail_policy_btn'):
            self.issue_policy_btn.setEnabled(ready and self.job_day==wr.today() and any(x['state']=='已完成' for x in self.states.values()))
            self.detail_policy_btn.setEnabled(ready and self.job_day==wr.today() and self.states.get(self.current_store,{}).get('state')=='已完成')

    def snapshot(self):
        p=super().snapshot()
        p['lifecycle_flow']=2
        updates = self.production.updates
        from store_update_log import save_pending
        save_pending(updates, p)
        reviewed = updates.reviewed_codes()
        if reviewed:
            p['reviewed_store_results'] = dict.fromkeys(reviewed, True)
        if updates.comparisons:
            p['store_recalculations'] = dict(updates.comparisons)
        if updates.before:
            p['store_recalc_prior'] = dict(updates.before)
        if updates.changed:
            p['updated_store_inputs'] = dict.fromkeys(sorted(updates.changed), True)
        p['new_product_modes']=dict(self.source_modes)
        if self.new_focus is not None:p["new_focus"]=copy.deepcopy(self.new_focus)
        if self.new_bases:p['new_product_bases']=dict(self.new_bases)
        if self.preissue_drafts:p['preissue_drafts']=copy.deepcopy(self.preissue_drafts)
        if self.execution_warehouses:p['execution_warehouses']=copy.deepcopy(self.execution_warehouses)
        if self.warehouse_deletion_generations:p['warehouse_deletion_generations']=copy.deepcopy(self.warehouse_deletion_generations)
        return p

    def restore_job(self,record,owned=False):
        self.auto_check.stop()
        self.signing_footer.clear()
        self.production = PreparationFlow(self)
        clone=(lambda value:value) if owned else copy.deepcopy
        self.execution_warehouses=clone(record['payload'].get('execution_warehouses',{}))
        self.warehouse_deletion_generations=clone(record['payload'].get('warehouse_deletion_generations',{}))
        self.preissue_drafts=clone(record['payload'].get('preissue_drafts',{}))
        self.source_modes=dict(record['payload'].get('new_product_modes',{}))
        self.new_bases=clone(record['payload'].get('new_product_bases',{}));self.new_focus=clone(record['payload'].get('new_focus'))
        super().restore_job(record,owned=owned)
        self.production.updates.restore(record['payload'])
        self._hydrating = True
        try:
            self.refresh_focus()
            self.selection_changed()
            if not self.readonly:
                self.production.record_signatures(record.get('verified_signatures', ()))
                if record.get('verified_export'):
                    self.signing_footer.update_receipt(record['verified_export'])
        finally:
            self._hydrating = False
        self.refresh_job_label()
        self.daily_desk.review.invalidate()
        self.home_console.refresh_decisions()

    def reset_job(self):
        if hasattr(self, 'signing_footer'):
            self.signing_footer.clear()
        if hasattr(self, 'production'):
            self.auto_check.stop()
            self.production = PreparationFlow(self)
        self._review_amounts_cache={};self._risk_counts={}
        self.new_focus=None;self.new_bases={};self.preissue_drafts={};self.execution_warehouses={};self.warehouse_deletion_generations={}
        self.load_source_defaults()
        super().reset_job()
        self.set_rows([],False)
        try:self.offered_focus=self.focus_repository.load()
        except Exception as exc:self.offered_focus=None;self.status.setText("新品关注清单未加载："+str(exc))
        self.refresh_focus()
    def loaded_ok(self,loaded,*,stay_current=False):
        self.signing_footer.clear()
        existing_drafts = dict(self.preissue_drafts)
        for s,r in self.results.items():
            if r.get('preissue', {}).get('edits') and s not in self.preissue_drafts:
                self.preissue_drafts[s]={'edits':copy.deepcopy(r['preissue']['edits']),'lists':copy.deepcopy(r['preissue'].get('lists',{})),'day':self.job_day,'status':'输入变化后待复核'}
        flow = self.production
        self.new_bases={};super().loaded_ok(loaded)
        flow.restore_unchanged()
        if not flow.updates.busy:
            flow.updates.reset_for_batch()
        flow.updates.versions()
        self.preissue_drafts.update(existing_drafts)
        self.refresh_focus();self.selection_changed()
        if not self.closing and not stay_current:
            flow.checked(flow.calculate_after_check, flow.auto_check)
    def task_changed(self,store,state,result,error):
        if store not in self.states:return
        worker=self.sender()
        if worker is not None and (self.worker is not worker or getattr(worker,'production_flow',self.production) is not self.production):
            return
        from workbench_actions import current_calculation_result
        if not current_calculation_result(
            self.work_repository.path, self.job_day, store,
            getattr(worker,'deletion_generations',{}), getattr(worker,'warehouse_deletion_generations',{}),
        ):return
        if result:self.new_bases.pop(store,None)
        super().task_changed(store,state,result,error)
        if result and state == '已完成':
            self.production.updates.calculated(store)

    def start_calculation(self,codes=None,*,retry=False,background=False):
        if not retry and not self.worker and any(w.currentData()==product_sources.STATIC for w in self.source_selectors.values()):
            try:self.offered_focus=self.focus_repository.load()
            except (OSError,ValueError) as exc:self.failed('无法核对运营静态清单：'+str(exc));return
            self.refresh_focus()
        targets=list(codes) if codes is not None and not isinstance(codes, bool) else self.selected_codes()
        codes=targets
        if not retry and not self.worker and self.loaded and not self.input_dirty:
            changes=[]
            for store in targets:
                prior=(self.results.get(store,{}).get('effective_settings') or getattr(self,'_calculation_settings',{}).get(store) or {})
                old=prior.get('monthly_first_fill') or {}
                if not old.get('warehouses'):continue
                try:upcoming=self.selected_settings(store)
                except ValueError as exc:self.failed(str(exc));return
                current=upcoming['monthly_first_fill']
                warehouses=(upcoming.get('supply_route') or {}).values() or upcoming['warehouses']
                for wh in filter(None,warehouses):
                    previous=old['warehouses'].get(wh,{})
                    following=current['warehouses'][wh]
                    if (previous.get('mode'),previous.get('revision'),old['day'])!=(following['mode'],following['revision'],current['day']):
                        changes.append(f"{store} · {wh} · {product_sources.LABELS.get(previous.get('mode'),'原版本')} {str(previous.get('revision') or '')[:10]} → {product_sources.LABELS[following['mode']]} {str(following['revision'] or '')[:10]}")
            if changes:
                if background:
                    self.status.setText('新品来源已有变化，请核对版本后继续计算。')
                    return
                from interaction_ui import confirm
                if not confirm(self,'采用本次新品来源并重算','所选门店将按以下版本重新计算。已签发单保留原版本。\n'+'\n'.join(changes)):return
        from workbench_actions import recalculation_impact
        impact=recalculation_impact(self.results,targets);chosen=impact['new_products']
        if background and (chosen or impact['manual']):
            self.status.setText('已有人工选品或数量调整，请核对后再重算。')
            return
        if chosen and not self.worker:
            box=QMessageBox(self);box.setObjectName('newSelectionReset');box.setWindowTitle('重新计算前确认新品选择');box.setText('以下门店重新计算后将清空本次新品选择，请按新数据和参数重新选品；已归档单据保持原修订。\n'+'、'.join(chosen));cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);accept=box.addButton('重新计算并重选新品',QMessageBox.ButtonRole.AcceptRole);box.setDefaultButton(cancel);box.exec()
            if box.clickedButton() is not accept:return
        originals=impact['manual']
        if originals and not self.worker:
            if QMessageBox.question(self,'重新计算与最终调整', '重新计算会生成新的自动结果，原人工调整保留为待核对草稿，确认风险需重新核对。已签发历史不变。\n'+'、'.join(originals),QMessageBox.StandardButton.Ok|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)!=QMessageBox.StandardButton.Ok:return
        if self.worker:
            return
        self._before_recalculate=originals
        try:
            super().start_calculation(codes,retry=retry,background=background)
        finally:
            self.__dict__.pop('_before_recalculate',None)
        if self.worker:
            self.worker.production_flow = self.production
            for s,r in originals.items():
                if s not in self.preissue_drafts:
                    self.preissue_drafts[s]={'edits':copy.deepcopy(r['preissue']['edits']),'lists':copy.deepcopy(r['preissue'].get('lists',{})),'day':self.job_day,'status':'重算后待复核'}

    def pick_store(self,use_current=False):
        codes=[s for s,x in self.states.items() if x['state']=='已完成']
        if not codes:return None
        if use_current and self.current_store in codes:return self.current_store
        names=[self.states[s]['name']+' ('+s+')' for s in codes];choice,ok=QInputDialog.getItem(self,'选择门店','本次操作门店',names,0,False)
        return codes[names.index(choice)] if ok else None

    def choose_new_products(self,use_current=False,*,store=None,keep_review=False):
        if self.worker or self.readonly or self.input_dirty:return
        s=store or self.pick_store(use_current)
        if not s or self.states.get(s,{}).get('state')!='已完成':return
        from restock_policy import result_values
        if not result_values(self.results[s])['new_stocking']:
            self.failed('本店新品铺设已关闭，请先点击“调整补货策略”开启。');return
        if self.results[s].get('preissue') or s in self.preissue_drafts:
            self.failed('本店已有最终数量调整，可在商品决策工作台按清单补足。若需重新自动分配新品预算，请重新计算并复核原调整。');return
        current=self.results[s];base=self.new_bases.get(s)
        from final_list_preparation import result_token
        expected = result_token(self.results, s)
        if base is None:base=new_products.original(current)
        if base.get('new_products'):
            self.failed('当前草稿缺少新品原计算快照，请重新计算该店后选择。');return
        dialog=NewProductDialog(self,base,current,self.new_focus)
        accepted=dialog.exec()==QDialog.DialogCode.Accepted
        selections=dialog.selections() if accepted else None
        dialog.deleteLater()
        if not accepted:return
        self.job(new_products.apply,(base,selections),lambda result:self.preview_new(
            s,base,current,result,keep_review=keep_review,expected=expected))

    def choose_restock_policy(self,use_current=False):
        from interaction_ui import choose_stores
        codes=[self.current_store] if use_current is True else choose_stores(self,'选择调整策略的门店',self.states,self.selected_codes())
        if codes:self.edit_restock_policy(codes,post=True)

    def preview_new(self,s,base,current,result,*,keep_review=False,expected=None):
        if self.closing or (self.worker and self.worker.cancel.is_set()):return
        diffs=new_products.changes(current,result);box=__import__('readable_ui').ReviewDialog(self);box.setObjectName('newBudgetPreview');box.setWindowTitle('预览预算变化 · '+result['store_name']);box.setText(f"调整 {len(diffs)} 款；本店安排 ¥{current['summary']['amount']:,.2f} → ¥{result['summary']['amount']:,.2f}\n最低持有缺口 {current['summary']['holding_gaps']} → {result['summary']['holding_gaps']}\n必卖新品可占用普通动销的预算。取消保持原方案；应用后需重新确认归档。");__import__('readable_ui').review_table(box,['商品编码','商品名称','候选原量','候选新量','自动原量','拟安排量','原金额','新金额'],[[d.get(k) for k in ('sku','name','before_candidate','after_candidate','before_qty','after_qty','before_amount','after_amount')] for d in diffs]);cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);apply=box.addButton('应用到本店草稿',QMessageBox.ButtonRole.AcceptRole);box.setDefaultButton(cancel);box.exec()
        if box.clickedButton() is not apply:return
        from final_list_preparation import result_token
        stale = self.results.get(s) is not current if expected is None else result_token(self.results, s) != expected
        if stale or self.states.get(s,{}).get('state')!='已完成':
            self.failed('本店计算结果已变化，请重新核对新品方案。')
            return
        # Published result trees are replaced, never mutated; apply() copies its input.
        if result.get('new_products'):self.new_bases[s]=base
        else:self.new_bases.pop(s,None)
        self.results[s]=result
        if not keep_review:
            self.current_store=s;self.result=result;self.dirty=False;self.set_rows(result['rows'],True);self.navigate(4)
        self.refresh_tables();self.touch()
        self.status.setText('新品选择与预算已应用到本店草稿；请返回门店汇总选择门店并导出。')

    def open_stocking_library(self):
        if self.worker or self.readonly:return
        from stocking_ui import StockingDialog
        d=StockingDialog(self,apply=True)
        if d.exec()==QDialog.DialogCode.Accepted:self.open_final_list(listing=d.selected)
        d.deleteLater()

    def open_product_decision(self,codes,*,group='review_scope',caption='所选门店',listing=None):
        from daily_product_decision import open_scope
        open_scope(self,codes,group=group,caption=caption,listing=listing)

    def open_final_list(self,use_current=False,listing=None,*,codes=None,initial=None):
        if self.worker or self.readonly or self.input_dirty or self.job_day!=wr.today():return
        from interaction_ui import choose_stores
        if codes is None:
            if use_current is True and self.states.get(self.current_store,{}).get('state')=='已完成':
                codes=[self.current_store]
            else:
                codes=choose_stores(self,'选择最终清单门店',self.states,
                                    self.selected_codes() if initial is None else initial)
        if not codes:return
        if not use_current:
            self.open_product_decision(codes,listing=listing)
            return
        from preissue_ui import FinalListDialog
        d=FinalListDialog(self,codes,listing)
        accepted=d.exec()==QDialog.DialogCode.Accepted;outcome=d.outcome
        d.deleteLater()
        if not accepted or not outcome:return
        from daily_product_decision import finish
        finish(self,codes,outcome,legacy=True)

    def refresh_tables(self):
        super().refresh_tables()
        from signing_guidance import pending_stores
        codes=getattr(self,'overview_codes',[])
        pending=set(pending_stores(self,codes))
        for i,s in enumerate(codes):
            if s in pending:
                cell=self.overview.item(i,11)
                if cell:
                    cell.setText('调整待核对，应用最终数量后继续签发')
                    cell.setToolTip(cell.text())
        if pending and hasattr(self,'overview_note'):self.overview_note.setText(self.overview_note.text()+f' · {len(pending)} 家调整待核对')

        if hasattr(self, 'daily_desk'):
            self.daily_desk.schedule()

    def confirm_normal(self, *, initial=None):
        if not signing_available(self,'签发',new_signature=True):return
        signing_feedback(self,'正在选择本次签发门店…')
        from interaction_ui import choose_stores
        codes=choose_stores(self,'选择本轮执行门店与仓',self.states,self.selected_codes() if initial is None else initial,execution=True)
        if not codes:signing_feedback(self,'本次未发起签发：已取消选择门店，或尚未选择有效完成门店。');return
        from signing_guidance import require_applied
        if not require_applied(self,codes):signing_feedback(self,'本次未发起签发：请完成最终清单核对并应用，再重新点击签发。');return
        from ui_work_io import Session,request
        from runtime_support import Cancelled
        try:
            with Session(self.work_repository.path) as session:
                prepared=request(self,session,'prepare_normal',[self.snapshot(),codes])
                box=__import__('readable_ui').ReviewDialog(self);box.setObjectName('normalConfirm');box.setWindowTitle('确认签发本轮所选仓单');box.setText('内部签发确认；不代表加盟商确认或已下单。\n同时保存当前完整草稿；只签发本轮所选仓单，未选仓与原供货配置保留。')
                box.setInformativeText('\n'.join(prepared['lines']));__import__('readable_ui').review_table(box,__import__('order_review').HEADERS,__import__('business_presenter').readable_changes(prepared['rows']),total=prepared['total'])
                cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);accept=box.addButton(f'确认归档 {len(codes)} 家店',QMessageBox.ButtonRole.AcceptRole);review=box.addButton('导出完整差异',QMessageBox.ButtonRole.ActionRole);box.setDefaultButton(cancel);box.setEscapeButton(cancel)
                while True:
                    box.exec()
                    if box.clickedButton() is not review:break
                    path,_=export_locations.save_file(self,'保存完整签发差异','签发差异.xlsx','Excel (*.xlsx)')
                    if path:
                        if not path.lower().endswith('.xlsx'):path+='.xlsx'
                        request(self,session,'review_export',path)
                if box.clickedButton() is not accept:signing_feedback(self,'已取消本次签发确认；本次未发起签发。');return
                receipt=request(self,session,'confirm_normal',None)
        except Cancelled:self.status.setText('已取消核对，原正常单与草稿保留。');return
        except Exception as exc:self.failed('归档操作未完成，请在历史记录核对状态：'+str(exc));return
        self.saved_time=receipt['saved'];self.job_dirty=False;self.tracking_stale=True
        self.production.record_signatures(receipt['orders'])
        count = sum(len(h.get('warehouse_heads', ())) for h in receipt['orders'])
        message = f'已自动归档 {count} 张仓单，可以导出签发单。'
        signing_feedback(self,message)
        try:
            invalidate_home(self, signed=True)
            self.refresh_job_label()
            self.refresh_archive()
        except Exception as exc:signing_feedback(self,message+' 列表刷新未完成，请到订单跟踪点击查询：'+(str(exc) or type(exc).__name__))

    def export_current(self,codes=None):
        if not signing_available(self,'签发导出',new_signature=False):return
        signing_feedback(self,'正在核对本次导出范围…')
        warehouses=None;destination=None
        if not isinstance(codes,list):
            from merchant_selection import MerchantSelection
            dialog=MerchantSelection(self)
            if dialog.exec()!=QDialog.DialogCode.Accepted:signing_feedback(self,'已取消本次导出范围选择；本次未发起签发或导出。');return
            codes=dialog.codes();warehouses=dialog.warehouses();destination=dialog.destination.text()
            old=getattr(self,'execution_warehouses',{})
            if any(old.get(s)!=values for s,values in warehouses.items()):
                self.execution_warehouses={**old,**warehouses}
                self.touch()
        if not codes:signing_feedback(self,'本次未发起签发或导出：尚未选择有效完成门店。');return
        from signing_guidance import require_applied
        if not require_applied(self,codes):signing_feedback(self,'本次未发起签发或导出：请完成最终清单核对并应用，再重新点击。');return
        from ui_work_io import Session,request
        from runtime_support import Cancelled
        try:
            with Session(self.work_repository.path) as session:
                preview=normal_delivery.prepare_export(
                    self.snapshot(), codes, warehouses, partial(request,self,session),
                    lambda:signing_available(self,'新增签发',new_signature=True),
                )
                if preview is None:return
                prepared,new_signing=preview;plans=prepared['plans']
                if new_signing:
                    box=__import__('readable_ui').ReviewDialog(self);box.setObjectName('deliveryConfirm');box.setWindowTitle('确认签发并批量导出签发单')
                    lines, detail = normal_delivery.export_review_details(prepared)
                    box.setText(f'导出位置：{destination or "下一步明确选择"}\n草稿保存范围：当前完整每日草稿。\n本轮签发与输出范围：所选 {len(plans)} 家门店，共 {sum(len(p["files"]) for p in plans)} 张仓单。\n未选仓不参与本轮签发，已有仓单保持；门店单双仓、主从顺序、商品归属和预算计算不变。\n'+'\n'.join(lines)+'\n确认后签发并逐仓导出；不是实际下单。')
                    from history_forms import fields
                    __import__('readable_ui').review_table(box,__import__('order_review').HEADERS,list(__import__('business_presenter').readable_changes(prepared['rows']))+[['','草稿覆盖','',__import__('business_presenter').path_title(k),'',v,''] for k,v,t in fields(detail)],total=prepared['total']);box.setInformativeText('确认时同时保存完整草稿；未选门店正常单不变。按所选门店顺序列出商品、参数和来源变化。'+('明细已截断，请导出完整差异Excel。' if prepared['truncated'] else '展开详情核对；可导出完整差异Excel。'));save_diff=box.addButton('导出完整差异Excel',QMessageBox.ButtonRole.ActionRole);cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);accept=box.addButton('确认签发并导出',QMessageBox.ButtonRole.AcceptRole);box.setDefaultButton(cancel);box.setEscapeButton(cancel)
                    while True:
                        box.exec()
                        if box.clickedButton() is not save_diff:break
                        diff_path,_=export_locations.save_file(self,'保存完整签发差异','签发差异.xlsx','Excel (*.xlsx)')
                        if diff_path:request(self,session,'review_export',diff_path if diff_path.lower().endswith('.xlsx') else diff_path+'.xlsx')
                    if box.clickedButton() is not accept:signing_feedback(self,'已取消本次签发导出确认；本次未发起签发或导出。');return
                else:
                    from interaction_ui import confirm
                    if not confirm(self,'导出已签发版本','不新增签发修订；按以下原修订生成文件：\n'+'\n'.join(p['name']+f" · V{p['old']['revision']:03d} · {len(p['files'])}份" for p in plans)):signing_feedback(self,'已取消本次原修订导出；原签发保持。');return
                files=[f for p in plans for f in p['files']]
                if destination:path=destination
                elif len(files)==1:
                    path,_=export_locations.save_file(self,'导出本仓签发单（同名直接覆盖）',files[0]['filename'],'Excel (*.xlsx)',options=QFileDialog.Option.DontConfirmOverwrite)
                    if path and not path.lower().endswith('.xlsx'):path+='.xlsx'
                else:path=export_locations.directory(self,'选择批量确认单导出文件夹')
                if not path:signing_feedback(self,'已取消选择导出位置；本次未发起签发或导出。');return
                receipt=request(self,session,'delivery_execute',path)
            self.delivery_done(receipt)
        except Cancelled:self.status.setText('已取消导出核对，原正常单与草稿保留。')
        except Exception as exc:
            task = getattr(exc, 'evidence', {}).get('export_task')
            signing_feedback(self, '签发导出未全部完成，请查看导出结果。')
            if task:
                try:
                    self.show_delivery_receipt(task)
                    self.tracking_stale = True
                    return
                except (OSError, ValueError):
                    pass
            from readable_ui import failure
            failure(self, '操作未完成', exc)

    def show_delivery_receipt(self, task, *, inline=False):
        from export_recovery import load
        self.signing_footer.update_receipt(load(self.work_repository.path, task))
        if not inline:
            self.signing_footer.show_result()

    def update_signed_calculation(self):
        calc=getattr(self,'_calculation_notice',None)
        if calc and calc[0] is self._calculation_scope and calc[2] and calc[2].state=='COMPLETE':
            _,codes,item=calc
            covered=sum(self.production.fully_signed(code) for code in codes)
            if covered:
                remaining=len(codes)-covered
                item.message=(f'{covered} 家已签发' + (f' · {remaining} 家待核对或签发' if remaining else ''))
                if strip:=getattr(self,'work_strip',None):
                    strip.render()

    def delivery_done(self,receipt,*,inline=False):
        self.tracking_stale=True
        self.production.record_signatures(receipt.get('orders', ()))
        try:
            self.update_signed_calculation()
        except Exception:
            import logging
            logging.exception('签发已保存，计算任务的显示状态待更新')
        if getattr(self, 'scheduled_source_run', None) and receipt.get('orders') and hasattr(self, 'scheduled'):
            try:
                self.scheduled.mark_signed()
            except Exception:
                import logging
                logging.exception('签发结果已保存，定时首页状态待刷新')
        if receipt['signed']:
            self.saved_time=receipt['saved'];self.job_dirty=False
        message = f"已导出 {len(receipt['paths'])} 份，请查看导出结果。"
        signing_feedback(self, message)
        try:
            invalidate_home(self, signed=receipt['signed'])
            if receipt['signed']:self.refresh_job_label()
            # The historical product index is loaded on its own page.
            self.archive_stale = True
            self.show_delivery_receipt(receipt['export_task'], inline=inline)
        except Exception as exc:
            signing_feedback(self, message + ' 结果展示未完成。')
            from readable_ui import failure
            failure(self, '导出结果未能展示', exc)

    def export_order(self,order):
        if self.worker:return
        from history_read import read_for_export, signed_export_notice
        from interaction_ui import confirm
        try:
            notice = signed_export_notice(self.work_repository.path, order)
        except Exception as exc:
            QMessageBox.warning(self, '签发版本待核', str(exc))
            return
        if notice and not confirm(self, '确认导出历史签发单', notice):
            return
        self.job(read_for_export,(self.orders,order),lambda loaded:self.export_loaded_order({**loaded,'selected_warehouse':order.get('warehouse')}))

    def export_loaded_order(self,order):
        from merchant_selection import MerchantSelection
        from normal_delivery import export_signed
        if order.get('selected_warehouse'):
            warehouses=[order['selected_warehouse']]
        else:
            dialog=MerchantSelection(self,order)
            if dialog.exec()!=QDialog.DialogCode.Accepted:return
            warehouses=dialog.warehouses().get(order['store'],[])
        if not warehouses:return
        if len(warehouses)==1:
            path,_=export_locations.save_file(self,'导出本仓签发单（同名直接覆盖）',normal_exports.filename(order,warehouses[0]),'Excel (*.xlsx)',options=QFileDialog.Option.DontConfirmOverwrite)
            if path and not path.lower().endswith('.xlsx'):path+='.xlsx'
        else:path=export_locations.directory(self,'选择分仓确认单导出文件夹')
        if not path:return
        def done(paths):self.status.setText('已导出 '+'；'.join(paths)+f'；原归档 V{order["revision"]:03d} 不变。')
        def start():
            if self.closing:return
            if self.worker:QTimer.singleShot(10,start);return
            self.job(export_signed,(self.orders,order,path,warehouses),done)
        QTimer.singleShot(0,start)

    def export_archive(self,head,kind='calculation'):
        self.export_archive_batch(kind,[head])

    def export_selected_archive(self):
        i=self.archive_table.currentRow()
        if i>=0:self.export_archive(self.archive_orders[i])
        else:QMessageBox.information(self,'请选择仓单','先点选一条仓单，再导出。')

    def change_archive_visibility(self,deleted=None):
        if not self.archive_maintenance_allowed():return
        if deleted is not False:
            self.permanent_delete();return
        from archive_orders import change_many, visibility_preview
        from business_ui import run
        if deleted is None:deleted=not bool(self.archive_trash.currentIndex())
        heads=list(self.archive_checked.values())
        if not heads or getattr(self,'archive_query_pending',False):return
        try:
            details = '\n'.join(visibility_preview(heads, deleted))
        except ValueError as exc:
            QMessageBox.warning(self, '请重新勾选', str(exc))
            return
        action='移入回收站' if deleted else '恢复归档'
        from interaction_ui import confirm
        message=f'{action} {len(heads)} 张勾选仓单（包括各自全部修订）。\n'+details+'\n另一仓、原数量金额、回传和原文件保留。整批执行，状态发生变化时整批拒绝。'
        if not confirm(self,action,message):return
        try:
            run(self,change_many,(self.work_repository.path,heads,deleted),action,False)
            self.archive_checked.clear();self.refresh_archive()
        except Exception as exc:QMessageBox.warning(self,'未完成',str(exc))

    def open_selected_archive(self):
        i=self.archive_table.currentRow()
        if i>=0:self.open_archive(self.archive_orders[i])

    def open_archive(self,record,initial_tab='overview',sku=''):
        from history_ui import ArchiveDialog
        dialog=ArchiveDialog(self,record,initial_tab,sku);dialog.exec();dialog.dispose();dialog.deleteLater()

    def import_merchant_returns(self):
        from feedback_ui import import_returns
        import_returns(self,self)

    def show_events(self,oid=None,warehouse=None):
        from history_ui import EventsDialog
        from business_ui import run
        from business_log_views import events
        from runtime_support import Cancelled
        # QPushButton.clicked's bool is not an order id.
        try:data=run(self,events,(self.work_repository.path,None if isinstance(oid,bool) else oid,warehouse),'查询归档日志')
        except Cancelled:return
        except Exception as exc:self.failed(str(exc));return
        dialog=EventsDialog(self,data['records'],data['rows']);dialog.exec();dialog.deleteLater()
