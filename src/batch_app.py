"""Guided native desktop workbench; business calculations remain in engine."""
from __future__ import annotations
import export_locations
from app_defaults import DEFAULT_WAREHOUSES
import copy,json,os,threading
from collections import Counter
from datetime import datetime
from decimal import Decimal,InvalidOperation
from pathlib import Path
from time import time
from PySide6.QtCore import Qt,Signal,QThread,QStandardPaths,QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QWidget,QMainWindow,QVBoxLayout,QHBoxLayout,QLabel,QFrame,QPushButton,
    QFileDialog,QComboBox,QCheckBox,QDoubleSpinBox,QSpinBox,QTableWidget,QTableWidgetItem,QHeaderView,
    QLineEdit,QStackedWidget,QMessageBox,QDialog,QProgressBar,QAbstractItemView,QScrollArea,QListWidget,QApplication)
from ui_controls import FileCard,SalesFiles,label,button
from daily_tables import Cell, CheckValue, ChoiceValue, StoreGrid, TextValue
from ui_tasks import BatchWorker,BackgroundJobs
from ui_session import SessionWindow
import result_semantics as semantics
import review_amounts
from scheduled_snapshots import fields_for, head_for, subset
from ui_review_amounts import ReviewAmounts
import engine,priority_list,batch_service
import warehouse_catalog
from warehouse_ui import WarehouseUi
from version_info import DISPLAY_VERSION,MODEL_VERSION,diagnostic

class BatchWindow(WarehouseUi,SessionWindow):
    def __init__(self):
        super().__init__(initializing=True)
        self.results={};self.states={};self.store_widgets={};self.overrides={};self.default_by_store={};self.run_codes=[];self.current_store=None;self.config_warning='';self.profile=None;self.input_dirty=True
        folder=self.repository.folder
        self.catalog_repository=warehouse_catalog.Repository(folder);self.catalogs={}
        try:self.catalogs=self.catalog_repository.catalogs()
        except Exception as exc:self.config_warning='仓资料未载入：'+str(exc)
        self.profile=priority_list.catalog_profile(self.catalogs)
        self.setWindowTitle(f'补货助手 {DISPLAY_VERSION} · 多店工作台');self.resize(1380,900);self.setMinimumSize(1080,720)
        root=QWidget();self.setCentralWidget(root);v=QVBoxLayout(root);v.setContentsMargins(16,10,16,10);v.setSpacing(6)
        self.work_header=QWidget();head=QHBoxLayout(self.work_header);head.setContentsMargins(0,0,0,0);head.addWidget(label('补货出单','section'));subtitle=label('多店独立预算 · 必卖优先','muted');subtitle.setWordWrap(False);head.addWidget(subtitle);head.addStretch();self.version_btn=button('版本信息',self.about);head.addWidget(self.version_btn);v.addWidget(self.work_header)
        nav=QHBoxLayout();self.nav=[]
        for i,text in enumerate(['① 准备数据','② 门店与预算','③ 计算进度','④ 查看与导出']):
            b=button(text,lambda checked=False,n=i:self.navigate(n));self.nav.append(b);nav.addWidget(b)
        v.addLayout(nav);self.pages=QStackedWidget();v.addWidget(self.pages,1)
        self.make_import();self.make_stores();self.make_progress();self.make_overview();self.make_results()
        detail=self.pages.widget(4).layout();detail.insertWidget(0,button('← 返回门店汇总',lambda:self.navigate(3)))
        self.mode.addItems(['必卖未补足','其他预算暂缓'])
        bottom=QHBoxLayout();self.status=label('先添加补货建议和商品资料，检查后选择本次门店。','muted');bottom.addWidget(self.status,1)
        self.progress=QProgressBar();self.progress.setRange(0,0);self.progress.setMaximumWidth(160);bottom.addWidget(self.progress)
        self.cancel_btn=button('停止',self.cancel_work);bottom.addWidget(self.cancel_btn);version_label=label(f'应用 {DISPLAY_VERSION} · 模型 {MODEL_VERSION}','muted');version_label.setWordWrap(False);bottom.addWidget(version_label);v.addLayout(bottom)
        self.initializing=False;self.restore_master();self.update_controls()
        self.store_table.verticalHeader().setDefaultSectionSize(31)
        for table in [self.task_table,self.overview,self.file_report]:table.verticalHeader().setDefaultSectionSize(46)
        from display_settings import install
        install(self)
    def page(self):
        p=QWidget();v=QVBoxLayout(p);v.setContentsMargins(0,0,0,0);v.setSpacing(12);self.pages.addWidget(p);return p,v
    def make_import(self):
        self.import_page,outer=self.page();content=QWidget();v=QVBoxLayout(content);v.setContentsMargins(0,0,0,0)
        scroll=QScrollArea();scroll.setWidgetResizable(True);scroll.setFrameShape(QFrame.Shape.NoFrame);scroll.setWidget(content);outer.addWidget(scroll,1)
        files=QHBoxLayout();self.sales=SalesFiles();warehouses=self.make_warehouse_panel()
        files.addWidget(self.sales,3);files.addWidget(warehouses,3);v.addLayout(files)
        self.sales.changed.connect(self.file_changed)
        card=QFrame();card.setObjectName('card');cv=QVBoxLayout(card);row=QHBoxLayout();row.addWidget(label('各仓必卖清单','section'));row.addStretch();row.addWidget(button('查看各仓清单',self.show_priority));row.addWidget(button('备份必卖清单',self.backup_priority));cv.addLayout(row)
        self.profile_label=label('','muted');cv.addWidget(self.profile_label);self.refresh_profile_label();v.addWidget(card)
        self.import_note=label('分仓资料分别导入后检查。需求按门店主从仓归属，不拆单、不预占仓库存；禁用或停采仍按执行规则排除。','muted');v.addWidget(self.import_note)
        self.file_report=QTableWidget(0,4);self.file_report.setHorizontalHeaderLabels(['文件','商品行数','门店数','读取结果 / 处理办法']);self.file_report.horizontalHeader().setSectionResizeMode(3,QHeaderView.ResizeMode.Stretch);self.file_report.setColumnWidth(0,300);self.file_report.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);v.addWidget(self.file_report,1)
        actions=QHBoxLayout();self.load_btn=button('检查文件',self.start_load);actions.addWidget(self.load_btn);self.conflict_btn=button('处理重复冲突',self.resolve_conflicts);actions.addWidget(self.conflict_btn);actions.addStretch();self.next_btn=button('下一步：选择门店',lambda:self.navigate(1),True);actions.addWidget(self.next_btn);outer.addLayout(actions)
    def make_stores(self):
        self.store_page,v=self.page();v.setSpacing(5);v.addWidget(label('选择门店、供货仓与每店预算','section'))
        hint=label('各店预算独立；0元不补，不限预算按模型建议。完整预算与参数说明见“更多维护”。','muted');hint.setToolTip('按设定预算优先保必卖；末尾最多补足一个最小出库单位，整店超支不超过5%。');v.addWidget(hint)
        row=QHBoxLayout();self.store_search=QLineEdit();self.store_search.setPlaceholderText('搜索门店名称或编码');self.store_search.textChanged.connect(self.filter_stores);row.addWidget(self.store_search,1)
        self.only_issues=QCheckBox('只看需处理');self.only_issues.toggled.connect(self.filter_stores);row.addWidget(self.only_issues);row.addWidget(button('全选当前筛选',lambda:self.select_all(True,True)));row.addWidget(button('全选本批可计算',lambda:self.select_all(True)));row.addWidget(button('清空全部勾选',lambda:self.select_all(False)));row.addWidget(button('查看已选门店',self.show_selected_stores));v.addLayout(row)
        row=QHBoxLayout();row.addWidget(button('批量设置主从仓',self.bulk_routes));row.addWidget(button('批量设置每店预算',self.bulk_budget));row.addStretch()
        from business_flow_ui import disclosure
        toggle,advanced,av=disclosure('更多维护：保存默认、导入导出与详细参数',self.store_page)
        self.store_advanced_layout=av;av.addLayout(row)
        self.store_parameters_toggle=toggle;v.addWidget(toggle)
        maintenance_scroll=QScrollArea();maintenance_scroll.setWidgetResizable(True);maintenance_scroll.setFrameShape(QFrame.Shape.NoFrame);maintenance_scroll.setWidget(advanced);maintenance_scroll.setMaximumHeight(165);maintenance_scroll.hide();toggle.toggled.connect(maintenance_scroll.setVisible);v.addWidget(maintenance_scroll)
        advanced_row=QHBoxLayout();advanced_row.addWidget(button('批量编辑本次完整参数',self.bulk_parameters));advanced_row.addWidget(button('管理参数方案',self.show_parameters));av.addLayout(advanced_row)
        av.addWidget(label('当前表格的“参数”可逐店查看实际值。默认参数在“补货策略中心”维护，门店编排在“补货计划库”维护；保存默认不会暗中修改本次作业。','muted'))
        self.store_table = StoreGrid(self)
        for i, width in enumerate((39, 147, 78, 79, 79, 91, 96, 112, 115, 99, 76, 88, 122, 103)):
            self.store_table.setColumnWidth(i, width)
        v.addWidget(self.store_table, 1)
        self.store_table.doubleClicked.connect(self.open_store_cell)
        options=QHBoxLayout();self.exception=QCheckBox('启用已验收的一箱例外');self.exception.setChecked(True);self.exception.toggled.connect(self.mark_dirty);options.addWidget(self.exception);options.addStretch()
        options.addWidget(label('同时计算门店数（有空位自动继续下一店）'));self.concurrency=QSpinBox();self.concurrency.setRange(1,4);self.concurrency.setValue(2);options.addWidget(self.concurrency);v.addLayout(options)
        self.selection_note=label('请先导入数据。','muted');v.addWidget(self.selection_note)
        row=QHBoxLayout();row.addWidget(button('上一步：准备数据',lambda:self.navigate(0)));row.addStretch();self.calculate_btn=button('开始计算',self.start_calculation,True);row.addWidget(self.calculate_btn);v.addLayout(row)
    def make_progress(self):
        self.run_page,v=self.page();v.addWidget(label('各店独立计算，完成一家即可查看','section'));self.run_note=label('尚未开始','muted');v.addWidget(self.run_note)
        self.run_progress=QProgressBar();self.run_progress.setRange(0,1);self.run_progress.setValue(0);v.addWidget(self.run_progress)
        self.task_table=QTableWidget(0,4);self.task_table.setHorizontalHeaderLabels(['门店','状态','安排金额','提示']);self.task_table.horizontalHeader().setSectionResizeMode(3,QHeaderView.ResizeMode.Stretch);self.task_table.setColumnWidth(0,280);self.task_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);v.addWidget(self.task_table,1)
        self.task_table.setColumnCount(5);self.task_table.setHorizontalHeaderItem(4,QTableWidgetItem('单项操作'));self.task_table.setColumnWidth(4,170)
        row=QHBoxLayout();self.stop_btn=button('停止剩余任务',self.cancel_work);row.addWidget(self.stop_btn);self.retry_btn=button('重试失败门店',self.retry_failed);row.addWidget(self.retry_btn);row.addStretch();row.addWidget(button('查看已完成结果',lambda:self.navigate(3),True));v.addLayout(row)
    def make_overview(self):
        self.overview_page,v=self.page();v.setSpacing(5);self.overview_note=label('计算完成后显示。','muted');v.addWidget(self.overview_note)
        row=QHBoxLayout();self.metrics=[]
        for title in ['预算前可补需求（元）','本次安排金额（元）','未满足需求（元）']:
            c=QFrame();c.setObjectName('card');cv=QHBoxLayout(c);cv.setContentsMargins(10,6,10,6);cv.addWidget(label(title,'muted'));x=label('—','metric');x.setStyleSheet('font-size:22px;font-weight:600;color:#12665C;');cv.addWidget(x);row.addWidget(c);self.metrics.append(x)
        v.addLayout(row);v.addWidget(label('金额只统计有效完成门店；地采及缺价单列，不视为零成本。点击门店或缺口列查看商品。','muted'))
        self.review_amounts=ReviewAmounts();v.addWidget(self.review_amounts)
        self.overview=QTableWidget(0,14);self.overview.setHorizontalHeaderLabels(['门店','状态','预算','可补需求','本次安排','必卖金额','其他金额','未满足需求','剩余预算','最低持有缺口','地采 / 已排除','提示','人工改量金额','新品金额'])
        # Preserve logical column indices used by existing click actions; only
        # place the two new columns visually beside the final arranged amount.
        self.overview.horizontalHeader().moveSection(12,5);self.overview.horizontalHeader().moveSection(13,6)
        self.overview.setColumnWidth(12,210);self.overview.setColumnWidth(13,140)
        self.overview.horizontalHeaderItem(12).setToolTip(review_amounts.MANUAL_HELP)
        self.overview.horizontalHeaderItem(13).setToolTip(review_amounts.NEW_HELP)
        self.overview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);self.overview.setAlternatingRowColors(True);self.overview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows);self.overview.setColumnWidth(0,250);self.overview.setColumnWidth(11,330);self.overview.cellClicked.connect(self.open_overview);self.overview.setMinimumHeight(180);v.addWidget(self.overview,1)
        row=QHBoxLayout();row.addWidget(button('返回门店设置',lambda:self.navigate(1)));row.addStretch();self.batch_export=button('导出本次补货结果',self.export_dialog,True);row.addWidget(self.batch_export);v.addLayout(row)
    def about(self):
        text=json.dumps(diagnostic(),ensure_ascii=False,indent=2);box=QMessageBox(self);box.setWindowTitle('版本信息');box.setText(f'补货助手 {DISPLAY_VERSION}\n模型 {MODEL_VERSION}\n多文件、多店独立预算、并发计算。');box.setDetailedText(text)
        copy_btn=box.addButton('复制诊断信息',QMessageBox.ButtonRole.ActionRole);box.addButton('关闭',QMessageBox.ButtonRole.AcceptRole);box.exec()
        if box.clickedButton()==copy_btn:QApplication.clipboard().setText(text)
    def restore_master(self):
        p=self.repository.folder/'workbench.json'
        try:
            if p.exists():
                path=json.loads(p.read_text(encoding='utf-8')).get('products','')
                if path and Path(path).is_file():self.products.set_path(path);self.status.setText('旧混合资料路径已保留在兼容模式；分仓使用请分别导入河北仓、山东仓资料。')
        except Exception as exc:self.status.setText('上次资料路径未恢复，请重新选择：'+str(exc))
    def file_changed(self,*args):
        if self.initializing:return
        self.input_dirty=True;self.mark_dirty();self.import_note.setText('文件列表已变化，请重新检查。上次结果已标记待重算。');self.update_controls()
    def start_load(self):
        if self.worker:return
        products=self.products.path if self.master_legacy.isChecked() else self.catalog_repository
        if self.sales.paths and products:
            self.input_dirty=True;self.mark_dirty()
            paths=self.sales.paths
            frozen={r['path']:r['operating'] for r in (self.loaded or {}).get('intake',{}).get('files',())
                    if r.get('operating') and r['path'] in paths}
            if frozen:
                from operating_data.readers import Selection
                paths=Selection(paths,frozen)
            self.job(batch_service.load,(paths,products),self.loaded_ok)
    def loaded_ok(self,loaded):
        self.reset_calculation_snapshot()
        if loaded['intake'].get('catalogs') is not None:
            self.catalogs=loaded['intake']['catalogs'];self.refresh_catalog_labels()
        self.refresh_current_priority()
        self.loaded=loaded;self.input_dirty=False;self.results={};self.result=None;self.current_store=None;self.overrides={};self.dirty=True;self.run_codes=[]
        self.scheduled_source_run=None
        self.default_by_store={s:{w:DEFAULT_WAREHOUSES[w] for w in loaded.get('catalogs',{})} for s in loaded['stores']}
        if 'row_counts' not in loaded:
            for d,m in loaded['normalized']:
                if d['_source']=='资料匹配':self.default_by_store[d['B']][d['AU']]=DEFAULT_WAREHOUSES.get(d['AU'],(-1,-1))
        data=loaded['intake'];self.file_report.setRowCount(len(data['files']))
        for i,f in enumerate(data['files']):
            for j,value in enumerate([Path(f['path']).name,f['rows'],f['stores'],f['error'] or '读取成功']):self.file_report.setItem(i,j,QTableWidgetItem(str(value)))
        conflicts=sum(c['choice'] is None for c in data['conflicts']);errors=sum(bool(f['error']) for f in data['files'])
        self.import_note.setText(f"识别 {len(loaded['stores'])} 家门店；一致重复已去重 {data['duplicates']} 行；冲突 {conflicts} 组；失败文件 {errors} 个。未处理冲突的门店不能计算，其他门店可继续。")
        self.states={s:{'name':n,'state':'未运行','error':''} for s,n in loaded['stores'].items()};self.populate_stores();self.refresh_tables()
        try:
            if data['products']:priority_list.atomic_json(self.repository.folder/'workbench.json',{'products':data['products']})
        except Exception as exc:self.status.setText('读取完成；资料路径未保存：'+str(exc));return
        self.status.setText('检查完成。处理冲突后，进入门店与预算设置。');self.update_controls()
    def populate_stores(self):
        self.initializing=True;self.store_table.setRowCount(0);self.store_widgets={}
        try:budgets=self.repository.budgets()
        except Exception as exc:budgets={};self.status.setText('历史预算无效，请重新填写：'+str(exc))
        try:routes=self.catalog_repository.routes()
        except Exception as exc:routes={};self.status.setText('主从仓设置未载入，请重新选择：'+str(exc))
        if 'row_counts' in self.loaded:
            counts={s:pair[0] for s,pair in self.loaded['row_counts'].items()}
            local={s:pair[1] for s,pair in self.loaded['row_counts'].items()}
        else:
            counts=Counter(d['B'] for d,m in self.loaded['normalized']);local=Counter(d['B'] for d,m in self.loaded['normalized'] if d['_source']=='地采商品')
        for i, (code, name) in enumerate(self.loaded['stores'].items()):
            self.add_store_controls(code, name, i, counts.get(code, 0), local.get(code, 0), budgets, routes)
        self.initializing = False
        self.selection_changed()

    def add_store_controls(self, code, name, i, count, local_count, budgets, routes):
        blocked = self.loaded['blocked'].get(code, 0)
        check = CheckValue(not blocked, not blocked)
        mode = ChoiceValue(tuple((title, j) for j, title in enumerate(('未设置', '不限预算', '限额补货'))))
        amount = TextValue()
        saved = budgets.get(code)
        if saved:
            mode.setCurrentIndex(2 if saved['enabled'] else 1)
            amount.setText(f"{saved['amount']:.2f}")
        amount.setEnabled(mode.currentIndex() == 2)
        self.store_widgets[code] = {'row': i, 'check': check, 'mode': mode, 'amount': amount,
            'params': TextValue(), 'param_status': TextValue(), 'saved': bool(saved), 'name': name,
            'rows': count, 'local': local_count, 'blocked': blocked}
        self.install_route_widgets(code, routes)
        check.toggled.connect(lambda _, c=code: self.store_selection_changed(c))
        mode.currentIndexChanged.connect(lambda _, c=code: self.budget_changed(c))
        amount.textChanged.connect(lambda _, c=code: self.budget_changed(c))

    def open_store_cell(self, index):
        if index.column() in (1, 7):
            code = self.store_table.key(index)
            if code:
                view = getattr(self, 'view_parameters', None)
                (view or (lambda key: self.edit_parameters([key])))(code)

    def store_selection_changed(self, code):
        if self.initializing:
            return
        # Parameters are unchanged by selecting a row. Selection uses the most
        # recent validation; the real calculation validates again at dispatch.
        self._selection_only = True
        try:
            self.selection_changed()
        finally:
            self._selection_only = False

    def selected_store(self):return self.current_store
    def selected_codes(self):return [s for s,w in self.store_widgets.items() if w['check'].isChecked()]
    def selected_settings(self,s):
        w=self.store_widgets[s];mode=w['mode'].currentIndex()
        from workbench_actions import budget_value
        budget=budget_value(mode,w['amount'].text(),self.profile)
        warehouses=self.overrides.get(s,self.default_settings(s))
        if any(d<0 or l<0 or d+l<=0 for d,l in warehouses.values()):raise ValueError('请填写未知仓的备货和到货天数')
        if budget is not None and not self.profile:raise ValueError('限额补货需要有效必卖清单')
        result={'warehouses':warehouses,'exception':self.exception.isChecked(),'budget':budget}
        if self.loaded.get('catalogs'):result['supply_route']=self.route_for(s)
        return result
    def default_settings(self,s):
        return self.default_by_store.get(s,{})
    def budget_changed(self,s):
        if self.initializing:return
        w=self.store_widgets[s];w['amount'].setEnabled(w['mode'].currentIndex()==2);w['saved']=False;self.invalidate([s])
        if hasattr(self,'refresh_parameter_label'):
            self.refresh_parameter_label(s)
        self.selection_changed(changed={s})
    def selection_changed(self, *args, changed=None):
        if self.initializing:
            return
        for code, entry in self.store_widgets.items():
            if 'invalid' in entry and (getattr(self, '_selection_only', False) or changed is not None and code not in changed):
                continue
            try:
                settings = self.selected_settings(code)
                budget = settings['budget']
                entry.update(invalid=bool(entry['blocked']), budget=budget,
                    message=f"{entry['blocked']} 组冲突待处理" if entry['blocked'] else
                    '零预算 · 不安排' if budget == 0 else '设置就绪')
            except ValueError as exc:
                entry.update(invalid=True, budget=None, message=str(exc))
        self.refresh_store_rows()
        self.refresh_store_scope()

    def refresh_store_rows(self):
        if not hasattr(self, 'store_table'):
            return
        rows = {}
        for code, entry in self.store_widgets.items():
            checked, invalid = entry['check'].isChecked(), entry.get('invalid', False)
            preset = getattr(self, 'store_presets', {}).get(code) or {}
            primary, secondary = entry['primary'].currentData(), entry['secondary'].currentData()
            source = preset.get('parameter_source') or {}
            mode = entry['mode'].currentIndex()
            raw = entry['amount'].text()
            money = entry.get('budget') if not invalid else None
            amount_text = raw if raw and mode == 2 else '—'
            if money == 0 and mode == 2:
                amount_text = '¥0.00'
            elif money is not None and mode == 2:
                amount_text = f'¥{money:,.2f}'
            status = entry.get('message', '待检查')
            plan = preset.get('name', '标准补货')
            param_tip = entry['param_status'].toolTip()
            overridden = bool(preset.get('base_config') and preset.get('config') != preset['base_config'])
            status_text = entry['param_status'].text()
            origin = ('历史快照' if getattr(self, 'readonly', False) or '· 历史快照' in status_text else
                      source.get('kind') or ('门店默认' if '· 已保存默认' in status_text else '本次配置'))
            rows[code] = (Cell('', int(checked)), Cell(entry['name'], tip=f"{entry['name']} · {code}"),
                Cell(f"{entry['rows']:,}", entry['rows']),
                Cell(primary or entry['primary'].currentText(), tip=entry['primary'].currentText()),
                Cell(secondary or entry['secondary'].currentText(), tip=entry['secondary'].currentText()),
                entry['mode'].currentText(), Cell(amount_text, float(money) if money is not None else None),
                Cell(plan, tip=param_tip), Cell(status, tone='review' if invalid else 'ready'), code,
                Cell(f"{entry['local']:,}", entry['local']), '双仓' if primary and secondary else '单仓' if primary else '—',
                Cell(origin, tip=param_tip), '本次调整' if overridden else '—')
        self.store_table.refresh(rows)

    def refresh_store_scope(self, *, update_controls=True):
        desk = getattr(self, 'daily_desk', None)
        if desk is not None:
            desk.filter_stores()
        else:
            text = self.store_search.text().strip().casefold()
            keys = {code for code, row in self.store_widgets.items()
                    if text in (code+' '+row['name']).casefold()
                    and (not self.only_issues.isChecked() or row.get('invalid'))}
            self.store_table.proxy.filter_keys(keys)
        chosen = self.selected_codes()
        rows = [self.store_widgets[c] for c in chosen]
        valid = [w for w in rows if not w.get('invalid')]
        limited = [w['budget'] for w in valid if w.get('budget') is not None]
        hidden = len(set(chosen) - set(self.store_table.visible_keys()))
        self.store_scope = {'selected': len(chosen), 'limited': len(limited), 'unlimited': len(valid)-len(limited),
                            'invalid': len(rows)-len(valid), 'total': sum(limited), 'hidden': hidden}
        self.selection_note.setText(
            f"已选 {len(chosen)} 家 · 筛选外 {hidden} 家 · 限额 {len(limited)} 家 ¥{sum(limited):,.2f} · "
            f"不限 {len(valid)-len(limited)} 家 · 配置待处理 {len(rows)-len(valid)} 家")
        self.ready = bool(chosen) and len(rows) == len(valid) and not self.input_dirty
        self.calculate_btn.setText(f'开始计算 {len(chosen)} 家')
        if update_controls:
            self.update_controls()

    def select_all(self, on, visible_only=False):
        keys = set(self.store_table.visible_keys()) if visible_only else self.store_widgets
        previous = self.initializing
        self.initializing = True
        try:
            for code in keys:
                check = self.store_widgets[code]['check']
                if check.isEnabled():
                    check.setChecked(on)
        finally:
            self.initializing = previous
        self.store_selection_changed(None)

    def show_selected_stores(self):
        from interaction_ui import show_rows
        visible = set(self.store_table.visible_keys())
        show_rows(self, '本次已选门店', ['门店编码','门店名称','当前是否隐藏'],
                  [[code, self.store_widgets[code]['name'], '否' if code in visible else '是']
                   for code in self.selected_codes()])

    def filter_stores(self, *args):
        self.refresh_store_scope(update_controls=False)

    def bulk_budget(self):
        codes=self.selected_codes()
        if not codes:QMessageBox.information(self,'先选择门店','请先勾选需要设置的门店。');return
        dialog=QDialog(self);dialog.setWindowTitle('批量设置每店预算');v=QVBoxLayout(dialog);v.addWidget(label(f'将选中的 {len(codes)} 家门店分别设置为以下预算；不是共用一笔钱。'))
        mode=QComboBox();mode.addItems(['限额补货','不限预算']);v.addWidget(mode);value=QDoubleSpinBox();value.setRange(0,1000000000);value.setDecimals(2);value.setSuffix(' 元 / 店');v.addWidget(value);mode.currentIndexChanged.connect(lambda i:value.setEnabled(i==0))
        v.addWidget(button(f'应用到本次 {len(codes)} 家门店',dialog.accept,True));v.addWidget(button('取消',dialog.reject))
        if dialog.exec()==QDialog.DialogCode.Accepted:
            for s in codes:
                w=self.store_widgets[s];w['mode'].setCurrentIndex(2 if mode.currentIndex()==0 else 1);w['amount'].setText(f'{value.value():.2f}')
    def bulk_parameters(self):self.edit_parameters(self.selected_codes())
    def edit_parameters(self,codes):
        if not codes:return
        dialog=QDialog(self);dialog.setWindowTitle('设置门店仓参数');dialog.resize(600,380);v=QVBoxLayout(dialog);v.addWidget(label(f'作用于 {len(codes)} 家门店；原模型其他参数保持不变。'))
        settings={}
        for s in codes:settings.update(self.overrides.get(s,self.default_settings(s)))
        table=QTableWidget(len(settings),3);table.setHorizontalHeaderLabels(['仓','备货天数','到货天数']);table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch);table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);v.addWidget(table)
        for i,(wh,values) in enumerate(settings.items()):
            table.setItem(i,0,QTableWidgetItem(wh))
            for j,value in enumerate(values,1):
                spin=QDoubleSpinBox();spin.setRange(-1,365);spin.setDecimals(1);spin.setSpecialValueText('未设置');spin.setValue(value);table.setCellWidget(i,j,spin)
        row=QHBoxLayout();row.addWidget(button('保存',dialog.accept,True));row.addWidget(button('取消',dialog.reject));v.addLayout(row)
        def reset():
            for s in codes:self.overrides.pop(s,None);self.store_widgets[s]['params'].setText('默认参数')
            self.invalidate(codes);self.selection_changed();dialog.reject()
        v.addWidget(button('所选门店恢复默认参数',reset))
        if dialog.exec()==QDialog.DialogCode.Accepted:
            values={table.item(i,0).text():(table.cellWidget(i,1).value(),table.cellWidget(i,2).value()) for i in range(table.rowCount())}
            for s in codes:self.overrides[s]={w:values[w] for w in self.default_settings(s)};self.store_widgets[s]['params'].setText('自定义参数')
            self.invalidate(codes);self.selection_changed()
    def invalidate(self,codes):
        for s in codes:
            if s in self.results:self.states[s].update(state='待重算',error='设置或输入变化，上次结果已过期')
        if self.current_store in codes:self.dirty=True;self.result_caption.setText('上次结果已过期，请重新计算后导出')
        self.refresh_tables();self.update_controls()
    def mark_dirty(self,*args):
        if self.initializing:return
        self.invalidate(list(self.states));self.selection_changed()
    def refresh_current_priority(self):
        self.profile=priority_list.catalog_profile(self.catalogs)
        self.refresh_profile_label()

    def resolve_conflicts(self):
        if not self.loaded:return
        data=copy.deepcopy(self.loaded['intake']);conflicts=data['conflicts']=list(data['conflicts'])
        if not conflicts:return
        dialog=QDialog(self);dialog.setWindowTitle('处理重复冲突 · 选择保留来源');dialog.resize(1060,650);v=QVBoxLayout(dialog);v.addWidget(label('同店同商品内容不同，不叠加。查看字段差异后选择保留哪条；未选择的门店暂不能计算。','muted'))
        table=QTableWidget(len(conflicts),3);table.setHorizontalHeaderLabels(['门店 / 商品','差异及来源','保留记录']);table.setColumnWidth(0,200);table.setColumnWidth(1,560);table.setColumnWidth(2,250);table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);v.addWidget(table,1);combos=[]
        for i,c in enumerate(conflicts):
            variants=c['variants'];values=variants[0]['values'];store_name=values.get('仓库/门店名称') or values.get('门店名称') or c['store'];sku_name=values.get('商品名称') or c['sku']
            table.setItem(i,0,QTableWidgetItem(str(store_name)+'\n'+str(sku_name)+'\n'+c['store']+' / '+c['sku']));fields=set().union(*(r['values'] for r in variants));different=[k for k in sorted(fields) if len({str(r['values'].get(k)) for r in variants})>1]
            lines=[];combo=QComboBox();combo.addItem('暂不处理',None)
            for n,r in enumerate(variants):
                source=f"{n+1}. {Path(r['path']).name} 第{r['row']}行";combo.addItem(source,n);lines.append(source+'：'+ '；'.join(k+'='+str(r['values'].get(k)) for k in different))
            table.setItem(i,1,QTableWidgetItem('\n'.join(lines)));table.item(i,1).setToolTip('\n'.join(lines));combo.setCurrentIndex(c['choice']+1 if c['choice'] is not None else 0);table.setCellWidget(i,2,combo);table.setRowHeight(i,100);combos.append(combo)
            from interaction_ui import show_rows
            from business_presenter import value_text
            compare_rows=[[field,*[value_text(r['values'].get(field)) if field in r['values'] else '字段缺失' for r in variants]] for field in different]
            headers=['变化字段',*[f"候选{n+1} · {Path(r['path']).name} · 第{r['row']}行" for n,r in enumerate(variants)]]
            b=button(f'查看 {len(different)} 个差异字段 · {len(variants)} 个来源',lambda checked=False,h=headers,r=compare_rows:show_rows(dialog,'逐来源核对差异',h,r,'显示原值；空白、0、缺失分别保留。关闭此窗口不会替你选择来源。'))
            table.setCellWidget(i,1,b)
        from conflict_ui import add_bulk_choices
        add_bulk_choices(dialog,v,table,conflicts,combos)
        v.addWidget(button('应用选择并重新检查',dialog.accept,True));v.addWidget(button('取消',dialog.reject))
        if dialog.exec()==QDialog.DialogCode.Accepted:
            for c,combo in zip(conflicts,combos):c['choice']=combo.currentData()
            versions=self.loaded.get('warehouse_catalog_versions')
            def prepared(loaded):
                if versions is not None:loaded['warehouse_catalog_versions']=versions
                self.loaded_ok(loaded)
            self.job(batch_service.prepare,(data,),prepared)
    def reset_calculation_snapshot(self):
        """Input, settings and priority list form one task snapshot, never a partial cache."""
        self._calculation_settings={};self._calculation_input=None;self._queued_retries=[]
        self.__dict__.pop('_manual_calculation',None)
        self._calculation_scope = object()
        self._calculation_prepared = set()
        self._calculation_uncertain = set()
        self.__dict__.pop('_calculation_profile',None)
    def start_calculation(self,codes=None,*,retry=False,background=False):
        if self.worker or self.input_dirty or not self.loaded:return
        codes=self.selected_codes() if codes is None or isinstance(codes,bool) else codes
        reuse=retry and getattr(self,'_calculation_input',None) is not None and '_calculation_profile' in self.__dict__
        if not reuse:
            try:
                versions=self.loaded.get('warehouse_catalog_versions',{})
                updates = getattr(getattr(self, 'production', None), 'updates', None)
                if versions and not (updates and updates.frozen_catalogs()):
                    if any(self.catalog_repository.current_digest(wh)!=version for wh,version in versions.items()):
                        self.file_changed();self.status.setText('当前仓资料已刷新，请重新检查后再计算。');return
            except Exception as exc:self.failed('当前仓资料核对失败：'+str(exc));return
        try:jobs={s:copy.deepcopy(self._calculation_settings[s]) if reuse and s in getattr(self,'_calculation_settings',{}) else self.selected_settings(s) for s in codes}
        except ValueError as exc:self.failed(str(exc));return
        if not jobs:return
        fresh = tuple(s for s in jobs if not reuse or s not in self._calculation_prepared)
        if not retry:self.run_codes=list(jobs)
        else:self.run_codes=list(dict.fromkeys([*self.run_codes,*jobs]))
        if not reuse:
            same_input=self.loaded is getattr(self,'_calculation_input',None)
            previous_settings=self._calculation_settings if same_input else {}
            previous_prepared=self._calculation_prepared - jobs.keys() if same_input else set()
            uncertain=getattr(self,'_calculation_uncertain',set()) - jobs.keys() if same_input else set()
            self.reset_calculation_snapshot()
            self._calculation_uncertain=uncertain
            self._calculation_settings.update(previous_settings)
            self._calculation_prepared.update(previous_prepared)
            self._calculation_input=self.loaded;self._calculation_profile=copy.deepcopy(self.profile)
        self._calculation_settings.update(copy.deepcopy(jobs))
        if hasattr(self,'work_repository') and not reuse:
            from deletion_barrier import read_epochs
            epochs=read_epochs(self.work_repository.path,self.job_day,jobs)
            self.__dict__.setdefault('deletion_generations',{}).update(epochs)
            from deletion_barrier import read_warehouse_epochs
            from app_defaults import WAREHOUSES
            self.__dict__.setdefault('warehouse_deletion_generations',{}).update(read_warehouse_epochs(self.work_repository.path,self.job_day,{s:WAREHOUSES for s in jobs}))
        updates = getattr(getattr(self, 'production', None), 'updates', None)
        if updates:
            updates.remember(tuple(jobs))
        for s,settings in jobs.items():
            self.states[s].update(state='排队中',error='')
            self.states[s].pop('started_at', None)
            self.states[s].pop('finished_at', None)
            self.results.pop(s,None)
            if s==self.current_store:self.dirty=True;self.result=None
            try:
                if not getattr(self,'explicit_defaults',False):
                    self.repository.save_budget(s,settings['budget'] is not None,settings['budget'] or 0)
                    if settings.get('supply_route'):self.catalog_repository.save_route(s,settings['supply_route'])
            except Exception as exc:self.states[s]['error']='本次设置未能保存：'+str(exc)
        worker=BatchWorker(self._calculation_input,jobs,self._calculation_profile,self.concurrency.value(),self);self.worker=worker
        if fresh and hasattr(self,'work_repository'):
            from resume_rules import prepare
            path, day = self.work_repository.path, self.job_day
            legacy=frozenset(getattr(self,'_calculation_uncertain',()))
            worker.prepare_jobs = lambda batch: prepare(path,batch,fresh,legacy,day)
            worker.prepared.connect(self.calculation_prepared)
        worker.deletion_generations={s:getattr(self,'deletion_generations',{}).get(s,0) for s in jobs}
        worker.warehouse_deletion_generations={s:getattr(self,'warehouse_deletion_generations',{}).get(s,{}) for s in jobs}
        from manual_checkpoint import capture
        capture(self,worker,reuse)
        worker.changed.connect(self.task_changed);worker.failed.connect(self.batch_failed);worker.finished.connect(self.job_finished)
        if not background:
            self.pages.setCurrentIndex(2)
        self.refresh_tables();self.update_controls()
        center = getattr(self,'production_tasks',None)
        if center:
            scope, store_codes = self._calculation_scope, tuple(jobs)

            def show_original(retry=False):
                if self._calculation_scope is not scope:
                    center.notice('日常补货计算', '此任务所属草稿已切换，请从原草稿继续。')
                elif retry:
                    self.retry_stores(store_codes)
                else:
                    self.open_calculation_result()

            item=center.track(worker, '日常补货计算', scope=f'{self.job_day} · {len(store_codes)} 家门店',
                              route=show_original, recover=lambda:show_original(retry=True),
                              resources=('calculation',), outcome=lambda _:self.calculation_outcome(store_codes))
            self._calculation_notice=(scope,store_codes,item)
        else:
            worker.start()

    def calculation_prepared(self, jobs):
        if self.sender() is self.worker:
            self._calculation_settings.update(copy.deepcopy(jobs))
            self._calculation_prepared.update(jobs)
            self._calculation_uncertain.difference_update(jobs)

    def open_calculation_result(self):
        self.show_section(1)
        self.navigate(3 if any(s['state']=='已完成' for s in self.states.values()) else 2)

    def calculation_outcome(self, jobs):
        done = sum(self.states.get(code,{}).get('state')=='已完成' for code in jobs)
        stopped = sum(self.states.get(code,{}).get('state')=='已停止' for code in jobs)
        remaining = len(jobs)-done
        if not remaining:
            return 'COMPLETE', f'{done} 家结果可审核'
        return ('PARTIAL' if done else 'CANCELLED' if stopped else 'FAILED',
                f'{done}/{len(jobs)} 家已完成 · {remaining} 家待处理，可返回原批')
    def task_changed(self,store,state,result,error):
        task = self.states[store]
        previous = task['state']
        task.update(state=state,error=error)
        if state == '计算中' and previous != state:
            task['started_at'] = time()
        if state in ('已完成', '计算失败', '已停止'):
            task['finished_at'] = time()
        if result:
            from manual_checkpoint import Completed
            if isinstance(result,Completed):
                self.results=result.attach(self.results,store)
                timings=result.task
            else:
                self.results[store] = result
                timings = result.get('task', {})
            if timings.get('started') and timings.get('finished'):
                task.update(started_at=timings['started'], finished_at=timings['finished'])
        self.refresh_tables();self.update_controls()
    def batch_failed(self,error):
        for s,state in self.states.items():
            if state['state'] in {'排队中','计算中'}:state.update(state='计算失败',error=error,finished_at=time())
        self.status.setText('批次遇到问题，已完成结果保留：'+error);self.refresh_tables()
    def retry_failed(self):self.retry_stores([s for s,state in self.states.items() if state['state']=='计算失败'])
    def retry_stores(self,codes):
        if self.input_dirty or getattr(self,'readonly',False):return
        codes=[s for s in codes if self.states.get(s,{}).get('state') in ('计算失败','已停止')]
        if isinstance(self.worker,BatchWorker):
            if self.worker.cancel.is_set():return
            pending=self.__dict__.setdefault('_queued_retries',[])
            for s in codes:
                if s not in pending:pending.append(s)
            self.status.setText('原批次继续；失败项已加入重跑，现有运行项结束后自动继续。');self.refresh_tables()
        elif not self.worker:self.start_calculation(codes,retry=True)
    def cancel_work(self):
        if self.worker:
            self._queued_retries=[]
            self.worker.cancel.set();self.status.setText('已停止启动后续任务，正在计算的门店完成后结束。' if isinstance(self.worker,BatchWorker) else '正在取消文件操作…')
            self.refresh_tables();self.update_controls()
    def job_finished(self):
        batch=isinstance(self.worker,BatchWorker);BackgroundJobs.job_finished(self)
        if batch:self.status.setText('本轮任务结束。可查看结果，或调整设置后只重算需要的门店。')
        self.refresh_tables()
        queued=getattr(self,'_queued_retries',[]);self._queued_retries=[]
        if batch and queued and not self.closing:self.start_calculation(queued,retry=True)
        elif getattr(self,'_new_after_stop',False) and not self.closing:
            self._new_after_stop=False;self.new_job()
    def refresh_tables(self):
        if not hasattr(self,'overview'):return
        counts=Counter(self.states[s]['state'] for s in self.run_codes);task_total=len(self.run_codes)
        self.run_note.setText(f"本轮完成 {counts['已完成']} / {task_total} 家 · 计算中 {counts['计算中']} · 排队 {counts['排队中']} · 失败 {counts['计算失败']} · 停止 {counts['已停止']} · 排队门店自动补位，无需归档或导出")
        if isinstance(self.worker,BatchWorker) and self.worker.cancel.is_set():
            self.run_note.setText(f"停止请求已收到：不再启动新门店，等待正在运行的 {counts['计算中']} 家完成。已完成结果保留；请勿强制结束进程。")
        self.run_progress.setRange(0,max(task_total,1));self.run_progress.setValue(sum(counts[k] for k in ['已完成','计算失败','已停止']))
        desk = getattr(self,'daily_desk',None)
        review = desk.review if desk is not None else None
        selected_key = review.selected_key() if review is not None else None
        keys=list(self.states);finished=sum(s['state']=='已完成' for s in self.states.values());total=len(keys)
        if desk is None:
            self.task_table.setRowCount(task_total)
            for i,s in enumerate(self.run_codes):
                state=self.states[s];r=fields_for(self.results,s) if state['state']=='已完成' else None
                for j,val in enumerate([state['name'],state['state'],f"¥{r['summary']['amount']:,.2f}" if r else '—',state['error']]):self.task_table.setItem(i,j,QTableWidgetItem(val))
                if state['state'] in ('计算失败','已停止'):
                    b=button('重跑此任务',lambda checked=False,code=s:self.retry_stores([code]));b.setEnabled(s not in getattr(self,'_queued_retries',[]) and not self.input_dirty and not (self.worker and self.worker.cancel.is_set()));self.task_table.setCellWidget(i,4,b)
                else:self.task_table.removeCellWidget(i,4)
        results={s:fields_for(self.results,s) for s in keys if self.states[s]['state']=='已完成'}
        if review is not None:
            self.overview_codes = review.order_codes(keys, results)
        else:
            self.overview_codes=sorted(keys,key=lambda s:(0 if self.states[s]['state'] in {'计算失败','待重算'} else 1 if (results.get(s) or {}).get('summary',{}).get('holding_gaps',0) else 2,s))
        self.overview.setRowCount(len(keys))
        totals=[0,0,0];unpriced=0;review_totals=[]
        self._risk_counts={s:v for s,v in getattr(self,'_risk_counts',{}).items() if results.get(s) is v[0]}
        for i,s in enumerate(self.overview_codes):
            state=self.states[s];r=results.get(s);head=head_for(self.results,s)
            if r:
                a=r['summary'];b=r['budget'];gap=round(a['candidate_amount']-a['amount'],2);totals=[totals[0]+a['candidate_amount'],totals[1]+a['amount'],totals[2]+gap];unpriced+=a['unpriced']
                values=[state['name'],state['state'],semantics.fmt(b['limit']) if b['enabled'] else '不限预算',semantics.fmt(a['candidate_amount']),semantics.fmt(a['amount']),semantics.fmt(a['must_amount']),semantics.fmt(a['amount']-a['must_amount']),semantics.fmt(gap),semantics.fmt(b.get('remaining')),str(a['holding_gaps']),f"{a['local']} / {a['excluded']}",state['error'] or f"待核 {a['issues']}；补货未计价 {a['unpriced']}"]
                if review is not None:
                    metrics = review.projection(s, r)
                    risks = head['risk_count'] if head is not None else metrics['risk'] if metrics else 0
                elif head is not None:
                    risks=head['risk_count']
                else:
                    cache=self._risk_counts
                    if s not in cache or cache[s][0] is not r:cache[s]=(r,sum(bool(semantics.inbound_risk(d)) for d in r['rows']))
                    risks=cache[s][1]
                if risks:values[-1]+=f'；在途衔接风险 {risks} 条（点击提示查看）'
                over=b.get('overrun',{})
                if over.get('amount',0)>0:values[-1]+=f"；有限超支 {over['amount']:.2f} 元（商品 {over['sku']}）";values[8]=f"超 {over['amount']:.2f}"
            else:values=[state['name'],state['state']]+['—']*9+[state['error']]
            money = None
            if r:
                if head is not None:
                    money = review_amounts.from_head(head)
                elif review is None:
                    money = review_amounts.cached(self,r)
                else:
                    money = review.saved_money(s, r)
            if money is not None:
                review_totals.append(money)
                values += [review_amounts.amount_text(money,'manual')+'\n'+review_amounts.delta_text(money),review_amounts.amount_text(money,'new')]
            else:
                values += ['—','—']
            for j,val in enumerate(values):
                item = self.overview.item(i,j)
                if item is None:
                    item = QTableWidgetItem()
                    self.overview.setItem(i,j,item)
                if item.text()!=val:
                    item.setText(val)
                item.setToolTip(s+'\n'+str(val))
            if money is not None:
                for j,key,help_text in [(12,'manual',review_amounts.MANUAL_HELP),(13,'new',review_amounts.NEW_HELP)]:
                    self.overview.item(i,j).setToolTip(s+'\n'+values[j]+'\n'+review_amounts.count_text(money,key)+'\n'+help_text+'\n点击查看对应商品（包括改为0和未安排的新品）。')
        for widget,value in zip(self.metrics,totals):widget.setText(f'{value:,.2f}' if finished else '—')
        self.review_amounts.set_summary(review_amounts.combine(review_totals) if review_totals else None)
        self.overview_note.setText(f'有效完成 {finished} / {total} 家。'+('部分完成，未完成或过期门店不计入合计。' if finished<total else '全部门店结果就绪。')+f' 补货未计价 {unpriced} 款。')
        if review is not None:
            review.render(results, review_totals, totals, finished, selected_key)
        else:
            from business_flow_ui import refresh_review
            refresh_review(self)
    def open_overview(self,row,column):
        if 0 <= row < len(self.overview_codes) and column != 14:
            self.open_overview_store(self.overview_codes[row], column)

    def open_overview_store(self,s,column):
        if s not in self.results:
            self.status.setText(self.states[s]['error'] or '该店尚无结果，请先计算。');return
        self.current_store=s
        if hasattr(self,'detail_new_btn'):self.detail_new_btn.setText('为 '+self.states[s]['name']+' 安排新品')
        self.result=self.results[s];self.dirty=self.states[s]['state']!='已完成';self.set_rows(self.result['rows'],True)
        if self.dirty:self.result_caption.setText(self.result['store_name']+' · 上次结果已过期，请重算')
        modes={5:'必卖商品',7:'预算未满足',9:'最低持有缺口',10:'地采商品',12:'人工改量商品',13:'签发单新品'}
        if column==11 and any(semantics.inbound_risk(d) for d in self.result['rows']):modes[11]='在途衔接风险'
        self.mode.setCurrentText(modes.get(column,'建议补货'));self.pages.setCurrentIndex(4);self.update_controls()
    def navigate(self,index):
        self.pages.setCurrentIndex(index)
        if hasattr(self,'daily_desk'):return
        for i,b in enumerate(self.nav):b.setStyleSheet('font-weight:600;border:2px solid #176C63;' if i==index else '')
    def update_controls(self):
        if not hasattr(self,'cancel_btn'):return
        busy=self.worker is not None;batch=isinstance(self.worker,BatchWorker)
        self.import_page.setEnabled(not busy);self.store_page.setEnabled(not busy)
        products_ready=bool(self.products.path) if self.master_legacy.isChecked() else bool(self.catalogs)
        self.load_btn.setEnabled(not busy and bool(self.sales.paths) and products_ready);self.next_btn.setEnabled(not busy and self.loaded is not None and not self.input_dirty)
        self.conflict_btn.setEnabled(not busy and bool(self.loaded and self.loaded['intake']['conflicts']) and not self.input_dirty)
        self.calculate_btn.setEnabled(not busy and getattr(self,'ready',False) and not self.input_dirty)
        self.nav[1].setEnabled(self.loaded is not None and not self.input_dirty and not busy);self.nav[0].setEnabled(not busy)
        self.nav[2].setEnabled(bool(self.states));self.nav[3].setEnabled(bool(self.states))
        valid=any(state['state']=='已完成' for state in self.states.values());self.batch_export.setEnabled(valid and not busy)
        can_export=self.result is not None and not self.dirty and not busy;self.export_all.setEnabled(can_export);self.export_filtered.setEnabled(can_export)
        stopping=bool(batch and self.worker.cancel.is_set())
        self.stop_btn.setEnabled(batch and not stopping);self.stop_btn.setText('等待运行中门店结束…' if stopping else '停止剩余任务');self.retry_btn.setText(f"重试本批失败门店（{sum(s['state']=='计算失败' for s in self.states.values())}家）");self.retry_btn.setEnabled(not busy and not self.input_dirty and any(s['state']=='计算失败' for s in self.states.values()))
        self.cancel_btn.setVisible(busy and not (batch and hasattr(self,'daily_desk') and self.pages.currentIndex()==2));self.cancel_btn.setText('停止剩余任务' if batch else '取消');self.progress.setVisible(busy and not batch)
        self.cancel_btn.setEnabled(not stopping)
    def export_dialog(self):
        dialog=QDialog(self);dialog.setWindowTitle('导出本次补货结果');dialog.resize(660,520);v=QVBoxLayout(dialog);v.addWidget(label('勾选导出范围；未完成门店保留状态，只有有效结果生成补货明细。','muted'))
        checks={};scroll=QScrollArea();content=QWidget();cv=QVBoxLayout(content)
        for s,state in self.states.items():
            c=QCheckBox(f"{state['name']} · {s} · {state['state']}");c.setChecked(True);cv.addWidget(c);checks[s]=c
        scroll.setWidgetResizable(True);scroll.setWidget(content);v.addWidget(scroll,1)
        note=label('','muted');v.addWidget(note)
        def refresh():
            selected=[s for s,c in checks.items() if c.isChecked()];valid=[s for s in selected if self.states[s]['state']=='已完成'];amount=sum(fields_for(self.results,s)['summary']['amount'] for s in valid)
            note.setText(f'选中 {len(selected)} 家，完成 {len(valid)} 家，未完成/待重算 {len(selected)-len(valid)} 家；安排金额 ¥{amount:,.2f}')
        for c in checks.values():c.toggled.connect(refresh)
        refresh();mode=QComboBox();mode.addItems(['汇总为一个 Excel','每店一个 Excel，同时生成汇总']);v.addWidget(mode);v.addWidget(button('选择保存位置',dialog.accept,True));v.addWidget(button('取消',dialog.reject))
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        states={s:copy.deepcopy(self.states[s]) for s,c in checks.items() if c.isChecked()};results=subset(self.results,[s for s in states if s in self.results])
        if not any(st['state']=='已完成' for st in states.values()):self.failed('所选门店没有可导出的有效结果。');return
        stamp=datetime.now().strftime('%Y%m%d_%H%M%S');split=mode.currentIndex()==1
        if split:
            parent=export_locations.directory(self,'选择保存文件夹')
            if not parent:return
            path=str(Path(parent)/('补货结果_'+stamp))
        else:
            path,_=export_locations.save_file(self,'保存汇总结果','补货结果_'+stamp+'.xlsx','Excel (*.xlsx)',options=QFileDialog.Option.DontConfirmOverwrite)
            if not path:return
            if not path.lower().endswith('.xlsx'):path+='.xlsx'
        from functools import partial
        export=partial(batch_service.export_batch,model_version=self.saved_job_model_version)
        self.job(export,(results,states,path,split),self.export_ok)
